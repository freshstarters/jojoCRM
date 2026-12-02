import base64
from datetime import timedelta
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.mailbox_providers import (
    MailboxNotConfiguredError,
    MailboxProviderError,
    MailboxReconnectRequiredError,
    exchange_mailbox_oauth_callback,
    is_mailbox_provider_configured,
    refresh_mailbox_access_token,
    revoke_mailbox_token,
    send_mailbox_email,
)
from ..models import Activity, AuditLog, MailboxConnection, Workspace
from .audit_service import record_audit_event
from .cache_service import invalidate_workspace_cache

MAX_EMAIL_RECIPIENTS = 25
MAX_EMAIL_SUBJECT_LENGTH = 255
MAX_EMAIL_BODY_LENGTH = 20000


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
        'last_error': conn.last_error or '',
        'connected_at': conn.connected_at.isoformat() if conn.connected_at else None,
        'last_sent_at': conn.last_sent_at.isoformat() if conn.last_sent_at else None,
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

        if existing is None:
            conn = MailboxConnection.objects.create(
                user=user,
                workspace=user.workspace,
                provider=provider,
                mode=MailboxConnection.MODE_SEND_ONLY,
                status=MailboxConnection.STATUS_CONNECTED,
                email=token_data['email'],
                provider_account_id=token_data['provider_account_id'],
                granted_scopes=token_data['scope'],
                encrypted_access_token=encrypted_access,
                encrypted_refresh_token=encrypted_refresh,
                token_expires_at=expires_at,
                last_error='',
            )
            action = AuditLog.ACTION_CREATE
            previous_value = None
        else:
            previous_value = f'{existing.provider}:{existing.email}'
            existing.workspace = user.workspace
            existing.provider = provider
            existing.mode = MailboxConnection.MODE_SEND_ONLY
            existing.status = MailboxConnection.STATUS_CONNECTED
            existing.email = token_data['email']
            existing.provider_account_id = token_data['provider_account_id']
            existing.granted_scopes = token_data['scope']
            existing.encrypted_access_token = encrypted_access
            existing.encrypted_refresh_token = encrypted_refresh
            existing.token_expires_at = expires_at
            existing.last_error = ''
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
            refreshed = refresh_mailbox_access_token(conn.provider, refresh_token)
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
