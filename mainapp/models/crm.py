from decimal import Decimal

from django.db import models
from django.db.models.functions import Lower


class WorkspaceRecordBase(models.Model):
    """Abstract base for tenant-scoped CRM records with ownership and sharing fields."""

    VISIBILITY_WORKSPACE = 'workspace'
    VISIBILITY_ROLE = 'role'
    VISIBILITY_OWNER = 'owner'

    VISIBILITY_CHOICES = [
        (VISIBILITY_WORKSPACE, 'Whole workspace'),
        (VISIBILITY_ROLE, 'Role'),
        (VISIBILITY_OWNER, 'Owner only'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='%(class)s_records',
    )
    owner = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='owned_%(class)s_records',
    )
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_%(class)s_records',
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
        related_name='shared_%(class)s_records',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Account(WorkspaceRecordBase):
    """Core company or organization record belonging to one workspace."""

    OBJECT_KEY = 'account'

    name = models.CharField(max_length=255)
    city = models.CharField(max_length=120, blank=True, default='')
    phone = models.CharField(max_length=64, blank=True, default='')
    email = models.CharField(max_length=254, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    source_lead = models.ForeignKey(
        'mainapp.Lead',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='converted_accounts',
    )

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'name'], name='acc_ws_name_idx'),
            models.Index(fields=['workspace', '-updated_at'], name='acc_ws_updated_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class Contact(WorkspaceRecordBase):
    """Core person record that may sit on an Account."""

    OBJECT_KEY = 'contact'

    account = models.ForeignKey(
        Account,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='contacts',
    )
    name = models.CharField(max_length=255)
    title = models.CharField(max_length=150, blank=True, default='')
    email = models.CharField(max_length=254, blank=True, default='')
    phone = models.CharField(max_length=64, blank=True, default='')
    sms_consent = models.BooleanField(default=False)
    notes = models.TextField(blank=True, default='')
    source_lead = models.ForeignKey(
        'mainapp.Lead',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='converted_contacts',
    )

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'name'], name='con_ws_name_idx'),
            models.Index(fields=['workspace', 'account'], name='con_ws_account_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class Lead(WorkspaceRecordBase):
    """Pack prospect record kept separate until conversion."""

    OBJECT_KEY = 'lead'
    STATUS_OPEN = 'open'
    STATUS_CONVERTED = 'converted'
    STATUS_CHOICES = [
        (STATUS_OPEN, 'Open'),
        (STATUS_CONVERTED, 'Converted'),
    ]

    name = models.CharField(max_length=255)
    company = models.CharField(max_length=255, blank=True, default='')
    email = models.CharField(max_length=254, blank=True, default='')
    phone = models.CharField(max_length=64, blank=True, default='')
    sms_consent = models.BooleanField(default=False)
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default=STATUS_OPEN)
    lead_score = models.PositiveSmallIntegerField(null=True, blank=True)
    notes = models.TextField(blank=True, default='')
    converted_at = models.DateTimeField(null=True, blank=True)
    converted_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='converted_leads',
    )
    converted_account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='source_leads',
    )
    converted_contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='source_leads',
    )
    converted_deal = models.ForeignKey(
        'mainapp.Deal',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='source_leads',
    )

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', '-updated_at'], name='lead_ws_status_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class Pipeline(models.Model):
    """Workspace sales pipeline holding ordered stages for Deal records."""

    DEFAULT_NAME = 'Sales Pipeline'

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='pipelines',
    )
    name = models.CharField(max_length=120, default=DEFAULT_NAME)
    is_default = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['workspace'],
                condition=models.Q(is_default=True),
                name='unique_default_pipeline_per_workspace',
            ),
            models.UniqueConstraint(
                Lower('name'),
                'workspace',
                name='unique_pipeline_name_ci_per_workspace',
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class PipelineStage(models.Model):
    """Ordered stage belonging to a workspace Pipeline."""

    TONE_NEUTRAL = 'neutral'
    TONE_INFO = 'info'
    TONE_INDIGO = 'indigo'
    TONE_VIOLET = 'violet'
    TONE_TEAL = 'teal'
    TONE_SUCCESS = 'success'
    TONE_WARN = 'warn'
    TONE_ORANGE = 'orange'
    TONE_DANGER = 'danger'
    TONE_PINK = 'pink'

    TONE_CHOICES = [
        (TONE_NEUTRAL, 'Slate (Neutral)'),
        (TONE_INFO, 'Blue (Info)'),
        (TONE_INDIGO, 'Indigo'),
        (TONE_VIOLET, 'Violet'),
        (TONE_TEAL, 'Teal'),
        (TONE_SUCCESS, 'Emerald (Success)'),
        (TONE_WARN, 'Amber (Warm)'),
        (TONE_ORANGE, 'Orange'),
        (TONE_DANGER, 'Rose (Danger)'),
        (TONE_PINK, 'Pink'),
    ]

    OUTCOME_OPEN = 'open'
    OUTCOME_WON = 'won'
    OUTCOME_LOST = 'lost'

    OUTCOME_CHOICES = [
        (OUTCOME_OPEN, 'Open'),
        (OUTCOME_WON, 'Won'),
        (OUTCOME_LOST, 'Lost'),
    ]

    STARTER_STAGE_SPECS = (
        ('New', TONE_NEUTRAL),
        ('Qualified', TONE_INFO),
        ('Proposal', TONE_WARN),
        ('Won', TONE_SUCCESS),
        ('Lost', TONE_DANGER),
    )

    STARTER_STAGE_OUTCOMES = {
        'won': OUTCOME_WON,
        'lost': OUTCOME_LOST,
    }

    pipeline = models.ForeignKey(
        Pipeline,
        on_delete=models.CASCADE,
        related_name='stages',
    )
    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='pipeline_stages',
    )
    name = models.CharField(max_length=100)
    position = models.PositiveIntegerField()
    tone = models.CharField(max_length=20, choices=TONE_CHOICES, default=TONE_INFO)
    outcome = models.CharField(
        max_length=10,
        choices=OUTCOME_CHOICES,
        default=OUTCOME_OPEN,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'pipeline',
                name='unique_stage_name_ci_per_pipeline',
            ),
        ]
        indexes = [
            models.Index(fields=['pipeline', 'position'], name='pipestage_pipe_pos_idx'),
        ]

    def __str__(self):
        return f"{self.position}. {self.name} ({self.pipeline_id})"


