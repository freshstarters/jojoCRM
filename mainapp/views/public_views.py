from django.http import JsonResponse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object
from ..integrations.geolocation import (
    LOCATION_REFUSAL_MESSAGE,
    check_request_connection_is_clearly_ghana,
    resolve_client_ip,
)
from ..service.cache_service import (
    build_cached_json_response,
    get_cached_business_type_catalog_bundle,
)
from ..service.catalog_service import serialize_business_type_catalog
from ..service.contact_inquiry_service import (
    ContactInquiryError,
    get_public_contact_config,
    submit_contact_inquiry,
)
from ..service.setup_advisor_service import run_public_setup_advisor


def hello_world(request):
    return JsonResponse({"message": "Hello World"}, status=200)


@require_GET
def business_type_catalog_view(request):
    """Return the public catalog of 5 core objects, 25 pack objects, and 20 business types."""
    bundle = get_cached_business_type_catalog_bundle(serialize_business_type_catalog)
    return build_cached_json_response(
        request,
        body_text=bundle['body_text'],
        etag=bundle['etag'],
        cache_control='public, max-age=3600, stale-while-revalidate=86400',
        vary='Accept-Encoding',
        cache_hit=bundle['cache_hit'],
    )


@require_http_methods(['POST'])
def public_setup_advisor_view(request):
    """Run onboarding AI setup advisor on /signup, strictly gated by Ghana check and rate limit."""
    if not check_request_connection_is_clearly_ghana(request):
        return JsonResponse({'error': LOCATION_REFUSAL_MESSAGE}, status=403)

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    client_ip = resolve_client_ip(request)
    try:
        result = run_public_setup_advisor(client_ip, payload)
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
@ensure_csrf_cookie
def csrf_token_view(request):
    return JsonResponse({"ok": True}, status=200)


@require_http_methods(['GET', 'POST'])
def public_contact_inquiry_view(request):
    """Return safe public contact options (GET) or record/dispatch a /contact inquiry (POST)."""
    if request.method == 'GET':
        return JsonResponse(get_public_contact_config(), status=200)

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    client_ip = resolve_client_ip(request)
    try:
        result = submit_contact_inquiry(client_ip, payload)
        return JsonResponse(result, status=201)
    except ContactInquiryError as exc:
        body = {'error': exc.message}
        if exc.field_errors:
            body['field_errors'] = exc.field_errors
        return JsonResponse(body, status=exc.status_code)
