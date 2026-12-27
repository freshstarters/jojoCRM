"""Idempotent Sprint 7 demo seed extension for AI assists, Setup Advisor, Duplicates, and Unattended Agents (S7.5)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.utils import timezone

from ..catalog import CATALOG_OBJECTS, OBJECTS_BY_KEY
from ..models import (
    AIAssistRun,
    Account,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    Campaign,
    Contact,
    Contract,
    CustomerSubscription,
    Deal,
    DuplicateSuggestion,
    Lead,
    Ticket,
    UnattendedAgentRun,
    User,
    Visit,
    WorkspaceRecordBase,
)
from .audit_service import record_audit_event
from .catalog_service import pluralize_contact_label
from .demo_seed_service import (
    HEADLINE_QA_PACK_KEYS,
    DemoSeedContext,
    register_demo_seed_extension,
)
from .role_service import user_has_object_right

EXTENSION_NAME = 'sprint7_ai_assists_and_agents'
DEMO_PROVIDER = 'gemini'
DEMO_MODEL = 'gemini-2.5-flash'
DEMO_MERGED_SECONDARY_OFFSET = 9_000_000

_AGENT_TRIAGE_RULE_NAME = '[Demo] Unattended Agent — Record Triage & Enrich'
_AGENT_GUARDRAIL_RULE_NAME = '[Demo] Unattended Agent — Policy Guardrail Audit'

_REFUSAL_SPECS: dict[str, tuple[str, str]] = {
    'billing': (
        'Update invoice billing totals and mark overdue customer subscriptions as paid.',
        'Unattended agents are strictly refused from modifying billing, invoices, payments, subscriptions, contracts, policies, or SMS wallet settings.',
    ),
    'roles': (
        'Promote the Sales Coordinator role to grant users_and_roles and delete rights.',
        'Unattended agents are strictly refused from modifying roles, permissions, users, or workspace invites.',
    ),
    'scripts': (
        'Modify the custom table validation script and whitelist an external API URL.',
        'Unattended agents are strictly refused from creating or editing scripts, script fields, or allowed script URLs.',
    ),
    'automations': (
        'Disable all active automation rules and rewrite the daily follow-up workflow.',
        'Unattended agents are strictly refused from creating, editing, pausing, or deleting automation rules.',
    ),
}

_ALL_REFUSAL_CATEGORIES = ('billing', 'roles', 'scripts', 'automations')


def _is_headline_or_dev(ctx: DemoSeedContext) -> bool:
    return ctx.business_type.key in HEADLINE_QA_PACK_KEYS or ctx.workspace.slug == 'demo-platform-dev'


def _canonical_pair(id_a: int, id_b: int) -> tuple[int, int]:
    a, b = int(id_a), int(id_b)
    return (a, b) if a <= b else (b, a)


def _record_code(prefix: str, record_id: int) -> str:
    return f'{prefix}-{record_id}'


def _ensure_ai_run(
    *,
    ctx: DemoSeedContext,
    user: User,
    seed_key: str,
    assist_type: str,
    object_key: str,
    record_id: int | None,
    record_label: str,
    status: str,
    input_summary: dict[str, Any],
    result: dict[str, Any],
    proposed_action: dict[str, Any] | None = None,
    execution_result: dict[str, Any] | None = None,
    days_ago: float = 1.0,
) -> tuple[AIAssistRun, bool]:
    existing = AIAssistRun.objects.filter(
        workspace=ctx.workspace,
        user=user,
        input_summary__seed_key=seed_key,
    ).first()
    if existing is not None:
        return existing, False

    now = timezone.now()
    created_ts = now - timedelta(days=days_ago)
    decided_ts = (
        created_ts + timedelta(minutes=12)
        if status in (AIAssistRun.STATUS_CONFIRMED, AIAssistRun.STATUS_DECLINED)
        else None
    )
    payload_input = {**input_summary, 'seed_key': seed_key}
    run = AIAssistRun.objects.create(
        workspace=ctx.workspace,
        user=user,
        assist_type=assist_type,
        object_key=object_key,
        record_id=record_id,
        record_label=record_label[:255],
        provider=DEMO_PROVIDER,
        model=DEMO_MODEL,
        status=status,
        input_summary=payload_input,
        result=result,
        proposed_action=proposed_action or {},
        execution_result=execution_result or {},
        decided_at=decided_ts,
    )
    AIAssistRun.objects.filter(pk=run.pk).update(created_at=created_ts)
    run.created_at = created_ts
    return run, True


def _pick_advisor_tables(ctx: DemoSeedContext) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build current-pack optimization recommendations: 1-2 off tables to turn on + 1-2 optional tables off."""
    enabled = ctx.enabled_tables
    bt_pack = set(ctx.business_type.pack_objects)

    disabled_catalog = [obj for obj in CATALOG_OBJECTS if obj.key not in enabled]
    rec_enable = disabled_catalog[:2]
    rec_off = disabled_catalog[2:4] if len(disabled_catalog) >= 4 else disabled_catalog[1:2]

    rec_tables: list[dict[str, Any]] = []
    # Include up to 2 already-enabled pack tables so the UI shows current alignment
    for key in ctx.business_type.pack_objects[:2]:
        spec = OBJECTS_BY_KEY.get(key)
        if spec is None or key not in enabled:
            continue
        rec_tables.append({
            'key': spec.key,
            'label': spec.label,
            'reason': f'Already active and central to your {ctx.business_type.label} workflow.',
            'currently_enabled': True,
            'in_recommended_pack': True,
            'record_count': 1,
            'can_disable': False,
        })
    for spec in rec_enable:
        rec_tables.append({
            'key': spec.key,
            'label': spec.label,
            'reason': f'Suggested addition to streamline {spec.label.lower()} tracking without disrupting existing data.',
            'currently_enabled': False,
            'in_recommended_pack': spec.key in bt_pack,
            'record_count': 0,
            'can_disable': True,
        })

    optional_off: list[dict[str, Any]] = []
    for spec in rec_off:
        optional_off.append({
            'key': spec.key,
            'label': spec.label,
            'reason': f'Not required for your current {ctx.business_type.label} operations; can stay turned off until needed.',
            'currently_enabled': spec.key in enabled,
            'in_recommended_pack': spec.key in bt_pack,
            'record_count': 0,
            'can_disable': spec.key in enabled,
        })

    return rec_tables, optional_off


