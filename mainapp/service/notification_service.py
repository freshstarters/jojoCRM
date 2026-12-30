from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..models import (
    Activity,
    Appointment,
    Contract,
    CustomerSubscription,
    InAppNotification,
    MailboxConnection,
    Policy,
    UserNotificationPreference,
    Visit,
    WorkspaceTable,
)
from .role_service import (
    FIELD_RIGHT_HIDDEN,
    build_record_visibility_q,
    get_user_field_rights,
    user_has_object_right,
)

MAX_IN_APP_NOTIFICATIONS = 50
MAX_REMINDERS_PER_CATEGORY = 15


def get_or_create_notification_preferences(user, workspace) -> UserNotificationPreference:
    pref, created = UserNotificationPreference.objects.get_or_create(
        user=user,
        defaults={'workspace': workspace},
    )
    if not created and pref.workspace_id != workspace.id:
        pref.workspace = workspace
        pref.save(update_fields=['workspace', 'updated_at'])
    return pref


def serialize_notification_preferences(pref: UserNotificationPreference) -> dict:
    return {
        'overdue_tasks_enabled': bool(pref.overdue_tasks_enabled),
        'upcoming_appointments_enabled': bool(pref.upcoming_appointments_enabled),
        'upcoming_appointments_days': int(pref.upcoming_appointments_days),
        'visit_followups_enabled': bool(pref.visit_followups_enabled),
        'expiring_contracts_enabled': bool(pref.expiring_contracts_enabled),
        'expiring_contracts_days': int(pref.expiring_contracts_days),
        'policy_renewals_enabled': bool(pref.policy_renewals_enabled),
        'policy_renewals_days': int(pref.policy_renewals_days),
        'due_subscriptions_enabled': bool(pref.due_subscriptions_enabled),
        'due_subscriptions_days': int(pref.due_subscriptions_days),
        'updated_at': pref.updated_at.isoformat() if pref.updated_at else None,
    }


def _parse_bool_flag(raw, *, field_name: str) -> bool:
    if isinstance(raw, bool):
        return raw
    raise CrmDomainError(f'{field_name} must be a boolean.', status_code=400)


def _parse_window_days(raw, *, field_name: str, allowed: tuple[int, ...]) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise CrmDomainError(f'{field_name} must be an integer.', status_code=400) from exc
    if val not in allowed:
        opts = ', '.join(str(x) for x in allowed)
        raise CrmDomainError(f'{field_name} must be one of: {opts}.', status_code=400)
    return val


