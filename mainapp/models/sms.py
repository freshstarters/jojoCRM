from decimal import Decimal

from django.db import models
from django.utils import timezone


class SmsWallet(models.Model):
    """Per-workspace prepaid GHS SMS wallet, dual-track Sender ID, and opt-out config (S6.3)."""

    PENDING_STATUS_NONE = 'none'
    PENDING_STATUS_PENDING = 'pending'
    PENDING_STATUS_REJECTED = 'rejected'
    PENDING_STATUS_CHOICES = [
        (PENDING_STATUS_NONE, 'None'),
        (PENDING_STATUS_PENDING, 'Pending approval'),
        (PENDING_STATUS_REJECTED, 'Rejected'),
    ]

    workspace = models.OneToOneField(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='sms_wallet',
    )
    balance_ghs = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    approved_sender_id = models.CharField(
        max_length=11,
        blank=True,
        default='',
        db_index=True,
    )
    approved_sender_id_at = models.DateTimeField(null=True, blank=True)
    pending_sender_id = models.CharField(max_length=11, blank=True, default='')
    pending_sender_id_status = models.CharField(
        max_length=20,
        choices=PENDING_STATUS_CHOICES,
        default=PENDING_STATUS_NONE,
    )
    pending_sender_id_submitted_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='submitted_sms_sender_ids',
    )
    pending_sender_id_submitted_at = models.DateTimeField(null=True, blank=True)
    pending_sender_id_reviewed_at = models.DateTimeField(null=True, blank=True)
    pending_sender_id_rejection_reason = models.CharField(
        max_length=255,
        blank=True,
        default='',
    )
    pending_sender_id_provider_ref = models.CharField(
        max_length=128,
        blank=True,
        default='',
    )
    opt_out_text = models.CharField(max_length=120, blank=True, default='')
    inbound_shortcode = models.CharField(max_length=32, blank=True, default='', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(balance_ghs__gte=Decimal('0.00')),
                name='sms_wallet_non_negative_balance',
            ),
        ]

    def __str__(self):
        sender = self.approved_sender_id or self.pending_sender_id or 'UNSET'
        return f"SmsWallet({self.workspace.slug}: GHS {self.balance_ghs}, sender={sender})"


class SmsWalletTopUp(models.Model):
    """Paystack prepaid GHS wallet top-up attempt and settlement record."""

    STATUS_PENDING = 'pending'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SUCCEEDED, 'Succeeded'),
        (STATUS_FAILED, 'Failed'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='sms_wallet_top_ups',
    )
    wallet = models.ForeignKey(
        SmsWallet,
        on_delete=models.CASCADE,
        related_name='top_ups',
    )
    initiated_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='initiated_sms_top_ups',
    )
    reference = models.CharField(max_length=100, unique=True)
    amount_ghs = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=8, default='GHS')
    channels = models.JSONField(default=list, blank=True)
    payment_channel = models.CharField(max_length=32, blank=True, default='')
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    paystack_access_code = models.CharField(max_length=128, blank=True, default='')
    paystack_authorization_url = models.CharField(max_length=512, blank=True, default='')
    paystack_transaction_id = models.CharField(max_length=128, blank=True, default='')
    failure_reason = models.CharField(max_length=255, blank=True, default='')
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount_ghs__gt=Decimal('0.00')),
                name='sms_topup_positive_amount',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', '-created_at'], name='sms_topup_ws_created_idx'),
        ]

    def __str__(self):
        return f"SmsWalletTopUp({self.reference}: GHS {self.amount_ghs} [{self.status}])"


class SmsMessage(models.Model):
    """Outbound SMS dispatch log per Contact/Lead recipient."""

    RECIPIENT_CONTACT = 'contact'
    RECIPIENT_LEAD = 'lead'
    RECIPIENT_TYPE_CHOICES = [
        (RECIPIENT_CONTACT, 'Contact'),
        (RECIPIENT_LEAD, 'Lead'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_SENT = 'sent'
    STATUS_SKIPPED_NO_CONSENT = 'skipped_no_consent'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SENT, 'Sent'),
        (STATUS_SKIPPED_NO_CONSENT, 'Skipped (no SMS consent)'),
        (STATUS_FAILED, 'Failed'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='sms_messages',
    )
    wallet = models.ForeignKey(
        SmsWallet,
        on_delete=models.CASCADE,
        related_name='messages',
    )
    campaign = models.ForeignKey(
        'mainapp.Campaign',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sms_messages',
    )
    sent_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sent_sms_messages',
    )
    sender_id = models.CharField(max_length=11, db_index=True)
    recipient_object_type = models.CharField(max_length=16, choices=RECIPIENT_TYPE_CHOICES)
    recipient_object_id = models.PositiveBigIntegerField()
    recipient_name = models.CharField(max_length=255, blank=True, default='')
    recipient_phone = models.CharField(max_length=64, blank=True, default='')
    normalized_phone = models.CharField(max_length=32, blank=True, default='', db_index=True)
    message_body = models.TextField()
    final_body = models.TextField()
    segment_count = models.PositiveSmallIntegerField(default=1)
    rate_per_segment_ghs = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal('0.0000'),
    )
    cost_ghs = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    status = models.CharField(
        max_length=24,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    provider = models.CharField(max_length=32, default='arkesel')
    provider_message_id = models.CharField(
        max_length=128,
        blank=True,
        default='',
        db_index=True,
    )
    error_message = models.CharField(max_length=500, blank=True, default='')
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['workspace', 'normalized_phone', '-created_at'],
                name='sms_msg_ws_phone_idx',
            ),
            models.Index(
                fields=['workspace', 'sender_id', 'normalized_phone'],
                name='sms_msg_ws_sender_phone_idx',
            ),
        ]

    def __str__(self):
        return f"SmsMessage({self.sender_id} -> {self.normalized_phone} [{self.status}])"


class SmsWalletTransaction(models.Model):
    """Immutable GHS wallet ledger recording every top-up, SMS debit, and provider-failure refund."""

    KIND_TOP_UP = 'top_up'
    KIND_SMS_DEBIT = 'sms_debit'
    KIND_SMS_REFUND = 'sms_refund'
    KIND_CHOICES = [
        (KIND_TOP_UP, 'Top-up'),
        (KIND_SMS_DEBIT, 'SMS debit'),
        (KIND_SMS_REFUND, 'SMS refund'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='sms_wallet_transactions',
    )
    wallet = models.ForeignKey(
        SmsWallet,
        on_delete=models.CASCADE,
        related_name='transactions',
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, db_index=True)
    amount_ghs = models.DecimalField(max_digits=12, decimal_places=2)
    balance_before_ghs = models.DecimalField(max_digits=12, decimal_places=2)
    balance_after_ghs = models.DecimalField(max_digits=12, decimal_places=2)
    description = models.CharField(max_length=255)
    top_up = models.ForeignKey(
        SmsWalletTopUp,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='ledger_entries',
    )
    sms_message = models.ForeignKey(
        SmsMessage,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='ledger_entries',
    )
    actor_user = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='sms_wallet_transactions',
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(
                fields=['workspace', '-created_at', '-id'],
                name='sms_txn_ws_created_idx',
            ),
        ]

    def __str__(self):
        return f"SmsWalletTransaction({self.kind} {self.amount_ghs} -> {self.balance_after_ghs})"
