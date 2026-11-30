"""HTTP views for S5.3 dashboard and record page layout builders."""

from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.layout_service import (
    get_dashboard_layout,
    get_record_layout,
    reset_record_layout,
    reset_user_dashboard_layout,
    save_record_layout,
    save_user_dashboard_layout,
    save_workspace_dashboard_layout,
)


@require_http_methods(['GET', 'PUT', 'DELETE'])
def workspace_dashboard_layout_view(request, slug: str):
    """GET effective dashboard layout, PUT personal widget layout, or DELETE to reset to default."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(get_dashboard_layout(workspace, user), status=200)
        if request.method == 'DELETE':
            return JsonResponse(reset_user_dashboard_layout(workspace, user), status=200)

        body, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        payload = save_user_dashboard_layout(workspace, user, body.get('widgets'))
        return JsonResponse(payload, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PUT'])
def workspace_dashboard_default_layout_view(request, slug: str):
    """PUT workspace default dashboard widget layout (requires theme_and_layouts or Owner)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    body, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        payload = save_workspace_dashboard_layout(workspace, user, body.get('widgets'))
        return JsonResponse(payload, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PUT', 'DELETE'])
def workspace_record_layout_view(request, slug: str, object_key: str):
    """GET, PUT, or DELETE (reset) ordered sections and fields for a record page."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(get_record_layout(workspace, user, object_key), status=200)
        if request.method == 'DELETE':
            return JsonResponse(reset_record_layout(workspace, user, object_key), status=200)

        body, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        payload = save_record_layout(workspace, user, object_key, body.get('sections'))
        return JsonResponse(payload, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
