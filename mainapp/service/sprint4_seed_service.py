"""Idempotent Sprint 4 demo seed extensions for TicketStatuses, Pipelines/Outcomes, Activities, Agenda, and SavedViews (S4.8)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from ..models import (
    Activity,
    Appointment,
    AuditLog,
    Contact,
    Contract,
    CustomerSubscription,
    Deal,
    Invoice,
    Pipeline,
    PipelineStage,
    Policy,
    SavedView,
    Ticket,
    TicketStatus,
    Visit,
    WorkspaceRecordBase,
)
from .audit_service import record_audit_event
from .demo_seed_service import DemoSeedContext, register_demo_seed_extension
from .pipeline_service import ensure_workspace_pipeline, get_ordered_pipeline_stages
from .ticket_status_service import ensure_workspace_ticket_statuses

TICKET_EXTENSION_NAME = 'sprint4_tickets'
PIPELINE_EXTENSION_NAME = 'sprint4_pipelines'
ACTIVITIES_VIEWS_EXTENSION_NAME = 'sprint4_activities_views'

SECONDARY_PIPELINE_NAME = 'Renewals & Expansion'

_SECONDARY_STAGE_SPECS: tuple[tuple[str, str, str], ...] = (
    ('Upcoming Renewal', PipelineStage.TONE_INFO, PipelineStage.OUTCOME_OPEN),
    ('Terms Review', PipelineStage.TONE_INDIGO, PipelineStage.OUTCOME_OPEN),
    ('Renewal Proposal', PipelineStage.TONE_VIOLET, PipelineStage.OUTCOME_OPEN),
    ('Renewed', PipelineStage.TONE_TEAL, PipelineStage.OUTCOME_WON),
    ('Churned', PipelineStage.TONE_DANGER, PipelineStage.OUTCOME_LOST),
)


def _ensure_audit_entry(
    *,
    workspace,
    object_type: str,
    object_id,
    record_label: str,
    action: str,
    field_name: str,
    previous_value,
    new_value,
    actor_user,
    record=None,
    created_at=None,
) -> None:
    str_id = '' if object_id is None else str(object_id)[:64]
    lookup = {
        'workspace': workspace,
        'object_type': object_type,
        'object_id': str_id,
        'action': action,
        'field_name': field_name,
    }
    if previous_value is None:
        lookup['previous_value__isnull'] = True
    else:
        lookup['previous_value'] = previous_value
    if new_value is None:
        lookup['new_value__isnull'] = True
    else:
        lookup['new_value'] = new_value

    if AuditLog.objects.filter(**lookup).exists():
        return
    record_audit_event(
        workspace=workspace,
        object_type=object_type,
        object_id=str_id,
        record_label=record_label,
        action=action,
        field_name=field_name,
        previous_value=previous_value,
        new_value=new_value,
        actor_kind=AuditLog.ACTOR_KIND_PERSON,
        actor_user=actor_user,
        record=record,
        created_at=created_at,
    )


def _custom_ticket_status_spec(pack_key: str) -> tuple[str, str]:
    if pack_key == 'healthcare_wellness':
        return ('Awaiting Authorization', PipelineStage.TONE_ORANGE)
    if pack_key == 'financial_services':
        return ('Compliance Review', PipelineStage.TONE_VIOLET)
    return ('Escalated', PipelineStage.TONE_ORANGE)


def seed_sprint4_tickets(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently seed a pack-tailored custom TicketStatus and Tickets covering all 6 statuses."""
    ws = ctx.workspace
    if 'ticket' not in ctx.enabled_tables:
        return {'ticket_statuses': 0, 'tickets': 0}

    owner = ctx.owner
    staff = ctx.staff
    now = timezone.now()
    pack_key = ctx.business_type.key

    statuses = list(ensure_workspace_ticket_statuses(ws, require_enabled=False))
    custom_name, custom_tone = _custom_ticket_status_spec(pack_key)

    created_statuses = 0
    custom_status = next((s for s in statuses if s.name.lower() == custom_name.lower()), None)
    if custom_status is None:
        # Insert before Resolved/Closed so open workflow progression remains natural.
        open_statuses = [s for s in statuses if not s.is_closed]
        closed_statuses = [s for s in statuses if s.is_closed]
        insert_pos = len(open_statuses) + 1
        for idx, closed_s in enumerate(closed_statuses, start=insert_pos + 1):
            if closed_s.position != idx:
                closed_s.position = idx
                closed_s.save(update_fields=['position', 'updated_at'])
        custom_status = TicketStatus.objects.create(
            workspace=ws,
            name=custom_name,
            position=insert_pos,
            tone=custom_tone,
            is_closed=False,
        )
        created_statuses += 1
        _ensure_audit_entry(
            workspace=ws,
            object_type='ticket_status',
            object_id=custom_status.id,
            record_label=custom_status.name,
            action=AuditLog.ACTION_CREATE,
            field_name='name',
            previous_value=None,
            new_value=custom_status.name,
            actor_user=owner,
            created_at=now - timedelta(days=15),
        )
        statuses = list(TicketStatus.objects.filter(workspace=ws).order_by('position', 'id'))

    statuses_by_lower = {s.name.lower(): s for s in statuses}
    accounts = ctx.accounts
    contacts = ctx.contacts

    def _acct(idx: int):
        return accounts[idx % len(accounts)] if accounts else None

    def _cont(idx: int):
        acc = _acct(idx)
        if acc is not None:
            for c in contacts:
                if c.account_id == acc.id:
                    return c
        return contacts[idx % len(contacts)] if contacts else None

    if pack_key == 'healthcare_wellness':
        extra_specs = (
            (
                'New intake registration form check for Mariama Alhassan',
                'New',
                'Normal',
                0,
                0,
                'Patient requested confirmation of updated emergency contact and corporate sponsor details.',
            ),
            (
                'Awaiting Labadi HMO authorization for physiotherapy package',
                custom_name,
                'High',
                1,
                1,
                'Corporate wellness coordinator following up with insurer on pre-authorization reference.',
            ),
            (
                'Closed corporate wellness attendance summary request',
                'Closed',
                'Low',
                2,
                3,
                'Attendance clearance letter delivered and signed off by front desk.',
            ),
        )
    else:
        acc0_name = accounts[0].name if accounts else ws.name
        acc1_name = accounts[1].name if len(accounts) > 1 else acc0_name
        extra_specs = (
            (
                f'New onboarding access request — {acc0_name}',
                'New',
                'Normal',
                0,
                0,
                'Initial portal setup and primary contact verification logged for QA.',
            ),
            (
                f'{custom_name}: Priority SLA review for {acc1_name}',
                custom_name,
                'High',
                1,
                1,
                'Flagged for senior team review to confirm response deadline and deliverables.',
            ),
            (
                f'Closed quarterly billing query — {acc0_name}',
                'Closed',
                'Low',
                0,
                0,
                'Confirmed statement totals and archived resolved support thread.',
            ),
        )

    created_tickets = 0
    for idx, (title, status_name, priority, acct_idx, con_idx, desc) in enumerate(extra_specs):
        status_obj = statuses_by_lower.get(status_name.lower())
        if status_obj is None:
            continue
        ticket, t_created = Ticket.objects.get_or_create(
            workspace=ws,
            title=title,
            defaults={
                'ticket_status': status_obj,
                'status': status_obj.name,
                'priority': priority,
                'account': _acct(acct_idx),
                'contact': _cont(con_idx),
                'assignee': owner if idx % 2 == 0 else staff,
                'description': desc,
                'owner': owner if idx % 2 == 0 else staff,
                'created_by': owner,
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            },
        )
        if not any(t.id == ticket.id for t in ctx.tickets):
            ctx.tickets.append(ticket)
        if t_created:
            created_tickets += 1
            _ensure_audit_entry(
                workspace=ws,
                object_type='ticket',
                object_id=ticket.id,
                record_label=ticket.title,
                action=AuditLog.ACTION_CREATE,
                field_name='record',
                previous_value=None,
                new_value=ticket.title,
                actor_user=owner,
                record=ticket,
                created_at=now - timedelta(days=4 - idx),
            )
            if status_obj.name != 'New':
                _ensure_audit_entry(
                    workspace=ws,
                    object_type='ticket',
                    object_id=ticket.id,
                    record_label=ticket.title,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='status',
                    previous_value='New',
                    new_value=status_obj.name,
                    actor_user=staff,
                    record=ticket,
                    created_at=now - timedelta(days=max(1, 3 - idx)),
                )

    return {
        'ticket_statuses': created_statuses,
        'tickets': created_tickets,
    }


