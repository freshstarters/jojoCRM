from datetime import timedelta
from email.message import MIMEPart
import hashlib
import html
from pathlib import Path
import secrets
from urllib.parse import urlencode

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone

from ..models import EmailActionToken, WorkspaceInvite

VERIFY_EMAIL_TTL = timedelta(hours=1)
RESET_PASSWORD_TTL = timedelta(minutes=15)
EMAIL_COOLDOWN = timedelta(seconds=60)
LOGO_CONTENT_ID = "jojocrm-logo"
LOGO_ASSET_PATH = Path(__file__).resolve().parent.parent / "assets" / "jojocrm-logo.png"


class EmailDeliveryError(Exception):
    """Raised when transactional email configuration is missing or delivery fails."""


class EmailThrottledError(Exception):
    """Raised when a user requests another email before the cooldown has elapsed."""


def get_invite_ttl() -> timedelta:
    """Return the configured invite expiration lifetime as a positive timedelta."""
    raw_hours = getattr(settings, "INVITE_TTL_HOURS", 24)
    try:
        hours = int(raw_hours)
    except (TypeError, ValueError):
        hours = 24
    return timedelta(hours=max(1, hours))


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def ensure_email_provider_configured() -> None:
    backend = getattr(settings, "EMAIL_BACKEND", "")
    # For standard SMTP, fail closed when credentials or host/port are missing.
    if backend == "django.core.mail.backends.smtp.EmailBackend":
        host = (getattr(settings, "EMAIL_HOST", "") or "").strip()
        port = getattr(settings, "EMAIL_PORT", None)
        user = (getattr(settings, "EMAIL_HOST_USER", "") or "").strip()
        password = (getattr(settings, "EMAIL_HOST_PASSWORD", "") or "").strip()
        from_email = (getattr(settings, "DEFAULT_FROM_EMAIL", "") or user).strip()
        if not host or not port or not user or not password or not from_email:
            raise EmailDeliveryError(
                "Transactional email provider credentials are not configured."
            )
    else:
        from_email = (
            getattr(settings, "DEFAULT_FROM_EMAIL", "")
            or getattr(settings, "EMAIL_HOST_USER", "")
            or ""
        ).strip()
        if not from_email:
            raise EmailDeliveryError(
                "Transactional email sender address is not configured."
            )


def check_cooldown(user, purpose: str) -> None:
    now = timezone.now()
    cutoff = now - EMAIL_COOLDOWN
    recent_exists = EmailActionToken.objects.filter(
        user=user,
        purpose=purpose,
        created_at__gt=cutoff,
    ).exists()
    if recent_exists:
        raise EmailThrottledError(
            "Please wait at least 60 seconds before requesting another email."
        )


def issue_email_action_token(
    user,
    purpose: str,
    *,
    enforce_cooldown: bool = False,
) -> str:
    if enforce_cooldown:
        check_cooldown(user, purpose)

    now = timezone.now()
    ttl = (
        VERIFY_EMAIL_TTL
        if purpose == EmailActionToken.PURPOSE_VERIFY_EMAIL
        else RESET_PASSWORD_TTL
    )

    # Invalidate any previously issued unused tokens for the same purpose.
    EmailActionToken.objects.filter(
        user=user,
        purpose=purpose,
        used_at__isnull=True,
    ).update(used_at=now)

    raw_token = secrets.token_urlsafe(32)
    EmailActionToken.objects.create(
        user=user,
        purpose=purpose,
        token_hash=hash_token(raw_token),
        expires_at=now + ttl,
    )
    return raw_token


def consume_email_action_token(raw_token: str, purpose: str):
    if not isinstance(raw_token, str) or not raw_token.strip():
        return None
    token_digest = hash_token(raw_token.strip())
    now = timezone.now()
    token_obj = (
        EmailActionToken.objects.select_related("user", "user__workspace")
        .filter(
            token_hash=token_digest,
            purpose=purpose,
        )
        .first()
    )
    if token_obj is None:
        return None
    if token_obj.used_at is not None or token_obj.expires_at <= now:
        return None
    token_obj.used_at = now
    token_obj.save(update_fields=["used_at"])
    return token_obj.user


