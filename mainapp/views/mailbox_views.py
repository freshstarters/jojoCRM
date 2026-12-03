from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpResponseRedirect, JsonResponse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import (
    parse_json_object,
    require_verified_user,
    require_workspace_member,
)
from ..integrations.mailbox_providers import (
    MailboxNotConfiguredError,
    MailboxOAuthError,
    MailboxProviderError,
    build_mailbox_authorization_url,
)
from ..models import MailboxConnection
from ..service.mailbox_service import (
    connect_mailbox_from_callback,
    disconnect_mailbox,
    get_mailbox_status_payload,
    send_email_from_record,
    serialize_mailbox_connection,
    sync_user_mailbox,
    update_mailbox_mode,
)

VALID_MAILBOX_PROVIDERS = (
    MailboxConnection.PROVIDER_GOOGLE,
    MailboxConnection.PROVIDER_MICROSOFT,
)


def _app_url(path: str, params: dict | None = None) -> str:
    base = (getattr(settings, 'APP_BASE_URL', 'http://localhost:5173') or '').rstrip('/')
    url = f'{base}/{path.lstrip("/")}'
    if params:
        url = f'{url}?{urlencode(params)}'
    return url


def _settings_security_url(workspace_slug: str, params: dict | None = None) -> str:
    merged = {'tab': 'security'}
    if params:
        merged.update(params)
    return _app_url(f'/{workspace_slug}/settings', merged)


@require_GET
def mailbox_status_view(request):
    """Return the signed-in user's mailbox connection state and provider configuration flags."""
    user, error_response = require_verified_user(request)
    if error_response is not None:
        return error_response
    return JsonResponse(get_mailbox_status_payload(user), status=200)


def _mailbox_start(request, provider: str):
    if provider not in VALID_MAILBOX_PROVIDERS:
        return JsonResponse({'error': 'Unsupported mailbox provider.'}, status=404)

    user, error_response = require_verified_user(request)
    if error_response is not None:
        return error_response

    requested_mode = (request.GET.get('mode') or MailboxConnection.MODE_SEND_ONLY).strip()
    if requested_mode not in (
        MailboxConnection.MODE_SEND_ONLY,
        MailboxConnection.MODE_TWO_WAY,
    ):
        return JsonResponse(
            {'error': 'Mailbox mode must be "send_only" or "two_way_sync".'},
            status=400,
        )

    try:
        authorization_url = build_mailbox_authorization_url(
            request,
            provider,
            user,
            mode=requested_mode,
        )
    except MailboxNotConfiguredError as exc:
        return JsonResponse({'error': str(exc)}, status=503)

    if request.GET.get('response') == 'json':
        return JsonResponse({'authorization_url': authorization_url}, status=200)
    return HttpResponseRedirect(authorization_url)


def _mailbox_callback(request, provider: str):
    if provider not in VALID_MAILBOX_PROVIDERS:
        return JsonResponse({'error': 'Unsupported mailbox provider.'}, status=404)

    user, error_response = require_verified_user(request)
    if error_response is not None:
        return HttpResponseRedirect(
            _app_url('/login', {'auth_error': 'Sign in before connecting a mailbox.'})
        )

    workspace_slug = user.workspace.slug
    try:
        conn = connect_mailbox_from_callback(request, user, provider)
    except MailboxNotConfiguredError as exc:
        return HttpResponseRedirect(
            _settings_security_url(workspace_slug, {'mailbox_error': str(exc)})
        )
    except (MailboxOAuthError, MailboxProviderError) as exc:
        return HttpResponseRedirect(
            _settings_security_url(workspace_slug, {'mailbox_error': str(exc)})
        )

    return HttpResponseRedirect(
        _settings_security_url(
            workspace_slug,
            {'mailbox_connected': provider, 'mailbox_mode': conn.mode},
        )
    )


@require_GET
def google_mailbox_start_view(request):
    return _mailbox_start(request, MailboxConnection.PROVIDER_GOOGLE)


@require_GET
def google_mailbox_callback_view(request):
    return _mailbox_callback(request, MailboxConnection.PROVIDER_GOOGLE)


@require_GET
def microsoft_mailbox_start_view(request):
    return _mailbox_start(request, MailboxConnection.PROVIDER_MICROSOFT)


@require_GET
def microsoft_mailbox_callback_view(request):
    return _mailbox_callback(request, MailboxConnection.PROVIDER_MICROSOFT)


@require_http_methods(['POST', 'DELETE'])
def mailbox_disconnect_view(request):
    """Disconnect the signed-in user's mailbox and clear stored OAuth tokens."""
    user, error_response = require_verified_user(request)
    if error_response is not None:
        return error_response

    disconnected = disconnect_mailbox(user)
    return JsonResponse(
        {
            'ok': True,
            'disconnected': disconnected,
            'mailbox_connection': serialize_mailbox_connection(user),
            'message': (
                'Mailbox disconnected. Further sends and two-way sync copies are disabled until you reconnect.'
                if disconnected
                else 'No mailbox was connected.'
            ),
        },
        status=200,
    )


@require_http_methods(['PATCH'])
def mailbox_mode_view(request):
    """Switch the signed-in user's mailbox mode between send_only and two_way_sync."""
    user, error_response = require_verified_user(request)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        result = update_mailbox_mode(request, user, payload.get('mode'))
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)

    return JsonResponse(result, status=200)


@require_POST
def mailbox_sync_view(request):
    """Sync matching inbound and outbound messages for the signed-in user's two-way mailbox."""
    user, error_response = require_verified_user(request)
    if error_response is not None:
        return error_response

    payload = {}
    if request.body:
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error

    background = bool(payload.get('background'))
    try:
        result = sync_user_mailbox(user, force=not background)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)

    return JsonResponse(result, status=200)


@require_POST
def workspace_record_send_email_view(request, slug: str, object_key: str, record_id: int):
    """Send a plain-text email from a CRM record using the caller's connected mailbox."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        activity = send_email_from_record(workspace, user, object_key, record_id, payload)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)

    return JsonResponse({'activity': activity}, status=201)
