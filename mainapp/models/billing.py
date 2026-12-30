"""Workspace seat billing models for Paystack per-seat GHS subscriptions (S8.1).

Card numbers (PAN) and CVVs are never stored in jojoCRM. Only opaque Paystack
tokens and masked display metadata (brand, last4, expiry) are retained.
"""

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower


class TrialEmailRegistry(models.Model):
    """Tracks emails that have already used the one-time 60-day card trial.

    Retained even if the original workspace is deleted so a second trial on the
    same email address is permanently refused.
    """

    email = models.EmailField(unique=True)
    first_workspace = models.ForeignKey(
        'mainapp.Workspace',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='trial_email_entries',
    )
    first_workspace_slug = models.CharField(max_length=80, blank=True, default='')
    started_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-started_at', '-id']
        constraints = [
            models.UniqueConstraint(
                Lower('email'),
                name='unique_trial_email_ci',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'TrialEmail:{self.email}'


class WorkspaceSeatSubscription(models.Model):
    """Per-workspace jojoCRM seat plan status backed by Paystack."""

    STATUS_PENDING_SETUP = 'pending_setup'
    STATUS_TRIALING = 'trialing'
    STATUS_ACTIVE = 'active'
    STATUS_UNPAID = 'unpaid'

    STATUS_CHOICES = [
        (STATUS_PENDING_SETUP, 'Pending setup'),
        (STATUS_TRIALING, 'Trialing'),
        (STATUS_ACTIVE, 'Active'),
        (STATUS_UNPAID, 'Unpaid'),
    ]

    INTERVAL_MONTHLY = 'monthly'
    INTERVAL_YEARLY = 'yearly'

    INTERVAL_CHOICES = [
        (INTERVAL_MONTHLY, 'Monthly'),
        (INTERVAL_YEARLY, 'Yearly'),
    ]

    METHOD_NONE = 'none'
    METHOD_CARD = 'card'
    METHOD_MOBILE_MONEY = 'mobile_money'

    METHOD_CHOICES = [
        (METHOD_NONE, 'None'),
        (METHOD_CARD, 'Card'),
        (METHOD_MOBILE_MONEY, 'Mobile money'),
    ]

    MOMO_MTN = 'mtn'
    MOMO_TELECEL = 'telecel'
    MOMO_AIRTELTIGO = 'airteltigo'

    MOMO_PROVIDER_CHOICES = [
        ('', 'None'),
        (MOMO_MTN, 'MTN'),
        (MOMO_TELECEL, 'Telecel'),
        (MOMO_AIRTELTIGO, 'AirtelTigo'),
    ]

    CHARGE_STATUS_NONE = ''
    CHARGE_STATUS_SUCCEEDED = 'succeeded'
    CHARGE_STATUS_FAILED = 'failed'

    CHARGE_STATUS_CHOICES = [
        (CHARGE_STATUS_NONE, 'None'),
        (CHARGE_STATUS_SUCCEEDED, 'Succeeded'),
        (CHARGE_STATUS_FAILED, 'Failed'),
    ]

    workspace = models.OneToOneField(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='seat_subscription',
    )
    status = models.CharField(
        max_length=24,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING_SETUP,
        db_index=True,
    )
    billing_interval = models.CharField(
        max_length=16,
        choices=INTERVAL_CHOICES,
        default=INTERVAL_MONTHLY,
    )
    payment_method = models.CharField(
        max_length=24,
        choices=METHOD_CHOICES,
        default=METHOD_NONE,
    )
    mobile_money_provider = models.CharField(
        max_length=24,
        choices=MOMO_PROVIDER_CHOICES,
        blank=True,
        default='',
    )
    auto_renew = models.BooleanField(default=False)
    hide_billing_from_non_owners = models.BooleanField(default=False)
    selected_seat_count = models.PositiveIntegerField(default=5)
    period_peak_active_seats = models.PositiveIntegerField(default=0)

    # Trial tracking
    trial_email = models.EmailField(blank=True, default='')
    trial_started_at = models.DateTimeField(null=True, blank=True)
    trial_ends_at = models.DateTimeField(null=True, blank=True)

    # Paid / active period
    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)

    # Opaque Paystack tokens & masked card metadata (never card numbers or CVV)
    paystack_customer_code = models.CharField(max_length=128, blank=True, default='')
    paystack_authorization_code = models.CharField(max_length=128, blank=True, default='')
    paystack_subscription_code = models.CharField(max_length=128, blank=True, default='')
    card_reusable = models.BooleanField(default=True)
    card_brand = models.CharField(max_length=48, blank=True, default='')
    card_last4 = models.CharField(max_length=4, blank=True, default='')
    card_exp_month = models.CharField(max_length=2, blank=True, default='')
    card_exp_year = models.CharField(max_length=4, blank=True, default='')
    card_bank = models.CharField(max_length=128, blank=True, default='')

    # Most recent charge snapshot
    last_billed_seat_count = models.PositiveIntegerField(default=0)
    last_charge_status = models.CharField(
        max_length=16,
        choices=CHARGE_STATUS_CHOICES,
        blank=True,
        default=CHARGE_STATUS_NONE,
    )
    last_charge_amount_ghs = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    last_charge_at = models.DateTimeField(null=True, blank=True)
    last_charge_reference = models.CharField(max_length=96, blank=True, default='')
    last_charge_error = models.CharField(max_length=255, blank=True, default='')
    # Deduplicates proactive 7-day / 3-day Owner billing warning notifications (e.g., "<iso>:7d")
    last_warning_milestone = models.CharField(max_length=64, blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['workspace_id']
        indexes = [
            models.Index(fields=['status', 'trial_ends_at'], name='seat_sub_stat_trial_idx'),
            models.Index(fields=['status', 'current_period_end'], name='seat_sub_stat_period_idx'),
        ]

    def __str__(self):
        return f'SeatSubscription:{self.workspace.slug} ({self.status})'


class SeatBillingPayment(models.Model):
    """Payment and charge-attempt ledger for workspace seat billing."""

    KIND_TRIAL_AUTH = 'trial_authorization'
    KIND_CARD_AUTH_UPDATE = 'card_authorization_update'
    KIND_CARD_RENEWAL = 'card_renewal'
    KIND_CARD_PAYMENT = 'card_payment'
    KIND_MOBILE_MONEY_PREPAY = 'mobile_money_prepay'

    KIND_CHOICES = [
        (KIND_TRIAL_AUTH, 'Trial card authorization'),
        (KIND_CARD_AUTH_UPDATE, 'Card update authorization'),
        (KIND_CARD_RENEWAL, 'Card renewal'),
        (KIND_CARD_PAYMENT, 'Card payment'),
        (KIND_MOBILE_MONEY_PREPAY, 'Mobile money prepay'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_FAILED = 'failed'

    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_SUCCEEDED, 'Succeeded'),
        (STATUS_FAILED, 'Failed'),
    ]

    REFUND_STATUS_NONE = ''
    REFUND_STATUS_PENDING = 'pending'
    REFUND_STATUS_SUCCEEDED = 'succeeded'
    REFUND_STATUS_FAILED = 'failed'

    REFUND_STATUS_CHOICES = [
        (REFUND_STATUS_NONE, 'None'),
        (REFUND_STATUS_PENDING, 'Pending'),
        (REFUND_STATUS_SUCCEEDED, 'Succeeded'),
        (REFUND_STATUS_FAILED, 'Failed'),
    ]

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='seat_billing_payments',
    )
    subscription = models.ForeignKey(
        WorkspaceSeatSubscription,
        on_delete=models.CASCADE,
        related_name='payments',
    )
    initiated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='initiated_seat_billing_payments',
    )
    reference = models.CharField(max_length=96, unique=True, db_index=True)
    kind = models.CharField(max_length=32, choices=KIND_CHOICES)
    billing_interval = models.CharField(
        max_length=16,
        choices=WorkspaceSeatSubscription.INTERVAL_CHOICES,
        default=WorkspaceSeatSubscription.INTERVAL_MONTHLY,
    )
    payment_channel = models.CharField(max_length=32, blank=True, default='')
    mobile_money_provider = models.CharField(
        max_length=24,
        choices=WorkspaceSeatSubscription.MOMO_PROVIDER_CHOICES,
        blank=True,
        default='',
    )
    seat_count = models.PositiveIntegerField(default=1)
    unit_price_ghs = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    amount_ghs = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=8, default='GHS')
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )

    # Paystack references (never card PAN/CVV)
    paystack_access_code = models.CharField(max_length=128, blank=True, default='')
    paystack_authorization_url = models.CharField(max_length=512, blank=True, default='')
    paystack_transaction_id = models.CharField(max_length=128, blank=True, default='')

    # Verification auto-refund tracking
    refund_status = models.CharField(
        max_length=16,
        choices=REFUND_STATUS_CHOICES,
        blank=True,
        default=REFUND_STATUS_NONE,
    )
    refund_reference = models.CharField(max_length=128, blank=True, default='')
    refund_error = models.CharField(max_length=255, blank=True, default='')

    failure_reason = models.CharField(max_length=255, blank=True, default='')
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount_ghs__gt=Decimal('0.00')),
                name='seat_billing_payment_amount_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(seat_count__gte=1),
                name='seat_billing_payment_seat_count_positive',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'status', '-created_at'], name='seat_pay_ws_stat_idx'),
        ]

    def __str__(self):
        return f'{self.reference} ({self.kind}: {self.status})'
