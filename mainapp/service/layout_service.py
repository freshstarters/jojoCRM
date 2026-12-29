"""Dashboard and record page layout builder services (S5.3)."""

from __future__ import annotations

import re

from django.db import transaction

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    AuditLog,
    CustomField,
    CustomTable,
    DashboardLayout,
    RecordLayout,
    WorkspaceTable,
)
from .audit_service import record_audit_event
from .cache_service import DOMAIN_CATALOG, invalidate_workspace_cache
from .catalog_service import ensure_workspace_catalog
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    get_user_field_rights,
    is_workspace_owner,
    user_has_object_right,
)

VALID_WIDGET_TYPES = ('number', 'chart', 'list')
VALID_WIDGET_SPANS = ('sm', 'md', 'lg')

_HTML_TAG_RE = re.compile(r'<[^>]+>')

WIDGET_CATALOG: list[dict] = [
    {
        'preset': 'kpi_primary',
        'type': 'number',
        'title': 'Primary Pipeline KPI',
        'description': 'Open deals, visits, appointments, or contacts summary card.',
        'default_span': 'sm',
        'requires': [],
    },
    {
        'preset': 'kpi_secondary',
        'type': 'number',
        'title': 'Active Queue KPI',
        'description': 'Open tasks, active leads, or open jobs summary card.',
        'default_span': 'sm',
        'requires': [],
    },
    {
        'preset': 'kpi_tertiary',
        'type': 'number',
        'title': 'Service & Support KPI',
        'description': 'Open tickets, active policies, or active contracts summary card.',
        'default_span': 'sm',
        'requires': [],
    },
    {
        'preset': 'kpi_quaternary',
        'type': 'number',
        'title': 'Receivables & Directory KPI',
        'description': 'Open receivables or total contacts summary card.',
        'default_span': 'sm',
        'requires': [],
    },
    {
        'preset': 'pipeline_funnel',
        'type': 'chart',
        'title': 'Pipeline & Win/Loss Analytics',
        'description': 'Stage conversion funnel, cycle velocity, and win/loss breakdown.',
        'default_span': 'lg',
        'requires': ['deal'],
    },
    {
        'preset': 'revenue_velocity',
        'type': 'chart',
        'title': 'Activity & Revenue Velocity',
        'description': 'Time-bucketed deal value and activity momentum chart.',
        'default_span': 'md',
        'requires': [],
    },
    {
        'preset': 'action_items',
        'type': 'list',
        'title': 'Action Items',
        'description': 'Open and overdue tasks with quick completion toggle.',
        'default_span': 'md',
        'requires': ['activity'],
    },
    {
        'preset': 'activity_mix',
        'type': 'chart',
        'title': 'Activity Mix',
        'description': 'Breakdown of tasks, calls, meetings, and notes.',
        'default_span': 'md',
        'requires': ['activity'],
    },
    {
        'preset': 'active_deals',
        'type': 'list',
        'title': 'Active Deals',
        'description': 'Recently updated deals in your accessible pipeline.',
        'default_span': 'md',
        'requires': ['deal'],
    },
    {
        'preset': 'ghana_hubs',
        'type': 'chart',
        'title': 'Ghana Regional Hubs',
        'description': 'Record distribution across Ghanaian cities and regions.',
        'default_span': 'md',
        'requires': [],
    },
    {
        'preset': 'active_tickets',
        'type': 'list',
        'title': 'Support SLA Queue',
        'description': 'Open support tickets prioritized by recent activity.',
        'default_span': 'md',
        'requires': ['ticket'],
    },
    {
        'preset': 'low_stock_reorder',
        'type': 'list',
        'title': 'Low-Stock Reorder',
        'description': 'Inventory items at or below reorder threshold.',
        'default_span': 'md',
        'requires': ['product'],
    },
    {
        'preset': 'receivables_summary',
        'type': 'number',
        'title': 'Receivables Overview',
        'description': 'Billed, collected, outstanding, and overdue invoice metrics.',
        'default_span': 'md',
        'requires': ['invoice'],
    },
    {
        'preset': 'recent_records',
        'type': 'list',
        'title': 'Recent Records',
        'description': 'Latest updated records across your accessible modules.',
        'default_span': 'md',
        'requires': [],
    },
]

WIDGET_CATALOG_BY_PRESET: dict[str, dict] = {
    item['preset']: item for item in WIDGET_CATALOG
}


