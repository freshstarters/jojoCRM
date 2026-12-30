from django.db import models
from django.utils import timezone


class AutomationRule(models.Model):
    """Workspace-scoped if/else automation rule gated by the automations role switch."""

    VISIBILITY_WORKSPACE = 'workspace'
    VISIBILITY_ROLE = 'role'
    VISIBILITY_OWNER = 'owner'
    VISIBILITY_CHOICES = [
        (VISIBILITY_WORKSPACE, 'Whole workspace'),
        (VISIBILITY_ROLE, 'Role'),
        (VISIBILITY_OWNER, 'Owner only'),
    ]

    TRIGGER_RECORD_CREATED = 'record_created'
    TRIGGER_RECORD_UPDATED = 'record_updated'
    TRIGGER_FIELD_CHANGED = 'field_changed'
    TRIGGER_DATE_OFFSET = 'date_offset'
    TRIGGER_LOW_STOCK = 'low_stock'
    TRIGGER_DAILY_SCHEDULE = 'daily_schedule'
    TRIGGER_CHOICES = [
        (TRIGGER_RECORD_CREATED, 'Record created'),
        (TRIGGER_RECORD_UPDATED, 'Record updated'),
        (TRIGGER_FIELD_CHANGED, 'Field changed'),
        (TRIGGER_DATE_OFFSET, 'Date-field offset'),
        (TRIGGER_LOW_STOCK, 'Low-stock reorder threshold'),
        (TRIGGER_DAILY_SCHEDULE, 'Daily schedule'),
    ]

    MATCH_ALL = 'all'
    MATCH_ANY = 'any'
    MATCH_CHOICES = [
        (MATCH_ALL, 'All conditions (AND)'),
        (MATCH_ANY, 'Any condition (OR)'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='automation_rules',
    )
    owner = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='owned_automation_rules',
    )
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_automation_rules',
    )
    updated_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='updated_automation_rules',
    )
    visibility = models.CharField(
        max_length=20,
        choices=VISIBILITY_CHOICES,
        default=VISIBILITY_WORKSPACE,
    )
    shared_role = models.ForeignKey(
        'mainapp.Role',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='shared_automation_rules',
    )
    run_as_is_owner = models.BooleanField(default=False)
    run_as_role = models.ForeignKey(
        'mainapp.Role',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='automation_rules_run_as',
    )
    name = models.CharField(max_length=160)
    description = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=True)
    trigger_type = models.CharField(max_length=32, choices=TRIGGER_CHOICES)
    trigger_object_key = models.CharField(max_length=80, blank=True, default='')
    trigger_config = models.JSONField(default=dict, blank=True)
    condition_match = models.CharField(
        max_length=8,
        choices=MATCH_CHOICES,
        default=MATCH_ALL,
    )
    conditions = models.JSONField(default=list, blank=True)
    if_actions = models.JSONField(default=list, blank=True)
    else_actions = models.JSONField(default=list, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_run_status = models.CharField(max_length=24, blank=True, default='')
    run_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'is_active', 'trigger_type']),
            models.Index(fields=['workspace', 'trigger_object_key']),
        ]

    def __str__(self) -> str:
        return f'{self.name} ({self.trigger_type})'


class AutomationExecution(models.Model):
    """Per-run execution and refusal history for an AutomationRule."""

    BRANCH_IF = 'if'
    BRANCH_ELSE = 'else'
    BRANCH_NONE = 'none'
    BRANCH_CHOICES = [
        (BRANCH_IF, 'If'),
        (BRANCH_ELSE, 'Else'),
        (BRANCH_NONE, 'None'),
    ]

    STATUS_SUCCESS = 'success'
    STATUS_PARTIAL_ERROR = 'partial_error'
    STATUS_FAILED = 'failed'
    STATUS_REFUSED = 'refused'
    STATUS_CHOICES = [
        (STATUS_SUCCESS, 'Success'),
        (STATUS_PARTIAL_ERROR, 'Partial error'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_REFUSED, 'Refused'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='automation_executions',
    )
    rule = models.ForeignKey(
        AutomationRule,
        on_delete=models.CASCADE,
        related_name='executions',
    )
    triggered_at = models.DateTimeField(default=timezone.now)
    trigger_type = models.CharField(max_length=32)
    trigger_object_type = models.CharField(max_length=80, blank=True, default='')
    trigger_object_id = models.PositiveBigIntegerField(null=True, blank=True)
    trigger_record_label = models.CharField(max_length=255, blank=True, default='')
    schedule_dedupe_key = models.CharField(max_length=160, blank=True, default='', db_index=True)
    matched_branch = models.CharField(
        max_length=12,
        choices=BRANCH_CHOICES,
        default=BRANCH_NONE,
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_SUCCESS,
    )
    action_results = models.JSONField(default=list, blank=True)
    error_message = models.TextField(blank=True, default='')
    agent_refusal = models.TextField(blank=True, default='')
    duration_ms = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-triggered_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'rule', '-triggered_at']),
            models.Index(fields=['rule', 'schedule_dedupe_key']),
        ]

    def __str__(self) -> str:
        return f'Execution #{self.pk} ({self.rule_id}: {self.matched_branch}/{self.status})'


