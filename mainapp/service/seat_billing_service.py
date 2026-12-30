"""Workspace per-seat GHS billing service backed by Paystack (S8.1).

Rules enforced:
- Owner-only mutations via `can_manage_seat_plan` / `is_workspace_owner`.
- Active seat count equals active, verified users who can log in (unaccepted
  invites and deactivated users do not count).
- GHS monthly/yearly prices live in settings/env; missing Paystack key or
  missing prices fail closed with HTTP 503.
- Every feature is included; there is no free plan.
- One 60-day card trial per email address (enforced via persistent
  `TrialEmailRegistry`, surviving workspace deletion).
- Card authorization tokenizes an opaque Paystack `authorization_code` + masked
  last4/brand/expiry. Card numbers (PAN) and CVV are never stored.
- Day-60 and renewal charges run once via `charge_authorization` with no retries.
  Failed card charges transition the subscription to `unpaid` with the error.
- Mobile money prepay (MTN, Telecel, AirtelTigo) extends the paid period once
  from `max(now, current_period_end)` with `auto_renew=False` and does not renew.
- Mid-cycle seat changes take effect on the next billing boundary (no proration).
"""

from __future__ import annotations

import calendar
import json
import secrets
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.paystack import (
    PaystackError,
    PaystackNotConfiguredError,
    charge_paystack_authorization,
    initialize_paystack_transaction,
    is_paystack_configured,
    refund_paystack_transaction,
    verify_paystack_transaction,
)
from ..models import (
    AuditLog,
    SeatBillingPayment,
    TrialEmailRegistry,
    User,
    Workspace,
    WorkspaceInvite,
    WorkspaceSeatSubscription,
)
from .audit_service import record_audit_event
from .role_service import count_active_seats, is_workspace_owner

VALID_INTERVALS = (
    WorkspaceSeatSubscription.INTERVAL_MONTHLY,
    WorkspaceSeatSubscription.INTERVAL_YEARLY,
)
VALID_MOMO_PROVIDERS = (
    WorkspaceSeatSubscription.MOMO_MTN,
    WorkspaceSeatSubscription.MOMO_TELECEL,
    WorkspaceSeatSubscription.MOMO_AIRTELTIGO,
)
MOMO_PROVIDER_LABELS = {
    WorkspaceSeatSubscription.MOMO_MTN: 'MTN',
    WorkspaceSeatSubscription.MOMO_TELECEL: 'Telecel',
    WorkspaceSeatSubscription.MOMO_AIRTELTIGO: 'AirtelTigo',
}
SEAT_BILLING_REF_PREFIX = 'seat_'
WORKSPACE_UNPAID_CODE = 'workspace_unpaid'
WORKSPACE_UNPAID_MESSAGE = (
    'This workspace is unpaid and currently in read-only mode. '
    'Complete a seat billing payment in Settings > Billing to restore editing, '
    'sending, automations, scripts, and AI features.'
)


def get_pending_setup_grace_hours() -> int:
    """Hours a newly created pending_setup workspace stays writable before locking to read-only."""
    raw = getattr(settings, 'SEAT_PENDING_SETUP_GRACE_HOURS', 48)
    try:
        return max(0, int(48 if raw in (None, '') else raw))
    except (TypeError, ValueError):
        return 48


def _is_demo_workspace(workspace: Workspace | None) -> bool:
    slug = str(getattr(workspace, 'slug', '') or '').strip().lower()
    return slug.startswith('demo-')


def _get_setup_grace_ends_at(sub: WorkspaceSeatSubscription, workspace: Workspace | None) -> datetime | None:
    if sub.status != WorkspaceSeatSubscription.STATUS_PENDING_SETUP:
        return None
    if _is_demo_workspace(workspace) or not sub.created_at:
        return None
    return sub.created_at + timedelta(hours=get_pending_setup_grace_hours())


def _get_unpaid_reason(sub: WorkspaceSeatSubscription) -> str:
    if sub.status != WorkspaceSeatSubscription.STATUS_UNPAID:
        return ''
    if (
        sub.trial_started_at is None
        and sub.current_period_end is None
        and sub.last_charge_status != WorkspaceSeatSubscription.CHARGE_STATUS_FAILED
    ):
        return 'setup_grace_expired'
    return 'payment_lapsed'


def _has_active_paid_or_trial_coverage(sub: WorkspaceSeatSubscription, now: datetime) -> bool:
    if sub.status == WorkspaceSeatSubscription.STATUS_TRIALING and sub.trial_ends_at and sub.trial_ends_at > now:
        return True
    if sub.status == WorkspaceSeatSubscription.STATUS_ACTIVE and sub.current_period_end and sub.current_period_end > now:
        return True
    return False


def is_workspace_unpaid(workspace: Workspace | None, *, auto_expire: bool = True, now: datetime | None = None) -> bool:
    """Return True if the workspace seat subscription is unpaid (lazily expiring non-renewing periods and pending_setup grace)."""
    if workspace is None or not getattr(workspace, 'id', None):
        return False
    sub = WorkspaceSeatSubscription.objects.filter(workspace=workspace).only(
        'id',
        'workspace_id',
        'status',
        'auto_renew',
        'payment_method',
        'current_period_end',
        'created_at',
    ).first()
    if sub is None:
        return False
    if sub.status == WorkspaceSeatSubscription.STATUS_UNPAID:
        return True
    if not auto_expire:
        return False

    current_time = now or timezone.now()
    # Expire pending_setup workspaces once the configured setup grace window passes (demo-* exempt).
    grace_ends_at = _get_setup_grace_ends_at(sub, workspace)
    if (
        sub.status == WorkspaceSeatSubscription.STATUS_PENDING_SETUP
        and grace_ends_at is not None
        and grace_ends_at <= current_time
    ):
        with transaction.atomic():
            locked = WorkspaceSeatSubscription.objects.select_for_update().filter(pk=sub.pk).first()
            locked_grace_end = _get_setup_grace_ends_at(locked, workspace) if locked is not None else None
            if (
                locked is not None
                and locked.status == WorkspaceSeatSubscription.STATUS_PENDING_SETUP
                and locked_grace_end is not None
                and locked_grace_end <= current_time
            ):
                prev_status = locked.status
                locked.status = WorkspaceSeatSubscription.STATUS_UNPAID
                locked.save(update_fields=['status', 'updated_at'])
                record_audit_event(
                    workspace=workspace,
                    object_type='seat_subscription',
                    object_id=locked.id,
                    record_label=workspace.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='status',
                    previous_value=prev_status,
                    new_value=locked.status,
                    actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
                    actor_label='Setup Grace Period Expiry',
                )
                return True
            return locked is not None and locked.status == WorkspaceSeatSubscription.STATUS_UNPAID

    if (
        sub.status == WorkspaceSeatSubscription.STATUS_ACTIVE
        and (not sub.auto_renew or sub.payment_method != WorkspaceSeatSubscription.METHOD_CARD)
        and sub.current_period_end is not None
        and sub.current_period_end <= current_time
    ):
        with transaction.atomic():
            locked = WorkspaceSeatSubscription.objects.select_for_update().filter(pk=sub.pk).first()
            if (
                locked is not None
                and locked.status == WorkspaceSeatSubscription.STATUS_ACTIVE
                and (not locked.auto_renew or locked.payment_method != WorkspaceSeatSubscription.METHOD_CARD)
                and locked.current_period_end is not None
                and locked.current_period_end <= current_time
            ):
                prev_status = locked.status
                locked.status = WorkspaceSeatSubscription.STATUS_UNPAID
                locked.save(update_fields=['status', 'updated_at'])
                record_audit_event(
                    workspace=workspace,
                    object_type='seat_subscription',
                    object_id=locked.id,
                    record_label=workspace.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='status',
                    previous_value=prev_status,
                    new_value=locked.status,
                    actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
                    actor_label='Seat Billing Expiry Check',
                )
                return True
            return locked is not None and locked.status == WorkspaceSeatSubscription.STATUS_UNPAID
    return False


def workspace_unpaid_payload() -> dict:
    """Standard JSON body returned with HTTP 402 when an unpaid workspace rejects a mutation."""
    return {
        'error': WORKSPACE_UNPAID_MESSAGE,
        'code': WORKSPACE_UNPAID_CODE,
        'workspace_read_only': True,
    }


def require_workspace_writable(workspace: Workspace | None) -> None:
    """Raise HTTP 402 CrmDomainError when the workspace is unpaid and read-only."""
    if is_workspace_unpaid(workspace):
        raise CrmDomainError(WORKSPACE_UNPAID_MESSAGE, status_code=402)


def _parse_optional_positive_decimal(raw_value) -> Decimal | None:
    text = str(raw_value or '').strip()
    if not text:
        return None
    try:
        dec = Decimal(text).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None
    if dec <= Decimal('0.00'):
        return None
    return dec


def get_seat_minimum_billable_seats() -> int:
    """Return the minimum number of billable seats per workspace (default 5)."""
    try:
        return max(1, int(getattr(settings, 'SEAT_MINIMUM_BILLABLE_SEATS', 5) or 5))
    except (TypeError, ValueError):
        return 5


def get_billable_seat_count(
    active_seats: int,
    *,
    selected_seat_count: int = 0,
    peak_active_seats: int = 0,
) -> int:
    """Return billable seats: max(minimum, active, selected, current-cycle peak)."""
    return max(
        get_seat_minimum_billable_seats(),
        max(0, int(active_seats or 0)),
        max(0, int(selected_seat_count or 0)),
        max(0, int(peak_active_seats or 0)),
    )