# Default record page sections and fields for all built-in CRM objects.
BUILTIN_RECORD_SECTIONS: dict[str, list[dict]] = {
    'account': [
        {
            'id': 'overview',
            'title': 'Company Overview',
            'fields': [
                {'key': 'name', 'label': 'Company Name'},
                {'key': 'city', 'label': 'City'},
                {'key': 'phone', 'label': 'Phone'},
                {'key': 'email', 'label': 'Email'},
            ],
        },
        {
            'id': 'notes',
            'title': 'Notes & Context',
            'fields': [
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'contact': [
        {
            'id': 'identity',
            'title': 'Contact Details',
            'fields': [
                {'key': 'full_name', 'label': 'Full Name'},
                {'key': 'title', 'label': 'Job Title'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'email', 'label': 'Email'},
                {'key': 'phone', 'label': 'Phone'},
            ],
        },
        {
            'id': 'notes',
            'title': 'Notes & Context',
            'fields': [
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'lead': [
        {
            'id': 'qualification',
            'title': 'Lead Qualification',
            'fields': [
                {'key': 'full_name', 'label': 'Full Name'},
                {'key': 'company', 'label': 'Company'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'source', 'label': 'Source'},
                {'key': 'assignee', 'label': 'Assignee'},
            ],
        },
        {
            'id': 'reach',
            'title': 'Contact Channels',
            'fields': [
                {'key': 'email', 'label': 'Email'},
                {'key': 'phone', 'label': 'Phone'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'deal': [
        {
            'id': 'pipeline',
            'title': 'Pipeline & Commercials',
            'fields': [
                {'key': 'title', 'label': 'Deal Title'},
                {'key': 'amount', 'label': 'Amount (GHS)'},
                {'key': 'pipeline', 'label': 'Pipeline'},
                {'key': 'stage', 'label': 'Stage'},
                {'key': 'win_probability', 'label': 'Win Probability'},
                {'key': 'target_close_date', 'label': 'Target Close Date'},
                {'key': 'close_reason', 'label': 'Close Reason'},
            ],
        },
        {
            'id': 'relationships',
            'title': 'Relationships & Ownership',
            'fields': [
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'assignee', 'label': 'Assignee'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'job': [
        {
            'id': 'execution',
            'title': 'Job Details',
            'fields': [
                {'key': 'title', 'label': 'Job Title'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'due_at', 'label': 'Due Date'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'assignee', 'label': 'Assignee'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'appointment': [
        {
            'id': 'schedule',
            'title': 'Schedule Details',
            'fields': [
                {'key': 'title', 'label': 'Title'},
                {'key': 'scheduled_at', 'label': 'Scheduled At'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'location', 'label': 'Location'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'assignee', 'label': 'Assignee'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'visit': [
        {
            'id': 'encounter',
            'title': 'Visit Summary',
            'fields': [
                {'key': 'contact', 'label': 'Patient / Contact'},
                {'key': 'date', 'label': 'Visit Date'},
                {'key': 'reason', 'label': 'Reason'},
                {'key': 'follow_up', 'label': 'Follow-up'},
                {'key': 'assignee', 'label': 'Clinician / Assignee'},
                {'key': 'notes', 'label': 'Clinical / Visit Notes'},
            ],
        },
    ],
    'ticket': [
        {
            'id': 'triage',
            'title': 'Ticket Triage',
            'fields': [
                {'key': 'subject', 'label': 'Subject'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'priority', 'label': 'Priority'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'assignee', 'label': 'Assignee'},
                {'key': 'description', 'label': 'Description'},
            ],
        },
    ],
    'activity': [
        {
            'id': 'details',
            'title': 'Activity Details',
            'fields': [
                {'key': 'activity_type', 'label': 'Activity Type'},
                {'key': 'summary', 'label': 'Summary'},
                {'key': 'due_at', 'label': 'Due At'},
                {'key': 'is_completed', 'label': 'Completed'},
                {'key': 'assignee', 'label': 'Assignee'},
            ],
        },
    ],
    'product': [
        {
            'id': 'catalog',
            'title': 'Product Catalog',
            'fields': [
                {'key': 'name', 'label': 'Product Name'},
                {'key': 'sku', 'label': 'SKU'},
                {'key': 'unit_price', 'label': 'Unit Price (GHS)'},
                {'key': 'is_active', 'label': 'Active'},
                {'key': 'description', 'label': 'Description'},
            ],
        },
    ],
    'invoice': [
        {
            'id': 'billing',
            'title': 'Invoice Summary',
            'fields': [
                {'key': 'invoice_number', 'label': 'Invoice Number'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'due_date', 'label': 'Due Date'},
                {'key': 'total_amount', 'label': 'Total Amount'},
                {'key': 'amount_paid', 'label': 'Amount Paid'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'payment': [
        {
            'id': 'receipt',
            'title': 'Payment Details',
            'fields': [
                {'key': 'amount', 'label': 'Amount'},
                {'key': 'method', 'label': 'Method'},
                {'key': 'reference', 'label': 'Reference'},
                {'key': 'received_at', 'label': 'Received At'},
                {'key': 'invoice', 'label': 'Invoice'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'customer_subscription': [
        {
            'id': 'subscription',
            'title': 'Subscription Terms',
            'fields': [
                {'key': 'name', 'label': 'Plan / Name'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'amount', 'label': 'Amount'},
                {'key': 'billing_cycle', 'label': 'Billing Cycle'},
                {'key': 'next_billing_date', 'label': 'Next Billing Date'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
            ],
        },
    ],
    'contract': [
        {
            'id': 'agreement',
            'title': 'Contract Terms',
            'fields': [
                {'key': 'title', 'label': 'Title'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'value', 'label': 'Contract Value'},
                {'key': 'start_date', 'label': 'Start Date'},
                {'key': 'end_date', 'label': 'End Date'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'policy': [
        {
            'id': 'coverage',
            'title': 'Policy Coverage',
            'fields': [
                {'key': 'policy_number', 'label': 'Policy Number'},
                {'key': 'title', 'label': 'Policy Title'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'premium', 'label': 'Premium'},
                {'key': 'billing_frequency', 'label': 'Billing Frequency'},
                {'key': 'effective_date', 'label': 'Effective Date'},
                {'key': 'expiry_date', 'label': 'Expiry Date'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
            ],
        },
    ],
    'campaign': [
        {
            'id': 'campaign',
            'title': 'Campaign Details',
            'fields': [
                {'key': 'name', 'label': 'Campaign Name'},
                {'key': 'channel', 'label': 'Channel'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'budget', 'label': 'Budget'},
                {'key': 'start_date', 'label': 'Start Date'},
                {'key': 'end_date', 'label': 'End Date'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'supplier': [
        {
            'id': 'profile',
            'title': 'Supplier Profile',
            'fields': [
                {'key': 'name', 'label': 'Supplier Name'},
                {'key': 'contact_name', 'label': 'Contact Person'},
                {'key': 'supplies', 'label': 'Supplies'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'city', 'label': 'City'},
            ],
        },
        {
            'id': 'contact',
            'title': 'Contact & Notes',
            'fields': [
                {'key': 'email', 'label': 'Email'},
                {'key': 'phone', 'label': 'Phone'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'purchase': [
        {
            'id': 'order',
            'title': 'Purchase Order',
            'fields': [
                {'key': 'title', 'label': 'Purchase Title'},
                {'key': 'supplier', 'label': 'Supplier'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'total_amount', 'label': 'Total Amount (GHS)'},
                {'key': 'order_date', 'label': 'Order Date'},
                {'key': 'expected_date', 'label': 'Expected Date'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'shipment': [
        {
            'id': 'logistics',
            'title': 'Shipment Route & Status',
            'fields': [
                {'key': 'reference', 'label': 'Reference'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'origin', 'label': 'Origin'},
                {'key': 'destination', 'label': 'Destination'},
                {'key': 'carrier', 'label': 'Carrier'},
            ],
        },
        {
            'id': 'dates_and_links',
            'title': 'Dates & Links',
            'fields': [
                {'key': 'shipped_at', 'label': 'Shipped Date'},
                {'key': 'expected_date', 'label': 'Expected Date'},
                {'key': 'delivered_at', 'label': 'Delivered Date'},
                {'key': 'invoice', 'label': 'Invoice'},
                {'key': 'purchase', 'label': 'Purchase'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'program': [
        {
            'id': 'details',
            'title': 'Program Details',
            'fields': [
                {'key': 'name', 'label': 'Program Name'},
                {'key': 'code', 'label': 'Code'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'capacity', 'label': 'Capacity'},
                {'key': 'fee', 'label': 'Fee (GHS)'},
                {'key': 'start_date', 'label': 'Start Date'},
                {'key': 'end_date', 'label': 'End Date'},
                {'key': 'description', 'label': 'Description'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'enrollment': [
        {
            'id': 'details',
            'title': 'Enrollment Details',
            'fields': [
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'program', 'label': 'Program'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'start_date', 'label': 'Start Date'},
                {'key': 'end_date', 'label': 'End Date'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'membership': [
        {
            'id': 'details',
            'title': 'Membership Plan',
            'fields': [
                {'key': 'plan_name', 'label': 'Plan Name'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'fee', 'label': 'Fee (GHS)'},
                {'key': 'start_date', 'label': 'Start Date'},
                {'key': 'end_date', 'label': 'End Date'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'booking': [
        {
            'id': 'details',
            'title': 'Booking Details',
            'fields': [
                {'key': 'title', 'label': 'Booking Title'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'resource_name', 'label': 'Resource'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'amount', 'label': 'Amount (GHS)'},
                {'key': 'start_date', 'label': 'Start Date'},
                {'key': 'end_date', 'label': 'End Date'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'vehicle': [
        {
            'id': 'details',
            'title': 'Vehicle Details',
            'fields': [
                {'key': 'name', 'label': 'Vehicle Name'},
                {'key': 'registration_number', 'label': 'Registration Number'},
                {'key': 'vehicle_type', 'label': 'Vehicle Type'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'assignee', 'label': 'Driver / Assignee'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'property': [
        {
            'id': 'details',
            'title': 'Property Details',
            'fields': [
                {'key': 'name', 'label': 'Property Name'},
                {'key': 'address', 'label': 'Address'},
                {'key': 'city', 'label': 'City'},
                {'key': 'property_type', 'label': 'Property Type'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'assignee', 'label': 'Site Manager / Assignee'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
    'asset': [
        {
            'id': 'details',
            'title': 'Asset Details',
            'fields': [
                {'key': 'name', 'label': 'Asset Name'},
                {'key': 'serial_number', 'label': 'Serial Number'},
                {'key': 'category', 'label': 'Category'},
                {'key': 'status', 'label': 'Status'},
                {'key': 'location', 'label': 'Location'},
                {'key': 'purchase_date', 'label': 'Purchase Date'},
                {'key': 'value', 'label': 'Value (GHS)'},
                {'key': 'assignee', 'label': 'Custodian / Assignee'},
                {'key': 'account', 'label': 'Account'},
                {'key': 'contact', 'label': 'Contact'},
                {'key': 'notes', 'label': 'Notes'},
            ],
        },
    ],
}


def user_can_edit_layouts(user, workspace) -> bool:
    """Return True when caller is workspace Owner or holds theme_and_layouts switch."""
    if not user or not getattr(user, 'is_authenticated', False) or workspace is None:
        return False
    if not getattr(user, 'is_active', False) or not getattr(user, 'email_verified', False):
        return False
    if getattr(user, 'workspace_id', None) != workspace.id:
        return False
    if is_workspace_owner(user, workspace):
        return True
    role = getattr(user, 'role', None)
    return bool(
        role is not None
        and role.workspace_id == workspace.id
        and role.theme_and_layouts
    )


def _sanitize_plain_text(value: str, *, field_label: str, max_len: int = 80) -> str:
    text = str(value or '').strip()
    if not text:
        raise CrmDomainError(f'{field_label} cannot be blank.', status_code=400)
    if _HTML_TAG_RE.search(text):
        raise CrmDomainError(f'{field_label} cannot contain HTML markup.', status_code=400)
    if len(text) > max_len:
        raise CrmDomainError(f'{field_label} must be {max_len} characters or fewer.', status_code=400)
    return text


def _get_enabled_table_keys(workspace) -> set[str]:
    ensure_workspace_catalog(workspace)
    return set(
        WorkspaceTable.objects.filter(workspace=workspace, is_enabled=True)
        .values_list('object_key', flat=True)
    )


def _is_widget_allowed_for_workspace(widget: dict, enabled_keys: set[str]) -> bool:
    meta = WIDGET_CATALOG_BY_PRESET.get(widget.get('preset'))
    if not meta:
        return False
    return all(req in enabled_keys for req in meta.get('requires', []))


def _is_widget_allowed_for_user(widget: dict, user, workspace, enabled_keys: set[str]) -> bool:
    meta = WIDGET_CATALOG_BY_PRESET.get(widget.get('preset'))
    if not meta:
        return False
    for req in meta.get('requires', []):
        if req not in enabled_keys:
            return False
        if not user_has_object_right(user, workspace, req, 'read'):
            return False
    return True


def get_default_dashboard_widgets(workspace) -> list[dict]:
    """Generate the baseline workspace dashboard widget list for enabled packs."""
    enabled_keys = _get_enabled_table_keys(workspace)
    widgets: list[dict] = [
        {
            'id': 'w_kpi_primary',
            'type': 'number',
            'preset': 'kpi_primary',
            'title': 'Primary Pipeline',
            'span': 'sm',
        },
        {
            'id': 'w_kpi_secondary',
            'type': 'number',
            'preset': 'kpi_secondary',
            'title': 'Active Queue',
            'span': 'sm',
        },
        {
            'id': 'w_kpi_tertiary',
            'type': 'number',
            'preset': 'kpi_tertiary',
            'title': 'Service & Support',
            'span': 'sm',
        },
        {
            'id': 'w_kpi_quaternary',
            'type': 'number',
            'preset': 'kpi_quaternary',
            'title': 'Receivables & Directory',
            'span': 'sm',
        },
    ]

    if 'deal' in enabled_keys:
        widgets.append({
            'id': 'w_pipeline_funnel',
            'type': 'chart',
            'preset': 'pipeline_funnel',
            'title': 'Pipeline & Win/Loss Analytics',
            'span': 'lg',
        })

    widgets.append({
        'id': 'w_revenue_velocity',
        'type': 'chart',
        'preset': 'revenue_velocity',
        'title': 'Activity & Revenue Velocity',
        'span': 'md',
    })

    if 'activity' in enabled_keys:
        widgets.append({
            'id': 'w_action_items',
            'type': 'list',
            'preset': 'action_items',
            'title': 'Action Items',
            'span': 'md',
        })
        widgets.append({
            'id': 'w_activity_mix',
            'type': 'chart',
            'preset': 'activity_mix',
            'title': 'Activity Mix',
            'span': 'md',
        })

    if 'deal' in enabled_keys:
        widgets.append({
            'id': 'w_active_deals',
            'type': 'list',
            'preset': 'active_deals',
            'title': 'Active Deals',
            'span': 'md',
        })

    if 'product' in enabled_keys:
        widgets.append({
            'id': 'w_low_stock_reorder',
            'type': 'list',
            'preset': 'low_stock_reorder',
            'title': 'Low-Stock Reorder',
            'span': 'md',
        })

    if 'invoice' in enabled_keys:
        widgets.append({
            'id': 'w_receivables_summary',
            'type': 'number',
            'preset': 'receivables_summary',
            'title': 'Receivables Overview',
            'span': 'md',
        })

    widgets.append({
        'id': 'w_ghana_hubs',
        'type': 'chart',
        'preset': 'ghana_hubs',
        'title': 'Ghana Regional Hubs',
        'span': 'md',
    })

    if 'ticket' in enabled_keys:
        widgets.append({
            'id': 'w_active_tickets',
            'type': 'list',
            'preset': 'active_tickets',
            'title': 'Support SLA Queue',
            'span': 'md',
        })

    return widgets


def _validate_dashboard_widgets(raw_widgets, workspace) -> list[dict]:
    if not isinstance(raw_widgets, list) or len(raw_widgets) == 0:
        raise CrmDomainError('widgets must be a non-empty list.', status_code=400)
    if len(raw_widgets) > 30:
        raise CrmDomainError('Dashboard cannot contain more than 30 widgets.', status_code=400)

    enabled_keys = _get_enabled_table_keys(workspace)
    seen_ids: set[str] = set()
    validated: list[dict] = []

    for idx, item in enumerate(raw_widgets):
        if not isinstance(item, dict):
            raise CrmDomainError(f'Widget at index {idx} must be an object.', status_code=400)
        preset = str(item.get('preset') or '').strip()
        meta = WIDGET_CATALOG_BY_PRESET.get(preset)
        if not meta:
            raise CrmDomainError(f'Unknown widget preset: {preset!r}.', status_code=400)
        if not _is_widget_allowed_for_workspace({'preset': preset}, enabled_keys):
            raise CrmDomainError(
                f'Widget preset {preset!r} requires an enabled module that is not active in this workspace.',
                status_code=400,
            )

        widget_id = _sanitize_plain_text(
            item.get('id') or f'w_{preset}_{idx + 1}',
            field_label='Widget ID',
            max_len=64,
        )
        if widget_id in seen_ids:
            raise CrmDomainError(f'Duplicate widget id: {widget_id!r}.', status_code=400)
        seen_ids.add(widget_id)

        w_type = str(item.get('type') or meta['type']).strip()
        if w_type not in VALID_WIDGET_TYPES or w_type != meta['type']:
            raise CrmDomainError(
                f'Invalid widget type {w_type!r} for preset {preset!r}.',
                status_code=400,
            )

        span = str(item.get('span') or meta['default_span']).strip()
        if span not in VALID_WIDGET_SPANS:
            raise CrmDomainError(
                f'Invalid widget span {span!r}. Expected one of {VALID_WIDGET_SPANS}.',
                status_code=400,
            )

        title = _sanitize_plain_text(
            item.get('title') or meta['title'],
            field_label='Widget title',
            max_len=80,
        )

        validated.append({
            'id': widget_id,
            'type': w_type,
            'preset': preset,
            'title': title,
            'span': span,
        })

    return validated


def get_dashboard_layout(workspace, user) -> dict:
    """Return effective dashboard widget layout for user, workspace default, and available catalog."""
    enabled_keys = _get_enabled_table_keys(workspace)
    ws_default_row = DashboardLayout.objects.filter(
        workspace=workspace,
        user__isnull=True,
    ).first()
    user_row = DashboardLayout.objects.filter(
        workspace=workspace,
        user=user,
    ).first()

    raw_default = (
        ws_default_row.widgets
        if (ws_default_row and isinstance(ws_default_row.widgets, list) and ws_default_row.widgets)
        else get_default_dashboard_widgets(workspace)
    )
    filtered_default = [
        w for w in raw_default
        if _is_widget_allowed_for_user(w, user, workspace, enabled_keys)
    ]

    is_customized = bool(user_row and isinstance(user_row.widgets, list) and user_row.widgets)
    raw_effective = user_row.widgets if is_customized else raw_default
    effective_widgets = [
        w for w in raw_effective
        if _is_widget_allowed_for_user(w, user, workspace, enabled_keys)
    ]

    available_catalog = [
        entry for entry in WIDGET_CATALOG
        if _is_widget_allowed_for_user({'preset': entry['preset']}, user, workspace, enabled_keys)
    ]

    return {
        'widgets': effective_widgets,
        'is_customized': is_customized,
        'workspace_default_widgets': filtered_default,
        'has_workspace_default': bool(ws_default_row is not None),
        'can_edit_workspace_default': user_can_edit_layouts(user, workspace),
        'widget_catalog': available_catalog,
    }


def save_user_dashboard_layout(workspace, user, widgets: list[dict]) -> dict:
    """Save the caller's personal dashboard widget layout snapshot."""
    validated = _validate_dashboard_widgets(widgets, workspace)
    DashboardLayout.objects.update_or_create(
        workspace=workspace,
        user=user,
        defaults={
            'widgets': validated,
            'updated_by': user,
        },
    )
    return get_dashboard_layout(workspace, user)


def reset_user_dashboard_layout(workspace, user) -> dict:
    """Delete the caller's personal dashboard override so it falls back to workspace default."""
    DashboardLayout.objects.filter(workspace=workspace, user=user).delete()
    return get_dashboard_layout(workspace, user)


def save_workspace_dashboard_layout(workspace, user, widgets: list[dict]) -> dict:
    """Save the workspace-wide default dashboard layout (requires theme_and_layouts)."""
    if not user_can_edit_layouts(user, workspace):
        raise CrmDomainError(
            'Only the workspace owner or a role with theme-and-layouts access can edit workspace default layouts.',
            status_code=403,
        )
    validated = _validate_dashboard_widgets(widgets, workspace)
    with transaction.atomic():
        obj, created = DashboardLayout.objects.update_or_create(
            workspace=workspace,
            user=None,
            defaults={
                'widgets': validated,
                'updated_by': user,
            },
        )
        record_audit_event(
            workspace=workspace,
            object_type='dashboard_layout',
            object_id=obj.id,
            record_label='Workspace Default Dashboard Layout',
            field_name='widgets',
            previous_value=None if created else 'updated',
            new_value=[w['preset'] for w in validated],
            actor_user=user,
            action=AuditLog.ACTION_CREATE if created else AuditLog.ACTION_UPDATE,
        )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG,))
    return get_dashboard_layout(workspace, user)


def _get_custom_table_record_sections(workspace, slug: str) -> tuple[CustomTable, list[dict]]:
    table = CustomTable.objects.filter(workspace=workspace, slug=slug).first()
    if table is None:
        raise CrmDomainError(f'Custom table {slug!r} was not found.', status_code=404)
    fields = list(
        CustomField.objects.filter(table=table).order_by('position', 'id')
    )
    sections = [
        {
            'id': 'details',
            'title': f'{table.name} Fields',
            'fields': [{'key': f.key, 'label': f.label} for f in fields],
        }
    ]
    return table, sections


def _resolve_object_default_sections(workspace, object_key: str) -> tuple[str, list[dict]]:
    norm_key = str(object_key or '').strip()
    if norm_key.startswith('custom:'):
        slug = norm_key.split(':', 1)[1].strip()
        table, sections = _get_custom_table_record_sections(workspace, slug)
        return f'custom:{table.slug}', sections

    if norm_key not in BUILTIN_RECORD_SECTIONS:
        raise CrmDomainError(f'Unsupported record layout object: {norm_key!r}.', status_code=400)

    contact_label = getattr(workspace, 'contact_label', '') or 'Contact'
    raw_sections = BUILTIN_RECORD_SECTIONS[norm_key]
    resolved: list[dict] = []
    for sec in raw_sections:
        fields = []
        for f in sec['fields']:
            label = f['label']
            if f['key'] == 'contact' and norm_key != 'contact':
                label = contact_label
            fields.append({'key': f['key'], 'label': label})
        resolved.append({
            'id': sec['id'],
            'title': sec['title'],
            'fields': fields,
        })
    return norm_key, resolved


def _ensure_record_layout_read_access(user, workspace, norm_key: str) -> None:
    if norm_key.startswith('custom:'):
        slug = norm_key.split(':', 1)[1]
        if not user_has_object_right(user, workspace, f'custom:{slug}', 'read') and not user_can_edit_layouts(user, workspace):
            raise CrmDomainError('You do not have permission to view this record layout.', status_code=403)
        return
    if not user_has_object_right(user, workspace, norm_key, 'read') and not user_can_edit_layouts(user, workspace):
        raise CrmDomainError('You do not have permission to view this record layout.', status_code=403)


def get_record_layout(workspace, user, object_key: str) -> dict:
    """Return ordered sections and fields for a record page, respecting S2.4 hidden fields."""
    norm_key, default_sections = _resolve_object_default_sections(workspace, object_key)
    _ensure_record_layout_read_access(user, workspace, norm_key)

    default_field_map: dict[str, dict] = {}
    for sec in default_sections:
        for f in sec['fields']:
            default_field_map[f['key']] = f

    saved = RecordLayout.objects.filter(workspace=workspace, object_key=norm_key).first()
    is_customized = bool(saved and isinstance(saved.sections, list) and saved.sections)

    if is_customized:
        merged_sections: list[dict] = []
        seen_fields: set[str] = set()
        for sec in saved.sections:
            sec_fields = []
            for fkey in sec.get('fields', []):
                if fkey in default_field_map and fkey not in seen_fields:
                    seen_fields.add(fkey)
                    sec_fields.append(default_field_map[fkey])
            merged_sections.append({
                'id': sec['id'],
                'title': sec['title'],
                'fields': sec_fields,
            })
        missing = [f for k, f in default_field_map.items() if k not in seen_fields]
        if missing:
            if merged_sections:
                merged_sections[-1]['fields'].extend(missing)
            else:
                merged_sections.append({
                    'id': 'additional',
                    'title': 'Additional Fields',
                    'fields': missing,
                })
        effective_sections = merged_sections
    else:
        effective_sections = default_sections

    # Enforce S2.4 hidden fields for built-in objects
    if not norm_key.startswith('custom:') and not is_workspace_owner(user, workspace):
        field_rights = get_user_field_rights(user, workspace, norm_key)
        filtered_sections: list[dict] = []
        for sec in effective_sections:
            visible_fields = [
                f for f in sec['fields']
                if field_rights.get(f['key']) != FIELD_RIGHT_HIDDEN
            ]
            if visible_fields:
                filtered_sections.append({**sec, 'fields': visible_fields})
        effective_sections = filtered_sections

    return {
        'object_key': norm_key,
        'sections': effective_sections,
        'default_sections': default_sections,
        'is_customized': is_customized,
        'can_edit': user_can_edit_layouts(user, workspace),
        'available_fields': list(default_field_map.values()),
    }


def save_record_layout(workspace, user, object_key: str, raw_sections) -> dict:
    """Save ordered sections and fields for a record page (requires theme_and_layouts)."""
    if not user_can_edit_layouts(user, workspace):
        raise CrmDomainError(
            'Only the workspace owner or a role with theme-and-layouts access can edit record layouts.',
            status_code=403,
        )
    norm_key, default_sections = _resolve_object_default_sections(workspace, object_key)
    allowed_fields = {
        f['key']
        for sec in default_sections
        for f in sec['fields']
    }

    if not isinstance(raw_sections, list) or len(raw_sections) == 0:
        raise CrmDomainError('sections must be a non-empty list.', status_code=400)
    if len(raw_sections) > 20:
        raise CrmDomainError('Record layout cannot contain more than 20 sections.', status_code=400)

    seen_section_ids: set[str] = set()
    seen_fields: set[str] = set()
    validated: list[dict] = []

    for idx, sec in enumerate(raw_sections):
        if not isinstance(sec, dict):
            raise CrmDomainError(f'Section at index {idx} must be an object.', status_code=400)
        sec_id = _sanitize_plain_text(
            sec.get('id') or f'section_{idx + 1}',
            field_label='Section ID',
            max_len=64,
        )
        if sec_id in seen_section_ids:
            raise CrmDomainError(f'Duplicate section id: {sec_id!r}.', status_code=400)
        seen_section_ids.add(sec_id)

        title = _sanitize_plain_text(
            sec.get('title') or f'Section {idx + 1}',
            field_label='Section title',
            max_len=80,
        )
        raw_fields = sec.get('fields')
        if not isinstance(raw_fields, list):
            raise CrmDomainError(f'Section {title!r} fields must be a list.', status_code=400)

        cleaned_fields: list[str] = []
        for f_item in raw_fields:
            fkey = f_item.get('key') if isinstance(f_item, dict) else f_item
            fkey = str(fkey or '').strip()
            if fkey not in allowed_fields:
                raise CrmDomainError(f'Unknown field {fkey!r} for {norm_key}.', status_code=400)
            if fkey in seen_fields:
                raise CrmDomainError(f'Duplicate field {fkey!r} across sections.', status_code=400)
            seen_fields.add(fkey)
            cleaned_fields.append(fkey)

        validated.append({
            'id': sec_id,
            'title': title,
            'fields': cleaned_fields,
        })

    with transaction.atomic():
        obj, created = RecordLayout.objects.update_or_create(
            workspace=workspace,
            object_key=norm_key,
            defaults={
                'sections': validated,
                'updated_by': user,
            },
        )
        record_audit_event(
            workspace=workspace,
            object_type='record_layout',
            object_id=obj.id,
            record_label=f'Record Layout ({norm_key})',
            field_name='sections',
            previous_value=None if created else 'updated',
            new_value=[{'title': s['title'], 'fields': s['fields']} for s in validated],
            actor_user=user,
            action=AuditLog.ACTION_CREATE if created else AuditLog.ACTION_UPDATE,
        )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG,))
    return get_record_layout(workspace, user, norm_key)


def reset_record_layout(workspace, user, object_key: str) -> dict:
    """Reset a record page layout back to system defaults (requires theme_and_layouts)."""
    if not user_can_edit_layouts(user, workspace):
        raise CrmDomainError(
            'Only the workspace owner or a role with theme-and-layouts access can reset record layouts.',
            status_code=403,
        )
    norm_key, _ = _resolve_object_default_sections(workspace, object_key)
    RecordLayout.objects.filter(workspace=workspace, object_key=norm_key).delete()
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG,))
    return get_record_layout(workspace, user, norm_key)