class Deal(WorkspaceRecordBase):
    """Pack sales opportunity positioned on a pipeline stage."""

    OBJECT_KEY = 'deal'
    DEFAULT_STAGES = ('New', 'Qualified', 'Proposal', 'Won', 'Lost')

    pipeline = models.ForeignKey(
        Pipeline,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='deals',
    )
    pipeline_stage = models.ForeignKey(
        PipelineStage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='deals',
    )
    title = models.CharField(max_length=255)
    account = models.ForeignKey(
        Account,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='deals',
    )
    contact = models.ForeignKey(
        Contact,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='deals',
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    stage = models.CharField(max_length=100, default='New')
    target_close_date = models.DateField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    close_reason = models.CharField(max_length=255, blank=True, default='')
    win_probability = models.PositiveSmallIntegerField(null=True, blank=True)
    estimated_margin = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
    )
    notes = models.TextField(blank=True, default='')
    source_lead = models.ForeignKey(
        'mainapp.Lead',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='converted_deals',
    )

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'stage', '-updated_at'], name='deal_ws_stage_idx'),
        ]

    def __str__(self):
        return f"{self.title} ({self.workspace_id})"


class Job(WorkspaceRecordBase):
    """Pack operational work item with status, assignee, due date, and linked Account or Contact."""

    OBJECT_KEY = 'job'
    DEFAULT_STATUSES = ('Pending', 'In Progress', 'Completed', 'Cancelled')

    title = models.CharField(max_length=255)
    status = models.CharField(max_length=64, default='Pending')
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_jobs',
    )
    due_date = models.DateField(null=True, blank=True)
    account = models.ForeignKey(
        Account,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='jobs',
    )
    contact = models.ForeignKey(
        Contact,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='jobs',
    )
    source_deal = models.ForeignKey(
        Deal,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='jobs',
    )
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', 'due_date'], name='job_ws_status_due_idx'),
        ]

    def __str__(self):
        return f"{self.title} ({self.workspace_id})"


