from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import (
    Account,
    Activity,
    Appointment,
    Asset,
    AutomationRule,
    Booking,
    Campaign,
    CampaignMember,
    Contact,
    Contract,
    CustomField,
    CustomRecord,
    CustomTable,
    CustomerSubscription,
    Deal,
    Enrollment,
    FileAttachment,
    InventoryStock,
    Invoice,
    InvoiceStatus,
    Job,
    Lead,
    LineItem,
    Membership,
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
    SavedView,
    Shipment,
    StockTransfer,
    Supplier,
    Tag,
    Ticket,
    TicketStatus,
    User,
    Vehicle,
    Visit,
    Warehouse,
    Workspace,
    WorkspacePack,
    WorkspaceTable,
)
from .service.cache_service import (
    ALL_WORKSPACE_DOMAINS,
    DOMAIN_CATALOG,
    DOMAIN_LOOKUP_RECORDS,
    DOMAIN_MEMBERS,
    DOMAIN_RECORDS,
    DOMAIN_ROLES,
    invalidate_workspace_cache,
)
from .service.session_service import (
    mark_session_logged_out,
    record_user_session,
    sync_session_version,
)


@receiver(user_logged_in)
def handle_user_logged_in(sender, request, user, **kwargs):
    """Persist session_version and record tracked UserSession when a session starts."""
    sync_session_version(request, user)
    try:
        record_user_session(request, user)
    except Exception:
        pass


@receiver(user_logged_out)
def handle_user_logged_out(sender, request, user, **kwargs):
    """Mark the tracked UserSession row as revoked on logout."""
    session = getattr(request, 'session', None)
    session_key = getattr(session, 'session_key', None) if session is not None else None
    try:
        mark_session_logged_out(session_key)
    except Exception:
        pass


@receiver(post_save, sender=Workspace)
def invalidate_on_workspace_save(sender, instance, **kwargs):
    invalidate_workspace_cache(instance.pk, domains=(DOMAIN_CATALOG,))


@receiver(post_delete, sender=Workspace)
def invalidate_on_workspace_delete(sender, instance, **kwargs):
    invalidate_workspace_cache(instance.pk, domains=ALL_WORKSPACE_DOMAINS)


@receiver(post_save, sender=WorkspacePack)
@receiver(post_delete, sender=WorkspacePack)
@receiver(post_save, sender=WorkspaceTable)
@receiver(post_delete, sender=WorkspaceTable)
def invalidate_on_catalog_model_change(sender, instance, **kwargs):
    invalidate_workspace_cache(getattr(instance, 'workspace_id', None), domains=(DOMAIN_CATALOG,))


@receiver(post_save, sender=CustomTable)
@receiver(post_delete, sender=CustomTable)
@receiver(post_save, sender=CustomField)
@receiver(post_delete, sender=CustomField)
def invalidate_on_custom_schema_change(sender, instance, **kwargs):
    workspace_id = getattr(instance, 'workspace_id', None)
    if workspace_id is None and hasattr(instance, 'table_id'):
        try:
            workspace_id = instance.table.workspace_id
        except Exception:
            workspace_id = None
    invalidate_workspace_cache(
        workspace_id,
        domains=(DOMAIN_CATALOG, DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS),
    )


@receiver(post_save, sender=Role)
@receiver(post_delete, sender=Role)
def invalidate_on_role_change(sender, instance, **kwargs):
    invalidate_workspace_cache(getattr(instance, 'workspace_id', None), domains=(DOMAIN_ROLES,))


@receiver(post_save, sender=User)
def invalidate_on_user_save(sender, instance, update_fields=None, **kwargs):
    if update_fields is not None and frozenset(update_fields) <= {'last_login'}:
        return
    invalidate_workspace_cache(
        getattr(instance, 'workspace_id', None),
        domains=(DOMAIN_MEMBERS, DOMAIN_ROLES),
    )


@receiver(post_delete, sender=User)
def invalidate_on_user_delete(sender, instance, **kwargs):
    invalidate_workspace_cache(
        getattr(instance, 'workspace_id', None),
        domains=(DOMAIN_MEMBERS, DOMAIN_ROLES),
    )


