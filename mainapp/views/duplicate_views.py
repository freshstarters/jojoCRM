from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.duplicate_service import (
    confirm_duplicate_suggestion,
    dismiss_duplicate_suggestion,
    list_duplicate_suggestions,
    reopen_duplicate_suggestion,
    scan_workspace_duplicates,
)


@require_http_methods(['GET'])
def workspace_duplicates_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    object_key = (request.GET.get('object_key') or '').strip().lower() or None
    status = (request.GET.get('status') or 'pending').strip().lower()
    try:
        return JsonResponse(
            list_duplicate_suggestions(workspace, user, object_key=object_key, status=status),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_duplicates_scan_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload = {}
    if request.body:
        parsed, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        payload = parsed
    raw_key = payload.get('object_key')
    object_key = str(raw_key).strip().lower() if raw_key else None
    try:
        return JsonResponse(scan_workspace_duplicates(workspace, user, object_key=object_key), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_duplicate_confirm_view(request, slug: str, suggestion_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload = {}
    if request.body:
        parsed, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        payload = parsed
    raw_primary = payload.get('primary_record_id')
    primary_record_id = None
    if raw_primary is not None and raw_primary != '':
        try:
            primary_record_id = int(raw_primary)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'primary_record_id must be an integer.'}, status=400)
    try:
        return JsonResponse(
            confirm_duplicate_suggestion(
                workspace, user, suggestion_id, primary_record_id=primary_record_id
            ),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_duplicate_dismiss_view(request, slug: str, suggestion_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        return JsonResponse(dismiss_duplicate_suggestion(workspace, user, suggestion_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_duplicate_reopen_view(request, slug: str, suggestion_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        return JsonResponse(reopen_duplicate_suggestion(workspace, user, suggestion_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