class Appointment(WorkspaceRecordBase):
    """Pack scheduled time record with status, assignee, and linked Contact."""

    OBJECT_KEY = 'appointment'
    DEFAULT_STATUSES = ('Scheduled', 'Confirmed', 'Completed', 'Cancelled', 'No-show')

    title = models.CharField(max_length=255)
    scheduled_at = models.DateTimeField()
    status = models.CharField(max_length=64, default='Scheduled')
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_appointments',
    )
    contact = models.ForeignKey(
        Contact,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='appointments',
    )
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['scheduled_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'scheduled_at'], name='apt_ws_scheduled_idx'),
        ]

    def __str__(self):
        return f"{self.title} ({self.workspace_id})"


class Visit(WorkspaceRecordBase):
    """Pack healthcare meeting record storing date, reason, notes, and follow-up for a Patient."""

    OBJECT_KEY = 'visit'

    contact = models.ForeignKey(
        Contact,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='visits',
    )
    date = models.DateTimeField()
    reason = models.CharField(max_length=255)
    notes = models.TextField(blank=True, default='')
    follow_up = models.TextField(blank=True, default='')
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_visits',
    )

    class Meta:
        ordering = ['-date', '-id']
        indexes = [
            models.Index(fields=['workspace', '-date'], name='vis_ws_date_idx'),
            models.Index(fields=['workspace', 'contact'], name='vis_ws_contact_idx'),
        ]

    def __str__(self):
        return f"{self.reason} ({self.workspace_id})"


class TicketStatus(models.Model):
    """Workspace-configurable support ticket status with badge tone and open/closed classification."""

    STARTER_STATUS_SPECS = (
        ('New', PipelineStage.TONE_INFO, False),
        ('Open', PipelineStage.TONE_WARN, False),
        ('Pending', PipelineStage.TONE_NEUTRAL, False),
        ('Resolved', PipelineStage.TONE_SUCCESS, True),
        ('Closed', PipelineStage.TONE_NEUTRAL, True),
    )

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='ticket_statuses',
    )
    name = models.CharField(max_length=100)
    position = models.PositiveIntegerField()
    tone = models.CharField(
        max_length=20,
        choices=PipelineStage.TONE_CHOICES,
        default=PipelineStage.TONE_INFO,
    )
    is_closed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'workspace',
                name='unique_ticket_status_name_ci_per_workspace',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'position'], name='tckstat_ws_pos_idx'),
        ]

    def __str__(self):
        return f"{self.position}. {self.name} ({self.workspace_id})"


class Ticket(WorkspaceRecordBase):
    """Pack support case linked to an Account and/or Contact."""

    OBJECT_KEY = 'ticket'
    DEFAULT_STATUSES = ('New', 'Open', 'Pending', 'Resolved', 'Closed')
    DEFAULT_PRIORITIES = ('High', 'Normal', 'Low')
    SENTIMENT_CHOICES = ('Positive', 'Neutral', 'Frustrated', 'Negative')

    title = models.CharField(max_length=255)
    ticket_status = models.ForeignKey(
        TicketStatus,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='tickets',
    )
    status = models.CharField(max_length=100, default='New')
    priority = models.CharField(max_length=32, default='Normal')
    sentiment = models.CharField(max_length=24, blank=True, default='', db_default='')
    account = models.ForeignKey(
        Account,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='tickets',
    )
    contact = models.ForeignKey(
        Contact,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='tickets',
    )
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_tickets',
    )
    description = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', 'priority'], name='tck_ws_status_prio_idx'),
        ]

    @property
    def status_is_closed(self) -> bool:
        if self.ticket_status_id and self.ticket_status:
            return bool(self.ticket_status.is_closed)
        return (self.status or '').strip().lower() in ('resolved', 'closed')

    def __str__(self):
        return f"{self.title} ({self.workspace_id})"


