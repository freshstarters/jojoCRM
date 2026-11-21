from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.cache_service import build_cached_json_response
from ..service.inventory_service import (
    create_stock_transfer,
    create_warehouse,
    delete_warehouse,
    get_cached_inventory_overview_bundle,
    get_cached_warehouses_bundle,
    list_stock_transfers,
    update_warehouse,
    upsert_inventory_stock,
)


def _parse_optional_int_param(request, key: str, *, label: str) -> int | None:
    raw = (request.GET.get(key) or '').strip()
    if not raw or raw.upper() == 'ALL':
        return None
    try:
        val = int(raw)
    except ValueError as exc:
        raise CrmDomainError(f'{label} must be a valid integer ID.', status_code=400) from exc
    if val < 1:
        raise CrmDomainError(f'{label} must be a positive integer ID.', status_code=400)
    return val


@require_http_methods(['GET', 'POST'])
def workspace_warehouses_view(request, slug: str):
    """List (GET) or create (POST) warehouses for an Inventory-enabled workspace."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            include_inactive = (request.GET.get('include_inactive') or 'true').strip().lower() not in (
                'false',
                '0',
                'no',
            )
            bundle = get_cached_warehouses_bundle(
                workspace,
                user,
                include_inactive=include_inactive,
            )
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
        return JsonResponse(create_warehouse(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH', 'PUT', 'DELETE'])
def workspace_warehouse_detail_view(request, slug: str, warehouse_id: int):
    """Update/set default (PATCH/PUT) or delete (DELETE) a workspace warehouse."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'DELETE':
            return JsonResponse(delete_warehouse(workspace, user, warehouse_id), status=200)

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(update_warehouse(workspace, user, warehouse_id, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET'])
def workspace_inventory_overview_view(request, slug: str):
    """Return multi-warehouse stock matrix, low-stock summary, and recent transfers."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        warehouse_id = _parse_optional_int_param(request, 'warehouse_id', label='warehouse_id')
        q = (request.GET.get('q') or '').strip()
        low_stock_only = (request.GET.get('low_stock_only') or '').strip().lower() in (
            'true',
            '1',
            'yes',
        )
        include_inactive = (request.GET.get('include_inactive') or '').strip().lower() in (
            'true',
            '1',
            'yes',
        )
        bundle = get_cached_inventory_overview_bundle(
            workspace,
            user,
            warehouse_id=warehouse_id,
            q=q,
            low_stock_only=low_stock_only,
            include_inactive=include_inactive,
        )
        return build_cached_json_response(
            request,
            body_text=bundle['body_text'],
            etag=bundle['etag'],
            cache_control='private, no-cache',
            vary='Cookie',
            cache_hit=bundle['cache_hit'],
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PUT', 'PATCH'])
def workspace_inventory_stock_view(request, slug: str):
    """Create or adjust quantity_on_hand and reorder_level for a product in a warehouse."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(upsert_inventory_stock(workspace, user, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'POST'])
def workspace_inventory_transfers_view(request, slug: str):
    """List (GET) or execute (POST) stock transfers between warehouses."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            product_id = _parse_optional_int_param(request, 'product_id', label='product_id')
            warehouse_id = _parse_optional_int_param(request, 'warehouse_id', label='warehouse_id')
            try:
                page = max(1, int(request.GET.get('page', 1)))
            except ValueError:
                page = 1
            try:
                page_size = min(100, max(1, int(request.GET.get('page_size', 20))))
            except ValueError:
                page_size = 20
            return JsonResponse(
                list_stock_transfers(
                    workspace,
                    user,
                    page=page,
                    page_size=page_size,
                    product_id=product_id,
                    warehouse_id=warehouse_id,
                ),
                status=200,
            )

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(create_stock_transfer(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
