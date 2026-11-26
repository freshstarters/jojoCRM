from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET, require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import require_workspace_member
from ..service.csv_service import (
    execute_csv_import,
    export_crm_records_csv,
    preview_csv_import,
)


@require_http_methods(['POST'])
def workspace_record_import_preview_view(request, slug: str, object_key: str):
    """Parse an uploaded CSV file and return headers, sample rows, and suggested mappings."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    uploaded_file = request.FILES.get('file')
    try:
        result = preview_csv_import(user, workspace, object_key, uploaded_file)
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_record_import_execute_view(request, slug: str, object_key: str):
    """Import CSV rows using confirmed column mappings and return structured row errors."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    uploaded_file = request.FILES.get('file')
    raw_mapping = request.POST.get('mapping', '{}')
    try:
        result = execute_csv_import(
            user,
            workspace,
            object_key,
            uploaded_file,
            raw_mapping,
        )
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_record_export_view(request, slug: str, object_key: str):
    """Export all visible records for an enabled CRM object as a CSV download."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        csv_text, filename, _count = export_crm_records_csv(user, workspace, object_key)
        response = HttpResponse(csv_text, content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Cache-Control'] = 'private, no-store'
        return response
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
