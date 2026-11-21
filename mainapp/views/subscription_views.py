from datetime import date

from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.cache_service import build_cached_json_response
from ..service.subscription_service import (
    create_subscription,
    delete_subscription,
    generate_subscription_draft_invoice,
    get_cached_customer_subscriptions_bundle,
    get_subscription,
    run_due_subscription_intervals,
    set_invoice_line_warehouse,
    update_subscription,
)


def _optional_json(request):
    raw_body = (request.body or b'').strip()
    if not raw_body:
        return {}, None
    return parse_json_object(request)


@require_http_methods(['GET', 'POST'])
def workspace_customer_subscriptions_view(request, slug: str):
    """List (GET) or create (POST) customer subscriptions."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        if request.method == 'GET':
            bundle = get_cached_customer_subscriptions_bundle(workspace, user, request.GET)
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
        return JsonResponse(create_subscription(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH', 'PUT', 'DELETE'])
def workspace_customer_subscription_detail_view(request, slug: str, subscription_id: int):
    """Read, edit, or delete one customer subscription."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        if request.method == 'GET':
            return JsonResponse(get_subscription(workspace, user, subscription_id), status=200)
        if request.method == 'DELETE':
            return JsonResponse(delete_subscription(workspace, user, subscription_id), status=200)
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(update_subscription(workspace, user, subscription_id, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_customer_subscription_generate_invoice_view(request, slug: str, subscription_id: int):
    """Create the Draft invoice for the subscription's current interval."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload, parse_error = _optional_json(request)
    if parse_error is not None:
        return parse_error
    try:
        result = generate_subscription_draft_invoice(workspace, user, subscription_id, payload)
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_customer_subscriptions_run_due_view(request, slug: str):
    """Generate a Draft invoice for every Active subscription due today or earlier."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload, parse_error = _optional_json(request)
    if parse_error is not None:
        return parse_error
    as_of = None
    if payload.get('as_of'):
        try:
            as_of = date.fromisoformat(str(payload['as_of']))
        except ValueError:
            return JsonResponse({'error': 'as_of must be formatted as YYYY-MM-DD.'}, status=400)
    try:
        return JsonResponse(run_due_subscription_intervals(workspace, user, as_of=as_of), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH', 'PUT', 'POST'])
def workspace_invoice_line_warehouse_view(request, slug: str, record_id: int, line_id: int):
    """Choose the warehouse on a Draft invoice line."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error
    try:
        raw = payload.get('warehouse_id', payload.get('warehouse'))
        return JsonResponse(
            set_invoice_line_warehouse(workspace, user, record_id, line_id, raw), status=200
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
