from dataclasses import dataclass
import math
import re

from django.db.models import CharField, Q, Value

from ..catalog import OBJECTS_BY_KEY
from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Account,
    Activity,
    Appointment,
    Asset,
    Booking,
    Contact,
    CustomField,
    CustomRecord,
    CustomTable,
    Deal,
    Enrollment,
    Job,
    Lead,
    Membership,
    Program,
    Property,
    Purchase,
    Shipment,
    Supplier,
    Ticket,
    Vehicle,
    WorkspaceTable,
)
from .catalog_service import ensure_workspace_catalog
from .crm_service import (
    CRM_MODELS_BY_KEY,
    OBJECT_KEY_ALIASES,
    RECORD_CODE_PREFIXES,
    _build_base_queryset,
    _get_visible_record_label,
    _is_field_visible,
    _resolve_deal_stage_tone,
    _resolve_invoice_status_tone,
    _resolve_ticket_status_tone,
)
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    build_record_visibility_q,
    get_user_field_rights,
    is_workspace_owner,
    user_can_see_record,
    user_has_object_right,
)

DEFAULT_SEARCH_PAGE_SIZE = 20
MAX_SEARCH_PAGE_SIZE = 100

_RECORD_CODE_RE = re.compile(r'^([A-Za-z]{2,4})-(\d+)$')
_CODE_PREFIX_TO_OBJECT: dict[str, str] = {
    prefix.upper(): obj_key for obj_key, prefix in RECORD_CODE_PREFIXES.items()
}


@dataclass(frozen=True)
class SearchObjectSpec:
    key: str
    pane_id: str | None
    code_prefix: str
    uses_contact_label: bool = False


SEARCH_OBJECT_REGISTRY: tuple[SearchObjectSpec, ...] = (
    SearchObjectSpec('account', 'accounts', 'ACC'),
    SearchObjectSpec('contact', 'contacts', 'CON', uses_contact_label=True),
    SearchObjectSpec('lead', 'leads', 'LD'),
    SearchObjectSpec('deal', 'deals', 'DL'),
    SearchObjectSpec('job', 'jobs', 'JOB'),
    SearchObjectSpec('appointment', 'appointments', 'APT'),
    SearchObjectSpec('visit', 'visits', 'VIS'),
    SearchObjectSpec('ticket', 'tickets', 'TCK'),
    SearchObjectSpec('campaign', 'campaigns', 'CMP'),
    SearchObjectSpec('product', 'products', 'PRD'),
    SearchObjectSpec('invoice', 'invoicing', 'INV'),
    SearchObjectSpec('payment', 'invoicing', 'PAY'),
    SearchObjectSpec('contract', 'contracts', 'CTR'),
    SearchObjectSpec('customer_subscription', 'invoicing', 'SUB'),
    SearchObjectSpec('policy', 'policies', 'POL'),
    SearchObjectSpec('supplier', 'suppliers', 'SUP'),
    SearchObjectSpec('purchase', 'purchases', 'PUR'),
    SearchObjectSpec('shipment', 'shipments', 'SHP'),
    SearchObjectSpec('program', 'programs', 'PRG'),
    SearchObjectSpec('enrollment', 'enrollments', 'ENR'),
    SearchObjectSpec('membership', 'memberships', 'MEM'),
    SearchObjectSpec('booking', 'bookings', 'BKG'),
    SearchObjectSpec('vehicle', 'vehicles', 'VEH'),
    SearchObjectSpec('property', 'properties', 'PRP'),
    SearchObjectSpec('asset', 'assets', 'AST'),
    SearchObjectSpec('activity', 'activities', 'ACT'),
)

SEARCH_SUBTAB_BY_KEY: dict[str, str] = {
    'invoice': 'invoices',
    'payment': 'payments',
    'customer_subscription': 'subscriptions',
}

SEARCH_SPEC_BY_KEY: dict[str, SearchObjectSpec] = {
    spec.key: spec for spec in SEARCH_OBJECT_REGISTRY
}


def _parse_record_code_match(query_text: str) -> tuple[str, int] | None:
    match = _RECORD_CODE_RE.match((query_text or '').strip())
    if not match:
        return None
    prefix = match.group(1).upper()
    obj_key = _CODE_PREFIX_TO_OBJECT.get(prefix)
    if not obj_key:
        return None
    return obj_key, int(match.group(2))


def _object_labels_for_workspace(workspace, spec: SearchObjectSpec) -> tuple[str, str]:
    if spec.uses_contact_label:
        singular = (getattr(workspace, 'contact_label', '') or 'Contact').strip() or 'Contact'
        plural = (
            (getattr(workspace, 'contact_plural_label', '') or '').strip()
            or (f'{singular}s' if not singular.endswith('s') else singular)
        )
        return singular, plural
    obj_def = OBJECTS_BY_KEY[spec.key]
    return obj_def.label, obj_def.plural_label


def _build_related_name_q(
    workspace,
    user,
    *,
    owner_object_key: str,
    rel_field: str,
    target_object_key: str,
    enabled_keys: set[str],
    readable_keys: set[str],
    query_text: str,
) -> Q:
    """Return a safe Q matching a related Account/Contact name only if visible & readable."""
    if (
        target_object_key not in enabled_keys
        or target_object_key not in readable_keys
        or not _is_field_visible(user, workspace, owner_object_key, rel_field)
        or not _is_field_visible(user, workspace, target_object_key, 'name')
    ):
        return Q()
    rel_q = Q(**{f'{rel_field}__name__icontains': query_text})
    if not is_workspace_owner(user, workspace):
        rel_q &= build_record_visibility_q(user, workspace, prefix=f'{rel_field}__')
    return rel_q


def _build_activity_scoped_queryset(
    workspace,
    user,
    *,
    readable_parent_keys: set[str],
):
    """Return Activity queryset scoped by both Activity visibility and parent record visibility."""
    base_qs = _build_base_queryset(workspace, 'activity', user=user)
    if not readable_parent_keys:
        return base_qs.none()

    vis_q = Q() if is_workspace_owner(user, workspace) else build_record_visibility_q(user, workspace)
    parent_q = Q()
    for target_key in readable_parent_keys:
        if target_key not in Activity.VALID_TARGET_OBJECTS:
            continue
        model_cls = CRM_MODELS_BY_KEY.get(target_key)
        if model_cls is None:
            continue
        visible_parent_ids = (
            model_cls.objects.filter(workspace=workspace)
            .filter(vis_q)
            .values('id')
        )
        parent_q |= Q(target_object_type=target_key, target_object_id__in=visible_parent_ids)

    if not parent_q:
        return base_qs.none()
    return base_qs.filter(parent_q)


