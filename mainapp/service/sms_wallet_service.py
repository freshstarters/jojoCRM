"""Prepaid GHS SMS wallet, Sender ID approval, Paystack top-ups, and Arkesel SMS dispatch (S6.3)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import re
import secrets

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.arkesel import (
    ArkeselError,
    ArkeselNotConfiguredError,
    is_arkesel_configured,
    is_arkesel_webhook_configured,
    register_arkesel_sender_id,
    send_arkesel_sms,
    verify_arkesel_webhook_signature,
)
from ..integrations.paystack import (
    PaystackError,
    PaystackNotConfiguredError,
    initialize_paystack_transaction,
    is_paystack_configured,
    verify_paystack_transaction,
    verify_paystack_webhook_signature,
)
from ..models import (
    Activity,
    AuditLog,
    Contact,
    Lead,
    SmsMessage,
    SmsWallet,
    SmsWalletTopUp,
    SmsWalletTransaction,
    Workspace,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import (
    DOMAIN_LOOKUP_RECORDS,
    DOMAIN_RECORDS,
    invalidate_workspace_cache,
)
from .role_service import (
    build_record_visibility_q,
    is_workspace_owner,
    user_has_object_right,
)

SENDER_ID_MAX_LEN = 11
_SENDER_ID_RE = re.compile(r'^[A-Za-z0-9 .-]+$')
_OPT_OUT_KEYWORD_RE = re.compile(r'\b(stop|unsubscribe|opt[\s-]?out|cancel|quit)\b', re.IGNORECASE)

_GSM7_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./"
    "0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿"
    "abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXTENDED = frozenset("^{}\\[~]|€")


def _can_manage_sms_wallet(user, workspace) -> bool:
    if user is None or workspace is None:
        return False
    if is_workspace_owner(user, workspace):
        return True
    role = getattr(user, 'role', None)
    return bool(role and role.is_owner and role.can_manage_sms_wallet)


def _require_wallet_manager(user, workspace) -> None:
    if not _can_manage_sms_wallet(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner can manage the SMS wallet and Sender ID.',
            status_code=403,
        )


def _is_table_enabled(workspace: Workspace, object_key: str) -> bool:
    return WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key=object_key,
        is_enabled=True,
    ).exists()


def get_optional_sms_rate_ghs() -> Decimal | None:
    """Return configured GHS rate per segment, or None when unset/invalid."""
    raw = str(getattr(settings, 'SMS_RATE_PER_SEGMENT_GHS', '') or '').strip()
    if not raw:
        return None
    try:
        val = Decimal(raw)
    except InvalidOperation:
        return None
    if val <= Decimal('0'):
        return None
    return val


def get_configured_sms_rate_ghs() -> Decimal:
    """Return configured GHS rate per segment or fail closed with HTTP 503."""
    rate = get_optional_sms_rate_ghs()
    if rate is None:
        raise CrmDomainError(
            'SMS segment rate is not configured. Set SMS_RATE_PER_SEGMENT_GHS before sending SMS.',
            status_code=503,
        )
    return rate


def get_min_topup_ghs() -> Decimal:
    raw = str(getattr(settings, 'SMS_WALLET_MIN_TOPUP_GHS', '5.00') or '5.00').strip()
    try:
        val = Decimal(raw).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return Decimal('5.00')
    return max(Decimal('0.01'), val)


def get_default_opt_out_text() -> str:
    return (
        str(getattr(settings, 'SMS_OPT_OUT_TEXT', 'Reply STOP to opt out.') or '').strip()
        or 'Reply STOP to opt out.'
    )


def get_effective_opt_out_text(wallet: SmsWallet | None) -> str:
    custom = (wallet.opt_out_text or '').strip() if wallet is not None else ''
    return custom or get_default_opt_out_text()


def append_opt_out_instructions(message_body: str, opt_out_text: str) -> str:
    """Ensure every outbound SMS contains opt-out instructions."""
    clean_body = (message_body or '').strip()
    clean_opt_out = (opt_out_text or '').strip() or get_default_opt_out_text()
    if not clean_body:
        return clean_opt_out
    if clean_opt_out.lower() in clean_body.lower():
        return clean_body
    return f'{clean_body}\n{clean_opt_out}'


def calculate_sms_segments(text: str) -> int:
    """Calculate GSM-7 (160/153) or UCS-2 (70/67) SMS segment count."""
    if not text:
        return 0
    septets = 0
    is_gsm7 = True
    for ch in text:
        if ch in _GSM7_BASIC:
            septets += 1
        elif ch in _GSM7_EXTENDED:
            septets += 2
        else:
            is_gsm7 = False
            break

    if is_gsm7:
        if septets <= 160:
            return 1
        return math.ceil(septets / 153)

    length = len(text)
    if length <= 70:
        return 1
    return math.ceil(length / 67)


def normalize_phone_number(raw_phone: str | None) -> str:
    """Normalize Ghana and international phone numbers to E.164-like +digits format."""
    if not isinstance(raw_phone, str):
        return ''
    cleaned = re.sub(r'[\s().-]+', '', raw_phone.strip())
    if not cleaned:
        return ''
    if cleaned.startswith('00'):
        cleaned = '+' + cleaned[2:]

    if cleaned.startswith('+'):
        digits = cleaned[1:]
        if not digits.isdigit() or len(digits) < 8 or len(digits) > 15:
            return ''
        return '+' + digits

    if not cleaned.isdigit():
        return ''

    # Ghana local 10-digit format: 0241234567 -> +233241234567
    if len(cleaned) == 10 and cleaned.startswith('0'):
        return '+233' + cleaned[1:]
    # Ghana country-prefixed without plus: 233241234567 -> +233241234567
    if len(cleaned) == 12 and cleaned.startswith('233'):
        return '+' + cleaned
    if 8 <= len(cleaned) <= 15:
        return '+' + cleaned
    return ''


def validate_sender_id(raw_sender_id) -> str:
    """Validate workspace SMS Sender ID (1-11 alphanumeric/space/hyphen characters)."""
    if not isinstance(raw_sender_id, str) or not raw_sender_id.strip():
        raise CrmDomainError('Sender ID is required.', status_code=400)
    cleaned = ' '.join(raw_sender_id.strip().split())
    if len(cleaned) > SENDER_ID_MAX_LEN:
        raise CrmDomainError(
            f'Sender ID must be at most {SENDER_ID_MAX_LEN} characters.',
            status_code=400,
        )
    if not _SENDER_ID_RE.match(cleaned) or not any(ch.isalnum() for ch in cleaned):
        raise CrmDomainError(
            'Sender ID may contain only letters, numbers, spaces, periods, and hyphens.',
            status_code=400,
        )
    return cleaned


def get_or_create_wallet(workspace: Workspace) -> SmsWallet:
    wallet, _ = SmsWallet.objects.get_or_create(workspace=workspace)
    return wallet


def serialize_wallet_transaction(txn: SmsWalletTransaction) -> dict:
    return {
        'id': txn.id,
        'kind': txn.kind,
        'amount_ghs': f'{txn.amount_ghs:.2f}',
        'balance_before_ghs': f'{txn.balance_before_ghs:.2f}',
        'balance_after_ghs': f'{txn.balance_after_ghs:.2f}',
        'description': txn.description,
        'top_up_id': txn.top_up_id,
        'sms_message_id': txn.sms_message_id,
        'actor_email': txn.actor_user.email if txn.actor_user_id and txn.actor_user else None,
        'created_at': txn.created_at.isoformat() if txn.created_at else None,
    }


def serialize_wallet_topup(topup: SmsWalletTopUp) -> dict:
    return {
        'id': topup.id,
        'reference': topup.reference,
        'amount_ghs': f'{topup.amount_ghs:.2f}',
        'currency': topup.currency,
        'channels': list(topup.channels or []),
        'payment_channel': topup.payment_channel,
        'status': topup.status,
        'authorization_url': topup.paystack_authorization_url,
        'failure_reason': topup.failure_reason,
        'initiated_by_email': (
            topup.initiated_by.email if topup.initiated_by_id and topup.initiated_by else None
        ),
        'paid_at': topup.paid_at.isoformat() if topup.paid_at else None,
        'created_at': topup.created_at.isoformat() if topup.created_at else None,
    }


def serialize_sms_message(msg: SmsMessage) -> dict:
    return {
        'id': msg.id,
        'campaign_id': msg.campaign_id,
        'sender_id': msg.sender_id,
        'recipient_object_type': msg.recipient_object_type,
        'recipient_object_id': msg.recipient_object_id,
        'recipient_name': msg.recipient_name,
        'recipient_phone': msg.recipient_phone,
        'normalized_phone': msg.normalized_phone,
        'message_body': msg.message_body,
        'final_body': msg.final_body,
        'segment_count': msg.segment_count,
        'rate_per_segment_ghs': f'{msg.rate_per_segment_ghs:.4f}',
        'cost_ghs': f'{msg.cost_ghs:.2f}',
        'status': msg.status,
        'provider': msg.provider,
        'provider_message_id': msg.provider_message_id,
        'error_message': msg.error_message,
        'sent_by_email': msg.sent_by.email if msg.sent_by_id and msg.sent_by else None,
        'sent_at': msg.sent_at.isoformat() if msg.sent_at else None,
        'created_at': msg.created_at.isoformat() if msg.created_at else None,
    }


def serialize_sms_wallet(wallet: SmsWallet) -> dict:
    rate = get_optional_sms_rate_ghs()
    min_topup = get_min_topup_ghs()
    approved_id = (wallet.approved_sender_id or '').strip()
    pending_id = (wallet.pending_sender_id or '').strip()
    pending_status = wallet.pending_sender_id_status or SmsWallet.PENDING_STATUS_NONE

    if approved_id:
        sender_status = 'approved'
    elif pending_status == SmsWallet.PENDING_STATUS_PENDING and pending_id:
        sender_status = 'pending'
    elif pending_status == SmsWallet.PENDING_STATUS_REJECTED and pending_id:
        sender_status = 'rejected'
    else:
        sender_status = 'not_submitted'

    return {
        'balance_ghs': f'{wallet.balance_ghs:.2f}',
        'currency': 'GHS',
        'approved_sender_id': approved_id,
        'approved_sender_id_at': (
            wallet.approved_sender_id_at.isoformat() if wallet.approved_sender_id_at else None
        ),
        'pending_sender_id': pending_id,
        'pending_sender_id_status': pending_status,
        'pending_sender_id_submitted_at': (
            wallet.pending_sender_id_submitted_at.isoformat()
            if wallet.pending_sender_id_submitted_at
            else None
        ),
        'pending_sender_id_reviewed_at': (
            wallet.pending_sender_id_reviewed_at.isoformat()
            if wallet.pending_sender_id_reviewed_at
            else None
        ),
        'pending_sender_id_rejection_reason': wallet.pending_sender_id_rejection_reason,
        'sender_status': sender_status,
        'can_send_sms': bool(approved_id and is_arkesel_configured() and rate is not None),
        'opt_out_text': wallet.opt_out_text,
        'inbound_shortcode': wallet.inbound_shortcode,
        'effective_opt_out_text': get_effective_opt_out_text(wallet),
        'default_opt_out_text': get_default_opt_out_text(),
        'rate_per_segment_ghs': f'{rate:.4f}'.rstrip('0').rstrip('.') if rate is not None else None,
        'rate_per_segment_display': f'{rate:.2f}' if rate is not None else None,
        'rate_configured': rate is not None,
        'min_topup_ghs': f'{min_topup:.2f}',
        'separate_from_seat_plan': True,
        'providers': {
            'arkesel_configured': is_arkesel_configured(),
            'arkesel_webhook_configured': is_arkesel_webhook_configured(),
            'paystack_configured': is_paystack_configured(),
        },
    }


def get_sms_wallet_overview(workspace: Workspace, user) -> dict:
    """Return wallet state, ledger, recent messages, and Owner-only top-up receipts."""
    wallet = get_or_create_wallet(workspace)
    is_owner_manager = _can_manage_sms_wallet(user, workspace)

    transactions = list(
        SmsWalletTransaction.objects.filter(workspace=workspace, wallet=wallet)
        .select_related('actor_user')
        .order_by('-created_at', '-id')[:25]
    )
    messages = list(
        SmsMessage.objects.filter(workspace=workspace, wallet=wallet)
        .select_related('sent_by')
        .order_by('-created_at', '-id')[:25]
    )
    top_ups = []
    if is_owner_manager:
        top_ups = [
            serialize_wallet_topup(item)
            for item in SmsWalletTopUp.objects.filter(workspace=workspace, wallet=wallet)
            .select_related('initiated_by')
            .order_by('-created_at', '-id')[:15]
        ]

    return {
        'wallet': serialize_sms_wallet(wallet),
        'permissions': {
            'can_manage_sms_wallet': is_owner_manager,
            'can_send_sms': bool(
                is_owner_manager or user_has_object_right(user, workspace, 'activity', 'create')
            ),
            'lead_enabled': _is_table_enabled(workspace, 'lead'),
        },
        'transactions': [serialize_wallet_transaction(t) for t in transactions],
        'recent_messages': [serialize_sms_message(m) for m in messages],
        'top_ups': top_ups,
    }


def submit_sender_id(workspace: Workspace, user, raw_sender_id) -> dict:
    """Submit or replace a workspace Sender ID (Owner-only; dual-track keeps approved ID active)."""
    _require_wallet_manager(user, workspace)
    clean_sender = validate_sender_id(raw_sender_id)

    with transaction.atomic():
        wallet, _ = SmsWallet.objects.select_for_update().get_or_create(workspace=workspace)
        if (
            wallet.approved_sender_id
            and wallet.approved_sender_id.lower() == clean_sender.lower()
            and wallet.pending_sender_id_status == SmsWallet.PENDING_STATUS_NONE
        ):
            raise CrmDomainError(
                f'Sender ID "{wallet.approved_sender_id}" is already approved for this workspace.',
                status_code=400,
            )

        previous_pending = wallet.pending_sender_id or None
        now = timezone.now()
        wallet.pending_sender_id = clean_sender
        wallet.pending_sender_id_status = SmsWallet.PENDING_STATUS_PENDING
        wallet.pending_sender_id_submitted_by = user
        wallet.pending_sender_id_submitted_at = now
        wallet.pending_sender_id_reviewed_at = None
        wallet.pending_sender_id_rejection_reason = ''
        wallet.pending_sender_id_provider_ref = ''
        wallet.save()

        record_audit_event(
            workspace=workspace,
            object_type='sms_sender_id',
            object_id=wallet.id,
            record_label=clean_sender,
            action=AuditLog.ACTION_UPDATE,
            field_name='pending_sender_id',
            previous_value=previous_pending,
            new_value=clean_sender,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    app_base = (getattr(settings, 'APP_BASE_URL', '') or '').rstrip('/')
    callback_url = f'{app_base}/api/v1/webhooks/arkesel/sms/' if app_base else ''
    reg_result = register_arkesel_sender_id(
        sender_id=clean_sender,
        company_name=workspace.name,
        callback_url=callback_url,
    )
    if reg_result.get('provider_ref'):
        SmsWallet.objects.filter(id=wallet.id).update(
            pending_sender_id_provider_ref=reg_result['provider_ref'][:128]
        )
        wallet.refresh_from_db()

    return {
        'wallet': serialize_sms_wallet(wallet),
        'registration_mode': reg_result.get('mode', 'portal_required'),
        'message': (
            f'Sender ID "{clean_sender}" submitted for Arkesel approval.'
            + (
                f' Current approved ID "{wallet.approved_sender_id}" stays active until approval.'
                if wallet.approved_sender_id
                else ' SMS sending remains blocked until approved.'
            )
        ),
    }


def update_wallet_opt_out_text(
    workspace: Workspace,
    user,
    raw_opt_out_text,
    *,
    raw_inbound_shortcode=None,
    update_inbound_shortcode: bool = False,
) -> dict:
    """Update per-workspace opt-out instructions and optional two-way inbound shortcode (Owner-only)."""
    _require_wallet_manager(user, workspace)
    if raw_opt_out_text is None:
        clean_text = ''
    elif isinstance(raw_opt_out_text, str):
        clean_text = ' '.join(raw_opt_out_text.strip().split())
    else:
        raise CrmDomainError('Opt-out instruction must be a string.', status_code=400)

    if len(clean_text) > 120:
        raise CrmDomainError(
            'Opt-out instruction must be at most 120 characters.',
            status_code=400,
        )

    clean_shortcode = ''
    if update_inbound_shortcode:
        if raw_inbound_shortcode is None:
            clean_shortcode = ''
        elif isinstance(raw_inbound_shortcode, str):
            clean_shortcode = re.sub(r'\s+', '', raw_inbound_shortcode.strip())
        else:
            raise CrmDomainError('Inbound shortcode must be a string.', status_code=400)
        if len(clean_shortcode) > 32:
            raise CrmDomainError('Inbound shortcode must be at most 32 characters.', status_code=400)
        if clean_shortcode and not re.match(r'^[A-Za-z0-9+_-]+$', clean_shortcode):
            raise CrmDomainError(
                'Inbound shortcode may contain only letters, numbers, +, -, and _.',
                status_code=400,
            )

    with transaction.atomic():
        wallet, _ = SmsWallet.objects.select_for_update().get_or_create(workspace=workspace)
        previous_effective = get_effective_opt_out_text(wallet)
        previous_shortcode = wallet.inbound_shortcode or ''
        wallet.opt_out_text = clean_text
        update_fields = ['opt_out_text', 'updated_at']
        if update_inbound_shortcode:
            wallet.inbound_shortcode = clean_shortcode
            update_fields.append('inbound_shortcode')
        wallet.save(update_fields=update_fields)
        new_effective = get_effective_opt_out_text(wallet)

        if previous_effective != new_effective:
            record_audit_event(
                workspace=workspace,
                object_type='sms_wallet',
                object_id=wallet.id,
                record_label=f'{workspace.name} SMS Wallet',
                action=AuditLog.ACTION_UPDATE,
                field_name='opt_out_text',
                previous_value=previous_effective,
                new_value=new_effective,
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
            )
        if update_inbound_shortcode and previous_shortcode != clean_shortcode:
            record_audit_event(
                workspace=workspace,
                object_type='sms_wallet',
                object_id=wallet.id,
                record_label=f'{workspace.name} SMS Wallet',
                action=AuditLog.ACTION_UPDATE,
                field_name='inbound_shortcode',
                previous_value=previous_shortcode or None,
                new_value=clean_shortcode or None,
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
            )

    return {
        'wallet': serialize_sms_wallet(wallet),
        'message': 'Updated workspace SMS wallet settings.',
    }


def resolve_sender_id_review(
    workspace: Workspace,
    *,
    approved: bool,
    reason: str = '',
    sender_id: str = '',
    actor_label: str = 'Arkesel Sender ID Review',
    actor_kind: str = AuditLog.ACTOR_KIND_PROVIDER,
    actor_user=None,
) -> SmsWallet:
    """Approve or reject a workspace's pending Sender ID (webhook/admin/CLI only)."""
    with transaction.atomic():
        wallet, _ = SmsWallet.objects.select_for_update().get_or_create(workspace=workspace)
        candidate = (sender_id or wallet.pending_sender_id or '').strip()
        if not candidate:
            raise CrmDomainError('Workspace has no pending Sender ID to review.', status_code=400)
        if approved:
            candidate = validate_sender_id(candidate)
        elif len(candidate) > SENDER_ID_MAX_LEN:
            raise CrmDomainError('Sender ID exceeds 11 characters.', status_code=400)

        now = timezone.now()
        if approved:
            previous_approved = wallet.approved_sender_id or None
            wallet.approved_sender_id = candidate
            wallet.approved_sender_id_at = now
            wallet.pending_sender_id = ''
            wallet.pending_sender_id_status = SmsWallet.PENDING_STATUS_NONE
            wallet.pending_sender_id_reviewed_at = now
            wallet.pending_sender_id_rejection_reason = ''
            wallet.save()

            record_audit_event(
                workspace=workspace,
                object_type='sms_sender_id',
                object_id=wallet.id,
                record_label=candidate,
                action=AuditLog.ACTION_UPDATE,
                field_name='approved_sender_id',
                previous_value=previous_approved,
                new_value=candidate,
                actor_kind=actor_kind,
                actor_user=actor_user,
                actor_label=actor_label,
            )
        else:
            clean_reason = (reason or 'Rejected by SMS provider review.').strip()[:255]
            wallet.pending_sender_id = candidate
            wallet.pending_sender_id_status = SmsWallet.PENDING_STATUS_REJECTED
            wallet.pending_sender_id_reviewed_at = now
            wallet.pending_sender_id_rejection_reason = clean_reason
            wallet.save()

            record_audit_event(
                workspace=workspace,
                object_type='sms_sender_id',
                object_id=wallet.id,
                record_label=candidate,
                action=AuditLog.ACTION_UPDATE,
                field_name='pending_sender_id_status',
                previous_value=SmsWallet.PENDING_STATUS_PENDING,
                new_value=f'rejected: {clean_reason}',
                actor_kind=actor_kind,
                actor_user=actor_user,
                actor_label=actor_label,
            )
    return wallet


