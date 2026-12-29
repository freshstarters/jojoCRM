"""HTTP views for SMS wallet, Sender ID submission, Paystack top-ups, SMS send, and webhooks (S6.3)."""

from __future__ import annotations

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..integrations.arkesel import ArkeselError
from ..integrations.paystack import PaystackError, verify_paystack_webhook_signature
from ..service.seat_billing_service import (
    handle_seat_billing_paystack_webhook,
    is_seat_billing_webhook_payload,
)
from ..service.sms_wallet_service import (
    get_sms_wallet_overview,
    handle_arkesel_webhook,
    handle_paystack_webhook,
    initiate_wallet_topup,
    json_loads_object,
    send_sms_to_recipients,
    submit_sender_id,
    update_wallet_opt_out_text,
    verify_wallet_topup,
)


@require_GET
def workspace_sms_wallet_view(request, slug: str):
    """Return prepaid SMS wallet balance, Sender ID status, config readiness, and ledger."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(get_sms_wallet_overview(workspace, user), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_sms_wallet_sender_id_view(request, slug: str):
    """Submit or replace the workspace SMS Sender ID (Owner-only; waits for Arkesel approval)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(
            submit_sender_id(workspace, user, payload.get('sender_id')),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH'])
def workspace_sms_wallet_settings_view(request, slug: str):
    """Update workspace SMS wallet settings such as per-workspace opt-out text (Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        kwargs = {}
        if 'inbound_shortcode' in payload:
            kwargs['raw_inbound_shortcode'] = payload.get('inbound_shortcode')
            kwargs['update_inbound_shortcode'] = True
        return JsonResponse(
            update_wallet_opt_out_text(workspace, user, payload.get('opt_out_text', ''), **kwargs),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_sms_wallet_topups_view(request, slug: str):
    """Initialize a Paystack GHS top-up (card + mobile money) for the workspace Owner."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(initiate_wallet_topup(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_sms_wallet_topup_verify_view(request, slug: str):
    """Verify a Paystack top-up reference after redirect back to Settings (Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(
            verify_wallet_topup(workspace, user, payload.get('reference', '')),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_sms_wallet_send_view(request, slug: str):
    """Send SMS to selected consented Contacts/Leads via Arkesel against the prepaid GHS wallet."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        result = send_sms_to_recipients(
            workspace=workspace,
            user=user,
            raw_recipients=payload.get('recipients'),
            raw_message=payload.get('message', ''),
        )
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@csrf_exempt
@require_POST
def paystack_webhook_view(request):
    """Receive and verify Paystack webhooks for seat billing and SMS wallet top-ups."""
    legacy_signature = request.META.get('HTTP_X_PAYSTACK_SIGNATURE', '')
    v2_signature = request.META.get('HTTP_PAYSTACK_SIGNATURE', '')
    raw_body = request.body or b''
    try:
        verify_paystack_webhook_signature(
            raw_body,
            legacy_signature,
            paystack_v2_signature_header=v2_signature,
        )
        try:
            payload = json_loads_object(raw_body)
        except ValueError:
            return JsonResponse({'error': 'Webhook body must be valid JSON.'}, status=400)

        if is_seat_billing_webhook_payload(payload):
            result = handle_seat_billing_paystack_webhook(payload)
        else:
            result = handle_paystack_webhook(
                raw_body,
                legacy_signature,
                paystack_v2_signature_header=v2_signature,
            )
        return JsonResponse(result, status=200)
    except PaystackError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status_code)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@csrf_exempt
@require_POST
def arkesel_sms_webhook_view(request):
    """Receive and verify Arkesel SMS opt-out and Sender ID review webhook callbacks."""
    signature = request.META.get('HTTP_X_ARKESEL_WEBHOOK_SIGNATURE', '')
    try:
        result = handle_arkesel_webhook(request.body or b'', signature)
        return JsonResponse(result, status=200)
    except ArkeselError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status_code)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