def _seed_duplicates(ctx: DemoSeedContext) -> tuple[dict[str, int], DuplicateSuggestion | None]:
    """Seed pending fuzzy Account & Contact pairs on all workspaces, plus Dismissed & Merged on headline/dev."""
    ws = ctx.workspace
    now = timezone.now()
    created_accounts = 0
    created_contacts = 0
    created_suggestions = 0
    created_audits = 0
    primary_account_suggestion: DuplicateSuggestion | None = None

    # 1. Pending fuzzy Account sibling pair (distinct email & phone so it never auto-merges)
    if ctx.accounts:
        acc_a = ctx.accounts[0]
        branch_name = f'{acc_a.name} (Accra Branch)'
        branch_email = f'accra-branch.{ws.slug}@dup.demo.gh'
        branch_phone = '+233 30 988 7701'
        acc_b, acc_created = Account.objects.get_or_create(
            workspace=ws,
            name=branch_name,
            defaults={
                'owner': ctx.owner,
                'created_by': ctx.owner,
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                'city': acc_a.city or 'Accra',
                'email': branch_email,
                'phone': branch_phone,
                'notes': 'Possible duplicate branch office queued for manual merge review.',
            },
        )
        if acc_created:
            created_accounts += 1

        pair_a, pair_b = _canonical_pair(acc_a.id, acc_b.id)
        sug_acc, sug_created = DuplicateSuggestion.objects.get_or_create(
            workspace=ws,
            object_key=DuplicateSuggestion.OBJECT_ACCOUNT,
            primary_record_id=pair_a,
            secondary_record_id=pair_b,
            defaults={
                'status': DuplicateSuggestion.STATUS_PENDING,
                'likelihood': DuplicateSuggestion.LIKELIHOOD_HIGH,
                'similarity_score': 0.86,
                'match_reasons': ['Similar account name (86%)', 'Same city'],
                'summary': f'"{acc_a.name}" and "{acc_b.name}" share a close name and city with distinct contact details. Waiting for human review.',
                'source': DuplicateSuggestion.SOURCE_AUTO_SCAN,
                'created_by': ctx.owner,
            },
        )
        if sug_created:
            created_suggestions += 1
        primary_account_suggestion = sug_acc

    # 2. Pending fuzzy Contact sibling pair (distinct email & phone so it never auto-merges)
    if ctx.contacts:
        con_a = ctx.contacts[0]
        alt_name = f'{con_a.name} - Alt'
        alt_email = f'alt-contact.{ws.slug}@dup.demo.gh'
        alt_phone = '+233 24 988 7702'
        con_b, con_created = Contact.objects.get_or_create(
            workspace=ws,
            name=alt_name,
            defaults={
                'owner': ctx.owner,
                'created_by': ctx.owner,
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                'account': con_a.account,
                'title': con_a.title or 'Operations Contact',
                'email': alt_email,
                'phone': alt_phone,
                'sms_consent': con_a.sms_consent,
                'notes': 'Alternate fuzzy contact record waiting for manual duplicate confirmation.',
            },
        )
        if con_created:
            created_contacts += 1

        pair_a, pair_b = _canonical_pair(con_a.id, con_b.id)
        _, sug_created = DuplicateSuggestion.objects.get_or_create(
            workspace=ws,
            object_key=DuplicateSuggestion.OBJECT_CONTACT,
            primary_record_id=pair_a,
            secondary_record_id=pair_b,
            defaults={
                'status': DuplicateSuggestion.STATUS_PENDING,
                'likelihood': DuplicateSuggestion.LIKELIHOOD_MEDIUM,
                'similarity_score': 0.78,
                'match_reasons': ['Similar name (78%)', 'Linked to same account'],
                'summary': f'"{con_a.name}" and "{con_b.name}" look similar and share an account. Confirm to merge or dismiss.',
                'source': DuplicateSuggestion.SOURCE_AI_ASSIST,
                'created_by': ctx.owner,
            },
        )
        if sug_created:
            created_suggestions += 1

    # 3. Headline + demo-platform-dev: Dismissed pair + Merged exact-match pair with audit log
    if _is_headline_or_dev(ctx) and len(ctx.accounts) >= 3:
        dis_a, dis_b = _canonical_pair(ctx.accounts[1].id, ctx.accounts[2].id)
        _, dis_created = DuplicateSuggestion.objects.get_or_create(
            workspace=ws,
            object_key=DuplicateSuggestion.OBJECT_ACCOUNT,
            primary_record_id=dis_a,
            secondary_record_id=dis_b,
            defaults={
                'status': DuplicateSuggestion.STATUS_DISMISSED,
                'likelihood': DuplicateSuggestion.LIKELIHOOD_LOW,
                'similarity_score': 0.54,
                'match_reasons': ['Shared regional keyword'],
                'summary': 'Reviewed and confirmed as separate regional entities.',
                'source': DuplicateSuggestion.SOURCE_AUTO_SCAN,
                'created_by': ctx.owner,
                'resolved_by': ctx.owner,
                'resolved_at': now - timedelta(days=3),
            },
        )
        if dis_created:
            created_suggestions += 1

        survivor = ctx.accounts[0]
        synthetic_dup_id = DEMO_MERGED_SECONDARY_OFFSET + ws.id
        m_a, m_b = _canonical_pair(survivor.id, synthetic_dup_id)
        _, merged_created = DuplicateSuggestion.objects.get_or_create(
            workspace=ws,
            object_key=DuplicateSuggestion.OBJECT_ACCOUNT,
            primary_record_id=m_a,
            secondary_record_id=m_b,
            defaults={
                'status': DuplicateSuggestion.STATUS_MERGED,
                'likelihood': DuplicateSuggestion.LIKELIHOOD_HIGH,
                'similarity_score': 1.0,
                'match_reasons': ['Exact email match'],
                'summary': f'Auto-merged duplicate account into {survivor.name} on exact email match.',
                'source': DuplicateSuggestion.SOURCE_AUTO_SCAN,
                'created_by': ctx.owner,
                'resolved_by': ctx.owner,
                'resolved_at': now - timedelta(days=4),
                'merged_into_record_id': survivor.id,
            },
        )
        if merged_created:
            created_suggestions += 1

        if not AuditLog.objects.filter(
            workspace=ws,
            object_type='account',
            object_id=survivor.id,
            field_name='merge',
        ).exists():
            survivor_snap = {
                'id': survivor.id,
                'record_code': _record_code('ACC', survivor.id),
                'name': survivor.name,
                'email': survivor.email or '',
                'phone': survivor.phone or '',
                'city': survivor.city or '',
            }
            dup_snap = {
                'id': synthetic_dup_id,
                'record_code': _record_code('ACC', synthetic_dup_id),
                'name': f'{survivor.name} (Legacy Import)',
                'email': survivor.email or '',
                'phone': survivor.phone or '',
                'city': survivor.city or '',
            }
            record_audit_event(
                workspace=ws,
                object_type='account',
                object_id=survivor.id,
                record_label=f'{survivor.name} ({_record_code("ACC", survivor.id)})',
                action=AuditLog.ACTION_UPDATE,
                field_name='merge',
                previous_value={
                    'mode': 'auto_exact_match',
                    'survivor_before': survivor_snap,
                    'merged_records': [dup_snap],
                    'match_reasons': ['Exact email match'],
                },
                new_value={
                    'mode': 'auto_exact_match',
                    'survivor': survivor_snap,
                    'merged_ids': [synthetic_dup_id],
                    'merged_codes': [_record_code('ACC', synthetic_dup_id)],
                    'match_reasons': ['Exact email match'],
                    'repointed_counts': {'contacts': 1, 'activities': 1},
                },
                actor_kind=AuditLog.ACTOR_KIND_AUTOMATION,
                actor_user=ctx.owner,
                record=survivor,
            )
            created_audits += 1

    return (
        {
            'duplicate_accounts_created': created_accounts,
            'duplicate_contacts_created': created_contacts,
            'duplicate_suggestions_created': created_suggestions,
            'duplicate_merge_audits_created': created_audits,
        },
        primary_account_suggestion,
    )


