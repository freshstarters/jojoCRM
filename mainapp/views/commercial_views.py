import re

from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET, require_http_methods

from ..helpers.crm_errors import CrmDomainError
from ..helpers.request_helpers import parse_json_object, require_workspace_member
from ..models import Contract, Invoice, Policy
from ..service.cache_service import build_cached_json_response
from ..service.commercial_service import (
    create_contract_from_deal,
    create_draft_invoice_from_deal,
    create_job_from_deal,
    issue_invoice_record,
    renew_contract_record,
    renew_policy_record,
    void_invoice_record,
)
from ..service.contract_pdf_service import render_contract_pdf
from ..service.crm_service import ensure_object_permission
from ..service.file_service import upload_record_file_bytes
from ..service.invoice_pdf_service import render_invoice_pdf
from ..service.invoice_status_service import (
    add_invoice_status,
    get_cached_workspace_invoice_statuses_bundle,
    remove_invoice_status,
    reorder_invoice_statuses,
    update_invoice_status,
)
from ..service.policy_pdf_service import render_policy_pdf
from ..service.role_service import user_can_see_record


def _parse_optional_json_object(request):
    raw_body = (request.body or b'').strip()
    if not raw_body:
        return {}, None
    return parse_json_object(request)


@require_http_methods(['GET', 'POST'])
def workspace_invoice_statuses_view(request, slug: str):
    """Fetch (GET) or create (POST) configurable workspace invoice statuses."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'GET':
            bundle = get_cached_workspace_invoice_statuses_bundle(workspace, user)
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
        return JsonResponse(add_invoice_status(workspace, user, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PATCH', 'PUT', 'DELETE'])
def workspace_invoice_status_detail_view(request, slug: str, status_id: int):
    """Rename/recolor (PATCH/PUT) or remove (DELETE) an invoice status with reassignment guard."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        if request.method == 'DELETE':
            payload, parse_error = _parse_optional_json_object(request)
            if parse_error is not None:
                return parse_error
            replacement_id = (
                payload.get('replacement_status_id')
                if 'replacement_status_id' in payload
                else payload.get('move_to_status_id')
            )
            if replacement_id is None:
                replacement_id = (
                    request.GET.get('replacement_status_id')
                    or request.GET.get('move_to_status_id')
                )
            result = remove_invoice_status(
                workspace,
                user,
                status_id,
                replacement_status_id=replacement_id,
            )
            return JsonResponse(result, status=200)

        payload, parse_error = parse_json_object(request)
        if parse_error is not None:
            return parse_error
        return JsonResponse(
            update_invoice_status(workspace, user, status_id, payload),
            status=200,
        )
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['PUT', 'POST'])
def workspace_invoice_statuses_reorder_view(request, slug: str):
    """Reorder all workspace invoice statuses."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = parse_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(reorder_invoice_statuses(workspace, user, payload), status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_invoice_issue_view(request, slug: str, record_id: int):
    """Issue a Draft invoice (moves status to Issued without moving stock in S3.1)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        result = issue_invoice_record(workspace, user, record_id)
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_invoice_void_view(request, slug: str, record_id: int):
    """Void a Draft or unpaid Issued invoice (refused if active payments exist)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        result = void_invoice_record(workspace, user, record_id)
        return JsonResponse(result, status=200)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_invoice_pdf_view(request, slug: str, record_id: int):
    """Download or preview a commercial invoice PDF in GHS."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        ensure_object_permission(user, workspace, 'invoice', 'read')
        invoice = (
            Invoice.objects.select_related('account', 'contact', 'invoice_status')
            .filter(workspace=workspace, id=record_id)
            .first()
        )
        if invoice is None or not user_can_see_record(user, workspace, invoice):
            return JsonResponse({'error': 'Invoice not found.'}, status=404)

        pdf_bytes = render_invoice_pdf(invoice, workspace, user=user)
        safe_number = re.sub(r'[^A-Za-z0-9._-]+', '-', invoice.invoice_number or f'invoice-{invoice.id}').strip('-')
        disposition = 'inline' if request.GET.get('disposition') == 'inline' else 'attachment'
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'{disposition}; filename="{safe_number}.pdf"'
        response['Cache-Control'] = 'private, no-store'
        return response
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_deal_create_invoice_view(request, slug: str, record_id: int):
    """Create a Draft invoice pre-filled from a Deal (Account, Contact, and Deal line items)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = _parse_optional_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        result = create_draft_invoice_from_deal(workspace, user, record_id, payload)
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_deal_create_job_view(request, slug: str, record_id: int):
    """Create a Job pre-filled from a Deal (Account, Contact, title, and notes)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = _parse_optional_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        result = create_job_from_deal(workspace, user, record_id, payload)
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_deal_create_contract_view(request, slug: str, record_id: int):
    """Create a Contract pre-filled from a Deal (Account, Contact, value, and Deal line items)."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = _parse_optional_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        result = create_contract_from_deal(workspace, user, record_id, payload)
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_contract_renew_view(request, slug: str, record_id: int):
    """Renew a Contract into a successor Contract and mark the prior Contract Renewed."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = _parse_optional_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(renew_contract_record(workspace, user, record_id, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_policy_renew_view(request, slug: str, record_id: int):
    """Renew a Policy into a successor Policy and mark the prior Policy Renewed."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    payload, parse_error = _parse_optional_json_object(request)
    if parse_error is not None:
        return parse_error

    try:
        return JsonResponse(renew_policy_record(workspace, user, record_id, payload), status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


def _build_pdf_http_response(pdf_bytes: bytes, raw_name: str, request) -> HttpResponse:
    safe_name = re.sub(r'[^A-Za-z0-9._-]+', '-', raw_name).strip('-') or 'document'
    disposition = 'inline' if request.GET.get('disposition') == 'inline' else 'attachment'
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'{disposition}; filename="{safe_name}.pdf"'
    response['Cache-Control'] = 'private, no-store'
    return response


@require_GET
def workspace_contract_pdf_view(request, slug: str, record_id: int):
    """Download or preview a commercial Contract summary PDF in GHS."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        ensure_object_permission(user, workspace, 'contract', 'read')
        contract = (
            Contract.objects.select_related('account', 'contact')
            .filter(workspace=workspace, id=record_id)
            .first()
        )
        if contract is None or not user_can_see_record(user, workspace, contract):
            return JsonResponse({'error': 'Contract not found.'}, status=404)

        pdf_bytes = render_contract_pdf(contract, workspace, user=user)
        return _build_pdf_http_response(pdf_bytes, f'CTR-{contract.id}-{contract.title or "contract"}', request)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_contract_save_pdf_to_files_view(request, slug: str, record_id: int):
    """Render a Contract PDF snapshot and save it to the Contract's R2 file attachments."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        ensure_object_permission(user, workspace, 'contract', 'read')
        contract = (
            Contract.objects.select_related('account', 'contact')
            .filter(workspace=workspace, id=record_id)
            .first()
        )
        if contract is None or not user_can_see_record(user, workspace, contract):
            return JsonResponse({'error': 'Contract not found.'}, status=404)

        pdf_bytes = render_contract_pdf(contract, workspace, user=user)
        safe_slug = re.sub(r'[^A-Za-z0-9._-]+', '-', contract.title or f'contract-{contract.id}').strip('-') or f'contract-{contract.id}'
        filename = f'CTR-{contract.id}-{safe_slug}.pdf'
        result = upload_record_file_bytes(
            workspace,
            user,
            'contract',
            contract.id,
            filename=filename,
            data=pdf_bytes,
            content_type='application/pdf',
            notes='Contract commercial summary PDF snapshot',
        )
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_GET
def workspace_policy_pdf_view(request, slug: str, record_id: int):
    """Download or preview a Policy schedule/certificate summary PDF in GHS."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        ensure_object_permission(user, workspace, 'policy', 'read')
        policy = (
            Policy.objects.select_related('account', 'contact', 'product')
            .filter(workspace=workspace, id=record_id)
            .first()
        )
        if policy is None or not user_can_see_record(user, workspace, policy):
            return JsonResponse({'error': 'Policy not found.'}, status=404)

        pdf_bytes = render_policy_pdf(policy, workspace, user=user)
        code = policy.policy_number or f'POL-{policy.id}'
        return _build_pdf_http_response(pdf_bytes, f'{code}-schedule', request)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)


