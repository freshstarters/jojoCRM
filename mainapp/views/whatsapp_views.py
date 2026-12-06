"""WhatsApp Business Cloud API, record send, and Meta webhook views (S6.6)."""

import json

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.whatsapp_service import (
    connect_whatsapp,
    disconnect_whatsapp,
    get_whatsapp_status,
    handle_whatsapp_webhook,
    send_record_whatsapp,
    verify_whatsapp_webhook_challenge,
)


@require_GET
def workspace_whatsapp_view(request, slug: str):
    """Return workspace WhatsApp Business connection status and webhook URLs."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(get_whatsapp_status(workspace, user), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_whatsapp_connect_view(request, slug: str):
    """Connect and verify a workspace WhatsApp Business phone number (Owner-only)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(connect_whatsapp(workspace, user, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_whatsapp_disconnect_view(request, slug: str):
    """Disconnect WhatsApp Business for a workspace while preserving existing timeline logs."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(disconnect_whatsapp(workspace, user), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_POST
def workspace_record_send_whatsapp_view(request, slug: str, object_key: str, record_id: int):
    """Send an outbound WhatsApp text, audio, or template message from a Contact or Lead."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    content_type = (request.content_type or '').lower()
    if content_type.startswith('multipart/form-data'):
        mode = (request.POST.get('mode') or 'audio').strip()
        body = request.POST.get('body') or ''
        template_name = request.POST.get('template_name') or ''
        template_language = request.POST.get('template_language') or 'en_US'
        raw_params = request.POST.get('body_parameters') or ''
        try:
            body_parameters = json.loads(raw_params) if raw_params.strip().startswith('[') else [
                p.strip() for p in raw_params.split(',') if p.strip()
            ]
        except json.JSONDecodeError:
            body_parameters = [p.strip() for p in raw_params.split(',') if p.strip()]
        uploaded_audio = request.FILES.get('audio_file') or request.FILES.get('file')
    else:
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        mode = str(payload.get('mode') or 'text')
        body = str(payload.get('body') or '')
        template_name = str(payload.get('template_name') or '')
        template_language = str(payload.get('template_language') or 'en_US')
        raw_params = payload.get('body_parameters')
        if isinstance(raw_params, list):
            body_parameters = [str(p) for p in raw_params]
        elif isinstance(raw_params, str):
            body_parameters = [p.strip() for p in raw_params.split(',') if p.strip()]
        else:
            body_parameters = []
        uploaded_audio = None

    try:
        result = send_record_whatsapp(
            workspace,
            user,
            object_key,
            record_id,
            mode=mode,
            body=body,
            template_name=template_name,
            template_language=template_language,
            body_parameters=body_parameters,
            uploaded_audio=uploaded_audio,
        )
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def whatsapp_webhook_view(request, slug: str | None = None):
    """Handle Meta WhatsApp Cloud API webhook verification (GET) and signed events (POST)."""
    if request.method == 'GET':
        try:
            challenge = verify_whatsapp_webhook_challenge(request.GET, workspace_slug=slug)
            return HttpResponse(challenge, content_type='text/plain', status=200)
        except CrmDomainError as exc:
            return JsonResponse({'error': exc.message}, status=exc.status_code)

    signature_header = request.headers.get('X-Hub-Signature-256', '')
    try:
        result = handle_whatsapp_webhook(
            request.body,
            signature_header,
            workspace_slug=slug,
        )
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
