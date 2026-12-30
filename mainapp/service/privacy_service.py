"""Privacy notice, full workspace ZIP export, and permanent workspace deletion (S8.3).

Design guarantees:
- Hosting locations (`DATABASE_HOSTING_COUNTRY`, `FILE_STORAGE_HOSTING_COUNTRY`) are read
  from configuration and fail closed (503) on privacy notice endpoints when blank.
- Active sub-processors are resolved dynamically from Django settings (including Meta
  WhatsApp Business Cloud API whenever platform WhatsApp configuration is enabled or
  the workspace has an active connection).
- Full workspace export and permanent workspace deletion are strictly Owner-only and
  remain available even when a workspace subscription is unpaid (read-only).
- Workspace export emits a structured ZIP archive containing starter records, child
  commercial/inventory/campaign/tag records, custom table schemas & rows, dashboard &
  record layouts, workspace theme tokens & actual theme logo binary, file metadata,
  configuration/roles/members (zero secrets/hashes), audit logs, and AI history.
- Workspace deletion removes all Cloudflare R2 file attachments FIRST (failing closed
  if R2 is unconfigured or errors when attachments exist; treating 404 as already deleted),
  revokes active sessions, clears `TrialEmailRegistry` workspace links while preserving
  the email entry for S8.1 anti-abuse, deletes the `Workspace` (cascading all rows),
  and purges workspace caches.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import zipfile
from typing import Any

from django.conf import settings
from django.contrib.auth import logout
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.ai_provider import get_ai_provider_metadata
from ..integrations.storage import (
    StorageConfigurationError,
    StorageOperationError,
    delete_object,
    get_r2_config,
)
from ..models import (
    AIAssistRun,
    AIConversation,
    AIConversationMessage,
    Account,
    Activity,
    Appointment,
    Asset,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    Booking,
    Campaign,
    CampaignMember,
    Contact,
    Contract,
    CustomField,
    CustomRecord,
    CustomRecordRelation,
    CustomTable,
    CustomerSubscription,
    DashboardLayout,
    Deal,
    DuplicateSuggestion,
    Enrollment,
    ExternalIdentity,
    FileAttachment,
    InAppNotification,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    Job,
    Lead,
    LineItem,
    MailboxConnection,
    Membership,
    PasskeyCredential,
    Payment,
    Pipeline,
    PipelineStage,
    Policy,
    Product,
    Program,
    Property,
    Purchase,
    RecordLayout,
    RecordTag,
    ReminderDismissal,
    Role,
    SavedView,
    ScriptAllowedUrl,
    SeatBillingPayment,
    Shipment,
    SmsMessage,
    SmsWallet,
    SmsWalletTopUp,
    SmsWalletTransaction,
    StockTransfer,
    Supplier,
    Tag,
    Ticket,
    TicketStatus,
    TrialEmailRegistry,
    UnattendedAgentRun,
    User,
    UserAppearancePreference,
    UserNotificationPreference,
    Vehicle,
    Visit,
    Warehouse,
    WhatsAppConnection,
    Workspace,
    WorkspaceInvite,
    WorkspacePack,
    WorkspaceSeatSubscription,
    WorkspaceTable,
    WorkspaceTheme,
)
from .audit_service import record_audit_event
from .cache_service import ALL_WORKSPACE_DOMAINS, invalidate_workspace_cache
from .role_service import is_workspace_owner
from .session_service import invalidate_user_sessions

EXPORT_FORMAT_VERSION = '1.0'

PRIVACY_HOSTING_UNCONFIGURED_MESSAGE = (
    'Privacy notice hosting locations are not configured. Contact the platform administrator.'
)

# Concrete model field names that must NEVER be exported into workspace archives.
_GLOBAL_EXCLUDED_FIELDS = frozenset(
    {
        'password',
        'token_hash',
        'encrypted_access_token',
        'encrypted_refresh_token',
        'encrypted_app_secret',
        'encrypted_verify_token',
        'public_key',
        'paystack_customer_code',
        'paystack_authorization_code',
        'paystack_subscription_code',
        'paystack_access_code',
        'avatar_bytes',
        'logo_bytes',
    }
)

# Starter core and pack object exports: (object_key, ModelClass)
STARTER_OBJECT_EXPORTS: tuple[tuple[str, Any], ...] = (
    ('account', Account),
    ('contact', Contact),
    ('lead', Lead),
    ('deal', Deal),
    ('activity', Activity),
    ('job', Job),
    ('appointment', Appointment),
    ('visit', Visit),
    ('ticket', Ticket),
    ('campaign', Campaign),
    ('product', Product),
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


def _clean_setting(name: str, default: str = '') -> str:
    val = getattr(settings, name, default)
    return str(val or '').strip()


def _parse_optional_bool(raw: str) -> bool | None:
    norm = (raw or '').strip().lower()
    if norm in ('true', '1', 'yes', 'on'):
        return True
    if norm in ('false', '0', 'no', 'off'):
        return False
    return None


def _detect_mail_provider_name() -> str:
    explicit = _clean_setting('PRIVACY_MAIL_PROVIDER_NAME')
    if explicit:
        return explicit

    backend = _clean_setting('EMAIL_BACKEND').lower()
    host = _clean_setting('SERVER_EMAIL_HOST').lower()
    if 'locmem' in backend:
        return 'Local test mail backend'
    if 'console' in backend:
        return 'Console mail backend'
    if 'gmail.com' in host or 'googlemail.com' in host or 'google.com' in host:
        return 'Google (Gmail SMTP)'
    if 'office365' in host or 'outlook' in host:
        return 'Microsoft 365 (SMTP)'
    if 'sendgrid' in host:
        return 'SendGrid'
    if 'mailgun' in host:
        return 'Mailgun'
    if 'resend' in host:
        return 'Resend'
    if 'amazonaws.com' in host or 'ses' in host:
        return 'Amazon SES'
    if 'postmark' in host:
        return 'Postmark'
    if 'brevo' in host or 'sendinblue' in host:
        return 'Brevo'
    if 'zoho' in host:
        return 'Zoho Mail'
    if host:
        return f'SMTP ({host})'
    return 'Configured transactional email provider'


def is_whatsapp_processor_enabled(*, workspace: Workspace | None = None) -> bool:
    """Determine whether Meta WhatsApp should be disclosed as an active processor."""
    explicit = _parse_optional_bool(_clean_setting('PRIVACY_WHATSAPP_ENABLED'))
    if explicit is not None:
        return explicit

    if _clean_setting('WHATSAPP_APP_SECRET') or _clean_setting('WHATSAPP_WEBHOOK_VERIFY_TOKEN'):
        return True

    if workspace is not None:
        return WhatsAppConnection.objects.filter(
            workspace=workspace,
            status=WhatsAppConnection.STATUS_CONNECTED,
        ).exists()

    return WhatsAppConnection.objects.filter(
        status=WhatsAppConnection.STATUS_CONNECTED,
    ).exists()


def _serialize_model_row(
    obj,
    *,
    exclude: frozenset[str] = frozenset(),
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize concrete model fields cleanly while stripping all sensitive secrets."""
    blocked = _GLOBAL_EXCLUDED_FIELDS | exclude
    row: dict[str, Any] = {}
    for field in obj._meta.concrete_fields:
        if field.name in blocked or field.attname in blocked:
            continue
        key = field.attname if field.is_relation else field.name
        value = getattr(obj, key)
        if isinstance(value, (bytes, bytearray, memoryview)):
            continue
        row[key] = value
    if extra:
        row.update(extra)
    return row