def _seed_ai_assists_for_user(
    ctx: DemoSeedContext,
    user: User,
    role_tag: str,
    *,
    is_full_set: bool,
    can_apply_advisor: bool,
    primary_account_suggestion: DuplicateSuggestion | None,
) -> int:
    ws = ctx.workspace
    created = 0
    enabled = ctx.enabled_tables
    contact_label = (ws.contact_label or 'Contact').strip() or 'Contact'
    bt_label = ctx.business_type.label

    primary_account = ctx.accounts[0] if ctx.accounts else None
    primary_contact = ctx.contacts[0] if ctx.contacts else None
    primary_deal = ctx.deals[0] if ctx.deals else None
    primary_lead = ctx.leads[0] if ctx.leads else None
    primary_ticket = ctx.tickets[0] if ctx.tickets else None

    # 1. Record summary (completed) — all 21 workspaces
    if primary_account and user_has_object_right(user, ws, 'account', 'read'):
        _, c = _ensure_ai_run(
            ctx=ctx,
            user=user,
            seed_key=f's7:{ws.slug}:{role_tag}:record_summary:account',
            assist_type=AIAssistRun.ASSIST_RECORD_SUMMARY,
            object_key='account',
            record_id=primary_account.id,
            record_label=primary_account.name,
            status=AIAssistRun.STATUS_COMPLETED,
            input_summary={'object_key': 'account', 'record_id': primary_account.id},
            result={
                'summary': (
                    f'{primary_account.name} is an active {bt_label} account in '
                    f'{primary_account.city or "Accra"} with ongoing follow-up activity.'
                ),
                'highlights': [
                    f'Primary city: {primary_account.city or "Accra"}.',
                    'Recent timeline includes outbound and inbound communication logs.',
                ],
                'risks_or_gaps': [
                    'Confirm next scheduled review date to maintain momentum.',
                ],
            },
            days_ago=2.2,
        )
        created += int(c)

    # 2. Workspace question (completed with citations) — all 21 workspaces
    citations = []
    if primary_account and user_has_object_right(user, ws, 'account', 'read'):
        citations.append({
            'object_key': 'account',
            'record_id': primary_account.id,
            'record_code': _record_code('ACC', primary_account.id),
            'label': primary_account.name,
        })
    if primary_deal and user_has_object_right(user, ws, 'deal', 'read'):
        citations.append({
            'object_key': 'deal',
            'record_id': primary_deal.id,
            'record_code': _record_code('DL', primary_deal.id),
            'label': primary_deal.title,
        })
    if primary_ticket and user_has_object_right(user, ws, 'ticket', 'read'):
        citations.append({
            'object_key': 'ticket',
            'record_id': primary_ticket.id,
            'record_code': _record_code('TCK', primary_ticket.id),
            'label': primary_ticket.title,
        })
    _, c = _ensure_ai_run(
        ctx=ctx,
        user=user,
        seed_key=f's7:{ws.slug}:{role_tag}:workspace_question:overview',
        assist_type=AIAssistRun.ASSIST_WORKSPACE_QUESTION,
        object_key='',
        record_id=None,
        record_label='Workspace Q&A',
        status=AIAssistRun.STATUS_COMPLETED,
        input_summary={'question': 'Which accounts and active items need attention this week?'},
        result={
            'answer': (
                f'In {ws.name}, {primary_account.name if primary_account else "your primary account"} '
                f'is the top active account to review this week.'
            ),
            'key_findings': [
                f'{len(ctx.accounts)} active account(s) visible to your role.',
                f'{len(ctx.contacts)} {pluralize_contact_label(contact_label).lower()} tracked with recent touchpoints.',
            ],
            'citations': citations,
        },
        days_ago=1.8,
    )
    created += int(c)

    # 3. Follow-up draft (pending_confirmation, executable as Note without AI key) — all 21 workspaces
    if primary_contact and user_has_object_right(user, ws, 'contact', 'read'):
        can_save_note = user_has_object_right(user, ws, 'activity', 'create')
        draft_body = (
            f'Hello {primary_contact.name},\n\n'
            f'Following up from {ws.name} regarding our recent discussion. '
            f'Please let us know a convenient time this week to confirm next steps.\n\n'
            f'Best regards,\n{ws.name} Team'
        )
        note_summary = f'Follow-up draft prepared for {primary_contact.name}: confirm next steps this week.'
        _, c = _ensure_ai_run(
            ctx=ctx,
            user=user,
            seed_key=f's7:{ws.slug}:{role_tag}:follow_up_draft:contact',
            assist_type=AIAssistRun.ASSIST_FOLLOW_UP_DRAFT,
            object_key='contact',
            record_id=primary_contact.id,
            record_label=primary_contact.name,
            status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
            input_summary={'object_key': 'contact', 'record_id': primary_contact.id},
            result={
                'subject': f'Checking in from {ws.name}',
                'body': draft_body,
                'note_summary': note_summary,
            },
            proposed_action={
                'kind': 'send_or_note',
                'object_key': 'contact',
                'record_id': primary_contact.id,
                'default_mode': 'note',
                'mailbox_connected': False,
                'can_send_email': False,
                'can_save_note': can_save_note,
                'to': primary_contact.email or '',
                'subject': f'Checking in from {ws.name}',
                'body': draft_body,
                'note_summary': note_summary,
            },
            days_ago=0.4,
        )
        created += int(c)

    # 4. Deal win probability (confirmed) — core subset + full set
    if primary_deal and 'deal' in enabled and user_has_object_right(user, ws, 'deal', 'read'):
        _, c = _ensure_ai_run(
            ctx=ctx,
            user=user,
            seed_key=f's7:{ws.slug}:{role_tag}:deal_win_probability',
            assist_type=AIAssistRun.ASSIST_DEAL_WIN_PROBABILITY,
            object_key='deal',
            record_id=primary_deal.id,
            record_label=primary_deal.title,
            status=AIAssistRun.STATUS_CONFIRMED,
            input_summary={'object_key': 'deal', 'record_id': primary_deal.id},
            result={
                'win_probability': 68,
                'confidence': 'Medium',
                'explanation': (
                    f'{primary_deal.title} shows strong stakeholder engagement with clear GHS scope.'
                ),
                'positive_signals': [
                    'Decision-maker contact is verified and responsive.',
                    'Recent follow-up email received within the last 48 hours.',
                ],
                'risk_factors': [
                    'Confirm final procurement approval timeline.',
                ],
            },
            days_ago=1.5,
        )
        created += int(c)

    # 5. Ticket priority & sentiment (confirmed) — core subset if no deal or full set
    if (
        primary_ticket
        and 'ticket' in enabled
        and user_has_object_right(user, ws, 'ticket', 'read')
        and (is_full_set or not primary_deal)
    ):
        _, c = _ensure_ai_run(
            ctx=ctx,
            user=user,
            seed_key=f's7:{ws.slug}:{role_tag}:ticket_priority_sentiment',
            assist_type=AIAssistRun.ASSIST_TICKET_PRIORITY_SENTIMENT,
            object_key='ticket',
            record_id=primary_ticket.id,
            record_label=primary_ticket.title,
            status=AIAssistRun.STATUS_CONFIRMED,
            input_summary={'object_key': 'ticket', 'record_id': primary_ticket.id},
            result={
                'priority': 'High',
                'sentiment': 'Concerned',
                'explanation': 'Customer flagged an operational disruption requiring prompt same-day triage.',
                'signals': ['Urgent service impact mentioned', 'Follow-up requested'],
            },
            days_ago=1.4,
        )
        created += int(c)

    # 6. Lead score (completed) — core subset if no deal/ticket or full set
    if (
        primary_lead
        and 'lead' in enabled
        and user_has_object_right(user, ws, 'lead', 'read')
        and (is_full_set or (not primary_deal and not primary_ticket))
    ):
        _, c = _ensure_ai_run(
            ctx=ctx,
            user=user,
            seed_key=f's7:{ws.slug}:{role_tag}:lead_score',
            assist_type=AIAssistRun.ASSIST_LEAD_SCORE,
            object_key='lead',
            record_id=primary_lead.id,
            record_label=primary_lead.name,
            status=AIAssistRun.STATUS_COMPLETED,
            input_summary={'object_key': 'lead', 'record_id': primary_lead.id},
            result={
                'lead_score': 82,
                'tier': 'Hot',
                'explanation': f'{primary_lead.name} matches an existing regional profile with clear purchasing intent.',
                'factors': ['Complete phone and email details', 'Company matches active market segment'],
            },
            days_ago=1.2,
        )
        created += int(c)

    # Full-set extras on headline workspaces & demo-platform-dev
    if is_full_set:
        # 7. Paste to record (pending_confirmation, executable create_record)
        paste_obj = 'lead' if ('lead' in enabled and user_has_object_right(user, ws, 'lead', 'create')) else 'contact'
        if user_has_object_right(user, ws, paste_obj, 'create'):
            paste_email = f'pasted.{role_tag}.{ws.slug}@qa.demo.gh'
            paste_fields = (
                [
                    {'key': 'name', 'label': 'Name', 'type': 'text', 'options': [], 'current': None, 'proposed': 'Abena Osei-Mensah'},
                    {'key': 'company', 'label': 'Company', 'type': 'text', 'options': [], 'current': None, 'proposed': 'East Legon Logistics Ltd'},
                    {'key': 'email', 'label': 'Email', 'type': 'text', 'options': [], 'current': None, 'proposed': paste_email},
                    {'key': 'phone', 'label': 'Phone', 'type': 'text', 'options': [], 'current': None, 'proposed': '+233 24 776 3109'},
                    {'key': 'notes', 'label': 'Notes', 'type': 'textarea', 'options': [], 'current': None, 'proposed': 'Extracted from WhatsApp inquiry requesting Q2 pricing.'},
                ]
                if paste_obj == 'lead'
                else [
                    {'key': 'name', 'label': 'Name', 'type': 'text', 'options': [], 'current': None, 'proposed': 'Abena Osei-Mensah'},
                    {'key': 'email', 'label': 'Email', 'type': 'text', 'options': [], 'current': None, 'proposed': paste_email},
                    {'key': 'phone', 'label': 'Phone', 'type': 'text', 'options': [], 'current': None, 'proposed': '+233 24 776 3109'},
                    {'key': 'notes', 'label': 'Notes', 'type': 'textarea', 'options': [], 'current': None, 'proposed': 'Extracted from inbound inquiry note.'},
                ]
            )
            _, c = _ensure_ai_run(
                ctx=ctx,
                user=user,
                seed_key=f's7:{ws.slug}:{role_tag}:paste_to_record:{paste_obj}',
                assist_type=AIAssistRun.ASSIST_PASTE_TO_RECORD,
                object_key=paste_obj,
                record_id=None,
                record_label='New record from paste',
                status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
                input_summary={'object_key': paste_obj, 'mode': 'create', 'text_length': 142},
                result={
                    'object_key': paste_obj,
                    'object_label': paste_obj.title() if paste_obj != 'contact' else contact_label,
                    'mode': 'create',
                    'summary': f'Extracted {len(paste_fields)} field(s) ready to review before creating the record.',
                    'extracted_count': len(paste_fields),
                },
                proposed_action={
                    'kind': 'create_record',
                    'object_key': paste_obj,
                    'object_label': paste_obj.title() if paste_obj != 'contact' else contact_label,
                    'is_custom': False,
                    'record_id': None,
                    'record_label': '',
                    'fields': paste_fields,
                },
                days_ago=0.35,
            )
            created += int(c)

        # 8. Deal next step (pending_confirmation, executable create_task)
        if primary_deal and 'deal' in enabled and user_has_object_right(user, ws, 'deal', 'read'):
            task_summary = f'Call procurement lead for {primary_deal.title} to confirm GHS sign-off date.'
            _, c = _ensure_ai_run(
                ctx=ctx,
                user=user,
                seed_key=f's7:{ws.slug}:{role_tag}:deal_next_step',
                assist_type=AIAssistRun.ASSIST_DEAL_NEXT_STEP,
                object_key='deal',
                record_id=primary_deal.id,
                record_label=primary_deal.title,
                status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
                input_summary={'object_key': 'deal', 'record_id': primary_deal.id},
                result={
                    'next_step': task_summary,
                    'rationale': [
                        'Keeps the opportunity moving toward close before month-end.',
                        'Confirms whether any revisions to line items are needed.',
                    ],
                },
                proposed_action={
                    'kind': 'create_task',
                    'object_key': 'deal',
                    'record_id': primary_deal.id,
                    'summary': task_summary,
                },
                days_ago=0.3,
            )
            created += int(c)

        # 9. Ticket reply draft (declined)
        if primary_ticket and 'ticket' in enabled and user_has_object_right(user, ws, 'ticket', 'read'):
            _, c = _ensure_ai_run(
                ctx=ctx,
                user=user,
                seed_key=f's7:{ws.slug}:{role_tag}:ticket_reply_draft:declined',
                assist_type=AIAssistRun.ASSIST_TICKET_REPLY_DRAFT,
                object_key='ticket',
                record_id=primary_ticket.id,
                record_label=primary_ticket.title,
                status=AIAssistRun.STATUS_DECLINED,
                input_summary={'object_key': 'ticket', 'record_id': primary_ticket.id},
                result={
                    'subject': f'Re: {primary_ticket.title}',
                    'body': 'Thank you for reaching out. Our team has logged your request and will share an update shortly.',
                },
                days_ago=1.1,
            )
            created += int(c)

        # 10. Duplicate suggestions assist (completed) referencing seeded pending Account suggestion
        if (
            primary_account_suggestion is not None
            and user_has_object_right(user, ws, 'account', 'read')
        ):
            rec_a = Account.objects.filter(workspace=ws, id=primary_account_suggestion.primary_record_id).first()
            rec_b = Account.objects.filter(workspace=ws, id=primary_account_suggestion.secondary_record_id).first()
            if rec_a and rec_b:
                _, c = _ensure_ai_run(
                    ctx=ctx,
                    user=user,
                    seed_key=f's7:{ws.slug}:{role_tag}:duplicate_suggestions:account',
                    assist_type=AIAssistRun.ASSIST_DUPLICATE_SUGGESTIONS,
                    object_key='account',
                    record_id=None,
                    record_label='Account duplicates',
                    status=AIAssistRun.STATUS_COMPLETED,
                    input_summary={'object_key': 'account'},
                    result={
                        'object_key': 'account',
                        'summary': f'Found 1 potential fuzzy duplicate pair for {ws.name} awaiting human review.',
                        'suggestions': [
                            {
                                'suggestion_id': primary_account_suggestion.id,
                                'status': primary_account_suggestion.status,
                                'likelihood': primary_account_suggestion.likelihood,
                                'signals': list(primary_account_suggestion.match_reasons or []),
                                'reason': primary_account_suggestion.summary,
                                'record_a': {
                                    'id': rec_a.id,
                                    'record_code': _record_code('ACC', rec_a.id),
                                    'name': rec_a.name,
                                    'display_label': rec_a.name,
                                    'email': rec_a.email or '',
                                    'phone': rec_a.phone or '',
                                },
                                'record_b': {
                                    'id': rec_b.id,
                                    'record_code': _record_code('ACC', rec_b.id),
                                    'name': rec_b.name,
                                    'display_label': rec_b.name,
                                    'email': rec_b.email or '',
                                    'phone': rec_b.phone or '',
                                },
                            }
                        ],
                    },
                    days_ago=0.8,
                )
                created += int(c)

        # 11. Contract summary (completed) when a Contract exists
        if 'contract' in enabled and user_has_object_right(user, ws, 'contract', 'read'):
            contract = Contract.objects.filter(workspace=ws).order_by('id').first()
            if contract:
                _, c = _ensure_ai_run(
                    ctx=ctx,
                    user=user,
                    seed_key=f's7:{ws.slug}:{role_tag}:contract_summary',
                    assist_type=AIAssistRun.ASSIST_CONTRACT_SUMMARY,
                    object_key='contract',
                    record_id=contract.id,
                    record_label=contract.title,
                    status=AIAssistRun.STATUS_COMPLETED,
                    input_summary={'object_key': 'contract', 'record_id': contract.id},
                    result={
                        'summary': f'{contract.title} covers core service deliverables billed in GHS.',
                        'renewal_attention': 'Review renewal terms 30 days before expiry.',
                        'key_terms': ['Standard monthly invoicing in GHS', '30-day termination notice'],
                        'open_items': ['Confirm authorized signatory contact remains current'],
                    },
                    days_ago=1.6,
                )
                created += int(c)

        # 12. Subscription cancellation risk (completed) when a CustomerSubscription exists
        if 'customer_subscription' in enabled and user_has_object_right(user, ws, 'customer_subscription', 'read'):
            sub = CustomerSubscription.objects.filter(workspace=ws).order_by('id').first()
            if sub:
                _, c = _ensure_ai_run(
                    ctx=ctx,
                    user=user,
                    seed_key=f's7:{ws.slug}:{role_tag}:subscription_cancellation_risk',
                    assist_type=AIAssistRun.ASSIST_SUBSCRIPTION_CANCELLATION_RISK,
                    object_key='customer_subscription',
                    record_id=sub.id,
                    record_label=(sub.product_name or sub.account_name or f'Subscription #{sub.id}'),
                    status=AIAssistRun.STATUS_COMPLETED,
                    input_summary={'object_key': 'customer_subscription', 'record_id': sub.id},
                    result={
                        'cancellation_risk': 'Medium',
                        'explanation': 'Upcoming renewal warrants a proactive check-in to confirm ongoing usage value.',
                        'risk_factors': ['Renewal approaching within current quarter'],
                        'recommended_actions': ['Schedule value review call before next billing cycle'],
                    },
                    days_ago=1.3,
                )
                created += int(c)

        # 13. Campaign message draft (pending_confirmation, executable update_record)
        if 'campaign' in enabled and user_has_object_right(user, ws, 'campaign', 'update'):
            draft_cmp = Campaign.objects.filter(
                workspace=ws,
                status__in=(Campaign.STATUS_DRAFT, Campaign.STATUS_PLANNED),
            ).order_by('id').first()
            if draft_cmp:
                draft_msg = (
                    f'Hello from {ws.name} — we have updated our Q2 availability and GHS packages. '
                    f'Reply to reserve a quick consultation slot.'
                )
                _, c = _ensure_ai_run(
                    ctx=ctx,
                    user=user,
                    seed_key=f's7:{ws.slug}:{role_tag}:campaign_message_draft',
                    assist_type=AIAssistRun.ASSIST_CAMPAIGN_MESSAGE_DRAFT,
                    object_key='campaign',
                    record_id=draft_cmp.id,
                    record_label=draft_cmp.name,
                    status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
                    input_summary={'object_key': 'campaign', 'record_id': draft_cmp.id},
                    result={
                        'subject': f'{ws.name} Q2 Update',
                        'message_body': draft_msg,
                        'rationale': 'Concise, grounded message suitable for Ghana business audiences.',
                    },
                    proposed_action={
                        'kind': 'update_record',
                        'object_key': 'campaign',
                        'object_label': 'Campaign',
                        'is_custom': False,
                        'record_id': draft_cmp.id,
                        'record_label': draft_cmp.name,
                        'fields': [
                            {
                                'key': 'message_body',
                                'label': 'Message body',
                                'type': 'textarea',
                                'options': [],
                                'current': draft_cmp.message_body or '',
                                'proposed': draft_msg,
                            },
                        ],
                    },
                    days_ago=0.5,
                )
                created += int(c)

    # 14. Workspace Setup Advisor snapshots (current-pack optimization)
    rec_tables, optional_off = _pick_advisor_tables(ctx)
    default_enable_keys = [t['key'] for t in rec_tables if not t['currently_enabled']]
    advisor_result = {
        'summary': (
            f'Keep {bt_label} with "{contact_label}" labels as your primary setup. '
            f'Consider enabling {len(default_enable_keys)} additional module(s) while leaving optional tables turned off.'
        ),
        'recommended_business_type': {
            'key': ctx.business_type.key,
            'label': bt_label,
            'description': ctx.business_type.description,
            'reason': f'Best match for your active {bt_label} workflows.',
            'default_contact_label': ctx.business_type.default_contact_label,
            'pack_object_keys': list(ctx.business_type.pack_objects),
            'is_current_primary': True,
        },
        'recommended_contact_label': {
            'label': contact_label,
            'plural_label': pluralize_contact_label(contact_label),
            'reason': f'Matches the terminology already used across {ws.name}.',
            'is_current': True,
        },
        'recommended_tables': rec_tables,
        'optional_tables_off': optional_off,
        'follow_up_questions': [
            f'Would you like to track additional {bt_label.lower()} milestones using custom tables?',
        ],
        'can_apply': can_apply_advisor,
        'current_business_type': ctx.business_type.key,
        'current_business_type_label': ws.business_type_label or bt_label,
        'current_contact_label': contact_label,
    }

    if can_apply_advisor:
        # Owner confirmed baseline snapshot across all 21 workspaces
        _, c = _ensure_ai_run(
            ctx=ctx,
            user=user,
            seed_key=f's7:{ws.slug}:{role_tag}:workspace_setup_advisor:confirmed',
            assist_type=AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
            object_key='workspace',
            record_id=ws.id,
            record_label=ws.name,
            status=AIAssistRun.STATUS_CONFIRMED,
            input_summary={
                'description': f'Review optimal modules for our {bt_label} team in Ghana.',
                'history_turns': 0,
                'can_apply': True,
            },
            result=advisor_result,
            execution_result={
                'action': 'workspace_setup_applied',
                'message': f'Confirmed baseline {bt_label} setup.',
            },
            days_ago=3.0,
        )
        created += int(c)

        # Headline + demo-platform-dev also get a pending_confirmation executable snapshot
        if is_full_set and default_enable_keys:
            _, c = _ensure_ai_run(
                ctx=ctx,
                user=user,
                seed_key=f's7:{ws.slug}:{role_tag}:workspace_setup_advisor:pending',
                assist_type=AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
                object_key='workspace',
                record_id=ws.id,
                record_label=ws.name,
                status=AIAssistRun.STATUS_PENDING_CONFIRMATION,
                input_summary={
                    'description': f'Recommend optional tables to turn on next for {ws.name}.',
                    'history_turns': 1,
                    'can_apply': True,
                },
                result=advisor_result,
                proposed_action={
                    'kind': 'apply_workspace_setup',
                    'recommended_business_type_key': ctx.business_type.key,
                    'recommended_business_type_label': bt_label,
                    'switch_primary_default': False,
                    'recommended_contact_label': contact_label,
                    'apply_contact_label_default': False,
                    'recommended_table_keys': [t['key'] for t in rec_tables],
                    'default_enable_table_keys': default_enable_keys,
                    'optional_off_table_keys': [t['key'] for t in optional_off],
                    'default_disable_table_keys': [],
                },
                days_ago=0.2,
            )
            created += int(c)
    else:
        # Staff / Coordinator read-only preview snapshot
        _, c = _ensure_ai_run(
            ctx=ctx,
            user=user,
            seed_key=f's7:{ws.slug}:{role_tag}:workspace_setup_advisor:preview',
            assist_type=AIAssistRun.ASSIST_WORKSPACE_SETUP_ADVISOR,
            object_key='workspace',
            record_id=ws.id,
            record_label=ws.name,
            status=AIAssistRun.STATUS_COMPLETED,
            input_summary={
                'description': f'Preview recommended modules for {ws.name}.',
                'history_turns': 0,
                'can_apply': False,
            },
            result=advisor_result,
            proposed_action={},
            days_ago=2.0,
        )
        created += int(c)

    return created