def _parse_positive_ghs_amount(raw_amount, *, min_amount: Decimal) -> Decimal:
    if raw_amount is None or raw_amount == '' or isinstance(raw_amount, bool):
        raise CrmDomainError('Top-up amount in GHS is required.', status_code=400)
    try:
        amount = Decimal(str(raw_amount).strip()).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise CrmDomainError('Enter a valid GHS amount.', status_code=400) from exc
    if amount < min_amount:
        raise CrmDomainError(
            f'Minimum SMS wallet top-up is GHS {min_amount:.2f}.',
            status_code=400,
        )
    if amount > Decimal('100000.00'):
        raise CrmDomainError('Single top-up cannot exceed GHS 100,000.00.', status_code=400)
    return amount


def initiate_wallet_topup(workspace: Workspace, user, payload: dict) -> dict:
    """Initialize a Paystack GHS top-up (card + mobile money) for the workspace Owner."""
    _require_wallet_manager(user, workspace)
    if not is_paystack_configured():
        raise CrmDomainError(
            'Paystack payment gateway is not configured. Supply PAYSTACK_SECRET_KEY to enable wallet top-ups.',
            status_code=503,
        )

    min_amount = get_min_topup_ghs()
    amount_ghs = _parse_positive_ghs_amount(payload.get('amount_ghs'), min_amount=min_amount)

    raw_channels = payload.get('channels')
    allowed_channels = {'card', 'mobile_money'}
    if raw_channels is None:
        channels = ['card', 'mobile_money']
    elif isinstance(raw_channels, list) and raw_channels:
        channels = []
        for ch in raw_channels:
            norm = str(ch or '').strip().lower()
            if norm not in allowed_channels:
                raise CrmDomainError(
                    'Supported Paystack channels are card and mobile_money.',
                    status_code=400,
                )
            if norm not in channels:
                channels.append(norm)
    else:
        raise CrmDomainError('channels must be a non-empty list.', status_code=400)

    wallet = get_or_create_wallet(workspace)
    reference = f'sms_{workspace.id}_{secrets.token_hex(8)}'
    amount_pesewas = int((amount_ghs * 100).quantize(Decimal('1')))
    app_base = (getattr(settings, 'APP_BASE_URL', 'http://localhost:5173') or '').rstrip('/')
    callback_url = f'{app_base}/{workspace.slug}/settings/sms-wallet?sms_topup_reference={reference}'

    try:
        init_res = initialize_paystack_transaction(
            email=user.email,
            amount_pesewas=amount_pesewas,
            reference=reference,
            callback_url=callback_url,
            channels=channels,
            metadata={
                'purpose': 'sms_wallet_topup',
                'workspace_id': workspace.id,
                'workspace_slug': workspace.slug,
                'user_id': user.id,
            },
        )
    except PaystackNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except PaystackError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    topup = SmsWalletTopUp.objects.create(
        workspace=workspace,
        wallet=wallet,
        initiated_by=user,
        reference=init_res['reference'],
        amount_ghs=amount_ghs,
        currency='GHS',
        channels=channels,
        status=SmsWalletTopUp.STATUS_PENDING,
        paystack_access_code=init_res['access_code'],
        paystack_authorization_url=init_res['authorization_url'],
    )

    return {
        'top_up': serialize_wallet_topup(topup),
        'authorization_url': topup.paystack_authorization_url,
        'reference': topup.reference,
    }