def _build_app_url(path: str, token: str) -> str:
    base_url = (getattr(settings, "APP_BASE_URL", "http://localhost:5173") or "").rstrip("/")
    query = urlencode({"token": token})
    return f"{base_url}/{path.lstrip('/')}?{query}"


class _RelatedEmailMultiAlternatives(EmailMultiAlternatives):
    """EmailMultiAlternatives that wraps text/html + inline CID images in multipart/related."""

    def __init__(self, *args, inline_images=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._inline_images = list(inline_images or [])

    def message(self, *, policy=None):
        msg = super().message(policy=policy) if policy is not None else super().message()
        if self._inline_images:
            for parent in msg.walk():
                if not parent.is_multipart():
                    continue
                payload = parent.get_payload()
                for idx, part in enumerate(payload):
                    if part.get_content_type() == "text/html":
                        related = MIMEPart(policy=msg.policy)
                        related.make_related()
                        related.attach(part)
                        for cid, data, maintype, subtype, filename in self._inline_images:
                            related.add_related(
                                data,
                                maintype=maintype,
                                subtype=subtype,
                                cid=f"<{cid}>",
                                filename=filename,
                                disposition="inline",
                            )
                        payload[idx] = related
                        return msg
        return msg


def _load_inline_logo() -> list[tuple[str, bytes, str, str, str]]:
    if not LOGO_ASSET_PATH.is_file():
        return []
    return [
        (LOGO_CONTENT_ID, LOGO_ASSET_PATH.read_bytes(), "image", "png", "jojocrm-logo.png")
    ]


def _render_transactional_email_html(
    *,
    heading: str,
    paragraphs: list[str],
    cta_label: str | None = None,
    cta_url: str | None = None,
    details: list[tuple[str, str]] | None = None,
    quoted_message: str | None = None,
    footer_note: str | None = None,
) -> str:
    safe_heading = html.escape(heading)
    paragraph_html = "".join(
        f'<p style="margin:0 0 14px 0;font-size:14px;line-height:1.55;color:#334155;">'
        f"{html.escape(text)}</p>"
        for text in paragraphs
    )

    details_html = ""
    if details:
        rows = "".join(
            f'<tr>'
            f'<td style="padding:8px 12px;border-bottom:1px solid #e2e8f0;font-size:12px;'
            f'font-weight:600;color:#475569;white-space:nowrap;vertical-align:top;">'
            f"{html.escape(label)}</td>"
            f'<td style="padding:8px 12px;border-bottom:1px solid #e2e8f0;font-size:13px;'
            f'color:#0f172a;vertical-align:top;">{html.escape(value)}</td>'
            f"</tr>"
            for label, value in details
        )
        details_html = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="margin:12px 0 16px 0;border:1px solid #e2e8f0;border-radius:8px;'
            'border-collapse:separate;overflow:hidden;background:#f8fafc;">'
            f"{rows}</table>"
        )

    message_html = ""
    if quoted_message is not None:
        safe_msg = html.escape(quoted_message).replace("\n", "<br />")
        message_html = (
            '<div style="margin:0 0 16px 0;padding:12px 14px;border-radius:8px;'
            'border:1px solid #e2e8f0;background:#f8fafc;">'
            '<div style="font-size:11px;font-weight:600;text-transform:uppercase;'
            'letter-spacing:0.04em;color:#64748b;margin-bottom:6px;">Message</div>'
            f'<div style="font-size:13px;line-height:1.55;color:#0f172a;">{safe_msg}</div>'
            "</div>"
        )

    cta_html = ""
    if cta_label and cta_url:
        safe_cta_label = html.escape(cta_label)
        safe_cta_url = html.escape(cta_url, quote=True)
        cta_html = (
            '<div style="margin:22px 0 18px 0;">'
            f'<a href="{safe_cta_url}" '
            'style="display:inline-block;padding:11px 20px;border-radius:8px;'
            'background-color:#2563eb;color:#ffffff;font-size:14px;font-weight:600;'
            'text-decoration:none;">'
            f"{safe_cta_label}</a>"
            "</div>"
            '<p style="margin:0 0 14px 0;font-size:12px;line-height:1.5;color:#64748b;'
            'word-break:break-all;">Or open this link directly:<br />'
            f'<a href="{safe_cta_url}" style="color:#2563eb;text-decoration:underline;">'
            f"{safe_cta_url}</a></p>"
        )

    footer_html = ""
    if footer_note:
        footer_html = (
            '<div style="margin-top:20px;padding-top:16px;border-top:1px solid #e2e8f0;">'
            f'<p style="margin:0;font-size:12px;line-height:1.5;color:#64748b;">'
            f"{html.escape(footer_note)}</p>"
            "</div>"
        )

    return (
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8" />'
        '<meta name="viewport" content="width=device-width,initial-scale=1.0" />'
        f"<title>{safe_heading}</title></head>"
        '<body style="margin:0;padding:24px 12px;background-color:#f1f5f9;'
        'font-family:Inter,-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;'
        'color:#0f172a;">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
        '<tr><td align="center">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:560px;background-color:#ffffff;border:1px solid #cbd5e1;'
        'border-radius:12px;overflow:hidden;">'
        '<tr><td style="padding:24px 28px 20px 28px;border-bottom:1px solid #e2e8f0;">'
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr>'
        '<td style="padding-right:10px;vertical-align:middle;">'
        f'<img src="cid:{LOGO_CONTENT_ID}" width="28" height="28" alt="jojoCRM" '
        'style="display:block;border:0;outline:none;text-decoration:none;" />'
        "</td>"
        '<td style="vertical-align:middle;font-size:16px;font-weight:700;'
        'letter-spacing:-0.01em;color:#0f172a;">jojoCRM</td>'
        "</tr></table>"
        "</td></tr>"
        '<tr><td style="padding:26px 28px;">'
        f'<h1 style="margin:0 0 14px 0;font-size:19px;font-weight:600;'
        f'letter-spacing:-0.01em;color:#0f172a;">{safe_heading}</h1>'
        f"{paragraph_html}"
        f"{details_html}"
        f"{message_html}"
        f"{cta_html}"
        f"{footer_html}"
        "</td></tr>"
        "</table>"
        '<p style="margin:14px 0 0 0;font-size:11px;color:#64748b;">'
        "Sent by jojoCRM</p>"
        "</td></tr></table></body></html>"
    )