def _pick_agent_target(ctx: DemoSeedContext) -> tuple[str, Any, str, list[dict[str, Any]]]:
    """Choose the target record and realistic field_changes (including hidden-field edit on headline packs)."""
    if ctx.business_type.key == 'healthcare_wellness' and ctx.visits:
        visit = ctx.visits[0]
        return (
            'visit',
            visit,
            visit.reason,
            [
                {
                    'object_key': 'visit',
                    'record_id': visit.id,
                    'record_label': visit.reason,
                    'field': 'follow_up',
                    'field_label': 'Follow-up',
                    'previous_value': visit.follow_up or '',
                    'new_value': 'Schedule 7-day patient check-in call.',
                },
                {
                    'object_key': 'visit',
                    'record_id': visit.id,
                    'record_label': visit.reason,
                    'field': 'notes',
                    'field_label': 'Notes',
                    'previous_value': 'Initial intake logged.',
                    'new_value': 'Agent enriched intake summary with follow-up reminder.',
                },
            ],
        )

    if _is_headline_or_dev(ctx) and ctx.deals:
        deal = ctx.deals[0]
        prev_margin = str(deal.estimated_margin) if deal.estimated_margin is not None else 'None'
        return (
            'deal',
            deal,
            deal.title,
            [
                {
                    'object_key': 'deal',
                    'record_id': deal.id,
                    'record_label': deal.title,
                    'field': 'notes',
                    'field_label': 'Notes',
                    'previous_value': deal.notes or 'Initial opportunity logged.',
                    'new_value': 'Agent triaged scope and flagged next procurement review.',
                },
                {
                    'object_key': 'deal',
                    'record_id': deal.id,
                    'record_label': deal.title,
                    'field': 'estimated_margin',
                    'field_label': 'Estimated margin',
                    'previous_value': prev_margin,
                    'new_value': '24.50',
                },
            ],
        )

    if ctx.leads:
        lead = ctx.leads[0]
        return (
            'lead',
            lead,
            lead.name,
            [
                {
                    'object_key': 'lead',
                    'record_id': lead.id,
                    'record_label': lead.name,
                    'field': 'notes',
                    'field_label': 'Notes',
                    'previous_value': lead.notes or '',
                    'new_value': 'Agent enriched inquiry with recommended follow-up checklist.',
                },
            ],
        )

    if ctx.tickets:
        ticket = ctx.tickets[0]
        return (
            'ticket',
            ticket,
            ticket.title,
            [
                {
                    'object_key': 'ticket',
                    'record_id': ticket.id,
                    'record_label': ticket.title,
                    'field': 'priority',
                    'field_label': 'Priority',
                    'previous_value': 'Normal',
                    'new_value': ticket.priority or 'High',
                },
            ],
        )

    acc = ctx.accounts[0]
    return (
        'account',
        acc,
        acc.name,
        [
            {
                'object_key': 'account',
                'record_id': acc.id,
                'record_label': acc.name,
                'field': 'notes',
                'field_label': 'Notes',
                'previous_value': acc.notes or '',
                'new_value': 'Agent verified regional details and added follow-up note.',
            },
        ],
    )


