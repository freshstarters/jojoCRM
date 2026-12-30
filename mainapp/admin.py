from django.contrib import admin
from .helpers.crm_errors import CrmDomainError
from .models import (
    AIAssistRun,
    Account,
    Activity,
    Appointment,
    Asset,
    AuditLog,
    Booking,
    Campaign,
    CampaignMember,
    Contact,
    ContactInquiry,
    Contract,
    CustomerSubscription,
    Deal,
    DuplicateSuggestion,
    Enrollment,
    ExternalIdentity,
    FileAttachment,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    Job,
    Lead,
    LineItem,
    Membership,
    PasskeyCredential,
    Payment,
    Pipeline,
    PipelineStage,
    Policy,
    Product,
    Program,
    Property,
    Purchase,
    RecordTag,
    Role,
    SeatBillingPayment,
    Shipment,
    SmsMessage,
    SmsWallet,
    SmsWalletTopUp,
    SmsWalletTransaction,
    StockTransfer,
    Supplier,
    Tag,
    Ticket,
    TicketStatus,
    TrialEmailRegistry,
    UnattendedAgentRun,
    User,
    Vehicle,
    Visit,
    Warehouse,
    WhatsAppConnection,
    Workspace,
    WorkspaceInvite,
    WorkspacePack,
    WorkspaceSeatSubscription,
    WorkspaceTable,
)
from .service.sms_wallet_service import resolve_sender_id_review


@admin.register(SmsWallet)
class SmsWalletAdmin(admin.ModelAdmin):
    list_display = (
        'workspace',
        'balance_ghs',
        'approved_sender_id',
        'pending_sender_id',
        'pending_sender_id_status',
        'updated_at',
    )
    search_fields = ('workspace__slug', 'workspace__name', 'approved_sender_id', 'pending_sender_id')
    actions = ('approve_pending_sender_id', 'reject_pending_sender_id')

    @admin.action(description='Approve pending Sender ID (after Arkesel approval)')
    def approve_pending_sender_id(self, request, queryset):
        approved = 0
        for wallet in queryset.select_related('workspace'):
            try:
                resolve_sender_id_review(
                    wallet.workspace,
                    approved=True,
                    actor_label=f'Admin ({request.user.email})',
                )
                approved += 1
            except CrmDomainError:
                continue
        self.message_user(request, f'Approved pending Sender ID for {approved} workspace(s).')

    @admin.action(description='Reject pending Sender ID')
    def reject_pending_sender_id(self, request, queryset):
        rejected = 0
        for wallet in queryset.select_related('workspace'):
            try:
                resolve_sender_id_review(
                    wallet.workspace,
                    approved=False,
                    reason='Rejected during Sender ID compliance review.',
                    actor_label=f'Admin ({request.user.email})',
                )
                rejected += 1
            except CrmDomainError:
                continue
        self.message_user(request, f'Rejected pending Sender ID for {rejected} workspace(s).')

@admin.register(WorkspaceSeatSubscription)
class WorkspaceSeatSubscriptionAdmin(admin.ModelAdmin):
    list_display = (
        'workspace',
        'status',
        'billing_interval',
        'payment_method',
        'auto_renew',
        'last_charge_status',
        'trial_ends_at',
        'current_period_end',
    )
    list_filter = ('status', 'billing_interval', 'payment_method', 'auto_renew')
    search_fields = ('workspace__slug', 'workspace__name', 'trial_email', 'paystack_customer_code')


@admin.register(ContactInquiry)
class ContactInquiryAdmin(admin.ModelAdmin):
    list_display = (
        'reference_code',
        'full_name',
        'email',
        'company_name',
        'topic',
        'email_dispatch_status',
        'created_at',
    )
    list_filter = ('topic', 'email_dispatch_status', 'email_dispatched', 'created_at')
    search_fields = ('reference_code', 'full_name', 'email', 'company_name', 'message')
    readonly_fields = (
        'reference_code',
        'source_ip',
        'email_dispatched',
        'email_dispatch_status',
        'email_dispatch_error',
        'created_at',
    )


admin.site.register(Workspace)
admin.site.register(TrialEmailRegistry)
admin.site.register(SeatBillingPayment)
admin.site.register(WorkspacePack)
admin.site.register(WorkspaceTable)
admin.site.register(AIAssistRun)
admin.site.register(DuplicateSuggestion)
admin.site.register(UnattendedAgentRun)
admin.site.register(Role)
admin.site.register(User)
admin.site.register(ExternalIdentity)
admin.site.register(PasskeyCredential)
admin.site.register(WorkspaceInvite)
admin.site.register(AuditLog)
admin.site.register(Account)
admin.site.register(Contact)
admin.site.register(Lead)
admin.site.register(Deal)
admin.site.register(Pipeline)
admin.site.register(PipelineStage)
admin.site.register(Job)
admin.site.register(Appointment)
admin.site.register(Visit)
admin.site.register(TicketStatus)
admin.site.register(Ticket)
admin.site.register(Campaign)
admin.site.register(CampaignMember)
admin.site.register(Activity)
admin.site.register(WhatsAppConnection)
admin.site.register(Product)
admin.site.register(Supplier)
admin.site.register(Purchase)
admin.site.register(Shipment)
admin.site.register(Program)
admin.site.register(Enrollment)
admin.site.register(Membership)
admin.site.register(Booking)
admin.site.register(Vehicle)
admin.site.register(Property)
admin.site.register(Asset)
admin.site.register(Warehouse)
admin.site.register(InventoryStock)
admin.site.register(StockTransfer)
admin.site.register(InvoiceStatus)
admin.site.register(Invoice)
admin.site.register(Contract)
admin.site.register(CustomerSubscription)
admin.site.register(Policy)
admin.site.register(LineItem)
admin.site.register(Payment)
admin.site.register(Tag)
admin.site.register(RecordTag)
admin.site.register(FileAttachment)
admin.site.register(SmsWalletTopUp)
admin.site.register(SmsWalletTransaction)
admin.site.register(SmsMessage)