def apply_paystack_topup_success(
    *,
    reference: str,
    amount_pesewas: int,
    currency: str,
    payment_channel: str = '',
    transaction_id: str = '',
    actor_user=None,
    actor_label: str = 'Paystack',
) -> tuple[SmsWalletTopUp, bool]:
    """Idempotently credit SmsWallet for a verified Paystack charge.success event."""
    with transaction.atomic():
        topup = (
            SmsWalletTopUp.objects.select_for_update()
            .select_related('workspace', 'wallet')
            .filter(reference=reference)
            .first()
        )
        if topup is None:
            raise CrmDomainError('Top-up reference not found.', status_code=404)

        if topup.status == SmsWalletTopUp.STATUS_SUCCEEDED:
            return topup, False

        expected_pesewas = int((topup.amount_ghs * 100).quantize(Decimal('1')))
        if str(currency or '').upper() != 'GHS' or int(amount_pesewas) != expected_pesewas:
            topup.status = SmsWalletTopUp.STATUS_FAILED
            topup.failure_reason = 'Paystack amount or currency mismatch.'
            topup.save(update_fields=['status', 'failure_reason', 'updated_at'])
            raise CrmDomainError('Paystack payment amount or currency mismatch.', status_code=400)

        wallet = SmsWallet.objects.select_for_update().get(id=topup.wallet_id)
        balance_before = wallet.balance_ghs
        balance_after = (balance_before + topup.amount_ghs).quantize(Decimal('0.01'))
        wallet.balance_ghs = balance_after
        wallet.save(update_fields=['balance_ghs', 'updated_at'])

        now = timezone.now()
        topup.status = SmsWalletTopUp.STATUS_SUCCEEDED
        topup.payment_channel = (payment_channel or '').strip()[:32]
        topup.paystack_transaction_id = str(transaction_id or '')[:128]
        topup.paid_at = now
        topup.failure_reason = ''
        topup.save(
            update_fields=[
                'status',
                'payment_channel',
                'paystack_transaction_id',
                'paid_at',
                'failure_reason',
                'updated_at',
            ]
        )

        channel_note = f' via {topup.payment_channel}' if topup.payment_channel else ''
        SmsWalletTransaction.objects.create(
            workspace=topup.workspace,
            wallet=wallet,
            kind=SmsWalletTransaction.KIND_TOP_UP,
            amount_ghs=topup.amount_ghs,
            balance_before_ghs=balance_before,
            balance_after_ghs=balance_after,
            description=f'Paystack top-up{channel_note} ({topup.reference})',
            top_up=topup,
            actor_user=actor_user,
            created_at=now,
        )

        record_audit_event(
            workspace=topup.workspace,
            object_type='sms_wallet',
            object_id=wallet.id,
            record_label=f'{topup.workspace.name} SMS Wallet',
            action=AuditLog.ACTION_UPDATE,
            field_name='balance_ghs',
            previous_value=f'{balance_before:.2f}',
            new_value=f'{balance_after:.2f}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON if actor_user is not None else AuditLog.ACTOR_KIND_PROVIDER,
            actor_user=actor_user,
            actor_label='' if actor_user is not None else actor_label,
        )
        return topup, True