def update_notification_preferences(user, workspace, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise CrmDomainError('Request payload must be a JSON object.', status_code=400)

    pref = get_or_create_notification_preferences(user, workspace)
    bool_fields = (
        'overdue_tasks_enabled',
        'upcoming_appointments_enabled',
        'visit_followups_enabled',
        'expiring_contracts_enabled',
        'policy_renewals_enabled',
        'due_subscriptions_enabled',
    )
    for key in bool_fields:
        if key in payload:
            setattr(pref, key, _parse_bool_flag(payload[key], field_name=key))

    lead_day_fields = (
        'upcoming_appointments_days',
        'expiring_contracts_days',
        'policy_renewals_days',
    )
    for key in lead_day_fields:
        if key in payload:
            setattr(
                pref,
                key,
                _parse_window_days(
                    payload[key],
                    field_name=key,
                    allowed=UserNotificationPreference.ALLOWED_LEAD_DAYS,
                ),
            )

    if 'due_subscriptions_days' in payload:
        pref.due_subscriptions_days = _parse_window_days(
            payload['due_subscriptions_days'],
            field_name='due_subscriptions_days',
            allowed=UserNotificationPreference.ALLOWED_SUBSCRIPTION_DAYS,
        )

    pref.save()
    return serialize_notification_preferences(pref)


def serialize_in_app_notification(item: InAppNotification) -> dict:
    return {
        'id': item.id,
        'category': item.category,
        'title': item.title,
        'message': item.message,
        'target_object_type': item.target_object_type,
        'target_object_id': item.target_object_id,
        'target_label': item.target_label,
        'automation_rule_id': item.automation_rule_id,
        'automation_execution_id': item.automation_execution_id,
        'is_read': bool(item.is_read),
        'read_at': item.read_at.isoformat() if item.read_at else None,
        'created_at': item.created_at.isoformat() if item.created_at else None,
    }


def create_in_app_notification(
    *,
    workspace,
    recipient,
    title: str,
    message: str = '',
    category: str = InAppNotification.CATEGORY_AUTOMATION,
    automation_rule=None,
    automation_execution=None,
    target_object_type: str = '',
    target_object_id: int | None = None,
    target_label: str = '',
) -> InAppNotification:
    return InAppNotification.objects.create(
        workspace=workspace,
        recipient=recipient,
        automation_rule=automation_rule,
        automation_execution=automation_execution,
        category=category,
        title=str(title or '')[:180],
        message=str(message or ''),
        target_object_type=str(target_object_type or '')[:80],
        target_object_id=target_object_id,
        target_label=str(target_label or '')[:255],
    )


def mark_notification_read(user, workspace, notification_id: int) -> dict:
    item = InAppNotification.objects.filter(
        id=notification_id,
        workspace=workspace,
        recipient=user,
        is_dismissed=False,
    ).first()
    if item is None:
        raise CrmDomainError('Notification not found.', status_code=404)
    if not item.is_read:
        item.is_read = True
        item.read_at = timezone.now()
        item.save(update_fields=['is_read', 'read_at'])
    return serialize_in_app_notification(item)


def mark_all_notifications_read(user, workspace) -> dict:
    now = timezone.now()
    updated = InAppNotification.objects.filter(
        workspace=workspace,
        recipient=user,
        is_dismissed=False,
        is_read=False,
    ).update(is_read=True, read_at=now)
    return {'marked_read': updated}


def dismiss_notification(user, workspace, notification_id: int) -> dict:
    item = InAppNotification.objects.filter(
        id=notification_id,
        workspace=workspace,
        recipient=user,
        is_dismissed=False,
    ).first()
    if item is None:
        raise CrmDomainError('Notification not found.', status_code=404)
    now = timezone.now()
    item.is_dismissed = True
    item.dismissed_at = now
    if not item.is_read:
        item.is_read = True
        item.read_at = now
    item.save(update_fields=['is_dismissed', 'dismissed_at', 'is_read', 'read_at'])
    return {'dismissed': True, 'id': item.id}


def _enabled_workspace_tables(workspace) -> set[str]:
    return set(
        WorkspaceTable.objects.filter(workspace=workspace, is_enabled=True).values_list(
            'object_key', flat=True
        )
    )


def _compute_mailbox_alerts(user) -> list[dict]:
    conn = MailboxConnection.objects.filter(
        user=user,
        status=MailboxConnection.STATUS_NEEDS_RECONNECT,
    ).first()
    if conn is None:
        return []
    provider_label = 'Google' if conn.provider == MailboxConnection.PROVIDER_GOOGLE else 'Microsoft'
    detail = (conn.last_sync_error or conn.last_error or '').strip()
    message = (
        f'Your {provider_label} mailbox ({conn.email}) needs reconnection before sending or syncing.'
    )
    if detail:
        message = f'{message} ({detail})'
    return [
        {
            'id': f'mailbox-reconnect-{conn.id}',
            'kind': 'mailbox_needs_reconnect',
            'provider': conn.provider,
            'email': conn.email,
            'title': 'Mailbox reconnect required',
            'message': message,
            'action_pane': 'settings',
            'action_subtab': 'security',
        }
    ]


def _compute_reminders(user, workspace, pref: UserNotificationPreference, *, now=None) -> list[dict]:
    now = now or timezone.now()
    today = now.date()
    enabled_tables = _enabled_workspace_tables(workspace)
    vis_q = build_record_visibility_q(user, workspace)
    reminders: list[dict] = []

    # 1. Assigned overdue Activity tasks
    if (
        pref.overdue_tasks_enabled
        and 'activity' in enabled_tables
        and user_has_object_right(user, workspace, 'activity', 'read')
    ):
        act_rights = get_user_field_rights(user, workspace, 'activity')
        if act_rights.get('due_at') != FIELD_RIGHT_HIDDEN:
            tasks = (
                Activity.objects.filter(
                    vis_q,
                    workspace=workspace,
                    activity_type=Activity.TYPE_TASK,
                    is_completed=False,
                    assignee=user,
                    due_at__isnull=False,
                    due_at__lt=now,
                )
                .order_by('due_at', 'id')[:MAX_REMINDERS_PER_CATEGORY]
            )
            for task in tasks:
                summary = (
                    '(Hidden)'
                    if act_rights.get('summary') == FIELD_RIGHT_HIDDEN
                    else (task.summary or 'Overdue task')
                )
                reminders.append(
                    {
                        'id': f'overdue-task-{task.id}',
                        'category': 'overdue_task',
                        'category_label': 'Overdue task',
                        'title': summary[:120],
                        'subtitle': f"Due {task.due_at.strftime('%Y-%m-%d %H:%M')}",
                        'due_date': task.due_at.isoformat(),
                        'object_type': task.target_object_type or 'activity',
                        'object_id': task.target_object_id or task.id,
                    }
                )

    # 2. Upcoming Appointments
    if (
        pref.upcoming_appointments_enabled
        and 'appointment' in enabled_tables
        and user_has_object_right(user, workspace, 'appointment', 'read')
    ):
        appt_rights = get_user_field_rights(user, workspace, 'appointment')
        if appt_rights.get('scheduled_at') != FIELD_RIGHT_HIDDEN:
            horizon = now + timedelta(days=int(pref.upcoming_appointments_days or 7))
            appts = (
                Appointment.objects.filter(
                    vis_q,
                    workspace=workspace,
                    scheduled_at__gte=now,
                    scheduled_at__lte=horizon,
                )
                .filter(Q(assignee=user) | Q(assignee__isnull=True, owner=user))
                .exclude(status__iexact='Cancelled')
                .exclude(status__iexact='Completed')
                .order_by('scheduled_at', 'id')[:MAX_REMINDERS_PER_CATEGORY]
            )
            for appt in appts:
                title = (
                    f'Appointment #{appt.id}'
                    if appt_rights.get('title') == FIELD_RIGHT_HIDDEN
                    else appt.title
                )
                reminders.append(
                    {
                        'id': f'upcoming-appointment-{appt.id}',
                        'category': 'upcoming_appointment',
                        'category_label': 'Upcoming appointment',
                        'title': title,
                        'subtitle': f"Scheduled {appt.scheduled_at.strftime('%Y-%m-%d %H:%M')}",
                        'due_date': appt.scheduled_at.isoformat(),
                        'object_type': 'appointment',
                        'object_id': appt.id,
                    }
                )

    # 3. Visits flagged with a follow_up
    if (
        pref.visit_followups_enabled
        and 'visit' in enabled_tables
        and user_has_object_right(user, workspace, 'visit', 'read')
    ):
        visit_rights = get_user_field_rights(user, workspace, 'visit')
        if visit_rights.get('follow_up') != FIELD_RIGHT_HIDDEN:
            visits = (
                Visit.objects.select_related('contact')
                .filter(vis_q, workspace=workspace)
                .filter(Q(assignee=user) | Q(assignee__isnull=True, owner=user))
                .exclude(follow_up='')
                .order_by('-date', '-id')[:MAX_REMINDERS_PER_CATEGORY]
            )
            for visit in visits:
                if not (visit.follow_up or '').strip():
                    continue
                contact_name = (
                    f'Visit #{visit.id}'
                    if visit_rights.get('contact') == FIELD_RIGHT_HIDDEN or not visit.contact
                    else visit.contact.name
                )
                reminders.append(
                    {
                        'id': f'visit-followup-{visit.id}',
                        'category': 'visit_followup',
                        'category_label': 'Visit follow-up',
                        'title': contact_name,
                        'subtitle': visit.follow_up.strip()[:140],
                        'due_date': visit.date.isoformat() if visit.date else None,
                        'object_type': 'visit',
                        'object_id': visit.id,
                    }
                )

    # 4. Expiring Contracts
    if (
        pref.expiring_contracts_enabled
        and 'contract' in enabled_tables
        and user_has_object_right(user, workspace, 'contract', 'read')
    ):
        contract_rights = get_user_field_rights(user, workspace, 'contract')
        end_hidden = contract_rights.get('end_date') == FIELD_RIGHT_HIDDEN
        renewal_hidden = contract_rights.get('renewal_date') == FIELD_RIGHT_HIDDEN
        if not (end_hidden and renewal_hidden):
            end_horizon = today + timedelta(days=int(pref.expiring_contracts_days or 30))
            date_q = Q()
            if not end_hidden:
                date_q |= Q(end_date__gte=today, end_date__lte=end_horizon)
            if not renewal_hidden:
                date_q |= Q(renewal_date__gte=today, renewal_date__lte=end_horizon)
            contracts = (
                Contract.objects.filter(vis_q, date_q, workspace=workspace)
                .exclude(status__in=[Contract.STATUS_EXPIRED, Contract.STATUS_TERMINATED])
                .order_by('end_date', 'renewal_date', 'id')[:MAX_REMINDERS_PER_CATEGORY]
            )
            for contract in contracts:
                title = (
                    f'Contract #{contract.id}'
                    if contract_rights.get('title') == FIELD_RIGHT_HIDDEN
                    else contract.title
                )
                visible_end = None if end_hidden else contract.end_date
                visible_renewal = None if renewal_hidden else contract.renewal_date
                if visible_renewal and today <= visible_renewal <= end_horizon:
                    target_date = visible_renewal
                    subtitle = f'Renews {target_date.isoformat()}'
                elif visible_end and today <= visible_end <= end_horizon:
                    target_date = visible_end
                    subtitle = f'Ends {target_date.isoformat()}'
                else:
                    target_date = visible_end or visible_renewal
                    subtitle = f'Due {target_date.isoformat()}' if target_date else 'Expiring soon'
                reminders.append(
                    {
                        'id': f'expiring-contract-{contract.id}',
                        'category': 'expiring_contract',
                        'category_label': 'Expiring contract',
                        'title': title,
                        'subtitle': subtitle,
                        'due_date': target_date.isoformat() if target_date else None,
                        'object_type': 'contract',
                        'object_id': contract.id,
                    }
                )

    # 5. Policies approaching renewal_date
    if (
        pref.policy_renewals_enabled
        and 'policy' in enabled_tables
        and user_has_object_right(user, workspace, 'policy', 'read')
    ):
        policy_rights = get_user_field_rights(user, workspace, 'policy')
        if policy_rights.get('renewal_date') != FIELD_RIGHT_HIDDEN:
            renewal_horizon = today + timedelta(days=int(pref.policy_renewals_days or 30))
            policies = (
                Policy.objects.filter(
                    vis_q,
                    workspace=workspace,
                    renewal_date__gte=today,
                    renewal_date__lte=renewal_horizon,
                )
                .exclude(status__in=[Policy.STATUS_CANCELLED, Policy.STATUS_EXPIRED])
                .order_by('renewal_date', 'id')[:MAX_REMINDERS_PER_CATEGORY]
            )
            for policy in policies:
                title = (
                    f'Policy #{policy.id}'
                    if policy_rights.get('title') == FIELD_RIGHT_HIDDEN
                    else (policy.title or policy.policy_number)
                )
                reminders.append(
                    {
                        'id': f'policy-renewal-{policy.id}',
                        'category': 'policy_renewal',
                        'category_label': 'Policy renewal',
                        'title': title,
                        'subtitle': f'Renewal {policy.renewal_date.isoformat()}',
                        'due_date': policy.renewal_date.isoformat(),
                        'object_type': 'policy',
                        'object_id': policy.id,
                    }
                )

    # 6. Due CustomerSubscriptions (next_billing_date <= today [+ window])
    if (
        pref.due_subscriptions_enabled
        and 'customer_subscription' in enabled_tables
        and user_has_object_right(user, workspace, 'customer_subscription', 'read')
    ):
        sub_rights = get_user_field_rights(user, workspace, 'customer_subscription')
        if sub_rights.get('next_billing_date') != FIELD_RIGHT_HIDDEN:
            sub_horizon = today + timedelta(days=int(pref.due_subscriptions_days or 0))
            subs = (
                CustomerSubscription.objects.select_related('account', 'product')
                .filter(
                    vis_q,
                    workspace=workspace,
                    status=CustomerSubscription.STATUS_ACTIVE,
                    next_billing_date__lte=sub_horizon,
                )
                .order_by('next_billing_date', 'id')[:MAX_REMINDERS_PER_CATEGORY]
            )
            for sub in subs:
                acct_name = (
                    'Account'
                    if sub_rights.get('account') == FIELD_RIGHT_HIDDEN or not sub.account
                    else sub.account.name
                )
                prod_name = (
                    'Subscription'
                    if sub_rights.get('product') == FIELD_RIGHT_HIDDEN or not sub.product
                    else sub.product.name
                )
                reminders.append(
                    {
                        'id': f'due-subscription-{sub.id}',
                        'category': 'due_subscription',
                        'category_label': 'Due subscription',
                        'title': f'{acct_name} — {prod_name}',
                        'subtitle': f'Next billing {sub.next_billing_date.isoformat()}',
                        'due_date': sub.next_billing_date.isoformat(),
                        'object_type': 'customer_subscription',
                        'object_id': sub.id,
                    }
                )

    return reminders


def _filter_acknowledged_reminders(user, workspace, reminders: list[dict], *, now) -> list[dict]:
    if not reminders:
        return []
    from ..models import ReminderDismissal

    ids = [r['id'] for r in reminders if r.get('id')]
    dismissals = {
        d.reminder_id: d
        for d in ReminderDismissal.objects.filter(
            workspace=workspace,
            user=user,
            reminder_id__in=ids,
        )
    }
    if not dismissals:
        return reminders

    kept: list[dict] = []
    for rem in reminders:
        dis = dismissals.get(rem.get('id'))
        if dis is None:
            kept.append(rem)
            continue
        rem_due_key = str(rem.get('due_date') or '')
        if dis.due_date_key != rem_due_key:
            # Record date changed since dismissal/snooze — resurface reminder.
            kept.append(rem)
            continue
        if dis.action == ReminderDismissal.ACTION_DISMISSED:
            continue
        if dis.action == ReminderDismissal.ACTION_SNOOZED and dis.snoozed_until and dis.snoozed_until > now:
            continue
        kept.append(rem)
    return kept


def acknowledge_reminder(user, workspace, payload: dict) -> dict:
    from ..models import ReminderDismissal

    reminder_id = str(payload.get('reminder_id') or '').strip()
    if not reminder_id or len(reminder_id) > 128:
        raise CrmDomainError('Valid reminder_id is required.', status_code=400)

    action = str(payload.get('action') or 'dismiss').strip().lower()
    due_date_key = str(payload.get('due_date') or '').strip()[:32]
    now = timezone.now()

    if action == 'snooze':
        try:
            snooze_days = int(payload.get('snooze_days') or 1)
        except (TypeError, ValueError):
            snooze_days = 1
        snooze_days = max(1, min(snooze_days, 30))
        model_action = ReminderDismissal.ACTION_SNOOZED
        snoozed_until = now + timedelta(days=snooze_days)
    elif action == 'dismiss':
        model_action = ReminderDismissal.ACTION_DISMISSED
        snoozed_until = None
    else:
        raise CrmDomainError('Action must be "dismiss" or "snooze".', status_code=400)

    ReminderDismissal.objects.update_or_create(
        workspace=workspace,
        user=user,
        reminder_id=reminder_id,
        defaults={
            'due_date_key': due_date_key,
            'action': model_action,
            'snoozed_until': snoozed_until,
        },
    )
    return get_notification_center_payload(user, workspace)


def get_notification_center_payload(user, workspace, *, as_of=None) -> dict:
    effective_now = as_of or timezone.now()
    # Lazily emit deduplicated 7d/3d billing expiry notifications for workspace Owners.
    try:
        from .role_service import is_workspace_owner
        from .seat_billing_service import ensure_seat_billing_expiry_notifications

        if is_workspace_owner(user, workspace):
            ensure_seat_billing_expiry_notifications(workspace, now=effective_now)
    except Exception:
        pass

    pref = get_or_create_notification_preferences(user, workspace)
    notifications_qs = InAppNotification.objects.filter(
        workspace=workspace,
        recipient=user,
        is_dismissed=False,
    ).order_by('-created_at', '-id')
    unread_notifications_count = notifications_qs.filter(is_read=False).count()
    notifications = [
        serialize_in_app_notification(item)
        for item in notifications_qs[:MAX_IN_APP_NOTIFICATIONS]
    ]
    mailbox_alerts = _compute_mailbox_alerts(user)
    reminders = _filter_acknowledged_reminders(
        user,
        workspace,
        _compute_reminders(user, workspace, pref, now=effective_now),
        now=effective_now,
    )

    return {
        'notifications': notifications,
        'mailbox_alerts': mailbox_alerts,
        'reminders': reminders,
        'unread_notifications_count': unread_notifications_count,
        'mailbox_alerts_count': len(mailbox_alerts),
        'unread_count': unread_notifications_count + len(mailbox_alerts),
        'reminders_count': len(reminders),
        'preferences': serialize_notification_preferences(pref),
    }
