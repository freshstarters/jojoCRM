"""Idempotent Sprint 4 demo seed extension for sample Campaigns and member lists (S4.2)."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from ..models import AuditLog, Campaign, CampaignMember
from .audit_service import record_audit_event
from .demo_seed_service import DemoSeedContext, register_demo_seed_extension

EXTENSION_NAME = 'sprint4_campaigns'


def _campaign_specs_for_pack(pack_key: str, workspace_name: str) -> tuple[dict, ...]:
    if pack_key == 'retail_trading':
        return (
            {
                'name': 'Accra Weekend Appliance Showcase',
                'channel': Campaign.CHANNEL_EMAIL,
                'status': Campaign.STATUS_PLANNED,
                'start_offset': 2,
                'end_offset': 16,
                'subject': 'New Osu Showroom Arrivals & Wholesale Bundle Pricing (GHS)',
                'message_body': (
                    'Hello, explore our latest kitchenware and backup power bundles in Accra and Kumasi '
                    'with trade volume pricing.'
                ),
                'notes': 'Email outreach planned for retail buyers and warm inquiries.',
                'contact_indices': (0, 2, 4),
                'lead_indices': (0,),
                'days_ago': 3,
            },
            {
                'name': 'Kumasi & Tema Restock SMS Alert',
                'channel': Campaign.CHANNEL_SMS,
                'status': Campaign.STATUS_DRAFT,
                'start_offset': 5,
                'end_offset': 12,
                'subject': '',
                'message_body': (
                    'Osu Market & Trading: Fresh Tema port stock landed. Call +233 30 266 5412 for '
                    'priority dispatch. Reply STOP to opt out.'
                ),
                'notes': 'Draft SMS list including both consented and unconsented prospects for QA.',
                'contact_indices': (0, 1, 2),
                'lead_indices': (0, 1),
                'days_ago': 2,
            },
            {
                'name': 'Showroom VIP Follow-up Calls',
                'channel': Campaign.CHANNEL_CALL,
                'status': Campaign.STATUS_DRAFT,
                'start_offset': 1,
                'end_offset': 9,
                'subject': '',
                'message_body': 'Confirm Q2 restock quantities and delivery windows with store directors.',
                'notes': 'Phone-call task list saved in Draft (no call activities generated until run in Sprint 6).',
                'contact_indices': (1, 3),
                'lead_indices': (1,),
                'days_ago': 1,
            },
        )

    return (
        {
            'name': f'{workspace_name} Quarterly Email Brief',
            'channel': Campaign.CHANNEL_EMAIL,
            'status': Campaign.STATUS_PLANNED,
            'start_offset': 3,
            'end_offset': 18,
            'subject': f'{workspace_name}: Quarterly Update & Service Availability',
            'message_body': 'Scheduled seasonal update for active contacts and prospective inquiries.',
            'notes': 'Planned email outreach saved for upcoming window.',
            'contact_indices': (0, 1),
            'lead_indices': (0,),
            'days_ago': 3,
        },
        {
            'name': 'Service Reminder SMS Broadcast',
            'channel': Campaign.CHANNEL_SMS,
            'status': Campaign.STATUS_DRAFT,
            'start_offset': 6,
            'end_offset': 14,
            'subject': '',
            'message_body': (
                f'{workspace_name}: Book your next review slot in Accra or Kumasi. Reply STOP to opt out.'
            ),
            'notes': 'Draft SMS campaign awaiting sender ID and send window.',
            'contact_indices': (0, 2),
            'lead_indices': (0, 1),
            'days_ago': 2,
        },
        {
            'name': 'Retention Check-in Call List',
            'channel': Campaign.CHANNEL_CALL,
            'status': Campaign.STATUS_DRAFT,
            'start_offset': 2,
            'end_offset': 10,
            'subject': '',
            'message_body': 'Follow up on open proposals and schedule account check-in calls.',
            'notes': 'Draft phone-call campaign ready for team review.',
            'contact_indices': (1, 2),
            'lead_indices': (),
            'days_ago': 1,
        },
    )


def seed_campaign_demo_data(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently seed Draft/Planned Campaigns and Lead/Contact member lists on Campaign-enabled workspaces."""
    ws = ctx.workspace
    enabled = ctx.enabled_tables
    if 'campaign' not in enabled:
        return {'campaigns': 0, 'campaign_members': 0}

    owner = ctx.owner
    today = timezone.localdate()
    now = timezone.now()
    contacts = ctx.contacts
    leads = [ld for ld in ctx.leads if getattr(ld, 'status', 'open') == 'open'] or ctx.leads
    lead_enabled = 'lead' in enabled

    created_campaigns = 0
    created_members = 0

    for spec in _campaign_specs_for_pack(ctx.business_type.key, ws.name):
        campaign, camp_created = Campaign.objects.get_or_create(
            workspace=ws,
            name=spec['name'],
            defaults={
                'owner': owner,
                'created_by': owner,
                'visibility': 'workspace',
                'channel': spec['channel'],
                'status': spec['status'],
                'start_date': today + timedelta(days=spec['start_offset']),
                'end_date': today + timedelta(days=spec['end_offset']),
                'subject': spec['subject'],
                'message_body': spec['message_body'],
                'notes': spec['notes'],
            },
        )
        if camp_created:
            created_campaigns += 1
            if not AuditLog.objects.filter(
                workspace=ws,
                object_type='campaign',
                object_id=str(campaign.id),
                action=AuditLog.ACTION_CREATE,
                field_name='record',
            ).exists():
                record_audit_event(
                    workspace=ws,
                    object_type='campaign',
                    object_id=campaign.id,
                    record_label=campaign.name,
                    action=AuditLog.ACTION_CREATE,
                    field_name='record',
                    previous_value=None,
                    new_value=campaign.name,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=owner,
                    record=campaign,
                    created_at=now - timedelta(days=spec['days_ago']),
                )

        added_contact_ids: set[int] = set()
        for idx in spec['contact_indices']:
            if not contacts:
                break
            contact = contacts[idx % len(contacts)]
            if contact.id in added_contact_ids:
                continue
            added_contact_ids.add(contact.id)
            _, mem_created = CampaignMember.objects.get_or_create(
                workspace=ws,
                campaign=campaign,
                contact=contact,
                defaults={
                    'member_type': CampaignMember.MEMBER_TYPE_CONTACT,
                    'added_by': owner,
                },
            )
            if mem_created:
                created_members += 1

        if lead_enabled and leads:
            added_lead_ids: set[int] = set()
            for idx in spec['lead_indices']:
                lead = leads[idx % len(leads)]
                if lead.id in added_lead_ids:
                    continue
                added_lead_ids.add(lead.id)
                _, mem_created = CampaignMember.objects.get_or_create(
                    workspace=ws,
                    campaign=campaign,
                    lead=lead,
                    defaults={
                        'member_type': CampaignMember.MEMBER_TYPE_LEAD,
                        'added_by': owner,
                    },
                )
                if mem_created:
                    created_members += 1

    return {
        'campaigns': created_campaigns,
        'campaign_members': created_members,
    }


def register_campaign_seed_extension() -> None:
    """Register the Sprint 4 campaign demo seed extension idempotently."""
    register_demo_seed_extension(EXTENSION_NAME, seed_campaign_demo_data)
