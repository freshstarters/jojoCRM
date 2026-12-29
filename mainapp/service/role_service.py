from copy import deepcopy
from dataclasses import dataclass

from django.db.models import Count, Q

from ..catalog import ALL_OBJECTS, OBJECTS_BY_KEY
from ..models import (
    Account,
    Activity,
    Appointment,
    Asset,
    AuditLog,
    Booking,
    Campaign,
    Contact,
    Contract,
    CustomField,
    CustomRecord,
    CustomTable,
    CustomerSubscription,
    Deal,
    Enrollment,
    Invoice,
    Job,
    Lead,
    LineItem,
    Membership,
    Payment,
    Policy,
    Product,
    Program,
    Property,
    Purchase,
    Role,
    Shipment,
    Supplier,
    Ticket,
    Vehicle,
    Visit,
)
from .audit_service import record_audit_event
from .cache_service import (
    DOMAIN_MEMBERS,
    DOMAIN_ROLES,
    get_or_set_workspace_cache_bundle,
    invalidate_workspace_cache,
)

CRUD_ACTIONS: tuple[str, ...] = ('create', 'read', 'update', 'delete')

FIELD_RIGHT_HIDDEN = 'hidden'
FIELD_RIGHT_READ_ONLY = 'read_only'
FIELD_RIGHT_EDITABLE = 'editable'
FIELD_RIGHT_LEVELS: tuple[str, ...] = (
    FIELD_RIGHT_HIDDEN,
    FIELD_RIGHT_READ_ONLY,
    FIELD_RIGHT_EDITABLE,
)

ROLE_SWITCH_MODEL_FIELDS: dict[str, str] = {
    'import': 'allow_import',
    'export': 'allow_export',
    'automations': 'automations',
    'scripts': 'scripts',
    'users_and_roles': 'users_and_roles',
    'theme_and_layouts': 'theme_and_layouts',
    'unattended_agent': 'unattended_agent',
}

S2_1_OBJECT_KEYS: tuple[str, ...] = (
    'account',
    'contact',
    'lead',
    'deal',
    'activity',
    'job',
    'appointment',
    'ticket',
)
S2_4_CONFIGURABLE_OBJECT_KEYS: tuple[str, ...] = (
    'account',
    'contact',
    'activity',
    'lead',
    'deal',
    'job',
    'appointment',
    'ticket',
    'campaign',
    'visit',
    'product',
    'line_item',
    'invoice',
    'payment',
    'contract',
    'customer_subscription',
    'policy',
    'supplier',
    'purchase',
    'shipment',
    'program',
    'enrollment',
    'membership',
    'booking',
    'vehicle',
    'property',
    'asset',
)
CUSTOM_TABLE_OBJECT_KEY = 'custom_table'
ALL_OBJECT_KEYS: tuple[str, ...] = tuple(obj.key for obj in ALL_OBJECTS) + (CUSTOM_TABLE_OBJECT_KEY,)


@dataclass(frozen=True)
class FieldSchema:
    key: str
    label: str
    payload_keys: tuple[str, ...]
    serialized_keys: tuple[str, ...]
    uses_contact_label: bool = False


