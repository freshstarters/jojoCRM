from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.ai_assist_service import (
    confirm_ai_assist_run,
    decline_ai_assist_run,
    get_ai_assists_overview,
    run_ai_assist,
)
from ..service.ai_chat_service import (
    create_conversation,
    delete_conversation,
    get_conversation_detail,
    list_conversations,
    send_chat_message,
    update_conversation_context,
)
from ..service.unattended_agent_service import list_record_agent_runs


@require_http_methods(['GET'])
def workspace_ai_assists_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        return JsonResponse(get_ai_assists_overview(workspace, user), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_ai_assist_run_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error
    try:
        return JsonResponse(run_ai_assist(workspace, user, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_ai_assist_confirm_view(request, slug: str, run_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload = {}
    if request.body:
        parsed, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        payload = parsed
    try:
        return JsonResponse(confirm_ai_assist_run(workspace, user, run_id, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_ai_assist_decline_view(request, slug: str, run_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        return JsonResponse(decline_ai_assist_run(workspace, user, run_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET'])
def workspace_record_agent_runs_view(request, slug: str, object_key: str, record_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        return JsonResponse(
            list_record_agent_runs(workspace, user, object_key, record_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'POST'])
def workspace_ai_conversations_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        if request.method == 'GET':
            return JsonResponse(list_conversations(workspace, user), status=200)
        payload = {}
        if request.body:
            parsed, parse_error = parse_json_object(request)
            if parse_error is not None:
                return parse_error
            payload = parsed
        return JsonResponse(create_conversation(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'DELETE'])
def workspace_ai_conversation_detail_view(request, slug: str, conversation_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        if request.method == 'DELETE':
            return JsonResponse(delete_conversation(workspace, user, conversation_id), status=200)
        return JsonResponse(get_conversation_detail(workspace, user, conversation_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH'])
def workspace_ai_conversation_context_view(request, slug: str, conversation_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error
    try:
        return JsonResponse(
            update_conversation_context(workspace, user, conversation_id, payload),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_ai_conversation_messages_view(request, slug: str, conversation_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error
    try:
        return JsonResponse(
            send_chat_message(workspace, user, conversation_id, payload),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_ai_chat_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error
    try:
        return JsonResponse(send_chat_message(workspace, user, None, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