class Campaign(WorkspaceRecordBase):
    """Pack outreach campaign (email, SMS, or phone-call tasks) holding an explicit Contact/Lead list."""

    OBJECT_KEY = 'campaign'

    CHANNEL_EMAIL = 'email'
    CHANNEL_SMS = 'sms'
    CHANNEL_CALL = 'call'
    CHANNEL_CHOICES = [
        (CHANNEL_EMAIL, 'Email'),
        (CHANNEL_SMS, 'SMS'),
        (CHANNEL_CALL, 'Phone calls'),
    ]
    VALID_CHANNELS = (CHANNEL_EMAIL, CHANNEL_SMS, CHANNEL_CALL)

    STATUS_DRAFT = 'Draft'
    STATUS_PLANNED = 'Planned'
    STATUS_PAUSED = 'Paused'
    STATUS_CANCELLED = 'Cancelled'
    STATUS_SENT = 'Sent'
    EDITABLE_STATUSES = (STATUS_DRAFT, STATUS_PLANNED, STATUS_PAUSED, STATUS_CANCELLED)
    ALL_STATUSES = (STATUS_DRAFT, STATUS_PLANNED, STATUS_PAUSED, STATUS_CANCELLED, STATUS_SENT)

    name = models.CharField(max_length=255)
    channel = models.CharField(
        max_length=16,
        choices=CHANNEL_CHOICES,
        default=CHANNEL_EMAIL,
    )
    status = models.CharField(max_length=32, default=STATUS_DRAFT)
    start_date = models.DateField()
    end_date = models.DateField()
    subject = models.CharField(max_length=255, blank=True, default='')
    message_body = models.TextField(blank=True, default='')
    notes = models.TextField(blank=True, default='')
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sent_campaigns',
    )
    sending_started_at = models.DateTimeField(null=True, blank=True)
    send_summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'channel', 'status'], name='cmp_ws_chan_stat_idx'),
            models.Index(fields=['workspace', 'start_date', 'end_date'], name='cmp_ws_dates_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.channel}, {self.workspace_id})"


class CampaignMember(models.Model):
    """Explicit Lead or Contact member entry belonging to one Campaign list (not a many-to-many field type)."""

    MEMBER_TYPE_CONTACT = 'contact'
    MEMBER_TYPE_LEAD = 'lead'
    MEMBER_TYPE_CHOICES = [
        (MEMBER_TYPE_CONTACT, 'Contact'),
        (MEMBER_TYPE_LEAD, 'Lead'),
    ]

    DELIVERY_PENDING = 'pending'
    DELIVERY_SENT = 'sent'
    DELIVERY_ACTIVITY_CREATED = 'activity_created'
    DELIVERY_SKIPPED = 'skipped'
    DELIVERY_FAILED = 'failed'
    DELIVERY_STATUS_CHOICES = [
        (DELIVERY_PENDING, 'Pending'),
        (DELIVERY_SENT, 'Sent'),
        (DELIVERY_ACTIVITY_CREATED, 'Call activity created'),
        (DELIVERY_SKIPPED, 'Skipped'),
        (DELIVERY_FAILED, 'Failed'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='campaign_members',
    )
    campaign = models.ForeignKey(
        Campaign,
        on_delete=models.CASCADE,
        related_name='members',
    )
    member_type = models.CharField(max_length=16, choices=MEMBER_TYPE_CHOICES)
    contact = models.ForeignKey(
        Contact,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='campaign_memberships',
    )
    lead = models.ForeignKey(
        Lead,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='campaign_memberships',
    )
    added_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='added_campaign_members',
    )
    added_at = models.DateTimeField(auto_now_add=True)
    delivery_status = models.CharField(
        max_length=24,
        choices=DELIVERY_STATUS_CHOICES,
        default=DELIVERY_PENDING,
    )
    delivery_detail = models.CharField(max_length=255, blank=True, default='')
    delivered_at = models.DateTimeField(null=True, blank=True)
    activity = models.ForeignKey(
        'mainapp.Activity',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='campaign_members',
    )

    class Meta:
        ordering = ['added_at', 'id']
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(member_type='contact', contact__isnull=False, lead__isnull=True)
                    | models.Q(member_type='lead', lead__isnull=False, contact__isnull=True)
                ),
                name='cmp_member_exactly_one_target',
            ),
            models.UniqueConstraint(
                fields=['campaign', 'contact'],
                condition=models.Q(contact__isnull=False),
                name='unique_campaign_contact_member',
            ),
            models.UniqueConstraint(
                fields=['campaign', 'lead'],
                condition=models.Q(lead__isnull=False),
                name='unique_campaign_lead_member',
            ),
        ]
        indexes = [
            models.Index(fields=['campaign', 'member_type'], name='cmp_mem_camp_type_idx'),
            models.Index(fields=['workspace', 'contact'], name='cmp_mem_ws_con_idx'),
            models.Index(fields=['workspace', 'lead'], name='cmp_mem_ws_lead_idx'),
        ]

    def __str__(self):
        target = self.contact_id if self.member_type == self.MEMBER_TYPE_CONTACT else self.lead_id
        return f"CampaignMember({self.campaign_id} -> {self.member_type}:{target})"


