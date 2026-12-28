"""Idempotent Sprint 5 demo seed extension for CustomTables, Sandbox Scripts, Layouts, and Themes (S5.5)."""

from __future__ import annotations

import struct
import zlib

from django.utils import timezone

from ..models import (
    AuditLog,
    CustomField,
    CustomRecord,
    CustomRecordRelation,
    CustomTable,
    DashboardLayout,
    RecordLayout,
    Role,
    SavedView,
    ScriptAllowedUrl,
    User,
    UserAppearancePreference,
    WorkspaceRecordBase,
    WorkspaceTheme,
)
from .audit_service import record_audit_event
from .demo_seed_service import (
    HEADLINE_QA_PACK_KEYS,
    DemoSeedContext,
    register_demo_seed_extension,
)
from .layout_service import BUILTIN_RECORD_SECTIONS, get_default_dashboard_widgets
from .role_service import normalize_role_object_rights
from .script_sandbox_service import run_record_script_fields
from .theme_service import THEME_PRESETS, build_demo_user_avatar_png

EXTENSION_NAME = 'sprint5_platform_theme'

SAMPLE_PUBLIC_ALLOWLIST_URL = 'https://api.exchangerate.host/'

_PRESET_BY_PACK: dict[str, str] = {
    'general_services': 'default_blue',
    'retail_trading': 'warm_amber',
    'healthcare_wellness': 'emerald_ops',
    'financial_services': 'indigo_studio',
}

_PRESET_ROTATION: tuple[str, ...] = (
    'default_blue',
    'slate_minimal',
    'emerald_ops',
    'indigo_studio',
    'warm_amber',
)