def seed_sprint4_pipelines(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently backfill closed_at/close_reason on closed deals and seed Renewals & Expansion pipeline."""
    ws = ctx.workspace
    if 'deal' not in ctx.enabled_tables:
        return {'pipelines': 0, 'pipeline_stages': 0, 'deals': 0}

    owner = ctx.owner
    staff = ctx.staff
    now = timezone.now()
    today = timezone.localdate(now)

    default_pipeline = ensure_workspace_pipeline(ws, require_enabled=False)
    if default_pipeline is None:
        return {'pipelines': 0, 'pipeline_stages': 0, 'deals': 0}

    # 1. Ensure closed deals on the default pipeline have realistic closed_at, close_reason, and cycle duration.
    for deal in Deal.objects.filter(workspace=ws, pipeline=default_pipeline).select_related('pipeline_stage'):
        outcome = (
            deal.pipeline_stage.outcome
            if deal.pipeline_stage_id and deal.pipeline_stage
            else PipelineStage.STARTER_STAGE_OUTCOMES.get((deal.stage or '').strip().lower(), PipelineStage.OUTCOME_OPEN)
        )
        if outcome in (PipelineStage.OUTCOME_WON, PipelineStage.OUTCOME_LOST) and deal.closed_at is None:
            is_won = outcome == PipelineStage.OUTCOME_WON
            created_dt = now - timedelta(days=26 if is_won else 31)
            closed_dt = now - timedelta(days=6 if is_won else 11)
            reason = (
                'Competitive GHS pricing & fast Accra deployment'
                if is_won
                else 'Budget deferred to next quarter'
            )
            Deal.objects.filter(pk=deal.pk).update(
                created_at=created_dt,
                closed_at=closed_dt,
                close_reason=deal.close_reason or reason,
            )

    # 2. Create secondary "Renewals & Expansion" pipeline with customized outcome stages.
    created_pipelines = 0
    created_stages = 0
    secondary_pipeline = Pipeline.objects.filter(
        workspace=ws,
        name__iexact=SECONDARY_PIPELINE_NAME,
    ).first()
    if secondary_pipeline is None:
        secondary_pipeline = Pipeline.objects.create(
            workspace=ws,
            name=SECONDARY_PIPELINE_NAME,
            is_default=False,
        )
        created_pipelines += 1
        _ensure_audit_entry(
            workspace=ws,
            object_type='pipeline',
            object_id=secondary_pipeline.id,
            record_label=secondary_pipeline.name,
            action=AuditLog.ACTION_CREATE,
            field_name='name',
            previous_value=None,
            new_value=secondary_pipeline.name,
            actor_user=owner,
            created_at=now - timedelta(days=18),
        )

    existing_stages = list(get_ordered_pipeline_stages(ws, pipeline_id=secondary_pipeline.id, require_enabled=False))
    if not existing_stages:
        for pos, (stage_name, tone, outcome) in enumerate(_SECONDARY_STAGE_SPECS, start=1):
            st = PipelineStage.objects.create(
                pipeline=secondary_pipeline,
                workspace=ws,
                name=stage_name,
                position=pos,
                tone=tone,
                outcome=outcome,
            )
            existing_stages.append(st)
            created_stages += 1

    stages_by_lower = {s.name.lower(): s for s in existing_stages}
    accounts = ctx.accounts
    contacts = ctx.contacts

    def _acct(idx: int):
        return accounts[idx % len(accounts)] if accounts else None

    def _cont(idx: int):
        acc = _acct(idx)
        if acc is not None:
            for c in contacts:
                if c.account_id == acc.id:
                    return c
        return contacts[idx % len(contacts)] if contacts else None

    acc0 = _acct(0).name if accounts else ws.name
    acc1 = _acct(1).name if len(accounts) > 1 else acc0
    acc2 = _acct(2).name if len(accounts) > 2 else acc0

    renewal_deals = (
        (
            f'{acc0} — Multi-Site Renewal Uplift',
            'Upcoming Renewal',
            Decimal('38500.00'),
            40,
            24,
            Decimal('9200.00'),
            0,
            None,
            '',
        ),
        (
            f'{acc1} — Annual SLA Terms Expansion',
            'Terms Review',
            Decimal('54000.00'),
            65,
            14,
            Decimal('14100.00'),
            1,
            None,
            '',
        ),
        (
            f'{acc2} — Premium Tier Upgrade Proposal',
            'Renewal Proposal',
            Decimal('72000.00'),
            80,
            9,
            Decimal('19500.00'),
            2,
            None,
            '',
        ),
        (
            f'{acc0} — Q1 Priority Support Renewal',
            'Renewed',
            Decimal('46000.00'),
            100,
            -4,
            Decimal('12800.00'),
            0,
            -4,
            'Multi-year SLA discount agreed',
        ),
        (
            f'{acc1} — Legacy Branch Add-On',
            'Churned',
            Decimal('18000.00'),
            0,
            -9,
            Decimal('4100.00'),
            1,
            -9,
            'Consolidated into headquarters contract',
        ),
    )

    created_deals = 0
    for idx, (
        title,
        stage_name,
        amount,
        win_prob,
        close_offset,
        margin,
        acct_idx,
        closed_offset,
        close_reason,
    ) in enumerate(renewal_deals):
        stage_obj = stages_by_lower.get(stage_name.lower()) or existing_stages[0]
        deal, d_created = Deal.objects.get_or_create(
            workspace=ws,
            title=title,
            defaults={
                'pipeline': secondary_pipeline,
                'pipeline_stage': stage_obj,
                'stage': stage_obj.name,
                'account': _acct(acct_idx),
                'contact': _cont(acct_idx),
                'amount': amount,
                'target_close_date': today + timedelta(days=close_offset),
                'closed_at': (now + timedelta(days=closed_offset)) if closed_offset is not None else None,
                'close_reason': close_reason,
                'win_probability': win_prob,
                'estimated_margin': margin,
                'notes': f'Seeded renewal pipeline deal in {stage_obj.name}.',
                'owner': owner if idx % 2 == 0 else staff,
                'created_by': owner,
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            },
        )
        if not any(d.id == deal.id for d in ctx.deals):
            ctx.deals.append(deal)
        if d_created:
            created_deals += 1
            if closed_offset is not None:
                Deal.objects.filter(pk=deal.pk).update(
                    created_at=now + timedelta(days=closed_offset - 19),
                )
            _ensure_audit_entry(
                workspace=ws,
                object_type='deal',
                object_id=deal.id,
                record_label=deal.title,
                action=AuditLog.ACTION_CREATE,
                field_name='record',
                previous_value=None,
                new_value=deal.title,
                actor_user=owner,
                record=deal,
                created_at=now - timedelta(days=12),
            )

    return {
        'pipelines': created_pipelines,
        'pipeline_stages': created_stages,
        'deals': created_deals,
    }


def _seed_today_agenda_items(ctx: DemoSeedContext, now) -> tuple[int, int]:
    ws = ctx.workspace
    owner = ctx.owner
    staff = ctx.staff
    contacts = ctx.contacts
    created_appts = 0
    created_visits = 0

    if 'appointment' in ctx.enabled_tables and contacts:
        appt_title = (
            f'Same-day intake consultation — {contacts[0].name}'
            if ctx.business_type.key == 'healthcare_wellness'
            else f'Same-day check-in with {contacts[0].name}'
        )
        appt_dt = now.replace(hour=14, minute=0, second=0, microsecond=0)
        appt, created = Appointment.objects.get_or_create(
            workspace=ws,
            title=appt_title,
            defaults={
                'scheduled_at': appt_dt,
                'status': 'Confirmed',
                'assignee': owner,
                'contact': contacts[0],
                'notes': 'Same-day scheduled slot for Day/Week Agenda QA verification.',
                'owner': owner,
                'created_by': owner,
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            },
        )
        if created:
            created_appts += 1
            ctx.appointments.append(appt)

    if 'visit' in ctx.enabled_tables and contacts:
        visit_reason = 'Same-day wellness check-in & schedule review'
        visit_dt = now.replace(hour=11, minute=15, second=0, microsecond=0)
        visit, created = Visit.objects.get_or_create(
            workspace=ws,
            contact=contacts[0],
            reason=visit_reason,
            defaults={
                'date': visit_dt,
                'notes': 'Confirmed attendance, contact preferences, and upcoming clinic schedule.',
                'follow_up': 'Confirm next monthly review slot before Friday.',
                'assignee': staff,
                'owner': owner,
                'created_by': owner,
                'visibility': WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            },
        )
        if created:
            created_visits += 1
            ctx.visits.append(visit)

    return created_appts, created_visits


def _seed_cross_object_activities(ctx: DemoSeedContext, now) -> int:
    ws = ctx.workspace
    owner = ctx.owner
    staff = ctx.staff
    coordinator = ctx.coordinator
    share_role = ctx.custom_role or ctx.staff_role
    enabled = ctx.enabled_tables

    specs: list[tuple[str, int, str, str, object, bool, object, str, object]] = []

    if 'invoice' in enabled:
        inv = Invoice.objects.filter(workspace=ws).order_by('id').first()
        if inv is not None:
            specs.append((
                'invoice',
                inv.id,
                Activity.TYPE_TASK,
                f'Confirm GHS payment remittance for {inv.invoice_number}.',
                now + timedelta(days=1),
                False,
                owner,
                WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                None,
            ))

    if 'contract' in enabled:
        ctr = Contract.objects.filter(workspace=ws).order_by('id').first()
        if ctr is not None:
            specs.append((
                'contract',
                ctr.id,
                Activity.TYPE_CALL,
                f'Renewal terms call regarding {ctr.title}.',
                now - timedelta(days=2),
                True,
                staff,
                WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                None,
            ))

    if 'customer_subscription' in enabled:
        sub = CustomerSubscription.objects.filter(workspace=ws).order_by('id').first()
        if sub is not None:
            specs.append((
                'customer_subscription',
                sub.id,
                Activity.TYPE_TASK,
                f'Review upcoming billing cycle for {sub.account_name} ({sub.product_name}).',
                now + timedelta(days=2),
                False,
                staff,
                WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                None,
            ))

    if 'policy' in enabled:
        pol = Policy.objects.filter(workspace=ws).order_by('id').first()
        if pol is not None:
            specs.append((
                'policy',
                pol.id,
                Activity.TYPE_MEETING,
                f'Schedule annual coverage review for {pol.product_name}.',
                now + timedelta(days=4),
                False,
                owner,
                WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                None,
            ))

    if 'ticket' in enabled:
        tck = Ticket.objects.filter(workspace=ws).order_by('-id').first()
        if tck is not None:
            specs.append((
                'ticket',
                tck.id,
                Activity.TYPE_TASK,
                f'Confirm final resolution with customer for: {tck.title}.',
                now - timedelta(hours=6),
                False,
                coordinator or staff,
                WorkspaceRecordBase.VISIBILITY_ROLE,
                share_role,
            ))

    if 'deal' in enabled:
        dl = Deal.objects.filter(workspace=ws).order_by('-id').first()
        if dl is not None:
            specs.append((
                'deal',
                dl.id,
                Activity.TYPE_NOTE,
                f'Captured executive stakeholder feedback on {dl.title}.',
                None,
                False,
                owner,
                WorkspaceRecordBase.VISIBILITY_OWNER,
                None,
            ))

    if ctx.contacts:
        specs.append((
            'contact',
            ctx.contacts[0].id,
            Activity.TYPE_TASK,
            f'Send updated GHS service brochure to {ctx.contacts[0].name}.',
            now + timedelta(days=5),
            False,
            owner,
            WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            None,
        ))

    created_count = 0
    for target_type, target_id, act_type, summary, due_at, is_completed, assignee, vis, s_role in specs:
        # Never attach activities to campaigns (preserves S4.2 no-activity invariant).
        if target_type == 'campaign':
            continue
        _, created = Activity.objects.get_or_create(
            workspace=ws,
            target_object_type=target_type,
            target_object_id=target_id,
            activity_type=act_type,
            summary=summary,
            defaults={
                'due_at': due_at,
                'is_completed': is_completed,
                'assignee': assignee,
                'owner': assignee,
                'created_by': owner,
                'visibility': vis,
                'shared_role': s_role,
            },
        )
        if created:
            created_count += 1

    return created_count


def _seed_saved_views(ctx: DemoSeedContext) -> int:
    ws = ctx.workspace
    owner = ctx.owner
    staff = ctx.staff
    enabled = ctx.enabled_tables

    view_specs: list[tuple[str, str, object, list[str], dict, str, str, bool, bool]] = [
        (
            'account',
            'Accra & Tema Accounts',
            owner,
            ['name', 'city', 'phone', 'email', 'contacts'],
            {'city': 'Accra'},
            'name',
            SavedView.SORT_ASC,
            True,
            False,
        ),
        (
            'contact',
            'SMS-Consented List',
            staff,
            ['name', 'account', 'title', 'phone', 'consent'],
            {},
            'name',
            SavedView.SORT_ASC,
            False,
            False,
        ),
        (
            'activity',
            'Open Tasks Queue',
            owner,
            ['activity_type', 'summary', 'parent', 'assignee', 'due_at'],
            {'activity_type': 'task', 'is_completed': 'false'},
            'due_at',
            SavedView.SORT_ASC,
            True,
            False,
        ),
    ]

    if 'deal' in enabled:
        view_specs.extend([
            (
                'deal',
                'High-Value Pipeline',
                owner,
                ['title', 'account', 'pipeline', 'stage', 'amount', 'estimated_margin', 'target_close_date'],
                {},
                'amount',
                SavedView.SORT_DESC,
                True,
                True,
            ),
            (
                'deal',
                'My Closing Soon',
                staff,
                ['title', 'stage', 'amount', 'target_close_date'],
                {},
                'target_close_date',
                SavedView.SORT_ASC,
                False,
                False,
            ),
        ])

    if 'ticket' in enabled:
        view_specs.extend([
            (
                'ticket',
                'Priority Support Queue',
                owner,
                ['title', 'status', 'priority', 'linked', 'assignee'],
                {},
                'priority',
                SavedView.SORT_ASC,
                True,
                True,
            ),
            (
                'ticket',
                'High Priority Triage',
                staff,
                ['title', 'status', 'priority', 'assignee'],
                {'priority': 'High'},
                'created_at',
                SavedView.SORT_DESC,
                False,
                False,
            ),
        ])

    if 'campaign' in enabled:
        view_specs.append((
            'campaign',
            'Planned & Draft Outreach',
            owner,
            ['name', 'channel', 'schedule', 'members', 'status'],
            {},
            'start_date',
            SavedView.SORT_ASC,
            True,
            False,
        ))

    if 'visit' in enabled:
        view_specs.append((
            'visit',
            'Recent Patient Visits',
            owner,
            ['reason', 'date', 'contact', 'follow_up', 'assignee'],
            {},
            'date',
            SavedView.SORT_DESC,
            True,
            False,
        ))

    if 'appointment' in enabled:
        view_specs.append((
            'appointment',
            'Confirmed Schedule',
            staff,
            ['title', 'scheduled_at', 'status', 'contact', 'assignee'],
            {'status': 'Confirmed'},
            'scheduled_at',
            SavedView.SORT_ASC,
            False,
            False,
        ))

    if 'invoice' in enabled:
        view_specs.append((
            'invoice',
            'Receivables Watchlist',
            owner,
            ['invoice_number', 'account', 'issue_date', 'due_date', 'total', 'paid', 'status'],
            {},
            'due_date',
            SavedView.SORT_ASC,
            True,
            False,
        ))

    if 'contract' in enabled:
        view_specs.append((
            'contract',
            'Active & Renewing Contracts',
            owner,
            ['title', 'account', 'status', 'start_date', 'end_date', 'renewal_date', 'value'],
            {},
            'renewal_date',
            SavedView.SORT_ASC,
            True,
            False,
        ))

    if 'policy' in enabled:
        view_specs.append((
            'policy',
            'Policy Renewal Schedule',
            owner,
            ['policy_number', 'title', 'product', 'status', 'renewal_date', 'premium'],
            {},
            'renewal_date',
            SavedView.SORT_ASC,
            True,
            False,
        ))

    created_views = 0
    for obj_key, name, creator, cols, filters, sort_by, sort_dir, is_shared, want_default in view_specs:
        existing = SavedView.objects.filter(
            workspace=ws,
            object_key=obj_key,
            created_by=creator,
            name=name,
        ).first()
        if existing is not None:
            continue
        effective_default = bool(
            want_default
            and not SavedView.objects.filter(
                workspace=ws,
                object_key=obj_key,
                created_by=creator,
                is_default=True,
            ).exists()
        )
        SavedView.objects.create(
            workspace=ws,
            created_by=creator,
            object_key=obj_key,
            name=name,
            columns=cols,
            filters=filters,
            sort_by=sort_by,
            sort_dir=sort_dir,
            is_shared=is_shared,
            is_default=effective_default,
        )
        created_views += 1

    return created_views


def seed_sprint4_activities_and_views(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently seed same-day agenda items, cross-object activities, and personal/shared SavedViews."""
    now = timezone.now()
    created_appts, created_visits = _seed_today_agenda_items(ctx, now)
    created_activities = _seed_cross_object_activities(ctx, now)
    created_views = _seed_saved_views(ctx)
    return {
        'appointments_today': created_appts,
        'visits_today': created_visits,
        'activities': created_activities,
        'saved_views': created_views,
    }


def register_sprint4_pre_tag_extensions() -> None:
    """Register Sprint 4 Ticket and Pipeline extensions before Campaign/Tag extensions."""
    register_demo_seed_extension(TICKET_EXTENSION_NAME, seed_sprint4_tickets)
    register_demo_seed_extension(PIPELINE_EXTENSION_NAME, seed_sprint4_pipelines)


def register_sprint4_post_tag_extensions() -> None:
    """Register Sprint 4 Activities/Agenda/SavedView extensions after Tag seeding."""
    register_demo_seed_extension(ACTIVITIES_VIEWS_EXTENSION_NAME, seed_sprint4_activities_and_views)


def register_sprint4_seed_extensions() -> None:
    """Register all Sprint 4 demo seed extensions in deterministic order."""
    register_sprint4_pre_tag_extensions()
    register_sprint4_post_tag_extensions()