def _send_transactional_mail(
    *,
    subject: str,
    body: str,
    html_body: str | None = None,
    recipient: str,
    reply_to: list[str] | None = None,
    failure_message: str,
) -> None:
    from_email = (
        getattr(settings, "DEFAULT_FROM_EMAIL", "")
        or getattr(settings, "EMAIL_HOST_USER", "")
    ).strip()

    try:
        inline_images = _load_inline_logo() if html_body else []
        msg = _RelatedEmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email=from_email,
            to=[recipient],
            reply_to=reply_to,
            inline_images=inline_images,
        )
        if html_body:
            msg.attach_alternative(html_body, "text/html")
        sent_count = msg.send(fail_silently=False)
    except Exception as exc:
        raise EmailDeliveryError(failure_message) from exc

    if not sent_count:
        raise EmailDeliveryError(failure_message)


def send_verification_email(user, *, enforce_cooldown: bool = False) -> str:
    ensure_email_provider_configured()
    raw_token = issue_email_action_token(
        user,
        EmailActionToken.PURPOSE_VERIFY_EMAIL,
        enforce_cooldown=enforce_cooldown,
    )
    verify_url = _build_app_url("/verify-email", raw_token)
    workspace_name = getattr(getattr(user, "workspace", None), "name", "jojoCRM")
    subject = f"Verify your email for {workspace_name} on jojoCRM"
    body = (
        f"Welcome to {workspace_name} on jojoCRM.\n\n"
        f"Your workspace stays closed until you verify your email address.\n"
        f"Open the single-use verification link below within 1 hour:\n\n"
        f"{verify_url}\n\n"
        f"If you did not create this account, you can ignore this message."
    )
    html_body = _render_transactional_email_html(
        heading=f"Verify your email for {workspace_name}",
        paragraphs=[
            f"Welcome to {workspace_name} on jojoCRM.",
            "Your workspace stays closed until you verify your email address. Open the single-use verification link below within 1 hour:",
        ],
        cta_label="Verify email address",
        cta_url=verify_url,
        footer_note="If you did not create this account, you can ignore this message.",
    )
    _send_transactional_mail(
        subject=subject,
        body=body,
        html_body=html_body,
        recipient=user.email,
        failure_message="Could not send verification email.",
    )
    return raw_token


