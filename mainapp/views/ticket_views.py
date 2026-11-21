from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.cache_service import build_cached_json_response
from ..service.ticket_status_service import (
    add_ticket_status,
    get_cached_workspace_ticket_statuses_bundle,
    remove_ticket_status,
    reorder_ticket_statuses,
    update_ticket_status,
)


def _parse_optional_json_object(request):
    raw_body = (request.body or b'').strip()
    if not raw_body:
        return {}, None
    return parse_json_object(request)


@require_http_methods(['GET', 'POST'])
def workspace_ticket_statuses_view(request, slug: str):
    """Fetch (GET) or create (POST) configurable workspace ticket statuses."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            bundle = get_cached_workspace_ticket_statuses_bundle(workspace, user)
            return build_cached_json_response(
                request,
                body_text=bundle['body_text'],
                etag=bundle['etag'],
                cache_control='private, no-cache',
                vary='Cookie',
                cache_hit=bundle['cache_hit'],
            )

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(add_ticket_status(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH', 'PUT', 'DELETE'])
def workspace_ticket_status_detail_view(request, slug: str, status_id: int):
    """Rename/recolor (PATCH/PUT) or remove (DELETE) a ticket status with reassignment guard."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'DELETE':
            payload, parse_error = _parse_optional_json_object(request)
            if parse_error is not None:
                return parse_error
            replacement_id = (
                payload.get('replacement_status_id')
                if 'replacement_status_id' in payload
                else payload.get('move_to_status_id')
            )
            if replacement_id is None:
                replacement_id = (
                    request.GET.get('replacement_status_id')
                    or request.GET.get('move_to_status_id')
                )
            result = remove_ticket_status(
                workspace,
                user,
                status_id,
                replacement_status_id=replacement_id,
            )
            return JsonResponse(result, status=200)

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(
            update_ticket_status(workspace, user, status_id, payload),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PUT', 'POST'])
def workspace_ticket_statuses_reorder_view(request, slug: str):
    """Reorder all workspace ticket statuses."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(reorder_ticket_statuses(workspace, user, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