@require_http_methods(['POST'])
def workspace_policy_save_pdf_to_files_view(request, slug: str, record_id: int):
    """Render a Policy schedule PDF snapshot and save it to the Policy's R2 file attachments."""
    user, workspace, error_response = require_workspace_member(request, slug)
    if error_response is not None:
        return error_response

    try:
        ensure_object_permission(user, workspace, 'policy', 'read')
        policy = (
            Policy.objects.select_related('account', 'contact', 'product')
            .filter(workspace=workspace, id=record_id)
            .first()
        )
        if policy is None or not user_can_see_record(user, workspace, policy):
            return JsonResponse({'error': 'Policy not found.'}, status=404)

        pdf_bytes = render_policy_pdf(policy, workspace, user=user)
        code = re.sub(r'[^A-Za-z0-9._-]+', '-', policy.policy_number or f'POL-{policy.id}').strip('-') or f'POL-{policy.id}'
        filename = f'{code}-schedule.pdf'
        result = upload_record_file_bytes(
            workspace,
            user,
            'policy',
            policy.id,
            filename=filename,
            data=pdf_bytes,
            content_type='application/pdf',
            notes='Policy schedule summary PDF snapshot',
        )
        return JsonResponse(result, status=201)
    except CrmDomainError as exc:
        return JsonResponse({'error': exc.message}, status=exc.status_code)
