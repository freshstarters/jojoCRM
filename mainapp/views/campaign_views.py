"""HTTP views for Campaign member list management (S4.2)."""

from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.campaign_service import (
    add_campaign_members,
    get_campaign_send_preview,
    list_campaign_members,
    remove_campaign_member,
    send_campaign,
)


@require_http_methods(['GET', 'POST'])
def workspace_campaign_members_view(request, slug: str, record_id: int):
    """List (GET) or add (POST) Contact/Lead members on a Campaign."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(list_campaign_members(workspace, user, record_id), status=200)

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(add_campaign_members(workspace, user, record_id, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['DELETE'])
def workspace_campaign_member_detail_view(request, slug: str, record_id: int, member_id: int):
    """Remove a Contact/Lead member entry from a Campaign."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(
            remove_campaign_member(workspace, user, record_id, member_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_campaign_send_preview_view(request, slug: str, record_id: int):
    """Return channel readiness, recipient breakdown, and cost estimate before sending a Campaign."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(
            get_campaign_send_preview(workspace, user, record_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_campaign_send_view(request, slug: str, record_id: int):
    """Execute a saved Campaign (email, SMS, or phone-call tasks)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(
            send_campaign(workspace, user, record_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
