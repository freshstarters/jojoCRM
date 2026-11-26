import os
import re
import uuid

from django.db import transaction

from ..helpers.crm_errors import CrmDomainError
from ..integrations.storage import (
    MAX_FILE_SIZE_BYTES,
    StorageConfigurationError,
    StorageOperationError,
    delete_object,
    get_object,
    put_object,
)
from ..models import AuditLog, FileAttachment
from .audit_service import record_audit_event
from .role_service import (
    is_workspace_owner,
    user_has_object_right,
)
from .tag_service import _get_crm_helpers, _record_display_label, _resolve_target_record


def _sanitize_filename(raw_name: str | None) -> str:
    base = os.path.basename((raw_name or '').strip())
    if not base:
        raise CrmDomainError('File name is required.', status_code=400)
    cleaned = re.sub(r'[\x00-\x1f\x7f]+', '', base).strip()
    if not cleaned:
        raise CrmDomainError('File name is invalid.', status_code=400)
    return cleaned[:255]


def _serialize_uploader(user) -> dict | None:
    if user is None:
        return None
    full_name = ''
    if hasattr(user, 'get_full_name'):
        full_name = (user.get_full_name() or '').strip()
    return {
        'id': user.id,
        'email': getattr(user, 'email', ''),
        'name': full_name or getattr(user, 'email', ''),
    }


def serialize_file_attachment(attachment: FileAttachment) -> dict:
    return {
        'id': attachment.id,
        'target_object_type': attachment.target_object_type,
        'target_object_id': attachment.target_object_id,
        'name': attachment.name,
        'file_size': attachment.file_size,
        'mime_type': attachment.mime_type or 'application/octet-stream',
        'notes': attachment.notes,
        'uploaded_by': _serialize_uploader(attachment.uploaded_by),
        'created_at': attachment.created_at.isoformat() if attachment.created_at else None,
    }


def get_record_files_list(workspace, object_key: str, record_id: int) -> list[dict]:
    """Fetch serialized file attachments for a target record."""
    if workspace is None:
        return []
    qs = (
        FileAttachment.objects.filter(
            workspace=workspace,
            target_object_type=object_key,
            target_object_id=record_id,
        )
        .select_related('uploaded_by')
        .order_by('-created_at', '-id')
    )
    return [serialize_file_attachment(item) for item in qs[:200]]


def list_record_files(workspace, user, raw_object_key: str, record_id: int) -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    object_key, record = _resolve_target_record(
        workspace, user, raw_object_key, record_id, required_action='read'
    )
    ensure_object_permission(user, workspace, 'file', 'read')
    return {'files': get_record_files_list(workspace, object_key, record.id)}


@transaction.atomic
def upload_record_file_bytes(
    workspace,
    user,
    raw_object_key: str,
    record_id: int,
    *,
    filename: str,
    data: bytes,
    content_type: str = 'application/octet-stream',
    notes: str = '',
) -> dict:
    _, ensure_object_permission, _ = _get_crm_helpers()
    object_key, record = _resolve_target_record(
        workspace, user, raw_object_key, record_id, required_action='update'
    )
    ensure_object_permission(user, workspace, 'file', 'create')

    safe_name = _sanitize_filename(filename)
    file_bytes = data if isinstance(data, (bytes, bytearray)) else bytes(data)
    file_size = len(file_bytes)
    if file_size > MAX_FILE_SIZE_BYTES:
        raise CrmDomainError(
            'File exceeds the maximum allowed size of 100 MB.',
            status_code=400,
        )

    safe_storage_segment = re.sub(r'[^A-Za-z0-9._-]+', '-', safe_name).strip('-') or 'file'
    storage_key = (
        f'workspaces/{workspace.id}/{object_key}/{record.id}/'
        f'{uuid.uuid4().hex}/{safe_storage_segment}'
    )
    resolved_mime = (content_type or 'application/octet-stream').strip()[:120] or 'application/octet-stream'

    try:
        put_object(storage_key, file_bytes, content_type=resolved_mime)
    except (StorageConfigurationError, StorageOperationError) as exc:
        raise CrmDomainError(exc.message, status_code=exc.status_code) from exc

    attachment = FileAttachment.objects.create(
        workspace=workspace,
        target_object_type=object_key,
        target_object_id=record.id,
        name=safe_name,
        file_size=file_size,
        mime_type=resolved_mime,
        storage_key=storage_key,
        uploaded_by=user,
        notes=(notes or '').strip(),
    )
    record_audit_event(
        workspace=workspace,
        object_type=object_key,
        object_id=record.id,
        record_label=_record_display_label(record, object_key),
        action=AuditLog.ACTION_UPDATE,
        field_name='files',
        previous_value=None,
        new_value=safe_name,
        actor_user=user,
        record=record,
    )
    return {
        'file': serialize_file_attachment(attachment),
        'files': get_record_files_list(workspace, object_key, record.id),
    }