def send_password_reset_email(user, *, enforce_cooldown: bool = False) -> str:
    ensure_email_provider_configured()
    raw_token = issue_email_action_token(
        user,
        EmailActionToken.PURPOSE_RESET_PASSWORD,
        enforce_cooldown=enforce_cooldown,
    )
    reset_url = _build_app_url("/reset-password", raw_token)
    workspace_name = getattr(getattr(user, "workspace", None), "name", "jojoCRM")
    subject = f"Reset your jojoCRM password ({workspace_name})"
    body = (
        f"A password reset was requested for your jojoCRM account ({user.email}).\n\n"
        f"Open the single-use link below within 15 minutes to set a new password:\n\n"
        f"{reset_url}\n\n"
        f"If you did not request a password reset, you can ignore this message."
    )
    html_body = _render_transactional_email_html(
        heading="Reset your jojoCRM password",
        paragraphs=[
            f"A password reset was requested for your jojoCRM account ({user.email}) in {workspace_name}.",
            "Open the single-use link below within 15 minutes to set a new password:",
        ],
        cta_label="Reset password",
        cta_url=reset_url,
        footer_note="If you did not request a password reset, you can ignore this message.",
    )
    _send_transactional_mail(
        subject=subject,
        body=body,
        html_body=html_body,
        recipient=user.email,
        failure_message="Could not send password reset email.",
    )
    return raw_token