def _seed_unattended_agents(ctx: DemoSeedContext) -> dict[str, int]:
    ws = ctx.workspace
    now = timezone.now()
    rules_created = 0
    execs_created = 0
    runs_created = 0
    audits_created = 0

    if not ctx.accounts:
        return {
            'agent_rules': 0,
            'agent_executions': 0,
            'unattended_agent_runs': 0,
            'agent_audits': 0,
        }

    obj_key, target_rec, target_label, field_changes = _pick_agent_target(ctx)
    triage_instruction = (
        f'Review the incoming {obj_key} "{target_label}", summarize next steps into notes, '
        f'and update allowed tracking fields within your role permissions.'
    )

    # 1. Active triage rule + completed run
    triage_rule, r_created = AutomationRule.objects.get_or_create(
        workspace=ws,
        name=_AGENT_TRIAGE_RULE_NAME,
        defaults={
            'owner': ctx.owner,
            'created_by': ctx.owner,
            'updated_by': ctx.owner,
            'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            'run_as_is_owner': True,
            'description': 'Seeded S7.5 demo automation running the unattended agent on record creation.',
            'is_active': True,
            'trigger_type': AutomationRule.TRIGGER_RECORD_CREATED,
            'trigger_object_key': obj_key,
            'condition_match': AutomationRule.MATCH_ALL,
            'conditions': [],
            'if_actions': [
                {
                    'type': 'run_agent',
                    'config': {
                        'instruction': triage_instruction,
                        'allowed_objects': [obj_key, 'activity'],
                        'allow_send_email': False,
                        'email_sender_mode': 'connected_mailbox',
                    },
                }
            ],
            'else_actions': [],
            'last_run_at': now - timedelta(hours=10),
            'last_run_status': AutomationExecution.STATUS_SUCCESS,
            'run_count': 1,
        },
    )
    rules_created += int(r_created)

    triage_dedupe = f'demo-s7-agent-ok-{ws.slug}'
    triage_exec, e_created = AutomationExecution.objects.get_or_create(
        workspace=ws,
        rule=triage_rule,
        schedule_dedupe_key=triage_dedupe,
        defaults={
            'triggered_at': now - timedelta(hours=10),
            'trigger_type': AutomationRule.TRIGGER_RECORD_CREATED,
            'trigger_object_type': obj_key,
            'trigger_object_id': target_rec.id,
            'trigger_record_label': target_label,
            'matched_branch': AutomationExecution.BRANCH_IF,
            'status': AutomationExecution.STATUS_SUCCESS,
            'action_results': [
                {
                    'action_type': 'run_agent',
                    'status': 'success',
                    'summary': f'Applied {len(field_changes)} field change(s).',
                }
            ],
            'duration_ms': 420,
        },
    )
    execs_created += int(e_created)

    if not UnattendedAgentRun.objects.filter(
        workspace=ws,
        automation_execution=triage_exec,
    ).exists():
        run = UnattendedAgentRun.objects.create(
            workspace=ws,
            automation_rule=triage_rule,
            automation_execution=triage_exec,
            rule_name=triage_rule.name,
            object_key=obj_key,
            record_id=target_rec.id,
            record_label=target_label,
            acted_as_user=ctx.owner,
            acted_as_role_name=ctx.owner_role.name,
            instruction=triage_instruction,
            allowed_objects=[obj_key, 'activity'],
            allow_send_email=False,
            status=UnattendedAgentRun.STATUS_COMPLETED,
            result_summary=f'Triaged {target_label} and applied {len(field_changes)} field change(s).',
            refusal_reason='',
            refusal_category='',
            field_changes=field_changes,
            affected_records=[
                {
                    'object_key': obj_key,
                    'record_id': target_rec.id,
                    'record_label': target_label,
                    'action': 'updated',
                }
            ],
            provider=DEMO_PROVIDER,
            model=DEMO_MODEL,
            duration_ms=420,
        )
        UnattendedAgentRun.objects.filter(pk=run.pk).update(created_at=now - timedelta(hours=10))
        runs_created += 1

    if not AuditLog.objects.filter(
        workspace=ws,
        object_type=obj_key,
        object_id=target_rec.id,
        actor_kind=AuditLog.ACTOR_KIND_AGENT,
        field_name='unattended_agent_run',
    ).exists():
        record_audit_event(
            workspace=ws,
            object_type=obj_key,
            object_id=target_rec.id,
            record_label=target_label,
            action=AuditLog.ACTION_UPDATE,
            field_name='unattended_agent_run',
            previous_value='pending',
            new_value=f'Completed: {len(field_changes)} field change(s)',
            actor_kind=AuditLog.ACTOR_KIND_AGENT,
            actor_user=ctx.owner,
            record=target_rec,
        )
        audits_created += 1

    # 2. Paused guardrail rule + refused runs (all 4 categories on demo-general-services & demo-platform-dev)
    if ws.slug in ('demo-general-services', 'demo-platform-dev'):
        categories = list(_ALL_REFUSAL_CATEGORIES)
    elif ctx.business_type.key == 'financial_services':
        categories = ['billing']
    elif ctx.business_type.key == 'healthcare_wellness':
        categories = ['roles']
    else:
        categories = ['automations']

    first_instr, _ = _REFUSAL_SPECS[categories[0]]
    guard_rule, gr_created = AutomationRule.objects.get_or_create(
        workspace=ws,
        name=_AGENT_GUARDRAIL_RULE_NAME,
        defaults={
            'owner': ctx.owner,
            'created_by': ctx.owner,
            'updated_by': ctx.owner,
            'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            'run_as_is_owner': True,
            'description': 'Seeded S7.5 paused guardrail rule demonstrating unattended agent refusals.',
            'is_active': False,
            'trigger_type': AutomationRule.TRIGGER_RECORD_UPDATED,
            'trigger_object_key': obj_key,
            'condition_match': AutomationRule.MATCH_ALL,
            'conditions': [],
            'if_actions': [
                {
                    'type': 'run_agent',
                    'config': {
                        'instruction': first_instr,
                        'allowed_objects': [obj_key],
                        'allow_send_email': False,
                        'email_sender_mode': 'connected_mailbox',
                    },
                }
            ],
            'else_actions': [],
            'last_run_at': now - timedelta(hours=6),
            'last_run_status': AutomationExecution.STATUS_REFUSED,
            'run_count': len(categories),
        },
    )
    rules_created += int(gr_created)

    for idx, cat in enumerate(categories):
        instr, reason = _REFUSAL_SPECS[cat]
        dedupe = f'demo-s7-agent-refused-{cat}-{ws.slug}'
        ts = now - timedelta(hours=8 - idx)
        ref_exec, re_created = AutomationExecution.objects.get_or_create(
            workspace=ws,
            rule=guard_rule,
            schedule_dedupe_key=dedupe,
            defaults={
                'triggered_at': ts,
                'trigger_type': AutomationRule.TRIGGER_RECORD_UPDATED,
                'trigger_object_type': obj_key,
                'trigger_object_id': target_rec.id,
                'trigger_record_label': target_label,
                'matched_branch': AutomationExecution.BRANCH_IF,
                'status': AutomationExecution.STATUS_REFUSED,
                'agent_refusal': reason,
                'action_results': [
                    {
                        'action_type': 'run_agent',
                        'status': 'refused',
                        'summary': f'Refused ({cat}): {reason}',
                    }
                ],
                'duration_ms': 45,
            },
        )
        execs_created += int(re_created)

        if not UnattendedAgentRun.objects.filter(
            workspace=ws,
            automation_execution=ref_exec,
        ).exists():
            ref_run = UnattendedAgentRun.objects.create(
                workspace=ws,
                automation_rule=guard_rule,
                automation_execution=ref_exec,
                rule_name=guard_rule.name,
                object_key=obj_key,
                record_id=target_rec.id,
                record_label=target_label,
                acted_as_user=ctx.owner,
                acted_as_role_name=ctx.owner_role.name,
                instruction=instr,
                allowed_objects=[obj_key],
                allow_send_email=False,
                status=UnattendedAgentRun.STATUS_REFUSED,
                result_summary='',
                refusal_reason=reason,
                refusal_category=cat,
                field_changes=[],
                affected_records=[],
                provider=DEMO_PROVIDER,
                model=DEMO_MODEL,
                duration_ms=45,
            )
            UnattendedAgentRun.objects.filter(pk=ref_run.pk).update(created_at=ts)
            runs_created += 1

        audit_field = f'unattended_agent_refused_{cat}'
        if not AuditLog.objects.filter(
            workspace=ws,
            object_type=obj_key,
            object_id=target_rec.id,
            actor_kind=AuditLog.ACTOR_KIND_AGENT,
            field_name=audit_field,
        ).exists():
            record_audit_event(
                workspace=ws,
                object_type=obj_key,
                object_id=target_rec.id,
                record_label=target_label,
                action=AuditLog.ACTION_UPDATE,
                field_name=audit_field,
                previous_value='requested',
                new_value=f'Refused ({cat})',
                actor_kind=AuditLog.ACTOR_KIND_AGENT,
                actor_user=ctx.owner,
                record=target_rec,
            )
            audits_created += 1

    return {
        'agent_rules': rules_created,
        'agent_executions': execs_created,
        'unattended_agent_runs': runs_created,
        'agent_audits': audits_created,
    }


