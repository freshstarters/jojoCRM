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


class CustomerSubscription(WorkspaceRecordBase):
    """Recurring sale from the tenant to its own customer (not the jojoCRM seat plan)."""

    OBJECT_KEY = 'customer_subscription'

    INTERVAL_WEEK = 'week'
    INTERVAL_MONTH = 'month'
    INTERVAL_YEAR = 'year'
    INTERVAL_CHOICES = [
        (INTERVAL_WEEK, 'Weekly'),
        (INTERVAL_MONTH, 'Monthly'),
        (INTERVAL_YEAR, 'Yearly'),
    ]
    VALID_INTERVALS = (INTERVAL_WEEK, INTERVAL_MONTH, INTERVAL_YEAR)

    STATUS_ACTIVE = 'Active'
    STATUS_PAUSED = 'Paused'
    STATUS_CANCELLED = 'Cancelled'
    DEFAULT_STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_CANCELLED)
    CANCELLATION_RISK_CHOICES = ('Low', 'Medium', 'High')

    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='customer_subscriptions',
    )
    account_name = models.CharField(max_length=255, blank=True, default='')
    product = models.ForeignKey(
        Product,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='customer_subscriptions',
    )
    product_name = models.CharField(max_length=255, blank=True, default='')
    product_sku = models.CharField(max_length=80, blank=True, default='')
    warehouse = models.ForeignKey(
        'mainapp.Warehouse',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='customer_subscriptions',
    )
    warehouse_name = models.CharField(max_length=120, blank=True, default='')
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('1.00'),
    )
    amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    interval = models.CharField(
        max_length=16,
        choices=INTERVAL_CHOICES,
        default=INTERVAL_MONTH,
    )
    status = models.CharField(max_length=20, default=STATUS_ACTIVE)
    start_date = models.DateField()
    next_billing_date = models.DateField()
    last_billed_date = models.DateField(null=True, blank=True)
    cancellation_risk = models.CharField(max_length=16, blank=True, default='', db_default='')
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['next_billing_date', '-id']
        indexes = [
            models.Index(
                fields=['workspace', 'status', 'next_billing_date'],
                name='csub_ws_stat_next_idx',
            ),
            models.Index(fields=['workspace', 'account'], name='csub_ws_acc_idx'),
            models.Index(fields=['workspace', 'product'], name='csub_ws_prod_idx'),
        ]

    def __str__(self):
        return f"SUB-{self.id} ({self.workspace_id})"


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
    source_subscription = models.ForeignKey(
        CustomerSubscription,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='invoices',
    )
    subscription_period_date = models.DateField(null=True, blank=True)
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
    stock_deducted = models.BooleanField(default=False)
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
            models.UniqueConstraint(
                fields=['workspace', 'source_subscription', 'subscription_period_date'],
                condition=models.Q(
                    source_subscription__isnull=False,
                    subscription_period_date__isnull=False,
                ),
                name='unique_sub_period_invoice_per_workspace',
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


class Warehouse(models.Model):
    """Physical or regional stock warehouse belonging to an Inventory-enabled workspace."""

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='warehouses',
    )
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=40, blank=True, default='')
    location = models.CharField(max_length=160, blank=True, default='')
    is_default = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_warehouses',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', 'name', 'id']
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                'workspace',
                name='unique_warehouse_name_ci_per_workspace',
            ),
            models.UniqueConstraint(
                Lower('code'),
                'workspace',
                condition=~models.Q(code=''),
                name='unique_warehouse_code_ci_per_workspace',
            ),
            models.UniqueConstraint(
                fields=['workspace'],
                condition=models.Q(is_default=True),
                name='unique_default_warehouse_per_workspace',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', '-is_default', 'name'], name='wh_ws_def_name_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class InventoryStock(models.Model):
    """Per-warehouse quantity on hand and reorder level for a Product."""

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='inventory_stocks',
    )
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='stock_levels',
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='stock_levels',
    )
    quantity_on_hand = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    reorder_level = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['product_id', 'warehouse_id']
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'warehouse', 'product'],
                name='unique_inventory_stock_ws_wh_prod',
            ),
            models.CheckConstraint(
                condition=models.Q(quantity_on_hand__gte=Decimal('0.00')),
                name='inv_stock_qty_non_negative',
            ),
            models.CheckConstraint(
                condition=models.Q(reorder_level__gte=Decimal('0.00')),
                name='inv_stock_reorder_non_negative',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'warehouse', 'product'], name='invstk_ws_wh_prod_idx'),
        ]

    def __str__(self):
        return f"{self.product_id} @ {self.warehouse_id}: {self.quantity_on_hand}"


class StockTransfer(models.Model):
    """Audit-tracked transfer of Product quantity from one Warehouse to another."""

    workspace = models.ForeignKey(
        'mainapp.Workspace',
        on_delete=models.CASCADE,
        related_name='stock_transfers',
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='stock_transfers',
    )
    from_warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='outgoing_transfers',
    )
    to_warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.CASCADE,
        related_name='incoming_transfers',
    )
    quantity = models.DecimalField(max_digits=12, decimal_places=2)
    notes = models.TextField(blank=True, default='')
    transferred_by = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='stock_transfers',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=Decimal('0.00')),
                name='stock_transfer_qty_positive',
            ),
            models.CheckConstraint(
                condition=~models.Q(from_warehouse=models.F('to_warehouse')),
                name='stock_transfer_distinct_warehouses',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', '-created_at'], name='stkxfer_ws_created_idx'),
        ]

    def __str__(self):
        return f"{self.product_id}: {self.from_warehouse_id} -> {self.to_warehouse_id} ({self.quantity})"


