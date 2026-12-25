"""Meta WhatsApp Business Cloud API & Calling service (S6.6)."""

from __future__ import annotations

import base64
from datetime import datetime, timezone as dt_timezone
import hashlib
import json
import re
import uuid

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.storage import (
    MAX_FILE_SIZE_BYTES,
    StorageConfigurationError,
    StorageOperationError,
    put_object,
)
from ..integrations.whatsapp import (
    WhatsAppError,
    WhatsAppNotConfiguredError,
    WhatsAppProviderError,
    fetch_whatsapp_media_bytes,
    send_whatsapp_audio_message,
    send_whatsapp_template_message,
    send_whatsapp_text_message,
    upload_whatsapp_audio_media,
    verify_whatsapp_phone_number,
    verify_whatsapp_webhook_signature,
)
from ..models import (
    Activity,
    AuditLog,
    Contact,
    FileAttachment,
    Lead,
    WhatsAppConnection,
    Workspace,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import DOMAIN_RECORDS, invalidate_workspace_cache
from .file_service import upload_record_file_bytes
from .role_service import is_workspace_owner
from .sms_wallet_service import normalize_phone_number

MAX_WHATSAPP_TEXT_LENGTH = 4096
_NON_AUDIO_LABELS = {
    'image': 'Image',
    'video': 'Video',
    'document': 'Document',
    'sticker': 'Sticker',
    'location': 'Location',
    'contacts': 'Contact card',
}
CALL_CHANNELS = ('phone', 'whatsapp')
CALL_DIRECTIONS = ('inbound', 'outbound')
CALL_STATUSES = (
    'ringing',
    'accepted',
    'completed',
    'missed',
    'no_answer',
    'rejected',
    'voicemail',
    'initiated',
)


def _get_fernet() -> Fernet:
    configured_key = (getattr(settings, 'WHATSAPP_TOKEN_ENCRYPTION_KEY', '') or '').strip()
    if configured_key:
        return Fernet(configured_key.encode('utf-8'))
    digest = hashlib.sha256(
        f'jojocrm-whatsapp-token:{settings.SECRET_KEY}'.encode('utf-8')
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_whatsapp_secret(raw_value: str) -> str:
    if not raw_value:
        return ''
    return _get_fernet().encrypt(raw_value.encode('utf-8')).decode('ascii')


def decrypt_whatsapp_secret(encrypted_value: str) -> str:
    if not encrypted_value:
        return ''
    try:
        return _get_fernet().decrypt(encrypted_value.encode('ascii')).decode('utf-8')
    except (InvalidToken, ValueError, TypeError) as exc:
        raise CrmDomainError(
            'Stored WhatsApp credentials could not be decrypted. Reconnect WhatsApp in Settings.',
            status_code=503,
        ) from exc


def _require_whatsapp_manager(user, workspace) -> None:
    if not is_workspace_owner(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner can connect or disconnect WhatsApp Business.',
            status_code=403,
        )


def _is_table_enabled(workspace: Workspace, object_key: str) -> bool:
    return WorkspaceTable.objects.filter(
        workspace=workspace,
        object_key=object_key,
        is_enabled=True,
    ).exists()


def _resolve_effective_app_secret(conn: WhatsAppConnection | None) -> str:
    if conn is not None and conn.encrypted_app_secret:
        try:
            decrypted = decrypt_whatsapp_secret(conn.encrypted_app_secret)
            if decrypted:
                return decrypted
        except CrmDomainError:
            pass
    return (getattr(settings, 'WHATSAPP_APP_SECRET', '') or '').strip()


def _resolve_effective_verify_token(conn: WhatsAppConnection | None) -> str:
    if conn is not None and conn.encrypted_verify_token:
        try:
            decrypted = decrypt_whatsapp_secret(conn.encrypted_verify_token)
            if decrypted:
                return decrypted
        except CrmDomainError:
            pass
    return (getattr(settings, 'WHATSAPP_WEBHOOK_VERIFY_TOKEN', '') or '').strip()


def serialize_whatsapp_connection(
    workspace: Workspace,
    conn: WhatsAppConnection | None,
    *,
    user=None,
) -> dict:
    app_base = (getattr(settings, 'APP_BASE_URL', '') or '').rstrip('/')
    unified_webhook = f'{app_base}/api/v1/webhooks/whatsapp/' if app_base else '/api/v1/webhooks/whatsapp/'
    ws_webhook = (
        f'{app_base}/api/v1/webhooks/whatsapp/{workspace.slug}/'
        if app_base
        else f'/api/v1/webhooks/whatsapp/{workspace.slug}/'
    )
    platform_app_secret_set = bool((getattr(settings, 'WHATSAPP_APP_SECRET', '') or '').strip())
    platform_verify_token_set = bool((getattr(settings, 'WHATSAPP_WEBHOOK_VERIFY_TOKEN', '') or '').strip())

    if conn is None:
        return {
            'connected': False,
            'status': WhatsAppConnection.STATUS_DISCONNECTED,
            'phone_number_id': '',
            'waba_id': '',
            'display_phone_number': '',
            'verified_name': '',
            'calling_enabled': True,
            'has_access_token': False,
            'has_app_secret': platform_app_secret_set,
            'has_verify_token': platform_verify_token_set,
            'platform_app_secret_configured': platform_app_secret_set,
            'platform_verify_token_configured': platform_verify_token_set,
            'connected_at': None,
            'disconnected_at': None,
            'last_webhook_at': None,
            'last_error': '',
            'webhook_url': unified_webhook,
            'workspace_webhook_url': ws_webhook,
            'can_manage': is_workspace_owner(user, workspace) if user is not None else False,
        }

    is_connected = conn.status == WhatsAppConnection.STATUS_CONNECTED
    return {
        'connected': is_connected,
        'status': conn.status,
        'phone_number_id': conn.phone_number_id,
        'waba_id': conn.waba_id,
        'display_phone_number': conn.display_phone_number,
        'verified_name': conn.verified_name,
        'calling_enabled': bool(conn.calling_enabled),
        'has_access_token': bool(conn.encrypted_access_token),
        'has_app_secret': bool(conn.encrypted_app_secret) or platform_app_secret_set,
        'has_verify_token': bool(conn.encrypted_verify_token) or platform_verify_token_set,
        'platform_app_secret_configured': platform_app_secret_set,
        'platform_verify_token_configured': platform_verify_token_set,
        'connected_at': conn.connected_at.isoformat() if conn.connected_at else None,
        'disconnected_at': conn.disconnected_at.isoformat() if conn.disconnected_at else None,
        'last_webhook_at': conn.last_webhook_at.isoformat() if conn.last_webhook_at else None,
        'last_error': conn.last_error or '',
        'webhook_url': unified_webhook,
        'workspace_webhook_url': ws_webhook,
        'can_manage': is_workspace_owner(user, workspace) if user is not None else False,
    }


def get_whatsapp_status(workspace: Workspace, user) -> dict:
    conn = WhatsAppConnection.objects.filter(workspace=workspace).first()
    return {'whatsapp_connection': serialize_whatsapp_connection(workspace, conn, user=user)}


def connect_whatsapp(workspace: Workspace, user, payload: dict) -> dict:
    _require_whatsapp_manager(user, workspace)

    phone_number_id = str(payload.get('phone_number_id') or '').strip()
    waba_id = str(payload.get('waba_id') or '').strip()
    access_token = str(payload.get('access_token') or '').strip()
    app_secret = str(payload.get('app_secret') or '').strip()
    verify_token = str(payload.get('verify_token') or '').strip()
    calling_enabled = bool(payload.get('calling_enabled', True))

    existing = WhatsAppConnection.objects.filter(workspace=workspace).first()
    if not access_token and existing is not None and existing.encrypted_access_token:
        access_token = decrypt_whatsapp_secret(existing.encrypted_access_token)
    if not app_secret:
        app_secret = _resolve_effective_app_secret(existing)
    if not verify_token:
        verify_token = _resolve_effective_verify_token(existing)

    if not phone_number_id:
        raise CrmDomainError('WhatsApp Phone Number ID is required.', status_code=400)
    if not waba_id:
        raise CrmDomainError('WhatsApp Business Account ID (WABA ID) is required.', status_code=400)
    if not access_token:
        raise CrmDomainError('System-user Access Token is required.', status_code=503)
    if not app_secret:
        raise CrmDomainError(
            'Meta App Secret is required (enter it here or set WHATSAPP_APP_SECRET).',
            status_code=503,
        )
    if not verify_token:
        raise CrmDomainError(
            'Webhook Verify Token is required (enter it here or set WHATSAPP_WEBHOOK_VERIFY_TOKEN).',
            status_code=503,
        )

    conflict = WhatsAppConnection.objects.filter(
        phone_number_id=phone_number_id,
        status=WhatsAppConnection.STATUS_CONNECTED,
    ).exclude(workspace=workspace).first()
    if conflict is not None:
        raise CrmDomainError(
            'This WhatsApp Phone Number ID is already connected to another workspace.',
            status_code=409,
        )

    try:
        verified = verify_whatsapp_phone_number(
            phone_number_id=phone_number_id,
            access_token=access_token,
        )
    except WhatsAppError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    now = timezone.now()
    with transaction.atomic():
        conn, _ = WhatsAppConnection.objects.select_for_update().get_or_create(workspace=workspace)
        previous_phone = conn.display_phone_number or conn.phone_number_id or None
        conn.status = WhatsAppConnection.STATUS_CONNECTED
        conn.phone_number_id = verified.get('phone_number_id') or phone_number_id
        conn.waba_id = waba_id
        conn.display_phone_number = verified.get('display_phone_number') or ''
        conn.verified_name = verified.get('verified_name') or ''
        conn.calling_enabled = calling_enabled
        conn.encrypted_access_token = encrypt_whatsapp_secret(access_token)
        conn.encrypted_app_secret = encrypt_whatsapp_secret(app_secret)
        conn.encrypted_verify_token = encrypt_whatsapp_secret(verify_token)
        conn.connected_by = user
        conn.connected_at = now
        conn.disconnected_at = None
        conn.last_error = ''
        conn.save()

        record_audit_event(
            workspace=workspace,
            object_type='whatsapp_connection',
            object_id=conn.id,
            record_label=conn.display_phone_number or conn.phone_number_id,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value=previous_phone,
            new_value=f'connected ({conn.display_phone_number or conn.phone_number_id})',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    invalidate_workspace_cache(workspace.id)
    return {
        'whatsapp_connection': serialize_whatsapp_connection(workspace, conn, user=user),
        'message': 'WhatsApp Business number connected and verified.',
    }


def disconnect_whatsapp(workspace: Workspace, user) -> dict:
    _require_whatsapp_manager(user, workspace)

    now = timezone.now()
    with transaction.atomic():
        conn = WhatsAppConnection.objects.select_for_update().filter(workspace=workspace).first()
        if conn is None:
            return {
                'whatsapp_connection': serialize_whatsapp_connection(workspace, None, user=user),
                'message': 'WhatsApp Business is already disconnected.',
            }

        previous_label = conn.display_phone_number or conn.phone_number_id or conn.status
        conn.status = WhatsAppConnection.STATUS_DISCONNECTED
        conn.encrypted_access_token = ''
        conn.encrypted_app_secret = ''
        conn.encrypted_verify_token = ''
        conn.disconnected_at = now
        conn.last_error = ''
        conn.save()

        record_audit_event(
            workspace=workspace,
            object_type='whatsapp_connection',
            object_id=conn.id,
            record_label=previous_label or workspace.name,
            action=AuditLog.ACTION_UPDATE,
            field_name='status',
            previous_value='connected',
            new_value='disconnected',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )

    invalidate_workspace_cache(workspace.id)
    return {
        'whatsapp_connection': serialize_whatsapp_connection(workspace, conn, user=user),
        'message': 'WhatsApp Business disconnected. Existing timeline logs were preserved.',
    }


def _get_active_whatsapp_connection(workspace: Workspace) -> tuple[WhatsAppConnection, str]:
    conn = WhatsAppConnection.objects.filter(workspace=workspace).first()
    if conn is None or conn.status != WhatsAppConnection.STATUS_CONNECTED:
        raise CrmDomainError(
            'WhatsApp Business is not connected for this workspace. Connect it in Settings first.',
            status_code=503,
        )
    if not conn.phone_number_id:
        raise CrmDomainError('WhatsApp Phone Number ID is missing.', status_code=503)
    access_token = decrypt_whatsapp_secret(conn.encrypted_access_token)
    if not access_token:
        raise CrmDomainError('WhatsApp access token is missing.', status_code=503)
    return conn, access_token


def send_record_whatsapp(
    workspace: Workspace,
    user,
    raw_object_key: str,
    record_id: int,
    *,
    mode: str = 'text',
    body: str = '',
    template_name: str = '',
    template_language: str = 'en_US',
    body_parameters: list[str] | None = None,
    uploaded_audio=None,
) -> dict:
    """Send an outbound WhatsApp text, audio, or approved template message from a Contact or Lead."""
    from .crm_service import (
        _resolve_activity_target,
        ensure_object_permission,
        get_record_label,
        resolve_object_key,
        serialize_crm_record,
    )

    canonical_target = resolve_object_key(raw_object_key, workspace=workspace)
    if canonical_target not in ('contact', 'lead'):
        raise CrmDomainError(
            'WhatsApp messages can only be sent from Contact or Lead records.',
            status_code=400,
        )

    ensure_object_permission(user, workspace, 'activity', 'create')
    target_type, target_id, target_record = _resolve_activity_target(
        workspace,
        user,
        canonical_target,
        record_id,
    )

    from .role_service import FIELD_RIGHT_HIDDEN, get_user_field_rights

    target_rights = get_user_field_rights(user, workspace, target_type)
    if target_rights.get('phone') == FIELD_RIGHT_HIDDEN:
        raise CrmDomainError('Your role does not have access to this record phone number.', status_code=403)

    normalized_to = normalize_phone_number(getattr(target_record, 'phone', ''))
    if not normalized_to:
        raise CrmDomainError(
            'This record does not have a valid phone number for WhatsApp.',
            status_code=400,
        )

    conn, access_token = _get_active_whatsapp_connection(workspace)
    clean_mode = (mode or 'text').strip().lower()
    if clean_mode not in ('text', 'audio', 'template'):
        raise CrmDomainError('WhatsApp send mode must be text, audio, or template.', status_code=400)

    clean_body = (body or '').strip()
    audio_attachment = None
    media_type = 'text'
    resolved_template_name = ''

    if clean_mode == 'text':
        if not clean_body:
            raise CrmDomainError('Message body is required.', status_code=400)
        if len(clean_body) > MAX_WHATSAPP_TEXT_LENGTH:
            raise CrmDomainError(
                f'WhatsApp message cannot exceed {MAX_WHATSAPP_TEXT_LENGTH} characters.',
                status_code=400,
            )
        try:
            dispatch = send_whatsapp_text_message(
                phone_number_id=conn.phone_number_id,
                access_token=access_token,
                to_phone=normalized_to,
                body=clean_body,
            )
        except WhatsAppError as exc:
            raise CrmDomainError(str(exc), status_code=exc.status_code) from exc
        summary_text = f'WhatsApp sent to {normalized_to}: {clean_body[:160]}'

    elif clean_mode == 'template':
        resolved_template_name = (template_name or '').strip()
        if not resolved_template_name:
            raise CrmDomainError('Template name is required.', status_code=400)
        params = [str(p).strip() for p in (body_parameters or []) if str(p).strip()]
        try:
            dispatch = send_whatsapp_template_message(
                phone_number_id=conn.phone_number_id,
                access_token=access_token,
                to_phone=normalized_to,
                template_name=resolved_template_name,
                language_code=(template_language or 'en_US').strip() or 'en_US',
                body_parameters=params,
            )
        except WhatsAppError as exc:
            raise CrmDomainError(str(exc), status_code=exc.status_code) from exc
        media_type = 'template'
        clean_body = clean_body or (
            f'Template: {resolved_template_name}'
            + (f' ({", ".join(params)})' if params else '')
        )
        summary_text = f'WhatsApp template "{resolved_template_name}" sent to {normalized_to}'

    else:
        if uploaded_audio is None:
            raise CrmDomainError('An audio file is required when sending WhatsApp audio.', status_code=400)
        ensure_object_permission(user, workspace, 'file', 'create')
        content_type = (getattr(uploaded_audio, 'content_type', '') or '').split(';')[0].strip().lower()
        if not content_type.startswith('audio/'):
            raise CrmDomainError(
                'Only audio files (audio/*) can be sent and stored as WhatsApp voice/audio notes.',
                status_code=400,
            )
        reported_size = getattr(uploaded_audio, 'size', None)
        if reported_size is not None and int(reported_size) > MAX_FILE_SIZE_BYTES:
            raise CrmDomainError('Audio file exceeds the maximum allowed size of 100 MB.', status_code=400)

        audio_bytes = uploaded_audio.read()
        if len(audio_bytes) > MAX_FILE_SIZE_BYTES:
            raise CrmDomainError('Audio file exceeds the maximum allowed size of 100 MB.', status_code=400)
        filename = getattr(uploaded_audio, 'name', '') or 'voice-note.ogg'

        # Upload to Meta first, then store in S4.3 R2 so failed Meta requests never orphan files.
        try:
            media_id = upload_whatsapp_audio_media(
                phone_number_id=conn.phone_number_id,
                access_token=access_token,
                filename=filename,
                data=audio_bytes,
                mime_type=content_type,
            )
            dispatch = send_whatsapp_audio_message(
                phone_number_id=conn.phone_number_id,
                access_token=access_token,
                to_phone=normalized_to,
                media_id=media_id,
            )
        except WhatsAppError as exc:
            raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

        upload_res = upload_record_file_bytes(
            workspace,
            user,
            target_type,
            target_id,
            filename=filename,
            data=audio_bytes,
            content_type=content_type,
            notes='WhatsApp outbound audio',
        )
        audio_attachment = FileAttachment.objects.get(id=upload_res['file']['id'])
        media_type = 'audio'
        summary_text = f'WhatsApp audio sent to {normalized_to} ({audio_attachment.name})'

    sent_at = timezone.now()
    provider_msg_id = str(dispatch.get('provider_message_id') or '')[:255]
    from_phone = conn.display_phone_number or conn.phone_number_id

    with transaction.atomic():
        activity = Activity.objects.create(
            workspace=workspace,
            activity_type=Activity.TYPE_WHATSAPP,
            target_object_type=target_type,
            target_object_id=target_id,
            summary=summary_text,
            is_completed=True,
            assignee=user,
            owner=getattr(target_record, 'owner', None) or user,
            visibility=getattr(target_record, 'visibility', Activity.VISIBILITY_WORKSPACE) or Activity.VISIBILITY_WORKSPACE,
            shared_role=getattr(target_record, 'shared_role', None),
            created_by=user,
            external_message_id=provider_msg_id,
            sent_at=sent_at,
            whatsapp_direction='outbound',
            whatsapp_from_phone=from_phone,
            whatsapp_to_phone=normalized_to,
            whatsapp_body=clean_body,
            whatsapp_media_type=media_type,
            whatsapp_status='sent',
            whatsapp_template_name=resolved_template_name,
            whatsapp_is_synced=True,
            audio_file=audio_attachment,
        )

        record_audit_event(
            workspace=workspace,
            object_type=target_type,
            object_id=target_id,
            record_label=get_record_label(target_record, target_type),
            action=AuditLog.ACTION_CREATE,
            field_name='whatsapp_sent',
            previous_value=None,
            new_value=f'{from_phone} -> {normalized_to} ({media_type})',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
            record=target_record,
        )

    invalidate_workspace_cache(workspace.id, domains=[DOMAIN_RECORDS])
    return {
        'activity': serialize_crm_record(activity, 'activity', workspace=workspace, user=user),
        'message': 'WhatsApp message sent.',
    }


def _match_workspace_phone_targets(workspace: Workspace, normalized_phone: str) -> list[tuple[str, object]]:
    """Match normalized phone against all workspace Contacts and open Leads (when enabled)."""
    if not normalized_phone:
        return []

    digits = ''.join(ch for ch in normalized_phone if ch.isdigit())
    matches: list[tuple[str, object]] = []

    contacts_qs = Contact.objects.filter(workspace=workspace).exclude(phone='').select_related('owner', 'shared_role')
    if len(digits) >= 4:
        contacts_qs = contacts_qs.filter(phone__icontains=digits[-2:])
    for contact in contacts_qs:
        if normalize_phone_number(contact.phone) == normalized_phone:
            matches.append(('contact', contact))

    if _is_table_enabled(workspace, 'lead'):
        leads_qs = (
            Lead.objects.filter(workspace=workspace, status=Lead.STATUS_OPEN)
            .exclude(phone='')
            .select_related('owner', 'shared_role')
        )
        if len(digits) >= 4:
            leads_qs = leads_qs.filter(phone__icontains=digits[-2:])
        for lead in leads_qs:
            if normalize_phone_number(lead.phone) == normalized_phone:
                matches.append(('lead', lead))

    return matches


def _parse_unix_timestamp(raw_ts) -> datetime:
    try:
        ts_int = int(str(raw_ts).strip())
        return datetime.fromtimestamp(ts_int, tz=dt_timezone.utc)
    except (TypeError, ValueError, OSError):
        return timezone.now()


def _store_audio_bytes_for_record(
    workspace: Workspace,
    target_type: str,
    target_record,
    *,
    filename: str,
    data: bytes,
    mime_type: str,
    notes: str,
) -> FileAttachment:
    safe_segment = re.sub(r'[^A-Za-z0-9._-]+', '-', filename).strip('-') or 'audio.ogg'
    storage_key = (
        f'workspaces/{workspace.id}/{target_type}/{target_record.id}/'
        f'{uuid.uuid4().hex}/{safe_segment}'
    )
    put_object(storage_key, data, content_type=mime_type)
    return FileAttachment.objects.create(
        workspace=workspace,
        target_object_type=target_type,
        target_object_id=target_record.id,
        name=filename[:255],
        file_size=len(data),
        mime_type=mime_type[:120],
        storage_key=storage_key,
        uploaded_by=getattr(target_record, 'owner', None),
        notes=notes,
    )


def verify_whatsapp_webhook_challenge(query_params, workspace_slug: str | None = None) -> str:
    """Verify Meta webhook GET hub.challenge against matching workspace or platform token."""
    mode = str(query_params.get('hub.mode') or '').strip()
    token = str(query_params.get('hub.verify_token') or '').strip()
    challenge = str(query_params.get('hub.challenge') or '')

    if mode != 'subscribe' or not token or not challenge:
        raise CrmDomainError('Invalid WhatsApp webhook verification parameters.', status_code=403)

    if workspace_slug:
        conn = WhatsAppConnection.objects.select_related('workspace').filter(
            workspace__slug=workspace_slug,
            status=WhatsAppConnection.STATUS_CONNECTED,
        ).first()
        expected = _resolve_effective_verify_token(conn)
        if not expected:
            raise CrmDomainError('WhatsApp webhook verify token is not configured.', status_code=503)
        import hmac

        if not hmac.compare_digest(token, expected):
            raise CrmDomainError('WhatsApp webhook verify token mismatch.', status_code=403)
        return challenge

    import hmac

    platform_token = (getattr(settings, 'WHATSAPP_WEBHOOK_VERIFY_TOKEN', '') or '').strip()
    if platform_token and hmac.compare_digest(token, platform_token):
        return challenge

    for conn in WhatsAppConnection.objects.filter(status=WhatsAppConnection.STATUS_CONNECTED):
        expected = _resolve_effective_verify_token(conn)
        if expected and hmac.compare_digest(token, expected):
            return challenge

    if not platform_token and not WhatsAppConnection.objects.filter(status=WhatsAppConnection.STATUS_CONNECTED).exists():
        raise CrmDomainError('WhatsApp webhook verify token is not configured.', status_code=503)
    raise CrmDomainError('WhatsApp webhook verify token mismatch.', status_code=403)


def _extract_phone_number_id_from_payload(payload: dict) -> str:
    entries = payload.get('entry')
    if not isinstance(entries, list):
        return ''
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get('changes')
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get('value')
            if not isinstance(value, dict):
                continue
            metadata = value.get('metadata')
            if isinstance(metadata, dict):
                pid = str(metadata.get('phone_number_id') or '').strip()
                if pid:
                    return pid
    return ''


def _process_whatsapp_message_event(
    workspace: Workspace,
    conn: WhatsAppConnection,
    access_token: str,
    msg: dict,
    *,
    direction: str,
    business_phone: str,
) -> dict:
    ext_id = str(msg.get('id') or '').strip()[:255]
    raw_peer = str(msg.get('to') if direction == 'outbound' else msg.get('from') or '').strip()
    peer_phone = normalize_phone_number(raw_peer)
    if not peer_phone:
        return {'matched': 0, 'skipped': 1}

    targets = _match_workspace_phone_targets(workspace, peer_phone)
    if not targets:
        return {'matched': 0, 'skipped': 1}

    msg_type = str(msg.get('type') or 'text').strip().lower()
    sent_at = _parse_unix_timestamp(msg.get('timestamp'))
    from_phone = business_phone if direction == 'outbound' else peer_phone
    to_phone = peer_phone if direction == 'outbound' else business_phone

    body_text = ''
    media_type = msg_type or 'text'
    wa_status = 'sent' if direction == 'outbound' else 'received'
    downloaded_audio: tuple[bytes, str, str] | None = None

    if msg_type == 'text':
        text_obj = msg.get('text') if isinstance(msg.get('text'), dict) else {}
        body_text = str(text_obj.get('body') or '').strip()
        summary_text = (
            f'WhatsApp {"sent to" if direction == "outbound" else "from"} {peer_phone}: {body_text[:160]}'
            if body_text
            else f'WhatsApp message ({direction})'
        )
    elif msg_type in ('audio', 'voice'):
        audio_obj = msg.get(msg_type) if isinstance(msg.get(msg_type), dict) else {}
        media_id = str(audio_obj.get('id') or '').strip()
        is_voice = bool(audio_obj.get('voice')) or msg_type == 'voice'
        media_type = 'voice' if is_voice else 'audio'
        fallback_mime = str(audio_obj.get('mime_type') or 'audio/ogg').strip()
        if media_id and access_token:
            try:
                downloaded_audio = fetch_whatsapp_media_bytes(
                    media_id=media_id,
                    access_token=access_token,
                    fallback_mime_type=fallback_mime,
                )
            except WhatsAppError as exc:
                wa_status = 'media_failed'
                WhatsAppConnection.objects.filter(pk=conn.pk).update(
                    last_error=str(exc)[:500],
                    updated_at=timezone.now(),
                )
        else:
            wa_status = 'media_failed'
        label = 'Voice note' if is_voice else 'Audio recording'
        summary_text = f'WhatsApp {label} ({"outbound" if direction == "outbound" else "inbound"})'
        body_text = label
    else:
        media_obj = msg.get(msg_type) if isinstance(msg.get(msg_type), dict) else {}
        caption = str(media_obj.get('caption') or media_obj.get('filename') or '').strip()
        media_label = _NON_AUDIO_LABELS.get(msg_type, msg_type.capitalize() or 'Media')
        notice = f'{media_label} received via WhatsApp — not stored in CRM'
        if direction == 'outbound':
            notice = f'{media_label} sent via WhatsApp — not stored in CRM'
        body_text = f'{notice}\n{caption}'.strip() if caption else notice
        summary_text = f'WhatsApp {media_label}: {caption[:120]}' if caption else notice

    created_count = 0
    for target_type, target_record in targets:
        if ext_id and Activity.objects.filter(
            workspace=workspace,
            activity_type=Activity.TYPE_WHATSAPP,
            target_object_type=target_type,
            target_object_id=target_record.id,
            external_message_id=ext_id,
        ).exists():
            continue

        audio_attachment = None
        record_status = wa_status
        if downloaded_audio is not None:
            audio_bytes, audio_mime, audio_name = downloaded_audio
            try:
                audio_attachment = _store_audio_bytes_for_record(
                    workspace,
                    target_type,
                    target_record,
                    filename=audio_name,
                    data=audio_bytes,
                    mime_type=audio_mime,
                    notes='WhatsApp voice/audio message',
                )
            except (StorageConfigurationError, StorageOperationError) as exc:
                record_status = 'media_failed'
                WhatsAppConnection.objects.filter(pk=conn.pk).update(
                    last_error=exc.message[:500],
                    updated_at=timezone.now(),
                )

        try:
            with transaction.atomic():
                Activity.objects.create(
                    workspace=workspace,
                    activity_type=Activity.TYPE_WHATSAPP,
                    target_object_type=target_type,
                    target_object_id=target_record.id,
                    summary=summary_text,
                    is_completed=True,
                    owner=getattr(target_record, 'owner', None),
                    visibility=getattr(target_record, 'visibility', Activity.VISIBILITY_WORKSPACE) or Activity.VISIBILITY_WORKSPACE,
                    shared_role=getattr(target_record, 'shared_role', None),
                    external_message_id=ext_id,
                    sent_at=sent_at,
                    whatsapp_direction=direction,
                    whatsapp_from_phone=from_phone,
                    whatsapp_to_phone=to_phone,
                    whatsapp_body=body_text,
                    whatsapp_media_type=media_type,
                    whatsapp_status=record_status,
                    whatsapp_is_synced=True,
                    audio_file=audio_attachment,
                )
                created_count += 1
        except IntegrityError:
            continue

    return {'matched': created_count, 'skipped': 0}


def _process_whatsapp_call_event(workspace: Workspace, call_obj: dict) -> dict:
    call_id = str(call_obj.get('id') or call_obj.get('call_id') or '').strip()[:255]
    raw_dir = str(call_obj.get('direction') or '').strip().lower()
    direction = 'outbound' if raw_dir in ('business_initiated', 'outbound') else 'inbound'
    raw_peer = str(
        call_obj.get('to') if direction == 'outbound' else call_obj.get('from') or ''
    ).strip()
    peer_phone = normalize_phone_number(raw_peer)
    if not peer_phone:
        return {'matched': 0, 'skipped': 1}

    targets = _match_workspace_phone_targets(workspace, peer_phone)
    if not targets:
        return {'matched': 0, 'skipped': 1}

    raw_event = str(call_obj.get('event') or call_obj.get('status') or 'completed').strip().lower()
    status_map = {
        'connect': 'ringing',
        'ringing': 'ringing',
        'accept': 'accepted',
        'accepted': 'accepted',
        'terminate': 'completed',
        'terminated': 'completed',
        'completed': 'completed',
        'missed': 'missed',
        'no_answer': 'no_answer',
        'reject': 'rejected',
        'rejected': 'rejected',
    }
    call_status = status_map.get(raw_event, raw_event[:32] or 'completed')

    duration_raw = call_obj.get('duration')
    if duration_raw is None:
        duration_raw = call_obj.get('duration_seconds')
    duration_seconds = None
    if duration_raw is not None:
        try:
            duration_seconds = max(0, int(duration_raw))
        except (TypeError, ValueError):
            duration_seconds = None

    if call_status == 'completed' and duration_seconds == 0 and raw_event in ('missed', 'reject'):
        call_status = 'missed'

    sent_at = _parse_unix_timestamp(call_obj.get('timestamp') or call_obj.get('start_time'))
    dur_suffix = f' ({duration_seconds}s)' if duration_seconds is not None else ''
    summary_text = f'WhatsApp {direction} call ({call_status}){dur_suffix} — {peer_phone}'

    upserted = 0
    for target_type, target_record in targets:
        existing = None
        if call_id:
            existing = Activity.objects.filter(
                workspace=workspace,
                activity_type=Activity.TYPE_CALL,
                call_channel='whatsapp',
                target_object_type=target_type,
                target_object_id=target_record.id,
                external_message_id=call_id,
            ).first()

        if existing is not None:
            existing.call_status = call_status
            if duration_seconds is not None:
                existing.call_duration_seconds = duration_seconds
            existing.summary = summary_text
            existing.sent_at = sent_at
            existing.save(update_fields=['call_status', 'call_duration_seconds', 'summary', 'sent_at', 'updated_at'])
            upserted += 1
        else:
            Activity.objects.create(
                workspace=workspace,
                activity_type=Activity.TYPE_CALL,
                target_object_type=target_type,
                target_object_id=target_record.id,
                summary=summary_text,
                is_completed=True,
                owner=getattr(target_record, 'owner', None),
                visibility=getattr(target_record, 'visibility', Activity.VISIBILITY_WORKSPACE) or Activity.VISIBILITY_WORKSPACE,
                shared_role=getattr(target_record, 'shared_role', None),
                external_message_id=call_id,
                sent_at=sent_at,
                whatsapp_is_synced=True,
                call_channel='whatsapp',
                call_direction=direction,
                call_status=call_status,
                call_duration_seconds=duration_seconds,
            )
            upserted += 1

    return {'matched': upserted, 'skipped': 0}


def handle_whatsapp_webhook(
    raw_body: bytes,
    signature_header: str,
    workspace_slug: str | None = None,
) -> dict:
    """Verify Meta X-Hub-Signature-256 and ingest WhatsApp messages, audio, and call events."""
    try:
        payload = json.loads((raw_body or b'{}').decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CrmDomainError('Webhook body must be valid JSON.', status_code=400) from exc

    if not isinstance(payload, dict):
        raise CrmDomainError('Webhook payload must be a JSON object.', status_code=400)

    conn = None
    if workspace_slug:
        conn = WhatsAppConnection.objects.select_related('workspace').filter(
            workspace__slug=workspace_slug,
        ).first()
        if conn is None or conn.status != WhatsAppConnection.STATUS_CONNECTED:
            app_secret = _resolve_effective_app_secret(conn)
            if app_secret:
                try:
                    verify_whatsapp_webhook_signature(raw_body, signature_header, app_secret)
                except WhatsAppError as exc:
                    raise CrmDomainError(str(exc), status_code=exc.status_code) from exc
            return {'ok': True, 'ignored': True, 'reason': 'workspace_whatsapp_disconnected'}
    else:
        phone_number_id = _extract_phone_number_id_from_payload(payload)
        if phone_number_id:
            conn = WhatsAppConnection.objects.select_related('workspace').filter(
                phone_number_id=phone_number_id,
                status=WhatsAppConnection.STATUS_CONNECTED,
            ).first()
        if conn is None:
            platform_secret = (getattr(settings, 'WHATSAPP_APP_SECRET', '') or '').strip()
            if not platform_secret:
                raise CrmDomainError(
                    'No connected WhatsApp workspace or platform App Secret configured.',
                    status_code=503,
                )
            try:
                verify_whatsapp_webhook_signature(raw_body, signature_header, platform_secret)
            except WhatsAppError as exc:
                raise CrmDomainError(str(exc), status_code=exc.status_code) from exc
            return {'ok': True, 'ignored': True, 'reason': 'no_matching_connected_workspace'}

    app_secret = _resolve_effective_app_secret(conn)
    try:
        verify_whatsapp_webhook_signature(raw_body, signature_header, app_secret)
    except WhatsAppError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    access_token = decrypt_whatsapp_secret(conn.encrypted_access_token)
    workspace = conn.workspace
    business_phone = conn.display_phone_number or conn.phone_number_id

    logged_count = 0
    skipped_unknown = 0
    status_updates = 0

    for entry in payload.get('entry') or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get('changes') or []:
            if not isinstance(change, dict):
                continue
            field = str(change.get('field') or '').strip().lower()
            value = change.get('value')
            if not isinstance(value, dict):
                continue

            if field in ('messages', ''):
                for msg in value.get('messages') or []:
                    if isinstance(msg, dict):
                        res = _process_whatsapp_message_event(
                            workspace,
                            conn,
                            access_token,
                            msg,
                            direction='inbound',
                            business_phone=business_phone,
                        )
                        logged_count += res['matched']
                        skipped_unknown += res['skipped']

                for echo in value.get('message_echoes') or value.get('smb_message_echoes') or []:
                    if isinstance(echo, dict):
                        res = _process_whatsapp_message_event(
                            workspace,
                            conn,
                            access_token,
                            echo,
                            direction='outbound',
                            business_phone=business_phone,
                        )
                        logged_count += res['matched']
                        skipped_unknown += res['skipped']

                for st in value.get('statuses') or []:
                    if isinstance(st, dict):
                        st_id = str(st.get('id') or '').strip()
                        st_val = str(st.get('status') or '').strip().lower()
                        if st_id and st_val:
                            updated = Activity.objects.filter(
                                workspace=workspace,
                                activity_type=Activity.TYPE_WHATSAPP,
                                external_message_id=st_id,
                            ).update(whatsapp_status=st_val[:32])
                            status_updates += updated

            if field == 'smb_message_echoes':
                for echo in value.get('message_echoes') or value.get('messages') or []:
                    if isinstance(echo, dict):
                        res = _process_whatsapp_message_event(
                            workspace,
                            conn,
                            access_token,
                            echo,
                            direction='outbound',
                            business_phone=business_phone,
                        )
                        logged_count += res['matched']
                        skipped_unknown += res['skipped']

            if (field == 'calls' or value.get('calls')) and conn.calling_enabled:
                for call_obj in value.get('calls') or []:
                    if isinstance(call_obj, dict):
                        res = _process_whatsapp_call_event(workspace, call_obj)
                        logged_count += res['matched']
                        skipped_unknown += res['skipped']

    WhatsAppConnection.objects.filter(pk=conn.pk).update(
        last_webhook_at=timezone.now(),
        updated_at=timezone.now(),
    )
    if logged_count > 0 or status_updates > 0:
        invalidate_workspace_cache(workspace.id, domains=[DOMAIN_RECORDS])

    return {
        'ok': True,
        'workspace': workspace.slug,
        'logged_count': logged_count,
        'skipped_unknown': skipped_unknown,
        'status_updates': status_updates,
    }
