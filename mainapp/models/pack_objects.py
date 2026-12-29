from decimal import Decimal

from django.db import models

from .crm import WorkspaceRecordBase


class Supplier(WorkspaceRecordBase):
    """Vendor or supplier record with contact info and what they supply."""

    OBJECT_KEY = 'supplier'

    STATUS_ACTIVE = 'Active'
    STATUS_INACTIVE = 'Inactive'
    DEFAULT_STATUSES = (STATUS_ACTIVE, STATUS_INACTIVE)

    name = models.CharField(max_length=255)
    contact_name = models.CharField(max_length=150, blank=True, default='')
    supplies = models.CharField(max_length=255, blank=True, default='')
    email = models.CharField(max_length=254, blank=True, default='')
    phone = models.CharField(max_length=64, blank=True, default='')
    city = models.CharField(max_length=120, blank=True, default='')
    status = models.CharField(max_length=32, default=STATUS_ACTIVE)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name', '-id']
        indexes = [
            models.Index(fields=['workspace', 'name'], name='sup_ws_name_idx'),
            models.Index(fields=['workspace', 'status', '-updated_at'], name='sup_ws_stat_upd_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class Purchase(WorkspaceRecordBase):
    """Goods ordered from a Supplier, optionally multi-line and receivable into Inventory."""

    OBJECT_KEY = 'purchase'

    STATUS_DRAFT = 'Draft'
    STATUS_ORDERED = 'Ordered'
    STATUS_RECEIVED = 'Received'
    STATUS_CANCELLED = 'Cancelled'
    DEFAULT_STATUSES = (STATUS_DRAFT, STATUS_ORDERED, STATUS_RECEIVED, STATUS_CANCELLED)

    title = models.CharField(max_length=255)
    supplier = models.ForeignKey(
        Supplier,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='purchases',
    )
    status = models.CharField(max_length=32, default=STATUS_DRAFT)
    order_date = models.DateField(null=True, blank=True)
    expected_date = models.DateField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    total_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal('0.00'),
    )
    inventory_received = models.BooleanField(default=False)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-order_date', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', '-order_date'], name='pur_ws_stat_date_idx'),
            models.Index(fields=['workspace', 'supplier'], name='pur_ws_sup_idx'),
        ]

    def __str__(self):
        return f"{self.title} ({self.workspace_id})"


class Shipment(WorkspaceRecordBase):
    """Movement of goods with status, origin, destination, and optional linked Invoice/Purchase/Account."""

    OBJECT_KEY = 'shipment'

    STATUS_PENDING = 'Pending'
    STATUS_IN_TRANSIT = 'In Transit'
    STATUS_DELIVERED = 'Delivered'
    STATUS_DELAYED = 'Delayed'
    STATUS_CANCELLED = 'Cancelled'
    DEFAULT_STATUSES = (
        STATUS_PENDING,
        STATUS_IN_TRANSIT,
        STATUS_DELIVERED,
        STATUS_DELAYED,
        STATUS_CANCELLED,
    )

    reference = models.CharField(max_length=120)
    status = models.CharField(max_length=32, default=STATUS_PENDING)
    origin = models.CharField(max_length=160, blank=True, default='')
    destination = models.CharField(max_length=160, blank=True, default='')
    carrier = models.CharField(max_length=120, blank=True, default='')
    shipped_at = models.DateField(null=True, blank=True)
    expected_date = models.DateField(null=True, blank=True)
    delivered_at = models.DateField(null=True, blank=True)
    invoice = models.ForeignKey(
        'mainapp.Invoice',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='shipments',
    )
    purchase = models.ForeignKey(
        Purchase,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='shipments',
    )
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='shipments',
    )
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-updated_at', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', '-updated_at'], name='shp_ws_stat_upd_idx'),
            models.Index(fields=['workspace', 'invoice'], name='shp_ws_inv_idx'),
            models.Index(fields=['workspace', 'purchase'], name='shp_ws_pur_idx'),
            models.Index(fields=['workspace', 'account'], name='shp_ws_acc_idx'),
        ]

    def __str__(self):
        return f"{self.reference} ({self.workspace_id})"