def record_active_seat_high_water_mark(workspace: Workspace) -> int:
    """Bump the workspace's current-cycle peak active seat count if higher.

    Prevents gaming renewal billing by deactivating users right before a charge
    and reactivating them immediately after payment succeeds.
    """
    if workspace is None or not getattr(workspace, 'id', None):
        return 0
    # Bypass any stale cached seat count inside the same transaction.
    active_seats = workspace.users.filter(is_active=True, email_verified=True).count()
    with transaction.atomic():
        sub, _ = WorkspaceSeatSubscription.objects.select_for_update().get_or_create(
            workspace=workspace,
            defaults={
                'status': WorkspaceSeatSubscription.STATUS_PENDING_SETUP,
                'billing_interval': WorkspaceSeatSubscription.INTERVAL_MONTHLY,
                'selected_seat_count': get_seat_minimum_billable_seats(),
                'period_peak_active_seats': active_seats,
            },
        )
        if active_seats > sub.period_peak_active_seats:
            sub.period_peak_active_seats = active_seats
            sub.save(update_fields=['period_peak_active_seats', 'updated_at'])
        return sub.period_peak_active_seats


def get_seat_trial_days() -> int:
    try:
        return max(1, int(getattr(settings, 'SEAT_TRIAL_DAYS', 60) or 60))
    except (TypeError, ValueError):
        return 60


def get_card_auth_amount_ghs() -> Decimal:
    raw = getattr(settings, 'SEAT_TRIAL_CARD_AUTH_AMOUNT_GHS', '1.00')
    parsed = _parse_optional_positive_decimal(raw)
    return parsed if parsed is not None else Decimal('1.00')


def is_card_auth_auto_refund_enabled() -> bool:
    return bool(getattr(settings, 'SEAT_TRIAL_CARD_AUTH_AUTO_REFUND', True))


def get_seat_pricing_config() -> dict:
    """Return environment-configured GHS per-seat pricing and readiness flags."""
    monthly = _parse_optional_positive_decimal(getattr(settings, 'SEAT_PRICE_MONTHLY_GHS', ''))
    yearly = _parse_optional_positive_decimal(getattr(settings, 'SEAT_PRICE_YEARLY_GHS', ''))
    min_seats = get_seat_minimum_billable_seats()
    trial_days = get_seat_trial_days()
    card_auth_amount = get_card_auth_amount_ghs()
    auto_refund = is_card_auth_auto_refund_enabled()
    paystack_ready = is_paystack_configured()
    pricing_configured = monthly is not None and yearly is not None
    sms_rate = _parse_optional_positive_decimal(
        getattr(settings, 'SMS_RATE_PER_SEGMENT_GHS', '')
    )

    return {
        'currency': 'GHS',
        'monthly_price_ghs': f'{monthly:.2f}' if monthly is not None else None,
        'yearly_price_ghs': f'{yearly:.2f}' if yearly is not None else None,
        'minimum_billable_seats': min_seats,
        'minimum_monthly_total_ghs': (
            f'{(monthly * min_seats).quantize(Decimal("0.01")):.2f}'
            if monthly is not None
            else None
        ),
        'minimum_yearly_total_ghs': (
            f'{(yearly * min_seats).quantize(Decimal("0.01")):.2f}'
            if yearly is not None
            else None
        ),
        'monthly_configured': monthly is not None,
        'yearly_configured': yearly is not None,
        'pricing_configured': pricing_configured,
        'paystack_configured': paystack_ready,
        'billing_ready': bool(paystack_ready and pricing_configured),
        'trial_days': trial_days,
        'trial_card_auth_amount_ghs': f'{card_auth_amount:.2f}',
        'trial_card_auth_auto_refund': auto_refund,
        'pending_setup_grace_hours': get_pending_setup_grace_hours(),
        'all_features_included': True,
        'free_plan_available': False,
        'high_water_mark_policy': (
            'Each billing cycle bills the higher of the minimum seat floor, '
            'your selected seat count, active verified seats, and the highest '
            'active verified seat count reached during that cycle.'
        ),
        'card_retry_policy': 'Paystack does not retry a failed card charge.',
        'sms_rate_per_segment_ghs': f'{sms_rate:.2f}' if sms_rate is not None else None,
        'mobile_money_providers': [
            {'key': key, 'label': MOMO_PROVIDER_LABELS[key]}
            for key in VALID_MOMO_PROVIDERS
        ],
        'paystack_plan_codes': {
            'monthly': (getattr(settings, 'PAYSTACK_PLAN_MONTHLY_CODE', '') or '').strip(),
            'yearly': (getattr(settings, 'PAYSTACK_PLAN_YEARLY_CODE', '') or '').strip(),
        },
    }


def _require_configured_price(interval: str) -> Decimal:
    if interval not in VALID_INTERVALS:
        raise CrmDomainError('Billing interval must be monthly or yearly.', status_code=400)
    setting_name = (
        'SEAT_PRICE_YEARLY_GHS'
        if interval == WorkspaceSeatSubscription.INTERVAL_YEARLY
        else 'SEAT_PRICE_MONTHLY_GHS'
    )
    price = _parse_optional_positive_decimal(getattr(settings, setting_name, ''))
    if price is None:
        raise CrmDomainError(
            f'Seat billing price is not configured. Supply {setting_name} to enable seat billing.',
            status_code=503,
        )
    return price


def _require_paystack_ready() -> None:
    if not is_paystack_configured():
        raise CrmDomainError(
            'Paystack payment gateway is not configured. Supply PAYSTACK_SECRET_KEY to enable seat billing.',
            status_code=503,
        )


def _require_billing_owner(user, workspace: Workspace) -> None:
    if not is_workspace_owner(user, workspace):
        raise CrmDomainError(
            'Only the workspace Owner can manage the seat plan and billing.',
            status_code=403,
        )


def get_or_create_seat_subscription(
    workspace: Workspace,
    *,
    default_interval: str = WorkspaceSeatSubscription.INTERVAL_MONTHLY,
    default_seat_count: int | None = None,
) -> WorkspaceSeatSubscription:
    interval = default_interval if default_interval in VALID_INTERVALS else WorkspaceSeatSubscription.INTERVAL_MONTHLY
    min_seats = get_seat_minimum_billable_seats()
    seat_count = max(min_seats, int(default_seat_count)) if default_seat_count is not None else min_seats
    sub, _ = WorkspaceSeatSubscription.objects.get_or_create(
        workspace=workspace,
        defaults={
            'status': WorkspaceSeatSubscription.STATUS_PENDING_SETUP,
            'billing_interval': interval,
            'selected_seat_count': seat_count,
        },
    )
    return sub