def verify_wallet_topup(workspace: Workspace, user, reference: str) -> dict:
    """Verify a Paystack top-up reference and credit the wallet if paid (Owner-only)."""
    _require_wallet_manager(user, workspace)
    clean_ref = (reference or '').strip()
    if not clean_ref:
        raise CrmDomainError('Top-up reference is required.', status_code=400)

    topup = SmsWalletTopUp.objects.filter(workspace=workspace, reference=clean_ref).first()
    if topup is None:
        raise CrmDomainError('SMS wallet top-up reference was not found.', status_code=404)

    if topup.status == SmsWalletTopUp.STATUS_SUCCEEDED:
        wallet = get_or_create_wallet(workspace)
        return {
            'top_up': serialize_wallet_topup(topup),
            'wallet': serialize_sms_wallet(wallet),
            'credited': False,
            'message': f'Top-up of GHS {topup.amount_ghs:.2f} was already applied.',
        }

    try:
        tx_data = verify_paystack_transaction(clean_ref)
    except PaystackNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except PaystackError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    tx_status = str(tx_data.get('status') or '').strip().lower()
    if tx_status == 'success':
        updated_topup, credited = apply_paystack_topup_success(
            reference=clean_ref,
            amount_pesewas=int(tx_data.get('amount') or 0),
            currency=str(tx_data.get('currency') or 'GHS'),
            payment_channel=str(tx_data.get('channel') or ''),
            transaction_id=str(tx_data.get('id') or ''),
            actor_user=user,
        )
        wallet = get_or_create_wallet(workspace)
        return {
            'top_up': serialize_wallet_topup(updated_topup),
            'wallet': serialize_sms_wallet(wallet),
            'credited': credited,
            'message': f'Added GHS {updated_topup.amount_ghs:.2f} to the SMS wallet.',
        }

    if tx_status in ('failed', 'abandoned', 'reversed'):
        topup.status = SmsWalletTopUp.STATUS_FAILED
        topup.failure_reason = str(tx_data.get('gateway_response') or tx_status)[:255]
        topup.save(update_fields=['status', 'failure_reason', 'updated_at'])

    wallet = get_or_create_wallet(workspace)
    return {
        'top_up': serialize_wallet_topup(topup),
        'wallet': serialize_sms_wallet(wallet),
        'credited': False,
        'message': f'Paystack transaction status is "{tx_status or "pending"}".',
    }


