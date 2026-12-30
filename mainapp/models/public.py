"""Public marketing website models (S8.5)."""

from django.db import models


class ContactInquiry(models.Model):
    """Prospective tenant or visitor inquiry submitted from the public /contact page."""

    TOPIC_SALES_DEMO = 'sales_demo'
    TOPIC_PRICING_BILLING = 'pricing_billing'
    TOPIC_ONBOARDING_PACKS = 'onboarding_packs'
    TOPIC_PRIVACY_COMPLIANCE = 'privacy_compliance'
    TOPIC_SUPPORT = 'support'
    TOPIC_PARTNERSHIP = 'partnership'
    TOPIC_OTHER = 'other'

    TOPIC_CHOICES = [
        (TOPIC_SALES_DEMO, 'Sales & product walkthrough'),
        (TOPIC_PRICING_BILLING, 'Pricing & seat billing'),
        (TOPIC_ONBOARDING_PACKS, 'Business packs & onboarding'),
        (TOPIC_PRIVACY_COMPLIANCE, 'Privacy & Act 843 compliance'),
        (TOPIC_SUPPORT, 'Technical or account support'),
        (TOPIC_PARTNERSHIP, 'Partnership'),
        (TOPIC_OTHER, 'Other inquiry'),
    ]

    DISPATCH_SENT = 'sent'
    DISPATCH_SKIPPED_UNCONFIGURED = 'skipped_unconfigured'
    DISPATCH_FAILED = 'failed'

    DISPATCH_STATUS_CHOICES = [
        (DISPATCH_SENT, 'Sent'),
        (DISPATCH_SKIPPED_UNCONFIGURED, 'Skipped (recipient not configured)'),
        (DISPATCH_FAILED, 'Failed'),
    ]

    reference_code = models.CharField(max_length=24, unique=True, db_index=True)
    full_name = models.CharField(max_length=150)
    email = models.EmailField(max_length=254)
    company_name = models.CharField(max_length=200, blank=True, default='')
    phone = models.CharField(max_length=40, blank=True, default='')
    business_type = models.CharField(max_length=80, blank=True, default='')
    team_size = models.CharField(max_length=40, blank=True, default='')
    topic = models.CharField(
        max_length=40,
        choices=TOPIC_CHOICES,
        default=TOPIC_SALES_DEMO,
    )
    message = models.TextField()
    source_ip = models.CharField(max_length=64, blank=True, default='')
    email_dispatched = models.BooleanField(default=False)
    email_dispatch_status = models.CharField(
        max_length=32,
        choices=DISPATCH_STATUS_CHOICES,
        default=DISPATCH_SKIPPED_UNCONFIGURED,
    )
    email_dispatch_error = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Contact inquiry'
        verbose_name_plural = 'Contact inquiries'

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.reference_code} ({self.full_name} <{self.email}>)'