def advance_billing_datetime(current: datetime, interval: str) -> datetime:
    """Move a timezone-aware datetime forward by one calendar month or year (clamped)."""
    if interval == WorkspaceSeatSubscription.INTERVAL_YEARLY:
        target_year = current.year + 1
        last_day = calendar.monthrange(target_year, current.month)[1]
        return current.replace(year=target_year, day=min(current.day, last_day))
    # Default: calendar month
    month_index = current.month  # 1..12
    target_year = current.year + (month_index // 12)
    target_month = (month_index % 12) + 1
    last_day = calendar.monthrange(target_year, target_month)[1]
    return current.replace(year=target_year, month=target_month, day=min(current.day, last_day))


def _normalize_email(value: str | None) -> str:
    return (value or '').strip().lower()


def _get_workspace_owner_email(workspace: Workspace, fallback_user=None) -> str:
    if fallback_user is not None and is_workspace_owner(fallback_user, workspace):
        return _normalize_email(fallback_user.email)
    owner = (
        User.objects.filter(workspace=workspace, role__is_owner=True)
        .order_by('id')
        .first()
    )
    if owner is not None:
        return _normalize_email(owner.email)
    if workspace.created_by_id and workspace.created_by:
        return _normalize_email(workspace.created_by.email)
    return _normalize_email(getattr(fallback_user, 'email', ''))


def _count_pending_invites(workspace: Workspace) -> int:
    now = timezone.now()
    return WorkspaceInvite.objects.filter(
        workspace=workspace,
        accepted_at__isnull=True,
        revoked_at__isnull=True,
        expires_at__gt=now,
    ).count()


def _check_trial_eligibility(workspace: Workspace, sub: WorkspaceSeatSubscription, email: str) -> tuple[bool, str]:
    normalized = _normalize_email(email)
    if sub.trial_started_at is not None:
        return False, 'This workspace has already used its 60-day trial.'
    if sub.status == WorkspaceSeatSubscription.STATUS_TRIALING:
        return False, 'This workspace is already on a 60-day trial.'
    if sub.status == WorkspaceSeatSubscription.STATUS_ACTIVE:
        return False, 'This workspace already has an active paid plan.'
    if normalized and TrialEmailRegistry.objects.filter(email__iexact=normalized).exists():
        return (
            False,
            f'A 60-day trial has already been used for {normalized}. Only one trial is allowed per email address.',
        )
    return True, ''


def _to_pesewas(amount_ghs: Decimal) -> int:
    return int((amount_ghs * Decimal('100')).quantize(Decimal('1')))


def _extract_card_metadata(tx_data: dict) -> dict:
    auth = tx_data.get('authorization') if isinstance(tx_data.get('authorization'), dict) else {}
    customer = tx_data.get('customer') if isinstance(tx_data.get('customer'), dict) else {}
    last4_raw = str(auth.get('last4') or '').strip()
    last4 = ''.join(ch for ch in last4_raw if ch.isdigit())[-4:]
    exp_month = str(auth.get('exp_month') or '').strip()[:2]
    exp_year = str(auth.get('exp_year') or '').strip()[:4]
    return {
        'authorization_code': str(auth.get('authorization_code') or '').strip()[:128],
        'customer_code': str(customer.get('customer_code') or '').strip()[:128],
        'reusable': bool(auth.get('reusable', False)),
        'brand': str(auth.get('brand') or auth.get('card_type') or '').strip()[:48],
        'last4': last4,
        'exp_month': exp_month,
        'exp_year': exp_year,
        'bank': str(auth.get('bank') or '').strip()[:128],
        'channel': str(auth.get('channel') or tx_data.get('channel') or '').strip().lower()[:32],
    }


def _detect_momo_provider(tx_data: dict, fallback: str = '') -> str:
    auth = tx_data.get('authorization') if isinstance(tx_data.get('authorization'), dict) else {}
    bank_text = f"{auth.get('bank') or ''} {auth.get('brand') or ''}".lower()
    if 'mtn' in bank_text:
        return WorkspaceSeatSubscription.MOMO_MTN
    if 'telecel' in bank_text or 'vodafone' in bank_text or 'vod' in bank_text:
        return WorkspaceSeatSubscription.MOMO_TELECEL
    if 'airtel' in bank_text or 'tigo' in bank_text or 'at' == bank_text.strip():
        return WorkspaceSeatSubscription.MOMO_AIRTELTIGO
    return fallback if fallback in VALID_MOMO_PROVIDERS else ''


def _attempt_verification_auto_refund(payment: SeatBillingPayment) -> None:
    """Best-effort refund for day-0/update card verification charges when configured."""
    if not is_card_auth_auto_refund_enabled():
        return
    if payment.refund_status in (
        SeatBillingPayment.REFUND_STATUS_SUCCEEDED,
        SeatBillingPayment.REFUND_STATUS_PENDING,
    ):
        return
    try:
        refund_res = refund_paystack_transaction(
            transaction_reference=payment.reference,
            amount_pesewas=_to_pesewas(payment.amount_ghs),
            merchant_note='Automatic refund of jojoCRM card authorization verification charge.',
        )
        raw_status = str(refund_res.get('status') or 'pending').strip().lower()
        payment.refund_status = (
            SeatBillingPayment.REFUND_STATUS_SUCCEEDED
            if raw_status in ('processed', 'succeeded', 'completed')
            else SeatBillingPayment.REFUND_STATUS_PENDING
        )
        payment.refund_reference = str(refund_res.get('id') or refund_res.get('reference') or '').strip()[:128]
        payment.refund_error = ''
    except PaystackError as exc:
        payment.refund_status = SeatBillingPayment.REFUND_STATUS_FAILED
        payment.refund_error = str(exc)[:255]
    payment.save(update_fields=['refund_status', 'refund_reference', 'refund_error', 'updated_at'])


def serialize_seat_billing_payment(payment: SeatBillingPayment) -> dict:
    is_verification = payment.kind in (
        SeatBillingPayment.KIND_TRIAL_AUTH,
        SeatBillingPayment.KIND_CARD_AUTH_UPDATE,
    )
    receipt_available = payment.status == SeatBillingPayment.STATUS_SUCCEEDED
    return {
        'id': payment.id,
        'reference': payment.reference,
        'kind': payment.kind,
        'billing_interval': payment.billing_interval,
        'payment_channel': payment.payment_channel,
        'mobile_money_provider': payment.mobile_money_provider,
        'mobile_money_provider_label': MOMO_PROVIDER_LABELS.get(payment.mobile_money_provider, ''),
        'seat_count': payment.seat_count,
        'unit_price_ghs': f'{payment.unit_price_ghs:.2f}',
        'amount_ghs': f'{payment.amount_ghs:.2f}',
        'currency': payment.currency,
        'status': payment.status,
        'authorization_url': payment.paystack_authorization_url,
        'refund_status': payment.refund_status,
        'refund_error': payment.refund_error,
        'failure_reason': payment.failure_reason,
        'is_verification_charge': is_verification,
        'receipt_available': receipt_available,
        'period_start': payment.period_start.isoformat() if payment.period_start else None,
        'period_end': payment.period_end.isoformat() if payment.period_end else None,
        'initiated_by_email': (
            payment.initiated_by.email if payment.initiated_by_id and payment.initiated_by else None
        ),
        'paid_at': payment.paid_at.isoformat() if payment.paid_at else None,
        'created_at': payment.created_at.isoformat() if payment.created_at else None,
    }


def compute_seat_billing_expiry_warning(
    sub: WorkspaceSeatSubscription | None,
    workspace: Workspace | None,
    *,
    now: datetime | None = None,
) -> dict | None:
    """Return proactive Owner warning metadata at 7 days and 3 days before charge/expiry.

    Applies to:
    - trialing (ahead of day-60 card charge)
    - active non-auto-renewing (mobile-money prepay OR paused-card auto_renew=False)
    """
    if sub is None or workspace is None:
        return None
    current_time = now or timezone.now()

    kind = ''
    due_at: datetime | None = None
    if sub.status == WorkspaceSeatSubscription.STATUS_TRIALING and sub.trial_ends_at:
        kind = 'trial_ending'
        due_at = sub.trial_ends_at
    elif (
        sub.status == WorkspaceSeatSubscription.STATUS_ACTIVE
        and (sub.payment_method == WorkspaceSeatSubscription.METHOD_MOBILE_MONEY or not sub.auto_renew)
        and sub.current_period_end
    ):
        kind = (
            'prepaid_expiring'
            if sub.payment_method == WorkspaceSeatSubscription.METHOD_MOBILE_MONEY
            else 'card_paused_expiring'
        )
        due_at = sub.current_period_end

    if due_at is None or due_at <= current_time:
        return None

    remaining_seconds = (due_at - current_time).total_seconds()
    days_remaining = int(-(-remaining_seconds // 86400))  # ceil to whole days
    if days_remaining > 7:
        return None

    milestone = '3d' if days_remaining <= 3 else '7d'
    severity = 'danger' if milestone == '3d' else 'warn'
    dismissible = milestone == '7d'

    pricing = get_seat_pricing_config()
    unit_price_str = (
        pricing['yearly_price_ghs']
        if sub.billing_interval == WorkspaceSeatSubscription.INTERVAL_YEARLY
        else pricing['monthly_price_ghs']
    )
    active_seats = count_active_seats(workspace)
    billable_seats = get_billable_seat_count(
        active_seats,
        selected_seat_count=sub.selected_seat_count,
        peak_active_seats=max(sub.period_peak_active_seats, active_seats),
    )
    estimated_amount_ghs = None
    if unit_price_str is not None:
        estimated_amount_ghs = f'{(Decimal(unit_price_str) * billable_seats).quantize(Decimal("0.01")):.2f}'

    due_date_label = due_at.strftime('%Y-%m-%d')
    day_word = 'day' if days_remaining == 1 else 'days'
    if kind == 'trial_ending':
        title = f'60-day trial ends in {days_remaining} {day_word}'
        amount_clause = f' of GHS {estimated_amount_ghs}' if estimated_amount_ghs else ''
        message = (
            f'Your first seat billing charge{amount_clause} ({billable_seats} billable seat(s)) '
            f'is scheduled for {due_date_label}. Review your card or seat count in Settings > Billing.'
        )
    elif kind == 'prepaid_expiring':
        provider_label = MOMO_PROVIDER_LABELS.get(sub.mobile_money_provider, 'Mobile Money')
        title = f'{provider_label} prepay expires in {days_remaining} {day_word}'
        message = (
            f'Prepaid access ends on {due_date_label} and does not auto-renew. '
            'Renew via Mobile Money or card in Settings > Billing to avoid read-only lock.'
        )
    else:
        title = f'Subscription expires in {days_remaining} {day_word}'
        message = (
            f'Card auto-renewal is paused and access ends on {due_date_label}. '
            'Re-enable auto-renewal or complete payment in Settings > Billing to avoid read-only lock.'
        )

    return {
        'kind': kind,
        'milestone': milestone,
        'milestone_key': f'{due_at.isoformat()}:{milestone}',
        'severity': severity,
        'dismissible': dismissible,
        'days_remaining': days_remaining,
        'due_at': due_at.isoformat(),
        'billable_seat_count': billable_seats,
        'estimated_amount_ghs': estimated_amount_ghs,
        'title': title,
        'message': message,
    }


def ensure_seat_billing_expiry_notifications(
    workspace: Workspace | None,
    *,
    now: datetime | None = None,
) -> dict | None:
    """Create deduplicated InAppNotification rows for workspace Owners at 7d and 3d milestones."""
    if workspace is None or not getattr(workspace, 'id', None):
        return None
    sub = WorkspaceSeatSubscription.objects.filter(workspace=workspace).first()
    if sub is None:
        return None
    warning = compute_seat_billing_expiry_warning(sub, workspace, now=now)
    if warning is None:
        return None

    milestone_key = warning['milestone_key'][:64]
    if sub.last_warning_milestone == milestone_key:
        return warning

    from ..models import InAppNotification

    with transaction.atomic():
        locked = WorkspaceSeatSubscription.objects.select_for_update().filter(pk=sub.pk).first()
        if locked is None or locked.last_warning_milestone == milestone_key:
            return warning
        owners = list(
            User.objects.filter(
                workspace=workspace,
                is_active=True,
                email_verified=True,
                role__is_owner=True,
            )
        )
        for owner in owners:
            InAppNotification.objects.create(
                workspace=workspace,
                recipient=owner,
                category=InAppNotification.CATEGORY_BILLING,
                title=warning['title'][:180],
                message=warning['message'],
                target_object_type='seat_billing',
                target_object_id=locked.id,
                target_label='Billing',
            )
        locked.last_warning_milestone = milestone_key
        locked.save(update_fields=['last_warning_milestone', 'updated_at'])
    return warning


def get_succeeded_seat_billing_payment_for_receipt(
    workspace: Workspace,
    user,
    payment_id: int,
) -> SeatBillingPayment:
    """Validate Owner access and return a succeeded seat billing payment for receipt PDF export."""
    _require_billing_owner(user, workspace)
    payment = (
        SeatBillingPayment.objects.select_related('subscription', 'initiated_by')
        .filter(id=payment_id, workspace=workspace)
        .first()
    )
    if payment is None:
        raise CrmDomainError('Billing payment not found.', status_code=404)
    if payment.status != SeatBillingPayment.STATUS_SUCCEEDED:
        raise CrmDomainError(
            'Payment receipts are only available for succeeded payments.',
            status_code=400,
        )
    return payment


def serialize_seat_billing_summary(workspace: Workspace, *, is_owner: bool = False) -> dict:
    """Compact summary included in auth/workspace session payloads."""
    is_unpaid = is_workspace_unpaid(workspace)
    sub = get_or_create_seat_subscription(workspace)
    active_seats = count_active_seats(workspace)
    can_view_tab = bool(is_owner or not sub.hide_billing_from_non_owners)
    next_charge_at = (
        sub.trial_ends_at
        if sub.status == WorkspaceSeatSubscription.STATUS_TRIALING and sub.trial_ends_at
        else sub.current_period_end
    )
    grace_ends_at = _get_setup_grace_ends_at(sub, workspace)
    expiry_warning = (
        compute_seat_billing_expiry_warning(sub, workspace)
        if is_owner and not is_unpaid
        else None
    )
    return {
        'status': sub.status,
        'is_unpaid': is_unpaid,
        'read_only': is_unpaid,
        'unpaid_reason': _get_unpaid_reason(sub),
        'setup_grace_hours': get_pending_setup_grace_hours(),
        'setup_grace_ends_at': grace_ends_at.isoformat() if grace_ends_at else None,
        'billing_interval': sub.billing_interval,
        'payment_method': sub.payment_method,
        'mobile_money_provider': sub.mobile_money_provider,
        'auto_renew': bool(sub.auto_renew),
        'hide_billing_from_non_owners': bool(sub.hide_billing_from_non_owners),
        'selected_seat_count': sub.selected_seat_count,
        'period_peak_active_seats': sub.period_peak_active_seats,
        'can_view_billing_tab': can_view_tab,
        'active_seat_count': active_seats,
        'trial_ends_at': sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
        'current_period_end': sub.current_period_end.isoformat() if sub.current_period_end else None,
        'next_charge_at': next_charge_at.isoformat() if next_charge_at else None,
        'last_charge_status': sub.last_charge_status,
        'has_saved_card': bool(sub.paystack_authorization_code),
        'expiry_warning': expiry_warning,
    }


def get_seat_billing_overview(workspace: Workspace, user) -> dict:
    """Return full billing overview for Owner, or restricted read-only view for non-Owners."""
    is_unpaid = is_workspace_unpaid(workspace)
    sub = get_or_create_seat_subscription(workspace)
    is_owner = is_workspace_owner(user, workspace)

    if not is_owner and sub.hide_billing_from_non_owners:
        raise CrmDomainError(
            'The workspace Owner has hidden billing information from non-Owners.',
            status_code=403,
        )

    active_seats = count_active_seats(workspace)
    pending_invites = _count_pending_invites(workspace)
    pricing = get_seat_pricing_config()

    unit_price_str = (
        pricing['yearly_price_ghs']
        if sub.billing_interval == WorkspaceSeatSubscription.INTERVAL_YEARLY
        else pricing['monthly_price_ghs']
    )
    min_seats = get_seat_minimum_billable_seats()
    effective_peak = max(sub.period_peak_active_seats, active_seats)
    billable_seats = get_billable_seat_count(
        active_seats,
        selected_seat_count=sub.selected_seat_count,
        peak_active_seats=effective_peak,
    )
    estimated_next_total_ghs = None
    if unit_price_str is not None:
        est = (Decimal(unit_price_str) * billable_seats).quantize(Decimal('0.01'))
        estimated_next_total_ghs = f'{est:.2f}'

    next_charge_at = (
        sub.trial_ends_at
        if sub.status == WorkspaceSeatSubscription.STATUS_TRIALING and sub.trial_ends_at
        else sub.current_period_end
    )

    base_subscription = {
        'status': sub.status,
        'is_unpaid': is_unpaid,
        'read_only': is_unpaid,
        'unpaid_reason': _get_unpaid_reason(sub),
        'setup_grace_hours': get_pending_setup_grace_hours(),
        'setup_grace_ends_at': (
            grace_end.isoformat() if (grace_end := _get_setup_grace_ends_at(sub, workspace)) else None
        ),
        'billing_interval': sub.billing_interval,
        'payment_method': sub.payment_method,
        'mobile_money_provider': sub.mobile_money_provider,
        'mobile_money_provider_label': MOMO_PROVIDER_LABELS.get(sub.mobile_money_provider, ''),
        'auto_renew': bool(sub.auto_renew),
        'hide_billing_from_non_owners': bool(sub.hide_billing_from_non_owners),
        'trial_started_at': sub.trial_started_at.isoformat() if sub.trial_started_at else None,
        'trial_ends_at': sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
        'current_period_start': sub.current_period_start.isoformat() if sub.current_period_start else None,
        'current_period_end': sub.current_period_end.isoformat() if sub.current_period_end else None,
        'next_charge_at': next_charge_at.isoformat() if next_charge_at else None,
        'last_billed_seat_count': sub.last_billed_seat_count,
        'last_charge_status': sub.last_charge_status,
        'last_charge_amount_ghs': (
            f'{sub.last_charge_amount_ghs:.2f}' if sub.last_charge_amount_ghs is not None else None
        ),
        'last_charge_at': sub.last_charge_at.isoformat() if sub.last_charge_at else None,
        'last_charge_error': sub.last_charge_error if is_owner else '',
    }

    if not is_owner:
        return {
            'subscription': base_subscription,
            'seats': {
                'active_seat_count': active_seats,
                'pending_invite_count': pending_invites,
                'minimum_billable_seats': min_seats,
                'selected_seat_count': sub.selected_seat_count,
                'period_peak_active_seats': effective_peak,
                'billable_seat_count': billable_seats,
                'estimated_next_total_ghs': None,
            },
            'pricing': {
                'currency': 'GHS',
                'monthly_price_ghs': pricing['monthly_price_ghs'],
                'yearly_price_ghs': pricing['yearly_price_ghs'],
                'minimum_billable_seats': min_seats,
                'minimum_monthly_total_ghs': pricing['minimum_monthly_total_ghs'],
                'minimum_yearly_total_ghs': pricing['minimum_yearly_total_ghs'],
                'trial_days': pricing['trial_days'],
                'all_features_included': True,
                'free_plan_available': False,
                'billing_ready': pricing['billing_ready'],
            },
            'permissions': {
                'can_manage_seat_plan': False,
                'is_owner': False,
            },
            'card': None,
            'trial_eligibility': None,
            'payments': [],
        }

    owner_email = _get_workspace_owner_email(workspace, fallback_user=user)
    trial_eligible, trial_ineligible_reason = _check_trial_eligibility(workspace, sub, owner_email)

    has_saved_card = bool(sub.paystack_authorization_code)
    card_info = (
        {
            'has_card': True,
            'brand': sub.card_brand or 'Card',
            'last4': sub.card_last4,
            'exp_month': sub.card_exp_month,
            'exp_year': sub.card_exp_year,
            'bank': sub.card_bank,
            'reusable': bool(sub.card_reusable),
        }
        if has_saved_card
        else {
            'has_card': False,
            'brand': '',
            'last4': '',
            'exp_month': '',
            'exp_year': '',
            'bank': '',
            'reusable': False,
        }
    )

    payments = [
        serialize_seat_billing_payment(p)
        for p in SeatBillingPayment.objects.filter(workspace=workspace, subscription=sub)
        .select_related('initiated_by')
        .order_by('-created_at', '-id')[:25]
    ]

    expiry_warning = (
        ensure_seat_billing_expiry_notifications(workspace)
        if not is_unpaid
        else None
    )

    return {
        'subscription': base_subscription,
        'expiry_warning': expiry_warning,
        'seats': {
            'active_seat_count': active_seats,
            'pending_invite_count': pending_invites,
            'minimum_billable_seats': min_seats,
            'selected_seat_count': sub.selected_seat_count,
            'period_peak_active_seats': effective_peak,
            'billable_seat_count': billable_seats,
            'unit_price_ghs': unit_price_str,
            'estimated_next_total_ghs': estimated_next_total_ghs,
        },
        'pricing': pricing,
        'permissions': {
            'can_manage_seat_plan': True,
            'is_owner': True,
        },
        'card': card_info,
        'trial_eligibility': {
            'eligible': trial_eligible,
            'reason': trial_ineligible_reason,
            'email': owner_email,
        },
        'payments': payments,
    }


def _build_billing_callback_url(workspace: Workspace, reference: str) -> str:
    app_base = (getattr(settings, 'APP_BASE_URL', 'http://localhost:5173') or '').rstrip('/')
    return f'{app_base}/{workspace.slug}/settings/billing?billing_reference={reference}'


def _parse_interval(raw_interval, fallback: str) -> str:
    if raw_interval in (None, ''):
        return fallback if fallback in VALID_INTERVALS else WorkspaceSeatSubscription.INTERVAL_MONTHLY
    norm = str(raw_interval).strip().lower()
    if norm not in VALID_INTERVALS:
        raise CrmDomainError('Billing interval must be monthly or yearly.', status_code=400)
    return norm


def update_seat_billing_settings(workspace: Workspace, user, payload: dict) -> dict:
    """Owner-only settings update for interval, saved-card auto-renew, and non-Owner visibility."""
    _require_billing_owner(user, workspace)

    with transaction.atomic():
        sub = WorkspaceSeatSubscription.objects.select_for_update().get_or_create(
            workspace=workspace,
            defaults={'status': WorkspaceSeatSubscription.STATUS_PENDING_SETUP},
        )[0]
        audit_changes: list[tuple[str, object, object]] = []

        if 'billing_interval' in payload:
            next_interval = _parse_interval(payload.get('billing_interval'), sub.billing_interval)
            if next_interval != sub.billing_interval:
                audit_changes.append(('billing_interval', sub.billing_interval, next_interval))
                sub.billing_interval = next_interval

        if 'hide_billing_from_non_owners' in payload:
            raw_hide = payload.get('hide_billing_from_non_owners')
            if not isinstance(raw_hide, bool):
                raise CrmDomainError('hide_billing_from_non_owners must be a boolean.', status_code=400)
            if raw_hide != sub.hide_billing_from_non_owners:
                audit_changes.append(
                    ('hide_billing_from_non_owners', sub.hide_billing_from_non_owners, raw_hide)
                )
                sub.hide_billing_from_non_owners = raw_hide

        if 'selected_seat_count' in payload:
            raw_seats = payload.get('selected_seat_count')
            if isinstance(raw_seats, bool):
                raise CrmDomainError('selected_seat_count must be an integer.', status_code=400)
            try:
                parsed_seats = int(raw_seats)
            except (TypeError, ValueError) as exc:
                raise CrmDomainError('selected_seat_count must be an integer.', status_code=400) from exc
            min_seats = get_seat_minimum_billable_seats()
            active_seats = count_active_seats(workspace)
            floor_seats = max(min_seats, active_seats)
            if parsed_seats < floor_seats:
                if active_seats > min_seats:
                    raise CrmDomainError(
                        f'Selected seats cannot be lower than your {active_seats} active seat(s).',
                        status_code=400,
                    )
                raise CrmDomainError(
                    f'Minimum seat count is {min_seats}.',
                    status_code=400,
                )
            if parsed_seats > 10000:
                raise CrmDomainError('Seat count cannot exceed 10,000.', status_code=400)
            if parsed_seats != sub.selected_seat_count:
                audit_changes.append(('selected_seat_count', sub.selected_seat_count, parsed_seats))
                sub.selected_seat_count = parsed_seats

        if 'auto_renew' in payload:
            raw_auto = payload.get('auto_renew')
            if not isinstance(raw_auto, bool):
                raise CrmDomainError('auto_renew must be a boolean.', status_code=400)
            if raw_auto:
                if not sub.paystack_authorization_code:
                    raise CrmDomainError(
                        'Authorize a card before enabling automatic renewal.',
                        status_code=400,
                    )
                if sub.payment_method != WorkspaceSeatSubscription.METHOD_CARD:
                    audit_changes.append(
                        ('payment_method', sub.payment_method, WorkspaceSeatSubscription.METHOD_CARD)
                    )
                    sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
            if raw_auto != sub.auto_renew:
                audit_changes.append(('auto_renew', sub.auto_renew, raw_auto))
                sub.auto_renew = raw_auto

        if audit_changes:
            sub.save()
            for field_name, prev_val, new_val in audit_changes:
                record_audit_event(
                    workspace=workspace,
                    object_type='seat_subscription',
                    object_id=sub.id,
                    record_label=workspace.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name=field_name,
                    previous_value=prev_val,
                    new_value=new_val,
                    actor_kind=AuditLog.ACTOR_KIND_PERSON,
                    actor_user=user,
                )

    return get_seat_billing_overview(workspace, user)


def initiate_trial_card_authorization(workspace: Workspace, user, payload: dict) -> dict:
    """Initialize Paystack card checkout to authorize a 60-day seat trial (one per email)."""
    _require_billing_owner(user, workspace)
    _require_paystack_ready()

    sub = get_or_create_seat_subscription(workspace)
    interval = _parse_interval(payload.get('billing_interval'), sub.billing_interval)
    unit_price = _require_configured_price(interval)

    owner_email = _get_workspace_owner_email(workspace, fallback_user=user)
    eligible, reason = _check_trial_eligibility(workspace, sub, owner_email)
    if not eligible:
        raise CrmDomainError(reason, status_code=409)

    auth_amount_ghs = get_card_auth_amount_ghs()
    reference = f'{SEAT_BILLING_REF_PREFIX}{workspace.id}_{secrets.token_hex(8)}'
    callback_url = _build_billing_callback_url(workspace, reference)

    try:
        init_res = initialize_paystack_transaction(
            email=owner_email,
            amount_pesewas=_to_pesewas(auth_amount_ghs),
            reference=reference,
            callback_url=callback_url,
            channels=['card'],
            metadata={
                'purpose': 'seat_trial_authorization',
                'workspace_id': workspace.id,
                'workspace_slug': workspace.slug,
                'billing_interval': interval,
                'trial_email': owner_email,
                'user_id': user.id,
            },
        )
    except PaystackNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except PaystackError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    payment = SeatBillingPayment.objects.create(
        workspace=workspace,
        subscription=sub,
        initiated_by=user,
        reference=init_res['reference'],
        kind=SeatBillingPayment.KIND_TRIAL_AUTH,
        billing_interval=interval,
        payment_channel='card',
        seat_count=get_billable_seat_count(
            count_active_seats(workspace),
            selected_seat_count=sub.selected_seat_count,
            peak_active_seats=sub.period_peak_active_seats,
        ),
        unit_price_ghs=unit_price,
        amount_ghs=auth_amount_ghs,
        currency='GHS',
        status=SeatBillingPayment.STATUS_PENDING,
        paystack_access_code=init_res['access_code'],
        paystack_authorization_url=init_res['authorization_url'],
    )

    return {
        'payment': serialize_seat_billing_payment(payment),
        'authorization_url': payment.paystack_authorization_url,
        'reference': payment.reference,
    }


def initiate_card_seat_payment(workspace: Workspace, user, payload: dict) -> dict:
    """Initialize Paystack card checkout either to pay a full seat period or update the saved card."""
    _require_billing_owner(user, workspace)
    _require_paystack_ready()

    sub = get_or_create_seat_subscription(workspace)
    mode = str(payload.get('mode') or 'pay').strip().lower()
    if mode not in ('pay', 'update_card'):
        raise CrmDomainError('mode must be pay or update_card.', status_code=400)

    interval = _parse_interval(payload.get('billing_interval'), sub.billing_interval)
    unit_price = _require_configured_price(interval)
    active_seats = get_billable_seat_count(
        count_active_seats(workspace),
        selected_seat_count=sub.selected_seat_count,
        peak_active_seats=sub.period_peak_active_seats,
    )
    owner_email = _get_workspace_owner_email(workspace, fallback_user=user)

    if mode == 'update_card':
        amount_ghs = get_card_auth_amount_ghs()
        kind = SeatBillingPayment.KIND_CARD_AUTH_UPDATE
        purpose = 'seat_card_update'
    else:
        amount_ghs = (unit_price * active_seats).quantize(Decimal('0.01'))
        kind = SeatBillingPayment.KIND_CARD_PAYMENT
        purpose = 'seat_card_payment'

    reference = f'{SEAT_BILLING_REF_PREFIX}{workspace.id}_{secrets.token_hex(8)}'
    callback_url = _build_billing_callback_url(workspace, reference)

    try:
        init_res = initialize_paystack_transaction(
            email=owner_email,
            amount_pesewas=_to_pesewas(amount_ghs),
            reference=reference,
            callback_url=callback_url,
            channels=['card'],
            metadata={
                'purpose': purpose,
                'workspace_id': workspace.id,
                'workspace_slug': workspace.slug,
                'billing_interval': interval,
                'seat_count': active_seats,
                'user_id': user.id,
            },
        )
    except PaystackNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except PaystackError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    payment = SeatBillingPayment.objects.create(
        workspace=workspace,
        subscription=sub,
        initiated_by=user,
        reference=init_res['reference'],
        kind=kind,
        billing_interval=interval,
        payment_channel='card',
        seat_count=active_seats,
        unit_price_ghs=unit_price,
        amount_ghs=amount_ghs,
        currency='GHS',
        status=SeatBillingPayment.STATUS_PENDING,
        paystack_access_code=init_res['access_code'],
        paystack_authorization_url=init_res['authorization_url'],
    )

    return {
        'payment': serialize_seat_billing_payment(payment),
        'authorization_url': payment.paystack_authorization_url,
        'reference': payment.reference,
    }


def initiate_mobile_money_prepay(workspace: Workspace, user, payload: dict) -> dict:
    """Initialize a one-time prepaid GHS seat payment via MTN, Telecel, or AirtelTigo."""
    _require_billing_owner(user, workspace)
    _require_paystack_ready()

    provider = str(payload.get('provider') or '').strip().lower()
    if provider not in VALID_MOMO_PROVIDERS:
        raise CrmDomainError(
            'Mobile money provider must be mtn, telecel, or airteltigo.',
            status_code=400,
        )

    sub = get_or_create_seat_subscription(workspace)
    interval = _parse_interval(payload.get('billing_interval'), sub.billing_interval)
    unit_price = _require_configured_price(interval)
    active_seats = get_billable_seat_count(
        count_active_seats(workspace),
        selected_seat_count=sub.selected_seat_count,
        peak_active_seats=sub.period_peak_active_seats,
    )
    amount_ghs = (unit_price * active_seats).quantize(Decimal('0.01'))
    owner_email = _get_workspace_owner_email(workspace, fallback_user=user)

    reference = f'{SEAT_BILLING_REF_PREFIX}{workspace.id}_{secrets.token_hex(8)}'
    callback_url = _build_billing_callback_url(workspace, reference)

    try:
        init_res = initialize_paystack_transaction(
            email=owner_email,
            amount_pesewas=_to_pesewas(amount_ghs),
            reference=reference,
            callback_url=callback_url,
            channels=['mobile_money'],
            metadata={
                'purpose': 'seat_mobile_money_prepay',
                'workspace_id': workspace.id,
                'workspace_slug': workspace.slug,
                'billing_interval': interval,
                'mobile_money_provider': provider,
                'seat_count': active_seats,
                'user_id': user.id,
            },
        )
    except PaystackNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except PaystackError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    payment = SeatBillingPayment.objects.create(
        workspace=workspace,
        subscription=sub,
        initiated_by=user,
        reference=init_res['reference'],
        kind=SeatBillingPayment.KIND_MOBILE_MONEY_PREPAY,
        billing_interval=interval,
        payment_channel='mobile_money',
        mobile_money_provider=provider,
        seat_count=active_seats,
        unit_price_ghs=unit_price,
        amount_ghs=amount_ghs,
        currency='GHS',
        status=SeatBillingPayment.STATUS_PENDING,
        paystack_access_code=init_res['access_code'],
        paystack_authorization_url=init_res['authorization_url'],
    )

    return {
        'payment': serialize_seat_billing_payment(payment),
        'authorization_url': payment.paystack_authorization_url,
        'reference': payment.reference,
    }


def _apply_card_metadata_to_subscription(sub: WorkspaceSeatSubscription, card_meta: dict) -> None:
    if card_meta.get('customer_code'):
        sub.paystack_customer_code = card_meta['customer_code']
    if card_meta.get('authorization_code'):
        sub.paystack_authorization_code = card_meta['authorization_code']
        sub.card_reusable = bool(card_meta.get('reusable', False))
    if card_meta.get('brand'):
        sub.card_brand = card_meta['brand']
    if card_meta.get('last4'):
        sub.card_last4 = card_meta['last4']
    if card_meta.get('exp_month'):
        sub.card_exp_month = card_meta['exp_month']
    if card_meta.get('exp_year'):
        sub.card_exp_year = card_meta['exp_year']
    if card_meta.get('bank'):
        sub.card_bank = card_meta['bank']


def apply_seat_billing_payment_success(
    *,
    reference: str,
    tx_data: dict,
    actor_user=None,
    actor_label: str = 'Paystack',
) -> tuple[SeatBillingPayment, bool]:
    """Idempotently settle a verified Paystack charge.success for seat billing."""
    refund_needed_payment_id: int | None = None
    trial_conflict_error: CrmDomainError | None = None
    now = timezone.now()

    with transaction.atomic():
        payment = (
            SeatBillingPayment.objects.select_for_update()
            .select_related('workspace', 'subscription')
            .filter(reference=reference)
            .first()
        )
        if payment is None:
            raise CrmDomainError('Seat billing payment reference not found.', status_code=404)

        if payment.status == SeatBillingPayment.STATUS_SUCCEEDED:
            return payment, False

        expected_pesewas = _to_pesewas(payment.amount_ghs)
        currency = str(tx_data.get('currency') or 'GHS').strip().upper()
        amount_pesewas = int(tx_data.get('amount') or 0)
        if currency != 'GHS':
            raise CrmDomainError('Payment currency must be GHS.', status_code=400)
        if amount_pesewas < expected_pesewas:
            raise CrmDomainError('Verified Paystack amount is less than expected.', status_code=400)

        sub = (
            WorkspaceSeatSubscription.objects.select_for_update()
            .get(pk=payment.subscription_id)
        )
        card_meta = _extract_card_metadata(tx_data)
        tx_id = str(tx_data.get('id') or '').strip()[:128]
        channel = str(tx_data.get('channel') or payment.payment_channel or '').strip().lower()[:32]
        prev_status = sub.status

        if payment.kind == SeatBillingPayment.KIND_TRIAL_AUTH:
            owner_email = _get_workspace_owner_email(payment.workspace, fallback_user=actor_user or payment.initiated_by)
            try:
                with transaction.atomic():
                    TrialEmailRegistry.objects.create(
                        email=owner_email,
                        first_workspace=payment.workspace,
                        first_workspace_slug=payment.workspace.slug,
                        started_at=now,
                    )
            except IntegrityError as exc:
                payment.status = SeatBillingPayment.STATUS_FAILED
                payment.failure_reason = (
                    f'A 60-day trial has already been used for {owner_email}.'
                )[:255]
                payment.paystack_transaction_id = tx_id
                payment.save(update_fields=['status', 'failure_reason', 'paystack_transaction_id', 'updated_at'])
                refund_needed_payment_id = payment.id
                trial_conflict_error = CrmDomainError(
                    f'A 60-day trial has already been used for {owner_email}.',
                    status_code=409,
                )
            else:
                trial_end = now + timedelta(days=get_seat_trial_days())
                _apply_card_metadata_to_subscription(sub, card_meta)
                sub.status = WorkspaceSeatSubscription.STATUS_TRIALING
                sub.billing_interval = payment.billing_interval
                sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
                sub.mobile_money_provider = ''
                sub.auto_renew = True
                sub.trial_email = owner_email
                sub.trial_started_at = now
                sub.trial_ends_at = trial_end
                sub.current_period_start = now
                sub.current_period_end = trial_end
                sub.period_peak_active_seats = max(
                    sub.period_peak_active_seats,
                    payment.workspace.users.filter(is_active=True, email_verified=True).count(),
                )
                sub.last_charge_status = WorkspaceSeatSubscription.CHARGE_STATUS_NONE
                sub.last_charge_error = ''
                sub.save()

                payment.period_start = now
                payment.period_end = trial_end
                refund_needed_payment_id = payment.id

        elif payment.kind == SeatBillingPayment.KIND_CARD_AUTH_UPDATE:
            _apply_card_metadata_to_subscription(sub, card_meta)
            on_active_momo = (
                sub.payment_method == WorkspaceSeatSubscription.METHOD_MOBILE_MONEY
                and sub.status == WorkspaceSeatSubscription.STATUS_ACTIVE
                and sub.current_period_end is not None
                and sub.current_period_end > now
            )
            if not on_active_momo:
                sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
                sub.auto_renew = True
            sub.save()
            refund_needed_payment_id = payment.id

        elif payment.kind == SeatBillingPayment.KIND_CARD_PAYMENT:
            _apply_card_metadata_to_subscription(sub, card_meta)
            base_start = (
                sub.current_period_end
                if sub.current_period_end
                and sub.current_period_end > now
                and sub.status in (
                    WorkspaceSeatSubscription.STATUS_ACTIVE,
                    WorkspaceSeatSubscription.STATUS_TRIALING,
                )
                else now
            )
            period_end = advance_billing_datetime(base_start, payment.billing_interval)
            sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
            sub.billing_interval = payment.billing_interval
            sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
            sub.mobile_money_provider = ''
            sub.auto_renew = True
            sub.current_period_start = base_start
            sub.current_period_end = period_end
            sub.last_billed_seat_count = payment.seat_count
            sub.period_peak_active_seats = payment.workspace.users.filter(
                is_active=True, email_verified=True
            ).count()
            sub.last_charge_status = WorkspaceSeatSubscription.CHARGE_STATUS_SUCCEEDED
            sub.last_charge_amount_ghs = payment.amount_ghs
            sub.last_charge_at = now
            sub.last_charge_reference = payment.reference
            sub.last_charge_error = ''
            sub.save()

            payment.period_start = base_start
            payment.period_end = period_end

        elif payment.kind == SeatBillingPayment.KIND_MOBILE_MONEY_PREPAY:
            base_start = (
                sub.current_period_end
                if sub.current_period_end and sub.current_period_end > now
                else now
            )
            period_end = advance_billing_datetime(base_start, payment.billing_interval)
            detected_provider = _detect_momo_provider(tx_data, fallback=payment.mobile_money_provider)
            sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
            sub.billing_interval = payment.billing_interval
            sub.payment_method = WorkspaceSeatSubscription.METHOD_MOBILE_MONEY
            sub.mobile_money_provider = detected_provider or payment.mobile_money_provider
            sub.auto_renew = False
            sub.current_period_start = base_start
            sub.current_period_end = period_end
            sub.last_billed_seat_count = payment.seat_count
            sub.period_peak_active_seats = payment.workspace.users.filter(
                is_active=True, email_verified=True
            ).count()
            sub.last_charge_status = WorkspaceSeatSubscription.CHARGE_STATUS_SUCCEEDED
            sub.last_charge_amount_ghs = payment.amount_ghs
            sub.last_charge_at = now
            sub.last_charge_reference = payment.reference
            sub.last_charge_error = ''
            sub.save()

            payment.mobile_money_provider = sub.mobile_money_provider
            payment.period_start = base_start
            payment.period_end = period_end

        if trial_conflict_error is None:
            payment.status = SeatBillingPayment.STATUS_SUCCEEDED
            payment.payment_channel = channel or payment.payment_channel
            payment.paystack_transaction_id = tx_id
            payment.paid_at = now
            payment.failure_reason = ''
            payment.save()

            record_audit_event(
                workspace=payment.workspace,
                object_type='seat_subscription',
                object_id=sub.id,
                record_label=payment.workspace.name,
                action=AuditLog.ACTION_UPDATE,
                field_name='status',
                previous_value=prev_status,
                new_value=sub.status,
                actor_kind=AuditLog.ACTOR_KIND_PERSON if actor_user is not None else AuditLog.ACTOR_KIND_PROVIDER,
                actor_user=actor_user,
                actor_label='' if actor_user is not None else actor_label,
            )

    if refund_needed_payment_id is not None:
        fresh_payment = SeatBillingPayment.objects.filter(pk=refund_needed_payment_id).first()
        if fresh_payment is not None:
            _attempt_verification_auto_refund(fresh_payment)
            payment = fresh_payment

    if trial_conflict_error is not None:
        raise trial_conflict_error

    return payment, True


def verify_seat_billing_payment(workspace: Workspace, user, reference: str) -> dict:
    """Verify a Paystack seat billing reference after checkout redirect (Owner-only)."""
    _require_billing_owner(user, workspace)
    clean_ref = (reference or '').strip()
    if not clean_ref:
        raise CrmDomainError('Billing payment reference is required.', status_code=400)

    payment = SeatBillingPayment.objects.filter(workspace=workspace, reference=clean_ref).first()
    if payment is None:
        raise CrmDomainError('Billing payment reference was not found for this workspace.', status_code=404)

    if payment.status == SeatBillingPayment.STATUS_SUCCEEDED:
        return {
            **get_seat_billing_overview(workspace, user),
            'verified': True,
            'applied': False,
            'payment': serialize_seat_billing_payment(payment),
            'message': 'This payment has already been confirmed.',
        }

    _require_paystack_ready()
    try:
        tx_data = verify_paystack_transaction(clean_ref)
    except PaystackNotConfiguredError as exc:
        raise CrmDomainError(str(exc), status_code=503) from exc
    except PaystackError as exc:
        raise CrmDomainError(str(exc), status_code=exc.status_code) from exc

    tx_status = str(tx_data.get('status') or '').strip().lower()
    if tx_status == 'success':
        updated_payment, applied = apply_seat_billing_payment_success(
            reference=clean_ref,
            tx_data=tx_data,
            actor_user=user,
        )
        message_map = {
            SeatBillingPayment.KIND_TRIAL_AUTH: 'Card authorized. Your 60-day trial is now active.',
            SeatBillingPayment.KIND_CARD_AUTH_UPDATE: 'Your saved card has been updated.',
            SeatBillingPayment.KIND_CARD_PAYMENT: 'Card payment confirmed. Your subscription is active.',
            SeatBillingPayment.KIND_MOBILE_MONEY_PREPAY: 'Mobile money prepay confirmed. Your paid period has been extended once (no auto-renew).',
        }
        return {
            **get_seat_billing_overview(workspace, user),
            'verified': True,
            'applied': applied,
            'payment': serialize_seat_billing_payment(updated_payment),
            'message': message_map.get(updated_payment.kind, 'Payment confirmed.'),
        }

    if tx_status in ('failed', 'abandoned', 'reversed'):
        reason = str(tx_data.get('gateway_response') or f'Payment {tx_status}.')[:255]
        payment.status = SeatBillingPayment.STATUS_FAILED
        payment.failure_reason = reason
        payment.save(update_fields=['status', 'failure_reason', 'updated_at'])
        return {
            **get_seat_billing_overview(workspace, user),
            'verified': False,
            'applied': False,
            'payment': serialize_seat_billing_payment(payment),
            'message': reason,
        }

    return {
        **get_seat_billing_overview(workspace, user),
        'verified': False,
        'applied': False,
        'payment': serialize_seat_billing_payment(payment),
        'message': f'Paystack transaction status is "{tx_status or "pending"}".',
    }


def _mark_subscription_unpaid_for_failure(
    sub: WorkspaceSeatSubscription,
    *,
    reason: str,
    reference: str = '',
    amount_ghs: Decimal | None = None,
    now: datetime | None = None,
    actor_label: str = 'Paystack',
) -> None:
    ts = now or timezone.now()
    prev_status = sub.status
    sub.status = WorkspaceSeatSubscription.STATUS_UNPAID
    sub.last_charge_status = WorkspaceSeatSubscription.CHARGE_STATUS_FAILED
    sub.last_charge_at = ts
    if reference:
        sub.last_charge_reference = reference[:96]
    if amount_ghs is not None:
        sub.last_charge_amount_ghs = amount_ghs
    sub.last_charge_error = (reason or 'Card charge failed.')[:255]
    sub.save()

    record_audit_event(
        workspace=sub.workspace,
        object_type='seat_subscription',
        object_id=sub.id,
        record_label=sub.workspace.name,
        action=AuditLog.ACTION_UPDATE,
        field_name='status',
        previous_value=prev_status,
        new_value=sub.status,
        actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
        actor_label=actor_label,
    )


def handle_seat_billing_paystack_webhook(payload: dict) -> dict:
    """Process already-signature-verified Paystack webhook events for seat billing."""
    event_name = str(payload.get('event') or '').strip().lower()
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    reference = str(data.get('reference') or '').strip()

    if event_name == 'charge.success':
        if not reference or not SeatBillingPayment.objects.filter(reference=reference).exists():
            return {'ok': True, 'ignored': True, 'reason': 'not_seat_billing_payment'}
        payment, applied = apply_seat_billing_payment_success(
            reference=reference,
            tx_data=data,
            actor_label='Paystack Webhook',
        )
        return {
            'ok': True,
            'applied': applied,
            'reference': payment.reference,
            'status': payment.status,
        }

    if event_name in ('charge.failed', 'invoice.payment_failed'):
        if reference:
            payment = (
                SeatBillingPayment.objects.select_related('workspace', 'subscription')
                .filter(reference=reference)
                .first()
            )
            if payment is not None:
                reason = str(data.get('gateway_response') or data.get('description') or 'Card charge failed.')[:255]
                payment.status = SeatBillingPayment.STATUS_FAILED
                payment.failure_reason = reason
                payment.save(update_fields=['status', 'failure_reason', 'updated_at'])
                now_ts = timezone.now()
                should_mark_unpaid = (
                    payment.kind == SeatBillingPayment.KIND_CARD_RENEWAL
                    or not _has_active_paid_or_trial_coverage(payment.subscription, now_ts)
                )
                # Do not lock out an already-active/trialing workspace on a failed optional card update,
                # early MoMo prepay, or trial auth attempt.
                if should_mark_unpaid and payment.kind in (
                    SeatBillingPayment.KIND_CARD_RENEWAL,
                    SeatBillingPayment.KIND_CARD_PAYMENT,
                ):
                    _mark_subscription_unpaid_for_failure(
                        payment.subscription,
                        reason=reason,
                        reference=payment.reference,
                        amount_ghs=payment.amount_ghs,
                        now=now_ts,
                        actor_label='Paystack Webhook',
                    )
                    return {'ok': True, 'marked_unpaid': True, 'reference': payment.reference}
                return {'ok': True, 'marked_unpaid': False, 'reference': payment.reference}

        # Fallback: match native Paystack subscription_code if configured
        sub_code = ''
        if isinstance(data.get('subscription'), dict):
            sub_code = str(data['subscription'].get('subscription_code') or '').strip()
        else:
            sub_code = str(data.get('subscription_code') or '').strip()
        if sub_code:
            sub = (
                WorkspaceSeatSubscription.objects.select_related('workspace')
                .filter(paystack_subscription_code=sub_code)
                .first()
            )
            if sub is not None:
                reason = str(data.get('description') or data.get('gateway_response') or 'Paystack subscription payment failed.')[:255]
                _mark_subscription_unpaid_for_failure(
                    sub,
                    reason=reason,
                    actor_label='Paystack Webhook',
                )
                return {'ok': True, 'marked_unpaid': True, 'subscription_code': sub_code}
        return {'ok': True, 'ignored': True, 'event': event_name}

    if event_name == 'subscription.create':
        sub_code = str(data.get('subscription_code') or '').strip()
        customer = data.get('customer') if isinstance(data.get('customer'), dict) else {}
        cust_code = str(customer.get('customer_code') or '').strip()
        if sub_code and cust_code:
            sub = WorkspaceSeatSubscription.objects.filter(paystack_customer_code=cust_code).first()
            if sub is not None:
                sub.paystack_subscription_code = sub_code
                sub.save(update_fields=['paystack_subscription_code', 'updated_at'])
                return {'ok': True, 'linked': True, 'subscription_code': sub_code}
        return {'ok': True, 'ignored': True, 'event': event_name}

    if event_name in ('subscription.not_renew', 'subscription.disable'):
        sub_code = str(data.get('subscription_code') or '').strip()
        if sub_code:
            sub = (
                WorkspaceSeatSubscription.objects.select_related('workspace')
                .filter(paystack_subscription_code=sub_code)
                .first()
            )
            if sub is not None:
                sub.auto_renew = False
                sub.save(update_fields=['auto_renew', 'updated_at'])
                return {'ok': True, 'auto_renew': False, 'subscription_code': sub_code}
        return {'ok': True, 'ignored': True, 'event': event_name}

    return {'ok': True, 'ignored': True, 'event': event_name}


def is_seat_billing_webhook_payload(payload: dict) -> bool:
    """Return True if a verified Paystack webhook payload belongs to seat billing."""
    event_name = str(payload.get('event') or '').strip().lower()
    if event_name in (
        'charge.failed',
        'invoice.payment_failed',
        'subscription.create',
        'subscription.not_renew',
        'subscription.disable',
    ):
        return True
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    reference = str(data.get('reference') or '').strip()
    if reference.startswith(SEAT_BILLING_REF_PREFIX):
        return True
    if reference and SeatBillingPayment.objects.filter(reference=reference).exists():
        return True
    return False


def process_due_seat_billing(
    *,
    workspace: Workspace | None = None,
    as_of: datetime | None = None,
) -> dict:
    """Process due day-60 trial charges, card auto-renewals, and non-renewing expirations.

    Card charges are attempted exactly once (Paystack does not retry a failed card charge).
    Mobile money prepay and paused-card subscriptions never auto-renew and transition to `unpaid`.
    """
    now = as_of or timezone.now()
    summary = {
        'checked': 0,
        'charged': 0,
        'failed': 0,
        'expired_to_unpaid': 0,
        'skipped': 0,
        'details': [],
    }

    qs = WorkspaceSeatSubscription.objects.select_related('workspace')
    if workspace is not None:
        qs = qs.filter(workspace=workspace)

    candidate_ids = list(
        qs.filter(
            status__in=(
                WorkspaceSeatSubscription.STATUS_PENDING_SETUP,
                WorkspaceSeatSubscription.STATUS_TRIALING,
                WorkspaceSeatSubscription.STATUS_ACTIVE,
            )
        )
        .order_by('workspace_id')
        .values_list('id', flat=True)
    )

    for sub_id in candidate_ids:
        with transaction.atomic():
            sub = (
                WorkspaceSeatSubscription.objects.select_for_update(skip_locked=True)
                .select_related('workspace')
                .filter(pk=sub_id)
                .first()
            )
            if sub is None:
                continue

            if sub.status == WorkspaceSeatSubscription.STATUS_PENDING_SETUP:
                grace_ends_at = _get_setup_grace_ends_at(sub, sub.workspace)
                if grace_ends_at is None or grace_ends_at > now:
                    continue
                summary['checked'] += 1
                prev_status = sub.status
                sub.status = WorkspaceSeatSubscription.STATUS_UNPAID
                sub.save(update_fields=['status', 'updated_at'])
                record_audit_event(
                    workspace=sub.workspace,
                    object_type='seat_subscription',
                    object_id=sub.id,
                    record_label=sub.workspace.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='status',
                    previous_value=prev_status,
                    new_value=sub.status,
                    actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
                    actor_label='Seat Billing Scheduler',
                )
                summary['expired_to_unpaid'] += 1
                summary['details'].append(
                    {
                        'workspace': sub.workspace.slug,
                        'outcome': 'expired_to_unpaid',
                        'reason': 'setup_grace_expired',
                    }
                )
                continue

            if sub.status not in (
                WorkspaceSeatSubscription.STATUS_TRIALING,
                WorkspaceSeatSubscription.STATUS_ACTIVE,
            ):
                continue

            due_at = (
                sub.trial_ends_at
                if sub.status == WorkspaceSeatSubscription.STATUS_TRIALING and sub.trial_ends_at
                else sub.current_period_end
            )
            if due_at is None or due_at > now:
                # Proactively record 7-day / 3-day Owner billing warning notifications.
                ensure_seat_billing_expiry_notifications(sub.workspace, now=now)
                continue

            summary['checked'] += 1

            # Non-auto-renew (mobile money prepay or paused card) expires without charging.
            if not sub.auto_renew or sub.payment_method != WorkspaceSeatSubscription.METHOD_CARD:
                prev_status = sub.status
                sub.status = WorkspaceSeatSubscription.STATUS_UNPAID
                sub.save(update_fields=['status', 'updated_at'])
                record_audit_event(
                    workspace=sub.workspace,
                    object_type='seat_subscription',
                    object_id=sub.id,
                    record_label=sub.workspace.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='status',
                    previous_value=prev_status,
                    new_value=sub.status,
                    actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
                    actor_label='Seat Billing Scheduler',
                )
                summary['expired_to_unpaid'] += 1
                summary['details'].append(
                    {
                        'workspace': sub.workspace.slug,
                        'outcome': 'expired_to_unpaid',
                        'reason': 'prepaid_or_auto_renew_disabled',
                    }
                )
                continue

            # Card auto-renew / day-60 charge: attempt once, fail closed on unconfigured gateway/price.
            if not is_paystack_configured():
                summary['skipped'] += 1
                summary['details'].append(
                    {
                        'workspace': sub.workspace.slug,
                        'outcome': 'skipped',
                        'reason': 'paystack_not_configured',
                    }
                )
                continue

            try:
                unit_price = _require_configured_price(sub.billing_interval)
            except CrmDomainError:
                summary['skipped'] += 1
                summary['details'].append(
                    {
                        'workspace': sub.workspace.slug,
                        'outcome': 'skipped',
                        'reason': 'price_not_configured',
                    }
                )
                continue

            current_active = sub.workspace.users.filter(is_active=True, email_verified=True).count()
            active_seats = get_billable_seat_count(
                current_active,
                selected_seat_count=sub.selected_seat_count,
                peak_active_seats=sub.period_peak_active_seats,
            )
            amount_ghs = (unit_price * active_seats).quantize(Decimal('0.01'))
            owner_email = sub.trial_email or _get_workspace_owner_email(sub.workspace)
            reference = f'{SEAT_BILLING_REF_PREFIX}{sub.workspace_id}_ren_{secrets.token_hex(8)}'

            payment = SeatBillingPayment.objects.create(
                workspace=sub.workspace,
                subscription=sub,
                reference=reference,
                kind=SeatBillingPayment.KIND_CARD_RENEWAL,
                billing_interval=sub.billing_interval,
                payment_channel='card',
                seat_count=active_seats,
                unit_price_ghs=unit_price,
                amount_ghs=amount_ghs,
                currency='GHS',
                status=SeatBillingPayment.STATUS_PENDING,
            )

            if not sub.paystack_authorization_code:
                reason = 'No reusable card authorization is on file.'
                payment.status = SeatBillingPayment.STATUS_FAILED
                payment.failure_reason = reason
                payment.save(update_fields=['status', 'failure_reason', 'updated_at'])
                _mark_subscription_unpaid_for_failure(
                    sub,
                    reason=reason,
                    reference=reference,
                    amount_ghs=amount_ghs,
                    now=now,
                    actor_label='Seat Billing Scheduler',
                )
                summary['failed'] += 1
                summary['details'].append(
                    {'workspace': sub.workspace.slug, 'outcome': 'failed', 'reason': reason}
                )
                continue

            try:
                charge_data = charge_paystack_authorization(
                    authorization_code=sub.paystack_authorization_code,
                    email=owner_email,
                    amount_pesewas=_to_pesewas(amount_ghs),
                    reference=reference,
                    currency='GHS',
                    metadata={
                        'purpose': 'seat_card_renewal',
                        'workspace_id': sub.workspace_id,
                        'workspace_slug': sub.workspace.slug,
                        'billing_interval': sub.billing_interval,
                        'seat_count': active_seats,
                    },
                )
            except PaystackError as exc:
                reason = str(exc)[:255]
                payment.status = SeatBillingPayment.STATUS_FAILED
                payment.failure_reason = reason
                payment.save(update_fields=['status', 'failure_reason', 'updated_at'])
                _mark_subscription_unpaid_for_failure(
                    sub,
                    reason=reason,
                    reference=reference,
                    amount_ghs=amount_ghs,
                    now=now,
                    actor_label='Seat Billing Scheduler',
                )
                summary['failed'] += 1
                summary['details'].append(
                    {'workspace': sub.workspace.slug, 'outcome': 'failed', 'reason': reason}
                )
                continue

            tx_status = str(charge_data.get('status') or '').strip().lower()
            if tx_status == 'success':
                period_end = advance_billing_datetime(now, sub.billing_interval)
                prev_status = sub.status
                sub.status = WorkspaceSeatSubscription.STATUS_ACTIVE
                sub.payment_method = WorkspaceSeatSubscription.METHOD_CARD
                sub.mobile_money_provider = ''
                sub.auto_renew = True
                sub.current_period_start = now
                sub.current_period_end = period_end
                sub.last_billed_seat_count = active_seats
                sub.period_peak_active_seats = current_active
                sub.last_charge_status = WorkspaceSeatSubscription.CHARGE_STATUS_SUCCEEDED
                sub.last_charge_amount_ghs = amount_ghs
                sub.last_charge_at = now
                sub.last_charge_reference = reference
                sub.last_charge_error = ''
                sub.save()

                payment.status = SeatBillingPayment.STATUS_SUCCEEDED
                payment.paystack_transaction_id = str(charge_data.get('id') or '').strip()[:128]
                payment.period_start = now
                payment.period_end = period_end
                payment.paid_at = now
                payment.save()

                record_audit_event(
                    workspace=sub.workspace,
                    object_type='seat_subscription',
                    object_id=sub.id,
                    record_label=sub.workspace.name,
                    action=AuditLog.ACTION_UPDATE,
                    field_name='status',
                    previous_value=prev_status,
                    new_value=sub.status,
                    actor_kind=AuditLog.ACTOR_KIND_PROVIDER,
                    actor_label='Seat Billing Scheduler',
                )
                summary['charged'] += 1
                summary['details'].append(
                    {
                        'workspace': sub.workspace.slug,
                        'outcome': 'charged',
                        'amount_ghs': f'{amount_ghs:.2f}',
                        'seat_count': active_seats,
                        'reference': reference,
                    }
                )
            else:
                reason = str(
                    charge_data.get('gateway_response')
                    or charge_data.get('message')
                    or f'Card charge {tx_status or "failed"}.'
                )[:255]
                payment.status = SeatBillingPayment.STATUS_FAILED
                payment.failure_reason = reason
                payment.paystack_transaction_id = str(charge_data.get('id') or '').strip()[:128]
                payment.save(
                    update_fields=['status', 'failure_reason', 'paystack_transaction_id', 'updated_at']
                )
                _mark_subscription_unpaid_for_failure(
                    sub,
                    reason=reason,
                    reference=reference,
                    amount_ghs=amount_ghs,
                    now=now,
                    actor_label='Seat Billing Scheduler',
                )
                summary['failed'] += 1
                summary['details'].append(
                    {'workspace': sub.workspace.slug, 'outcome': 'failed', 'reason': reason}
                )

    return summary
