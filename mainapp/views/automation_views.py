from datetime import date

from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.automation_service import (
    create_automation_rule,
    delete_automation_rule,
    get_automation_detail,
    list_automation_executions,
    list_automation_target_records,
    list_automations,
    require_automations_switch,
    run_rule_manually,
    run_scheduled_automations,
    update_automation_rule,
)


@require_http_methods(['GET', 'POST'])
def workspace_automations_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(list_automations(workspace, user), status=200)
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(create_automation_rule(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH', 'DELETE'])
def workspace_automation_detail_view(request, slug: str, rule_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(get_automation_detail(workspace, user, rule_id), status=200)
        if request.method == 'DELETE':
            return JsonResponse(delete_automation_rule(workspace, user, rule_id), status=200)
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(update_automation_rule(workspace, user, rule_id, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET'])
def workspace_automation_executions_view(request, slug: str, rule_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(list_automation_executions(workspace, user, rule_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET'])
def workspace_automation_target_records_view(request, slug: str, rule_id: int):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(
            list_automation_target_records(workspace, user, rule_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_automation_run_view(request, slug: str, rule_id: int):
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
        return JsonResponse(run_rule_manually(workspace, user, rule_id, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_automations_run_scheduled_view(request, slug: str):
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        require_automations_switch(user, workspace)
        as_of_date = None
        if request.body:
            parsed, parse_error = parse_json_object(request)
            if parse_error is not None:
                return parse_error
            raw_as_of = str(parsed.get('as_of') or '').strip()
            if raw_as_of:
                try:
                    as_of_date = date.fromisoformat(raw_as_of)
                except ValueError as exc:
                    raise CrmDomainError('as_of must be YYYY-MM-DD.', status_code=400) from exc
        return JsonResponse(
            run_scheduled_automations(workspace=workspace, as_of_date=as_of_date),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