class Activity(WorkspaceRecordBase):
    """Core note, task, call, meeting, or email logged against a workspace CRM record."""

    OBJECT_KEY = 'activity'
    TYPE_NOTE = 'note'
    TYPE_TASK = 'task'
    TYPE_CALL = 'call'
    TYPE_MEETING = 'meeting'
    TYPE_EMAIL = 'email'
    TYPE_SMS = 'sms'
    TYPE_WHATSAPP = 'whatsapp'
    VALID_SPRINT2_TYPES = (TYPE_NOTE, TYPE_TASK, TYPE_CALL, TYPE_MEETING)
    VALID_ALL_TYPES = VALID_SPRINT2_TYPES + (TYPE_EMAIL, TYPE_SMS, TYPE_WHATSAPP)

    TYPE_CHOICES = [
        (TYPE_NOTE, 'Note'),
        (TYPE_TASK, 'Task'),
        (TYPE_CALL, 'Call'),
        (TYPE_MEETING, 'Meeting'),
        (TYPE_EMAIL, 'Email'),
        (TYPE_SMS, 'SMS'),
        (TYPE_WHATSAPP, 'WhatsApp'),
    ]

    VALID_TARGET_OBJECTS = (
        'account',
        'contact',
        'lead',
        'deal',
        'job',
        'appointment',
        'visit',
        'ticket',
        'campaign',
        'product',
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

    activity_type = models.CharField(
        max_length=32,
        choices=TYPE_CHOICES,
        default=TYPE_NOTE,
    )
    target_object_type = models.CharField(max_length=64, db_index=True)
    target_object_id = models.PositiveBigIntegerField(db_index=True)
    summary = models.TextField()
    due_at = models.DateTimeField(null=True, blank=True)
    is_completed = models.BooleanField(default=False)
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_activities',
    )
    email_subject = models.CharField(max_length=255, blank=True, default='')
    email_from = models.CharField(max_length=254, blank=True, default='')
    email_to = models.JSONField(default=list, blank=True)
    email_cc = models.JSONField(default=list, blank=True)
    email_bcc = models.JSONField(default=list, blank=True)
    email_body = models.TextField(blank=True, default='')
    email_provider = models.CharField(max_length=20, blank=True, default='')
    email_direction = models.CharField(max_length=16, blank=True, default='')
    external_message_id = models.CharField(max_length=255, blank=True, default='')
    internet_message_id = models.CharField(max_length=255, blank=True, default='')
    email_attachment_count = models.PositiveSmallIntegerField(default=0)
    sent_at = models.DateTimeField(null=True, blank=True)
    sms_sender_id = models.CharField(max_length=11, blank=True, default='')
    sms_to_phone = models.CharField(max_length=64, blank=True, default='')
    sms_body = models.TextField(blank=True, default='')
    sms_segments = models.PositiveSmallIntegerField(default=0)
    sms_cost_ghs = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    sms_provider = models.CharField(max_length=32, blank=True, default='')
    sms_status = models.CharField(max_length=24, blank=True, default='')
    sms_message = models.ForeignKey(
        'mainapp.SmsMessage',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='activities',
    )
    sms_direction = models.CharField(max_length=16, blank=True, default='')
    sms_from_phone = models.CharField(max_length=64, blank=True, default='')
    whatsapp_direction = models.CharField(max_length=16, blank=True, default='')
    whatsapp_from_phone = models.CharField(max_length=64, blank=True, default='')
    whatsapp_to_phone = models.CharField(max_length=64, blank=True, default='')
    whatsapp_body = models.TextField(blank=True, default='')
    whatsapp_media_type = models.CharField(max_length=32, blank=True, default='')
    whatsapp_status = models.CharField(max_length=32, blank=True, default='')
    whatsapp_template_name = models.CharField(max_length=128, blank=True, default='')
    whatsapp_is_synced = models.BooleanField(default=False)
    audio_file = models.ForeignKey(
        'mainapp.FileAttachment',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='audio_activities',
    )
    call_channel = models.CharField(max_length=16, blank=True, default='')
    call_direction = models.CharField(max_length=16, blank=True, default='')
    call_status = models.CharField(max_length=32, blank=True, default='')
    call_duration_seconds = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=[
                    'workspace',
                    'target_object_type',
                    'target_object_id',
                    'email_provider',
                    'external_message_id',
                ],
                condition=models.Q(activity_type='email') & ~models.Q(external_message_id=''),
                name='unique_email_activity_per_target_msg',
            ),
            models.UniqueConstraint(
                fields=[
                    'workspace',
                    'target_object_type',
                    'target_object_id',
                    'external_message_id',
                ],
                condition=models.Q(activity_type='whatsapp') & ~models.Q(external_message_id=''),
                name='unique_whatsapp_activity_per_target_msg',
            ),
            models.UniqueConstraint(
                fields=[
                    'workspace',
                    'target_object_type',
                    'target_object_id',
                    'external_message_id',
                ],
                condition=(
                    models.Q(activity_type='call', call_channel='whatsapp')
                    & ~models.Q(external_message_id='')
                ),
                name='unique_whatsapp_call_activity_per_target_msg',
            ),
            models.UniqueConstraint(
                fields=[
                    'workspace',
                    'target_object_type',
                    'target_object_id',
                    'external_message_id',
                ],
                condition=(
                    models.Q(activity_type='sms', sms_direction='inbound')
                    & ~models.Q(external_message_id='')
                ),
                name='unique_inbound_sms_activity_per_target_msg',
            ),
        ]
        indexes = [
            models.Index(
                fields=['workspace', 'target_object_type', 'target_object_id', '-created_at'],
                name='act_ws_target_idx',
            ),
        ]

    def __str__(self):
        return f"{self.activity_type} on {self.target_object_type}:{self.target_object_id}"


