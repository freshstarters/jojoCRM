from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import (
    parse_json_object,
    parse_positive_int,
    require_workspace_member,
)
from ..integrations.storage import MAX_FILE_SIZE_BYTES
from ..models import Activity, CustomRecord
from ..service.audit_service import (
    AuditQueryError,
    DEFAULT_RECORD_AUDIT_PAGE_SIZE,
    MAX_RECORD_AUDIT_PAGE_SIZE,
    list_record_audit_entries,
)
from ..service.cache_service import build_cached_json_response
from ..service.crm_service import (
    CRM_MODELS_BY_KEY,
    DEFAULT_BOARD_PER_STAGE_LIMIT,
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    create_crm_record,
    delete_crm_record,
    ensure_object_permission,
    get_cached_crm_options_bundle,
    get_cached_crm_records_list_bundle,
    get_cached_dashboard_summary_bundle,
    get_crm_record_detail,
    get_deals_board,
    list_crm_records,
    resolve_object_key,
    update_crm_record,
)
from ..service.file_service import upload_record_file_bytes
from ..service.custom_table_service import (
    create_custom_record,
    delete_custom_record,
    get_cached_custom_records_list_bundle,
    get_custom_record_detail,
    get_custom_table_by_key,
    list_custom_records,
    update_custom_record,
)
from ..service.lead_conversion_service import (
    convert_lead_record,
    get_lead_conversion_preview,
)
from ..service.pack_object_service import (
    receive_purchase_to_inventory,
    renew_membership_record,
)
from ..service.role_service import build_record_visibility_q


@require_http_methods(['POST'])
def workspace_purchase_receive_view(request, slug: str, record_id: int):
    """Receive a Purchase into Inventory (atomic) and transition status to Received."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    try:
        result = receive_purchase_to_inventory(workspace, user, record_id)
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_membership_renew_view(request, slug: str, record_id: int):
    """Renew an Active, Expired, or Pending Membership into a linked successor."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    payload = {}
    if request.body:
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
    try:
        result = renew_membership_record(workspace, user, record_id, payload)
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_dashboard_view(request, slug: str):
    """Return role- and pack-aware CRM dashboard counts, pipeline summary, and recent records."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    period = request.GET.get('period') or 'all_time'
    pipeline_id = request.GET.get('pipeline_id')
    bundle = get_cached_dashboard_summary_bundle(
        workspace,
        user,
        period=period,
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


@require_GET
def workspace_crm_options_view(request, slug: str):
    """Return workspace assignees, Accounts/Contacts summaries, and CRM choice constants."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response
    bundle = get_cached_crm_options_bundle(workspace, user)
    return build_cached_json_response(
        request,
        body_text=bundle['body_text'],
        etag=bundle['etag'],
        cache_control='private, no-cache',
        vary='Cookie',
        cache_hit=bundle['cache_hit'],
    )