def _hex_to_rgba(hex_color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    cleaned = (hex_color or '#2563EB').lstrip('#')
    if len(cleaned) != 6:
        cleaned = '2563EB'
    return (
        int(cleaned[0:2], 16),
        int(cleaned[2:4], 16),
        int(cleaned[4:6], 16),
        alpha,
    )


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    body = chunk_type + data
    return struct.pack('!I', len(data)) + body + struct.pack('!I', zlib.crc32(body) & 0xFFFFFFFF)


def _build_demo_logo_png(primary_hex: str, accent_hex: str, size: int = 32) -> bytes:
    """Generate a deterministic, lightweight 32x32 RGBA PNG emblem using preset brand colors."""
    primary = _hex_to_rgba(primary_hex)
    accent = _hex_to_rgba(accent_hex)
    white = (255, 255, 255, 255)

    rows = bytearray()
    for y in range(size):
        rows.append(0)  # PNG filter type 0 (None)
        for x in range(size):
            # Inner white monogram bar + diagonal accent corner on a primary-colored badge
            in_border = x < 2 or y < 2 or x >= size - 2 or y >= size - 2
            in_monogram = (8 <= x <= 11 and 7 <= y <= 24) or (11 <= x <= 21 and 21 <= y <= 24)
            in_accent_block = (x >= 18 and y <= 13 and not in_border)
            if in_monogram:
                rgba = white
            elif in_accent_block:
                rgba = accent
            else:
                rgba = primary
            rows.extend(rgba)

    ihdr = struct.pack('!IIBBBBB', size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=9)
    return (
        b'\x89PNG\r\n\x1a\n'
        + _png_chunk(b'IHDR', ihdr)
        + _png_chunk(b'IDAT', idat)
        + _png_chunk(b'IEND', b'')
    )


def _sync_custom_table_role_rights(workspace, table: CustomTable) -> None:
    if table.default_staff_access == CustomTable.ACCESS_NONE:
        seeded_rights = {'create': False, 'read': False, 'update': False, 'delete': False}
    elif table.default_staff_access == CustomTable.ACCESS_READ_ONLY:
        seeded_rights = {'create': False, 'read': True, 'update': False, 'delete': False}
    else:
        seeded_rights = {'create': True, 'read': True, 'update': True, 'delete': False}

    for role in Role.objects.filter(workspace=workspace, is_owner=False):
        merged = normalize_role_object_rights(role, workspace=workspace)
        if table.object_key not in merged:
            merged[table.object_key] = dict(seeded_rights)
            role.object_rights = merged
            role.save(update_fields=['object_rights', 'updated_at'])


def _ensure_custom_table(
    ctx: DemoSeedContext,
    *,
    object_key: str,
    name: str,
    plural_name: str,
    description: str,
    code_prefix: str,
    primary_label: str,
    field_specs: list[dict],
    icon_key: str = 'table',
) -> tuple[CustomTable, list[CustomField], bool]:
    ws = ctx.workspace
    table = (
        CustomTable.objects.filter(workspace=ws, object_key=object_key)
        .prefetch_related('fields')
        .first()
    )
    created = False
    if table is None:
        table = CustomTable.objects.create(
            workspace=ws,
            object_key=object_key,
            name=name,
            plural_name=plural_name,
            description=description,
            code_prefix=code_prefix,
            icon_key=icon_key or 'table',
            show_in_sidebar=True,
            default_staff_access=CustomTable.ACCESS_CRUD,
            created_by=ctx.owner,
        )
        created = True
        CustomField.objects.create(
            workspace=ws,
            table=table,
            key='name',
            label=primary_label,
            field_type=CustomField.TYPE_TEXT,
            is_required=True,
            is_primary=True,
            position=0,
        )
        for pos, fspec in enumerate(field_specs, start=1):
            CustomField.objects.create(
                workspace=ws,
                table=table,
                key=fspec['key'],
                label=fspec['label'],
                field_type=fspec['field_type'],
                is_required=bool(fspec.get('is_required', False)),
                is_primary=False,
                position=pos,
                options=list(fspec.get('options', [])),
                relation_target_object_key=fspec.get('relation_target_object_key', ''),
                relation_on_delete=fspec.get('relation_on_delete', CustomField.ON_DELETE_SET_NULL),
                script_expression=fspec.get('script_expression', ''),
            )
        _sync_custom_table_role_rights(ws, table)
        record_audit_event(
            workspace=ws,
            object_type='custom_table',
            object_id=table.id,
            record_label=table.name,
            action=AuditLog.ACTION_CREATE,
            field_name='custom_table',
            previous_value=None,
            new_value=table.name,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=ctx.owner,
        )
        table = (
            CustomTable.objects.filter(pk=table.pk)
            .prefetch_related('fields')
            .first()
        )
    else:
        if icon_key and icon_key != 'table' and (not table.icon_key or table.icon_key == 'table'):
            table.icon_key = icon_key
            table.save(update_fields=['icon_key', 'updated_at'])
        _sync_custom_table_role_rights(ws, table)

    return table, list(table.fields.all()), created


def _seed_custom_records(
    ctx: DemoSeedContext,
    table: CustomTable,
    fields: list[CustomField],
    rows: list[dict],
) -> tuple[list[CustomRecord], int]:
    ws = ctx.workspace
    share_role = ctx.custom_role or ctx.staff_role
    seeded: list[CustomRecord] = []
    created_count = 0

    for idx, row in enumerate(rows):
        primary_label = str(row['values']['name'])[:255]
        existing = CustomRecord.objects.filter(
            workspace=ws,
            table=table,
            primary_label=primary_label,
        ).first()
        if existing is not None:
            seeded.append(existing)
            continue

        vis = row.get('visibility', WorkspaceRecordBase.VISIBILITY_WORKSPACE)
        owner = ctx.owner if idx % 2 == 0 else ctx.staff
        record = CustomRecord.objects.create(
            workspace=ws,
            table=table,
            values=dict(row['values']),
            primary_label=primary_label,
            owner=owner,
            created_by=ctx.owner,
            visibility=vis,
            shared_role=share_role if vis == WorkspaceRecordBase.VISIBILITY_ROLE else None,
        )
        for field in fields:
            if field.field_type != CustomField.TYPE_RELATION:
                continue
            target_id = record.values.get(field.key)
            if target_id:
                CustomRecordRelation.objects.update_or_create(
                    source_record=record,
                    field=field,
                    defaults={
                        'workspace': ws,
                        'source_table': table,
                        'target_object_type': field.relation_target_object_key,
                        'target_object_id': int(target_id),
                    },
                )
        run_record_script_fields(ws, table, record, fields=fields, user=ctx.owner)
        seeded.append(record)
        created_count += 1

    return seeded, created_count


def _primary_table_spec(ctx: DemoSeedContext) -> dict:
    pack = ctx.business_type.key
    acct_ids = [a.id for a in ctx.accounts]
    contact_ids = [c.id for c in ctx.contacts]

    def _acct(i: int) -> int | None:
        return acct_ids[i % len(acct_ids)] if acct_ids else None

    def _cont(i: int) -> int | None:
        return contact_ids[i % len(contact_ids)] if contact_ids else None

    if pack == 'general_services':
        return {
            'object_key': 'custom_equipment_asset',
            'icon_key': 'wrench',
            'name': 'Equipment Asset',
            'plural_name': 'Equipment Assets',
            'description': 'Tracked client HVAC, generator, and industrial equipment assets.',
            'code_prefix': 'EQP',
            'primary_label': 'Asset Name',
            'saved_view_name': 'Priority Assets',
            'fields': [
                {'key': 'serial_code', 'label': 'Serial Code', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'account', 'label': 'Client Account', 'field_type': CustomField.TYPE_RELATION, 'relation_target_object_key': 'account', 'relation_on_delete': CustomField.ON_DELETE_SET_NULL},
                {'key': 'purchase_value', 'label': 'Purchase Value (GHS)', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'replacement_cost', 'label': 'Replacement Cost (GHS)', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'next_service_date', 'label': 'Next Service Date', 'field_type': CustomField.TYPE_DATE},
                {'key': 'status', 'label': 'Status', 'field_type': CustomField.TYPE_SINGLE_SELECT, 'options': ['Operational', 'Needs Service', 'Decommissioned']},
                {'key': 'critical', 'label': 'Critical Asset', 'field_type': CustomField.TYPE_CHECKBOX},
                {'key': 'service_tier', 'label': 'Service Tier', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'notes', 'label': 'Maintenance Notes', 'field_type': CustomField.TYPE_LONG_TEXT},
                {
                    'key': 'tier_sync_script',
                    'label': 'Auto Tier Script',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'IF(purchase_value >= 50000, SET("service_tier", "Priority SLA"), SET("service_tier", "Standard SLA"))',
                },
                {
                    'key': 'valuation_summary',
                    'label': 'Asset Summary',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'CONCAT(UPPER(IF_EMPTY(serial_code, "NO-SN")), " · GHS ", TEXT(ROUND(MAX_VAL(purchase_value, replacement_cost), 2)), " · ", IF_EMPTY(LOOKUP("account", "city"), "Accra"))',
                },
            ],
            'rows': [
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Airport Annex Chiller #1',
                        'serial_code': 'kora-ch-101',
                        'account': _acct(0),
                        'purchase_value': 84000,
                        'replacement_cost': 96500,
                        'next_service_date': '2026-12-18',
                        'status': 'Operational',
                        'critical': True,
                        'service_tier': '',
                        'notes': 'Primary 120-ton chiller serving Airport Residential offices.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Tema Cold-Room Generator 250kVA',
                        'serial_code': 'tm-gen-204',
                        'account': _acct(3),
                        'purchase_value': 62000,
                        'replacement_cost': 71000,
                        'next_service_date': '2026-12-10',
                        'status': 'Needs Service',
                        'critical': True,
                        'service_tier': '',
                        'notes': 'Scheduled for load-bank test and oil filter change.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_ROLE,
                    'values': {
                        'name': 'Kumasi Mill Switchgear Panel',
                        'serial_code': 'km-sw-088',
                        'account': _acct(1),
                        'purchase_value': 38000,
                        'replacement_cost': 44000,
                        'next_service_date': '2027-01-12',
                        'status': 'Operational',
                        'critical': False,
                        'service_tier': '',
                        'notes': 'Thermal scan scheduled with Kumasi engineering lead.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_OWNER,
                    'values': {
                        'name': 'Takoradi Dockside Compressor',
                        'serial_code': 'tk-cmp-019',
                        'account': _acct(2),
                        'purchase_value': 29500,
                        'replacement_cost': 34000,
                        'next_service_date': '2027-02-04',
                        'status': 'Operational',
                        'critical': False,
                        'service_tier': '',
                        'notes': 'Quarterly harbour inspection passed.',
                    },
                },
            ],
        }

    if pack == 'retail_trading':
        return {
            'object_key': 'custom_supplier_shipment',
            'icon_key': 'truck',
            'name': 'Supplier Shipment',
            'plural_name': 'Supplier Shipments',
            'description': 'Inbound wholesale stock consignments and customs clearance tracking.',
            'code_prefix': 'SHP',
            'primary_label': 'Shipment Reference',
            'saved_view_name': 'Active Port Consignments',
            'fields': [
                {'key': 'waybill_code', 'label': 'Waybill Code', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'account', 'label': 'Retailer Account', 'field_type': CustomField.TYPE_RELATION, 'relation_target_object_key': 'account', 'relation_on_delete': CustomField.ON_DELETE_SET_NULL},
                {'key': 'carton_count', 'label': 'Carton Count', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'landed_value', 'label': 'Landed Value (GHS)', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'eta_date', 'label': 'ETA Date', 'field_type': CustomField.TYPE_DATE},
                {'key': 'status', 'label': 'Clearance Status', 'field_type': CustomField.TYPE_SINGLE_SELECT, 'options': ['In Transit', 'At Tema Port', 'Cleared']},
                {'key': 'cold_chain', 'label': 'Temperature Sensitive', 'field_type': CustomField.TYPE_CHECKBOX},
                {'key': 'priority_band', 'label': 'Dispatch Priority', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'notes', 'label': 'Handling Notes', 'field_type': CustomField.TYPE_LONG_TEXT},
                {
                    'key': 'priority_sync_script',
                    'label': 'Priority Script',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'IF(landed_value >= 40000, SET("priority_band", "Express Dispatch"), SET("priority_band", "Standard Dispatch"))',
                },
                {
                    'key': 'shipment_summary',
                    'label': 'Consignment Summary',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'CONCAT(UPPER(IF_EMPTY(waybill_code, "TBD")), " · ", TEXT(ROUND(carton_count, 0)), " cartons · ", IF_EMPTY(LOOKUP("account", "city"), "Accra"))',
                },
            ],
            'rows': [
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Tema Container #TMA-402',
                        'waybill_code': 'wb-tma-402',
                        'account': _acct(0),
                        'carton_count': 180,
                        'landed_value': 56000,
                        'eta_date': '2026-12-08',
                        'status': 'At Tema Port',
                        'cold_chain': False,
                        'priority_band': '',
                        'notes': 'Dry goods and household appliances ready for Makola allocation.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Kumasi Express Van #KMS-118',
                        'waybill_code': 'wb-kms-118',
                        'account': _acct(1),
                        'carton_count': 95,
                        'landed_value': 42500,
                        'eta_date': '2026-12-05',
                        'status': 'Cleared',
                        'cold_chain': False,
                        'priority_band': '',
                        'notes': 'Cleared for Kejetia Superstores restock.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_ROLE,
                    'values': {
                        'name': 'East Legon Appliance Lot #EL-09',
                        'waybill_code': 'wb-el-009',
                        'account': _acct(2),
                        'carton_count': 42,
                        'landed_value': 24800,
                        'eta_date': '2026-12-14',
                        'status': 'In Transit',
                        'cold_chain': False,
                        'priority_band': '',
                        'notes': 'Small kitchen appliances for showroom display.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_OWNER,
                    'values': {
                        'name': 'Takoradi Coastal Restock #TK-55',
                        'waybill_code': 'wb-tk-055',
                        'account': _acct(3),
                        'carton_count': 64,
                        'landed_value': 31200,
                        'eta_date': '2026-12-19',
                        'status': 'In Transit',
                        'cold_chain': True,
                        'priority_band': '',
                        'notes': 'Chilled beverage consignment for harbour minimarts.',
                    },
                },
            ],
        }

    if pack == 'healthcare_wellness':
        return {
            'object_key': 'custom_wellness_care_plan',
            'icon_key': 'heart',
            'name': 'Wellness Care Plan',
            'plural_name': 'Wellness Care Plans',
            'description': 'Administrative wellness membership and check-in schedules linked to Patients.',
            'code_prefix': 'WCP',
            'primary_label': 'Plan Title',
            'saved_view_name': 'Active Wellness Plans',
            'fields': [
                {'key': 'plan_code', 'label': 'Plan Code', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'patient', 'label': 'Patient', 'field_type': CustomField.TYPE_RELATION, 'relation_target_object_key': 'contact', 'relation_on_delete': CustomField.ON_DELETE_SET_NULL},
                {'key': 'annual_sessions', 'label': 'Annual Check-ins', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'package_fee', 'label': 'Package Fee (GHS)', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'renewal_date', 'label': 'Renewal Date', 'field_type': CustomField.TYPE_DATE},
                {'key': 'status', 'label': 'Plan Status', 'field_type': CustomField.TYPE_SINGLE_SELECT, 'options': ['Active', 'Pending Renewal', 'Paused']},
                {'key': 'corporate_sponsored', 'label': 'Corporate Sponsored', 'field_type': CustomField.TYPE_CHECKBOX},
                {'key': 'plan_tier', 'label': 'Plan Tier', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'notes', 'label': 'Coordination Notes', 'field_type': CustomField.TYPE_LONG_TEXT},
                {
                    'key': 'tier_sync_script',
                    'label': 'Plan Tier Script',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'IF(annual_sessions >= 6, SET("plan_tier", "Comprehensive"), SET("plan_tier", "Essential"))',
                },
                {
                    'key': 'plan_summary',
                    'label': 'Schedule Summary',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'CONCAT(UPPER(IF_EMPTY(plan_code, "WCP")), " · ", IF_EMPTY(LOOKUP("patient", "name"), "Patient"), " · GHS ", TEXT(ROUND(package_fee, 2)))',
                },
            ],
            'rows': [
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Executive Wellness Plan — Mariama Alhassan',
                        'plan_code': 'wcp-101',
                        'patient': _cont(0),
                        'annual_sessions': 8,
                        'package_fee': 4800,
                        'renewal_date': '2027-03-01',
                        'status': 'Active',
                        'corporate_sponsored': True,
                        'plan_tier': '',
                        'notes': 'Ridge Corporate sponsor wellness check-in schedule.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Quarterly Check-in Plan — Yaw Osei-Tutu',
                        'plan_code': 'wcp-102',
                        'patient': _cont(1),
                        'annual_sessions': 6,
                        'package_fee': 3600,
                        'renewal_date': '2027-01-20',
                        'status': 'Active',
                        'corporate_sponsored': True,
                        'plan_tier': '',
                        'notes': 'Scheduled quarterly attendance coordination.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_ROLE,
                    'values': {
                        'name': 'Nutrition & Wellness Plan — Naa Ayeley Laryea',
                        'plan_code': 'wcp-103',
                        'patient': _cont(2),
                        'annual_sessions': 4,
                        'package_fee': 2200,
                        'renewal_date': '2026-12-28',
                        'status': 'Pending Renewal',
                        'corporate_sponsored': False,
                        'plan_tier': '',
                        'notes': 'Front desk to confirm Q1 appointment slots.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_OWNER,
                    'values': {
                        'name': 'Occupational Clearance Plan — Kojo Baffour',
                        'plan_code': 'wcp-104',
                        'patient': _cont(3),
                        'annual_sessions': 2,
                        'package_fee': 1500,
                        'renewal_date': '2027-04-15',
                        'status': 'Active',
                        'corporate_sponsored': True,
                        'plan_tier': '',
                        'notes': 'Tema Port Staff Welfare annual check-in.',
                    },
                },
            ],
        }

    if pack == 'financial_services':
        return {
            'object_key': 'custom_compliance_filing',
            'icon_key': 'shield',
            'name': 'Compliance Filing',
            'plural_name': 'Compliance Filings',
            'description': 'Statutory and advisory compliance filing schedules for client institutions.',
            'code_prefix': 'FIL',
            'primary_label': 'Filing Title',
            'saved_view_name': 'Upcoming Statutory Filings',
            'fields': [
                {'key': 'reference_code', 'label': 'Reference Code', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'account', 'label': 'Client Institution', 'field_type': CustomField.TYPE_RELATION, 'relation_target_object_key': 'account', 'relation_on_delete': CustomField.ON_DELETE_SET_NULL},
                {'key': 'retainer_fee', 'label': 'Advisory Fee (GHS)', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'due_date', 'label': 'Filing Due Date', 'field_type': CustomField.TYPE_DATE},
                {'key': 'status', 'label': 'Filing Status', 'field_type': CustomField.TYPE_SINGLE_SELECT, 'options': ['In Preparation', 'Under Review', 'Submitted']},
                {'key': 'board_signoff', 'label': 'Board Sign-off Required', 'field_type': CustomField.TYPE_CHECKBOX},
                {'key': 'risk_band', 'label': 'Review Band', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'notes', 'label': 'Filing Notes', 'field_type': CustomField.TYPE_LONG_TEXT},
                {
                    'key': 'risk_sync_script',
                    'label': 'Review Band Script',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'IF(board_signoff, SET("risk_band", "Senior Sign-off"), SET("risk_band", "Standard Review"))',
                },
                {
                    'key': 'filing_summary',
                    'label': 'Filing Summary',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'CONCAT(UPPER(IF_EMPTY(reference_code, "FIL")), " · ", IF_EMPTY(LOOKUP("account", "name"), "Client"), " · GHS ", TEXT(ROUND(retainer_fee, 2)))',
                },
            ],
            'rows': [
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Q4 Tier-2 Prudential Return — GoldCoast MFI',
                        'reference_code': 'bog-q4-01',
                        'account': _acct(0),
                        'retainer_fee': 24000,
                        'due_date': '2026-12-20',
                        'status': 'Under Review',
                        'board_signoff': True,
                        'risk_band': '',
                        'notes': 'Final liquidity schedule pending CRO review.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    'values': {
                        'name': 'Annual Credit Union Treasury Audit',
                        'reference_code': 'kcu-tr-02',
                        'account': _acct(1),
                        'retainer_fee': 18500,
                        'due_date': '2027-01-15',
                        'status': 'In Preparation',
                        'board_signoff': True,
                        'risk_band': '',
                        'notes': 'Drafting GHS yield stress-test memo.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_ROLE,
                    'values': {
                        'name': 'Marine Brokerage Endorsement Register',
                        'reference_code': 'hvb-mr-03',
                        'account': _acct(2),
                        'retainer_fee': 12000,
                        'due_date': '2026-12-12',
                        'status': 'Submitted',
                        'board_signoff': False,
                        'risk_band': '',
                        'notes': 'Submitted ahead of Tema port renewal cycle.',
                    },
                },
                {
                    'visibility': WorkspaceRecordBase.VISIBILITY_OWNER,
                    'values': {
                        'name': 'AML Policy Refresh — GoldCoast MFI',
                        'reference_code': 'aml-26-04',
                        'account': _acct(0),
                        'retainer_fee': 9500,
                        'due_date': '2027-02-01',
                        'status': 'In Preparation',
                        'board_signoff': False,
                        'risk_band': '',
                        'notes': 'Annual compliance training attestation.',
                    },
                },
            ],
        }

    # Clean default custom table for the remaining 16 business types
    return {
        'object_key': 'custom_service_deliverable',
        'icon_key': 'briefcase',
        'name': 'Service Deliverable',
        'plural_name': 'Service Deliverables',
        'description': f'Tracked client deliverables and milestones for {ctx.business_type.label}.',
        'code_prefix': 'DLV',
        'primary_label': 'Deliverable Name',
        'saved_view_name': 'Active Deliverables',
        'fields': [
            {'key': 'reference_code', 'label': 'Reference Code', 'field_type': CustomField.TYPE_TEXT},
            {'key': 'account', 'label': 'Account', 'field_type': CustomField.TYPE_RELATION, 'relation_target_object_key': 'account', 'relation_on_delete': CustomField.ON_DELETE_SET_NULL},
            {'key': 'budget_ghs', 'label': 'Budget (GHS)', 'field_type': CustomField.TYPE_NUMBER},
            {'key': 'due_date', 'label': 'Target Date', 'field_type': CustomField.TYPE_DATE},
            {'key': 'status', 'label': 'Status', 'field_type': CustomField.TYPE_SINGLE_SELECT, 'options': ['Planned', 'In Progress', 'Completed']},
            {'key': 'priority_flag', 'label': 'Priority', 'field_type': CustomField.TYPE_CHECKBOX},
            {'key': 'sla_tier', 'label': 'SLA Tier', 'field_type': CustomField.TYPE_TEXT},
            {'key': 'notes', 'label': 'Deliverable Notes', 'field_type': CustomField.TYPE_LONG_TEXT},
            {
                'key': 'sla_sync_script',
                'label': 'SLA Tier Script',
                'field_type': CustomField.TYPE_SCRIPT,
                'script_expression': 'IF(priority_flag, SET("sla_tier", "Priority"), SET("sla_tier", "Standard"))',
            },
            {
                'key': 'deliverable_summary',
                'label': 'Deliverable Summary',
                'field_type': CustomField.TYPE_SCRIPT,
                'script_expression': 'CONCAT(UPPER(IF_EMPTY(reference_code, "DLV")), " · GHS ", TEXT(ROUND(budget_ghs, 2)), " · ", IF_EMPTY(LOOKUP("account", "city"), "Accra"))',
            },
        ],
        'rows': [
            {
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                'values': {
                    'name': f'{ctx.accounts[0].name if ctx.accounts else ctx.workspace.name} — Q2 Onboarding Pack',
                    'reference_code': 'dlv-001',
                    'account': _acct(0),
                    'budget_ghs': 18500,
                    'due_date': '2026-12-16',
                    'status': 'In Progress',
                    'priority_flag': True,
                    'sla_tier': '',
                    'notes': 'Primary quarterly deliverable for client review.',
                },
            },
            {
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                'values': {
                    'name': f'{ctx.accounts[1].name if len(ctx.accounts) > 1 else ctx.workspace.name} — Regional Rollout',
                    'reference_code': 'dlv-002',
                    'account': _acct(1),
                    'budget_ghs': 24000,
                    'due_date': '2027-01-10',
                    'status': 'Planned',
                    'priority_flag': False,
                    'sla_tier': '',
                    'notes': 'Scheduled regional coordination milestone.',
                },
            },
            {
                'visibility': WorkspaceRecordBase.VISIBILITY_OWNER,
                'values': {
                    'name': f'{ctx.accounts[2].name if len(ctx.accounts) > 2 else ctx.workspace.name} — Baseline Sign-off',
                    'reference_code': 'dlv-003',
                    'account': _acct(2),
                    'budget_ghs': 9200,
                    'due_date': '2026-12-04',
                    'status': 'Completed',
                    'priority_flag': False,
                    'sla_tier': '',
                    'notes': 'Signed off and archived.',
                },
            },
        ],
    }


