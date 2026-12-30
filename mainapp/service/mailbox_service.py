import base64
from datetime import timedelta
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.mailbox_providers import (
    MailboxNotConfiguredError,
    MailboxProviderError,
    MailboxReconnectRequiredError,
    build_mailbox_authorization_url,
    exchange_mailbox_oauth_callback,
    fetch_mailbox_messages_for_sync,
    has_read_scope,
    is_mailbox_provider_configured,
    normalize_mailbox_mode,
    refresh_mailbox_access_token,
    revoke_mailbox_token,
    send_mailbox_email,
)
from ..models import Activity, AuditLog, Contact, Lead, MailboxConnection, Workspace, WorkspaceTable
from .audit_service import record_audit_event
from .cache_service import invalidate_workspace_cache
from .role_service import build_record_visibility_q, user_has_object_right

MAX_EMAIL_RECIPIENTS = 25
MAX_EMAIL_SUBJECT_LENGTH = 255
MAX_EMAIL_BODY_LENGTH = 20000
SYNC_LOOKBACK_DAYS = 7
SYNC_MAX_MESSAGES = 50
BACKGROUND_SYNC_COOLDOWN_SECONDS = 60


def _get_fernet() -> Fernet:
    configured_key = (getattr(settings, 'MAILBOX_TOKEN_ENCRYPTION_KEY', '') or '').strip()
    if configured_key:
        return Fernet(configured_key.encode('utf-8'))
    digest = hashlib.sha256(
        f'jojocrm-mailbox-token:{settings.SECRET_KEY}'.encode('utf-8')
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_mailbox_token(raw_token: str) -> str:
    if not raw_token:
        return ''
    return _get_fernet().encrypt(raw_token.encode('utf-8')).decode('ascii')


def decrypt_mailbox_token(encrypted_token: str) -> str:
    if not encrypted_token:
        return ''
    try:
        return _get_fernet().decrypt(encrypted_token.encode('ascii')).decode('utf-8')
    except (InvalidToken, ValueError, TypeError) as exc:
        raise MailboxReconnectRequiredError(
            'Stored mailbox credentials could not be decrypted. Please reconnect your mailbox in Settings.'
        ) from exc


def serialize_mailbox_connection(user) -> dict:
    """Serialize a user's mailbox connection summary without ever exposing tokens."""
    if user is None or not getattr(user, 'id', None):
        return {'connected': False, 'provider': None}

    conn = getattr(user, 'mailbox_connection', None)
    if conn is None:
        conn = MailboxConnection.objects.filter(user_id=user.id).first()
    if conn is None:
        return {'connected': False, 'provider': None}

    is_connected = conn.status == MailboxConnection.STATUS_CONNECTED
    return {
        'connected': is_connected,
        'provider': conn.provider,
        'status': conn.status,
        'email': conn.email,
        'mode': conn.mode,
        'has_read_scope': has_read_scope(conn.provider, conn.granted_scopes),
        'last_error': conn.last_error or '',
        'last_sync_error': conn.last_sync_error or '',
        'connected_at': conn.connected_at.isoformat() if conn.connected_at else None,
        'last_sent_at': conn.last_sent_at.isoformat() if conn.last_sent_at else None,
        'last_synced_at': conn.last_synced_at.isoformat() if conn.last_synced_at else None,
    }


def get_mailbox_status_payload(user) -> dict:
    return {
        'mailbox_connection': serialize_mailbox_connection(user),
        'providers': {
            MailboxConnection.PROVIDER_GOOGLE: {
                'configured': is_mailbox_provider_configured(MailboxConnection.PROVIDER_GOOGLE),
            },
            MailboxConnection.PROVIDER_MICROSOFT: {
                'configured': is_mailbox_provider_configured(MailboxConnection.PROVIDER_MICROSOFT),
            },
        },
    }


def connect_mailbox_from_callback(request, user, provider: str) -> MailboxConnection:
    token_data = exchange_mailbox_oauth_callback(request, provider, expected_user_id=user.id)
    now = timezone.now()
    expires_at = now + timedelta(seconds=int(token_data.get('expires_in') or 3600))

    previous_provider = None
    previous_token_to_revoke = ''

    with transaction.atomic():
        existing = MailboxConnection.objects.select_for_update().filter(user=user).first()
        if existing is not None:
            previous_provider = existing.provider
            if (
                existing.provider != provider
                or existing.email.lower() != token_data['email'].lower()
            ):
                try:
                    previous_token_to_revoke = decrypt_mailbox_token(
                        existing.encrypted_refresh_token or existing.encrypted_access_token
                    )
                except MailboxReconnectRequiredError:
                    previous_token_to_revoke = ''

        encrypted_access = encrypt_mailbox_token(token_data['access_token'])
        raw_refresh = token_data.get('refresh_token') or ''
        if raw_refresh:
            encrypted_refresh = encrypt_mailbox_token(raw_refresh)
        elif existing is not None and existing.provider == provider and existing.email.lower() == token_data['email'].lower():
            encrypted_refresh = existing.encrypted_refresh_token
        else:
            encrypted_refresh = ''

        requested_mode = normalize_mailbox_mode(token_data.get('mode'))
        if existing is None:
            conn = MailboxConnection.objects.create(
                user=user,
                workspace=user.workspace,
                provider=provider,
                mode=requested_mode,
                status=MailboxConnection.STATUS_CONNECTED,
                email=token_data['email'],
                provider_account_id=token_data['provider_account_id'],
                granted_scopes=token_data['scope'],
                encrypted_access_token=encrypted_access,
                encrypted_refresh_token=encrypted_refresh,
                token_expires_at=expires_at,
                last_error='',
                last_sync_error='',
                sync_started_at=now if requested_mode == MailboxConnection.MODE_TWO_WAY else None,
            )
            action = AuditLog.ACTION_CREATE
            previous_value = None
        else:
            account_changed = (
                existing.provider != provider
                or existing.email.lower() != token_data['email'].lower()
            )
            previous_value = f'{existing.provider}:{existing.email}'
            existing.workspace = user.workspace
            existing.provider = provider
            existing.mode = requested_mode
            existing.status = MailboxConnection.STATUS_CONNECTED
            existing.email = token_data['email']
            existing.provider_account_id = token_data['provider_account_id']
            existing.granted_scopes = token_data['scope']
            existing.encrypted_access_token = encrypted_access
            existing.encrypted_refresh_token = encrypted_refresh
            existing.token_expires_at = expires_at
            existing.last_error = ''
            existing.last_sync_error = ''
            if account_changed:
                existing.sync_cursor = ''
                existing.last_synced_at = None
                existing.sync_started_at = (
                    now if requested_mode == MailboxConnection.MODE_TWO_WAY else None
                )
            elif requested_mode == MailboxConnection.MODE_TWO_WAY and existing.sync_started_at is None:
                existing.sync_started_at = now
            existing.save()
            conn = existing
            action = AuditLog.ACTION_UPDATE

        record_audit_event(
            workspace=user.workspace,
            object_type='mailbox_connection',
            object_id=conn.id,
            record_label=conn.email,
            action=action,
            field_name='mailbox_connection',
            previous_value=previous_value,
            new_value=f'{conn.provider}:{conn.email}',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    if previous_token_to_revoke and previous_provider:
        revoke_mailbox_token(previous_provider, previous_token_to_revoke)

    invalidate_workspace_cache(user.workspace_id)
    return conn


def disconnect_mailbox(user) -> bool:
    token_to_revoke = ''
    provider_to_revoke = ''

    with transaction.atomic():
        conn = MailboxConnection.objects.select_for_update().filter(user=user).first()
        if conn is None:
            return False

        provider_to_revoke = conn.provider
        try:
            token_to_revoke = decrypt_mailbox_token(
                conn.encrypted_refresh_token or conn.encrypted_access_token
            )
        except MailboxReconnectRequiredError:
            token_to_revoke = ''

        conn_id = conn.id
        conn_email = conn.email
        conn.delete()

        record_audit_event(
            workspace=user.workspace,
            object_type='mailbox_connection',
            object_id=conn_id,
            record_label=conn_email,
            action=AuditLog.ACTION_DELETE,
            field_name='mailbox_connection',
            previous_value=f'{provider_to_revoke}:{conn_email}',
            new_value='Disconnected',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    if token_to_revoke and provider_to_revoke:
        revoke_mailbox_token(provider_to_revoke, token_to_revoke)

    invalidate_workspace_cache(user.workspace_id)
    return True


def _parse_email_list(raw_value, *, field_label: str, required: bool = False) -> list[str]:
    if raw_value is None or raw_value == '':
        items: list[str] = []
    elif isinstance(raw_value, str):
        items = [part.strip() for part in raw_value.split(',') if part.strip()]
    elif isinstance(raw_value, list):
        items = []
        for entry in raw_value:
            if not isinstance(entry, str):
                raise CrmDomainError(f'{field_label} must contain email addresses.', status_code=400)
            cleaned = entry.strip()
            if cleaned:
                items.append(cleaned)
    else:
        raise CrmDomainError(f'{field_label} must be a list or comma-separated string.', status_code=400)

    normalized: list[str] = []
    for addr in items:
        lowered = addr.lower()
        try:
            validate_email(lowered)
        except ValidationError as exc:
            raise CrmDomainError(f'Invalid email address in {field_label}: {addr}', status_code=400) from exc
        if lowered not in normalized:
            normalized.append(lowered)

    if required and not normalized:
        raise CrmDomainError(f'At least one recipient is required in {field_label}.', status_code=400)

    return normalized


def _mark_connection_needs_reconnect(conn_id: int, user, error_message: str) -> None:
    with transaction.atomic():
        locked = MailboxConnection.objects.select_for_update().filter(pk=conn_id).first()
        if locked is None:
            return
        previous_status = locked.status
        locked.status = MailboxConnection.STATUS_NEEDS_RECONNECT
        locked.encrypted_access_token = ''
        locked.token_expires_at = None
        locked.last_error = (error_message or 'Reconnect required.')[:255]
        locked.save(
            update_fields=[
                'status',
                'encrypted_access_token',
                'token_expires_at',
                'last_error',
                'updated_at',
            ]
        )
        record_audit_event(
            workspace=user.workspace,
            object_type='mailbox_connection',
            object_id=locked.id,
            record_label=locked.email,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=previous_status,
            new_value=MailboxConnection.STATUS_NEEDS_RECONNECT,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )
    invalidate_workspace_cache(user.workspace_id)


def send_email_from_record(
    workspace: Workspace,
    user,
    object_type: str,
    record_id: int,
    payload: dict,
) -> dict:
    from .crm_service import (
        _resolve_activity_target,
        ensure_object_permission,
        get_record_label,
        resolve_object_key,
        serialize_crm_record,
    )

    canonical_target = resolve_object_key(object_type, workspace=workspace)
    if canonical_target not in Activity.VALID_TARGET_OBJECTS:
        raise CrmDomainError(
            f'Emails can only be sent from CRM records ({", ".join(Activity.VALID_TARGET_OBJECTS)}).',
            status_code=400,
        )

    ensure_object_permission(user, workspace, 'activity', 'create')
    target_type, target_id, target_record = _resolve_activity_target(
        workspace,
        user,
        canonical_target,
        record_id,
    )

    to_emails = _parse_email_list(payload.get('to'), field_label='To', required=True)
    raw_cc = _parse_email_list(payload.get('cc'), field_label='CC', required=False)
    raw_bcc = _parse_email_list(payload.get('bcc'), field_label='BCC', required=False)

    seen = set(to_emails)
    cc_emails = [addr for addr in raw_cc if addr not in seen and not seen.add(addr)]
    bcc_emails = [addr for addr in raw_bcc if addr not in seen and not seen.add(addr)]

    if len(seen) > MAX_EMAIL_RECIPIENTS:
        raise CrmDomainError(
            f'A record email can be sent to at most {MAX_EMAIL_RECIPIENTS} recipients total.',
            status_code=400,
        )

    raw_subject = payload.get('subject')
    if not isinstance(raw_subject, str) or not raw_subject.strip():
        raise CrmDomainError('Email subject is required.', status_code=400)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_subject):
        raise CrmDomainError('Email subject cannot contain line breaks or control characters.', status_code=400)
    subject = raw_subject.strip()
    if len(subject) > MAX_EMAIL_SUBJECT_LENGTH:
        raise CrmDomainError(
            f'Email subject cannot exceed {MAX_EMAIL_SUBJECT_LENGTH} characters.',
            status_code=400,
        )

    raw_body = payload.get('body')
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise CrmDomainError('Email body is required.', status_code=400)
    body = raw_body.strip()
    if len(body) > MAX_EMAIL_BODY_LENGTH:
        raise CrmDomainError(
            f'Email body cannot exceed {MAX_EMAIL_BODY_LENGTH} characters.',
            status_code=400,
        )

    conn = MailboxConnection.objects.filter(user=user).first()
    if conn is None:
        raise CrmDomainError(
            'Connect a Google or Microsoft mailbox in Settings before sending email.',
            status_code=400,
        )
    if conn.status != MailboxConnection.STATUS_CONNECTED:
        raise CrmDomainError(
            'Your mailbox connection expired or was revoked. Reconnect it in Settings before sending email.',
            status_code=400,
        )

    try:
        access_token = decrypt_mailbox_token(conn.encrypted_access_token)
        refresh_token = decrypt_mailbox_token(conn.encrypted_refresh_token)
        now = timezone.now()
        needs_refresh = (
            not access_token
            or conn.token_expires_at is None
            or conn.token_expires_at <= now + timedelta(seconds=60)
        )
        if needs_refresh:
            refreshed = refresh_mailbox_access_token(
                conn.provider,
                refresh_token,
                mode=conn.mode,
            )
            access_token = refreshed['access_token']
            new_refresh = refreshed['refresh_token']
            new_expires_at = timezone.now() + timedelta(seconds=int(refreshed['expires_in']))
            MailboxConnection.objects.filter(pk=conn.pk).update(
                encrypted_access_token=encrypt_mailbox_token(access_token),
                encrypted_refresh_token=encrypt_mailbox_token(new_refresh),
                token_expires_at=new_expires_at,
                updated_at=timezone.now(),
            )

        external_message_id = send_mailbox_email(
            provider=conn.provider,
            access_token=access_token,
            from_email=conn.email,
            to_emails=to_emails,
            cc_emails=cc_emails,
            bcc_emails=bcc_emails,
            subject=subject,
            body=body,
        )
    except MailboxNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except MailboxReconnectRequiredError as exc:
        _mark_connection_needs_reconnect(conn.id, user, str(exc))
        raise CrmDomainError(str(exc), status_code=401) from exc
    except MailboxProviderError as exc:
        raise CrmDomainError(str(exc), status_code=502) from exc

    sent_at = timezone.now()
    summary_text = f"{subject}\nTo: {', '.join(to_emails)}"
    with transaction.atomic():
        activity = Activity.objects.create(
            workspace=workspace,
            owner=getattr(target_record, 'owner', None) or user,
            created_by=user,
            visibility=getattr(target_record, 'visibility', Activity.VISIBILITY_WORKSPACE),
            shared_role=getattr(target_record, 'shared_role', None),
            activity_type=Activity.TYPE_EMAIL,
            target_object_type=target_type,
            target_object_id=target_id,
            summary=summary_text,
            is_completed=True,
            assignee=user,
            email_subject=subject,
            email_from=conn.email,
            email_to=to_emails,
            email_cc=cc_emails,
            email_bcc=bcc_emails,
            email_body=body,
            email_provider=conn.provider,
            email_direction='outbound',
            external_message_id=external_message_id,
            sent_at=sent_at,
        )
        MailboxConnection.objects.filter(pk=conn.pk).update(
            last_sent_at=sent_at,
            last_error='',
            updated_at=sent_at,
        )
        record_audit_event(
            workspace=workspace,
            object_type='activity',
            object_id=activity.id,
            record_label=get_record_label(activity, 'activity'),
            action=AuditLog.ACTION_CREATE,
            field_name='email_sent',
            previous_value=None,
            new_value=f"{conn.email} -> {', '.join(to_emails)}",
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record_owner=activity.owner,
            record_shared_role=activity.shared_role,
        )

    invalidate_workspace_cache(workspace.id)
    return serialize_crm_record(activity, 'activity', user=user, workspace=workspace)


def _ensure_valid_access_token(conn: MailboxConnection) -> str:
    access_token = decrypt_mailbox_token(conn.encrypted_access_token)
    refresh_token = decrypt_mailbox_token(conn.encrypted_refresh_token)
    now = timezone.now()
    needs_refresh = (
        not access_token
        or conn.token_expires_at is None
        or conn.token_expires_at <= now + timedelta(seconds=60)
    )
    if needs_refresh:
        refreshed = refresh_mailbox_access_token(
            conn.provider,
            refresh_token,
            mode=conn.mode,
        )
        access_token = refreshed['access_token']
        new_refresh = refreshed['refresh_token']
        new_expires_at = timezone.now() + timedelta(seconds=int(refreshed['expires_in']))
        MailboxConnection.objects.filter(pk=conn.pk).update(
            encrypted_access_token=encrypt_mailbox_token(access_token),
            encrypted_refresh_token=encrypt_mailbox_token(new_refresh),
            token_expires_at=new_expires_at,
            updated_at=timezone.now(),
        )
    return access_token


def update_mailbox_mode(request, user, raw_mode: str) -> dict:
    if raw_mode not in (
        MailboxConnection.MODE_SEND_ONLY,
        MailboxConnection.MODE_TWO_WAY,
    ):
        raise CrmDomainError(
            'Mailbox mode must be "send_only" or "two_way_sync".',
            status_code=400,
        )

    conn = MailboxConnection.objects.filter(user=user).first()
    if conn is None:
        raise CrmDomainError(
            'Connect a Google or Microsoft mailbox in Settings before changing sync mode.',
            status_code=400,
        )

    if raw_mode == MailboxConnection.MODE_TWO_WAY:
        if (
            conn.status != MailboxConnection.STATUS_CONNECTED
            or not has_read_scope(conn.provider, conn.granted_scopes)
        ):
            try:
                auth_url = build_mailbox_authorization_url(
                    request,
                    conn.provider,
                    user,
                    mode=MailboxConnection.MODE_TWO_WAY,
                )
            except MailboxNotConfiguredError as exc:
                raise CrmDomainError(str(exc), status_code=503) from exc
            return {
                'requires_reauth': True,
                'authorization_url': auth_url,
                'mailbox_connection': serialize_mailbox_connection(user),
            }

    previous_mode = conn.mode
    now = timezone.now()
    with transaction.atomic():
        locked = MailboxConnection.objects.select_for_update().filter(pk=conn.pk).first()
        if locked is None:
            raise CrmDomainError('Mailbox connection no longer exists.', status_code=404)
        locked.mode = raw_mode
        locked.last_sync_error = ''
        if raw_mode == MailboxConnection.MODE_TWO_WAY and locked.sync_started_at is None:
            locked.sync_started_at = now
        locked.save(update_fields=['mode', 'last_sync_error', 'sync_started_at', 'updated_at'])

        if previous_mode != raw_mode:
            record_audit_event(
                workspace=user.workspace,
                object_type='mailbox_connection',
                object_id=locked.id,
                record_label=locked.email,
                action=AuditLog.ACTION_UPDATE,
                field_name='mode',
                previous_value=previous_mode,
                new_value=raw_mode,
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=user,
            )

    invalidate_workspace_cache(user.workspace_id)
    user.refresh_from_db()
    return {
        'requires_reauth': False,
        'mailbox_connection': serialize_mailbox_connection(user),
    }


def _find_matching_records_for_emails(
    workspace: Workspace,
    user,
    candidate_emails: set[str],
) -> dict[str, list[tuple[str, int, object]]]:
    """Return {lower_email: [(object_type, record_id, record), ...]} for visible Contacts and open Leads."""
    matches: dict[str, list[tuple[str, int, object]]] = {}
    if not candidate_emails:
        return matches

    if user_has_object_right(user, workspace, 'contact', 'read'):
        contacts = (
            Contact.objects.filter(workspace=workspace)
            .exclude(email='')
            .annotate(email_lower=Lower('email'))
            .filter(email_lower__in=candidate_emails)
            .filter(build_record_visibility_q(user, workspace))
            .select_related('owner', 'shared_role')
        )
        for contact in contacts:
            key = (contact.email or '').strip().lower()
            if key:
                matches.setdefault(key, []).append(('contact', contact.id, contact))

    lead_enabled = WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key='lead',
        is_enabled=True,
    ).exists()
    if lead_enabled and user_has_object_right(user, workspace, 'lead', 'read'):
        leads = (
            Lead.objects.filter(workspace=workspace, status=Lead.STATUS_OPEN)
            .exclude(email='')
            .annotate(email_lower=Lower('email'))
            .filter(email_lower__in=candidate_emails)
            .filter(build_record_visibility_q(user, workspace))
            .select_related('owner', 'shared_role')
        )
        for lead in leads:
            key = (lead.email or '').strip().lower()
            if key:
                matches.setdefault(key, []).append(('lead', lead.id, lead))

    return matches


def _is_duplicate_email_activity(
    workspace: Workspace,
    target_type: str,
    target_id: int,
    provider: str,
    msg: dict,
) -> bool:
    ext_id = (msg.get('external_message_id') or '').strip()
    inet_id = (msg.get('internet_message_id') or '').strip()
    base_qs = Activity.objects.filter(
        workspace=workspace,
        activity_type=Activity.TYPE_EMAIL,
        target_object_type=target_type,
        target_object_id=target_id,
    )
    if ext_id and base_qs.filter(email_provider=provider, external_message_id=ext_id).exists():
        return True
    if inet_id and base_qs.filter(internet_message_id=inet_id).exists():
        return True
    if msg.get('direction') == 'outbound' and msg.get('sent_at'):
        window_start = msg['sent_at'] - timedelta(minutes=2)
        window_end = msg['sent_at'] + timedelta(minutes=2)
        if base_qs.filter(
            email_provider=provider,
            email_direction='outbound',
            email_subject=msg.get('subject') or '',
            email_from=msg.get('from_email') or '',
            sent_at__gte=window_start,
            sent_at__lte=window_end,
        ).exists():
            return True
    return False


def sync_mailbox_connection(conn: MailboxConnection, *, force: bool = False) -> dict:
    from .crm_service import get_record_label

    user = conn.user
    workspace = conn.workspace
    if (
        not user
        or not user.is_active
        or not user.email_verified
        or user.workspace_id != workspace.id
    ):
        return {
            'synced_count': 0,
            'skipped_count': 0,
            'throttled': False,
            'mailbox_connection': serialize_mailbox_connection(user),
        }

    if conn.status != MailboxConnection.STATUS_CONNECTED:
        raise CrmDomainError(
            'Your mailbox connection expired or was revoked. Reconnect it in Settings before syncing.',
            status_code=400,
        )
    if conn.mode != MailboxConnection.MODE_TWO_WAY:
        return {
            'synced_count': 0,
            'skipped_count': 0,
            'throttled': False,
            'mailbox_connection': serialize_mailbox_connection(user),
        }
    if not has_read_scope(conn.provider, conn.granted_scopes):
        msg = 'Mailbox read permission is missing. Reconnect your mailbox in Settings for two-way sync.'
        _mark_connection_needs_reconnect(conn.id, user, msg)
        raise CrmDomainError(msg, status_code=401)

    if not user_has_object_right(user, workspace, 'activity', 'create'):
        return {
            'synced_count': 0,
            'skipped_count': 0,
            'throttled': False,
            'mailbox_connection': serialize_mailbox_connection(user),
        }

    from .seat_billing_service import is_workspace_unpaid

    if is_workspace_unpaid(workspace):
        return {
            'synced_count': 0,
            'skipped_count': 0,
            'throttled': False,
            'skipped_unpaid': True,
            'mailbox_connection': serialize_mailbox_connection(user),
        }

    now = timezone.now()
    if (
        not force
        and conn.last_synced_at is not None
        and (now - conn.last_synced_at).total_seconds() < BACKGROUND_SYNC_COOLDOWN_SECONDS
    ):
        return {
            'synced_count': 0,
            'skipped_count': 0,
            'throttled': True,
            'mailbox_connection': serialize_mailbox_connection(user),
        }

    try:
        access_token = _ensure_valid_access_token(conn)
        sync_result = fetch_mailbox_messages_for_sync(
            provider=conn.provider,
            access_token=access_token,
            sync_cursor=conn.sync_cursor,
            mailbox_email=conn.email,
            lookback_days=SYNC_LOOKBACK_DAYS,
            max_messages=SYNC_MAX_MESSAGES,
        )
    except MailboxNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except MailboxReconnectRequiredError as exc:
        _mark_connection_needs_reconnect(conn.id, user, str(exc))
        raise CrmDomainError(str(exc), status_code=401) from exc
    except MailboxProviderError as exc:
        MailboxConnection.objects.filter(pk=conn.pk).update(
            last_sync_error=str(exc)[:255],
            updated_at=timezone.now(),
        )
        raise CrmDomainError(str(exc), status_code=502) from exc

    messages = sync_result.get('messages') or []
    mailbox_email_lower = (conn.email or '').strip().lower()

    all_candidate_emails: set[str] = set()
    for msg in messages:
        participants = (
            ([msg.get('from_email')] if msg.get('from_email') else [])
            + list(msg.get('to_emails') or [])
            + list(msg.get('cc_emails') or [])
            + list(msg.get('bcc_emails') or [])
        )
        for addr in participants:
            cleaned = (addr or '').strip().lower()
            if cleaned and cleaned != mailbox_email_lower:
                all_candidate_emails.add(cleaned)

    matches_by_email = _find_matching_records_for_emails(
        workspace,
        user,
        all_candidate_emails,
    )

    synced_count = 0
    skipped_count = 0
    for msg in messages:
        participants = (
            ([msg.get('from_email')] if msg.get('from_email') else [])
            + list(msg.get('to_emails') or [])
            + list(msg.get('cc_emails') or [])
            + list(msg.get('bcc_emails') or [])
        )
        matched_targets: dict[tuple[str, int], object] = {}
        for addr in participants:
            cleaned = (addr or '').strip().lower()
            if not cleaned or cleaned == mailbox_email_lower:
                continue
            for target_type, target_id, target_record in matches_by_email.get(cleaned, []):
                matched_targets[(target_type, target_id)] = target_record

        if not matched_targets:
            skipped_count += 1
            continue

        subject = (msg.get('subject') or '').strip()
        direction = 'outbound' if msg.get('direction') == 'outbound' else 'inbound'
        counterparty = (
            ', '.join(msg.get('to_emails') or [])
            if direction == 'outbound'
            else (msg.get('from_email') or '')
        )
        direction_prefix = 'To' if direction == 'outbound' else 'From'
        summary_text = f"{subject or '(No subject)'}\n{direction_prefix}: {counterparty}".strip()

        for (target_type, target_id), target_record in matched_targets.items():
            if _is_duplicate_email_activity(workspace, target_type, target_id, conn.provider, msg):
                continue
            try:
                with transaction.atomic():
                    activity = Activity.objects.create(
                        workspace=workspace,
                        owner=getattr(target_record, 'owner', None) or user,
                        created_by=user,
                        visibility=getattr(
                            target_record,
                            'visibility',
                            Activity.VISIBILITY_WORKSPACE,
                        ),
                        shared_role=getattr(target_record, 'shared_role', None),
                        activity_type=Activity.TYPE_EMAIL,
                        target_object_type=target_type,
                        target_object_id=target_id,
                        summary=summary_text,
                        is_completed=True,
                        assignee=user,
                        email_subject=subject,
                        email_from=msg.get('from_email') or '',
                        email_to=list(msg.get('to_emails') or []),
                        email_cc=list(msg.get('cc_emails') or []),
                        email_bcc=list(msg.get('bcc_emails') or []),
                        email_body=(msg.get('body') or '')[:MAX_EMAIL_BODY_LENGTH],
                        email_provider=conn.provider,
                        email_direction=direction,
                        external_message_id=msg.get('external_message_id') or '',
                        internet_message_id=msg.get('internet_message_id') or '',
                        email_attachment_count=int(msg.get('attachment_count') or 0),
                        sent_at=msg.get('sent_at') or timezone.now(),
                    )
                    record_audit_event(
                        workspace=workspace,
                        object_type='activity',
                        object_id=activity.id,
                        record_label=get_record_label(activity, 'activity'),
                        action=AuditLog.ACTION_CREATE,
                        field_name='email_synced',
                        previous_value=None,
                        new_value=f"{direction}:{msg.get('from_email') or conn.email}",
                        actor_kind=AuditLog.ACTOR_KIND_PERSON,
                        actor_user=user,
                        record_owner=activity.owner,
                        record_shared_role=activity.shared_role,
                    )
                synced_count += 1
            except IntegrityError:
                continue

    sync_finished_at = timezone.now()
    MailboxConnection.objects.filter(pk=conn.pk).update(
        sync_cursor=sync_result.get('next_cursor') or conn.sync_cursor,
        last_synced_at=sync_finished_at,
        last_sync_error='',
        updated_at=sync_finished_at,
    )
    if synced_count > 0:
        invalidate_workspace_cache(workspace.id)

    conn.refresh_from_db()
    return {
        'synced_count': synced_count,
        'skipped_count': skipped_count,
        'throttled': False,
        'mailbox_connection': serialize_mailbox_connection(user),
    }


def sync_user_mailbox(user, *, force: bool = True) -> dict:
    conn = MailboxConnection.objects.select_related('user', 'workspace').filter(user=user).first()
    if conn is None:
        raise CrmDomainError(
            'Connect a Google or Microsoft mailbox in Settings before syncing.',
            status_code=400,
        )
    if conn.mode != MailboxConnection.MODE_TWO_WAY:
        raise CrmDomainError(
            'Switch your mailbox mode to Two-way sync before syncing messages.',
            status_code=400,
        )
    return sync_mailbox_connection(conn, force=force)


def sync_all_two_way_mailboxes(
    *,
    workspace_slug: str | None = None,
    user_email: str | None = None,
    force: bool = True,
) -> dict:
    qs = MailboxConnection.objects.select_related('user', 'workspace').filter(
        status=MailboxConnection.STATUS_CONNECTED,
        mode=MailboxConnection.MODE_TWO_WAY,
    )
    if workspace_slug:
        qs = qs.filter(workspace__slug=workspace_slug)
    if user_email:
        qs = qs.filter(user__email__iexact=user_email.strip())

    connections_checked = 0
    synced_messages = 0
    failed = 0
    for conn in qs:
        connections_checked += 1
        try:
            res = sync_mailbox_connection(conn, force=force)
            synced_messages += int(res.get('synced_count') or 0)
        except CrmDomainError:
            failed += 1

    return {
        'connections': connections_checked,
        'synced': synced_messages,
        'failed': failed,
    }
