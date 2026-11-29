from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.cache_service import build_cached_json_response
from ..service.pipeline_service import (
    add_pipeline_stage,
    create_workspace_pipeline,
    delete_workspace_pipeline,
    get_cached_workspace_pipeline_detail_bundle,
    get_cached_workspace_pipelines_bundle,
    remove_pipeline_stage,
    rename_workspace_pipeline,
    reorder_pipeline_stages,
    set_default_pipeline,
    update_pipeline_stage,
)


@require_http_methods(['GET', 'POST'])
def workspace_pipelines_view(request, slug: str):
    """List all workspace sales pipelines (GET) or create a new pipeline (POST)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            bundle = get_cached_workspace_pipelines_bundle(workspace, user)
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
        return JsonResponse(create_workspace_pipeline(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH', 'DELETE'])
def workspace_pipeline_detail_view(request, slug: str, pipeline_id: int):
    """Fetch (GET), rename (PATCH), or delete (DELETE) a workspace sales pipeline."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            bundle = get_cached_workspace_pipeline_detail_bundle(
                workspace,
                user,
                pipeline_id=pipeline_id,
            )
            return build_cached_json_response(
                request,
                body_text=bundle['body_text'],
                etag=bundle['etag'],
                cache_control='private, no-cache',
                vary='Cookie',
                cache_hit=bundle['cache_hit'],
            )

        if request.method == 'DELETE':
            payload, parse_error = parse_json_object(request)
            if parse_error is not None:
                return parse_error
            move_to_pipeline_id = (
                payload.get('move_to_pipeline_id')
                if 'move_to_pipeline_id' in payload
                else payload.get('target_pipeline_id')
            )
            if move_to_pipeline_id is None:
                move_to_pipeline_id = (
                    request.GET.get('move_to_pipeline_id')
                    or request.GET.get('target_pipeline_id')
                )
            move_to_stage_id = (
                payload.get('move_to_stage_id')
                if 'move_to_stage_id' in payload
                else payload.get('target_stage_id')
            )
            if move_to_stage_id is None:
                move_to_stage_id = (
                    request.GET.get('move_to_stage_id')
                    or request.GET.get('target_stage_id')
                )
            result = delete_workspace_pipeline(
                workspace,
                user,
                pipeline_id,
                move_to_pipeline_id=move_to_pipeline_id,
                move_to_stage_id=move_to_stage_id,
            )
            return JsonResponse(result, status=200)

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(
            rename_workspace_pipeline(workspace, user, payload, pipeline_id=pipeline_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_pipeline_set_default_view(request, slug: str, pipeline_id: int):
    """Set a workspace sales pipeline as the default pipeline."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        return JsonResponse(set_default_pipeline(workspace, user, pipeline_id), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_pipeline_stages_view(request, slug: str, pipeline_id: int):
    """Add a new stage to a workspace sales pipeline."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(
            add_pipeline_stage(workspace, user, payload, pipeline_id=pipeline_id),
            status=201,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH', 'PUT', 'DELETE'])
def workspace_pipeline_stage_detail_view(request, slug: str, pipeline_id: int, stage_id: int):
    """Edit (PATCH/PUT) or remove (DELETE) a stage in a workspace sales pipeline."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'DELETE':
            payload, parse_error = parse_json_object(request)
            if parse_error is not None:
                return parse_error
            move_to_stage_id = (
                payload.get('move_to_stage_id')
                if 'move_to_stage_id' in payload
                else payload.get('target_stage_id')
            )
            if move_to_stage_id is None:
                move_to_stage_id = (
                    request.GET.get('move_to_stage_id')
                    or request.GET.get('target_stage_id')
                )
            result = remove_pipeline_stage(
                workspace,
                user,
                stage_id,
                pipeline_id=pipeline_id,
                move_to_stage_id=move_to_stage_id,
            )
            return JsonResponse(result, status=200)

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(
            update_pipeline_stage(workspace, user, stage_id, payload, pipeline_id=pipeline_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PUT', 'POST'])
def workspace_pipeline_stages_reorder_view(request, slug: str, pipeline_id: int):
    """Reorder all stages in a workspace sales pipeline."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(
            reorder_pipeline_stages(workspace, user, payload, pipeline_id=pipeline_id),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