def handle_paystack_webhook(
    raw_body: bytes,
    signature_header: str,
    *,
    paystack_v2_signature_header: str = '',
) -> dict:
    """Handle verified Paystack webhook events for SMS wallet top-ups."""
    verify_paystack_webhook_signature(
        raw_body,
        signature_header,
        paystack_v2_signature_header=paystack_v2_signature_header,
    )

    try:
        payload = json_loads_object(raw_body)
    except ValueError as exc:
        raise CrmDomainError('Webhook body must be valid JSON.', status_code=400) from exc

    event_name = str(payload.get('event') or '').strip().lower()
    if event_name != 'charge.success':
        return {'ok': True, 'ignored': True, 'event': event_name}

    data = payload.get('data') or {}
    if not isinstance(data, dict):
        return {'ok': True, 'ignored': True, 'event': event_name}

    reference = str(data.get('reference') or '').strip()
    if not reference or not SmsWalletTopUp.objects.filter(reference=reference).exists():
        return {'ok': True, 'ignored': True, 'reason': 'not_sms_wallet_topup'}

    topup, credited = apply_paystack_topup_success(
        reference=reference,
        amount_pesewas=int(data.get('amount') or 0),
        currency=str(data.get('currency') or 'GHS'),
        payment_channel=str(data.get('channel') or ''),
        transaction_id=str(data.get('id') or ''),
        actor_label='Paystack Webhook',
    )
    return {
        'ok': True,
        'credited': credited,
        'reference': topup.reference,
        'status': topup.status,
    }


def json_loads_object(raw_body: bytes) -> dict:
    import json

    parsed = json.loads((raw_body or b'{}').decode('utf-8'))
    if not isinstance(parsed, dict):
        raise ValueError('JSON object expected')
    return parsed


def _parse_recipient_specs(raw_recipients) -> list[tuple[str, int]]:
    if not isinstance(raw_recipients, list) or not raw_recipients:
        raise CrmDomainError('Select at least one Contact or Lead recipient.', status_code=400)
    if len(raw_recipients) > 500:
        raise CrmDomainError('A single SMS send supports up to 500 recipients.', status_code=400)

    specs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in raw_recipients:
        if not isinstance(item, dict):
            raise CrmDomainError('Each recipient must be an object.', status_code=400)
        contact_id = item.get('contact_id')
        lead_id = item.get('lead_id')
        if contact_id not in (None, ''):
            obj_type = SmsMessage.RECIPIENT_CONTACT
            raw_id = contact_id
        elif lead_id not in (None, ''):
            obj_type = SmsMessage.RECIPIENT_LEAD
            raw_id = lead_id
        else:
            raw_type = str(item.get('object_type') or item.get('member_type') or item.get('type') or '').strip().lower()
            if raw_type in ('contact', 'contacts'):
                obj_type = SmsMessage.RECIPIENT_CONTACT
            elif raw_type in ('lead', 'leads'):
                obj_type = SmsMessage.RECIPIENT_LEAD
            else:
                raise CrmDomainError('Recipient type must be contact or lead.', status_code=400)
            raw_id = item.get('object_id') if item.get('object_id') is not None else item.get('target_id', item.get('id'))

        if raw_id in (None, '') or isinstance(raw_id, bool):
            raise CrmDomainError('Recipient ID is required.', status_code=400)
        try:
            pk = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise CrmDomainError('Recipient ID must be a positive integer.', status_code=400) from exc
        if pk <= 0:
            raise CrmDomainError('Recipient ID must be a positive integer.', status_code=400)

        key = (obj_type, pk)
        if key not in seen:
            seen.add(key)
            specs.append(key)
    return specs


def _resolve_sms_recipients(workspace: Workspace, user, specs: list[tuple[str, int]]) -> list[tuple[str, object]]:
    contact_ids = [pk for obj_type, pk in specs if obj_type == SmsMessage.RECIPIENT_CONTACT]
    lead_ids = [pk for obj_type, pk in specs if obj_type == SmsMessage.RECIPIENT_LEAD]

    contacts_by_id: dict[int, Contact] = {}
    leads_by_id: dict[int, Lead] = {}

    if contact_ids:
        if not _is_table_enabled(workspace, 'contact'):
            raise CrmDomainError('Contact table is not enabled in this workspace.', status_code=400)
        if user is not None and not user_has_object_right(user, workspace, 'contact', 'read'):
            raise CrmDomainError('Your role does not have read permission for Contact.', status_code=403)
        qs = Contact.objects.filter(workspace=workspace, id__in=contact_ids)
        if user is not None:
            qs = qs.filter(build_record_visibility_q(user, workspace))
        contacts_by_id = {c.id: c for c in qs}

    if lead_ids:
        if not _is_table_enabled(workspace, 'lead'):
            raise CrmDomainError('Lead table is not enabled in this workspace.', status_code=400)
        if user is not None and not user_has_object_right(user, workspace, 'lead', 'read'):
            raise CrmDomainError('Your role does not have read permission for Lead.', status_code=403)
        qs = Lead.objects.filter(workspace=workspace, id__in=lead_ids)
        if user is not None:
            qs = qs.filter(build_record_visibility_q(user, workspace))
        leads_by_id = {l.id: l for l in qs}

    resolved: list[tuple[str, object]] = []
    for obj_type, pk in specs:
        if obj_type == SmsMessage.RECIPIENT_CONTACT:
            rec = contacts_by_id.get(pk)
            if rec is None:
                raise CrmDomainError(f'Contact #{pk} was not found or is not visible to you.', status_code=404)
            resolved.append((obj_type, rec))
        else:
            rec = leads_by_id.get(pk)
            if rec is None:
                raise CrmDomainError(f'Lead #{pk} was not found or is not visible to you.', status_code=404)
            resolved.append((obj_type, rec))
    return resolved