class Program(WorkspaceRecordBase):
    """Course or program offered by the workspace."""

    OBJECT_KEY = 'program'

    STATUS_DRAFT = 'Draft'
    STATUS_ACTIVE = 'Active'
    STATUS_COMPLETED = 'Completed'
    STATUS_ARCHIVED = 'Archived'
    DEFAULT_STATUSES = (STATUS_DRAFT, STATUS_ACTIVE, STATUS_COMPLETED, STATUS_ARCHIVED)

    name = models.CharField(max_length=255)
    code = models.CharField(max_length=64, blank=True, default='')
    status = models.CharField(max_length=32, default=STATUS_ACTIVE)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    capacity = models.PositiveIntegerField(null=True, blank=True)
    fee = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    description = models.TextField(blank=True, default='')
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name', '-id']
        indexes = [
            models.Index(fields=['workspace', 'name'], name='prg_ws_name_idx'),
            models.Index(fields=['workspace', 'status', '-updated_at'], name='prg_ws_stat_upd_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class Enrollment(WorkspaceRecordBase):
    """A Contact joined to a Program with status and start/end dates."""

    OBJECT_KEY = 'enrollment'

    STATUS_PENDING = 'Pending'
    STATUS_ACTIVE = 'Active'
    STATUS_COMPLETED = 'Completed'
    STATUS_WITHDRAWN = 'Withdrawn'
    DEFAULT_STATUSES = (STATUS_PENDING, STATUS_ACTIVE, STATUS_COMPLETED, STATUS_WITHDRAWN)

    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='enrollments',
    )
    program = models.ForeignKey(
        Program,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='enrollments',
    )
    status = models.CharField(max_length=32, default=STATUS_ACTIVE)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-start_date', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', '-start_date'], name='enr_ws_stat_date_idx'),
            models.Index(fields=['workspace', 'program'], name='enr_ws_prg_idx'),
            models.Index(fields=['workspace', 'contact'], name='enr_ws_con_idx'),
        ]

    def __str__(self):
        return f"ENR-{self.id} ({self.workspace_id})"


class Membership(WorkspaceRecordBase):
    """A Contact on a membership plan with status, dates, fee, and renewal lineage."""

    OBJECT_KEY = 'membership'

    STATUS_ACTIVE = 'Active'
    STATUS_PENDING = 'Pending'
    STATUS_EXPIRED = 'Expired'
    STATUS_RENEWED = 'Renewed'
    STATUS_CANCELLED = 'Cancelled'
    DEFAULT_STATUSES = (
        STATUS_ACTIVE,
        STATUS_PENDING,
        STATUS_EXPIRED,
        STATUS_RENEWED,
        STATUS_CANCELLED,
    )

    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='memberships',
    )
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='memberships',
    )
    renewed_from = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='renewals',
    )
    plan_name = models.CharField(max_length=160)
    status = models.CharField(max_length=32, default=STATUS_ACTIVE)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    fee = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-start_date', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', '-start_date'], name='mem_ws_stat_date_idx'),
            models.Index(fields=['workspace', 'contact'], name='mem_ws_con_idx'),
            models.Index(fields=['workspace', 'account'], name='mem_ws_acc_idx'),
        ]

    def __str__(self):
        return f"{self.plan_name} ({self.workspace_id})"


class Booking(WorkspaceRecordBase):
    """Reserved stay or resource with date-only span, status, and linked Contact."""

    OBJECT_KEY = 'booking'

    STATUS_PENDING = 'Pending'
    STATUS_CONFIRMED = 'Confirmed'
    STATUS_CHECKED_IN = 'Checked In'
    STATUS_COMPLETED = 'Completed'
    STATUS_CANCELLED = 'Cancelled'
    DEFAULT_STATUSES = (
        STATUS_PENDING,
        STATUS_CONFIRMED,
        STATUS_CHECKED_IN,
        STATUS_COMPLETED,
        STATUS_CANCELLED,
    )

    title = models.CharField(max_length=255)
    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='bookings',
    )
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='bookings',
    )
    resource_name = models.CharField(max_length=160, blank=True, default='')
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=32, default=STATUS_CONFIRMED)
    amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['start_date', '-id']
        indexes = [
            models.Index(fields=['workspace', 'status', 'start_date'], name='bkg_ws_stat_date_idx'),
            models.Index(fields=['workspace', 'contact'], name='bkg_ws_con_idx'),
            models.Index(fields=['workspace', 'account'], name='bkg_ws_acc_idx'),
        ]

    def __str__(self):
        return f"{self.title} ({self.workspace_id})"