def _dumps_json(payload: Any) -> str:
    return json.dumps(payload, cls=DjangoJSONEncoder, indent=2, ensure_ascii=False)


def _safe_filename(raw_name: str, fallback: str = 'file') -> str:
    base = os.path.basename((raw_name or '').strip())
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', '-', base).strip('.-')
    return cleaned[:120] or fallback


def get_workspace_export_inventory(workspace: Workspace) -> dict[str, Any]:
    """Compute lightweight counts summarizing what will be included in a workspace export."""
    starter_counts: dict[str, int] = {}
    starter_total = 0
    for object_key, model_cls in STARTER_OBJECT_EXPORTS:
        count = model_cls.objects.filter(workspace=workspace).count()
        if count:
            starter_counts[object_key] = count
            starter_total += count

    custom_table_count = CustomTable.objects.filter(workspace=workspace).count()
    custom_record_count = CustomRecord.objects.filter(workspace=workspace).count()
    file_count = FileAttachment.objects.filter(workspace=workspace).count()
    dashboard_layout_count = DashboardLayout.objects.filter(workspace=workspace).count()
    record_layout_count = RecordLayout.objects.filter(workspace=workspace).count()
    audit_log_count = AuditLog.objects.filter(workspace=workspace).count()
    theme = WorkspaceTheme.objects.filter(workspace=workspace).first()
    has_theme_logo = bool(theme is not None and theme.logo_bytes)

    return {
        'starter_record_count': starter_total,
        'starter_counts': starter_counts,
        'custom_table_count': custom_table_count,
        'custom_record_count': custom_record_count,
        'file_metadata_count': file_count,
        'layout_count': dashboard_layout_count + record_layout_count,
        'dashboard_layout_count': dashboard_layout_count,
        'record_layout_count': record_layout_count,
        'audit_log_count': audit_log_count,
        'has_theme_logo': has_theme_logo,
    }