def send_sms_to_recipients(
    *,
    workspace: Workspace,
    user,
    raw_recipients: list[dict],
    raw_message: str,
    campaign=None,
) -> dict:
    """Send SMS to consented Contact/Lead recipients using the workspace's approved Sender ID and prepaid wallet."""
    if user is not None and not _can_manage_sms_wallet(user, workspace):
        if not user_has_object_right(user, workspace, 'activity', 'create'):
            raise CrmDomainError(
                'Your role does not have permission to send SMS activities.',
                status_code=403,
            )

    if not is_arkesel_configured():
        raise CrmDomainError(
            'Arkesel SMS API is not configured. Supply ARKESEL_API_KEY before sending SMS.',
            status_code=503,
        )

    rate = get_configured_sms_rate_ghs()

    if not isinstance(raw_message, str) or not raw_message.strip():
        raise CrmDomainError('SMS message body is required.', status_code=400)
    clean_message = raw_message.strip()

    specs = _parse_recipient_specs(raw_recipients)
    resolved = _resolve_sms_recipients(workspace, user, specs)

    wallet = get_or_create_wallet(workspace)
    sender_id = (wallet.approved_sender_id or '').strip()
    if not sender_id:
        raise CrmDomainError(
            'An approved Sender ID is required before sending SMS. Submit one and wait for Arkesel approval.',
            status_code=409,
        )

    opt_out_text = get_effective_opt_out_text(wallet)
    final_body = append_opt_out_instructions(clean_message, opt_out_text)
    segments = calculate_sms_segments(final_body)
    rate_q = rate.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
    cost_per_recipient = (Decimal(segments) * rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    billable: list[tuple[str, object, str]] = []
    skipped_items: list[dict] = []

    for obj_type, rec in resolved:
        if not bool(getattr(rec, 'sms_consent', False)):
            skipped_items.append(
                {
                    'object_type': obj_type,
                    'object_id': rec.id,
                    'name': rec.name,
                    'phone': rec.phone,
                    'reason': 'no_sms_consent',
                    'detail': 'SMS consent is off.',
                }
            )
            continue
        norm_phone = normalize_phone_number(rec.phone)
        if not norm_phone:
            skipped_items.append(
                {
                    'object_type': obj_type,
                    'object_id': rec.id,
                    'name': rec.name,
                    'phone': rec.phone,
                    'reason': 'invalid_phone',
                    'detail': 'Missing or invalid phone number.',
                }
            )
            continue
        billable.append((obj_type, rec, norm_phone))

    total_required = (cost_per_recipient * len(billable)).quantize(Decimal('0.01'))

    # Phase 1: Atomic balance check & reservation inside select_for_update().
    # If balance cannot cover the send, refuse before any debit, skipped log, or provider call.
    reserved_entries: list[tuple[SmsMessage, object, str]] = []
    with transaction.atomic():
        locked_wallet = SmsWallet.objects.select_for_update().get(id=wallet.id)
        sender_id = (locked_wallet.approved_sender_id or '').strip()
        if not sender_id:
            raise CrmDomainError(
                'An approved Sender ID is required before sending SMS.',
                status_code=409,
            )
        if total_required > Decimal('0.00') and locked_wallet.balance_ghs < total_required:
            raise CrmDomainError(
                f'Insufficient SMS wallet balance. Required GHS {total_required:.2f}, '
                f'available GHS {locked_wallet.balance_ghs:.2f}. Top up the wallet to send.',
                status_code=402,
            )

        now = timezone.now()
        running_balance = locked_wallet.balance_ghs

        for item in skipped_items:
            if item['reason'] == 'no_sms_consent':
                SmsMessage.objects.create(
                    workspace=workspace,
                    wallet=locked_wallet,
                    campaign=campaign,
                    sent_by=user,
                    sender_id=sender_id,
                    recipient_object_type=item['object_type'],
                    recipient_object_id=item['object_id'],
                    recipient_name=item['name'][:255],
                    recipient_phone=(item['phone'] or '')[:64],
                    normalized_phone=normalize_phone_number(item['phone'])[:32],
                    message_body=clean_message,
                    final_body=final_body,
                    segment_count=segments,
                    rate_per_segment_ghs=rate_q,
                    cost_ghs=Decimal('0.00'),
                    status=SmsMessage.STATUS_SKIPPED_NO_CONSENT,
                    provider='arkesel',
                    error_message='Skipped because SMS consent is off.',
                    created_at=now,
                )

        for obj_type, rec, norm_phone in billable:
            bal_before = running_balance
            bal_after = (bal_before - cost_per_recipient).quantize(Decimal('0.01'))
            running_balance = bal_after

            sms_msg = SmsMessage.objects.create(
                workspace=workspace,
                wallet=locked_wallet,
                campaign=campaign,
                sent_by=user,
                sender_id=sender_id,
                recipient_object_type=obj_type,
                recipient_object_id=rec.id,
                recipient_name=rec.name[:255],
                recipient_phone=(rec.phone or '')[:64],
                normalized_phone=norm_phone[:32],
                message_body=clean_message,
                final_body=final_body,
                segment_count=segments,
                rate_per_segment_ghs=rate_q,
                cost_ghs=cost_per_recipient,
                status=SmsMessage.STATUS_PENDING,
                provider='arkesel',
                created_at=now,
            )

            SmsWalletTransaction.objects.create(
                workspace=workspace,
                wallet=locked_wallet,
                kind=SmsWalletTransaction.KIND_SMS_DEBIT,
                amount_ghs=-cost_per_recipient,
                balance_before_ghs=bal_before,
                balance_after_ghs=bal_after,
                description=f'SMS ({segments} seg) to {rec.name} ({norm_phone})',
                sms_message=sms_msg,
                actor_user=user,
                created_at=now,
            )
            reserved_entries.append((sms_msg, rec, obj_type))

        if running_balance != locked_wallet.balance_ghs:
            locked_wallet.balance_ghs = running_balance
            locked_wallet.save(update_fields=['balance_ghs', 'updated_at'])

    # Phase 2: Dispatch via Arkesel outside the DB lock; refund immediately on any failure.
    sent_items: list[dict] = []
    failed_items: list[dict] = []
    total_refunded = Decimal('0.00')
    created_activity_count = 0

    for sms_msg, rec, obj_type in reserved_entries:
        try:
            dispatch = send_arkesel_sms(
                sender_id=sender_id,
                message=final_body,
                recipients=[sms_msg.normalized_phone],
            )
        except ArkeselError as exc:
            err_text = str(exc)[:500]
            with transaction.atomic():
                locked_wallet = SmsWallet.objects.select_for_update().get(id=wallet.id)
                bal_before = locked_wallet.balance_ghs
                bal_after = (bal_before + sms_msg.cost_ghs).quantize(Decimal('0.01'))
                locked_wallet.balance_ghs = bal_after
                locked_wallet.save(update_fields=['balance_ghs', 'updated_at'])

                SmsWalletTransaction.objects.create(
                    workspace=workspace,
                    wallet=locked_wallet,
                    kind=SmsWalletTransaction.KIND_SMS_REFUND,
                    amount_ghs=sms_msg.cost_ghs,
                    balance_before_ghs=bal_before,
                    balance_after_ghs=bal_after,
                    description=f'Refund failed SMS to {rec.name} ({sms_msg.normalized_phone})',
                    sms_message=sms_msg,
                    actor_user=user,
                )
                sms_msg.status = SmsMessage.STATUS_FAILED
                sms_msg.error_message = err_text
                sms_msg.save(update_fields=['status', 'error_message'])

            total_refunded += sms_msg.cost_ghs
            failed_items.append(
                {
                    'sms_message_id': sms_msg.id,
                    'object_type': obj_type,
                    'object_id': rec.id,
                    'name': rec.name,
                    'phone': sms_msg.normalized_phone,
                    'error': err_text,
                }
            )
            continue

        sent_at = timezone.now()
        provider_msg_id = str(dispatch.get('provider_message_id') or '')[:128]
        with transaction.atomic():
            sms_msg.status = SmsMessage.STATUS_SENT
            sms_msg.provider_message_id = provider_msg_id
            sms_msg.sent_at = sent_at
            sms_msg.save(update_fields=['status', 'provider_message_id', 'sent_at'])

            act = Activity.objects.create(
                workspace=workspace,
                activity_type=Activity.TYPE_SMS,
                target_object_type=obj_type,
                target_object_id=rec.id,
                summary=f'SMS from {sender_id} to {sms_msg.normalized_phone}',
                is_completed=True,
                assignee=user,
                owner=getattr(rec, 'owner', None) or user,
                visibility=getattr(rec, 'visibility', Activity.VISIBILITY_WORKSPACE) or Activity.VISIBILITY_WORKSPACE,
                shared_role=getattr(rec, 'shared_role', None),
                created_by=user,
                sms_sender_id=sender_id,
                sms_to_phone=sms_msg.normalized_phone,
                sms_body=final_body,
                sms_segments=segments,
                sms_cost_ghs=sms_msg.cost_ghs,
                sms_provider='arkesel',
                sms_status=SmsMessage.STATUS_SENT,
                sms_message=sms_msg,
                sent_at=sent_at,
            )

            record_audit_event(
                workspace=workspace,
                object_type=obj_type,
                object_id=rec.id,
                record_label=rec.name,
                action=AuditLog.ACTION_CREATE,
                field_name='sms_sent',
                previous_value=None,
                new_value=f'{sender_id} -> {sms_msg.normalized_phone} (GHS {sms_msg.cost_ghs:.2f})',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
                record=rec,
            )
            created_activity_count += 1

        sent_items.append(
            {
                'sms_message_id': sms_msg.id,
                'activity_id': act.id,
                'object_type': obj_type,
                'object_id': rec.id,
                'name': rec.name,
                'phone': sms_msg.normalized_phone,
                'cost_ghs': f'{sms_msg.cost_ghs:.2f}',
                'provider_message_id': provider_msg_id,
            }
        )

    if created_activity_count > 0:
        invalidate_workspace_cache(
            workspace.id,
            domains=[DOMAIN_RECORDS],
        )

    wallet.refresh_from_db()
    net_charged = (total_required - total_refunded).quantize(Decimal('0.01'))

    return {
        'wallet': serialize_sms_wallet(wallet),
        'sender_id': sender_id,
        'final_body': final_body,
        'segment_count': segments,
        'rate_per_segment_ghs': f'{rate:.4f}'.rstrip('0').rstrip('.'),
        'cost_per_recipient_ghs': f'{cost_per_recipient:.2f}',
        'reserved_ghs': f'{total_required:.2f}',
        'refunded_ghs': f'{total_refunded:.2f}',
        'net_charged_ghs': f'{net_charged:.2f}',
        'sent_count': len(sent_items),
        'skipped_count': len(skipped_items),
        'failed_count': len(failed_items),
        'sent': sent_items,
        'skipped': skipped_items,
        'failed': failed_items,
        'message': (
            f'Sent {len(sent_items)} SMS'
            + (f', skipped {len(skipped_items)}' if skipped_items else '')
            + (f', failed {len(failed_items)} (refunded)' if failed_items else '')
            + f'. Net charge: GHS {net_charged:.2f}.'
        ),
    }


def _extract_first_str(mapping: dict, *keys: str) -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return str(val).strip()
    return ''


def _resolve_strict_opt_out_workspaces(
    *,
    provider_message_id: str,
    workspace_slug: str,
    sender_id: str,
    normalized_phone: str,
) -> list[Workspace]:
    """Strictly resolve target workspace(s) for an opt-out webhook without cross-tenant leakage."""
    if provider_message_id:
        msg = (
            SmsMessage.objects.select_related('workspace')
            .filter(provider_message_id=provider_message_id)
            .first()
        )
        if msg is not None:
            return [msg.workspace]

    if workspace_slug:
        ws = Workspace.objects.filter(slug=workspace_slug).first()
        if ws is not None:
            return [ws]
        return []

    if sender_id:
        wallets = list(
            SmsWallet.objects.select_related('workspace')
            .filter(approved_sender_id__iexact=sender_id)
        )
        if len(wallets) == 1:
            return [wallets[0].workspace]
        if len(wallets) > 1 and normalized_phone:
            ws_ids = list(
                SmsMessage.objects.filter(
                    sender_id__iexact=sender_id,
                    normalized_phone=normalized_phone,
                )
                .values_list('workspace_id', flat=True)
                .distinct()
            )
            if ws_ids:
                return list(Workspace.objects.filter(id__in=ws_ids))
        elif normalized_phone:
            ws_ids = list(
                SmsMessage.objects.filter(
                    sender_id__iexact=sender_id,
                    normalized_phone=normalized_phone,
                )
                .values_list('workspace_id', flat=True)
                .distinct()
            )
            if ws_ids:
                return list(Workspace.objects.filter(id__in=ws_ids))

    return []


def _apply_opt_out_in_workspace(
    workspace: Workspace,
    *,
    normalized_phone: str,
    actor_label: str,
) -> int:
    """Turn off sms_consent on matching Contact and Lead records in one workspace and write AuditLog."""
    updated = 0
    digits = ''.join(ch for ch in normalized_phone if ch.isdigit())
    suffix_hint = digits[-4:] if len(digits) >= 4 else ''

    with transaction.atomic():
        contacts_qs = Contact.objects.filter(
            workspace=workspace,
            sms_consent=True,
        )
        if suffix_hint:
            contacts_qs = contacts_qs.filter(phone__icontains=suffix_hint)
        contacts = contacts_qs.select_for_update()
        for contact in contacts:
            if normalize_phone_number(contact.phone) != normalized_phone:
                continue
            contact.sms_consent = False
            contact.save(update_fields=['sms_consent', 'updated_at'])
            record_audit_event(
                workspace=workspace,
                object_type='contact',
                object_id=contact.id,
                record_label=contact.name,
                action=AuditLog.ACTION_UPDATE,
                field_name='sms_consent',
                previous_value=True,
                new_value=False,
                actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
                actor_label=actor_label,
                record=contact,
            )
            updated += 1

        if _is_table_enabled(workspace, 'lead'):
            leads_qs = Lead.objects.filter(
                workspace=workspace,
                sms_consent=True,
            )
            if suffix_hint:
                leads_qs = leads_qs.filter(phone__icontains=suffix_hint)
            leads = leads_qs.select_for_update()
            for lead in leads:
                if normalize_phone_number(lead.phone) != normalized_phone:
                    continue
                lead.sms_consent = False
                lead.save(update_fields=['sms_consent', 'updated_at'])
                record_audit_event(
                    workspace=workspace,
                    object_type='lead',
                    object_id=lead.id,
                    record_label=lead.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='sms_consent',
                    previous_value=True,
                    new_value=False,
                    actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
                    actor_label=actor_label,
                    record=lead,
                )
                updated += 1

    if updated > 0:
        invalidate_workspace_cache(workspace.id, domains=[DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS])
    return updated


def _handle_inbound_sms_reply(merged: dict, inbound_text: str) -> dict:
    """Log non-opt-out inbound SMS replies onto matching Contacts/open Leads when inbound_shortcode is provisioned."""
    raw_from = _extract_first_str(merged, 'phone', 'msisdn', 'from', 'sender_phone', 'number')
    from_phone = normalize_phone_number(raw_from)
    if not from_phone:
        return {'ok': True, 'handled': 'inbound_sms_ignored_invalid_phone', 'logged_count': 0}

    shortcode = _extract_first_str(
        merged,
        'shortcode',
        'inbound_shortcode',
        'to',
        'to_number',
        'destination',
        'recipient',
    )
    workspace_slug = _extract_first_str(merged, 'workspace_slug')

    wallets_qs = SmsWallet.objects.select_related('workspace').exclude(inbound_shortcode='')
    if workspace_slug:
        wallets_qs = wallets_qs.filter(workspace__slug=workspace_slug)
    if shortcode:
        clean_sc = re.sub(r'\s+', '', shortcode)
        wallets = list(wallets_qs.filter(inbound_shortcode__iexact=clean_sc))
    else:
        return {'ok': True, 'handled': 'inbound_sms_ignored_unscoped', 'logged_count': 0}

    if not wallets:
        return {'ok': True, 'handled': 'inbound_sms_ignored_unscoped', 'logged_count': 0}

    ext_id = _extract_first_str(merged, 'provider_message_id', 'message_id', 'sms_id', 'id')[:255]
    digits = ''.join(ch for ch in from_phone if ch.isdigit())
    suffix_hint = digits[-2:] if len(digits) >= 4 else ''
    received_at = timezone.now()
    total_logged = 0

    for wallet in wallets:
        ws = wallet.workspace
        targets: list[tuple[str, object]] = []
        contacts_qs = Contact.objects.filter(workspace=ws).exclude(phone='').select_related('owner', 'shared_role')
        if suffix_hint:
            contacts_qs = contacts_qs.filter(phone__icontains=suffix_hint)
        for contact in contacts_qs:
            if normalize_phone_number(contact.phone) == from_phone:
                targets.append(('contact', contact))

        if _is_table_enabled(ws, 'lead'):
            leads_qs = Lead.objects.filter(workspace=ws, status=Lead.STATUS_OPEN).exclude(phone='').select_related('owner', 'shared_role')
            if suffix_hint:
                leads_qs = leads_qs.filter(phone__icontains=suffix_hint)
            for lead in leads_qs:
                if normalize_phone_number(lead.phone) == from_phone:
                    targets.append(('lead', lead))

        if not targets:
            continue

        ws_logged = 0
        for target_type, rec in targets:
            if ext_id and Activity.objects.filter(
                workspace=ws,
                activity_type=Activity.TYPE_SMS,
                sms_direction='inbound',
                target_object_type=target_type,
                target_object_id=rec.id,
                external_message_id=ext_id,
            ).exists():
                continue
            try:
                with transaction.atomic():
                    Activity.objects.create(
                        workspace=ws,
                        activity_type=Activity.TYPE_SMS,
                        target_object_type=target_type,
                        target_object_id=rec.id,
                        summary=f'Inbound SMS from {from_phone}: {inbound_text[:160]}',
                        is_completed=True,
                        owner=getattr(rec, 'owner', None),
                        visibility=getattr(rec, 'visibility', Activity.VISIBILITY_WORKSPACE) or Activity.VISIBILITY_WORKSPACE,
                        shared_role=getattr(rec, 'shared_role', None),
                        external_message_id=ext_id,
                        sent_at=received_at,
                        sms_sender_id=wallet.inbound_shortcode[:11],
                        sms_direction='inbound',
                        sms_from_phone=from_phone,
                        sms_to_phone=wallet.inbound_shortcode,
                        sms_body=inbound_text,
                        sms_provider='arkesel',
                        sms_status='received',
                    )
                    ws_logged += 1
            except IntegrityError:
                continue

        if ws_logged > 0:
            total_logged += ws_logged
            invalidate_workspace_cache(ws.id, domains=[DOMAIN_RECORDS])

    return {
        'ok': True,
        'handled': 'inbound_sms',
        'logged_count': total_logged,
        'from_phone': from_phone,
    }


def handle_arkesel_webhook(raw_body: bytes, signature_header: str) -> dict:
    """Verify and process Arkesel SMS opt-out and Sender ID approval webhook callbacks."""
    verify_arkesel_webhook_signature(raw_body, signature_header)

    try:
        payload = json_loads_object(raw_body)
    except ValueError as exc:
        raise CrmDomainError('Webhook body must be valid JSON.', status_code=400) from exc

    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    merged = {**payload, **data}

    event_name = _extract_first_str(merged, 'event', 'type', 'webhook_event').lower()
    status_val = _extract_first_str(merged, 'status', 'approval_status').lower()

    # 1. Sender ID approval/rejection callback
    is_sender_event = (
        event_name in ('sender_id.approved', 'sender_id.rejected', 'sender_id_approved', 'sender_id_rejected', 'sender_id.reviewed')
        or (
            bool(_extract_first_str(merged, 'sender_id'))
            and status_val in ('approved', 'rejected')
            and not _extract_first_str(merged, 'phone', 'msisdn', 'recipient')
        )
    )
    if is_sender_event:
        sender_id_val = _extract_first_str(merged, 'sender_id', 'sender')
        provider_ref = _extract_first_str(merged, 'provider_ref', 'reference', 'id')
        workspace_slug = _extract_first_str(merged, 'workspace_slug')
        reason = _extract_first_str(merged, 'reason', 'rejection_reason', 'message')
        approved = event_name.endswith('approved') or status_val == 'approved'

        wallet = None
        if provider_ref:
            wallet = SmsWallet.objects.select_related('workspace').filter(
                pending_sender_id_provider_ref=provider_ref
            ).first()
        if wallet is None and workspace_slug:
            wallet = SmsWallet.objects.select_related('workspace').filter(
                workspace__slug=workspace_slug
            ).first()
        if wallet is None and sender_id_val:
            matches = list(
                SmsWallet.objects.select_related('workspace').filter(
                    pending_sender_id__iexact=sender_id_val,
                    pending_sender_id_status=SmsWallet.PENDING_STATUS_PENDING,
                )
            )
            if len(matches) == 1:
                wallet = matches[0]

        if wallet is None:
            return {'ok': True, 'handled': 'sender_id_ignored_unscoped'}

        updated_wallet = resolve_sender_id_review(
            wallet.workspace,
            approved=approved,
            reason=reason,
            sender_id=sender_id_val,
            actor_label='Arkesel Sender ID webhook',
            actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
        )
        return {
            'ok': True,
            'handled': 'sender_id_review',
            'workspace': wallet.workspace.slug,
            'approved_sender_id': updated_wallet.approved_sender_id,
            'pending_sender_id_status': updated_wallet.pending_sender_id_status,
        }

    # 2. Opt-out event (explicit opt-out webhook or inbound STOP/UNSUBSCRIBE reply)
    inbound_text = _extract_first_str(merged, 'message', 'text', 'body', 'keyword')
    is_opt_out = (
        event_name in ('opt_out', 'opt-out', 'sms.opt_out', 'unsubscribe', 'opted_out')
        or status_val in ('opt_out', 'opt-out', 'unsubscribed', 'opted_out')
        or (
            event_name in ('inbound_sms', 'sms.inbound', 'mo_sms', '')
            and bool(inbound_text)
            and bool(_OPT_OUT_KEYWORD_RE.search(inbound_text))
        )
    )
    if not is_opt_out:
        # 3. Non-opt-out inbound SMS reply onto matched Contacts/open Leads when inbound_shortcode is provisioned
        if event_name in ('inbound_sms', 'sms.inbound', 'mo_sms', '') and inbound_text:
            return _handle_inbound_sms_reply(merged, inbound_text)
        return {'ok': True, 'ignored': True, 'event': event_name or status_val or 'unknown'}

    raw_phone = _extract_first_str(merged, 'phone', 'msisdn', 'recipient', 'from', 'sender_phone', 'number')
    normalized_phone = normalize_phone_number(raw_phone)
    if not normalized_phone:
        return {'ok': True, 'handled': 'opt_out_ignored_invalid_phone', 'updated_count': 0}

    provider_message_id = _extract_first_str(merged, 'provider_message_id', 'message_id', 'sms_id')
    workspace_slug = _extract_first_str(merged, 'workspace_slug')
    sender_id_val = _extract_first_str(merged, 'sender_id', 'sender', 'to_sender')

    workspaces = _resolve_strict_opt_out_workspaces(
        provider_message_id=provider_message_id,
        workspace_slug=workspace_slug,
        sender_id=sender_id_val,
        normalized_phone=normalized_phone,
    )
    if not workspaces:
        return {
            'ok': True,
            'handled': 'opt_out_ignored_unscoped',
            'scoped': False,
            'updated_count': 0,
        }

    source_detail = f'Arkesel SMS opt-out ({sender_id_val or provider_message_id or "webhook"})'
    total_updated = 0
    for ws in workspaces:
        total_updated += _apply_opt_out_in_workspace(
            ws,
            normalized_phone=normalized_phone,
            actor_label=source_detail[:255],
        )

    return {
        'ok': True,
        'handled': 'opt_out',
        'scoped': True,
        'updated_count': total_updated,
        'normalized_phone': normalized_phone,
    }