@require_GET
def workspace_deals_board_view(request, slug: str):
    """Return ordered pipeline columns with per-stage bounded Deal slices and SQL totals."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    per_stage_limit, limit_error = parse_positive_int(
        request.GET.get('per_stage_limit'),
        default=DEFAULT_BOARD_PER_STAGE_LIMIT,
        name='per_stage_limit',
        maximum=200,
    )
    if limit_error is not None:
        return limit_error

    try:
        result = get_deals_board(
            workspace,
            user,
            query_params=request.GET,
            per_stage_limit=per_stage_limit,
        )
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'POST'])
def workspace_record_collection_view(request, slug: str, object_key: str):
    """List (GET) or create (POST) records for an enabled S2.1 CRM object."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        canonical_key = resolve_object_key(object_key, workspace=workspace)
        custom_table = get_custom_table_by_key(workspace, canonical_key)
        if request.method == 'GET':
            page, page_error = parse_positive_int(
                request.GET.get('page'), default=1, name='page'
            )
            if page_error is not None:
                return page_error

            page_size, size_error = parse_positive_int(
                request.GET.get('page_size'),
                default=DEFAULT_PAGE_SIZE,
                name='page_size',
                maximum=MAX_PAGE_SIZE,
            )
            if size_error is not None:
                return size_error

            if custom_table is not None:
                bundle = get_cached_custom_records_list_bundle(
                    workspace,
                    user,
                    canonical_key,
                    query_params=request.GET,
                    page=page,
                    page_size=page_size,
                )
            else:
                bundle = get_cached_crm_records_list_bundle(
                    workspace,
                    user,
                    canonical_key,
                    query_params=request.GET,
                    page=page,
                    page_size=page_size,
                )
            response = build_cached_json_response(
                request,
                body_text=bundle['body_text'],
                etag=bundle['etag'],
                cache_control='private, no-cache',
                vary='Cookie',
                cache_hit=bundle['cache_hit'],
            )
            if bundle['cache_hit'] is None:
                response['X-Cache'] = 'BYPASS'
            return response

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        if custom_table is not None:
            result = create_custom_record(workspace, user, canonical_key, payload)
        else:
            result = create_crm_record(workspace, user, canonical_key, payload)
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'PATCH', 'PUT', 'DELETE'])
def workspace_record_detail_view(request, slug: str, object_key: str, record_id: int):
    """Retrieve (GET), update (PATCH/PUT), or delete (DELETE) a single CRM record."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        canonical_key = resolve_object_key(object_key, workspace=workspace)
        custom_table = get_custom_table_by_key(workspace, canonical_key)
        if request.method == 'GET':
            result = (
                get_custom_record_detail(workspace, user, canonical_key, record_id)
                if custom_table is not None
                else get_crm_record_detail(workspace, user, canonical_key, record_id)
            )
            return JsonResponse(result, status=200)

        if request.method == 'DELETE':
            result = (
                delete_custom_record(workspace, user, canonical_key, record_id)
                if custom_table is not None
                else delete_crm_record(workspace, user, canonical_key, record_id)
            )
            return JsonResponse(result, status=200)

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        result = (
            update_custom_record(workspace, user, canonical_key, record_id, payload)
            if custom_table is not None
            else update_crm_record(workspace, user, canonical_key, record_id, payload)
        )
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['GET', 'POST'])
def workspace_record_activities_view(request, slug: str, object_key: str, record_id: int):
    """List (GET) or log (POST) activities attached to a specific workspace record."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        target_key = resolve_object_key(object_key, workspace=workspace)
        custom_table = get_custom_table_by_key(workspace, target_key)
        if custom_table is None and target_key not in Activity.VALID_TARGET_OBJECTS:
            return JsonResponse({'error': 'Activities cannot attach to this object.'}, status=404)

        ensure_object_permission(user, workspace, target_key, 'read')
        if custom_table is not None:
            exists = (
                CustomRecord.objects.filter(workspace=workspace, table=custom_table, id=record_id)
                .filter(build_record_visibility_q(user, workspace))
                .exists()
            )
        else:
            target_model = CRM_MODELS_BY_KEY[target_key]
            exists = (
                target_model.objects.filter(workspace=workspace, id=record_id)
                .filter(build_record_visibility_q(user, workspace))
                .exists()
            )
        if not exists:
            return JsonResponse({'error': 'Target record not found.'}, status=404)

        if request.method == 'GET':
            page, page_error = parse_positive_int(
                request.GET.get('page'), default=1, name='page'
            )
            if page_error is not None:
                return page_error
            page_size, size_error = parse_positive_int(
                request.GET.get('page_size'),
                default=DEFAULT_PAGE_SIZE,
                name='page_size',
                maximum=MAX_PAGE_SIZE,
            )
            if size_error is not None:
                return size_error

            params = request.GET.copy()
            params['target_object_type'] = target_key
            params['target_object_id'] = str(record_id)
            result = list_crm_records(
                workspace,
                user,
                'activity',
                query_params=params,
                page=page,
                page_size=page_size,
            )
            return JsonResponse(result, status=200)

        content_type = (request.content_type or '').lower()
        if content_type.startswith('multipart/form-data'):
            payload = {
                key: val
                for key, val in request.POST.items()
            }
            uploaded_audio = request.FILES.get('audio_file') or request.FILES.get('file')
            if uploaded_audio is not None:
                ensure_object_permission(user, workspace, 'activity', 'create')
                ensure_object_permission(user, workspace, 'file', 'create')
                audio_mime = (getattr(uploaded_audio, 'content_type', '') or '').split(';')[0].strip().lower()
                if not audio_mime.startswith('audio/'):
                    return JsonResponse(
                        {'error': 'Only audio files (audio/*) can be attached to activity logs.'},
                        status=400,
                    )
                reported_size = getattr(uploaded_audio, 'size', None)
                if reported_size is not None and int(reported_size) > MAX_FILE_SIZE_BYTES:
                    return JsonResponse(
                        {'error': 'Audio file exceeds the maximum allowed size of 100 MB.'},
                        status=400,
                    )
                audio_bytes = uploaded_audio.read()
                upload_res = upload_record_file_bytes(
                    workspace,
                    user,
                    target_key,
                    record_id,
                    filename=getattr(uploaded_audio, 'name', '') or 'call-recording.ogg',
                    data=audio_bytes,
                    content_type=audio_mime,
                    notes='Manual activity audio recording',
                )
                payload['audio_file_id'] = upload_res['file']['id']
        else:
            payload, parse_error = parse_json_object(request)
            if parse_error is not None:
                return parse_error

        merged_payload = {
            **payload,
            'target_object_type': target_key,
            'target_object_id': record_id,
        }
        result = create_crm_record(workspace, user, 'activity', merged_payload)
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_record_audit_view(request, slug: str, object_key: str, record_id: int):
    """Return paginated, S2.4-scoped audit change history for a single workspace CRM record."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    page, page_error = parse_positive_int(
        request.GET.get('page'), default=1, name='page'
    )
    if page_error is not None:
        return page_error

    page_size, size_error = parse_positive_int(
        request.GET.get('page_size'),
        default=DEFAULT_RECORD_AUDIT_PAGE_SIZE,
        name='page_size',
        maximum=MAX_RECORD_AUDIT_PAGE_SIZE,
    )
    if size_error is not None:
        return size_error

    try:
        payload = list_record_audit_entries(
            workspace,
            user,
            object_key,
            record_id,
            page=page,
            page_size=page_size,
            actor_kind=request.GET.get('actor_kind') or '',
            action=request.GET.get('action') or '',
            q=request.GET.get('q') or '',
        )
        return JsonResponse(payload, status=200)
    except (CrmDomainError, AuditQueryError) as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_lead_conversion_preview_view(request, slug: str, record_id: int):
    """Return matching existing Accounts/Contacts, defaults, and capabilities for Lead conversion."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        result = get_lead_conversion_preview(workspace, user, record_id)
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_lead_convert_view(request, slug: str, record_id: int):
    """Convert an open Lead into an Account, Contact, and Deal."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    raw_body = (request.body or b'').strip()
    if not raw_body or (
        request.content_type == 'multipart/form-data'
        and not request.POST
        and not request.FILES
    ):
        payload = {}
    else:
        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error

    try:
        result = convert_lead_record(workspace, user, record_id, payload)
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
