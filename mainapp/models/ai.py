from django.db import models


class AIAssistRun(models.Model):
    """Caller-private record of a Jojo on-demand AI assist execution and confirmation decision."""

    STATUS_COMPLETED = 'completed'
    STATUS_PENDING_CONFIRMATION = 'pending_confirmation'
    STATUS_CONFIRMED = 'confirmed'
    STATUS_DECLINED = 'declined'
    STATUS_FAILED = 'failed'

    STATUS_CHOICES = [
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_PENDING_CONFIRMATION, 'Pending confirmation'),
        (STATUS_CONFIRMED, 'Confirmed'),
        (STATUS_DECLINED, 'Declined'),
        (STATUS_FAILED, 'Failed'),
    ]

    ASSIST_RECORD_SUMMARY = 'record_summary'
    ASSIST_FOLLOW_UP_DRAFT = 'follow_up_draft'
    ASSIST_DEAL_NEXT_STEP = 'deal_next_step'
    ASSIST_TICKET_REPLY_DRAFT = 'ticket_reply_draft'
    ASSIST_WORKSPACE_QUESTION = 'workspace_question'
    ASSIST_PASTE_TO_RECORD = 'paste_to_record'
    ASSIST_DEAL_WIN_PROBABILITY = 'deal_win_probability'
    ASSIST_LEAD_SCORE = 'lead_score'
    ASSIST_DUPLICATE_SUGGESTIONS = 'duplicate_suggestions'
    ASSIST_TICKET_PRIORITY_SENTIMENT = 'ticket_priority_sentiment'
    ASSIST_SUBSCRIPTION_CANCELLATION_RISK = 'subscription_cancellation_risk'
    ASSIST_CAMPAIGN_MESSAGE_DRAFT = 'campaign_message_draft'
    ASSIST_CONTRACT_SUMMARY = 'contract_summary'
    ASSIST_WORKSPACE_SETUP_ADVISOR = 'workspace_setup_advisor'

    ASSIST_TYPE_CHOICES = [
        (ASSIST_RECORD_SUMMARY, 'Record summary'),
        (ASSIST_FOLLOW_UP_DRAFT, 'Follow-up draft'),
        (ASSIST_DEAL_NEXT_STEP, 'Deal next step'),
        (ASSIST_TICKET_REPLY_DRAFT, 'Ticket reply draft'),
        (ASSIST_WORKSPACE_QUESTION, 'Workspace question'),
        (ASSIST_PASTE_TO_RECORD, 'Paste to record'),
        (ASSIST_DEAL_WIN_PROBABILITY, 'Deal win probability'),
        (ASSIST_LEAD_SCORE, 'Lead score'),
        (ASSIST_DUPLICATE_SUGGESTIONS, 'Duplicate suggestions'),
        (ASSIST_TICKET_PRIORITY_SENTIMENT, 'Ticket priority and sentiment'),
        (ASSIST_SUBSCRIPTION_CANCELLATION_RISK, 'Subscription cancellation risk'),
        (ASSIST_CAMPAIGN_MESSAGE_DRAFT, 'Campaign message draft'),
        (ASSIST_CONTRACT_SUMMARY, 'Contract summary'),
        (ASSIST_WORKSPACE_SETUP_ADVISOR, 'Workspace setup advisor'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='ai_assist_runs',
    )
    user = models.ForeignKey(
        'mainapp.User',
        on_delete=models.CASCADE,
        related_name='ai_assist_runs',
    )
    conversation = models.ForeignKey(
        'mainapp.AIConversation',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assist_runs',
    )
    assist_type = models.CharField(max_length=48, choices=ASSIST_TYPE_CHOICES, db_index=True)
    object_key = models.CharField(max_length=80, blank=True, default='', db_index=True)
    record_id = models.PositiveBigIntegerField(null=True, blank=True)
    record_label = models.CharField(max_length=255, blank=True, default='')
    provider = models.CharField(max_length=40, blank=True, default='')
    model = models.CharField(max_length=120, blank=True, default='')
    status = models.CharField(
        max_length=24,
        choices=STATUS_CHOICES,
        default=STATUS_COMPLETED,
        db_index=True,
    )
    input_summary = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    proposed_action = models.JSONField(default=dict, blank=True)
    execution_result = models.JSONField(default=dict, blank=True)
    error_message = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['workspace', 'user', '-created_at'],
                name='ai_run_ws_user_dt_idx',
            ),
            models.Index(
                fields=['workspace', 'user', 'object_key', 'record_id'],
                name='ai_run_ws_user_rec_idx',
            ),
        ]

    def __str__(self):
        return f"{self.assist_type} ({self.status}) - ws={self.workspace_id} user={self.user_id}"


