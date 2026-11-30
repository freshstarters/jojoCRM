from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.custom_table_service import run_custom_table_script_action
from ..service.script_sandbox_service import (
    add_script_allowed_url,
    delete_script_allowed_url,
    list_script_allowed_urls,
)


@require_http_methods(['GET', 'POST'])
def workspace_script_allowlist_view(request, slug: str):
    """List (GET) or add (POST, Owner-only) script HTTPS allowlist URLs."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(list_script_allowed_urls(workspace, user), status=200)
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(add_script_allowed_url(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['DELETE'])
def workspace_script_allowlist_detail_view(request, slug: str, entry_id: int):
    """Delete (DELETE, Owner-only) a script HTTPS allowlist entry."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(delete_script_allowed_url(workspace, user, entry_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_custom_table_scripts_run_view(request, slug: str, table_key: str):
    """Test-run a script expression or re-run script fields on a custom table record."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(
            run_custom_table_script_action(workspace, user, table_key, payload),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