class Vehicle(WorkspaceRecordBase):
    """Tracked vehicle with registration identity, type, status, assignee, and optional links."""

    OBJECT_KEY = 'vehicle'

    STATUS_ACTIVE = 'Active'
    STATUS_IN_SERVICE = 'In Service'
    STATUS_MAINTENANCE = 'Maintenance'
    STATUS_INACTIVE = 'Inactive'
    DEFAULT_STATUSES = (STATUS_ACTIVE, STATUS_IN_SERVICE, STATUS_MAINTENANCE, STATUS_INACTIVE)

    name = models.CharField(max_length=255)
    registration_number = models.CharField(max_length=80, blank=True, default='')
    vehicle_type = models.CharField(max_length=80, blank=True, default='')
    status = models.CharField(max_length=32, default=STATUS_ACTIVE)
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_vehicles',
    )
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='vehicles',
    )
    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='vehicles',
    )
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name', '-id']
        indexes = [
            models.Index(fields=['workspace', 'name'], name='veh_ws_name_idx'),
            models.Index(fields=['workspace', 'status', '-updated_at'], name='veh_ws_stat_upd_idx'),
            models.Index(fields=['workspace', 'account'], name='veh_ws_acc_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class Property(WorkspaceRecordBase):
    """Tracked site or unit with address, city, type, status, assignee, and optional links."""

    OBJECT_KEY = 'property'

    STATUS_AVAILABLE = 'Available'
    STATUS_OCCUPIED = 'Occupied'
    STATUS_UNDER_CONSTRUCTION = 'Under Construction'
    STATUS_MAINTENANCE = 'Maintenance'
    STATUS_SOLD = 'Sold'
    DEFAULT_STATUSES = (
        STATUS_AVAILABLE,
        STATUS_OCCUPIED,
        STATUS_UNDER_CONSTRUCTION,
        STATUS_MAINTENANCE,
        STATUS_SOLD,
    )

    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255, blank=True, default='')
    city = models.CharField(max_length=120, blank=True, default='')
    property_type = models.CharField(max_length=80, blank=True, default='')
    status = models.CharField(max_length=32, default=STATUS_AVAILABLE)
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_properties',
    )
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='properties',
    )
    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='properties',
    )
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name', '-id']
        indexes = [
            models.Index(fields=['workspace', 'name'], name='prp_ws_name_idx'),
            models.Index(fields=['workspace', 'status', '-updated_at'], name='prp_ws_stat_upd_idx'),
            models.Index(fields=['workspace', 'account'], name='prp_ws_acc_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"


class Asset(WorkspaceRecordBase):
    """Tracked owned item with serial/tag number, category, status, location, value, and assignee."""

    OBJECT_KEY = 'asset'

    STATUS_ACTIVE = 'Active'
    STATUS_IN_USE = 'In Use'
    STATUS_MAINTENANCE = 'Maintenance'
    STATUS_RETIRED = 'Retired'
    DEFAULT_STATUSES = (STATUS_ACTIVE, STATUS_IN_USE, STATUS_MAINTENANCE, STATUS_RETIRED)

    name = models.CharField(max_length=255)
    serial_number = models.CharField(max_length=120, blank=True, default='')
    category = models.CharField(max_length=120, blank=True, default='')
    status = models.CharField(max_length=32, default=STATUS_ACTIVE)
    location = models.CharField(max_length=160, blank=True, default='')
    purchase_date = models.DateField(null=True, blank=True)
    value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    assignee = models.ForeignKey(
        'mainapp.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_assets',
    )
    account = models.ForeignKey(
        'mainapp.Account',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assets',
    )
    contact = models.ForeignKey(
        'mainapp.Contact',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assets',
    )
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['name', '-id']
        indexes = [
            models.Index(fields=['workspace', 'name'], name='ast_ws_name_idx'),
            models.Index(fields=['workspace', 'status', '-updated_at'], name='ast_ws_stat_upd_idx'),
            models.Index(fields=['workspace', 'account'], name='ast_ws_acc_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.workspace_id})"