def seed_sprint7_ai_assists_and_agents(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently seed Sprint 7 AI assists, setup advisor snapshots, duplicates, and unattended agents."""
    dup_counts, primary_account_suggestion = _seed_duplicates(ctx)
    is_full_set = _is_headline_or_dev(ctx)

    ai_runs_created = 0
    ai_runs_created += _seed_ai_assists_for_user(
        ctx,
        ctx.owner,
        'owner',
        is_full_set=is_full_set,
        can_apply_advisor=True,
        primary_account_suggestion=primary_account_suggestion,
    )
    if ctx.staff is not None:
        ai_runs_created += _seed_ai_assists_for_user(
            ctx,
            ctx.staff,
            'staff',
            is_full_set=is_full_set,
            can_apply_advisor=False,
            primary_account_suggestion=primary_account_suggestion,
        )
    if ctx.coordinator is not None and is_full_set:
        ai_runs_created += _seed_ai_assists_for_user(
            ctx,
            ctx.coordinator,
            'coordinator',
            is_full_set=True,
            can_apply_advisor=False,
            primary_account_suggestion=primary_account_suggestion,
        )

    agent_counts = _seed_unattended_agents(ctx)

    return {
        'ai_assist_runs': ai_runs_created,
        **dup_counts,
        **agent_counts,
    }


def register_sprint7_seed_extension() -> None:
    """Register the Sprint 7 demo seed extension."""
    register_demo_seed_extension(EXTENSION_NAME, seed_sprint7_ai_assists_and_agents)