@receiver(post_save, sender=Pipeline)
@receiver(post_delete, sender=Pipeline)
@receiver(post_save, sender=PipelineStage)
@receiver(post_delete, sender=PipelineStage)
@receiver(post_save, sender=InvoiceStatus)
@receiver(post_delete, sender=InvoiceStatus)
@receiver(post_save, sender=TicketStatus)
@receiver(post_delete, sender=TicketStatus)
@receiver(post_save, sender=Product)
@receiver(post_delete, sender=Product)
@receiver(post_save, sender=Warehouse)
@receiver(post_delete, sender=Warehouse)
@receiver(post_save, sender=Account)
@receiver(post_delete, sender=Account)
@receiver(post_save, sender=Contact)
@receiver(post_delete, sender=Contact)
@receiver(post_save, sender=Supplier)
@receiver(post_delete, sender=Supplier)
@receiver(post_save, sender=Program)
@receiver(post_delete, sender=Program)
def invalidate_on_lookup_record_change(sender, instance, **kwargs):
    invalidate_workspace_cache(
        getattr(instance, 'workspace_id', None),
        domains=(DOMAIN_RECORDS, DOMAIN_LOOKUP_RECORDS),
    )


@receiver(post_save, sender=Activity)
@receiver(post_delete, sender=Activity)
@receiver(post_save, sender=Lead)
@receiver(post_delete, sender=Lead)
@receiver(post_save, sender=Deal)
@receiver(post_delete, sender=Deal)
@receiver(post_save, sender=Job)
@receiver(post_delete, sender=Job)
@receiver(post_save, sender=Appointment)
@receiver(post_delete, sender=Appointment)
@receiver(post_save, sender=Visit)
@receiver(post_delete, sender=Visit)
@receiver(post_save, sender=Ticket)
@receiver(post_delete, sender=Ticket)
@receiver(post_save, sender=Campaign)
@receiver(post_delete, sender=Campaign)
@receiver(post_save, sender=CampaignMember)
@receiver(post_delete, sender=CampaignMember)
@receiver(post_save, sender=Invoice)
@receiver(post_delete, sender=Invoice)
@receiver(post_save, sender=Contract)
@receiver(post_delete, sender=Contract)
@receiver(post_save, sender=CustomerSubscription)
@receiver(post_delete, sender=CustomerSubscription)
@receiver(post_save, sender=Policy)
@receiver(post_delete, sender=Policy)
@receiver(post_save, sender=LineItem)
@receiver(post_delete, sender=LineItem)
@receiver(post_save, sender=Payment)
@receiver(post_delete, sender=Payment)
@receiver(post_save, sender=InventoryStock)
@receiver(post_delete, sender=InventoryStock)
@receiver(post_save, sender=StockTransfer)
@receiver(post_delete, sender=StockTransfer)
@receiver(post_save, sender=Purchase)
@receiver(post_delete, sender=Purchase)
@receiver(post_save, sender=Shipment)
@receiver(post_delete, sender=Shipment)
@receiver(post_save, sender=Vehicle)
@receiver(post_delete, sender=Vehicle)
@receiver(post_save, sender=Property)
@receiver(post_delete, sender=Property)
@receiver(post_save, sender=Booking)
@receiver(post_delete, sender=Booking)
@receiver(post_save, sender=Enrollment)
@receiver(post_delete, sender=Enrollment)
@receiver(post_save, sender=Membership)
@receiver(post_delete, sender=Membership)
@receiver(post_save, sender=Asset)
@receiver(post_delete, sender=Asset)
@receiver(post_save, sender=CustomRecord)
@receiver(post_delete, sender=CustomRecord)
@receiver(post_save, sender=SavedView)
@receiver(post_delete, sender=SavedView)
@receiver(post_save, sender=AutomationRule)
@receiver(post_delete, sender=AutomationRule)
@receiver(post_save, sender=Tag)
@receiver(post_delete, sender=Tag)
@receiver(post_save, sender=RecordTag)
@receiver(post_delete, sender=RecordTag)
@receiver(post_save, sender=FileAttachment)
@receiver(post_delete, sender=FileAttachment)
def invalidate_on_crm_record_change(sender, instance, **kwargs):
    invalidate_workspace_cache(
        getattr(instance, 'workspace_id', None),
        domains=(DOMAIN_RECORDS,),
    )
