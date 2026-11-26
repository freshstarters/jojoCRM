from django.http import JsonResponse
from django.views.decorators.http import require_http_methods, require_POST

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.saved_view_service import (
    create_saved_view,
    delete_saved_view,
    get_saved_view_detail,
    list_saved_views,
    set_default_saved_view,
    update_saved_view,
)


@require_http_methods(['GET', 'POST'])
def workspace_saved_views_view(request, slug: str, object_key: str):
    """List (GET) or create (POST) saved list views for a CRM object."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            payload = list_saved_views(workspace, user, object_key)
            return JsonResponse(payload, status=200)

        body, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        payload = create_saved_view(workspace, user, object_key, body)
        return JsonResponse(payload, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH', 'PUT', 'DELETE'])
def workspace_saved_view_detail_view(request, slug: str, object_key: str, view_id: int):
    """Retrieve, update, or delete one saved list view."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            payload = get_saved_view_detail(workspace, user, object_key, view_id)
            return JsonResponse(payload, status=200)

        if request.method == 'DELETE':
            payload = delete_saved_view(workspace, user, object_key, view_id)
            return JsonResponse(payload, status=200)

        body, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        payload = update_saved_view(workspace, user, object_key, view_id, body)
        return JsonResponse(payload, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_saved_view_set_default_view(request, slug: str, object_key: str, view_id: int):
    """Mark one of the caller's saved views as their default for that object."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        payload = set_default_saved_view(workspace, user, object_key, view_id)
        return JsonResponse(payload, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