def build_privacy_notice_payload(
    *,
    workspace: Workspace | None = None,
    user: User | None = None,
) -> dict[str, Any]:
    """Return the configuration-driven Privacy Notice & Processing Terms payload.

    Fails closed (HTTP 503) when DATABASE_HOSTING_COUNTRY or FILE_STORAGE_HOSTING_COUNTRY
    is missing from configuration.
    """
    db_location = _clean_setting('DATABASE_HOSTING_COUNTRY')
    storage_location = _clean_setting('FILE_STORAGE_HOSTING_COUNTRY')
    if not db_location or not storage_location:
        raise CrmDomainError(PRIVACY_HOSTING_UNCONFIGURED_MESSAGE, status_code=503)

    version = _clean_setting('PRIVACY_NOTICE_VERSION', '2026-01') or '2026-01'
    dpc_ref = _clean_setting('DPC_REGISTRATION_NUMBER')
    mail_provider_name = _detect_mail_provider_name()
    whatsapp_enabled = is_whatsapp_processor_enabled(workspace=workspace)
    ai_meta = get_ai_provider_metadata()

    google_mailbox_configured = bool(
        _clean_setting('GOOGLE_MAILBOX_CLIENT_ID') or _clean_setting('GOOGLE_OAUTH_CLIENT_ID')
    )
    microsoft_mailbox_configured = bool(
        _clean_setting('MICROSOFT_MAILBOX_CLIENT_ID') or _clean_setting('MICROSOFT_OAUTH_CLIENT_ID')
    )
    mailbox_providers: list[str] = []
    if google_mailbox_configured:
        mailbox_providers.append('Google (Gmail)')
    if microsoft_mailbox_configured:
        mailbox_providers.append('Microsoft (Outlook / Microsoft 365)')

    providers: list[dict[str, Any]] = [
        {
            'key': 'transactional_mail',
            'category': 'Transactional Email',
            'name': mail_provider_name,
            'purpose': 'Email verification, password resets, and workspace invitation messages.',
            'enabled': True,
        },
    ]

    if mailbox_providers:
        providers.append(
            {
                'key': 'mailbox_sync',
                'category': 'Connected Mailboxes (Optional)',
                'name': ' & '.join(mailbox_providers),
                'purpose': (
                    'Per-user OAuth mailbox sending from CRM records and optional two-way sync '
                    'for messages matching a workspace Contact or enabled Lead.'
                ),
                'enabled': True,
            }
        )

    arkesel_enabled = bool(_clean_setting('ARKESEL_API_KEY'))
    providers.append(
        {
            'key': 'sms',
            'category': 'SMS Messaging',
            'name': 'Arkesel',
            'purpose': 'Approved sender ID registration, SMS campaigns, and delivery status webhooks.',
            'enabled': arkesel_enabled,
        }
    )

    if whatsapp_enabled:
        providers.append(
            {
                'key': 'whatsapp',
                'category': 'WhatsApp Business',
                'name': 'Meta Platforms (WhatsApp Business Cloud API)',
                'purpose': (
                    'Optional WhatsApp Business chat, voice note audio, and call logging '
                    'when a workspace configures WhatsApp sync.'
                ),
                'enabled': True,
            }
        )

    paystack_enabled = bool(_clean_setting('PAYSTACK_SECRET_KEY'))
    providers.append(
        {
            'key': 'payments',
            'category': 'Payments & Billing',
            'name': 'Paystack',
            'purpose': (
                'GHS seat subscriptions, 60-day trial card authorizations, mobile-money prepay, '
                'and SMS wallet top-ups. Card numbers stay with Paystack.'
            ),
            'enabled': paystack_enabled,
        }
    )

    ai_provider_label = ai_meta.get('provider_display_name') or 'Not configured'
    if ai_meta.get('configured') and ai_meta.get('model'):
        ai_provider_label = f"{ai_meta['provider_display_name']} ({ai_meta['model']})"
    providers.append(
        {
            'key': 'ai_model',
            'category': 'AI Model Provider',
            'name': ai_provider_label,
            'purpose': (
                'On-demand AI assists (Jojo), workspace setup recommendations, and unattended '
                'automation agent runs. Prompts contain only records permitted for the caller.'
            ),
            'enabled': bool(ai_meta.get('configured')),
        }
    )

    providers.append(
        {
            'key': 'file_storage',
            'category': 'File Storage',
            'name': f'Cloudflare R2 ({storage_location})',
            'purpose': 'Storage for uploaded record attachments and WhatsApp audio files.',
            'enabled': True,
        }
    )

    providers.append(
        {
            'key': 'geolocation',
            'category': 'Signup Location Check',
            'name': 'IPinfo',
            'purpose': (
                'One-time connection-location verification at workspace creation to confirm '
                'the signup connection is clearly in Ghana. Not used for login or invited users.'
            ),
            'enabled': bool(_clean_setting('IPINFO_TOKEN')),
        }
    )

    dpc_status_text = (
        f'Registered with the Ghana Data Protection Commission under Act 843 (Ref: {dpc_ref}).'
        if dpc_ref
        else (
            'jojoCRM operates under the Ghana Data Protection Act, 2012 (Act 843). '
            'Ghana Data Protection Commission (DPC) registration is a launch prerequisite '
            'managed by the Product Owner.'
        )
    )

    payload: dict[str, Any] = {
        'version': version,
        'hosting': {
            'database_location': db_location,
            'file_storage_location': storage_location,
            'summary': (
                f'The application database is hosted in {db_location}. '
                f'Uploaded files stored in Cloudflare R2 are hosted in {storage_location}. '
                'Data may be processed outside Ghana by the providers listed in this notice.'
            ),
        },
        'roles': {
            'controller': 'Tenant (Workspace organization)',
            'processor': 'jojoCRM',
            'summary': (
                'For CRM records stored inside a workspace, the tenant is the Data Controller '
                'and jojoCRM acts as the Data Processor on the tenant’s instructions. '
                'jojoCRM acts as controller only for account, authentication, and seat billing metadata.'
            ),
        },
        'dpc_registration': {
            'act': 'Data Protection Act, 2012 (Act 843)',
            'regulator': 'Ghana Data Protection Commission (DPC)',
            'registered': bool(dpc_ref),
            'registration_number': dpc_ref,
            'status_text': dpc_status_text,
        },
        'providers': providers,
        'whatsapp_enabled': whatsapp_enabled,
        'tenant_rights': {
            'export': (
                'The workspace Owner can export a full ZIP archive of workspace data at any time '
                '(including while unpaid), covering starter records, custom table schemas and rows, '
                'dashboard and record layouts, workspace theme logo, file metadata, configuration, '
                'audit history, and AI history.'
            ),
            'delete': (
                'The workspace Owner can permanently delete the workspace at any time '
                '(including while unpaid). Deletion removes all Cloudflare R2 file attachments '
                'and all workspace database records cleanly and cannot be undone.'
            ),
        },
    }

    if workspace is not None and user is not None:
        is_owner = is_workspace_owner(user, workspace)
        payload['workspace_privacy'] = {
            'workspace_name': workspace.name,
            'workspace_slug': workspace.slug,
            'privacy_terms_accepted_at': (
                workspace.privacy_terms_accepted_at.isoformat()
                if workspace.privacy_terms_accepted_at
                else None
            ),
            'privacy_terms_version': workspace.privacy_terms_version or '',
            'can_export_workspace': is_owner,
            'can_delete_workspace': is_owner,
            'delete_requires_password': bool(user.has_usable_password()),
            'export_summary': get_workspace_export_inventory(workspace),
        }

    return payload


