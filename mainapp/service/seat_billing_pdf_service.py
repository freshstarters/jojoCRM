"""Printable GHS receipt PDF generator for succeeded seat billing payments (S8.4).

Card numbers (PAN) and CVVs are never stored in jojoCRM, so card receipts show
only masked brand + last 4 digits. Auto-refunded verification authorizations
are clearly marked as 'Verification Charge (Refunded)'.
"""

from __future__ import annotations

from decimal import Decimal

from ..models import SeatBillingPayment, Workspace
from .invoice_pdf_service import _build_pdf_document, _format_ghs, _pdf_escape, _wrap_text

MOMO_LABELS = {
    'mtn': 'MTN Mobile Money',
    'telecel': 'Telecel Cash',
    'airteltigo': 'AirtelTigo Money',
}

KIND_LABELS = {
    SeatBillingPayment.KIND_TRIAL_AUTH: 'Trial card authorization',
    SeatBillingPayment.KIND_CARD_AUTH_UPDATE: 'Card update authorization',
    SeatBillingPayment.KIND_CARD_RENEWAL: 'Card auto-renewal',
    SeatBillingPayment.KIND_CARD_PAYMENT: 'Card seat payment',
    SeatBillingPayment.KIND_MOBILE_MONEY_PREPAY: 'Mobile money prepay',
}


def _receipt_kind_label(payment: SeatBillingPayment) -> str:
    base = KIND_LABELS.get(payment.kind, payment.kind.replace('_', ' ').title())
    is_verification = payment.kind in (
        SeatBillingPayment.KIND_TRIAL_AUTH,
        SeatBillingPayment.KIND_CARD_AUTH_UPDATE,
    )
    if is_verification:
        if payment.refund_status == SeatBillingPayment.REFUND_STATUS_SUCCEEDED:
            return 'Verification Charge (Refunded)'
        if payment.refund_status == SeatBillingPayment.REFUND_STATUS_PENDING:
            return 'Verification Charge (Refund Pending)'
        return 'Verification Charge'
    return base


def _payment_method_label(payment: SeatBillingPayment, sub) -> str:
    if payment.mobile_money_provider:
        return MOMO_LABELS.get(payment.mobile_money_provider, payment.mobile_money_provider.upper())
    if payment.payment_channel == 'mobile_money':
        return 'Mobile Money'
    if sub is not None and sub.card_last4:
        brand = (sub.card_brand or 'Card').strip()
        return f'{brand} ending in {sub.card_last4}'
    return (payment.payment_channel or 'Card').replace('_', ' ').title()


