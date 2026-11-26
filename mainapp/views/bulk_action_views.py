from django.http import JsonResponse
from django.views.decorators.http import require_POST

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..service.bulk_action_service import execute_bulk_action


@require_POST
def workspace_record_bulk_action_view(request, slug: str, object_key: str):
    """Run a permission-checked, audited bulk action across selected CRM records."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    body, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        result = execute_bulk_action(
            workspace,
            user,
            object_key,
            action=body.get('action') or '',
            raw_record_ids=body.get('record_ids'),
            payload=body.get('payload'),
        )
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