def _seed_custom_tables_and_scripts(ctx: DemoSeedContext) -> dict[str, int]:
    ws = ctx.workspace
    spec = _primary_table_spec(ctx)

    primary_table, primary_fields, tbl_created = _ensure_custom_table(
        ctx,
        object_key=spec['object_key'],
        name=spec['name'],
        plural_name=spec['plural_name'],
        description=spec['description'],
        code_prefix=spec['code_prefix'],
        primary_label=spec['primary_label'],
        field_specs=spec['fields'],
        icon_key=spec.get('icon_key', 'table'),
    )
    primary_records, rec_created = _seed_custom_records(
        ctx, primary_table, primary_fields, spec['rows']
    )
    created_tables = 1 if tbl_created else 0
    created_records = rec_created

    # Workspace-shared SavedView for the primary custom table
    view_cols = [f.key for f in primary_fields[:6]]
    if not SavedView.objects.filter(
        workspace=ws,
        object_key=primary_table.object_key,
        created_by=ctx.owner,
        name=spec['saved_view_name'],
    ).exists():
        SavedView.objects.create(
            workspace=ws,
            created_by=ctx.owner,
            object_key=primary_table.object_key,
            name=spec['saved_view_name'],
            columns=view_cols,
            filters={},
            sort_by='name',
            sort_dir=SavedView.SORT_ASC,
            is_shared=True,
            is_default=True,
        )

    # On general_services, also seed a secondary custom table with a custom-to-custom relation
    if ctx.business_type.key == 'general_services' and primary_records:
        sec_table, sec_fields, sec_tbl_created = _ensure_custom_table(
            ctx,
            object_key='custom_site_inspection',
            name='Site Inspection',
            plural_name='Site Inspections',
            description='Field inspection logs linked to Equipment Assets (custom-to-custom relation).',
            code_prefix='INS',
            primary_label='Inspection Title',
            icon_key='clipboard',
            field_specs=[
                {
                    'key': 'equipment',
                    'label': 'Equipment Asset',
                    'field_type': CustomField.TYPE_RELATION,
                    'relation_target_object_key': primary_table.object_key,
                    'relation_on_delete': CustomField.ON_DELETE_RESTRICT,
                },
                {'key': 'inspection_date', 'label': 'Inspection Date', 'field_type': CustomField.TYPE_DATE},
                {'key': 'score', 'label': 'Readiness Score', 'field_type': CustomField.TYPE_NUMBER},
                {'key': 'passed', 'label': 'Passed Check', 'field_type': CustomField.TYPE_CHECKBOX},
                {'key': 'rating_label', 'label': 'Rating', 'field_type': CustomField.TYPE_TEXT},
                {'key': 'inspector_notes', 'label': 'Inspector Notes', 'field_type': CustomField.TYPE_LONG_TEXT},
                {
                    'key': 'grade_script',
                    'label': 'Auto Grade Script',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'IF(passed, SET("rating_label", "Pass"), SET("rating_label", "Follow-up Required"))',
                },
                {
                    'key': 'asset_summary',
                    'label': 'Inspection Summary',
                    'field_type': CustomField.TYPE_SCRIPT,
                    'script_expression': 'CONCAT(IF_EMPTY(LOOKUP("equipment", "primary_label"), "Asset"), " — Score: ", TEXT(ROUND(score, 0)))',
                },
            ],
        )
        if sec_tbl_created:
            created_tables += 1

        sec_rows = [
            {
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                'values': {
                    'name': 'Airport Annex Q4 Chiller Check',
                    'equipment': primary_records[0].id,
                    'inspection_date': '2026-11-24',
                    'score': 94,
                    'passed': True,
                    'rating_label': '',
                    'inspector_notes': 'Coolant pressure and compressor amperage within target.',
                },
            },
            {
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                'values': {
                    'name': 'Tema Generator Load-Transfer Check',
                    'equipment': primary_records[min(1, len(primary_records) - 1)].id,
                    'inspection_date': '2026-11-28',
                    'score': 72,
                    'passed': False,
                    'rating_label': '',
                    'inspector_notes': 'Minor oil seep observed near filter housing; follow-up scheduled.',
                },
            },
            {
                'visibility': WorkspaceRecordBase.VISIBILITY_ROLE,
                'values': {
                    'name': 'Kumasi Switchgear Thermal Scan',
                    'equipment': primary_records[min(2, len(primary_records) - 1)].id,
                    'inspection_date': '2026-11-29',
                    'score': 91,
                    'passed': True,
                    'rating_label': '',
                    'inspector_notes': 'No hot spots detected across main busbars.',
                },
            },
        ]
        _, sec_rec_created = _seed_custom_records(ctx, sec_table, sec_fields, sec_rows)
        created_records += sec_rec_created

    # Safe public HTTPS allowlist sample entry
    _, allow_created = ScriptAllowedUrl.objects.get_or_create(
        workspace=ws,
        url_prefix=SAMPLE_PUBLIC_ALLOWLIST_URL,
        defaults={
            'description': 'Public exchange-rate endpoint for sandbox HTTP_GET QA (private/loopback URLs remain blocked).',
            'created_by': ctx.owner,
        },
    )

    return {
        'custom_tables': created_tables,
        'custom_records': created_records,
        'script_allowed_urls': 1 if allow_created else 0,
    }


