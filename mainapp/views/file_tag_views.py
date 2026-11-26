import re

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET, require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.file_service import (
    delete_record_file,
    get_file_download_payload,
    list_record_files,
    upload_record_file,
)
from ..service.tag_service import (
    apply_tag_to_record,
    create_workspace_tag,
    delete_workspace_tag,
    get_record_tags,
    list_workspace_tags,
    remove_tag_from_record,
)


@require_http_methods(['GET', 'POST'])
def workspace_tags_view(request, slug: str):
    """List (GET) or create (POST) built-in workspace tags."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(
                list_workspace_tags(workspace, user, q=request.GET.get('q')),
                status=200,
            )

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(
            create_workspace_tag(
                workspace,
                user,
                name=payload.get('name', ''),
                color=payload.get('color', 'neutral'),
            ),
            status=201,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['DELETE'])
def workspace_tag_detail_view(request, slug: str, tag_id: int):
    """Delete a workspace tag."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(delete_workspace_tag(workspace, user, tag_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'POST'])
def workspace_record_tags_view(request, slug: str, object_key: str, record_id: int):
    """List (GET) or apply (POST) tags on any workspace CRM record."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(
                get_record_tags(workspace, user, object_key, record_id),
                status=200,
            )

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        result = apply_tag_to_record(
            workspace,
            user,
            object_key,
            record_id,
            tag_id=payload.get('tag_id'),
            name=payload.get('name'),
            color=payload.get('color'),
        )
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['DELETE'])
def workspace_record_tag_detail_view(request, slug: str, object_key: str, record_id: int, tag_id: int):
    """Remove a tag link from a single CRM record (the workspace tag itself stays intact)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(
            remove_tag_from_record(workspace, user, object_key, record_id, tag_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'POST'])
def workspace_record_files_view(request, slug: str, object_key: str, record_id: int):
    """List (GET) or upload (POST) file attachments on any workspace CRM record."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(
                list_record_files(workspace, user, object_key, record_id),
                status=200,
            )

        uploaded_file = request.FILES.get('file')
        notes = request.POST.get('notes', '') if hasattr(request, 'POST') else ''
        result = upload_record_file(
            workspace,
            user,
            object_key,
            record_id,
            uploaded_file,
            notes=notes,
        )
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_record_file_download_view(request, slug: str, object_key: str, record_id: int, file_id: int):
    """Stream a file attachment from Cloudflare R2 through Django after permission checks."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        attachment, data, content_type = get_file_download_payload(
            workspace, user, object_key, record_id, file_id
        )
        safe_name = re.sub(r'[^A-Za-z0-9._-]+', '-', attachment.name or f'file-{attachment.id}').strip('-') or 'file'
        disposition = 'inline' if request.GET.get('disposition') == 'inline' else 'attachment'
        response = HttpResponse(data, content_type=content_type)
        response['Content-Disposition'] = f'{disposition}; filename="{safe_name}"'
        response['Cache-Control'] = 'private, no-store'
        return response
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['DELETE'])
def workspace_record_file_detail_view(request, slug: str, object_key: str, record_id: int, file_id: int):
    """Delete a file attachment from Cloudflare R2 and remove its database record."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(
            delete_record_file(workspace, user, object_key, record_id, file_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
