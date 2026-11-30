from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.custom_table_service import (
    create_custom_field,
    create_custom_table,
    delete_custom_field,
    delete_custom_table,
    get_custom_table_detail,
    list_custom_tables,
    reorder_custom_fields,
    update_custom_field,
    update_custom_table,
)


@require_http_methods(['GET', 'POST'])
def workspace_custom_tables_view(request, slug: str):
    """List (GET) or create (POST) tenant custom tables in a workspace."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(list_custom_tables(workspace, user), status=200)
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(create_custom_table(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH', 'PUT', 'DELETE'])
def workspace_custom_table_detail_view(request, slug: str, table_key: str):
    """Retrieve (GET), update (PATCH/PUT), or delete (DELETE) a custom table definition."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            return JsonResponse(get_custom_table_detail(workspace, user, table_key), status=200)
        if request.method == 'DELETE':
            return JsonResponse(delete_custom_table(workspace, user, table_key), status=200)
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(update_custom_table(workspace, user, table_key, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_custom_table_fields_view(request, slug: str, table_key: str):
    """Create (POST) a field on a custom table."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(create_custom_field(workspace, user, table_key, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH', 'PUT', 'DELETE'])
def workspace_custom_table_field_detail_view(request, slug: str, table_key: str, field_id: int):
    """Update (PATCH/PUT) or delete (DELETE) a custom table field."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'DELETE':
            return JsonResponse(delete_custom_field(workspace, user, table_key, field_id), status=200)
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(
            update_custom_field(workspace, user, table_key, field_id, payload),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_custom_table_fields_reorder_view(request, slug: str, table_key: str):
    """Reorder fields on a custom table."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(
            reorder_custom_fields(workspace, user, table_key, payload.get('field_ids')),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