def send_workspace_invite_email(
    workspace,
    invited_by,
    email: str,
    *,
    role=None,
    enforce_cooldown: bool = True,
) -> tuple[WorkspaceInvite, str]:
    """Create or rotate an active workspace invite and deliver the invite email."""
    ensure_email_provider_configured()

    normalized_email = (email or "").strip().lower()
    now = timezone.now()

    if enforce_cooldown:
        cutoff = now - EMAIL_COOLDOWN
        recently_sent = WorkspaceInvite.objects.filter(
            workspace=workspace,
            email__iexact=normalized_email,
            last_sent_at__gt=cutoff,
        ).exists()
        if recently_sent:
            raise EmailThrottledError(
                "Please wait at least 60 seconds before resending an invite to this email."
            )

    ttl = get_invite_ttl()
    ttl_hours = max(1, int(ttl.total_seconds() // 3600))
    raw_token = secrets.token_urlsafe(32)
    token_digest = hash_token(raw_token)
    expires_at = now + ttl

    invite = (
        WorkspaceInvite.objects.select_for_update(of=("self",))
        .select_related("role")
        .filter(
            workspace=workspace,
            email__iexact=normalized_email,
            accepted_at__isnull=True,
            revoked_at__isnull=True,
        )
        .first()
    )
    if invite is not None:
        prev_status = invite.current_status(now=now).capitalize()
        prev_role_name = invite.role.name if invite.role is not None else "Staff"
        invite.email = normalized_email
        invite.invited_by = invited_by
        if role is not None:
            invite.role = role
        invite.token_hash = token_digest
        invite.last_sent_at = now
        invite.expires_at = expires_at
        invite.save(
            update_fields=[
                "email",
                "invited_by",
                "role",
                "token_hash",
                "last_sent_at",
                "expires_at",
                "updated_at",
            ]
        )
        invite._audit_prev_status = prev_status
        invite._audit_prev_role_name = prev_role_name
    else:
        invite = WorkspaceInvite.objects.create(
            workspace=workspace,
            email=normalized_email,
            role=role,
            invited_by=invited_by,
            token_hash=token_digest,
            last_sent_at=now,
            expires_at=expires_at,
        )
        invite._audit_prev_status = None
        invite._audit_prev_role_name = None

    invite_url = _build_app_url("/accept-invite", raw_token)
    inviter_email = getattr(invited_by, "email", "a workspace administrator")
    expiry_label = f"{ttl_hours} hour" if ttl_hours == 1 else f"{ttl_hours} hours"
    subject = f"You are invited to join {workspace.name} on jojoCRM"
    body = (
        f"{inviter_email} invited you to join {workspace.name} on jojoCRM.\n\n"
        f"You can accept this invite from any country without a connection-location check.\n"
        f"Open the single-use invite link below within {expiry_label} to set your password and join this workspace:\n\n"
        f"{invite_url}\n\n"
        f"If you were not expecting this invitation, you can ignore this message."
    )
    html_body = _render_transactional_email_html(
        heading=f"Join {workspace.name} on jojoCRM",
        paragraphs=[
            f"{inviter_email} invited you to join {workspace.name} on jojoCRM.",
            f"You can accept this invite from any country without a connection-location check. Open the single-use invite link below within {expiry_label} to set your password and join this workspace:",
        ],
        cta_label="Accept workspace invite",
        cta_url=invite_url,
        footer_note="If you were not expecting this invitation, you can ignore this message.",
    )
    _send_transactional_mail(
        subject=subject,
        body=body,
        html_body=html_body,
        recipient=normalized_email,
        failure_message="Could not send workspace invite email.",
    )
    return invite, raw_token


def send_contact_inquiry_email(inquiry, recipient_email: str) -> None:
    """Forward a recorded public /contact inquiry to the configured support inbox.

    Fails closed via EmailDeliveryError when SMTP credentials or recipient email
    are missing or delivery fails.
    """
    clean_recipient = (recipient_email or "").strip()
    if not clean_recipient:
        raise EmailDeliveryError("Contact inquiry recipient email is not configured.")

    ensure_email_provider_configured()

    topic_label = inquiry.get_topic_display() if hasattr(inquiry, "get_topic_display") else inquiry.topic
    subject = f"[jojoCRM Contact {inquiry.reference_code}] {topic_label} — {inquiry.full_name}"
    details: list[tuple[str, str]] = [
        ("Reference", inquiry.reference_code),
        ("Name", inquiry.full_name),
        ("Email", inquiry.email),
    ]
    lines = [
        f"Reference: {inquiry.reference_code}",
        f"Name: {inquiry.full_name}",
        f"Email: {inquiry.email}",
    ]
    if inquiry.company_name:
        lines.append(f"Company / Organization: {inquiry.company_name}")
        details.append(("Company / Organization", inquiry.company_name))
    if inquiry.phone:
        lines.append(f"Phone: {inquiry.phone}")
        details.append(("Phone", inquiry.phone))
    if inquiry.business_type:
        lines.append(f"Business Type: {inquiry.business_type}")
        details.append(("Business Type", inquiry.business_type))
    if inquiry.team_size:
        lines.append(f"Team Size: {inquiry.team_size}")
        details.append(("Team Size", inquiry.team_size))
    lines.extend(
        [
            f"Topic: {topic_label}",
            "",
            "Message:",
            inquiry.message,
        ]
    )
    details.append(("Topic", topic_label))
    body = "\n".join(lines)
    html_body = _render_transactional_email_html(
        heading=f"New contact inquiry ({inquiry.reference_code})",
        paragraphs=[f"A public contact inquiry was submitted by {inquiry.full_name}."],
        details=details,
        quoted_message=inquiry.message,
        footer_note="Reply directly to this email to respond to the sender.",
    )

    _send_transactional_mail(
        subject=subject,
        body=body,
        html_body=html_body,
        recipient=clean_recipient,
        reply_to=[inquiry.email],
        failure_message="Could not dispatch contact inquiry email.",
    )
