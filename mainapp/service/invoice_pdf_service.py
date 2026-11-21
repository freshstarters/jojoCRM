from decimal import Decimal

from ..models import Invoice
from .role_service import FIELD_RIGHT_HIDDEN, get_user_field_rights, user_can_see_record


def _pdf_escape(text: str) -> str:
    """Escape a string for PDF 1.4 literal text operators using WinAnsi/Latin-1."""
    safe = (
        str(text or '')
        .replace('\u2014', '-')
        .replace('\u2013', '-')
        .replace('\u2022', '*')
        .replace('\u00a0', ' ')
    )
    encoded = safe.encode('latin-1', errors='replace').decode('latin-1')
    return (
        encoded.replace('\\', '\\\\')
        .replace('(', '\\(')
        .replace(')', '\\)')
        .replace('\r', ' ')
        .replace('\n', ' ')
    )


def _wrap_text(text: str, max_chars: int) -> list[str]:
    cleaned = ' '.join(str(text or '').split())
    if not cleaned:
        return []
    words = cleaned.split(' ')
    lines: list[str] = []
    current = ''
    for word in words:
        if len(word) > max_chars:
            if current:
                lines.append(current)
                current = ''
            while len(word) > max_chars:
                lines.append(word[:max_chars])
                word = word[max_chars:]
            current = word
            continue
        candidate = f'{current} {word}'.strip() if current else word
        if len(candidate) <= max_chars:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _format_ghs(amount: Decimal | None) -> str:
    val = amount if amount is not None else Decimal('0.00')
    return f'GHS {val:,.2f}'


