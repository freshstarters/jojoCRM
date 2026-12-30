"""HTTP endpoints for S8.3 privacy notice, workspace export, and permanent deletion."""

from __future__ import annotations

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.privacy_service import (
    build_privacy_notice_payload,
    build_workspace_export_zip,
    delete_workspace_permanently,
)


@require_GET
def public_privacy_notice_view(request):
    """Return the public Privacy Notice & Data Processing Terms."""
    try:
        payload = build_privacy_notice_payload()
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)

    response = JsonResponse(payload, status=200)
    response['Cache-Control'] = 'public, max-age=300'
    return response


@require_GET
def workspace_privacy_view(request, slug: str):
    """Return the Privacy Notice plus workspace acceptance, export, and delete status."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        payload = build_privacy_notice_payload(workspace=workspace, user=user)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)

    response = JsonResponse(payload, status=200)
    response['Cache-Control'] = 'private, no-store'
    response['Vary'] = 'Cookie'
    return response


@require_GET
def workspace_export_view(request, slug: str):
    """Download a full Owner-only ZIP archive of all workspace data (allowed when unpaid)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        zip_bytes, filename = build_workspace_export_zip(workspace, user)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)

    response = HttpResponse(zip_bytes, content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Content-Length'] = str(len(zip_bytes))
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_POST
def workspace_delete_view(request, slug: str):
    """Permanently delete a workspace, its R2 files, sessions, and DB records (Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    raw_slug = payload.get('confirm_slug')
    confirm_slug = raw_slug if isinstance(raw_slug, str) else ''
    confirm_permanent = payload.get('confirm_permanent') is True
    raw_password = payload.get('password')
    password = raw_password if isinstance(raw_password, str) else ''

    try:
        result = delete_workspace_permanently(
            workspace,
            user,
            confirm_slug=confirm_slug,
            confirm_permanent=confirm_permanent,
            password=password,
            request=request,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)

    return JsonResponse(result, status=200)