OBJECT_FIELD_SCHEMAS: dict[str, tuple[FieldSchema, ...]] = {
    'account': (
        FieldSchema('name', 'Company name', ('name', 'company'), ('name',)),
        FieldSchema('city', 'City', ('city',), ('city',)),
        FieldSchema('phone', 'Phone', ('phone',), ('phone',)),
        FieldSchema('email', 'Email', ('email',), ('email',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'contact': (
        FieldSchema('name', 'Full name', ('name',), ('name',)),
        FieldSchema('title', 'Job title', ('title',), ('title',)),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema('email', 'Email', ('email',), ('email',)),
        FieldSchema('phone', 'Phone', ('phone',), ('phone',)),
        FieldSchema('sms_consent', 'SMS consent', ('sms_consent',), ('sms_consent',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'lead': (
        FieldSchema('name', 'Lead name', ('name',), ('name',)),
        FieldSchema('company', 'Company', ('company',), ('company',)),
        FieldSchema('email', 'Email', ('email',), ('email',)),
        FieldSchema('phone', 'Phone', ('phone',), ('phone',)),
        FieldSchema('sms_consent', 'SMS consent', ('sms_consent',), ('sms_consent',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('lead_score', 'Lead score', ('lead_score',), ('lead_score',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'deal': (
        FieldSchema('title', 'Deal title', ('title', 'name'), ('title',)),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('amount', 'Amount (GHS)', ('amount', 'value'), ('amount',)),
        FieldSchema(
            'stage',
            'Stage',
            ('stage', 'pipeline_stage_id', 'stage_id', 'pipeline_id', 'closed_at', 'close_reason'),
            ('stage', 'stage_tone', 'stage_outcome', 'pipeline_stage_id', 'pipeline_id', 'pipeline_name', 'closed_at', 'close_reason'),
        ),
        FieldSchema('target_close_date', 'Target close date', ('target_close_date',), ('target_close_date',)),
        FieldSchema('win_probability', 'Win probability (%)', ('win_probability',), ('win_probability',)),
        FieldSchema('estimated_margin', 'Estimated margin (GHS)', ('estimated_margin',), ('estimated_margin',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'job': (
        FieldSchema('title', 'Job title', ('title', 'name'), ('title',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
        FieldSchema('due_date', 'Due date', ('due_date',), ('due_date',)),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'appointment': (
        FieldSchema('title', 'Appointment title', ('title', 'name'), ('title',)),
        FieldSchema('scheduled_at', 'Scheduled time', ('scheduled_at', 'time'), ('scheduled_at', 'time')),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'ticket': (
        FieldSchema('title', 'Ticket title', ('title', 'subject', 'name'), ('title',)),
        FieldSchema(
            'status',
            'Status',
            ('status', 'ticket_status_id', 'ticket_status'),
            ('status', 'ticket_status_id', 'status_tone', 'status_is_closed'),
        ),
        FieldSchema('priority', 'Priority', ('priority',), ('priority',)),
        FieldSchema('sentiment', 'Sentiment', ('sentiment',), ('sentiment',)),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
        FieldSchema('description', 'Description', ('description', 'notes'), ('description',)),
    ),
    'campaign': (
        FieldSchema('name', 'Campaign name', ('name', 'title'), ('name',)),
        FieldSchema('channel', 'Channel', ('channel',), ('channel', 'channel_label')),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('start_date', 'Start date', ('start_date', 'start'), ('start_date',)),
        FieldSchema('end_date', 'End date', ('end_date', 'end'), ('end_date',)),
        FieldSchema('subject', 'Subject', ('subject',), ('subject',)),
        FieldSchema('message_body', 'Message body', ('message_body', 'message', 'body'), ('message_body',)),
        FieldSchema(
            'members',
            'Members',
            ('members',),
            ('members', 'member_count', 'visible_member_count', 'hidden_member_count', 'total_member_count'),
        ),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'activity': (
        FieldSchema('activity_type', 'Activity type', ('activity_type', 'type'), ('activity_type', 'type')),
        FieldSchema('summary', 'Summary', ('summary', 'text', 'body', 'notes'), ('summary', 'text')),
        FieldSchema('due_at', 'Due at', ('due_at', 'due_date'), ('due_at',)),
        FieldSchema('is_completed', 'Completed', ('is_completed', 'done'), ('is_completed',)),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
    ),
    'visit': (
        FieldSchema('date', 'Visit date', ('date', 'visited_at'), ('date', 'visited_at')),
        FieldSchema('reason', 'Reason', ('reason',), ('reason',)),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
        FieldSchema('follow_up', 'Follow-up', ('follow_up',), ('follow_up',)),
    ),
    'product': (
        FieldSchema('name', 'Product name', ('name',), ('name',)),
        FieldSchema('sku', 'SKU', ('sku',), ('sku',)),
        FieldSchema('unit_price', 'Unit price (GHS)', ('unit_price',), ('unit_price',)),
        FieldSchema('description', 'Description', ('description',), ('description',)),
        FieldSchema('is_active', 'Active', ('is_active',), ('is_active',)),
    ),
    'line_item': (
        FieldSchema(
            'product',
            'Product',
            ('product_id', 'product'),
            ('product_id', 'product', 'product_name', 'product_sku'),
        ),
        FieldSchema(
            'warehouse',
            'Warehouse',
            ('warehouse_id', 'warehouse'),
            ('warehouse_id', 'warehouse', 'warehouse_name'),
        ),
        FieldSchema('description', 'Description', ('description',), ('description',)),
        FieldSchema('quantity', 'Quantity', ('quantity',), ('quantity',)),
        FieldSchema('unit_price', 'Unit price (GHS)', ('unit_price',), ('unit_price',)),
        FieldSchema('line_total', 'Line total (GHS)', ('line_total',), ('line_total',)),
    ),
    'invoice': (
        FieldSchema('invoice_number', 'Invoice #', ('invoice_number',), ('invoice_number',)),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('issue_date', 'Issue date', ('issue_date',), ('issue_date',)),
        FieldSchema('due_date', 'Due date', ('due_date',), ('due_date',)),
        FieldSchema(
            'status',
            'Status',
            ('status', 'invoice_status_id'),
            ('status', 'status_tone', 'status_category', 'invoice_status_id'),
        ),
        FieldSchema(
            'total_amount',
            'Total (GHS)',
            ('total_amount', 'subtotal'),
            ('subtotal', 'total_amount', 'amount_paid', 'balance_due'),
        ),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'payment': (
        FieldSchema('invoice', 'Invoice', ('invoice_id', 'invoice'), ('invoice_id', 'invoice')),
        FieldSchema('amount', 'Amount (GHS)', ('amount',), ('amount',)),
        FieldSchema('payment_date', 'Payment date', ('payment_date',), ('payment_date',)),
        FieldSchema('method', 'Method', ('method',), ('method',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('reference', 'Reference', ('reference',), ('reference',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'contract': (
        FieldSchema('title', 'Title', ('title', 'name'), ('title',)),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('start_date', 'Start date', ('start_date',), ('start_date',)),
        FieldSchema('end_date', 'End date', ('end_date',), ('end_date',)),
        FieldSchema('renewal_date', 'Renewal date', ('renewal_date',), ('renewal_date',)),
        FieldSchema('value', 'Value (GHS)', ('value',), ('value',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'customer_subscription': (
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account', 'account_name')),
        FieldSchema('product', 'Product', ('product_id', 'product'), ('product_id', 'product', 'product_name', 'product_sku')),
        FieldSchema('quantity', 'Quantity', ('quantity',), ('quantity',)),
        FieldSchema('amount', 'Amount (GHS)', ('amount',), ('amount',)),
        FieldSchema('interval', 'Interval', ('interval',), ('interval',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('next_billing_date', 'Next billing date', ('next_billing_date',), ('next_billing_date',)),
        FieldSchema('cancellation_risk', 'Cancellation risk', ('cancellation_risk',), ('cancellation_risk',)),
        FieldSchema('warehouse', 'Warehouse', ('warehouse_id', 'warehouse'), ('warehouse_id', 'warehouse_name')),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'policy': (
        FieldSchema('policy_number', 'Policy number', ('policy_number',), ('policy_number',)),
        FieldSchema('title', 'Schedule title', ('title',), ('title',)),
        FieldSchema(
            'product',
            'Product',
            ('product_id', 'product', 'product_name'),
            ('product_id', 'product', 'product_name', 'product_sku'),
        ),
        FieldSchema('carrier', 'Carrier', ('carrier',), ('carrier',)),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema(
            'contact',
            'Contact',
            ('contact_id', 'contact'),
            ('contact_id', 'contact'),
            uses_contact_label=True,
        ),
        FieldSchema('premium', 'Premium (GHS)', ('premium',), ('premium',)),
        FieldSchema('billing_frequency', 'Billing frequency', ('billing_frequency',), ('billing_frequency',)),
        FieldSchema('coverage_amount', 'Coverage amount (GHS)', ('coverage_amount',), ('coverage_amount',)),
        FieldSchema('effective_date', 'Effective date', ('effective_date',), ('effective_date',)),
        FieldSchema('expiry_date', 'Expiry date', ('expiry_date',), ('expiry_date',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('renewal_date', 'Renewal date', ('renewal_date', 'renewal'), ('renewal_date',)),
        FieldSchema('beneficiary_summary', 'Beneficiary summary', ('beneficiary_summary',), ('beneficiary_summary',)),
        FieldSchema('claims_notes', 'Claims notes', ('claims_notes',), ('claims_notes',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'supplier': (
        FieldSchema('name', 'Supplier name', ('name',), ('name',)),
        FieldSchema('contact_name', 'Contact person', ('contact_name',), ('contact_name',)),
        FieldSchema('supplies', 'Supplies', ('supplies',), ('supplies',)),
        FieldSchema('email', 'Email', ('email',), ('email',)),
        FieldSchema('phone', 'Phone', ('phone',), ('phone',)),
        FieldSchema('city', 'City', ('city',), ('city',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'purchase': (
        FieldSchema('title', 'Purchase title', ('title',), ('title',)),
        FieldSchema('supplier', 'Supplier', ('supplier_id', 'supplier'), ('supplier_id', 'supplier')),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('order_date', 'Order date', ('order_date',), ('order_date',)),
        FieldSchema('expected_date', 'Expected date', ('expected_date',), ('expected_date',)),
        FieldSchema('received_at', 'Received at', ('received_at',), ('received_at',)),
        FieldSchema('total_amount', 'Total amount (GHS)', ('total_amount',), ('total_amount',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'shipment': (
        FieldSchema('reference', 'Reference', ('reference',), ('reference',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('origin', 'Origin', ('origin',), ('origin',)),
        FieldSchema('destination', 'Destination', ('destination',), ('destination',)),
        FieldSchema('carrier', 'Carrier', ('carrier',), ('carrier',)),
        FieldSchema('shipped_at', 'Shipped date', ('shipped_at',), ('shipped_at',)),
        FieldSchema('expected_date', 'Expected date', ('expected_date',), ('expected_date',)),
        FieldSchema('delivered_at', 'Delivered date', ('delivered_at',), ('delivered_at',)),
        FieldSchema('invoice', 'Invoice', ('invoice_id', 'invoice'), ('invoice_id', 'invoice')),
        FieldSchema('purchase', 'Purchase', ('purchase_id', 'purchase'), ('purchase_id', 'purchase')),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'program': (
        FieldSchema('name', 'Program name', ('name',), ('name',)),
        FieldSchema('code', 'Code', ('code',), ('code',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('start_date', 'Start date', ('start_date',), ('start_date',)),
        FieldSchema('end_date', 'End date', ('end_date',), ('end_date',)),
        FieldSchema('capacity', 'Capacity', ('capacity',), ('capacity',)),
        FieldSchema('fee', 'Fee (GHS)', ('fee',), ('fee',)),
        FieldSchema('description', 'Description', ('description',), ('description',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'enrollment': (
        FieldSchema('contact', 'Contact', ('contact_id', 'contact'), ('contact_id', 'contact'), uses_contact_label=True),
        FieldSchema('program', 'Program', ('program_id', 'program'), ('program_id', 'program')),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('start_date', 'Start date', ('start_date',), ('start_date',)),
        FieldSchema('end_date', 'End date', ('end_date',), ('end_date',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'membership': (
        FieldSchema('plan_name', 'Plan name', ('plan_name',), ('plan_name',)),
        FieldSchema('contact', 'Contact', ('contact_id', 'contact'), ('contact_id', 'contact'), uses_contact_label=True),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('start_date', 'Start date', ('start_date',), ('start_date',)),
        FieldSchema('end_date', 'End date', ('end_date',), ('end_date',)),
        FieldSchema('fee', 'Fee (GHS)', ('fee',), ('fee',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'booking': (
        FieldSchema('title', 'Booking title', ('title',), ('title',)),
        FieldSchema('contact', 'Contact', ('contact_id', 'contact'), ('contact_id', 'contact'), uses_contact_label=True),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema('resource_name', 'Resource', ('resource_name',), ('resource_name',)),
        FieldSchema('start_date', 'Start date', ('start_date',), ('start_date',)),
        FieldSchema('end_date', 'End date', ('end_date',), ('end_date',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('amount', 'Amount (GHS)', ('amount',), ('amount',)),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'vehicle': (
        FieldSchema('name', 'Vehicle name', ('name',), ('name',)),
        FieldSchema('registration_number', 'Registration number', ('registration_number',), ('registration_number',)),
        FieldSchema('vehicle_type', 'Vehicle type', ('vehicle_type',), ('vehicle_type',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema('contact', 'Contact', ('contact_id', 'contact'), ('contact_id', 'contact'), uses_contact_label=True),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'property': (
        FieldSchema('name', 'Property name', ('name',), ('name',)),
        FieldSchema('address', 'Address', ('address',), ('address',)),
        FieldSchema('city', 'City', ('city',), ('city',)),
        FieldSchema('property_type', 'Property type', ('property_type',), ('property_type',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema('contact', 'Contact', ('contact_id', 'contact'), ('contact_id', 'contact'), uses_contact_label=True),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
    'asset': (
        FieldSchema('name', 'Asset name', ('name',), ('name',)),
        FieldSchema('serial_number', 'Serial number', ('serial_number',), ('serial_number',)),
        FieldSchema('category', 'Category', ('category',), ('category',)),
        FieldSchema('status', 'Status', ('status',), ('status',)),
        FieldSchema('location', 'Location', ('location',), ('location',)),
        FieldSchema('purchase_date', 'Purchase date', ('purchase_date',), ('purchase_date',)),
        FieldSchema('value', 'Value (GHS)', ('value',), ('value',)),
        FieldSchema('assignee', 'Assignee', ('assignee_id', 'assignee'), ('assignee_id', 'assignee')),
        FieldSchema('account', 'Account', ('account_id', 'account'), ('account_id', 'account')),
        FieldSchema('contact', 'Contact', ('contact_id', 'contact'), ('contact_id', 'contact'), uses_contact_label=True),
        FieldSchema('notes', 'Notes', ('notes',), ('notes',)),
    ),
}

PRIMARY_LABEL_FIELD_BY_OBJECT: dict[str, str] = {
    'account': 'name',
    'contact': 'name',
    'lead': 'name',
    'deal': 'title',
    'job': 'title',
    'appointment': 'title',
    'visit': 'reason',
    'ticket': 'title',
    'campaign': 'name',
    'activity': 'summary',
    'product': 'name',
    'line_item': 'product_name',
    'invoice': 'invoice_number',
    'payment': 'reference',
    'contract': 'title',
    'customer_subscription': 'account_name',
    'policy': 'product_name',
    'supplier': 'name',
    'purchase': 'title',
    'shipment': 'reference',
    'program': 'name',
    'enrollment': 'id',
    'membership': 'plan_name',
    'booking': 'title',
    'vehicle': 'name',
    'property': 'name',
    'asset': 'name',
}

_SHARED_RECORD_MODELS = (
    ('account', Account),
    ('contact', Contact),
    ('lead', Lead),
    ('deal', Deal),
    ('job', Job),
    ('appointment', Appointment),
    ('visit', Visit),
    ('ticket', Ticket),
    ('campaign', Campaign),
    ('activity', Activity),
    ('product', Product),
    ('line_item', LineItem),
    ('invoice', Invoice),
    ('payment', Payment),
    ('contract', Contract),
    ('customer_subscription', CustomerSubscription),
    ('policy', Policy),
    ('supplier', Supplier),
    ('purchase', Purchase),
    ('shipment', Shipment),
    ('program', Program),
    ('enrollment', Enrollment),
    ('membership', Membership),
    ('booking', Booking),
    ('vehicle', Vehicle),
    ('property', Property),
    ('asset', Asset),
)


def _custom_table_default_crud(table: CustomTable, *, is_owner: bool = False) -> dict[str, bool]:
    if is_owner:
        return {'create': True, 'read': True, 'update': True, 'delete': True}
    access = getattr(table, 'default_staff_access', CustomTable.ACCESS_CRUD)
    if access == CustomTable.ACCESS_NONE:
        return {'create': False, 'read': False, 'update': False, 'delete': False}
    if access == CustomTable.ACCESS_READ_ONLY:
        return {'create': False, 'read': True, 'update': False, 'delete': False}
    return {'create': True, 'read': True, 'update': True, 'delete': False}


def _get_workspace_custom_tables_for_roles(workspace) -> list[CustomTable]:
    if workspace is None or not getattr(workspace, 'id', None):
        return []
    return list(
        CustomTable.objects.filter(workspace=workspace)
        .prefetch_related('fields')
        .order_by('name', 'id')
    )


def build_default_object_rights(*, is_owner: bool = False) -> dict[str, dict[str, bool]]:
    """Build default per-object CRUD permissions for Owner or Staff roles."""
    default_delete = bool(is_owner)
    rights = {}
    for obj_key in ALL_OBJECT_KEYS:
        if obj_key == CUSTOM_TABLE_OBJECT_KEY and not is_owner:
            rights[obj_key] = {
                'create': False,
                'read': True,
                'update': False,
                'delete': False,
            }
        else:
            rights[obj_key] = {
                'create': True,
                'read': True,
                'update': True,
                'delete': default_delete,
            }
    return rights


def build_default_field_rights() -> dict[str, dict[str, str]]:
    """Build default per-object field permissions (every field editable)."""
    return {
        obj_key: {
            schema.key: FIELD_RIGHT_EDITABLE
            for schema in schemas
        }
        for obj_key, schemas in OBJECT_FIELD_SCHEMAS.items()
    }


def normalize_role_object_rights(
    role: Role | None,
    *,
    is_owner_fallback: bool = False,
    workspace=None,
) -> dict[str, dict[str, bool]]:
    """Return a complete {object_key: {create, read, update, delete}} map for a role."""
    resolved_ws = workspace or (getattr(role, 'workspace', None) if role is not None else None)
    custom_tables = _get_workspace_custom_tables_for_roles(resolved_ws)

    if role is None:
        normalized = build_default_object_rights(is_owner=is_owner_fallback)
        for tbl in custom_tables:
            normalized[tbl.object_key] = _custom_table_default_crud(tbl, is_owner=is_owner_fallback)
        return normalized
    if role.is_owner:
        normalized = build_default_object_rights(is_owner=True)
        for tbl in custom_tables:
            normalized[tbl.object_key] = _custom_table_default_crud(tbl, is_owner=True)
        return normalized

    normalized = build_default_object_rights(is_owner=False)
    stored = role.object_rights if isinstance(role.object_rights, dict) else {}
    for obj_key in ALL_OBJECT_KEYS:
        raw_entry = stored.get(obj_key)
        if not isinstance(raw_entry, dict):
            continue
        for action in CRUD_ACTIONS:
            if isinstance(raw_entry.get(action), bool):
                normalized[obj_key][action] = raw_entry[action]

    for tbl in custom_tables:
        default_entry = _custom_table_default_crud(tbl, is_owner=False)
        raw_entry = stored.get(tbl.object_key)
        if isinstance(raw_entry, dict):
            for action in CRUD_ACTIONS:
                if isinstance(raw_entry.get(action), bool):
                    default_entry[action] = raw_entry[action]
        normalized[tbl.object_key] = default_entry

    return normalized


def normalize_role_field_rights(
    role: Role | None,
    *,
    is_owner_fallback: bool = False,
    workspace=None,
) -> dict[str, dict[str, str]]:
    """Return a complete {object_key: {field_key: hidden|read_only|editable}} map."""
    resolved_ws = workspace or (getattr(role, 'workspace', None) if role is not None else None)
    custom_tables = _get_workspace_custom_tables_for_roles(resolved_ws)

    normalized = build_default_field_rights()
    for tbl in custom_tables:
        normalized[tbl.object_key] = {
            field.key: FIELD_RIGHT_EDITABLE
            for field in tbl.fields.all()
        }

    if role is None or role.is_owner or is_owner_fallback:
        return normalized

    stored = role.field_rights if isinstance(role.field_rights, dict) else {}
    for obj_key, schemas in OBJECT_FIELD_SCHEMAS.items():
        raw_entry = stored.get(obj_key)
        if not isinstance(raw_entry, dict):
            continue
        for schema in schemas:
            raw_level = raw_entry.get(schema.key)
            if raw_level in FIELD_RIGHT_LEVELS:
                normalized[obj_key][schema.key] = raw_level

    for tbl in custom_tables:
        raw_entry = stored.get(tbl.object_key)
        if not isinstance(raw_entry, dict):
            continue
        for field in tbl.fields.all():
            raw_level = raw_entry.get(field.key)
            if raw_level in FIELD_RIGHT_LEVELS:
                normalized[tbl.object_key][field.key] = raw_level

    return normalized


def serialize_field_schemas(workspace=None) -> dict[str, list[dict[str, str]]]:
    """Return field metadata per configurable object, adapting Contact labels to workspace."""
    contact_label = (getattr(workspace, 'contact_label', '') or 'Contact').strip() or 'Contact'
    result: dict[str, list[dict[str, str]]] = {}
    for obj_key, schemas in OBJECT_FIELD_SCHEMAS.items():
        result[obj_key] = [
            {
                'key': schema.key,
                'label': contact_label if schema.uses_contact_label else schema.label,
            }
            for schema in schemas
        ]
    for tbl in _get_workspace_custom_tables_for_roles(workspace):
        result[tbl.object_key] = [
            {
                'key': field.key,
                'label': field.label,
            }
            for field in tbl.fields.all()
        ]
    return result


OWNER_ROLE_DEFAULTS = {
    'name': 'Owner',
    'description': (
        'Permanent workspace creator role. Cannot be deactivated or removed, '
        'and exclusively manages the seat plan and SMS wallet.'
    ),
    'can_manage_seat_plan': True,
    'can_manage_sms_wallet': True,
    'allow_import': True,
    'allow_export': True,
    'automations': True,
    'scripts': True,
    'users_and_roles': True,
    'theme_and_layouts': True,
    'unattended_agent': True,
    'object_rights': build_default_object_rights(is_owner=True),
    'field_rights': build_default_field_rights(),
}

STAFF_ROLE_DEFAULTS = {
    'name': 'Staff',
    'description': (
        'Default team member role. Stored as the template for cloning custom '
        'roles and fine-grained field permissions.'
    ),
    'can_manage_seat_plan': False,
    'can_manage_sms_wallet': False,
    'allow_import': False,
    'allow_export': False,
    'automations': False,
    'scripts': False,
    'users_and_roles': False,
    'theme_and_layouts': False,
    'unattended_agent': False,
    'object_rights': build_default_object_rights(is_owner=False),
    'field_rights': build_default_field_rights(),
}


def ensure_workspace_default_roles(workspace) -> tuple[Role, Role]:
    """Ensure a workspace has its permanent Owner role and default Staff role."""
    owner_role, _ = Role.objects.get_or_create(
        workspace=workspace,
        is_owner=True,
        defaults={
            **OWNER_ROLE_DEFAULTS,
            'is_default_staff': False,
        },
    )
    owner_update_fields = []
    if not owner_role.object_rights:
        owner_role.object_rights = build_default_object_rights(is_owner=True)
        owner_update_fields.append('object_rights')
    if not owner_role.field_rights:
        owner_role.field_rights = build_default_field_rights()
        owner_update_fields.append('field_rights')
    if owner_update_fields:
        owner_role.save(update_fields=[*owner_update_fields, 'updated_at'])

    staff_role, _ = Role.objects.get_or_create(
        workspace=workspace,
        is_default_staff=True,
        defaults={
            **STAFF_ROLE_DEFAULTS,
            'is_owner': False,
        },
    )
    staff_update_fields = []
    if not staff_role.object_rights:
        staff_role.object_rights = build_default_object_rights(is_owner=False)
        staff_update_fields.append('object_rights')
    if not staff_role.field_rights:
        staff_role.field_rights = build_default_field_rights()
        staff_update_fields.append('field_rights')
    if staff_update_fields:
        staff_role.save(update_fields=[*staff_update_fields, 'updated_at'])

    staff_qs = workspace.users.filter(role__isnull=True)
    updated_users = 0
    if workspace.created_by_id is not None:
        updated_users += workspace.users.filter(
            id=workspace.created_by_id,
            role__isnull=True,
        ).update(role=owner_role)
        staff_qs = staff_qs.exclude(id=workspace.created_by_id)
    updated_users += staff_qs.update(role=staff_role)
    if updated_users:
        invalidate_workspace_cache(workspace.id, domains=(DOMAIN_MEMBERS, DOMAIN_ROLES))
    return owner_role, staff_role


def seed_business_type_starter_roles(
    workspace,
    business_type,
    *,
    actor_user=None,
) -> list[Role]:
    """Create the business type's 4 editable, deletable starter roles on initial workspace creation."""
    if workspace is None or business_type is None:
        return []

    ensure_workspace_default_roles(workspace)
    starter_specs = getattr(business_type, 'starter_roles', ()) or ()
    created_roles: list[Role] = []

    for spec in starter_specs:
        if Role.objects.filter(workspace=workspace, name__iexact=spec.name).exists():
            continue

        obj_rights = build_default_object_rights(is_owner=False)
        for obj_key, perms in spec.restricted_objects:
            if obj_key in obj_rights and len(perms) == 4:
                obj_rights[obj_key] = {
                    'create': bool(perms[0]),
                    'read': bool(perms[1]),
                    'update': bool(perms[2]),
                    'delete': bool(perms[3]),
                }

        field_rights = build_default_field_rights()
        for obj_key, field_key, level in spec.field_rights:
            if (
                obj_key in field_rights
                and field_key in field_rights[obj_key]
                and level in FIELD_RIGHT_LEVELS
            ):
                field_rights[obj_key][field_key] = level

        switches_set = set(spec.switches)
        role = Role.objects.create(
            workspace=workspace,
            name=spec.name,
            description=spec.description,
            is_owner=False,
            is_default_staff=False,
            can_manage_seat_plan=False,
            can_manage_sms_wallet=False,
            allow_import='allow_import' in switches_set,
            allow_export='allow_export' in switches_set,
            automations='automations' in switches_set,
            scripts='scripts' in switches_set,
            users_and_roles='users_and_roles' in switches_set,
            theme_and_layouts='theme_and_layouts' in switches_set,
            unattended_agent='unattended_agent' in switches_set,
            object_rights=obj_rights,
            field_rights=field_rights,
        )
        record_audit_event(
            workspace=workspace,
            object_type='role',
            object_id=role.id,
            record_label=role.name,
            action=AuditLog.ACTION_CREATE,
            field_name='role',
            previous_value=None,
            new_value=role.name,
            actor_kind=AuditLog.ACTOR_KIND_SCRIPT if actor_user is None else AuditLog.ACTOR_KIND_PERSON,
            actor_user=actor_user,
            actor_label='' if actor_user is not None else 'Workspace setup',
        )
        created_roles.append(role)

    if created_roles:
        invalidate_workspace_cache(workspace.id, domains=(DOMAIN_ROLES,))
    return created_roles


def clone_role_from_source(
    workspace,
    *,
    name: str,
    description: str = '',
    source_role: Role | None = None,
) -> Role:
    """Clone Staff (or a specified non-Owner role), copying object rights, field rights, and switches."""
    _owner_role, staff_role = ensure_workspace_default_roles(workspace)
    template = source_role if source_role is not None else staff_role
    if template.is_owner or template.workspace_id != workspace.id:
        raise ValueError('Roles can only be cloned from a non-Owner role in this workspace.')

    return Role.objects.create(
        workspace=workspace,
        name=name,
        description=description if description else f'Cloned from {template.name}.',
        is_owner=False,
        is_default_staff=False,
        can_manage_seat_plan=False,
        can_manage_sms_wallet=False,
        allow_import=bool(template.allow_import),
        allow_export=bool(template.allow_export),
        automations=bool(template.automations),
        scripts=bool(template.scripts),
        users_and_roles=bool(template.users_and_roles),
        theme_and_layouts=bool(template.theme_and_layouts),
        unattended_agent=bool(template.unattended_agent),
        object_rights=deepcopy(normalize_role_object_rights(template)),
        field_rights=deepcopy(normalize_role_field_rights(template)),
    )


def _is_verified_active_workspace_member(user, workspace) -> bool:
    """Return True when user is an authenticated, active, email-verified member of workspace."""
    return bool(
        user
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
        and getattr(user, 'email_verified', False)
        and workspace is not None
        and getattr(user, 'workspace_id', None) == workspace.id
    )


def is_workspace_owner(user, workspace) -> bool:
    """Return True when user is the permanent Owner of the given workspace."""
    if not user or workspace is None:
        return False
    if workspace.created_by_id is not None and workspace.created_by_id == user.id:
        return True
    role = getattr(user, 'role', None)
    return bool(
        role is not None
        and role.workspace_id == workspace.id
        and role.is_owner
    )


def resolve_effective_user_role(user, workspace) -> Role | None:
    """Resolve the active Role for user in workspace, falling back to default Staff when unset."""
    if not user or workspace is None:
        return None
    role = getattr(user, 'role', None)
    if role is not None and role.workspace_id == workspace.id:
        return role
    owner_role, staff_role = ensure_workspace_default_roles(workspace)
    if is_workspace_owner(user, workspace):
        return owner_role
    return staff_role


def user_has_object_right(user, workspace, object_key: str, action: str) -> bool:
    """Check whether the user's role grants create/read/update/delete on object_key."""
    if not _is_verified_active_workspace_member(user, workspace):
        return False
    if action not in CRUD_ACTIONS:
        return False
    is_known_object = (
        object_key in OBJECTS_BY_KEY
        or object_key == CUSTOM_TABLE_OBJECT_KEY
        or CustomTable.objects.filter(workspace=workspace, object_key=object_key).exists()
    )
    if not is_known_object:
        return False
    if is_workspace_owner(user, workspace):
        return True

    role = resolve_effective_user_role(user, workspace)
    rights = normalize_role_object_rights(role, workspace=workspace)
    return bool(rights.get(object_key, {}).get(action, False))


def user_has_role_switch(user, workspace, switch_key: str) -> bool:
    """Check whether the user's effective role enables the requested capability switch."""
    if not _is_verified_active_workspace_member(user, workspace):
        return False
    model_field = ROLE_SWITCH_MODEL_FIELDS.get(switch_key)
    if not model_field:
        return False
    if is_workspace_owner(user, workspace):
        return True
    role = resolve_effective_user_role(user, workspace)
    if role is None:
        return False
    return bool(getattr(role, model_field, False))


def get_user_field_rights(user, workspace, object_key: str) -> dict[str, str]:
    """Return {field_key: hidden|read_only|editable} for user on object_key."""
    if object_key in OBJECT_FIELD_SCHEMAS:
        if is_workspace_owner(user, workspace):
            return {
                schema.key: FIELD_RIGHT_EDITABLE
                for schema in OBJECT_FIELD_SCHEMAS[object_key]
            }
        role = resolve_effective_user_role(user, workspace)
        return normalize_role_field_rights(role, workspace=workspace).get(object_key, {})

    custom_table = (
        CustomTable.objects.filter(workspace=workspace, object_key=object_key)
        .prefetch_related('fields')
        .first()
    )
    if custom_table is None:
        return {}
    if is_workspace_owner(user, workspace):
        return {field.key: FIELD_RIGHT_EDITABLE for field in custom_table.fields.all()}
    role = resolve_effective_user_role(user, workspace)
    return normalize_role_field_rights(role, workspace=workspace).get(object_key, {})


def get_field_right(user, workspace, object_key: str, field_name: str) -> str:
    """Return hidden, read_only, or editable for a single field on object_key."""
    rights = get_user_field_rights(user, workspace, object_key)
    return rights.get(field_name, FIELD_RIGHT_EDITABLE)


def user_can_manage_users_and_roles(user, workspace) -> bool:
    """Allow verified active Owner or a role holding the users_and_roles switch."""
    if not _is_verified_active_workspace_member(user, workspace):
        return False
    if is_workspace_owner(user, workspace):
        return True
    role = getattr(user, 'role', None)
    return bool(
        role is not None
        and role.workspace_id == workspace.id
        and role.users_and_roles
    )


def user_can_manage_workspace_catalog(user, workspace) -> bool:
    """Allow verified active Owner or a role with users_and_roles or theme_and_layouts."""
    if not _is_verified_active_workspace_member(user, workspace):
        return False
    if is_workspace_owner(user, workspace):
        return True
    role = getattr(user, 'role', None)
    return bool(
        role is not None
        and role.workspace_id == workspace.id
        and (role.users_and_roles or role.theme_and_layouts)
    )


def user_can_manage_sales_settings(user, workspace) -> bool:
    """Allow verified active Owner or roles with users_and_roles or theme_and_layouts."""
    return user_can_manage_workspace_catalog(user, workspace)


def compute_user_permissions_version(user, workspace) -> str:
    """Compute a lightweight version token that changes immediately on role or permission edits."""
    if not user or workspace is None:
        return ''
    from .seat_billing_service import is_workspace_unpaid

    is_owner = is_workspace_owner(user, workspace)
    role = getattr(user, 'role', None)
    role_id = role.id if role is not None else 0
    role_updated_us = (
        int(role.updated_at.timestamp() * 1_000_000)
        if role is not None and role.updated_at is not None
        else 0
    )
    session_ver = getattr(user, 'session_version', 1)
    is_unpaid = int(is_workspace_unpaid(workspace))
    return f'o{int(is_owner)}:r{role_id}:u{role_updated_us}:s{session_ver}:b{is_unpaid}'


def build_record_visibility_q(user, workspace, *, prefix: str = '') -> Q:
    """Return a Django Q filter matching CRM records visible to user inside workspace."""
    if is_workspace_owner(user, workspace):
        return Q()

    role = resolve_effective_user_role(user, workspace)
    role_id = role.id if role is not None else None

    vis_key = f'{prefix}visibility'
    owner_key = f'{prefix}owner_id'
    shared_role_key = f'{prefix}shared_role_id'

    visibility_q = Q(**{vis_key: 'workspace'}) | Q(**{owner_key: user.id})
    if role_id is not None:
        visibility_q |= Q(**{vis_key: 'role', shared_role_key: role_id})
    return visibility_q


def user_can_see_record(user, workspace, record) -> bool:
    """Check whether user can view a single CRM record according to its visibility."""
    if record is None or workspace is None or record.workspace_id != workspace.id:
        return False
    if is_workspace_owner(user, workspace):
        return True
    if record.visibility == 'workspace':
        return True
    if record.owner_id == user.id:
        return True
    if record.visibility == 'role' and record.shared_role_id is not None:
        role = resolve_effective_user_role(user, workspace)
        return role is not None and role.id == record.shared_role_id
    return False


def user_can_manage_record_sharing(user, workspace, record) -> bool:
    """Allow record owner, workspace Owner, or users_and_roles managers to change sharing."""
    if record is None or workspace is None or record.workspace_id != workspace.id:
        return False
    if is_workspace_owner(user, workspace):
        return True
    if record.owner_id == user.id:
        return True
    return user_can_manage_users_and_roles(user, workspace)


def count_shared_records_by_role_id(workspace) -> dict[int, int]:
    """Count CRM records currently shared with each role (visibility='role') in workspace."""
    counts: dict[int, int] = {}
    for _object_key, model_cls in _SHARED_RECORD_MODELS:
        rows = (
            model_cls.objects.filter(
                workspace=workspace,
                visibility='role',
                shared_role_id__isnull=False,
            )
            .values('shared_role_id')
            .annotate(cnt=Count('id'))
        )
        for row in rows:
            role_id = row['shared_role_id']
            counts[role_id] = counts.get(role_id, 0) + int(row['cnt'])
    custom_rows = (
        CustomRecord.objects.filter(
            workspace=workspace,
            visibility='role',
            shared_role_id__isnull=False,
        )
        .values('shared_role_id')
        .annotate(cnt=Count('id'))
    )
    for row in custom_rows:
        role_id = row['shared_role_id']
        counts[role_id] = counts.get(role_id, 0) + int(row['cnt'])
    return counts


def fallback_role_shared_records_to_owner(workspace, role: Role, *, acting_user) -> int:
    """Switch all CRM records shared with role to 'owner' visibility and audit each change."""
    updated_count = 0
    for object_key, model_cls in _SHARED_RECORD_MODELS:
        records = list(
            model_cls.objects.select_for_update()
            .filter(workspace=workspace, shared_role=role)
        )
        for record in records:
            prev_vis = f'{record.visibility}:{role.name}' if record.visibility == 'role' else record.visibility
            record.visibility = 'owner'
            record.shared_role = None
            record.save(update_fields=['visibility', 'shared_role', 'updated_at'])
            updated_count += 1
            label = (
                getattr(record, 'name', None)
                or getattr(record, 'title', None)
                or getattr(record, 'reason', None)
                or getattr(record, 'summary', '')[:60]
            )
            record_audit_event(
                workspace=workspace,
                object_type=object_key,
                object_id=record.id,
                record_label=label or f'{object_key}#{record.id}',
                action=AuditLog.ACTION_UPDATE,
                field_name='visibility',
                previous_value=prev_vis,
                new_value='owner',
                actor_kind=AuditLog.ACTOR_KIND_PERSON,
                actor_user=acting_user,
                record=record,
            )
    custom_records = list(
        CustomRecord.objects.select_for_update()
        .select_related('table')
        .filter(workspace=workspace, shared_role=role)
    )
    for record in custom_records:
        prev_vis = f'{record.visibility}:{role.name}' if record.visibility == 'role' else record.visibility
        record.visibility = 'owner'
        record.shared_role = None
        record.save(update_fields=['visibility', 'shared_role', 'updated_at'])
        updated_count += 1
        obj_key = record.table.object_key if record.table_id else 'custom_record'
        record_audit_event(
            workspace=workspace,
            object_type=obj_key,
            object_id=record.id,
            record_label=record.primary_label or f'{obj_key}#{record.id}',
            action=AuditLog.ACTION_UPDATE,
            field_name='visibility',
            previous_value=prev_vis,
            new_value='owner',
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=acting_user,
            record=record,
        )
    return updated_count


def count_active_seats(workspace) -> int:
    """Count active verified workspace members who can sign in as paid seats (cached per workspace)."""
    if workspace is None or not getattr(workspace, 'id', None):
        return 0
    bundle = get_or_set_workspace_cache_bundle(
        workspace.id,
        domains=(DOMAIN_MEMBERS,),
        key_suffix='active_seats',
        scope='active_seats',
        loader=lambda: workspace.users.filter(is_active=True, email_verified=True).count(),
    )
    return int(bundle['payload'])
