from decimal import Decimal

from django.db import models
from django.db.models.functions import Lower

from .crm import PipelineStage, WorkspaceRecordBase


class Product(WorkspaceRecordBase):
    """Commercial product or service item sold by the workspace."""

    OBJECT_KEY = 'product'

    name = models.CharField(max_length=255)
    sku = models.CharField(max_length=80, blank=True, default='')
    unit_price = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    description = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name', '-id']
        constraints = [
            models.UniqueConstraint(
                Lower('sku'),
                'workspace',
                condition=~models.Q(sku=''),
                name='unique_product_sku_ci_per_workspace',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'name'], name='prod_ws_name_idx'),
            models.Index(fields=['workspace', 'is_active'], name='prod_ws_active_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class InvoiceStatus(models.Model):
    """Workspace-configurable invoice lifecycle status with semantic category."""

    CATEGORY_DRAFT = 'draft'
    CATEGORY_ISSUED = 'issued'
    CATEGORY_PARTIALLY_PAID = 'partially_paid'
    CATEGORY_PAID = 'paid'
    CATEGORY_VOID = 'void'

    CATEGORY_CHOICES = [
        (CATEGORY_DRAFT, 'Draft'),
        (CATEGORY_ISSUED, 'Issued'),
        (CATEGORY_PARTIALLY_PAID, 'Partially paid'),
        (CATEGORY_PAID, 'Paid'),
        (CATEGORY_VOID, 'Void'),
    ]

    STARTER_STATUS_SPECS = (
        ('Draft', PipelineStage.TONE_NEUTRAL, CATEGORY_DRAFT),
        ('Issued', PipelineStage.TONE_INFO, CATEGORY_ISSUED),
        ('Partially paid', PipelineStage.TONE_WARN, CATEGORY_PARTIALLY_PAID),
        ('Paid', PipelineStage.TONE_SUCCESS, CATEGORY_PAID),
        ('Void', PipelineStage.TONE_DANGER, CATEGORY_VOID),
    )

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='invoice_statuses',
    )
    name = models.CharField(max_length=100)
    position = models.PositiveIntegerField()
    tone = models.CharField(
        max_length=20,
        choices=PipelineStage.TONE_CHOICES,
        default=PipelineStage.TONE_INFO,
    )
    category = models.CharField(
        max_length=32,
        choices=CATEGORY_CHOICES,
        default=CATEGORY_ISSUED,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'workspace',
                name='unique_invoice_status_name_ci_per_workspace',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'position'], name='invstat_ws_pos_idx'),
        ]

    def __str__(self):
        return f"{self.position}. {self.name} ({self.workspace_id})"


class Invoice(WorkspaceRecordBase):
    """Commercial invoice in GHS with issue/due dates, line items, and payments."""

    OBJECT_KEY = 'invoice'
    DEFAULT_STATUSES = ('Draft', 'Issued', 'Partially paid', 'Paid', 'Void')

    invoice_number = models.CharField(max_length=64)
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='invoices',
    )
    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='invoices',
    )
    source_deal = models.ForeignKey(
        'mainapp.Deal',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='invoices',
    )
    issue_date = models.DateField()
    due_date = models.DateField()
    invoice_status = models.ForeignKey(
        InvoiceStatus,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='invoices',
    )
    status = models.CharField(max_length=100, default='Draft')
    subtotal = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    total_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    amount_paid = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    notes = models.TextField(blank=True, default='')
    issued_at = models.DateTimeField(null=True, blank=True)
    voided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-issue_date', '-id']
        constraints = [
            models.UniqueConstraint(
                Lower('invoice_number'),
                'workspace',
                name='unique_invoice_number_ci_per_workspace',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'status', '-issue_date'], name='inv_ws_status_issue_idx'),
            models.Index(fields=['workspace', 'due_date'], name='inv_ws_due_idx'),
        ]

    @property
    def balance_due(self) -> Decimal:
        total = self.total_amount or Decimal('0.00')
        paid = self.amount_paid or Decimal('0.00')
        return max(Decimal('0.00'), total - paid)

    @property
    def status_category(self) -> str:
        if self.invoice_status_id and self.invoice_status:
            return self.invoice_status.category
        normalized = (self.status or '').strip().lower()
        if normalized == 'draft':
            return InvoiceStatus.CATEGORY_DRAFT
        if normalized == 'partially paid':
            return InvoiceStatus.CATEGORY_PARTIALLY_PAID
        if normalized == 'paid':
            return InvoiceStatus.CATEGORY_PAID
        if normalized == 'void':
            return InvoiceStatus.CATEGORY_VOID
        return InvoiceStatus.CATEGORY_ISSUED

    def __str__(self):
        return f"{self.invoice_number} ({self.workspace_id})"


class LineItem(WorkspaceRecordBase):
    """Product or service line item belonging to a Deal or Invoice (extensible in S3.3/S3.4)."""

    OBJECT_KEY = 'line_item'

    product = models.ForeignKey(
        Product,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='line_items',
    )
    product_name = models.CharField(max_length=255, blank=True, default='')
    product_sku = models.CharField(max_length=80, blank=True, default='')
    description = models.CharField(max_length=255, blank=True, default='')
    deal = models.ForeignKey(
        'mainapp.Deal',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='line_items',
    )
    invoice = models.ForeignKey(
        Invoice,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='line_items',
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('1.00'),
    )
    unit_price = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    line_total = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    position = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ['position', 'id']
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(deal__isnull=False, invoice__isnull=True)
                    | models.Q(deal__isnull=True, invoice__isnull=False)
                ),
                name='line_item_single_parent_s3_1',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'invoice', 'position'], name='li_ws_inv_pos_idx'),
            models.Index(fields=['workspace', 'deal', 'position'], name='li_ws_deal_pos_idx'),
        ]

    def __str__(self):
        label = self.product_name or self.description or f'LineItem #{self.id}'
        return f"{label} x {self.quantity} ({self.workspace_id})"


class Payment(WorkspaceRecordBase):
    """Customer payment recorded against one Invoice (no card processing)."""

    OBJECT_KEY = 'payment'

    STATUS_RECORDED = 'Recorded'
    STATUS_PENDING = 'Pending'
    STATUS_REVERSED = 'Reversed'
    DEFAULT_STATUSES = (STATUS_RECORDED, STATUS_PENDING, STATUS_REVERSED)

    DEFAULT_METHODS = (
        'Bank Transfer',
        'MTN Mobile Money',
        'Telecel Cash',
        'AirtelTigo Money',
        'Cash (GHS)',
        'Cheque',
        'Other',
    )

    invoice = models.ForeignKey(
        Invoice,
        on_delete=models.CASCADE,
        related_name='payments',
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payment_date = models.DateField()
    method = models.CharField(max_length=64, default='Bank Transfer')
    status = models.CharField(max_length=32, default=STATUS_RECORDED)
    reference = models.CharField(max_length=120, blank=True, default='')
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-payment_date', '-id']
        indexes = [
            models.Index(fields=['workspace', 'invoice', '-payment_date'], name='pay_ws_inv_date_idx'),
            models.Index(fields=['workspace', 'status', '-payment_date'], name='pay_ws_stat_date_idx'),
        ]

    def __str__(self):
        return f"GHS {self.amount} for {self.invoice_id} ({self.workspace_id})"
