"""HTTP views for S5.4 workspace theme tokens, logos, and personal appearance."""

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.theme_service import (
    delete_workspace_logo,
    get_workspace_logo_payload,
    serialize_theme_bundle,
    update_personal_appearance,
    update_workspace_theme,
    upload_workspace_logo,
)


@require_http_methods(['GET', 'PATCH'])
def workspace_theme_view(request, slug: str):
    """GET effective theme + presets, or PATCH workspace-wide theme tokens."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(serialize_theme_bundle(workspace, user), status=200)

        body, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(update_workspace_theme(workspace, user, body), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'POST', 'DELETE'])
def workspace_theme_logo_view(request, slug: str):
    """GET, POST (upload), or DELETE the custom workspace business logo."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            data, mime_type = get_workspace_logo_payload(workspace)
            response = HttpResponse(data, content_type=mime_type, status=200)
            response['Cache-Control'] = 'private, max-age=300'
            response['X-Content-Type-Options'] = 'nosniff'
            return response

        if request.method == 'DELETE':
            return JsonResponse(delete_workspace_logo(workspace, user), status=200)

        uploaded = request.FILES.get('logo') or request.FILES.get('file')
        if uploaded is None:
            return JsonResponse({'error': 'Logo image file is required.'}, status=400)
        raw_bytes = uploaded.read()
        filename = getattr(uploaded, 'name', 'logo') or 'logo'
        return JsonResponse(
            upload_workspace_logo(workspace, user, filename=filename, data=raw_bytes),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH'])
def workspace_personal_appearance_view(request, slug: str):
    """GET or PATCH the signed-in user's personal appearance preferences."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(serialize_theme_bundle(workspace, user), status=200)

        body, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(update_personal_appearance(workspace, user, body), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