class DuplicateSuggestion(models.Model):
    """Persistent fuzzy duplicate candidate pair for Accounts or Contacts within one workspace (S7.2)."""

    OBJECT_ACCOUNT = 'account'
    OBJECT_CONTACT = 'contact'
    OBJECT_KEY_CHOICES = [
        (OBJECT_ACCOUNT, 'Account'),
        (OBJECT_CONTACT, 'Contact'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_MERGED = 'merged'
    STATUS_DISMISSED = 'dismissed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_MERGED, 'Merged'),
        (STATUS_DISMISSED, 'Dismissed'),
    ]

    LIKELIHOOD_HIGH = 'High'
    LIKELIHOOD_MEDIUM = 'Medium'
    LIKELIHOOD_LOW = 'Low'
    LIKELIHOOD_CHOICES = [
        (LIKELIHOOD_HIGH, 'High'),
        (LIKELIHOOD_MEDIUM, 'Medium'),
        (LIKELIHOOD_LOW, 'Low'),
    ]

    SOURCE_AUTO_SCAN = 'auto_scan'
    SOURCE_AI_ASSIST = 'ai_assist'
    SOURCE_CHOICES = [
        (SOURCE_AUTO_SCAN, 'Auto scan'),
        (SOURCE_AI_ASSIST, 'AI assist'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='duplicate_suggestions',
    )
    object_key = models.CharField(max_length=16, choices=OBJECT_KEY_CHOICES, db_index=True)
    primary_record_id = models.PositiveBigIntegerField()
    secondary_record_id = models.PositiveBigIntegerField()
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    likelihood = models.CharField(
        max_length=16,
        choices=LIKELIHOOD_CHOICES,
        default=LIKELIHOOD_MEDIUM,
    )
    similarity_score = models.FloatField(default=0.0)
    match_reasons = models.JSONField(default=list, blank=True)
    summary = models.CharField(max_length=500, blank=True, default='')
    source = models.CharField(
        max_length=24,
        choices=SOURCE_CHOICES,
        default=SOURCE_AUTO_SCAN,
    )
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_duplicate_suggestions',
    )
    resolved_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='resolved_duplicate_suggestions',
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    merged_into_record_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-similarity_score', '-updated_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'object_key', 'primary_record_id', 'secondary_record_id'],
                name='unique_dup_suggestion_pair_per_ws',
            ),
        ]
        indexes = [
            models.Index(
                fields=['workspace', 'object_key', 'status', '-updated_at'],
                name='dup_sug_ws_obj_st_idx',
            ),
            models.Index(
                fields=['workspace', 'status'],
                name='dup_sug_ws_st_idx',
            ),
        ]

    def __str__(self):
        return (
            f"DuplicateSuggestion({self.object_key} "
            f"{self.primary_record_id}<->{self.secondary_record_id} [{self.status}])"
        )


class UnattendedAgentRun(models.Model):
    """Persistent record of an unattended agent run executed inside an automation (S7.3)."""

    STATUS_COMPLETED = 'completed'
    STATUS_REFUSED = 'refused'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_REFUSED, 'Refused'),
        (STATUS_FAILED, 'Failed'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='unattended_agent_runs',
    )
    automation_rule = models.ForeignKey(
        'mainapp.AutomationRule',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='agent_runs',
    )
    automation_execution = models.ForeignKey(
        'mainapp.AutomationExecution',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='agent_runs',
    )
    rule_name = models.CharField(max_length=160, blank=True, default='')
    object_key = models.CharField(max_length=80, blank=True, default='', db_index=True)
    record_id = models.PositiveBigIntegerField(null=True, blank=True, db_index=True)
    record_label = models.CharField(max_length=255, blank=True, default='')
    acted_as_user = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='unattended_agent_runs',
    )
    acted_as_role_name = models.CharField(max_length=120, blank=True, default='')
    instruction = models.TextField(blank=True, default='')
    allowed_objects = models.JSONField(default=list, blank=True)
    allow_send_email = models.BooleanField(default=False)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_COMPLETED,
        db_index=True,
    )
    result_summary = models.TextField(blank=True, default='')
    refusal_reason = models.TextField(blank=True, default='')
    refusal_category = models.CharField(max_length=40, blank=True, default='')
    field_changes = models.JSONField(default=list, blank=True)
    affected_records = models.JSONField(default=list, blank=True)
    email_sent = models.JSONField(default=dict, blank=True)
    provider = models.CharField(max_length=40, blank=True, default='')
    model = models.CharField(max_length=120, blank=True, default='')
    error_message = models.TextField(blank=True, default='')
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['workspace', 'object_key', 'record_id', '-created_at'],
                name='agent_run_ws_rec_dt_idx',
            ),
            models.Index(
                fields=['workspace', '-created_at'],
                name='agent_run_ws_dt_idx',
            ),
        ]

    def __str__(self):
        return (
            f"UnattendedAgentRun({self.object_key}#{self.record_id} "
            f"[{self.status}] rule={self.rule_name})"
        )


class AIConversation(models.Model):
    """Caller-private multi-turn Jojo conversational chat thread (S7.8)."""

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='ai_conversations',
    )
    user = models.ForeignKey(
        'mainapp.User',
        on_delete=models.CASCADE,
        related_name='ai_conversations',
    )
    title = models.CharField(max_length=160, blank=True, default='New chat')
    pinned_object_key = models.CharField(max_length=80, blank=True, default='')
    pinned_record_id = models.PositiveBigIntegerField(null=True, blank=True)
    pinned_record_label = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(
                fields=['workspace', 'user', '-updated_at'],
                name='ai_conv_ws_user_dt_idx',
            ),
        ]

    def __str__(self):
        return f"AIConversation({self.id}: {self.title}) - ws={self.workspace_id} user={self.user_id}"


class AIConversationMessage(models.Model):
    """Single message turn inside a caller-private Jojo conversation (S7.8)."""

    ROLE_USER = 'user'
    ROLE_ASSISTANT = 'assistant'
    ROLE_CHOICES = [
        (ROLE_USER, 'User'),
        (ROLE_ASSISTANT, 'Assistant'),
    ]

    conversation = models.ForeignKey(
        'mainapp.AIConversation',
        on_delete=models.CASCADE,
        related_name='messages',
    )
    role = models.CharField(max_length=16, choices=ROLE_CHOICES)
    content = models.TextField(blank=True, default='')
    assist_run = models.ForeignKey(
        'mainapp.AIAssistRun',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='chat_messages',
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        indexes = [
            models.Index(
                fields=['conversation', 'created_at', 'id'],
                name='ai_msg_conv_dt_idx',
            ),
        ]

    def __str__(self):
        return f"AIConversationMessage({self.role}, conv={self.conversation_id})"
