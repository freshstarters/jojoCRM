"""Idempotent Sprint 4 demo seed extension for workspace Tags and RecordTag assignments (S4.3 / S4.8)."""

from __future__ import annotations

from ..models import (
    Account,
    Appointment,
    AuditLog,
    Campaign,
    Contact,
    Contract,
    CustomerSubscription,
    Deal,
    Invoice,
    Job,
    Lead,
    Policy,
    Product,
    RecordTag,
    Tag,
    Ticket,
    Visit,
)
from .audit_service import record_audit_event
from .demo_seed_service import register_demo_seed_extension

EXTENSION_NAME = 'sprint4_tags'

SEED_TAGS = (
    ('VIP', 'indigo'),
    ('Priority', 'warn'),
    ('Enterprise', 'info'),
    ('Follow-up', 'teal'),
    ('Renewal', 'violet'),
)


def seed_tag_demo_data(ctx) -> dict[str, int]:
    """Idempotently seed workspace Tags and attach them across seeded CRM records."""
    ws = ctx.workspace
    owner = ctx.owner

    tags_by_name: dict[str, Tag] = {}
    created_tags = 0
    for name, color in SEED_TAGS:
        tag = Tag.objects.filter(workspace=ws, name__iexact=name).first()
        if tag is None:
            tag = Tag.objects.create(
                workspace=ws,
                name=name,
                color=color,
                created_by=owner,
            )
            created_tags += 1
            if not AuditLog.objects.filter(
                workspace=ws,
                object_type='tag',
                object_id=str(tag.id),
                action=AuditLog.ACTION_CREATE,
                field_name='name',
            ).exists():
                record_audit_event(
                    workspace=ws,
                    object_type='tag',
                    object_id=tag.id,
                    record_label=tag.name,
                    action=AuditLog.ACTION_CREATE,
                    field_name='name',
                    previous_value=None,
                    new_value=tag.name,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=owner,
                )
        tags_by_name[name] = tag

    tag_list = [tags_by_name[name] for name, _ in SEED_TAGS]
    created_links = 0

    def attach(object_key: str, records, start_offset: int = 0) -> None:
        nonlocal created_links
        for idx, rec in enumerate(list(records)[:3]):
            primary_tag = tag_list[(idx + start_offset) % len(tag_list)]
            _, created = RecordTag.objects.get_or_create(
                workspace=ws,
                tag=primary_tag,
                target_object_type=object_key,
                target_object_id=rec.id,
                defaults={'created_by': owner},
            )
            if created:
                created_links += 1
            if idx == 0:
                secondary_tag = tag_list[(idx + start_offset + 1) % len(tag_list)]
                _, sec_created = RecordTag.objects.get_or_create(
                    workspace=ws,
                    tag=secondary_tag,
                    target_object_type=object_key,
                    target_object_id=rec.id,
                    defaults={'created_by': owner},
                )
                if sec_created:
                    created_links += 1

    attach('account', ctx.accounts or Account.objects.filter(workspace=ws).order_by('id')[:3], 0)
    attach('contact', ctx.contacts or Contact.objects.filter(workspace=ws).order_by('id')[:3], 1)
    attach('lead', ctx.leads or Lead.objects.filter(workspace=ws).order_by('id')[:3], 2)
    attach('deal', ctx.deals or Deal.objects.filter(workspace=ws).order_by('id')[:3], 3)

    for offset, (obj_key, model_cls) in enumerate(
        (
            ('ticket', Ticket),
            ('job', Job),
            ('appointment', Appointment),
            ('visit', Visit),
            ('product', Product),
            ('invoice', Invoice),
            ('contract', Contract),
            ('customer_subscription', CustomerSubscription),
            ('policy', Policy),
            ('campaign', Campaign),
        ),
        start=4,
    ):
        qs = model_cls.objects.filter(workspace=ws).order_by('id')[:3]
        if qs:
            attach(obj_key, qs, offset)

    return {
        'tags': created_tags,
        'record_tags': created_links,
    }


def register_tag_seed_extension() -> None:
    """Register the Sprint 4 tag demo seed extension idempotently."""
    register_demo_seed_extension(EXTENSION_NAME, seed_tag_demo_data)