def _build_pdf_document(content_streams: list[str]) -> bytes:
    """Assemble a valid multi-page PDF 1.4 byte payload using standard Helvetica fonts."""
    # Object 1: Catalog, Object 2: Pages, Object 3: Helvetica, Object 4: Helvetica-Bold
    objects: list[bytes] = []
    page_count = max(1, len(content_streams))
    page_obj_ids = [5 + (idx * 2) for idx in range(page_count)]

    objects.append(b'<< /Type /Catalog /Pages 2 0 R >>')
    kids_refs = ' '.join(f'{pid} 0 R' for pid in page_obj_ids)
    objects.append(f'<< /Type /Pages /Kids [ {kids_refs} ] /Count {page_count} >>'.encode('ascii'))
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>')
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>')

    for idx, stream_str in enumerate(content_streams):
        page_id = 5 + (idx * 2)
        content_id = page_id + 1
        stream_bytes = stream_str.encode('latin-1', errors='replace')
        page_dict = (
            f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] '
            f'/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> '
            f'/Contents {content_id} 0 R >>'
        ).encode('ascii')
        content_obj = (
            f'<< /Length {len(stream_bytes)} >>\nstream\n'.encode('ascii')
            + stream_bytes
            + b'\nendstream'
        )
        objects.append(page_dict)
        objects.append(content_obj)

    chunks = [b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n']
    offsets: list[int] = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(sum(len(c) for c in chunks))
        chunks.append(f'{index} 0 obj\n'.encode('ascii'))
        chunks.append(body)
        chunks.append(b'\nendobj\n')

    xref_offset = sum(len(c) for c in chunks)
    chunks.append(f'xref\n0 {len(objects) + 1}\n'.encode('ascii'))
    chunks.append(b'0000000000 65535 f \n')
    for off in offsets[1:]:
        chunks.append(f'{off:010d} 00000 n \n'.encode('ascii'))
    chunks.append(
        (
            f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n'
            f'startxref\n{xref_offset}\n%%EOF\n'
        ).encode('ascii')
    )
    return b''.join(chunks)


def render_invoice_pdf(invoice: Invoice, workspace, user=None) -> bytes:
    """Render a commercial invoice PDF containing number, customer, dates, lines, GHS totals, and status."""
    field_rights = (
        get_user_field_rights(user, workspace, 'invoice')
        if user is not None and workspace is not None
        else {}
    )
    line_field_rights = (
        get_user_field_rights(user, workspace, 'line_item')
        if user is not None and workspace is not None
        else {}
    )

    def _inv_visible(field_key: str) -> bool:
        return field_rights.get(field_key) != FIELD_RIGHT_HIDDEN

    def _line_visible(field_key: str) -> bool:
        return line_field_rights.get(field_key) != FIELD_RIGHT_HIDDEN

    ws_name = getattr(workspace, 'name', '') or 'jojoCRM Workspace'
    inv_number = (
        invoice.invoice_number
        if _inv_visible('invoice_number')
        else f'INV-{invoice.id}'
    )
    inv_status = invoice.status if _inv_visible('status') else 'Hidden'
    issue_str = (
        invoice.issue_date.isoformat()
        if _inv_visible('issue_date') and invoice.issue_date
        else '-'
    )
    due_str = (
        invoice.due_date.isoformat()
        if _inv_visible('due_date') and invoice.due_date
        else '-'
    )

    customer_lines: list[str] = []
    if (
        _inv_visible('account')
        and invoice.account_id
        and invoice.account
        and (user is None or user_can_see_record(user, workspace, invoice.account))
    ):
        acc = invoice.account
        customer_lines.append(acc.name)
        acc_meta = ' · '.join(part for part in (acc.city, acc.email, acc.phone) if part)
        if acc_meta:
            customer_lines.extend(_wrap_text(acc_meta, 46))

    if (
        _inv_visible('contact')
        and invoice.contact_id
        and invoice.contact
        and (user is None or user_can_see_record(user, workspace, invoice.contact))
    ):
        con = invoice.contact
        con_label = getattr(workspace, 'contact_label', 'Contact') or 'Contact'
        con_line = f'{con_label}: {con.name}'
        if con.email:
            con_line += f' ({con.email})'
        customer_lines.extend(_wrap_text(con_line, 46))

    if not customer_lines:
        customer_lines.append('Customer details unavailable')

    line_items = list(invoice.line_items.select_related('product', 'warehouse').order_by('position', 'id'))
    show_totals = _inv_visible('total_amount')

    pages: list[list[str]] = []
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

    def _draw_page_header(is_continuation: bool = False):
        _draw_rect(42, 738, 511, 64, fill='0.96 0.97 0.99', stroke='0.86 0.89 0.94')
        _draw_text(56, 778, ws_name, font='F2', size=14, color='0.06 0.09 0.16')
        _draw_text(56, 760, 'COMMERCIAL INVOICE (GHS)', font='F1', size=9, color='0.35 0.42 0.52')
        _draw_text(380, 778, f'Invoice #: {inv_number}', font='F2', size=12, color='0.06 0.09 0.16')
        _draw_text(380, 760, f'Status: {inv_status}', font='F2', size=9, color='0.15 0.39 0.92')
        if is_continuation:
            _draw_text(56, 745, 'Continued from previous page', font='F1', size=8, color='0.45 0.50 0.58')

    def _draw_table_header(y_top: float) -> float:
        _draw_rect(42, y_top - 22, 511, 22, fill='0.94 0.96 0.98', stroke='0.84 0.87 0.91')
        _draw_text(50, y_top - 15, '#', font='F2', size=8.5, color='0.30 0.36 0.45')
        _draw_text(74, y_top - 15, 'Item / Description', font='F2', size=8.5, color='0.30 0.36 0.45')
        _draw_text(318, y_top - 15, 'Qty', font='F2', size=8.5, color='0.30 0.36 0.45')
        _draw_text(372, y_top - 15, 'Unit Price', font='F2', size=8.5, color='0.30 0.36 0.45')
        _draw_text(466, y_top - 15, 'Line Total', font='F2', size=8.5, color='0.30 0.36 0.45')
        return y_top - 22

    def _draw_footer(page_num: int):
        _draw_line(42, 56, 553, 56)
        _draw_text(
            42,
            40,
            'Commercial invoice generated by jojoCRM · All amounts in Ghana Cedis (GHS).',
            font='F1',
            size=8,
            color='0.45 0.50 0.58',
        )
        _draw_text(505, 40, f'Page {page_num}', font='F1', size=8, color='0.45 0.50 0.58')

    _draw_page_header(is_continuation=False)

    # Bill To + Dates box
    y = 716.0
    _draw_text(42, y, 'BILL TO', font='F2', size=8.5, color='0.35 0.42 0.52')
    _draw_text(360, y, 'INVOICE DATES', font='F2', size=8.5, color='0.35 0.42 0.52')
    y_left = y - 16
    for cl in customer_lines[:5]:
        _draw_text(42, y_left, cl, font='F1', size=9.5)
        y_left -= 13

    _draw_text(360, y - 16, f'Issue Date: {issue_str}', font='F1', size=9.5)
    _draw_text(360, y - 30, f'Due Date:   {due_str}', font='F1', size=9.5)
    if show_totals:
        _draw_text(
            360,
            y - 44,
            f'Balance Due: {_format_ghs(invoice.balance_due)}',
            font='F2',
            size=9.5,
            color='0.06 0.09 0.16',
        )

    y_table = min(y_left, y - 58) - 10
    y_cursor = _draw_table_header(y_table)
    page_num = 1

    if line_items:
        for idx, item in enumerate(line_items, start=1):
            label = (
                item.product_name
                or (item.product.name if item.product_id and item.product else '')
                or item.description
                or f'Line item #{idx}'
            )
            if not _line_visible('product') and item.description:
                label = item.description
            elif not _line_visible('product'):
                label = f'Line item #{idx}'

            sku_part = f' [{item.product_sku}]' if item.product_sku and _line_visible('product') else ''
            wh_label = (
                item.warehouse.name
                if getattr(item, 'warehouse_id', None) and getattr(item, 'warehouse', None)
                else (item.warehouse_name or '')
            )
            wh_part = f'Warehouse: {wh_label}' if wh_label and _line_visible('warehouse') else ''
            desc_extra = (
                item.description
                if item.description and item.description != label and _line_visible('description')
                else ''
            )
            wrapped_title = _wrap_text(f'{label}{sku_part}', 42) or [f'Line {idx}']
            wrapped_extra = _wrap_text(
                ' | '.join(part for part in (wh_part, desc_extra) if part),
                42,
            )
            row_lines = wrapped_title + wrapped_extra
            row_height = max(22, 10 + (len(row_lines) * 12))

            if y_cursor - row_height < 145:
                _draw_footer(page_num)
                pages.append(cmds)
                cmds = []
                page_num += 1
                _draw_page_header(is_continuation=True)
                y_cursor = _draw_table_header(716.0)

            row_top = y_cursor
            _draw_text(50, row_top - 14, str(idx), font='F1', size=9)
            text_y = row_top - 14
            for line_idx, text_line in enumerate(row_lines):
                _draw_text(
                    74,
                    text_y,
                    text_line,
                    font='F2' if line_idx == 0 else 'F1',
                    size=9 if line_idx == 0 else 8,
                    color='0.09 0.13 0.21' if line_idx == 0 else '0.38 0.44 0.53',
                )
                text_y -= 12

            qty_text = f'{item.quantity:g}' if _line_visible('quantity') else '-'
            unit_text = _format_ghs(item.unit_price) if (_line_visible('unit_price') and show_totals) else '-'
            total_text = _format_ghs(item.line_total) if (_line_visible('line_total') and show_totals) else '-'

            _draw_text(318, row_top - 14, qty_text, font='F1', size=9)
            _draw_text(372, row_top - 14, unit_text, font='F1', size=9)
            _draw_text(466, row_top - 14, total_text, font='F2', size=9)

            y_cursor -= row_height
            _draw_line(42, y_cursor, 553, y_cursor, color='0.90 0.92 0.95', width=0.5)
    else:
        _draw_text(56, y_cursor - 18, 'Direct commercial invoice total (no itemized lines)', font='F1', size=9, color='0.38 0.44 0.53')
        y_cursor -= 30
        _draw_line(42, y_cursor, 553, y_cursor, color='0.90 0.92 0.95', width=0.5)

    # Totals & Notes block
    if y_cursor < 165:
        _draw_footer(page_num)
        pages.append(cmds)
        cmds = []
        page_num += 1
        _draw_page_header(is_continuation=True)
        y_cursor = 710.0

    y_summary = y_cursor - 18
    if show_totals:
        _draw_rect(342, y_summary - 74, 211, 82, fill='0.97 0.98 0.99', stroke='0.86 0.89 0.94')
        _draw_text(354, y_summary - 10, 'Subtotal:', font='F1', size=9, color='0.35 0.42 0.52')
        _draw_text(458, y_summary - 10, _format_ghs(invoice.subtotal), font='F1', size=9)
        _draw_text(354, y_summary - 26, 'Invoice Total:', font='F2', size=10, color='0.06 0.09 0.16')
        _draw_text(458, y_summary - 26, _format_ghs(invoice.total_amount), font='F2', size=10)
        _draw_text(354, y_summary - 44, 'Amount Paid:', font='F1', size=9, color='0.06 0.52 0.35')
        _draw_text(458, y_summary - 44, _format_ghs(invoice.amount_paid), font='F1', size=9, color='0.06 0.52 0.35')
        _draw_line(354, y_summary - 53, 542, y_summary - 53)
        _draw_text(354, y_summary - 66, 'Balance Due:', font='F2', size=10, color='0.06 0.09 0.16')
        _draw_text(458, y_summary - 66, _format_ghs(invoice.balance_due), font='F2', size=10)

    if _inv_visible('notes') and invoice.notes:
        _draw_text(42, y_summary - 10, 'NOTES', font='F2', size=8.5, color='0.35 0.42 0.52')
        ny = y_summary - 24
        for note_line in _wrap_text(invoice.notes, 48)[:5]:
            _draw_text(42, ny, note_line, font='F1', size=8.5, color='0.30 0.36 0.45')
            ny -= 12

    _draw_footer(page_num)
    pages.append(cmds)

    streams = ['\n'.join(page_cmds) for page_cmds in pages]
    return _build_pdf_document(streams)