class Contract(WorkspaceRecordBase):
    """Commercial agreement linking an Account and a Contact with typed GHS value and dates."""

    OBJECT_KEY = 'contract'

    STATUS_DRAFT = 'Draft'
    STATUS_ACTIVE = 'Active'
    STATUS_EXPIRED = 'Expired'
    STATUS_TERMINATED = 'Terminated'
    STATUS_RENEWED = 'Renewed'
    DEFAULT_STATUSES = (
        STATUS_DRAFT,
        STATUS_ACTIVE,
        STATUS_EXPIRED,
        STATUS_TERMINATED,
        STATUS_RENEWED,
    )

    title = models.CharField(max_length=255)
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='contracts',
    )
    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='contracts',
    )
    source_deal = models.ForeignKey(
        'mainapp.Deal',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='contracts',
    )
    status = models.CharField(max_length=32, default=STATUS_DRAFT)
    start_date = models.DateField()
    end_date = models.DateField()
    renewal_date = models.DateField(null=True, blank=True)
    value = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-start_date', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', '-start_date'], name='ctr_ws_stat_start_idx'),
            models.Index(fields=['workspace', 'renewal_date'], name='ctr_ws_renew_idx'),
            models.Index(fields=['workspace', 'account'], name='ctr_ws_acc_idx'),
        ]

    def __str__(self):
        return f"{self.title} ({self.workspace_id})"


class LineItem(WorkspaceRecordBase):
    """Product or service line item belonging to a Deal, Invoice, Contract, or Purchase."""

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
    contract = models.ForeignKey(
        Contract,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='line_items',
    )
    purchase = models.ForeignKey(
        'mainapp.Purchase',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='line_items',
    )
    warehouse = models.ForeignKey(
        Warehouse,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='line_items',
    )
    warehouse_name = models.CharField(max_length=120, blank=True, default='')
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
                    models.Q(deal__isnull=False, invoice__isnull=True, contract__isnull=True, purchase__isnull=True)
                    | models.Q(deal__isnull=True, invoice__isnull=False, contract__isnull=True, purchase__isnull=True)
                    | models.Q(deal__isnull=True, invoice__isnull=True, contract__isnull=False, purchase__isnull=True)
                    | models.Q(deal__isnull=True, invoice__isnull=True, contract__isnull=True, purchase__isnull=False)
                ),
                name='line_item_single_parent_s7_7',
            ),
        ]
        indexes = [
            models.Index(fields=['workspace', 'invoice', 'position'], name='li_ws_inv_pos_idx'),
            models.Index(fields=['workspace', 'deal', 'position'], name='li_ws_deal_pos_idx'),
            models.Index(fields=['workspace', 'contract', 'position'], name='li_ws_ctr_pos_idx'),
            models.Index(fields=['workspace', 'purchase', 'position'], name='li_ws_pur_pos_idx'),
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


class Policy(WorkspaceRecordBase):
    """Finance product policy storing product, premium, status, and renewal (no bank account or KYC)."""

    OBJECT_KEY = 'policy'

    STATUS_DRAFT = 'Draft'
    STATUS_ACTIVE = 'Active'
    STATUS_PENDING_RENEWAL = 'Pending Renewal'
    STATUS_EXPIRED = 'Expired'
    STATUS_CANCELLED = 'Cancelled'
    STATUS_RENEWED = 'Renewed'
    DEFAULT_STATUSES = (
        STATUS_DRAFT,
        STATUS_ACTIVE,
        STATUS_PENDING_RENEWAL,
        STATUS_EXPIRED,
        STATUS_CANCELLED,
        STATUS_RENEWED,
    )
    BILLING_FREQUENCIES = (
        'Monthly',
        'Quarterly',
        'Semi-Annual',
        'Annual',
        'One-Time',
    )

    policy_number = models.CharField(max_length=80, blank=True, default='')
    title = models.CharField(max_length=255, blank=True, default='')
    product = models.ForeignKey(
        Product,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='policies',
    )
    product_name = models.CharField(max_length=255)
    product_sku = models.CharField(max_length=80, blank=True, default='')
    carrier = models.CharField(max_length=160, blank=True, default='')
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='policies',
    )
    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='policies',
    )
    premium = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    billing_frequency = models.CharField(max_length=40, blank=True, default='')
    coverage_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
    )
    effective_date = models.DateField(null=True, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=32, default=STATUS_ACTIVE)
    renewal_date = models.DateField()
    beneficiary_summary = models.TextField(blank=True, default='')
    claims_notes = models.TextField(blank=True, default='')
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['renewal_date', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', 'renewal_date'], name='pol_ws_stat_ren_idx'),
            models.Index(fields=['workspace', 'account'], name='pol_ws_acc_idx'),
            models.Index(fields=['workspace', 'contact'], name='pol_ws_con_idx'),
            models.Index(fields=['workspace', 'product'], name='pol_ws_prod_idx'),
        ]

    def __str__(self):
        return f"POL-{self.id}: {self.product_name} ({self.workspace_id})"
