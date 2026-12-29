"""HTTP views for workspace seat billing, 60-day trial, card & mobile money prepay (S8.1)."""

from __future__ import annotations

from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.seat_billing_service import (
    get_seat_billing_overview,
    get_seat_pricing_config,
    initiate_card_seat_payment,
    initiate_mobile_money_prepay,
    initiate_trial_card_authorization,
    update_seat_billing_settings,
    verify_seat_billing_payment,
)


@require_GET
def public_seat_pricing_view(request):
    """Public configured GHS per-seat pricing and 60-day trial terms."""
    return JsonResponse(get_seat_pricing_config(), status=200)


@require_http_methods(['GET', 'PATCH'])
def workspace_seat_billing_view(request, slug: str):
    """Return billing overview or update Owner-managed seat billing settings."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    if request.method == 'GET':
        try:
            return JsonResponse(get_seat_billing_overview(workspace, user), status=200)
        except CrmDomainError as exc:
            return JsonResponse({'error': exc.message}, status=exc.status_code)

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(update_seat_billing_settings(workspace, user, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_seat_billing_trial_view(request, slug: str):
    """Initialize Paystack card authorization for the one-time 60-day trial (Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(initiate_trial_card_authorization(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_seat_billing_card_payment_view(request, slug: str):
    """Initialize Paystack card checkout to pay a seat period or update the saved card (Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(initiate_card_seat_payment(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_seat_billing_mobile_money_view(request, slug: str):
    """Initialize a one-time prepaid mobile money payment (MTN, Telecel, AirtelTigo; Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(initiate_mobile_money_prepay(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_seat_billing_verify_view(request, slug: str):
    """Verify a Paystack seat billing reference after checkout redirect (Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(
            verify_seat_billing_payment(workspace, user, payload.get('reference', '')),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