class Tag(models.Model):
    """Built-in workspace label that can be applied across multiple CRM records."""

    OBJECT_KEY = 'tag'

    VALID_COLORS = (
        'neutral',
        'info',
        'success',
        'warn',
        'danger',
        'indigo',
        'violet',
        'teal',
        'orange',
        'pink',
    )

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='tags',
    )
    name = models.CharField(max_length=64)
    color = models.CharField(max_length=24, default='neutral')
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_tags',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', 'id']
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'workspace',
                name='unique_tag_name_ci_per_workspace',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'name'], name='tag_ws_name_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class RecordTag(models.Model):
    """Many-to-polymorphic-record link between a workspace Tag and any CRM record."""

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='record_tags',
    )
    tag = models.ForeignKey(
        Tag,
        on_delete=models.CASCADE,
        related_name='record_links',
    )
    target_object_type = models.CharField(max_length=64, db_index=True)
    target_object_id = models.PositiveBigIntegerField(db_index=True)
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_record_tags',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['tag', 'target_object_type', 'target_object_id'],
                name='unique_tag_target_record',
            ),
        ]
        indexes = [
            models.Index(
                fields=['workspace', 'target_object_type', 'target_object_id'],
                name='rtag_ws_target_idx',
            ),
        ]

    def __str__(self):
        return f"{self.tag_id} -> {self.target_object_type}:{self.target_object_id}"


class FileAttachment(models.Model):
    """File attachment stored in Cloudflare R2 and linked to any workspace CRM record."""

    OBJECT_KEY = 'file'

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='file_attachments',
    )
    target_object_type = models.CharField(max_length=64, db_index=True)
    target_object_id = models.PositiveBigIntegerField(db_index=True)
    name = models.CharField(max_length=255)
    file_size = models.PositiveBigIntegerField(default=0)
    mime_type = models.CharField(max_length=120, blank=True, default='application/octet-stream')
    storage_key = models.CharField(max_length=512)
    uploaded_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='uploaded_files',
    )
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['workspace', 'target_object_type', 'target_object_id', '-created_at'],
                name='file_ws_target_idx',
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.target_object_type}:{self.target_object_id})"
