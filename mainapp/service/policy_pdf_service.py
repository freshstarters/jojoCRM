from ..models import Policy
from .invoice_pdf_service import (
    _build_pdf_document,
    _format_ghs,
    _pdf_escape,
    _wrap_text,
)
from .role_service import FIELD_RIGHT_HIDDEN, get_user_field_rights, user_can_see_record


def render_policy_pdf(policy: Policy, workspace, user=None) -> bytes:
    """Render a downloadable printable Policy schedule/certificate PDF in GHS (strictly zero bank/KYC)."""
    field_rights = (
        get_user_field_rights(user, workspace, 'policy')
        if user is not None and workspace is not None
        else {}
    )

    def _visible(field_key: str) -> bool:
        return field_rights.get(field_key) != FIELD_RIGHT_HIDDEN

    ws_name = getattr(workspace, 'name', '') or 'jojoCRM Workspace'
    policy_code = (
        (policy.policy_number or '').strip()
        if _visible('policy_number') and policy.policy_number
        else f'POL-{policy.id}'
    )
    schedule_title = (
        (policy.title or '').strip()
        if _visible('title') and policy.title
        else (policy.product_name if _visible('product') else policy_code)
    )
    product_label = policy.product_name if _visible('product') else 'Hidden'
    if _visible('product') and policy.product_sku:
        product_label = f'{product_label} ({policy.product_sku})'
    carrier = (policy.carrier or '-') if _visible('carrier') else 'Hidden'
    status = policy.status if _visible('status') else 'Hidden'
    premium_str = _format_ghs(policy.premium) if _visible('premium') else 'Hidden'
    billing_freq = (policy.billing_frequency or '-') if _visible('billing_frequency') else 'Hidden'
    coverage_str = (
        _format_ghs(policy.coverage_amount)
        if _visible('coverage_amount') and policy.coverage_amount is not None
        else ('-' if _visible('coverage_amount') else 'Hidden')
    )
    effective_str = (
        policy.effective_date.isoformat()
        if _visible('effective_date') and policy.effective_date
        else '-'
    )
    expiry_str = (
        policy.expiry_date.isoformat()
        if _visible('expiry_date') and policy.expiry_date
        else '-'
    )
    renewal_str = (
        policy.renewal_date.isoformat()
        if _visible('renewal_date') and policy.renewal_date
        else '-'
    )

    holder_lines: list[str] = []
    if (
        _visible('account')
        and policy.account_id
        and policy.account
        and (user is None or user_can_see_record(user, workspace, policy.account))
    ):
        acc = policy.account
        holder_lines.append(acc.name)
        acc_meta = ' - '.join(part for part in (acc.city, acc.email, acc.phone) if part)
        if acc_meta:
            holder_lines.extend(_wrap_text(acc_meta, 44))

    if (
        _visible('contact')
        and policy.contact_id
        and policy.contact
        and (user is None or user_can_see_record(user, workspace, policy.contact))
    ):
        con = policy.contact
        con_label = getattr(workspace, 'contact_label', 'Contact') or 'Contact'
        con_line = f'{con_label}: {con.name}'
        if con.email:
            con_line += f' ({con.email})'
        holder_lines.extend(_wrap_text(con_line, 44))

    if not holder_lines:
        holder_lines.append('Policyholder details unavailable')

    cmds: list[str] = []

    def _draw_text(x: float, y: float, text: str, *, font: str = 'F1', size: int = 10, color: str = '0.09 0.13 0.21'):
        cmds.append(f'BT /{font} {size} Tf {color} rg {x:.1f} {y:.1f} Td ({_pdf_escape(text)}) Tj ET')

    def _draw_rect(x: float, y: float, w: float, h: float, *, fill: str | None = None, stroke: str | None = None):
        if fill:
            cmds.append(f'{fill} rg {x:.1f} {y:.1f} {w:.1f} {h:.1f} re f')
        if stroke:
            cmds.append(f'0.6 w {stroke} RG {x:.1f} {y:.1f} {w:.1f} {h:.1f} re S')

    def _draw_line(x1: float, y1: float, x2: float, y2: float, *, color: str = '0.84 0.87 0.91', width: float = 0.7):
        cmds.append(f'{width} w {color} RG {x1:.1f} {y1:.1f} m {x2:.1f} {y2:.1f} l S')

    # Header banner
    _draw_rect(42, 736, 511, 66, fill='0.96 0.97 0.99', stroke='0.86 0.89 0.94')
    _draw_text(56, 780, ws_name, font='F2', size=14, color='0.06 0.09 0.16')
    _draw_text(56, 762, 'POLICY SCHEDULE & CERTIFICATE SUMMARY (GHS)', font='F1', size=9, color='0.35 0.42 0.52')
    _draw_text(365, 780, f'Policy #: {policy_code}', font='F2', size=11, color='0.06 0.09 0.16')
    _draw_text(365, 762, f'Status: {status}', font='F2', size=9, color='0.15 0.39 0.92')

    y = 716.0
    for title_line in _wrap_text(schedule_title, 66)[:2]:
        _draw_text(42, y, title_line, font='F2', size=13, color='0.06 0.09 0.16')
        y -= 17

    y -= 6
    _draw_text(42, y, 'POLICYHOLDER', font='F2', size=8.5, color='0.35 0.42 0.52')
    _draw_text(320, y, 'POLICY DATES', font='F2', size=8.5, color='0.35 0.42 0.52')
    y_left = y - 15
    for line in holder_lines[:5]:
        _draw_text(42, y_left, line, font='F1', size=9.5)
        y_left -= 13

    _draw_text(320, y - 15, f'Effective Date: {effective_str}', font='F1', size=9.5)
    _draw_text(320, y - 29, f'Expiry Date:    {expiry_str}', font='F1', size=9.5)
    _draw_text(320, y - 43, f'Renewal Date:   {renewal_str}', font='F2', size=9.5, color='0.06 0.09 0.16')

    y_cursor = min(y_left, y - 62) - 10
    _draw_rect(42, y_cursor - 106, 511, 106, fill='0.98 0.99 1.00', stroke='0.84 0.87 0.91')
    _draw_text(56, y_cursor - 18, 'SCHEDULE & COVERAGE DETAILS', font='F2', size=9, color='0.30 0.36 0.45')
    _draw_line(56, y_cursor - 24, 539, y_cursor - 24, color='0.88 0.90 0.94', width=0.5)

    _draw_text(56, y_cursor - 42, f'Product / Plan:    {product_label}', font='F1', size=9.5)
    _draw_text(56, y_cursor - 58, f'Carrier:           {carrier}', font='F1', size=9.5)
    _draw_text(56, y_cursor - 74, f'Billing Frequency: {billing_freq}', font='F1', size=9.5)
    _draw_text(320, y_cursor - 42, f'Premium (GHS):  {premium_str}', font='F2', size=10, color='0.06 0.09 0.16')
    _draw_text(320, y_cursor - 60, f'Coverage Limit: {coverage_str}', font='F2', size=10, color='0.06 0.09 0.16')
    _draw_text(56, y_cursor - 92, 'Security Notice: Bank account numbers and KYC documents are excluded.', font='F1', size=8, color='0.45 0.50 0.58')

    y_cursor -= 126

    if _visible('beneficiary_summary') and policy.beneficiary_summary:
        _draw_text(42, y_cursor, 'BENEFICIARY SUMMARY', font='F2', size=8.5, color='0.35 0.42 0.52')
        y_cursor -= 14
        for line in _wrap_text(policy.beneficiary_summary, 88)[:6]:
            if y_cursor < 110:
                break
            _draw_text(42, y_cursor, line, font='F1', size=9.5)
            y_cursor -= 13
        y_cursor -= 8

    if _visible('claims_notes') and policy.claims_notes:
        _draw_text(42, y_cursor, 'CLAIMS NOTES', font='F2', size=8.5, color='0.35 0.42 0.52')
        y_cursor -= 14
        for line in _wrap_text(policy.claims_notes, 88)[:6]:
            if y_cursor < 95:
                break
            _draw_text(42, y_cursor, line, font='F1', size=9.5)
            y_cursor -= 13
        y_cursor -= 8

    if _visible('notes') and policy.notes:
        _draw_text(42, y_cursor, 'GENERAL NOTES', font='F2', size=8.5, color='0.35 0.42 0.52')
        y_cursor -= 14
        for line in _wrap_text(policy.notes, 88)[:6]:
            if y_cursor < 75:
                break
            _draw_text(42, y_cursor, line, font='F1', size=9.5)
            y_cursor -= 13

    _draw_line(42, 56, 553, 56)
    _draw_text(
        42,
        40,
        'Policy schedule generated by jojoCRM - All amounts in Ghana Cedis (GHS). No bank or KYC data.',
        font='F1',
        size=8,
        color='0.45 0.50 0.58',
    )
    _draw_text(505, 40, 'Page 1', font='F1', size=8, color='0.45 0.50 0.58')

    return _build_pdf_document(['\n'.join(cmds)])