def _seed_layouts(ctx: DemoSeedContext) -> dict[str, int]:
    ws = ctx.workspace
    created_dash = 0
    created_rec = 0

    # 1. Workspace-default DashboardLayout
    if not DashboardLayout.objects.filter(workspace=ws, user__isnull=True).exists():
        DashboardLayout.objects.create(
            workspace=ws,
            user=None,
            widgets=get_default_dashboard_widgets(ws),
            updated_by=ctx.owner,
        )
        created_dash += 1

    # 2. Headline staff personal DashboardLayout override for per-user isolation QA
    if ctx.business_type.key in HEADLINE_QA_PACK_KEYS:
        if not DashboardLayout.objects.filter(workspace=ws, user=ctx.staff).exists():
            default_widgets = get_default_dashboard_widgets(ws)
            if len(default_widgets) >= 2:
                staff_widgets = [default_widgets[1], default_widgets[0], *default_widgets[2:]]
            else:
                staff_widgets = list(default_widgets)
            DashboardLayout.objects.create(
                workspace=ws,
                user=ctx.staff,
                widgets=staff_widgets,
                updated_by=ctx.staff,
            )
            created_dash += 1

    # 3. Baseline RecordLayout configurations using valid BUILTIN_RECORD_SECTIONS field keys
    record_layout_specs: list[tuple[str, list[dict]]] = [
        (
            'account',
            [
                {'id': 'overview', 'title': 'Account Snapshot', 'fields': ['name', 'city', 'phone', 'email']},
                {'id': 'notes', 'title': 'Relationship Context', 'fields': ['notes']},
            ],
        ),
    ]
    if 'deal' in ctx.enabled_tables:
        record_layout_specs.append((
            'deal',
            [
                {
                    'id': 'pipeline',
                    'title': 'Commercials & Stage',
                    'fields': ['title', 'amount', 'pipeline', 'stage', 'win_probability', 'target_close_date', 'close_reason'],
                },
                {
                    'id': 'relationships',
                    'title': 'Stakeholders & Notes',
                    'fields': ['account', 'contact', 'assignee', 'notes'],
                },
            ],
        ))
    if ctx.business_type.key == 'healthcare_wellness':
        record_layout_specs.append((
            'contact',
            [
                {'id': 'identity', 'title': 'Patient Profile', 'fields': ['full_name', 'title', 'account', 'phone', 'email']},
                {'id': 'notes', 'title': 'Coordination Notes', 'fields': ['notes']},
            ],
        ))
    if 'visit' in ctx.enabled_tables:
        record_layout_specs.append((
            'visit',
            [
                {
                    'id': 'encounter',
                    'title': 'Visit Summary',
                    'fields': ['contact', 'date', 'reason', 'follow_up', 'assignee', 'notes'],
                },
            ],
        ))

    for obj_key, sections in record_layout_specs:
        if obj_key not in BUILTIN_RECORD_SECTIONS:
            continue
        if not RecordLayout.objects.filter(workspace=ws, object_key=obj_key).exists():
            RecordLayout.objects.create(
                workspace=ws,
                object_key=obj_key,
                sections=sections,
                updated_by=ctx.owner,
            )
            created_rec += 1

    return {
        'dashboard_layouts': created_dash,
        'record_layouts': created_rec,
    }


