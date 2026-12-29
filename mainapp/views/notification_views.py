from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.notification_service import (
    acknowledge_reminder,
    dismiss_notification,
    get_notification_center_payload,
    get_or_create_notification_preferences,
    mark_all_notifications_read,
    mark_notification_read,
    serialize_notification_preferences,
    update_notification_preferences,
)


@require_http_methods(['GET'])
def workspace_notifications_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(get_notification_center_payload(user, workspace), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_notification_read_view(request, slug: str, notification_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(
            {'notification': mark_notification_read(user, workspace, notification_id)},
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_notifications_read_all_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(mark_all_notifications_read(user, workspace), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_notification_dismiss_view(request, slug: str, notification_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(dismiss_notification(user, workspace, notification_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH'])
def workspace_notification_preferences_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            pref = get_or_create_notification_preferences(user, workspace)
            return JsonResponse(
                {'preferences': serialize_notification_preferences(pref)},
                status=200,
            )
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(
            {'preferences': update_notification_preferences(user, workspace, payload)},
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_reminder_ack_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(acknowledge_reminder(user, workspace, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