class InAppNotification(models.Model):
    """Persistent in-app notification delivered to a workspace user."""

    CATEGORY_AUTOMATION = 'automation'
    CATEGORY_SYSTEM = 'system'
    CATEGORY_BILLING = 'billing'
    CATEGORY_CHOICES = [
        (CATEGORY_AUTOMATION, 'Automation'),
        (CATEGORY_SYSTEM, 'System'),
        (CATEGORY_BILLING, 'Billing'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='in_app_notifications',
    )
    recipient = models.ForeignKey(
        'mainapp.User',
        on_delete=models.CASCADE,
        related_name='in_app_notifications',
    )
    automation_rule = models.ForeignKey(
        AutomationRule,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='notifications',
    )
    automation_execution = models.ForeignKey(
        AutomationExecution,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='notifications',
    )
    category = models.CharField(
        max_length=24,
        choices=CATEGORY_CHOICES,
        default=CATEGORY_AUTOMATION,
    )
    title = models.CharField(max_length=180)
    message = models.TextField(blank=True, default='')
    target_object_type = models.CharField(max_length=80, blank=True, default='')
    target_object_id = models.PositiveBigIntegerField(null=True, blank=True)
    target_label = models.CharField(max_length=255, blank=True, default='')
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    is_dismissed = models.BooleanField(default=False)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'recipient', 'is_dismissed', 'is_read']),
        ]

    def __str__(self) -> str:
        return f'{self.title} -> {self.recipient_id}'


class UserNotificationPreference(models.Model):
    """Per-user reminder toggles and lead-time windows for the notification center."""

    ALLOWED_LEAD_DAYS = (7, 14, 30)
    ALLOWED_SUBSCRIPTION_DAYS = (0, 7, 14, 30)

    user = models.OneToOneField(
        'mainapp.User',
        on_delete=models.CASCADE,
        related_name='notification_preference',
    )
    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='user_notification_preferences',
    )
    overdue_tasks_enabled = models.BooleanField(default=True)
    upcoming_appointments_enabled = models.BooleanField(default=True)
    upcoming_appointments_days = models.PositiveSmallIntegerField(default=7)
    visit_followups_enabled = models.BooleanField(default=True)
    expiring_contracts_enabled = models.BooleanField(default=True)
    expiring_contracts_days = models.PositiveSmallIntegerField(default=30)
    policy_renewals_enabled = models.BooleanField(default=True)
    policy_renewals_days = models.PositiveSmallIntegerField(default=30)
    due_subscriptions_enabled = models.BooleanField(default=True)
    due_subscriptions_days = models.PositiveSmallIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f'Notification preferences for user {self.user_id}'


class ReminderDismissal(models.Model):
    """Per-user persisted dismiss/snooze acknowledgement for computed notification reminders."""

    ACTION_DISMISSED = 'dismissed'
    ACTION_SNOOZED = 'snoozed'
    ACTION_CHOICES = [
        (ACTION_DISMISSED, 'Dismissed'),
        (ACTION_SNOOZED, 'Snoozed'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='reminder_dismissals',
    )
    user = models.ForeignKey(
        'mainapp.User',
        on_delete=models.CASCADE,
        related_name='reminder_dismissals',
    )
    reminder_id = models.CharField(max_length=128)
    due_date_key = models.CharField(max_length=32, blank=True, default='')
    action = models.CharField(max_length=16, choices=ACTION_CHOICES, default=ACTION_DISMISSED)
    snoozed_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'user', 'reminder_id'],
                name='unique_reminder_dismissal_per_user',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'user'], name='idx_rem_dis_ws_user'),
        ]

    def __str__(self) -> str:
        return f'{self.reminder_id} ({self.action}) for user {self.user_id}'