def _build_object_search_queryset(
    workspace,
    user,
    object_key: str,
    *,
    query_text: str,
    code_match: tuple[str, int] | None,
    enabled_keys: set[str],
    readable_keys: set[str],
):
    """Build a strictly permission- and field-scoped search queryset for one CRM object."""
    if object_key == 'activity':
        readable_parents = {
            k for k in readable_keys if k != 'activity' and k in Activity.VALID_TARGET_OBJECTS
        }
        qs = _build_activity_scoped_queryset(
            workspace,
            user,
            readable_parent_keys=readable_parents,
        )
    else:
        qs = _build_base_queryset(workspace, object_key, user=user)

    if not query_text:
        return qs

    search_q = Q()
    if code_match is not None and code_match[0] == object_key:
        search_q |= Q(id=code_match[1])

    if object_key == 'account':
        for field in ('name', 'city', 'email', 'phone', 'notes'):
            if _is_field_visible(user, workspace, 'account', field):
                search_q |= Q(**{f'{field}__icontains': query_text})

    elif object_key == 'contact':
        for field in ('name', 'title', 'email', 'phone', 'notes'):
            if _is_field_visible(user, workspace, 'contact', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='contact',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'lead':
        for field in ('name', 'company', 'email', 'phone', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'lead', field):
                search_q |= Q(**{f'{field}__icontains': query_text})

    elif object_key == 'deal':
        for field in ('title', 'stage', 'notes'):
            if _is_field_visible(user, workspace, 'deal', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='deal',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='deal',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'job':
        for field in ('title', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'job', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        if _is_field_visible(user, workspace, 'job', 'assignee'):
            search_q |= Q(assignee__email__icontains=query_text)
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='job',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='job',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'appointment':
        for field in ('title', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'appointment', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        if _is_field_visible(user, workspace, 'appointment', 'assignee'):
            search_q |= Q(assignee__email__icontains=query_text)
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='appointment',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'visit':
        for field in ('reason', 'notes', 'follow_up'):
            if _is_field_visible(user, workspace, 'visit', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        if _is_field_visible(user, workspace, 'visit', 'assignee'):
            search_q |= Q(assignee__email__icontains=query_text)
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='visit',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'ticket':
        for field in ('title', 'status', 'priority', 'description'):
            if _is_field_visible(user, workspace, 'ticket', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        if _is_field_visible(user, workspace, 'ticket', 'assignee'):
            search_q |= Q(assignee__email__icontains=query_text)
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='ticket',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='ticket',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'campaign':
        for field in ('name', 'channel', 'status', 'subject', 'message_body', 'notes'):
            if _is_field_visible(user, workspace, 'campaign', field):
                search_q |= Q(**{f'{field}__icontains': query_text})

    elif object_key == 'campaign':
        from .campaign_service import CAMPAIGN_CHANNEL_LABELS

        if _is_field_visible(user, workspace, 'campaign', 'channel'):
            subtitle_parts.append(CAMPAIGN_CHANNEL_LABELS.get(record.channel, record.channel))
        if (
            _is_field_visible(user, workspace, 'campaign', 'start_date')
            and _is_field_visible(user, workspace, 'campaign', 'end_date')
            and record.start_date
            and record.end_date
        ):
            subtitle_parts.append(f'{record.start_date.isoformat()} to {record.end_date.isoformat()}')
        if _is_field_visible(user, workspace, 'campaign', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'info'
                if record.status == 'Planned'
                else 'warn'
                if record.status == 'Paused'
                else 'danger'
                if record.status == 'Cancelled'
                else 'success'
                if record.status == 'Sent'
                else 'neutral'
            )

    elif object_key == 'product':
        for field in ('name', 'sku', 'description'):
            if _is_field_visible(user, workspace, 'product', field):
                search_q |= Q(**{f'{field}__icontains': query_text})

    elif object_key == 'invoice':
        for field in ('invoice_number', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'invoice', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='invoice',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='invoice',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'payment':
        for field in ('reference', 'method', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'payment', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        if (
            'invoice' in enabled_keys
            and 'invoice' in readable_keys
            and _is_field_visible(user, workspace, 'payment', 'invoice')
            and _is_field_visible(user, workspace, 'invoice', 'invoice_number')
        ):
            inv_q = Q(invoice__invoice_number__icontains=query_text)
            if not is_workspace_owner(user, workspace):
                inv_q &= build_record_visibility_q(user, workspace, prefix='invoice__')
            search_q |= inv_q

    elif object_key == 'contract':
        for field in ('title', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'contract', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='contract',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='contract',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'policy':
        for field in ('status', 'notes'):
            if _is_field_visible(user, workspace, 'policy', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        if _is_field_visible(user, workspace, 'policy', 'product'):
            search_q |= Q(product_name__icontains=query_text) | Q(product_sku__icontains=query_text)
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='policy',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='policy',
            rel_field='contact',
            target_object_key='contact',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'supplier':
        for field in ('name', 'contact_name', 'supplies', 'email', 'phone', 'city', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'supplier', field):
                search_q |= Q(**{f'{field}__icontains': query_text})

    elif object_key == 'purchase':
        for field in ('title', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'purchase', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='purchase',
            rel_field='supplier',
            target_object_key='supplier',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'shipment':
        for field in ('reference', 'origin', 'destination', 'carrier', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'shipment', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='shipment',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'program':
        for field in ('name', 'code', 'status', 'description', 'notes'):
            if _is_field_visible(user, workspace, 'program', field):
                search_q |= Q(**{f'{field}__icontains': query_text})

    elif object_key == 'enrollment':
        for field in ('status', 'notes'):
            if _is_field_visible(user, workspace, 'enrollment', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace, user, owner_object_key='enrollment', rel_field='contact', target_object_key='contact',
            enabled_keys=enabled_keys, readable_keys=readable_keys, query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace, user, owner_object_key='enrollment', rel_field='program', target_object_key='program',
            enabled_keys=enabled_keys, readable_keys=readable_keys, query_text=query_text,
        )

    elif object_key == 'membership':
        for field in ('plan_name', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'membership', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace, user, owner_object_key='membership', rel_field='contact', target_object_key='contact',
            enabled_keys=enabled_keys, readable_keys=readable_keys, query_text=query_text,
        )

    elif object_key == 'booking':
        for field in ('title', 'resource_name', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'booking', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace, user, owner_object_key='booking', rel_field='contact', target_object_key='contact',
            enabled_keys=enabled_keys, readable_keys=readable_keys, query_text=query_text,
        )

    elif object_key == 'vehicle':
        for field in ('name', 'registration_number', 'vehicle_type', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'vehicle', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace, user, owner_object_key='vehicle', rel_field='account', target_object_key='account',
            enabled_keys=enabled_keys, readable_keys=readable_keys, query_text=query_text,
        )

    elif object_key == 'property':
        for field in ('name', 'address', 'city', 'property_type', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'property', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace, user, owner_object_key='property', rel_field='account', target_object_key='account',
            enabled_keys=enabled_keys, readable_keys=readable_keys, query_text=query_text,
        )

    elif object_key == 'asset':
        for field in ('name', 'serial_number', 'category', 'location', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'asset', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace, user, owner_object_key='asset', rel_field='account', target_object_key='account',
            enabled_keys=enabled_keys, readable_keys=readable_keys, query_text=query_text,
        )

    elif object_key == 'customer_subscription':
        for field in ('interval', 'status', 'notes'):
            if _is_field_visible(user, workspace, 'customer_subscription', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='customer_subscription',
            rel_field='account',
            target_object_key='account',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )
        search_q |= _build_related_name_q(
            workspace,
            user,
            owner_object_key='customer_subscription',
            rel_field='product',
            target_object_key='product',
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
            query_text=query_text,
        )

    elif object_key == 'activity':
        for field in ('summary', 'activity_type'):
            if _is_field_visible(user, workspace, 'activity', field):
                search_q |= Q(**{f'{field}__icontains': query_text})
        if _is_field_visible(user, workspace, 'activity', 'summary'):
            search_q |= (
                Q(email_subject__icontains=query_text)
                | Q(email_from__icontains=query_text)
                | Q(email_body__icontains=query_text)
                | Q(sms_sender_id__icontains=query_text)
                | Q(sms_to_phone__icontains=query_text)
                | Q(sms_body__icontains=query_text)
            )
        if _is_field_visible(user, workspace, 'activity', 'assignee'):
            search_q |= Q(assignee__email__icontains=query_text)

    return qs.filter(search_q) if search_q else qs.none()


def _visible_account_name(record, owner_key: str, *, user, workspace, readable_keys: set[str]) -> str:
    if (
        'account' not in readable_keys
        or not _is_field_visible(user, workspace, owner_key, 'account')
        or not getattr(record, 'account_id', None)
        or not getattr(record, 'account', None)
        or not user_can_see_record(user, workspace, record.account)
    ):
        return ''
    return _get_visible_record_label(record.account, 'account', user=user, workspace=workspace)


def _visible_contact_name(record, owner_key: str, *, user, workspace, readable_keys: set[str]) -> str:
    if (
        'contact' not in readable_keys
        or not _is_field_visible(user, workspace, owner_key, 'contact')
        or not getattr(record, 'contact_id', None)
        or not getattr(record, 'contact', None)
        or not user_can_see_record(user, workspace, record.contact)
    ):
        return ''
    return _get_visible_record_label(record.contact, 'contact', user=user, workspace=workspace)


def _batch_activity_parent_labels(
    workspace,
    user,
    activities: list[Activity],
) -> dict[tuple[str, int], str]:
    ids_by_type: dict[str, set[int]] = {}
    for act in activities:
        if act.target_object_type in CRM_MODELS_BY_KEY:
            ids_by_type.setdefault(act.target_object_type, set()).add(act.target_object_id)

    labels: dict[tuple[str, int], str] = {}
    vis_q = Q() if is_workspace_owner(user, workspace) else build_record_visibility_q(user, workspace)
    for target_type, ids in ids_by_type.items():
        model_cls = CRM_MODELS_BY_KEY[target_type]
        for row in model_cls.objects.filter(workspace=workspace, id__in=ids).filter(vis_q):
            labels[(target_type, row.id)] = _get_visible_record_label(
                row,
                target_type,
                user=user,
                workspace=workspace,
            )
    return labels


def _serialize_search_hit(
    record,
    object_key: str,
    *,
    workspace,
    user,
    readable_keys: set[str],
    activity_parent_labels: dict[tuple[str, int], str],
) -> dict:
    spec = SEARCH_SPEC_BY_KEY[object_key]
    obj_label, _ = _object_labels_for_workspace(workspace, spec)
    record_code = f'{spec.code_prefix}-{record.id}'
    title = _get_visible_record_label(record, object_key, user=user, workspace=workspace)
    subtitle_parts: list[str] = []
    badge = ''
    badge_tone = 'neutral'
    inspect_object_type = object_key
    inspect_pane_id = spec.pane_id
    inspect_record_id = record.id

    if object_key == 'account':
        if _is_field_visible(user, workspace, 'account', 'city') and record.city:
            subtitle_parts.append(record.city)
        if _is_field_visible(user, workspace, 'account', 'email') and record.email:
            subtitle_parts.append(record.email)
        elif _is_field_visible(user, workspace, 'account', 'phone') and record.phone:
            subtitle_parts.append(record.phone)

    elif object_key == 'contact':
        if _is_field_visible(user, workspace, 'contact', 'title') and record.title:
            subtitle_parts.append(record.title)
        acc_name = _visible_account_name(
            record, 'contact', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        if _is_field_visible(user, workspace, 'contact', 'email') and record.email:
            subtitle_parts.append(record.email)

    elif object_key == 'lead':
        if _is_field_visible(user, workspace, 'lead', 'company') and record.company:
            subtitle_parts.append(record.company)
        if _is_field_visible(user, workspace, 'lead', 'email') and record.email:
            subtitle_parts.append(record.email)
        if _is_field_visible(user, workspace, 'lead', 'status') and record.status:
            badge = 'Converted' if record.status == Lead.STATUS_CONVERTED else 'Open'
            badge_tone = 'info' if record.status == Lead.STATUS_CONVERTED else 'success'

    elif object_key == 'deal':
        acc_name = _visible_account_name(
            record, 'deal', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        if _is_field_visible(user, workspace, 'deal', 'amount'):
            subtitle_parts.append(f'GHS {record.amount:,.2f}')
        if _is_field_visible(user, workspace, 'deal', 'stage') and record.stage:
            badge = record.stage
            badge_tone = _resolve_deal_stage_tone(record)

    elif object_key == 'job':
        acc_name = _visible_account_name(
            record, 'job', user=user, workspace=workspace, readable_keys=readable_keys
        )
        con_name = _visible_contact_name(
            record, 'job', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        elif con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'job', 'due_date') and record.due_date:
            subtitle_parts.append(f'Due {record.due_date.isoformat()}')
        if _is_field_visible(user, workspace, 'job', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Completed'
                else 'danger'
                if record.status == 'Cancelled'
                else 'info'
                if record.status == 'In Progress'
                else 'warn'
            )

    elif object_key == 'appointment':
        con_name = _visible_contact_name(
            record, 'appointment', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'appointment', 'scheduled_at') and record.scheduled_at:
            subtitle_parts.append(record.scheduled_at.strftime('%Y-%m-%d %H:%M UTC'))
        if _is_field_visible(user, workspace, 'appointment', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Completed'
                else 'danger'
                if record.status in ('Cancelled', 'No-show')
                else 'info'
            )

    elif object_key == 'visit':
        con_name = _visible_contact_name(
            record, 'visit', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'visit', 'date') and record.date:
            subtitle_parts.append(record.date.strftime('%Y-%m-%d %H:%M UTC'))
        if _is_field_visible(user, workspace, 'visit', 'follow_up') and record.follow_up:
            badge = 'Follow-up'
            badge_tone = 'info'

    elif object_key == 'ticket':
        acc_name = _visible_account_name(
            record, 'ticket', user=user, workspace=workspace, readable_keys=readable_keys
        )
        con_name = _visible_contact_name(
            record, 'ticket', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        elif con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'ticket', 'priority') and record.priority:
            subtitle_parts.append(f'{record.priority} priority')
        if _is_field_visible(user, workspace, 'ticket', 'status') and record.status:
            badge = record.status
            badge_tone = _resolve_ticket_status_tone(record)

    elif object_key == 'campaign':
        from .campaign_service import CAMPAIGN_CHANNEL_LABELS

        if _is_field_visible(user, workspace, 'campaign', 'channel'):
            subtitle_parts.append(CAMPAIGN_CHANNEL_LABELS.get(record.channel, record.channel))
        if (
            _is_field_visible(user, workspace, 'campaign', 'start_date')
            and _is_field_visible(user, workspace, 'campaign', 'end_date')
            and record.start_date
            and record.end_date
        ):
            subtitle_parts.append(f'{record.start_date.isoformat()} to {record.end_date.isoformat()}')
        if _is_field_visible(user, workspace, 'campaign', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'info'
                if record.status == 'Planned'
                else 'warn'
                if record.status == 'Paused'
                else 'danger'
                if record.status == 'Cancelled'
                else 'success'
                if record.status == 'Sent'
                else 'neutral'
            )

    elif object_key == 'product':
        if _is_field_visible(user, workspace, 'product', 'sku') and record.sku:
            subtitle_parts.append(record.sku)
        if _is_field_visible(user, workspace, 'product', 'unit_price'):
            subtitle_parts.append(f'GHS {record.unit_price:,.2f}')
        if _is_field_visible(user, workspace, 'product', 'is_active'):
            badge = 'Active' if record.is_active else 'Inactive'
            badge_tone = 'success' if record.is_active else 'neutral'

    elif object_key == 'invoice':
        acc_name = _visible_account_name(
            record, 'invoice', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        if _is_field_visible(user, workspace, 'invoice', 'total_amount'):
            subtitle_parts.append(f'GHS {record.total_amount:,.2f}')
        if _is_field_visible(user, workspace, 'invoice', 'due_date') and record.due_date:
            subtitle_parts.append(f'Due {record.due_date.isoformat()}')
        if _is_field_visible(user, workspace, 'invoice', 'status') and record.status:
            badge = record.status
            badge_tone = _resolve_invoice_status_tone(record)

    elif object_key == 'payment':
        if (
            'invoice' in readable_keys
            and _is_field_visible(user, workspace, 'payment', 'invoice')
            and record.invoice_id
            and record.invoice
            and user_can_see_record(user, workspace, record.invoice)
        ):
            inspect_object_type = 'invoice'
            inspect_record_id = record.invoice_id
            if _is_field_visible(user, workspace, 'invoice', 'invoice_number'):
                subtitle_parts.append(record.invoice.invoice_number)
        if _is_field_visible(user, workspace, 'payment', 'method') and record.method:
            subtitle_parts.append(record.method)
        if _is_field_visible(user, workspace, 'payment', 'payment_date') and record.payment_date:
            subtitle_parts.append(record.payment_date.isoformat())
        if _is_field_visible(user, workspace, 'payment', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Recorded'
                else 'danger'
                if record.status == 'Reversed'
                else 'warn'
            )

    elif object_key == 'contract':
        acc_name = _visible_account_name(
            record, 'contract', user=user, workspace=workspace, readable_keys=readable_keys
        )
        con_name = _visible_contact_name(
            record, 'contract', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'contract', 'value'):
            subtitle_parts.append(f'GHS {record.value:,.2f}')
        if _is_field_visible(user, workspace, 'contract', 'renewal_date') and record.renewal_date:
            subtitle_parts.append(f'Renews {record.renewal_date.isoformat()}')
        elif _is_field_visible(user, workspace, 'contract', 'end_date') and record.end_date:
            subtitle_parts.append(f'Ends {record.end_date.isoformat()}')
        if _is_field_visible(user, workspace, 'contract', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Active'
                else 'danger'
                if record.status == 'Terminated'
                else 'warn'
                if record.status == 'Expired'
                else 'neutral'
            )

    elif object_key == 'policy':
        acc_name = _visible_account_name(
            record, 'policy', user=user, workspace=workspace, readable_keys=readable_keys
        )
        con_name = _visible_contact_name(
            record, 'policy', user=user, workspace=workspace, readable_keys=readable_keys
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'policy', 'premium'):
            subtitle_parts.append(f'GHS {record.premium:,.2f}')
        if _is_field_visible(user, workspace, 'policy', 'renewal_date') and record.renewal_date:
            subtitle_parts.append(f'Renews {record.renewal_date.isoformat()}')
        if _is_field_visible(user, workspace, 'policy', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Active'
                else 'warn'
                if record.status in ('Pending Renewal', 'Expired')
                else 'danger'
                if record.status == 'Cancelled'
                else 'neutral'
            )

    elif object_key == 'program':
        if _is_field_visible(user, workspace, 'program', 'code') and record.code:
            subtitle_parts.append(record.code)
        if _is_field_visible(user, workspace, 'program', 'fee') and record.fee is not None:
            subtitle_parts.append(f'GHS {record.fee:,.2f}')
        if _is_field_visible(user, workspace, 'program', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'Completed' else 'neutral'

    elif object_key == 'enrollment':
        con_name = _visible_contact_name(record, 'enrollment', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if record.program_id and 'program' in readable_keys and user_can_see_record(user, workspace, record.program):
            subtitle_parts.append(record.program.name)
        if _is_field_visible(user, workspace, 'enrollment', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'warn' if record.status == 'Pending' else 'danger' if record.status == 'Withdrawn' else 'info'

    elif object_key == 'membership':
        con_name = _visible_contact_name(record, 'membership', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'membership', 'fee') and record.fee is not None:
            subtitle_parts.append(f'GHS {record.fee:,.2f}')
        if _is_field_visible(user, workspace, 'membership', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'Renewed' else 'warn' if record.status == 'Pending' else 'danger'

    elif object_key == 'booking':
        con_name = _visible_contact_name(record, 'booking', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'booking', 'resource_name') and record.resource_name:
            subtitle_parts.append(record.resource_name)
        if _is_field_visible(user, workspace, 'booking', 'start_date') and record.start_date:
            subtitle_parts.append(record.start_date.isoformat())
        if _is_field_visible(user, workspace, 'booking', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Checked In' else 'info' if record.status == 'Confirmed' else 'warn' if record.status == 'Pending' else 'danger' if record.status == 'Cancelled' else 'neutral'

    elif object_key == 'vehicle':
        if _is_field_visible(user, workspace, 'vehicle', 'registration_number') and record.registration_number:
            subtitle_parts.append(record.registration_number)
        if _is_field_visible(user, workspace, 'vehicle', 'vehicle_type') and record.vehicle_type:
            subtitle_parts.append(record.vehicle_type)
        if _is_field_visible(user, workspace, 'vehicle', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'In Service' else 'warn' if record.status == 'Maintenance' else 'neutral'

    elif object_key == 'property':
        if _is_field_visible(user, workspace, 'property', 'city') and record.city:
            subtitle_parts.append(record.city)
        if _is_field_visible(user, workspace, 'property', 'property_type') and record.property_type:
            subtitle_parts.append(record.property_type)
        if _is_field_visible(user, workspace, 'property', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Available' else 'info' if record.status == 'Occupied' else 'warn' if record.status in ('Under Construction', 'Maintenance') else 'neutral'

    elif object_key == 'asset':
        if _is_field_visible(user, workspace, 'asset', 'serial_number') and record.serial_number:
            subtitle_parts.append(record.serial_number)
        if _is_field_visible(user, workspace, 'asset', 'location') and record.location:
            subtitle_parts.append(record.location)
        if _is_field_visible(user, workspace, 'asset', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'In Use' else 'warn' if record.status == 'Maintenance' else 'neutral'

    elif object_key == 'supplier':
        if _is_field_visible(user, workspace, 'supplier', 'supplies') and record.supplies:
            subtitle_parts.append(record.supplies)
        if _is_field_visible(user, workspace, 'supplier', 'city') and record.city:
            subtitle_parts.append(record.city)
        if _is_field_visible(user, workspace, 'supplier', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'neutral'

    elif object_key == 'purchase':
        if (
            record.supplier_id
            and _is_field_visible(user, workspace, 'purchase', 'supplier')
            and 'supplier' in readable_keys
            and _is_field_visible(user, workspace, 'supplier', 'name')
            and user_can_see_record(user, workspace, record.supplier)
        ):
            subtitle_parts.append(record.supplier.name)
        if _is_field_visible(user, workspace, 'purchase', 'total_amount'):
            subtitle_parts.append(f'GHS {record.total_amount:,.2f}')
        if _is_field_visible(user, workspace, 'purchase', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Received'
                else 'info'
                if record.status == 'Ordered'
                else 'danger'
                if record.status == 'Cancelled'
                else 'neutral'
            )

    elif object_key == 'program':
        if _is_field_visible(user, workspace, 'program', 'code') and record.code:
            subtitle_parts.append(record.code)
        if _is_field_visible(user, workspace, 'program', 'fee') and record.fee is not None:
            subtitle_parts.append(f'GHS {record.fee:,.2f}')
        if _is_field_visible(user, workspace, 'program', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'Completed' else 'neutral'

    elif object_key == 'enrollment':
        con_name = _visible_contact_name(record, 'enrollment', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if record.program_id and 'program' in readable_keys and user_can_see_record(user, workspace, record.program):
            subtitle_parts.append(record.program.name)
        if _is_field_visible(user, workspace, 'enrollment', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'warn' if record.status == 'Pending' else 'danger' if record.status == 'Withdrawn' else 'info'

    elif object_key == 'membership':
        con_name = _visible_contact_name(record, 'membership', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'membership', 'fee') and record.fee is not None:
            subtitle_parts.append(f'GHS {record.fee:,.2f}')
        if _is_field_visible(user, workspace, 'membership', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'Renewed' else 'warn' if record.status == 'Pending' else 'danger'

    elif object_key == 'booking':
        con_name = _visible_contact_name(record, 'booking', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'booking', 'resource_name') and record.resource_name:
            subtitle_parts.append(record.resource_name)
        if _is_field_visible(user, workspace, 'booking', 'start_date') and record.start_date:
            subtitle_parts.append(record.start_date.isoformat())
        if _is_field_visible(user, workspace, 'booking', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Checked In' else 'info' if record.status == 'Confirmed' else 'warn' if record.status == 'Pending' else 'danger' if record.status == 'Cancelled' else 'neutral'

    elif object_key == 'vehicle':
        if _is_field_visible(user, workspace, 'vehicle', 'registration_number') and record.registration_number:
            subtitle_parts.append(record.registration_number)
        if _is_field_visible(user, workspace, 'vehicle', 'vehicle_type') and record.vehicle_type:
            subtitle_parts.append(record.vehicle_type)
        if _is_field_visible(user, workspace, 'vehicle', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'In Service' else 'warn' if record.status == 'Maintenance' else 'neutral'

    elif object_key == 'property':
        if _is_field_visible(user, workspace, 'property', 'city') and record.city:
            subtitle_parts.append(record.city)
        if _is_field_visible(user, workspace, 'property', 'property_type') and record.property_type:
            subtitle_parts.append(record.property_type)
        if _is_field_visible(user, workspace, 'property', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Available' else 'info' if record.status == 'Occupied' else 'warn' if record.status in ('Under Construction', 'Maintenance') else 'neutral'

    elif object_key == 'asset':
        if _is_field_visible(user, workspace, 'asset', 'serial_number') and record.serial_number:
            subtitle_parts.append(record.serial_number)
        if _is_field_visible(user, workspace, 'asset', 'location') and record.location:
            subtitle_parts.append(record.location)
        if _is_field_visible(user, workspace, 'asset', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'In Use' else 'warn' if record.status == 'Maintenance' else 'neutral'

    elif object_key == 'shipment':
        if _is_field_visible(user, workspace, 'shipment', 'origin') and record.origin:
            dest = record.destination if _is_field_visible(user, workspace, 'shipment', 'destination') else ''
            subtitle_parts.append(f'{record.origin} -> {dest}' if dest else record.origin)
        elif _is_field_visible(user, workspace, 'shipment', 'destination') and record.destination:
            subtitle_parts.append(record.destination)
        if _is_field_visible(user, workspace, 'shipment', 'carrier') and record.carrier:
            subtitle_parts.append(record.carrier)
        if _is_field_visible(user, workspace, 'shipment', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Delivered'
                else 'info'
                if record.status == 'In Transit'
                else 'warn'
                if record.status == 'Delayed'
                else 'danger'
                if record.status == 'Cancelled'
                else 'neutral'
            )

    elif object_key == 'program':
        if _is_field_visible(user, workspace, 'program', 'code') and record.code:
            subtitle_parts.append(record.code)
        if _is_field_visible(user, workspace, 'program', 'fee') and record.fee is not None:
            subtitle_parts.append(f'GHS {record.fee:,.2f}')
        if _is_field_visible(user, workspace, 'program', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'Completed' else 'neutral'

    elif object_key == 'enrollment':
        con_name = _visible_contact_name(record, 'enrollment', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if record.program_id and 'program' in readable_keys and user_can_see_record(user, workspace, record.program):
            subtitle_parts.append(record.program.name)
        if _is_field_visible(user, workspace, 'enrollment', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'warn' if record.status == 'Pending' else 'danger' if record.status == 'Withdrawn' else 'info'

    elif object_key == 'membership':
        con_name = _visible_contact_name(record, 'membership', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'membership', 'fee') and record.fee is not None:
            subtitle_parts.append(f'GHS {record.fee:,.2f}')
        if _is_field_visible(user, workspace, 'membership', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'Renewed' else 'warn' if record.status == 'Pending' else 'danger'

    elif object_key == 'booking':
        con_name = _visible_contact_name(record, 'booking', user=user, workspace=workspace, readable_keys=readable_keys)
        if con_name:
            subtitle_parts.append(con_name)
        if _is_field_visible(user, workspace, 'booking', 'resource_name') and record.resource_name:
            subtitle_parts.append(record.resource_name)
        if _is_field_visible(user, workspace, 'booking', 'start_date') and record.start_date:
            subtitle_parts.append(record.start_date.isoformat())
        if _is_field_visible(user, workspace, 'booking', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Checked In' else 'info' if record.status == 'Confirmed' else 'warn' if record.status == 'Pending' else 'danger' if record.status == 'Cancelled' else 'neutral'

    elif object_key == 'vehicle':
        if _is_field_visible(user, workspace, 'vehicle', 'registration_number') and record.registration_number:
            subtitle_parts.append(record.registration_number)
        if _is_field_visible(user, workspace, 'vehicle', 'vehicle_type') and record.vehicle_type:
            subtitle_parts.append(record.vehicle_type)
        if _is_field_visible(user, workspace, 'vehicle', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'In Service' else 'warn' if record.status == 'Maintenance' else 'neutral'

    elif object_key == 'property':
        if _is_field_visible(user, workspace, 'property', 'city') and record.city:
            subtitle_parts.append(record.city)
        if _is_field_visible(user, workspace, 'property', 'property_type') and record.property_type:
            subtitle_parts.append(record.property_type)
        if _is_field_visible(user, workspace, 'property', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Available' else 'info' if record.status == 'Occupied' else 'warn' if record.status in ('Under Construction', 'Maintenance') else 'neutral'

    elif object_key == 'asset':
        if _is_field_visible(user, workspace, 'asset', 'serial_number') and record.serial_number:
            subtitle_parts.append(record.serial_number)
        if _is_field_visible(user, workspace, 'asset', 'location') and record.location:
            subtitle_parts.append(record.location)
        if _is_field_visible(user, workspace, 'asset', 'status') and record.status:
            badge = record.status
            badge_tone = 'success' if record.status == 'Active' else 'info' if record.status == 'In Use' else 'warn' if record.status == 'Maintenance' else 'neutral'

    elif object_key == 'customer_subscription':
        acc_name = _visible_account_name(
            record,
            'customer_subscription',
            user=user,
            workspace=workspace,
            readable_keys=readable_keys,
        )
        if acc_name:
            subtitle_parts.append(acc_name)
        if (
            'product' in readable_keys
            and _is_field_visible(user, workspace, 'customer_subscription', 'product')
            and record.product_id
            and record.product
            and user_can_see_record(user, workspace, record.product)
        ):
            subtitle_parts.append(
                _get_visible_record_label(record.product, 'product', user=user, workspace=workspace)
            )
        elif _is_field_visible(user, workspace, 'customer_subscription', 'product') and record.product_name:
            subtitle_parts.append(record.product_name)
        if _is_field_visible(user, workspace, 'customer_subscription', 'amount'):
            subtitle_parts.append(f'GHS {record.amount:,.2f}')
        if _is_field_visible(user, workspace, 'customer_subscription', 'interval') and record.interval:
            subtitle_parts.append(f'{record.interval}ly')
        if _is_field_visible(user, workspace, 'customer_subscription', 'status') and record.status:
            badge = record.status
            badge_tone = (
                'success'
                if record.status == 'Active'
                else 'danger'
                if record.status == 'Cancelled'
                else 'warn'
            )

    elif object_key == 'activity':
        parent_key = record.target_object_type
        parent_spec = SEARCH_SPEC_BY_KEY.get(parent_key)
        inspect_object_type = parent_key
        inspect_pane_id = parent_spec.pane_id if parent_spec else None
        inspect_record_id = record.target_object_id
        parent_label = activity_parent_labels.get((parent_key, record.target_object_id))
        if parent_spec:
            parent_obj_label, _ = _object_labels_for_workspace(workspace, parent_spec)
            subtitle_parts.append(
                f'On {parent_obj_label}: {parent_label}'
                if parent_label
                else f'On {parent_obj_label} #{record.target_object_id}'
            )
        if _is_field_visible(user, workspace, 'activity', 'activity_type') and record.activity_type:
            badge = (
                'WhatsApp'
                if record.activity_type == Activity.TYPE_WHATSAPP
                else 'WhatsApp Call'
                if record.activity_type == Activity.TYPE_CALL and record.call_channel == 'whatsapp'
                else record.activity_type.capitalize()
            )
            badge_tone = (
                'indigo'
                if record.activity_type == Activity.TYPE_EMAIL
                else 'teal'
                if record.activity_type == Activity.TYPE_SMS
                else 'success'
                if record.activity_type == Activity.TYPE_WHATSAPP
                or (record.activity_type == Activity.TYPE_CALL and record.call_channel == 'whatsapp')
                else 'info'
                if record.activity_type == Activity.TYPE_TASK
                else 'neutral'
            )

    return {
        'object_type': object_key,
        'object_label': obj_label,
        'id': record.id,
        'record_code': record_code,
        'title': title,
        'subtitle': ' · '.join(part for part in subtitle_parts if part),
        'badge': badge,
        'badge_tone': badge_tone,
        'updated_at': record.updated_at.isoformat(),
        'inspect_object_type': inspect_object_type,
        'inspect_pane_id': inspect_pane_id,
        'inspect_subtab_id': SEARCH_SUBTAB_BY_KEY.get(inspect_object_type, '') if inspect_pane_id else '',
        'inspect_record_id': inspect_record_id,
    }


def _build_custom_table_search_queryset(
    workspace,
    user,
    table: CustomTable,
    *,
    query_text: str,
):
    qs = CustomRecord.objects.filter(workspace=workspace, table=table).filter(
        build_record_visibility_q(user, workspace)
    )
    if not query_text:
        return qs
    field_rights = get_user_field_rights(user, workspace, table.object_key)
    q_filter = Q(primary_label__icontains=query_text)
    for cf in table.fields.all():
        if field_rights.get(cf.key) == FIELD_RIGHT_HIDDEN:
            continue
        if cf.field_type in (
            CustomField.TYPE_TEXT,
            CustomField.TYPE_LONG_TEXT,
            CustomField.TYPE_SINGLE_SELECT,
        ):
            q_filter |= Q(**{f'values__{cf.key}__icontains': query_text})
    match = _RECORD_CODE_RE.match(query_text.strip())
    if match and match.group(1).upper() == (table.code_prefix or 'CT').upper():
        q_filter |= Q(id=int(match.group(2)))
    return qs.filter(q_filter)


def _serialize_custom_search_hit(record: CustomRecord, table: CustomTable) -> dict:
    title = record.primary_label or f'{table.name} #{record.id}'
    return {
        'object_type': table.object_key,
        'object_label': table.name,
        'record_id': record.id,
        'record_code': f'{table.code_prefix}-{record.id}',
        'title': title,
        'subtitle': table.plural_name,
        'badge': '',
        'badge_tone': 'neutral',
        'pane_id': 'custom-tables',
        'subtab': table.object_key,
        'icon_key': table.icon_key or 'table',
        'inspect_object_type': table.object_key,
        'inspect_pane_id': 'custom-tables',
        'inspect_subtab_id': table.object_key,
        'inspect_record_id': record.id,
        'updated_at': record.updated_at.isoformat() if record.updated_at else None,
    }


def search_workspace_records(
    workspace,
    user,
    *,
    query: str = '',
    object_type: str = '',
    page: int = 1,
    page_size: int = DEFAULT_SEARCH_PAGE_SIZE,
) -> dict:
    """Search across all enabled, caller-readable CRM objects and custom tables with SQL pagination."""
    ensure_workspace_catalog(workspace)
    enabled_keys = set(
        WorkspaceTable.objects.filter(
            workspace=workspace,
            is_enabled=True,
        ).values_list('object_key', flat=True)
    )

    all_custom_tables = list(
        CustomTable.objects.filter(workspace=workspace).prefetch_related('fields').order_by('name', 'id')
    )
    readable_custom_tables = {
        tbl.object_key: tbl
        for tbl in all_custom_tables
        if user_has_object_right(user, workspace, tbl.object_key, 'read')
    }

    norm_object_type = (object_type or '').strip().lower()
    if norm_object_type:
        canonical = OBJECT_KEY_ALIASES.get(norm_object_type, norm_object_type)
        if canonical in SEARCH_SPEC_BY_KEY:
            spec = SEARCH_SPEC_BY_KEY[canonical]
            label, _ = _object_labels_for_workspace(workspace, spec)
            if canonical not in enabled_keys:
                raise CrmDomainError(f'{label} is not enabled in this workspace.', status_code=404)
            if not user_has_object_right(user, workspace, canonical, 'read'):
                raise CrmDomainError(
                    f'Your role does not have read permission for {label}.',
                    status_code=403,
                )
            norm_object_type = canonical
        else:
            custom_match = next((t for t in all_custom_tables if t.object_key == canonical), None)
            if custom_match is None:
                raise CrmDomainError('Unknown search object type.', status_code=400)
            if canonical not in readable_custom_tables:
                raise CrmDomainError(
                    f'Your role does not have read permission for {custom_match.name}.',
                    status_code=403,
                )
            norm_object_type = canonical

    readable_specs: list[SearchObjectSpec] = []
    readable_keys: set[str] = set()
    for spec in SEARCH_OBJECT_REGISTRY:
        if spec.key in enabled_keys and user_has_object_right(user, workspace, spec.key, 'read'):
            readable_specs.append(spec)
            readable_keys.add(spec.key)

    query_text = (query or '').strip()
    code_match = _parse_record_code_match(query_text) if query_text else None

    querysets_by_key = {}
    counts_by_object: dict[str, int] = {}
    for spec in readable_specs:
        obj_qs = _build_object_search_queryset(
            workspace,
            user,
            spec.key,
            query_text=query_text,
            code_match=code_match,
            enabled_keys=enabled_keys,
            readable_keys=readable_keys,
        )
        querysets_by_key[spec.key] = obj_qs
        counts_by_object[spec.key] = obj_qs.count()

    for tbl_key, tbl in readable_custom_tables.items():
        c_qs = _build_custom_table_search_queryset(workspace, user, tbl, query_text=query_text)
        querysets_by_key[tbl_key] = c_qs
        counts_by_object[tbl_key] = c_qs.count()

    searchable_objects = []
    for spec in readable_specs:
        singular, plural = _object_labels_for_workspace(workspace, spec)
        searchable_objects.append(
            {
                'key': spec.key,
                'label': singular,
                'plural_label': plural,
                'pane_id': spec.pane_id,
                'count': counts_by_object[spec.key],
            }
        )
    for tbl_key, tbl in readable_custom_tables.items():
        searchable_objects.append(
            {
                'key': tbl_key,
                'label': tbl.name,
                'plural_label': tbl.plural_name,
                'pane_id': 'custom-tables',
                'icon_key': tbl.icon_key or 'table',
                'count': counts_by_object[tbl_key],
            }
        )

    offset = (page - 1) * page_size
    ordered_hits: list[tuple[str, object]] = []

    if norm_object_type:
        total_count = counts_by_object.get(norm_object_type, 0)
        if total_count > 0:
            rows = list(
                querysets_by_key[norm_object_type]
                .order_by('-updated_at', '-id')[offset : offset + page_size]
            )
            ordered_hits = [(norm_object_type, row) for row in rows]
    else:
        total_count = sum(counts_by_object.values())
        non_empty_parts = [
            querysets_by_key[spec.key]
            .order_by()
            .annotate(_search_obj=Value(spec.key, output_field=CharField()))
            .values('_search_obj', 'id', 'updated_at')
            for spec in readable_specs
            if counts_by_object[spec.key] > 0
        ]
        for tbl_key in readable_custom_tables:
            if counts_by_object[tbl_key] > 0:
                non_empty_parts.append(
                    querysets_by_key[tbl_key]
                    .order_by()
                    .annotate(_search_obj=Value(tbl_key, output_field=CharField()))
                    .values('_search_obj', 'id', 'updated_at')
                )
        if non_empty_parts:
            combined_qs = (
                non_empty_parts[0]
                if len(non_empty_parts) == 1
                else non_empty_parts[0].union(*non_empty_parts[1:], all=True)
            )
            page_refs = list(combined_qs.order_by('-updated_at', '-id')[offset : offset + page_size])
            ids_by_obj: dict[str, list[int]] = {}
            for ref in page_refs:
                ids_by_obj.setdefault(ref['_search_obj'], []).append(ref['id'])

            hydrated: dict[tuple[str, int], object] = {}
            for obj_key, ids in ids_by_obj.items():
                if obj_key in readable_custom_tables:
                    for row in CustomRecord.objects.filter(
                        workspace=workspace,
                        table=readable_custom_tables[obj_key],
                        id__in=ids,
                    ):
                        hydrated[(obj_key, row.id)] = row
                else:
                    for row in _build_base_queryset(workspace, obj_key, user=user).filter(id__in=ids):
                        hydrated[(obj_key, row.id)] = row

            for ref in page_refs:
                key_pair = (ref['_search_obj'], ref['id'])
                if key_pair in hydrated:
                    ordered_hits.append((ref['_search_obj'], hydrated[key_pair]))

    activity_rows = [row for obj_key, row in ordered_hits if obj_key == 'activity']
    activity_parent_labels = (
        _batch_activity_parent_labels(workspace, user, activity_rows)
        if activity_rows
        else {}
    )

    results = [
        _serialize_custom_search_hit(row, readable_custom_tables[obj_key])
        if obj_key in readable_custom_tables
        else _serialize_search_hit(
            row,
            obj_key,
            workspace=workspace,
            user=user,
            readable_keys=readable_keys,
            activity_parent_labels=activity_parent_labels,
        )
        for obj_key, row in ordered_hits
    ]

    total_pages = max(1, math.ceil(total_count / page_size)) if total_count else 1
    commands = _build_search_commands(
        workspace,
        user,
        query_text=query_text,
        enabled_keys=enabled_keys,
        readable_keys=readable_keys,
        readable_specs=readable_specs,
        readable_custom_tables=readable_custom_tables,
    )
    quick_create = (
        _build_quick_create_shortcuts(
            workspace,
            user,
            query_text=query_text,
            enabled_keys=enabled_keys,
            norm_object_type=norm_object_type,
        )
        if total_count == 0 and query_text
        else []
    )

    return {
        'query': query_text,
        'object_type': norm_object_type,
        'results': results,
        'commands': commands,
        'quick_create': quick_create,
        'searchable_objects': searchable_objects,
        'counts_by_object': counts_by_object,
        'total_count': total_count,
        'all_objects_total_count': sum(counts_by_object.values()),
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'has_next': page < total_pages,
        'has_previous': page > 1,
    }


_EMAIL_LIKE_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_PHONE_LIKE_RE = re.compile(r'^[\d\s+\-().]{6,}$')

_QUICK_CREATE_OBJECTS: tuple[tuple[str, str, str, str], ...] = (
    ('contact', 'Contact', 'contacts', 'name'),
    ('lead', 'Lead', 'leads', 'name'),
    ('account', 'Account', 'accounts', 'name'),
    ('deal', 'Deal', 'deals', 'title'),
    ('ticket', 'Ticket', 'tickets', 'title'),
    ('job', 'Job', 'jobs', 'title'),
    ('appointment', 'Appointment', 'appointments', 'title'),
    ('campaign', 'Campaign', 'campaigns', 'name'),
    ('product', 'Product', 'products', 'name'),
    ('contract', 'Contract', 'contracts', 'title'),
    ('policy', 'Policy', 'policies', 'title'),
    ('supplier', 'Supplier', 'suppliers', 'name'),
    ('purchase', 'Purchase', 'purchases', 'title'),
    ('shipment', 'Shipment', 'shipments', 'reference'),
    ('program', 'Program', 'programs', 'name'),
    ('enrollment', 'Enrollment', 'enrollments', 'contact'),
    ('membership', 'Membership', 'memberships', 'plan_name'),
    ('booking', 'Booking', 'bookings', 'title'),
    ('vehicle', 'Vehicle', 'vehicles', 'name'),
    ('property', 'Property', 'properties', 'name'),
    ('asset', 'Asset', 'assets', 'name'),
)


def _build_search_commands(
    workspace,
    user,
    *,
    query_text: str,
    enabled_keys: set[str],
    readable_keys: set[str],
    readable_specs: list,
    readable_custom_tables: dict[str, CustomTable] | None = None,
) -> list[dict]:
    """Return permission- and pack-aware quick-navigation commands for Global Search."""
    contact_label = getattr(workspace, 'contact_label', '') or 'Contact'
    contact_plural = f'{contact_label}s' if not contact_label.endswith('s') else contact_label

    candidates: list[dict] = [
        {
            'id': 'nav_dashboard',
            'label': 'Go to Dashboard',
            'subtitle': 'Workspace overview & KPIs',
            'pane_id': 'dashboard',
            'subtab': '',
            'action': 'navigate',
            'keywords': 'dashboard home overview kpi',
        },
    ]

    if 'deal' in enabled_keys and 'deal' in readable_keys:
        candidates.append(
            {
                'id': 'nav_deals_board',
                'label': 'Go to Deals Board',
                'subtitle': 'Pipeline Kanban view',
                'pane_id': 'deals',
                'subtab': 'kanban',
                'action': 'navigate',
                'keywords': 'deals board kanban pipeline',
            }
        )
        candidates.append(
            {
                'id': 'nav_deals_list',
                'label': 'Go to Deals List',
                'subtitle': 'Deals table & saved views',
                'pane_id': 'deals',
                'subtab': 'list',
                'action': 'navigate',
                'keywords': 'deals list table',
            }
        )

    seen_panes: set[str] = {'dashboard', 'deals'}
    for spec in readable_specs:
        if spec.key == 'payment' or spec.pane_id in seen_panes:
            continue
        seen_panes.add(spec.pane_id)
        obj_def = OBJECTS_BY_KEY.get(spec.key)
        default_plural = obj_def.plural_label if obj_def else spec.key.replace('_', ' ').title()
        plural = contact_plural if spec.key == 'contact' else default_plural
        candidates.append(
            {
                'id': f'nav_{spec.pane_id}',
                'label': f'Go to {plural}',
                'subtitle': f'{plural} list',
                'pane_id': spec.pane_id,
                'subtab': '',
                'action': 'navigate',
                'keywords': f'{plural.lower()} {spec.key} list',
            }
        )

    for tbl_key, tbl in (readable_custom_tables or {}).items():
        plural = tbl.plural_name or tbl.name
        candidates.append(
            {
                'id': f'nav_custom_{tbl_key}',
                'label': f'Go to {plural}',
                'subtitle': f'{tbl.name} custom table',
                'pane_id': 'custom-tables',
                'subtab': tbl_key,
                'icon_key': tbl.icon_key or 'table',
                'action': 'navigate',
                'keywords': f'{plural.lower()} {tbl.name.lower()} {tbl_key} custom table',
            }
        )

    candidates.append(
        {
            'id': 'nav_audit',
            'label': 'Open Audit Log',
            'subtitle': 'Workspace activity & change history',
            'pane_id': '',
            'subtab': '',
            'action': 'open_audit_log',
            'keywords': 'audit log history changes trail',
        }
    )
    candidates.append(
        {
            'id': 'nav_settings',
            'label': 'Go to Settings',
            'subtitle': 'Workspace, roles, packs & preferences',
            'pane_id': 'settings',
            'subtab': '',
            'action': 'navigate',
            'keywords': 'settings preferences roles packs',
        }
    )

    q_lower = query_text.strip().lower()
    if q_lower:
        candidates = [
            cmd
            for cmd in candidates
            if q_lower in cmd['label'].lower()
            or q_lower in cmd['subtitle'].lower()
            or q_lower in cmd['keywords']
        ]
    return [
        {k: v for k, v in cmd.items() if k != 'keywords'}
        for cmd in candidates[:8]
    ]


def _build_quick_create_shortcuts(
    workspace,
    user,
    *,
    query_text: str,
    enabled_keys: set[str],
    norm_object_type: str,
) -> list[dict]:
    """Build zero-match quick-create shortcuts pre-filled from the search query."""
    q = query_text.strip()
    if not q:
        return []

    is_email = bool(_EMAIL_LIKE_RE.match(q))
    digits_count = sum(ch.isdigit() for ch in q)
    is_phone = (not is_email) and bool(_PHONE_LIKE_RE.match(q)) and digits_count >= 5

    contact_label = getattr(workspace, 'contact_label', '') or 'Contact'
    shortcuts: list[dict] = []

    for obj_key, default_label, pane_id, primary_field in _QUICK_CREATE_OBJECTS:
        if norm_object_type and norm_object_type != obj_key:
            continue
        if obj_key not in enabled_keys:
            continue
        if not user_has_object_right(user, workspace, obj_key, 'create'):
            continue

        prefill: dict[str, str] = {}
        if is_email and obj_key in ('account', 'contact', 'lead') and _is_field_visible(user, workspace, obj_key, 'email'):
            prefill['email'] = q
        elif is_phone and obj_key in ('account', 'contact', 'lead') and _is_field_visible(user, workspace, obj_key, 'phone'):
            prefill['phone'] = q
        elif _is_field_visible(user, workspace, obj_key, primary_field):
            prefill[primary_field] = q

        if not prefill:
            continue

        label = contact_label if obj_key == 'contact' else default_label
        shortcuts.append(
            {
                'object_key': obj_key,
                'object_label': label,
                'pane_id': pane_id,
                'label': f'Create {label} "{q}"',
                'prefill': prefill,
            }
        )
        if len(shortcuts) >= 4:
            break

    return shortcuts