def _seed_themes(ctx: DemoSeedContext) -> dict[str, int]:
    ws = ctx.workspace
    pack = ctx.business_type.key

    if pack in _PRESET_BY_PACK:
        preset_key = _PRESET_BY_PACK[pack]
    else:
        idx = sum(ord(ch) for ch in pack) % len(_PRESET_ROTATION)
        preset_key = _PRESET_ROTATION[idx]

    preset = THEME_PRESETS[preset_key]
    logo_bytes = _build_demo_logo_png(preset['primary_color'], preset['accent_color'])

    _, theme_created = WorkspaceTheme.objects.get_or_create(
        workspace=ws,
        defaults={
            'preset_key': preset['key'],
            'mode': preset['mode'],
            'accent_preset': preset['accent_preset'],
            'primary_color': preset['primary_color'],
            'accent_color': preset['accent_color'],
            'surface_color': preset['surface_color'],
            'font_key': preset['font_key'],
            'logo_bytes': logo_bytes,
            'logo_mime_type': 'image/png',
            'logo_filename': f'{ws.slug}-logo.png',
            'logo_updated_at': timezone.now(),
            'updated_by': ctx.owner,
        },
    )

    pref_created = False
    if pack in HEADLINE_QA_PACK_KEYS:
        _, pref_created = UserAppearancePreference.objects.get_or_create(
            user=ctx.staff,
            defaults={
                'mode': 'dark',
                'accent_preset': 'emerald' if preset['accent_preset'] != 'emerald' else 'indigo',
                'font_key': 'jakarta',
            },
        )

    avatars_seeded = 0
    now = timezone.now()
    for member in User.objects.filter(workspace=ws):
        if not member.avatar_bytes:
            member.avatar_bytes = build_demo_user_avatar_png(member.email)
            member.avatar_content_type = 'image/png'
            member.avatar_updated_at = now
            member.save(update_fields=['avatar_bytes', 'avatar_content_type', 'avatar_updated_at'])
            avatars_seeded += 1

    return {
        'workspace_themes': 1 if theme_created else 0,
        'user_appearance_preferences': 1 if pref_created else 0,
        'user_avatars': avatars_seeded,
    }


def seed_sprint5_platform_and_theme(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently seed Sprint 5 CustomTables, Sandbox Scripts, Layouts, and WorkspaceThemes."""
    ct_counts = _seed_custom_tables_and_scripts(ctx)
    layout_counts = _seed_layouts(ctx)
    theme_counts = _seed_themes(ctx)
    return {
        **ct_counts,
        **layout_counts,
        **theme_counts,
    }


def register_sprint5_seed_extension() -> None:
    """Register the Sprint 5 demo seed extension."""
    register_demo_seed_extension(EXTENSION_NAME, seed_sprint5_platform_and_theme)