def render_seat_billing_receipt_pdf(payment: SeatBillingPayment, workspace: Workspace) -> bytes:
    """Render a single-page printable PDF 1.4 receipt for a succeeded seat billing payment."""
    sub = getattr(payment, 'subscription', None)
    kind_label = _receipt_kind_label(payment)
    method_label = _payment_method_label(payment, sub)
    paid_dt = payment.paid_at or payment.created_at
    paid_str = paid_dt.strftime('%Y-%m-%d %H:%M UTC') if paid_dt else '-'

    if payment.period_start and payment.period_end:
        period_str = (
            f"{payment.period_start.strftime('%Y-%m-%d')} to "
            f"{payment.period_end.strftime('%Y-%m-%d')}"
        )
    else:
        period_str = 'Verification only (no subscription period billed)'

    is_verification = payment.kind in (
        SeatBillingPayment.KIND_TRIAL_AUTH,
        SeatBillingPayment.KIND_CARD_AUTH_UPDATE,
    )

    ops: list[str] = []

    def add_text(x: int, y: int, text: str, *, font: str = 'F1', size: int = 10, color: str = '0.1 0.12 0.16'):
        ops.append(f'{color} rg BT /{font} {size} Tf {x} {y} Td ({_pdf_escape(text)}) Tj ET')

    def add_line(y: int, *, x1: int = 48, x2: int = 547, color: str = '0.82 0.85 0.90'):
        ops.append(f'{color} RG 0.75 w {x1} {y} m {x2} {y} l S')

    # Header band
    ops.append('0.06 0.14 0.28 rg 0 742 595 100 re f')
    add_text(48, 796, 'jojoCRM', font='F2', size=20, color='1 1 1')
    add_text(48, 774, 'SEAT BILLING PAYMENT RECEIPT', font='F1', size=10, color='0.78 0.84 0.95')
    add_text(415, 796, 'RECEIPT', font='F2', size=16, color='1 1 1')
    add_text(415, 774, f'Ref: {payment.reference[:26]}', font='F1', size=8.5, color='0.78 0.84 0.95')

    # Workspace & Status block
    y = 708
    add_text(48, y, 'BILLED TO', font='F2', size=8.5, color='0.40 0.45 0.52')
    add_text(350, y, 'PAYMENT STATUS', font='F2', size=8.5, color='0.40 0.45 0.52')
    y -= 18
    add_text(48, y, workspace.name[:52], font='F2', size=12)
    status_badge = (
        'REFUNDED'
        if is_verification and payment.refund_status == SeatBillingPayment.REFUND_STATUS_SUCCEEDED
        else 'PAID'
    )
    add_text(
        350,
        y,
        status_badge,
        font='F2',
        size=12,
        color='0.05 0.48 0.30' if status_badge == 'PAID' else '0.18 0.38 0.72',
    )
    y -= 15
    add_text(48, y, f'Workspace slug: /{workspace.slug}', font='F1', size=9.5, color='0.35 0.40 0.48')
    add_text(350, y, f'Paid at: {paid_str}', font='F1', size=9.5, color='0.35 0.40 0.48')

    if payment.initiated_by_id and payment.initiated_by:
        y -= 14
        add_text(48, y, f'Account: {payment.initiated_by.email}', font='F1', size=9.5, color='0.35 0.40 0.48')

    y -= 24
    add_line(y)

    # Metadata grid
    y -= 22
    meta_rows = [
        ('Receipt Reference', payment.reference),
        ('Payment Type', kind_label),
        ('Billing Interval', payment.billing_interval.title()),
        ('Payment Method', method_label),
        ('Coverage Period', period_str),
        ('Paystack Transaction ID', payment.paystack_transaction_id or '-'),
    ]
    for label, val in meta_rows:
        add_text(48, y, label, font='F2', size=9.5, color='0.35 0.40 0.48')
        add_text(215, y, str(val)[:62], font='F1', size=9.5)
        y -= 18

    y -= 10
    add_line(y)

    # Line items table header
    y -= 22
    ops.append(f'0.95 0.96 0.98 rg 48 {y - 6} 499 22 re f')
    add_text(58, y, 'DESCRIPTION', font='F2', size=8.5, color='0.35 0.40 0.48')
    add_text(310, y, 'SEATS', font='F2', size=8.5, color='0.35 0.40 0.48')
    add_text(370, y, 'UNIT PRICE', font='F2', size=8.5, color='0.35 0.40 0.48')
    add_text(468, y, 'AMOUNT (GHS)', font='F2', size=8.5, color='0.35 0.40 0.48')

    y -= 28
    desc = (
        f'{kind_label} - Card verification'
        if is_verification
        else f'jojoCRM Seat Plan ({payment.billing_interval.title()}) - {kind_label}'
    )
    add_text(58, y, desc[:46], font='F1', size=9.5)
    add_text(310, y, '-' if is_verification else str(payment.seat_count), font='F1', size=9.5)
    unit_text = '-' if is_verification else _format_ghs(payment.unit_price_ghs or Decimal('0.00'))
    add_text(370, y, unit_text, font='F1', size=9.5)
    add_text(468, y, _format_ghs(payment.amount_ghs), font='F2', size=9.5)

    y -= 22
    add_line(y)

    # Total section
    y -= 26
    add_text(340, y, 'Total Charged', font='F2', size=11)
    add_text(462, y, _format_ghs(payment.amount_ghs), font='F2', size=12, color='0.06 0.14 0.28')

    if is_verification and payment.refund_status:
        y -= 18
        refund_note = (
            'Refund status: Verification Charge (Refunded)'
            if payment.refund_status == SeatBillingPayment.REFUND_STATUS_SUCCEEDED
            else f'Refund status: {payment.refund_status.title()}'
        )
        add_text(48, y, refund_note, font='F2', size=9.5, color='0.18 0.38 0.72')
        if payment.refund_reference:
            y -= 14
            add_text(48, y, f'Refund reference: {payment.refund_reference}', font='F1', size=8.5, color='0.40 0.45 0.52')

    # Footer compliance notice
    footer_lines = _wrap_text(
        'Card numbers (PAN) and CVV security codes are never stored by jojoCRM. '
        'Payments are processed securely via Paystack in Ghana Cedis (GHS). '
        'All jojoCRM features are included with every active seat plan.',
        88,
    )
    fy = 92
    add_line(112)
    for line in footer_lines:
        add_text(48, fy, line, font='F1', size=8.2, color='0.45 0.50 0.58')
        fy -= 12

    return _build_pdf_document(['\n'.join(ops)])