def upload_record_file(
    workspace,
    user,
    raw_object_key: str,
    record_id: int,
    uploaded_file,
    *,
    notes: str = '',
) -> dict:
    if uploaded_file is None:
        raise CrmDomainError('A file upload is required.', status_code=400)
    reported_size = getattr(uploaded_file, 'size', None)
    if reported_size is not None and int(reported_size) > MAX_FILE_SIZE_BYTES:
        raise CrmDomainError(
            'File exceeds the maximum allowed size of 100 MB.',
            status_code=400,
        )
    data = uploaded_file.read()
    return upload_record_file_bytes(
        workspace,
        user,
        raw_object_key,
        record_id,
        filename=getattr(uploaded_file, 'name', '') or 'upload',
        data=data,
        content_type=getattr(uploaded_file, 'content_type', None) or 'application/octet-stream',
        notes=notes,
    )


def get_file_download_payload(
    workspace,
    user,
    raw_object_key: str,
    record_id: int,
    file_id: int,
) -> tuple[FileAttachment, bytes, str]:
    _, ensure_object_permission, _ = _get_crm_helpers()
    object_key, record = _resolve_target_record(
        workspace, user, raw_object_key, record_id, required_action='read'
    )
    ensure_object_permission(user, workspace, 'file', 'read')

    attachment = FileAttachment.objects.filter(
        workspace=workspace,
        id=file_id,
        target_object_type=object_key,
        target_object_id=record.id,
    ).first()
    if attachment is None:
        raise CrmDomainError('File attachment not found.', status_code=404)

    try:
        data, content_type = get_object(attachment.storage_key)
    except (StorageConfigurationError, StorageOperationError) as exc:
        raise CrmDomainError(exc.message, status_code=exc.status_code) from exc

    resolved_type = attachment.mime_type or content_type or 'application/octet-stream'
    return attachment, data, resolved_type


@transaction.atomic
def delete_record_file(
    workspace,
    user,
    raw_object_key: str,
    record_id: int,
    file_id: int,
) -> dict:
    object_key, record = _resolve_target_record(
        workspace, user, raw_object_key, record_id, required_action='read'
    )
    attachment = FileAttachment.objects.filter(
        workspace=workspace,
        id=file_id,
        target_object_type=object_key,
        target_object_id=record.id,
    ).first()
    if attachment is None:
        raise CrmDomainError('File attachment not found.', status_code=404)

    can_delete = (
        is_workspace_owner(user, workspace)
        or user_has_object_right(user, workspace, object_key, 'update')
        or (attachment.uploaded_by_id is not None and attachment.uploaded_by_id == user.id)
    )
    if not can_delete:
        raise CrmDomainError(
            'You do not have permission to delete this file attachment.',
            status_code=403,
        )

    try:
        delete_object(attachment.storage_key)
    except (StorageConfigurationError, StorageOperationError) as exc:
        raise CrmDomainError(exc.message, status_code=exc.status_code) from exc

    file_name = attachment.name
    attachment_pk = attachment.id
    attachment.delete()

    record_audit_event(
        workspace=workspace,
        object_type=object_key,
        object_id=record.id,
        record_label=_record_display_label(record, object_key),
        action=AuditLog.ACTION_UPDATE,
        field_name='files',
        previous_value=file_name,
        new_value=None,
        actor_user=user,
        record=record,
    )
    return {
        'deleted': True,
        'file_id': attachment_pk,
        'files': get_record_files_list(workspace, object_key, record.id),
    }
