"""Idempotent Sprint 6 demo seed extension for Messaging, SMS Wallet, Campaigns, Automations, and Avatars (S6.7)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from ..models import (
    Activity,
    AuditLog,
    AutomationExecution,
    AutomationRule,
    Campaign,
    CampaignMember,
    Contact,
    CustomField,
    CustomTable,
    Deal,
    InAppNotification,
    Lead,
    SmsMessage,
    SmsWallet,
    SmsWalletTopUp,
    SmsWalletTransaction,
    User,
    WorkspaceRecordBase,
)
from .audit_service import record_audit_event
from .demo_seed_service import (
    HEADLINE_QA_PACK_KEYS,
    DemoSeedContext,
    register_demo_seed_extension,
)
from .theme_service import build_demo_user_avatar_png

EXTENSION_NAME = 'sprint6_messaging_automations'

_DEFAULT_SEED_SMS_RATE = Decimal('0.05')
_DEFAULT_OPT_OUT_TEXT = 'Reply STOP to opt out.'

_SENDER_ID_BY_PACK: dict[str, str] = {
    'general_services': 'KoraService',
    'retail_trading': 'OsuMarket',
    'healthcare_wellness': 'CareClinic',
    'financial_services': 'AccraRidge',
    'wholesale_distribution': 'TemaBulk',
    'agriculture_agribusiness': 'TechimanAgr',
    'food_beverage': 'LaboneRoast',
    'education': 'LegonCrest',
    'construction_real_estate': 'AirportEst',
    'transport_logistics_storage': 'TakoradiLog',
    'ict_digital_services': 'SpintexSys',
    'professional_services': 'DzorwuluLaw',
    'hospitality_tourism': 'CapeSuites',
    'manufacturing_light_industry': 'TemaPack',
    'telecom_airtime_services': 'AdomFibre',
}


def _resolve_seed_sms_rate() -> Decimal:
    raw = str(getattr(settings, 'SMS_RATE_PER_SEGMENT_GHS', '') or '').strip()
    if raw:
        try:
            val = Decimal(raw)
            if val > Decimal('0.00'):
                return val.quantize(Decimal('0.01'))
        except Exception:
            pass
    return _DEFAULT_SEED_SMS_RATE


def _sender_id_for_context(ctx: DemoSeedContext) -> str:
    if ctx.workspace.slug == 'demo-platform-dev':
        return 'jojoCRMDev'
    pack_key = ctx.business_type.key
    if pack_key in _SENDER_ID_BY_PACK:
        return _SENDER_ID_BY_PACK[pack_key][:11]
    cleaned = ''.join(ch for ch in ctx.business_type.label if ch.isalnum())
    return (cleaned[:11] or 'jojoCRM')[:11]


def _normalize_demo_phone(raw_phone: str) -> str:
    digits = ''.join(ch for ch in str(raw_phone or '') if ch.isdigit())
    if not digits:
        return ''
    if digits.startswith('0') and len(digits) == 10:
        return f'+233{digits[1:]}'
    if digits.startswith('233'):
        return f'+{digits}'
    return f'+{digits}'


def _seed_email_activities(ctx: DemoSeedContext) -> dict[str, int]:
    ws = ctx.workspace
    now = timezone.now()
    created = 0

    if ctx.contacts:
        primary_contact = ctx.contacts[0]
        contact_email = primary_contact.email or f'contact@{ws.slug}.demo.gh'

        outbound_ext_id = f'demo-s6-email-out-{ws.slug}-001'
        if not Activity.objects.filter(
            workspace=ws,
            activity_type=Activity.TYPE_EMAIL,
            target_object_type='contact',
            target_object_id=primary_contact.id,
            email_provider='google',
            external_message_id=outbound_ext_id,
        ).exists():
            sent_ts = now - timedelta(days=2, hours=3)
            Activity.objects.create(
                workspace=ws,
                owner=ctx.owner,
                created_by=ctx.owner,
                assignee=ctx.owner,
                visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                activity_type=Activity.TYPE_EMAIL,
                target_object_type='contact',
                target_object_id=primary_contact.id,
                summary=f'Sent Q2 service schedule & GHS quotation to {primary_contact.name}',
                is_completed=True,
                email_subject=f'{ws.name}: Q2 Schedule & Pricing Summary (GHS)',
                email_from=ctx.owner.email,
                email_to=[contact_email],
                email_cc=[ctx.staff.email] if ctx.staff else [],
                email_bcc=[],
                email_body=(
                    f'Hello {primary_contact.name},\n\n'
                    f'Please find our updated Q2 service timeline and GHS pricing summary for {ws.name}. '
                    f'Let us know if Thursday 10:00 GMT works for a quick review.\n\n'
                    f'Best regards,\n{ctx.owner.email}'
                ),
                email_provider='google',
                email_direction='outbound',
                external_message_id=outbound_ext_id,
                internet_message_id=f'<{outbound_ext_id}@demo.jojocrm.gh>',
                email_attachment_count=0,
                sent_at=sent_ts,
            )
            created += 1

        inbound_ext_id = f'demo-s6-email-in-{ws.slug}-001'
        if not Activity.objects.filter(
            workspace=ws,
            activity_type=Activity.TYPE_EMAIL,
            target_object_type='contact',
            target_object_id=primary_contact.id,
            email_provider='google',
            external_message_id=inbound_ext_id,
        ).exists():
            recv_ts = now - timedelta(days=1, hours=5)
            Activity.objects.create(
                workspace=ws,
                owner=ctx.owner,
                created_by=ctx.owner,
                assignee=ctx.owner,
                visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                activity_type=Activity.TYPE_EMAIL,
                target_object_type='contact',
                target_object_id=primary_contact.id,
                summary=f'Synced reply from {primary_contact.name}: Re: Q2 Schedule & Pricing Summary (GHS)',
                is_completed=True,
                email_subject=f'Re: {ws.name}: Q2 Schedule & Pricing Summary (GHS)',
                email_from=contact_email,
                email_to=[ctx.owner.email],
                email_cc=[],
                email_bcc=[],
                email_body=(
                    f'Hi team,\n\nThanks for sending the schedule over. Thursday at 10:00 GMT works for us. '
                    f'I also attached our updated PO reference on the original thread.'
                ),
                email_provider='google',
                email_direction='inbound',
                external_message_id=inbound_ext_id,
                internet_message_id=f'<{inbound_ext_id}@demo.jojocrm.gh>',
                email_attachment_count=1,
                sent_at=recv_ts,
            )
            created += 1

    if 'lead' in ctx.enabled_tables and ctx.leads:
        open_lead = next((ld for ld in ctx.leads if ld.status == Lead.STATUS_OPEN), ctx.leads[0])
        lead_email = open_lead.email or f'lead@{ws.slug}.demo.gh'
        lead_ext_id = f'demo-s6-email-lead-{ws.slug}-001'
        if not Activity.objects.filter(
            workspace=ws,
            activity_type=Activity.TYPE_EMAIL,
            target_object_type='lead',
            target_object_id=open_lead.id,
            email_provider='microsoft',
            external_message_id=lead_ext_id,
        ).exists():
            Activity.objects.create(
                workspace=ws,
                owner=open_lead.owner or ctx.staff or ctx.owner,
                created_by=ctx.staff or ctx.owner,
                assignee=ctx.staff or ctx.owner,
                visibility=open_lead.visibility or WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                shared_role=open_lead.shared_role,
                activity_type=Activity.TYPE_EMAIL,
                target_object_type='lead',
                target_object_id=open_lead.id,
                summary=f'Introductory email sent to {open_lead.name}',
                is_completed=True,
                email_subject=f'Introduction from {ws.name}',
                email_from=(ctx.staff or ctx.owner).email,
                email_to=[lead_email],
                email_cc=[],
                email_bcc=[],
                email_body=(
                    f'Hello {open_lead.name},\n\n'
                    f'Thank you for reaching out to {ws.name}. We would be glad to prepare a tailored GHS proposal.'
                ),
                email_provider='microsoft',
                email_direction='outbound',
                external_message_id=lead_ext_id,
                internet_message_id=f'<{lead_ext_id}@demo.jojocrm.gh>',
                email_attachment_count=0,
                sent_at=now - timedelta(days=3, hours=2),
            )
            created += 1

    return {'email_activities': created}


def _seed_sms_wallet_and_messages(ctx: DemoSeedContext) -> tuple[SmsWallet, dict[str, int]]:
    ws = ctx.workspace
    now = timezone.now()
    rate = _resolve_seed_sms_rate()
    sender_id = _sender_id_for_context(ctx)
    is_low_balance_qa = ctx.business_type.key == 'financial_services' and ws.slug != 'demo-platform-dev'
    has_pending_sender = ctx.business_type.key in ('general_services', 'healthcare_wellness')

    # Calculate deterministic top-up amount so financial_services ends at GHS 0.02 after
    # 1 standalone SMS (rate) + 2 Sent-campaign SMS messages (when campaign is enabled).
    consented_contacts = [c for c in ctx.contacts if getattr(c, 'sms_consent', False) and c.phone]
    campaign_sms_count = min(2, len(consented_contacts)) if 'campaign' in ctx.enabled_tables else 0
    standalone_sms_count = 1 if consented_contacts else 0
    total_seeded_debit = rate * Decimal(standalone_sms_count + campaign_sms_count)

    topup_amount = (
        (total_seeded_debit + Decimal('0.02')).quantize(Decimal('0.01'))
        if is_low_balance_qa
        else Decimal('150.00')
    )

    wallet, wallet_created = SmsWallet.objects.get_or_create(
        workspace=ws,
        defaults={
            'balance_ghs': Decimal('0.00'),
            'approved_sender_id': sender_id,
            'approved_sender_id_at': now - timedelta(days=14),
            'pending_sender_id': f'{sender_id[:7]}QA' if has_pending_sender else '',
            'pending_sender_id_status': (
                SmsWallet.PENDING_STATUS_PENDING if has_pending_sender else SmsWallet.PENDING_STATUS_NONE
            ),
            'pending_sender_id_submitted_by': ctx.owner if has_pending_sender else None,
            'pending_sender_id_submitted_at': (now - timedelta(days=1)) if has_pending_sender else None,
            'opt_out_text': _DEFAULT_OPT_OUT_TEXT,
            'inbound_shortcode': '1414' if ctx.business_type.key in HEADLINE_QA_PACK_KEYS else '',
        },
    )

    topup_ref = f'DEMO-TOPUP-{ws.slug[:50]}-001'
    topup, topup_created = SmsWalletTopUp.objects.get_or_create(
        reference=topup_ref,
        defaults={
            'workspace': ws,
            'wallet': wallet,
            'initiated_by': ctx.owner,
            'amount_ghs': topup_amount,
            'currency': 'GHS',
            'channels': ['mobile_money', 'card'],
            'payment_channel': 'mobile_money',
            'status': SmsWalletTopUp.STATUS_SUCCEEDED,
            'paystack_transaction_id': f'ps-demo-{ws.id}-001',
            'paid_at': now - timedelta(days=7),
        },
    )

    txns_created = 0
    if topup_created or not SmsWalletTransaction.objects.filter(workspace=ws, top_up=topup).exists():
        bal_before = wallet.balance_ghs
        bal_after = bal_before + topup.amount_ghs
        SmsWalletTransaction.objects.create(
            workspace=ws,
            wallet=wallet,
            kind=SmsWalletTransaction.KIND_TOP_UP,
            amount_ghs=topup.amount_ghs,
            balance_before_ghs=bal_before,
            balance_after_ghs=bal_after,
            description=f'Paystack top-up (mobile_money) ({topup.reference})',
            top_up=topup,
            actor_user=ctx.owner,
            created_at=now - timedelta(days=7),
        )
        wallet.balance_ghs = bal_after
        wallet.save(update_fields=['balance_ghs', 'updated_at'])
        txns_created += 1

    sms_created = 0
    sms_activities_created = 0

    if consented_contacts:
        target = consented_contacts[0]
        norm_phone = _normalize_demo_phone(target.phone)
        prov_msg_id = f'demo-s6-sms-{ws.slug}-001'
        msg_body = f'Hello {target.name}, your {ws.name} account review is scheduled for this week.'
        final_body = f'{msg_body} {_DEFAULT_OPT_OUT_TEXT}'

        sms_msg, sms_msg_created = SmsMessage.objects.get_or_create(
            workspace=ws,
            provider_message_id=prov_msg_id,
            defaults={
                'wallet': wallet,
                'campaign': None,
                'sent_by': ctx.owner,
                'sender_id': wallet.approved_sender_id or sender_id,
                'recipient_object_type': SmsMessage.RECIPIENT_CONTACT,
                'recipient_object_id': target.id,
                'recipient_name': target.name,
                'recipient_phone': target.phone,
                'normalized_phone': norm_phone,
                'message_body': msg_body,
                'final_body': final_body,
                'segment_count': 1,
                'rate_per_segment_ghs': rate,
                'cost_ghs': rate,
                'status': SmsMessage.STATUS_SENT,
                'provider': 'arkesel',
                'sent_at': now - timedelta(days=3),
                'created_at': now - timedelta(days=3),
            },
        )
        if sms_msg_created:
            sms_created += 1
            bal_before = wallet.balance_ghs
            bal_after = max(Decimal('0.00'), bal_before - rate)
            SmsWalletTransaction.objects.create(
                workspace=ws,
                wallet=wallet,
                kind=SmsWalletTransaction.KIND_SMS_DEBIT,
                amount_ghs=-rate,
                balance_before_ghs=bal_before,
                balance_after_ghs=bal_after,
                description=f'SMS (1 seg) to {target.name} ({norm_phone})',
                sms_message=sms_msg,
                actor_user=ctx.owner,
                created_at=now - timedelta(days=3),
            )
            wallet.balance_ghs = bal_after
            wallet.save(update_fields=['balance_ghs', 'updated_at'])
            txns_created += 1

        if not Activity.objects.filter(
            workspace=ws,
            activity_type=Activity.TYPE_SMS,
            sms_message=sms_msg,
        ).exists():
            Activity.objects.create(
                workspace=ws,
                owner=target.owner or ctx.owner,
                created_by=ctx.owner,
                assignee=ctx.owner,
                visibility=target.visibility or WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                shared_role=target.shared_role,
                activity_type=Activity.TYPE_SMS,
                target_object_type='contact',
                target_object_id=target.id,
                summary=f'SMS sent to {target.name} ({norm_phone})',
                is_completed=True,
                sms_sender_id=sms_msg.sender_id,
                sms_to_phone=norm_phone,
                sms_body=final_body,
                sms_segments=1,
                sms_cost_ghs=rate,
                sms_provider='arkesel',
                sms_status='sent',
                sms_message=sms_msg,
                sms_direction='outbound',
                sent_at=now - timedelta(days=3),
            )
            sms_activities_created += 1

        inbound_sms_id = f'demo-s6-sms-in-{ws.slug}-001'
        if not Activity.objects.filter(
            workspace=ws,
            activity_type=Activity.TYPE_SMS,
            sms_direction='inbound',
            target_object_type='contact',
            target_object_id=target.id,
            external_message_id=inbound_sms_id,
        ).exists():
            Activity.objects.create(
                workspace=ws,
                owner=target.owner or ctx.owner,
                created_by=ctx.owner,
                assignee=ctx.owner,
                visibility=target.visibility or WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                shared_role=target.shared_role,
                activity_type=Activity.TYPE_SMS,
                target_object_type='contact',
                target_object_id=target.id,
                summary=f'Inbound SMS from {target.name}: Confirmed, please proceed.',
                is_completed=True,
                sms_sender_id=wallet.inbound_shortcode or '1414',
                sms_from_phone=norm_phone,
                sms_to_phone=wallet.inbound_shortcode or '1414',
                sms_body='Confirmed, please proceed with the Accra delivery window.',
                sms_segments=1,
                sms_provider='arkesel',
                sms_status='received',
                sms_direction='inbound',
                external_message_id=inbound_sms_id,
                sent_at=now - timedelta(days=2, hours=20),
            )
            sms_activities_created += 1

    # Seed an SMS opt-out AuditLog entry on an unconsented Contact for compliance QA
    unconsented = next((c for c in ctx.contacts if not getattr(c, 'sms_consent', True)), None)
    if unconsented is not None and not AuditLog.objects.filter(
        workspace=ws,
        object_type='contact',
        object_id=str(unconsented.id),
        field_name='sms_consent',
    ).exists():
        record_audit_event(
            workspace=ws,
            object_type='contact',
            object_id=unconsented.id,
            record_label=unconsented.name,
            action=AuditLog.ACTION_UPDATE,
            field_name='sms_consent',
            previous_value='True',
            new_value='False (Arkesel STOP opt-out)',
            actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
            actor_user=None,
            record=unconsented,
            created_at=now - timedelta(days=6),
        )

    return wallet, {
        'sms_wallets': 1 if wallet_created else 0,
        'sms_topups': 1 if topup_created else 0,
        'sms_messages': sms_created,
        'sms_transactions': txns_created,
        'sms_activities': sms_activities_created,
    }


def _seed_campaign_send_logs(ctx: DemoSeedContext, wallet: SmsWallet) -> dict[str, int]:
    ws = ctx.workspace
    if 'campaign' not in ctx.enabled_tables:
        return {'sent_campaigns': 0}

    now = timezone.now()
    today = timezone.localdate()
    rate = _resolve_seed_sms_rate()
    contacts = ctx.contacts
    consented = [c for c in contacts if getattr(c, 'sms_consent', False) and c.phone]
    unconsented = [c for c in contacts if not getattr(c, 'sms_consent', True)]

    created_campaigns = 0
    sms_created = 0
    txns_created = 0

    # 1. Sent Email Campaign
    email_camp_name = f'{ws.name} Q1 Customer Email Dispatch'
    email_camp, email_camp_created = Campaign.objects.get_or_create(
        workspace=ws,
        name=email_camp_name,
        defaults={
            'owner': ctx.owner,
            'created_by': ctx.owner,
            'visibility': 'workspace',
            'channel': Campaign.CHANNEL_EMAIL,
            'status': Campaign.STATUS_SENT,
            'start_date': today - timedelta(days=10),
            'end_date': today - timedelta(days=5),
            'subject': f'{ws.name}: Q1 Service & Pricing Update',
            'message_body': 'Thank you for partnering with us across Accra, Kumasi, and Takoradi.',
            'notes': 'Completed email campaign log seeded for Sprint 6 QA.',
            'sent_at': now - timedelta(days=5),
            'sent_by': ctx.owner,
        },
    )
    if email_camp_created:
        created_campaigns += 1
        email_targets = contacts[:2]
        sent_email_count = 0
        for idx, contact in enumerate(email_targets):
            ext_id = f'demo-s6-cmp-email-{ws.slug}-{idx + 1}'
            act = Activity.objects.filter(
                workspace=ws,
                activity_type=Activity.TYPE_EMAIL,
                target_object_type='contact',
                target_object_id=contact.id,
                email_provider='google',
                external_message_id=ext_id,
            ).first()
            if act is None:
                act = Activity.objects.create(
                    workspace=ws,
                    owner=ctx.owner,
                    created_by=ctx.owner,
                    assignee=ctx.owner,
                    visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                    activity_type=Activity.TYPE_EMAIL,
                    target_object_type='contact',
                    target_object_id=contact.id,
                    summary=f'Campaign email "{email_camp.name}" sent to {contact.name}',
                    is_completed=True,
                    email_subject=email_camp.subject,
                    email_from=ctx.owner.email,
                    email_to=[contact.email or f'contact{idx}@demo.jojocrm.gh'],
                    email_body=email_camp.message_body,
                    email_provider='google',
                    email_direction='outbound',
                    external_message_id=ext_id,
                    internet_message_id=f'<{ext_id}@demo.jojocrm.gh>',
                    email_attachment_count=0,
                    sent_at=now - timedelta(days=5),
                )
            CampaignMember.objects.get_or_create(
                workspace=ws,
                campaign=email_camp,
                contact=contact,
                defaults={
                    'member_type': CampaignMember.MEMBER_TYPE_CONTACT,
                    'added_by': ctx.owner,
                    'delivery_status': CampaignMember.DELIVERY_SENT,
                    'delivery_detail': f'Sent to {contact.email}',
                    'delivered_at': now - timedelta(days=5),
                    'activity': act,
                },
            )
            sent_email_count += 1
        email_camp.send_summary = {
            'channel': Campaign.CHANNEL_EMAIL,
            'sent_count': sent_email_count,
            'skipped_count': 0,
            'failed_count': 0,
            'activity_count': sent_email_count,
            'from_email': ctx.owner.email,
            'provider': 'google',
        }
        email_camp.save(update_fields=['send_summary'])

    # 2. Sent SMS Campaign (with sent consented members + skipped unconsented member)
    sms_camp_name = f'{ws.name} Q1 Priority SMS Broadcast'
    sms_camp, sms_camp_created = Campaign.objects.get_or_create(
        workspace=ws,
        name=sms_camp_name,
        defaults={
            'owner': ctx.owner,
            'created_by': ctx.owner,
            'visibility': 'workspace',
            'channel': Campaign.CHANNEL_SMS,
            'status': Campaign.STATUS_SENT,
            'start_date': today - timedelta(days=8),
            'end_date': today - timedelta(days=4),
            'subject': '',
            'message_body': f'{ws.name}: Priority account check-in window is open. {_DEFAULT_OPT_OUT_TEXT}',
            'notes': 'Completed SMS campaign showing consented sends and unconsented skips.',
            'sent_at': now - timedelta(days=4),
            'sent_by': ctx.owner,
        },
    )
    if sms_camp_created:
        created_campaigns += 1
        sent_sms_count = 0
        skipped_sms_count = 0
        total_charged = Decimal('0.00')

        for idx, contact in enumerate(consented[:2]):
            norm_phone = _normalize_demo_phone(contact.phone)
            prov_id = f'demo-s6-cmp-sms-{ws.slug}-{idx + 1}'
            sms_msg, msg_created = SmsMessage.objects.get_or_create(
                workspace=ws,
                provider_message_id=prov_id,
                defaults={
                    'wallet': wallet,
                    'campaign': sms_camp,
                    'sent_by': ctx.owner,
                    'sender_id': wallet.approved_sender_id or _sender_id_for_context(ctx),
                    'recipient_object_type': SmsMessage.RECIPIENT_CONTACT,
                    'recipient_object_id': contact.id,
                    'recipient_name': contact.name,
                    'recipient_phone': contact.phone,
                    'normalized_phone': norm_phone,
                    'message_body': sms_camp.message_body,
                    'final_body': sms_camp.message_body,
                    'segment_count': 1,
                    'rate_per_segment_ghs': rate,
                    'cost_ghs': rate,
                    'status': SmsMessage.STATUS_SENT,
                    'provider': 'arkesel',
                    'sent_at': now - timedelta(days=4),
                    'created_at': now - timedelta(days=4),
                },
            )
            if msg_created:
                sms_created += 1
                bal_before = wallet.balance_ghs
                bal_after = max(Decimal('0.00'), bal_before - rate)
                SmsWalletTransaction.objects.create(
                    workspace=ws,
                    wallet=wallet,
                    kind=SmsWalletTransaction.KIND_SMS_DEBIT,
                    amount_ghs=-rate,
                    balance_before_ghs=bal_before,
                    balance_after_ghs=bal_after,
                    description=f'Campaign SMS (1 seg) to {contact.name} ({norm_phone})',
                    sms_message=sms_msg,
                    actor_user=ctx.owner,
                    created_at=now - timedelta(days=4),
                )
                wallet.balance_ghs = bal_after
                wallet.save(update_fields=['balance_ghs', 'updated_at'])
                txns_created += 1

            act = Activity.objects.create(
                workspace=ws,
                owner=ctx.owner,
                created_by=ctx.owner,
                assignee=ctx.owner,
                visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                activity_type=Activity.TYPE_SMS,
                target_object_type='contact',
                target_object_id=contact.id,
                summary=f'Campaign SMS "{sms_camp.name}" sent to {contact.name}',
                is_completed=True,
                sms_sender_id=sms_msg.sender_id,
                sms_to_phone=norm_phone,
                sms_body=sms_camp.message_body,
                sms_segments=1,
                sms_cost_ghs=rate,
                sms_provider='arkesel',
                sms_status='sent',
                sms_message=sms_msg,
                sms_direction='outbound',
                sent_at=now - timedelta(days=4),
            )
            CampaignMember.objects.get_or_create(
                workspace=ws,
                campaign=sms_camp,
                contact=contact,
                defaults={
                    'member_type': CampaignMember.MEMBER_TYPE_CONTACT,
                    'added_by': ctx.owner,
                    'delivery_status': CampaignMember.DELIVERY_SENT,
                    'delivery_detail': f'Sent to {norm_phone} (GHS {rate:.2f})',
                    'delivered_at': now - timedelta(days=4),
                    'activity': act,
                },
            )
            sent_sms_count += 1
            total_charged += rate

        if unconsented:
            skipped_contact = unconsented[0]
            CampaignMember.objects.get_or_create(
                workspace=ws,
                campaign=sms_camp,
                contact=skipped_contact,
                defaults={
                    'member_type': CampaignMember.MEMBER_TYPE_CONTACT,
                    'added_by': ctx.owner,
                    'delivery_status': CampaignMember.DELIVERY_SKIPPED,
                    'delivery_detail': 'No SMS consent',
                    'delivered_at': now - timedelta(days=4),
                },
            )
            skipped_sms_count += 1

        sms_camp.send_summary = {
            'channel': Campaign.CHANNEL_SMS,
            'sent_count': sent_sms_count,
            'skipped_count': skipped_sms_count,
            'failed_count': 0,
            'activity_count': sent_sms_count,
            'sender_id': wallet.approved_sender_id or _sender_id_for_context(ctx),
            'segment_count': 1,
            'reserved_ghs': f'{total_charged:.2f}',
            'refunded_ghs': '0.00',
            'net_charged_ghs': f'{total_charged:.2f}',
        }
        sms_camp.save(update_fields=['send_summary'])

    # 3. Sent Call Campaign
    call_camp_name = f'{ws.name} Q1 Renewal Call Blitz'
    call_camp, call_camp_created = Campaign.objects.get_or_create(
        workspace=ws,
        name=call_camp_name,
        defaults={
            'owner': ctx.owner,
            'created_by': ctx.owner,
            'visibility': 'workspace',
            'channel': Campaign.CHANNEL_CALL,
            'status': Campaign.STATUS_SENT,
            'start_date': today - timedelta(days=6),
            'end_date': today - timedelta(days=2),
            'subject': '',
            'message_body': 'Confirm quarterly renewal satisfaction and next milestone dates.',
            'notes': 'Completed call campaign with generated Contact call activities.',
            'sent_at': now - timedelta(days=3),
            'sent_by': ctx.owner,
        },
    )
    if call_camp_created:
        created_campaigns += 1
        call_count = 0
        for contact in contacts[:2]:
            act = Activity.objects.create(
                workspace=ws,
                owner=ctx.owner,
                created_by=ctx.owner,
                assignee=ctx.owner,
                visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
                activity_type=Activity.TYPE_CALL,
                target_object_type='contact',
                target_object_id=contact.id,
                summary=f'Campaign call: {call_camp.name}\n{call_camp.message_body}',
                due_at=now - timedelta(days=2),
                is_completed=True,
                call_channel='phone',
                call_direction='outbound',
                call_status='completed',
                call_duration_seconds=210,
            )
            CampaignMember.objects.get_or_create(
                workspace=ws,
                campaign=call_camp,
                contact=contact,
                defaults={
                    'member_type': CampaignMember.MEMBER_TYPE_CONTACT,
                    'added_by': ctx.owner,
                    'delivery_status': CampaignMember.DELIVERY_ACTIVITY_CREATED,
                    'delivery_detail': f'Call assigned to {ctx.owner.email}',
                    'delivered_at': now - timedelta(days=3),
                    'activity': act,
                },
            )
            call_count += 1
        call_camp.send_summary = {
            'channel': Campaign.CHANNEL_CALL,
            'sent_count': call_count,
            'skipped_count': 0,
            'failed_count': 0,
            'activity_count': call_count,
            'assigned_owner': ctx.owner.email,
            'due_at': (now - timedelta(days=2)).isoformat(),
        }
        call_camp.save(update_fields=['send_summary'])

    return {
        'sent_campaigns': created_campaigns,
        'sms_messages': sms_created,
        'sms_transactions': txns_created,
    }


def _seed_automations_and_notifications(ctx: DemoSeedContext) -> dict[str, int]:
    ws = ctx.workspace
    now = timezone.now()
    is_headline_or_dev = (
        ctx.business_type.key in HEADLINE_QA_PACK_KEYS or ws.slug == 'demo-platform-dev'
    )

    rules_created = 0
    executions_created = 0
    notifications_created = 0

    # Rule 1: Active If/Else CRM workflow (Deal on deal-enabled packs, Contact on non-Deal packs)
    has_deal = 'deal' in ctx.enabled_tables and bool(ctx.deals)
    if has_deal:
        r1_name = 'High-Value Deal Stage Alert'
        r1_defaults = {
            'owner': ctx.owner,
            'created_by': ctx.owner,
            'updated_by': ctx.owner,
            'visibility': AutomationRule.VISIBILITY_WORKSPACE,
            'run_as_is_owner': True,
            'description': 'Notify owner and email finance when a Deal >= GHS 50,000 changes stage; otherwise notify owner.',
            'is_active': True,
            'trigger_type': AutomationRule.TRIGGER_FIELD_CHANGED,
            'trigger_object_key': 'deal',
            'trigger_config': {'field': 'stage'},
            'condition_match': AutomationRule.MATCH_ALL,
            'conditions': [{'field': 'amount', 'operator': 'greater_or_equal', 'value': '50000'}],
            'if_actions': [
                {
                    'type': 'in_app_notification',
                    'config': {
                        'recipient_mode': 'record_owner',
                        'title': 'High-value deal stage updated: {{record.title}}',
                        'message': 'Deal {{record.title}} (GHS {{record.amount}}) moved to {{record.stage}}.',
                    },
                },
                {
                    'type': 'send_email',
                    'config': {
                        'sender_mode': 'transactional',
                        'to': ctx.owner.email,
                        'subject': 'Deal stage alert: {{record.title}}',
                        'body': 'Deal {{record.title}} is now in stage {{record.stage}} (GHS {{record.amount}}).',
                    },
                },
            ],
            'else_actions': [
                {
                    'type': 'in_app_notification',
                    'config': {
                        'recipient_mode': 'record_owner',
                        'title': 'Standard deal stage updated: {{record.title}}',
                        'message': 'Deal {{record.title}} moved to {{record.stage}}.',
                    },
                },
            ],
        }
        trig_obj_type = 'deal'
        if_record = max(ctx.deals, key=lambda d: d.amount)
        else_record = min(ctx.deals, key=lambda d: d.amount)
        if_label = if_record.title
        else_label = else_record.title
    else:
        r1_name = 'New Contact SMS Consent Routing'
        r1_defaults = {
            'owner': ctx.owner,
            'created_by': ctx.owner,
            'updated_by': ctx.owner,
            'visibility': AutomationRule.VISIBILITY_WORKSPACE,
            'run_as_is_owner': True,
            'description': 'Route newly created contacts/patients based on SMS consent status.',
            'is_active': True,
            'trigger_type': AutomationRule.TRIGGER_RECORD_CREATED,
            'trigger_object_key': 'contact',
            'trigger_config': {},
            'condition_match': AutomationRule.MATCH_ALL,
            'conditions': [{'field': 'sms_consent', 'operator': 'equals', 'value': 'true'}],
            'if_actions': [
                {
                    'type': 'in_app_notification',
                    'config': {
                        'recipient_mode': 'record_owner',
                        'title': 'SMS-consented record added: {{record.name}}',
                        'message': '{{record.name}} opted in for SMS reminders.',
                    },
                },
                {
                    'type': 'send_email',
                    'config': {
                        'sender_mode': 'transactional',
                        'to': ctx.owner.email,
                        'subject': 'Welcome onboarding: {{record.name}}',
                        'body': '{{record.name}} has been onboarded with SMS consent enabled.',
                    },
                },
            ],
            'else_actions': [
                {
                    'type': 'in_app_notification',
                    'config': {
                        'recipient_mode': 'record_owner',
                        'title': 'Contact added without SMS consent: {{record.name}}',
                        'message': '{{record.name}} has SMS consent disabled; use email or phone calls.',
                    },
                },
            ],
        }
        trig_obj_type = 'contact'
        if_record = next((c for c in ctx.contacts if c.sms_consent), ctx.contacts[0] if ctx.contacts else None)
        else_record = next((c for c in ctx.contacts if not c.sms_consent), ctx.contacts[-1] if ctx.contacts else None)
        if_label = if_record.name if if_record else 'Consented Contact'
        else_label = else_record.name if else_record else 'Standard Contact'

    rule1, r1_created = AutomationRule.objects.get_or_create(
        workspace=ws,
        name=r1_name,
        defaults=r1_defaults,
    )
    if r1_created:
        rules_created += 1

    ex1_key = f'demo-s6-exec-{ws.slug}-r1-if'
    ex1, ex1_created = AutomationExecution.objects.get_or_create(
        workspace=ws,
        rule=rule1,
        schedule_dedupe_key=ex1_key,
        defaults={
            'triggered_at': now - timedelta(days=2),
            'trigger_type': rule1.trigger_type,
            'trigger_object_type': trig_obj_type,
            'trigger_object_id': if_record.id if if_record else None,
            'trigger_record_label': if_label[:255],
            'matched_branch': AutomationExecution.BRANCH_IF,
            'status': AutomationExecution.STATUS_SUCCESS,
            'action_results': [
                {'type': 'in_app_notification', 'status': 'ok', 'detail': 'Delivered to record owner'},
                {'type': 'send_email', 'status': 'ok', 'detail': f'Sent to {ctx.owner.email}'},
            ],
            'duration_ms': 42,
        },
    )
    if ex1_created:
        executions_created += 1

    ex2_key = f'demo-s6-exec-{ws.slug}-r1-else'
    _, ex2_created = AutomationExecution.objects.get_or_create(
        workspace=ws,
        rule=rule1,
        schedule_dedupe_key=ex2_key,
        defaults={
            'triggered_at': now - timedelta(days=1, hours=6),
            'trigger_type': rule1.trigger_type,
            'trigger_object_type': trig_obj_type,
            'trigger_object_id': else_record.id if else_record else None,
            'trigger_record_label': else_label[:255],
            'matched_branch': AutomationExecution.BRANCH_ELSE,
            'status': AutomationExecution.STATUS_SUCCESS,
            'action_results': [
                {'type': 'in_app_notification', 'status': 'ok', 'detail': 'Delivered to record owner'},
            ],
            'duration_ms': 18,
        },
    )
    if ex2_created:
        executions_created += 1

    if ex1_created or ex2_created:
        rule1.run_count = AutomationExecution.objects.filter(rule=rule1).count()
        rule1.last_run_at = now - timedelta(days=1, hours=6)
        rule1.last_run_status = AutomationExecution.STATUS_SUCCESS
        rule1.save(update_fields=['run_count', 'last_run_at', 'last_run_status', 'updated_at'])

    # InAppNotifications linked to Rule 1
    if not InAppNotification.objects.filter(
        workspace=ws,
        recipient=ctx.owner,
        automation_rule=rule1,
    ).exists():
        InAppNotification.objects.create(
            workspace=ws,
            recipient=ctx.owner,
            automation_rule=rule1,
            automation_execution=ex1,
            category=InAppNotification.CATEGORY_AUTOMATION,
            title=f'Automation alert: {if_label}'[:180],
            message=f'Rule "{rule1.name}" ran on {if_label} ({trig_obj_type}).',
            target_object_type=trig_obj_type,
            target_object_id=if_record.id if if_record else None,
            target_label=if_label[:255],
            is_read=False,
        )
        notifications_created += 1

    if ctx.staff and not InAppNotification.objects.filter(
        workspace=ws,
        recipient=ctx.staff,
        automation_rule=rule1,
    ).exists():
        InAppNotification.objects.create(
            workspace=ws,
            recipient=ctx.staff,
            automation_rule=rule1,
            automation_execution=ex1,
            category=InAppNotification.CATEGORY_AUTOMATION,
            title=f'Workflow completed: {rule1.name}'[:180],
            message=f'Reviewed {if_label} via "{rule1.name}".',
            target_object_type=trig_obj_type,
            target_object_id=if_record.id if if_record else None,
            target_label=if_label[:255],
            is_read=True,
            read_at=now - timedelta(hours=12),
        )
        notifications_created += 1

    # Rule 2: Active CustomTable record_created -> run_script on Sprint 5 CustomTable
    custom_table = CustomTable.objects.filter(workspace=ws).order_by('id').first()
    script_field = (
        CustomField.objects.filter(
            workspace=ws,
            table=custom_table,
            field_type=CustomField.TYPE_SCRIPT,
        ).order_by('position', 'id').first()
        if custom_table is not None
        else None
    )
    if custom_table is not None and script_field is not None:
        r2_name = f'{custom_table.name} Auto-Tier Script'
        rule2, r2_created = AutomationRule.objects.get_or_create(
            workspace=ws,
            name=r2_name,
            defaults={
                'owner': ctx.owner,
                'created_by': ctx.owner,
                'updated_by': ctx.owner,
                'visibility': AutomationRule.VISIBILITY_WORKSPACE,
                'run_as_is_owner': True,
                'description': f'Evaluates {script_field.label} whenever a {custom_table.name} record is created.',
                'is_active': True,
                'trigger_type': AutomationRule.TRIGGER_RECORD_CREATED,
                'trigger_object_key': custom_table.object_key,
                'trigger_config': {},
                'condition_match': AutomationRule.MATCH_ALL,
                'conditions': [],
                'if_actions': [
                    {
                        'type': 'run_script',
                        'config': {
                            'table_key': custom_table.object_key,
                            'script_field_key': script_field.key,
                            'record_id': '',
                        },
                    }
                ],
                'else_actions': [],
            },
        )
        if r2_created:
            rules_created += 1

        first_cr = custom_table.records.order_by('id').first()
        ex_ct_key = f'demo-s6-exec-{ws.slug}-r2-ct'
        _, ex_ct_created = AutomationExecution.objects.get_or_create(
            workspace=ws,
            rule=rule2,
            schedule_dedupe_key=ex_ct_key,
            defaults={
                'triggered_at': now - timedelta(days=1, hours=2),
                'trigger_type': AutomationRule.TRIGGER_RECORD_CREATED,
                'trigger_object_type': custom_table.object_key,
                'trigger_object_id': first_cr.id if first_cr else None,
                'trigger_record_label': (first_cr.primary_label if first_cr else custom_table.name)[:255],
                'matched_branch': AutomationExecution.BRANCH_IF,
                'status': AutomationExecution.STATUS_SUCCESS,
                'action_results': [
                    {
                        'type': 'run_script',
                        'status': 'ok',
                        'detail': f'Executed {script_field.key} on {custom_table.object_key}',
                    }
                ],
                'duration_ms': 14,
            },
        )
        if ex_ct_created:
            executions_created += 1
            rule2.run_count = AutomationExecution.objects.filter(rule=rule2).count()
            rule2.last_run_at = now - timedelta(days=1, hours=2)
            rule2.last_run_status = AutomationExecution.STATUS_SUCCESS
            rule2.save(update_fields=['run_count', 'last_run_at', 'last_run_status', 'updated_at'])

    # Rule 3 (Headline packs + demo-platform-dev): Paused SSRF webhook rule with refused execution log
    if is_headline_or_dev:
        r3_name = 'Blocked Internal Webhook (SSRF QA)'
        rule3, r3_created = AutomationRule.objects.get_or_create(
            workspace=ws,
            name=r3_name,
            defaults={
                'owner': ctx.owner,
                'created_by': ctx.owner,
                'updated_by': ctx.owner,
                'visibility': AutomationRule.VISIBILITY_WORKSPACE,
                'run_as_is_owner': True,
                'description': 'Paused QA rule demonstrating SSRF refusal when targeting a private/loopback URL.',
                'is_active': False,
                'trigger_type': AutomationRule.TRIGGER_RECORD_UPDATED,
                'trigger_object_key': 'contact',
                'trigger_config': {},
                'condition_match': AutomationRule.MATCH_ALL,
                'conditions': [],
                'if_actions': [
                    {
                        'type': 'webhook',
                        'config': {
                            'url': 'http://127.0.0.1:8080/hook',
                            'method': 'POST',
                            'headers': {},
                            'payload': {'event': 'contact_updated'},
                        },
                    }
                ],
                'else_actions': [],
            },
        )
        if r3_created:
            rules_created += 1

        ref_contact = ctx.contacts[0] if ctx.contacts else None
        ex_ref_key = f'demo-s6-exec-{ws.slug}-r3-refused'
        _, ex_ref_created = AutomationExecution.objects.get_or_create(
            workspace=ws,
            rule=rule3,
            schedule_dedupe_key=ex_ref_key,
            defaults={
                'triggered_at': now - timedelta(days=4),
                'trigger_type': AutomationRule.TRIGGER_RECORD_UPDATED,
                'trigger_object_type': 'contact',
                'trigger_object_id': ref_contact.id if ref_contact else None,
                'trigger_record_label': (ref_contact.name if ref_contact else 'Contact')[:255],
                'matched_branch': AutomationExecution.BRANCH_IF,
                'status': AutomationExecution.STATUS_REFUSED,
                'action_results': [
                    {
                        'type': 'webhook',
                        'status': 'refused',
                        'error': 'Refused outbound webhook to private/loopback address (127.0.0.1).',
                    }
                ],
                'error_message': 'Refused outbound webhook to private/loopback address (127.0.0.1).',
                'agent_refusal': 'Blocked by SSRF private/loopback network guard.',
                'duration_ms': 3,
            },
        )
        if ex_ref_created:
            executions_created += 1
            rule3.run_count = AutomationExecution.objects.filter(rule=rule3).count()
            rule3.last_run_at = now - timedelta(days=4)
            rule3.last_run_status = AutomationExecution.STATUS_REFUSED
            rule3.save(update_fields=['run_count', 'last_run_at', 'last_run_status', 'updated_at'])

    return {
        'automation_rules': rules_created,
        'automation_executions': executions_created,
        'in_app_notifications': notifications_created,
    }


def _seed_whatsapp_and_call_logs(ctx: DemoSeedContext) -> dict[str, int]:
    ws = ctx.workspace
    now = timezone.now()
    created = 0

    if not ctx.contacts:
        return {'whatsapp_call_activities': 0}

    primary_contact = ctx.contacts[0]
    contact_phone = _normalize_demo_phone(primary_contact.phone) or '+233244000101'
    biz_phone = '+233302000900'

    # 1. Outbound WhatsApp text
    wa_out_id = f'demo-s6-wa-out-{ws.slug}-001'
    if not Activity.objects.filter(
        workspace=ws,
        activity_type=Activity.TYPE_WHATSAPP,
        target_object_type='contact',
        target_object_id=primary_contact.id,
        external_message_id=wa_out_id,
    ).exists():
        Activity.objects.create(
            workspace=ws,
            owner=primary_contact.owner or ctx.owner,
            created_by=ctx.owner,
            assignee=ctx.owner,
            visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            activity_type=Activity.TYPE_WHATSAPP,
            target_object_type='contact',
            target_object_id=primary_contact.id,
            summary=f'WhatsApp sent to {contact_phone}: Confirming tomorrow morning check-in.',
            is_completed=True,
            external_message_id=wa_out_id,
            sent_at=now - timedelta(days=2, hours=4),
            whatsapp_direction='outbound',
            whatsapp_from_phone=biz_phone,
            whatsapp_to_phone=contact_phone,
            whatsapp_body='Hello! Confirming our check-in tomorrow morning at 10:00 GMT.',
            whatsapp_media_type='text',
            whatsapp_status='sent',
            whatsapp_is_synced=True,
        )
        created += 1

    # 2. Inbound WhatsApp text
    wa_in_id = f'demo-s6-wa-in-{ws.slug}-001'
    if not Activity.objects.filter(
        workspace=ws,
        activity_type=Activity.TYPE_WHATSAPP,
        target_object_type='contact',
        target_object_id=primary_contact.id,
        external_message_id=wa_in_id,
    ).exists():
        Activity.objects.create(
            workspace=ws,
            owner=primary_contact.owner or ctx.owner,
            created_by=ctx.owner,
            assignee=ctx.owner,
            visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            activity_type=Activity.TYPE_WHATSAPP,
            target_object_type='contact',
            target_object_id=primary_contact.id,
            summary=f'WhatsApp from {contact_phone}: Confirmed, see you at 10:00 GMT.',
            is_completed=True,
            external_message_id=wa_in_id,
            sent_at=now - timedelta(days=2, hours=3),
            whatsapp_direction='inbound',
            whatsapp_from_phone=contact_phone,
            whatsapp_to_phone=biz_phone,
            whatsapp_body='Confirmed, see you at 10:00 GMT.',
            whatsapp_media_type='text',
            whatsapp_status='received',
            whatsapp_is_synced=True,
        )
        created += 1

    # 3. Inbound WhatsApp non-audio notice (image not stored in CRM)
    wa_img_id = f'demo-s6-wa-img-{ws.slug}-001'
    if not Activity.objects.filter(
        workspace=ws,
        activity_type=Activity.TYPE_WHATSAPP,
        target_object_type='contact',
        target_object_id=primary_contact.id,
        external_message_id=wa_img_id,
    ).exists():
        Activity.objects.create(
            workspace=ws,
            owner=primary_contact.owner or ctx.owner,
            created_by=ctx.owner,
            assignee=ctx.owner,
            visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            activity_type=Activity.TYPE_WHATSAPP,
            target_object_type='contact',
            target_object_id=primary_contact.id,
            summary='Image received via WhatsApp — not stored in CRM',
            is_completed=True,
            external_message_id=wa_img_id,
            sent_at=now - timedelta(days=1, hours=8),
            whatsapp_direction='inbound',
            whatsapp_from_phone=contact_phone,
            whatsapp_to_phone=biz_phone,
            whatsapp_body='Image received via WhatsApp — not stored in CRM',
            whatsapp_media_type='image',
            whatsapp_status='received',
            whatsapp_is_synced=True,
        )
        created += 1

    # 4. WhatsApp call log
    wa_call_id = f'demo-s6-wa-call-{ws.slug}-001'
    if not Activity.objects.filter(
        workspace=ws,
        activity_type=Activity.TYPE_CALL,
        call_channel='whatsapp',
        target_object_type='contact',
        target_object_id=primary_contact.id,
        external_message_id=wa_call_id,
    ).exists():
        Activity.objects.create(
            workspace=ws,
            owner=primary_contact.owner or ctx.owner,
            created_by=ctx.owner,
            assignee=ctx.owner,
            visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            activity_type=Activity.TYPE_CALL,
            target_object_type='contact',
            target_object_id=primary_contact.id,
            summary=f'WhatsApp call with {primary_contact.name} (completed, 245s)',
            is_completed=True,
            external_message_id=wa_call_id,
            sent_at=now - timedelta(days=1, hours=4),
            call_channel='whatsapp',
            call_direction='outbound',
            call_status='completed',
            call_duration_seconds=245,
            whatsapp_direction='outbound',
            whatsapp_from_phone=biz_phone,
            whatsapp_to_phone=contact_phone,
            whatsapp_is_synced=True,
        )
        created += 1

    # 5. Manual phone call log on second contact (or first contact)
    call_target = ctx.contacts[1] if len(ctx.contacts) > 1 else primary_contact
    phone_call_summary = f'Phone call with {call_target.name}: Confirmed billing & delivery contact'
    if not Activity.objects.filter(
        workspace=ws,
        activity_type=Activity.TYPE_CALL,
        call_channel='phone',
        target_object_type='contact',
        target_object_id=call_target.id,
        summary=phone_call_summary,
    ).exists():
        Activity.objects.create(
            workspace=ws,
            owner=call_target.owner or ctx.staff or ctx.owner,
            created_by=ctx.staff or ctx.owner,
            assignee=ctx.staff or ctx.owner,
            visibility=WorkspaceRecordBase.VISIBILITY_WORKSPACE,
            activity_type=Activity.TYPE_CALL,
            target_object_type='contact',
            target_object_id=call_target.id,
            summary=phone_call_summary,
            is_completed=True,
            sent_at=now - timedelta(hours=18),
            call_channel='phone',
            call_direction='inbound',
            call_status='completed',
            call_duration_seconds=180,
        )
        created += 1

    return {'whatsapp_call_activities': created}


def _ensure_seeded_user_avatars(ctx: DemoSeedContext) -> int:
    now = timezone.now()
    updated = 0
    for member in User.objects.filter(workspace=ctx.workspace):
        if not member.avatar_bytes:
            member.avatar_bytes = build_demo_user_avatar_png(member.email)
            member.avatar_content_type = 'image/png'
            member.avatar_updated_at = now
            member.save(update_fields=['avatar_bytes', 'avatar_content_type', 'avatar_updated_at'])
            updated += 1
    return updated


def seed_sprint6_messaging_and_automations(ctx: DemoSeedContext) -> dict[str, int]:
    """Idempotently seed Sprint 6 messaging, SMS wallet, campaign logs, automations, and avatars."""
    email_counts = _seed_email_activities(ctx)
    wallet, sms_counts = _seed_sms_wallet_and_messages(ctx)
    cmp_counts = _seed_campaign_send_logs(ctx, wallet)
    auto_counts = _seed_automations_and_notifications(ctx)
    wa_counts = _seed_whatsapp_and_call_logs(ctx)
    avatars_seeded = _ensure_seeded_user_avatars(ctx)

    return {
        'email_activities': email_counts['email_activities'],
        'sms_wallets': sms_counts['sms_wallets'],
        'sms_topups': sms_counts['sms_topups'],
        'sms_messages': sms_counts['sms_messages'] + cmp_counts.get('sms_messages', 0),
        'sms_transactions': sms_counts['sms_transactions'] + cmp_counts.get('sms_transactions', 0),
        'sms_activities': sms_counts['sms_activities'],
        'sent_campaigns': cmp_counts['sent_campaigns'],
        'automation_rules': auto_counts['automation_rules'],
        'automation_executions': auto_counts['automation_executions'],
        'in_app_notifications': auto_counts['in_app_notifications'],
        'whatsapp_call_activities': wa_counts['whatsapp_call_activities'],
        'user_avatars': avatars_seeded,
    }


def register_sprint6_seed_extension() -> None:
    """Register the Sprint 6 demo seed extension."""
    register_demo_seed_extension(EXTENSION_NAME, seed_sprint6_messaging_and_automations)