def build_workspace_export_zip(workspace: Workspace, user: User) -> tuple[bytes, str]:
    """Generate an Owner-only ZIP archive of all workspace data (allowed even when unpaid)."""
    if not is_workspace_owner(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner can export the entire workspace.',
            status_code=403,
        )

    now = timezone.now()
    timestamp_slug = now.strftime('%Y%m%d-%H%M%S')
    filename = f'{workspace.slug}-workspace-export-{timestamp_slug}.zip'

    # Record audit log entry even if the workspace is unpaid (GET export bypasses unpaid block).
    try:
        record_audit_event(
            workspace=workspace,
            object_type='workspace',
            object_id=workspace.id,
            record_label=workspace.name,
            action=AuditLog.ACTION_ACTION,
            field_name='workspace_export',
            previous_value=None,
            new_value=filename,
            actor_kind=AuditLog.ACTOR_KIND_PERSON,
            actor_user=user,
        )
    except Exception:
        # Export must never fail solely due to an optional audit write glitch.
        pass

    counts: dict[str, int] = {}
    buf = io.BytesIO()

    with zipfile.ZipFile(buf, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
        def write_json(path: str, data: Any, count_key: str | None = None) -> None:
            zf.writestr(path, _dumps_json(data))
            if count_key is not None and isinstance(data, list):
                counts[count_key] = len(data)

        # 1. Workspace profile, configuration, roles, members (no secrets/hashes)
        packs = [_serialize_model_row(p) for p in WorkspacePack.objects.filter(workspace=workspace)]
        tables = [_serialize_model_row(t) for t in WorkspaceTable.objects.filter(workspace=workspace)]
        roles = [_serialize_model_row(r) for r in Role.objects.filter(workspace=workspace)]
        members = [
            _serialize_model_row(u, exclude=frozenset({'is_superuser', 'is_staff'}))
            for u in User.objects.filter(workspace=workspace)
        ]
        user_ids = [m['id'] for m in members]
        invites = [_serialize_model_row(i) for i in WorkspaceInvite.objects.filter(workspace=workspace)]
        external_identities = [
            _serialize_model_row(ei)
            for ei in ExternalIdentity.objects.filter(user_id__in=user_ids)
        ]
        passkeys = [
            _serialize_model_row(pk)
            for pk in PasskeyCredential.objects.filter(user_id__in=user_ids)
        ]
        appearance_prefs = [
            _serialize_model_row(ap)
            for ap in UserAppearancePreference.objects.filter(user_id__in=user_ids)
        ]
        notification_prefs = [
            _serialize_model_row(np)
            for np in UserNotificationPreference.objects.filter(workspace=workspace)
        ]
        reminder_dismissals = [
            _serialize_model_row(rd)
            for rd in ReminderDismissal.objects.filter(workspace=workspace)
        ]
        in_app_notifications = [
            _serialize_model_row(n)
            for n in InAppNotification.objects.filter(workspace=workspace)
        ]
        pipelines = [_serialize_model_row(p) for p in Pipeline.objects.filter(workspace=workspace)]
        pipeline_stages = [_serialize_model_row(s) for s in PipelineStage.objects.filter(workspace=workspace)]
        invoice_statuses = [_serialize_model_row(s) for s in InvoiceStatus.objects.filter(workspace=workspace)]
        ticket_statuses = [_serialize_model_row(s) for s in TicketStatus.objects.filter(workspace=workspace)]
        warehouses = [_serialize_model_row(w) for w in Warehouse.objects.filter(workspace=workspace)]
        tags = [_serialize_model_row(t) for t in Tag.objects.filter(workspace=workspace)]
        saved_views = [_serialize_model_row(sv) for sv in SavedView.objects.filter(workspace=workspace)]
        automations = [_serialize_model_row(a) for a in AutomationRule.objects.filter(workspace=workspace)]
        automation_executions = [
            _serialize_model_row(ae)
            for ae in AutomationExecution.objects.filter(workspace=workspace)
        ]
        script_allowlist = [
            _serialize_model_row(sa)
            for sa in ScriptAllowedUrl.objects.filter(workspace=workspace)
        ]
        mailbox_connections = [
            _serialize_model_row(mc)
            for mc in MailboxConnection.objects.filter(workspace=workspace)
        ]
        whatsapp_connections = [
            _serialize_model_row(wc)
            for wc in WhatsAppConnection.objects.filter(workspace=workspace)
        ]
        sms_wallets = [_serialize_model_row(w) for w in SmsWallet.objects.filter(workspace=workspace)]
        sms_topups = [_serialize_model_row(t) for t in SmsWalletTopUp.objects.filter(workspace=workspace)]
        sms_messages = [_serialize_model_row(m) for m in SmsMessage.objects.filter(workspace=workspace)]
        sms_txs = [_serialize_model_row(tx) for tx in SmsWalletTransaction.objects.filter(workspace=workspace)]
        seat_subscriptions = [
            _serialize_model_row(sub)
            for sub in WorkspaceSeatSubscription.objects.filter(workspace=workspace)
        ]
        seat_payments = [
            _serialize_model_row(sp)
            for sp in SeatBillingPayment.objects.filter(workspace=workspace)
        ]

        workspace_bundle = {
            'workspace': _serialize_model_row(workspace),
            'packs': packs,
            'tables': tables,
            'roles': roles,
            'members': members,
            'invites': invites,
            'external_identities': external_identities,
            'passkeys_metadata': passkeys,
            'user_appearance_preferences': appearance_prefs,
            'notification_preferences': notification_prefs,
            'reminder_dismissals': reminder_dismissals,
            'in_app_notifications': in_app_notifications,
            'pipelines': pipelines,
            'pipeline_stages': pipeline_stages,
            'invoice_statuses': invoice_statuses,
            'ticket_statuses': ticket_statuses,
            'warehouses': warehouses,
            'tags': tags,
            'saved_views': saved_views,
            'automations': automations,
            'automation_executions': automation_executions,
            'script_allowed_urls': script_allowlist,
            'mailbox_connections': mailbox_connections,
            'whatsapp_connections': whatsapp_connections,
            'sms_wallet': {
                'wallets': sms_wallets,
                'top_ups': sms_topups,
                'messages': sms_messages,
                'transactions': sms_txs,
            },
            'seat_billing': {
                'subscriptions': seat_subscriptions,
                'payments': seat_payments,
            },
        }
        write_json('workspace.json', workspace_bundle)
        counts['members'] = len(members)
        counts['roles'] = len(roles)
        counts['tags'] = len(tags)
        counts['saved_views'] = len(saved_views)
        counts['automations'] = len(automations)

        # 2. Theme tokens + actual logo binary
        theme = WorkspaceTheme.objects.filter(workspace=workspace).first()
        logo_archive_path = None
        if theme is not None:
            theme_data = _serialize_model_row(theme)
            if theme.logo_bytes:
                raw_logo_name = _safe_filename(theme.logo_filename or 'logo.png', 'logo.png')
                logo_archive_path = f'theme/{raw_logo_name}'
                zf.writestr(logo_archive_path, bytes(theme.logo_bytes))
                theme_data['logo_archive_path'] = logo_archive_path
            write_json('theme/theme.json', theme_data)
        else:
            write_json('theme/theme.json', {})

        # 3. Dashboard & record layouts
        dashboard_layouts = [
            _serialize_model_row(dl)
            for dl in DashboardLayout.objects.filter(workspace=workspace)
        ]
        record_layouts = [
            _serialize_model_row(rl)
            for rl in RecordLayout.objects.filter(workspace=workspace)
        ]
        write_json('layouts/dashboard_layouts.json', dashboard_layouts, 'dashboard_layouts')
        write_json('layouts/record_layouts.json', record_layouts, 'record_layouts')

        # 4. Custom tables schemas, rows, and relations
        custom_tables = list(CustomTable.objects.filter(workspace=workspace).order_by('id'))
        custom_schemas = []
        for table in custom_tables:
            fields = [
                _serialize_model_row(f)
                for f in CustomField.objects.filter(workspace=workspace, table=table).order_by('position', 'id')
            ]
            custom_schemas.append(
                {
                    **_serialize_model_row(table),
                    'fields': fields,
                }
            )
            records = [
                _serialize_model_row(r)
                for r in CustomRecord.objects.filter(workspace=workspace, table=table).order_by('id')
            ]
            relations = [
                _serialize_model_row(rel)
                for rel in CustomRecordRelation.objects.filter(
                    workspace=workspace, source_table=table
                ).order_by('id')
            ]
            safe_tbl_key = _safe_filename(table.object_key, f'table-{table.id}')
            write_json(
                f'custom_tables/rows/{safe_tbl_key}.json',
                {
                    'object_key': table.object_key,
                    'name': table.name,
                    'records': records,
                    'relations': relations,
                },
            )
            counts[f'custom_table:{table.object_key}'] = len(records)
        write_json('custom_tables/schemas.json', custom_schemas, 'custom_tables')

        # 5. Starter core & pack objects + child association tables
        for object_key, model_cls in STARTER_OBJECT_EXPORTS:
            rows = [
                _serialize_model_row(obj)
                for obj in model_cls.objects.filter(workspace=workspace).order_by('id')
            ]
            write_json(f'records/{object_key}.json', rows, f'records:{object_key}')

        for child_name, model_cls in (
            ('line_items', LineItem),
            ('inventory_stock', InventoryStock),
            ('stock_transfers', StockTransfer),
            ('campaign_members', CampaignMember),
            ('record_tags', RecordTag),
        ):
            rows = [
                _serialize_model_row(obj)
                for obj in model_cls.objects.filter(workspace=workspace).order_by('id')
            ]
            write_json(f'records/{child_name}.json', rows, f'records:{child_name}')

        # 6. File metadata (binaries live in Cloudflare R2; metadata exported here)
        files_meta = [
            _serialize_model_row(f)
            for f in FileAttachment.objects.filter(workspace=workspace).order_by('id')
        ]
        write_json('files_metadata.json', files_meta, 'files_metadata')

        # 7. Audit logs
        audit_logs = [
            _serialize_model_row(entry)
            for entry in AuditLog.objects.filter(workspace=workspace).order_by('created_at', 'id')
        ]
        write_json('audit_logs.json', audit_logs, 'audit_logs')

        # 8. AI history
        assist_runs = [
            _serialize_model_row(run)
            for run in AIAssistRun.objects.filter(workspace=workspace).order_by('created_at', 'id')
        ]
        duplicate_suggestions = [
            _serialize_model_row(ds)
            for ds in DuplicateSuggestion.objects.filter(workspace=workspace).order_by('id')
        ]
        agent_runs = [
            _serialize_model_row(ar)
            for ar in UnattendedAgentRun.objects.filter(workspace=workspace).order_by('created_at', 'id')
        ]
        conversations = list(
            AIConversation.objects.filter(workspace=workspace).order_by('created_at', 'id')
        )
        conversation_ids = [c.id for c in conversations]
        conversation_messages = [
            _serialize_model_row(msg)
            for msg in AIConversationMessage.objects.filter(
                conversation_id__in=conversation_ids
            ).order_by('created_at', 'id')
        ]
        write_json(
            'ai_history.json',
            {
                'assist_runs': assist_runs,
                'duplicate_suggestions': duplicate_suggestions,
                'unattended_agent_runs': agent_runs,
                'conversations': [_serialize_model_row(c) for c in conversations],
                'conversation_messages': conversation_messages,
            },
        )
        counts['ai_assist_runs'] = len(assist_runs)
        counts['duplicate_suggestions'] = len(duplicate_suggestions)
        counts['unattended_agent_runs'] = len(agent_runs)

        # 9. Manifest
        manifest = {
            'export_format_version': EXPORT_FORMAT_VERSION,
            'exported_at': now.isoformat(),
            'exported_by': user.email,
            'workspace': {
                'id': workspace.id,
                'name': workspace.name,
                'slug': workspace.slug,
                'business_type': workspace.business_type,
                'business_type_label': workspace.business_type_label,
            },
            'data_protection': {
                'controller': 'Tenant (Workspace organization)',
                'processor': 'jojoCRM',
                'act': 'Ghana Data Protection Act, 2012 (Act 843)',
            },
            'theme_logo_included': bool(logo_archive_path),
            'theme_logo_path': logo_archive_path,
            'notes': (
                'Credentials, password hashes, OAuth tokens, webhook secrets, and payment '
                'authorization codes are intentionally excluded from this export. '
                'File attachment metadata is included in files_metadata.json.'
            ),
            'counts': counts,
        }
        write_json('manifest.json', manifest)

    return buf.getvalue(), filename


def delete_workspace_permanently(
    workspace: Workspace,
    user: User,
    *,
    confirm_slug: str,
    confirm_permanent: bool,
    password: str = '',
    request=None,
) -> dict[str, Any]:
    """Permanently delete a workspace, its R2 file attachments, sessions, and DB records.

    Owner-only and permitted even while the workspace subscription is unpaid.
    """
    if not is_workspace_owner(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner can permanently delete this workspace.',
            status_code=403,
        )

    if confirm_permanent is not True:
        raise CrmDomainError(
            'Confirm that you understand workspace deletion is permanent.',
            status_code=400,
        )

    cleaned_slug = (confirm_slug or '').strip().lower()
    if not cleaned_slug or cleaned_slug != workspace.slug.lower():
        raise CrmDomainError(
            f'Type the exact workspace URL slug "{workspace.slug}" to confirm deletion.',
            status_code=400,
        )

    if user.has_usable_password():
        if not isinstance(password, str) or not password:
            raise CrmDomainError(
                'Enter your current password to confirm permanent workspace deletion.',
                status_code=400,
            )
        if not user.check_password(password):
            raise CrmDomainError(
                'Current password is incorrect.',
                status_code=403,
            )

    # Delete all Cloudflare R2 attachments FIRST so missing R2 config or errors fail closed
    # without orphaning objects or half-deleting workspace records.
    storage_keys = [
        key
        for key in FileAttachment.objects.filter(workspace=workspace).values_list(
            'storage_key', flat=True
        )
        if key and str(key).strip()
    ]
    deleted_files_count = 0
    if storage_keys:
        try:
            get_r2_config()
            for storage_key in storage_keys:
                delete_object(storage_key, ignore_not_found=True)
                deleted_files_count += 1
        except (StorageConfigurationError, StorageOperationError) as exc:
            raise CrmDomainError(
                f'Workspace deletion aborted before database removal: {exc.message}',
                status_code=exc.status_code,
            ) from exc

    workspace_id = workspace.id
    workspace_slug = workspace.slug
    workspace_name = workspace.name

    members = list(User.objects.filter(workspace_id=workspace_id))

    with transaction.atomic():
        # Retain TrialEmailRegistry rows for S8.1 one-trial-per-email anti-abuse while
        # clearing references to the deleted workspace slug and FK.
        TrialEmailRegistry.objects.filter(first_workspace_id=workspace_id).update(
            first_workspace=None,
            first_workspace_slug='',
        )
        for member in members:
            invalidate_user_sessions(member)
        Workspace.objects.filter(pk=workspace_id).delete()

    invalidate_workspace_cache(workspace_id, domains=ALL_WORKSPACE_DOMAINS)

    if request is not None:
        logout(request)

    return {
        'deleted': True,
        'workspace_slug': workspace_slug,
        'workspace_name': workspace_name,
        'deleted_files_count': deleted_files_count,
        'message': (
            f'Workspace "{workspace_name}" ({workspace_slug}) has been permanently deleted.'
        ),
    }
