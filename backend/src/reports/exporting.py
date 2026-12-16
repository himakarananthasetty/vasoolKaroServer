"""Minimal dependency-free CSV, XLSX and PDF writers for report exports."""

from __future__ import annotations

import csv
import io
import zipfile
from xml.sax.saxutils import escape

REPORT_COLUMNS: dict[str, list[str]] = {
    "overview": ["metric", "value"],
    "receipts": [
        "id",
        "customer_name",
        "retailer_name",
        "offer_title",
        "amount_cents",
        "cashback_cents",
        "status",
        "store_name",
        "submitted_at",
        "reviewed_at",
    ],
    "cashback": [
        "id",
        "type",
        "recipient_type",
        "recipient_name",
        "amount_cents",
        "balance_cents",
        "reason",
        "performed_by",
        "store_name",
        "created_at",
    ],
    "retailers": [
        "retailer_id",
        "retailer_name",
        "location",
        "active_offers",
        "receipts_count",
        "approval_rate",
        "cashback_issued_cents",
        "payouts_total_cents",
    ],
    "offers": [
        "offer_id",
        "offer_title",
        "retailer_name",
        "status",
        "claims",
        "claims_approved",
        "cashback_issued_cents",
        "budget_cents",
        "budget_utilization",
        "starts_at",
        "ends_at",
    ],
    "payouts": [
        "id",
        "customer_name",
        "method",
        "amount_cents",
        "status",
        "reference",
        "store_name",
        "requested_at",
        "completed_at",
    ],
}


def _csv_bytes(rows: list[dict], columns: list[str]) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore", lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: "" if row.get(key) is None else row.get(key) for key in columns})
    return buffer.getvalue().encode("utf-8")


def _column_letter(index: int) -> str:
    letters = ""
    current = index + 1
    while current:
        current, remainder = divmod(current - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _xlsx_cell(row_index: int, col_index: int, value: object) -> str:
    ref = f"{_column_letter(col_index)}{row_index}"
    if isinstance(value, bool):
        return f'<c r="{ref}" t="inlineStr"><is><t>{"true" if value else "false"}</t></is></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{ref}"><v>{value}</v></c>'
    text = "" if value is None else str(value)
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


def _xlsx_bytes(rows: list[dict], columns: list[str]) -> bytes:
    sheet_rows: list[str] = []
    header_cells = "".join(_xlsx_cell(1, index, column) for index, column in enumerate(columns))
    sheet_rows.append(f'<row r="1">{header_cells}</row>')
    for row_number, row in enumerate(rows, start=2):
        cells = "".join(_xlsx_cell(row_number, index, row.get(column)) for index, column in enumerate(columns))
        sheet_rows.append(f'<row r="{row_number}">{cells}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows)}</sheetData></worksheet>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Report" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buffer.getvalue()


def _pdf_escape(text: str) -> str:
    safe = text.encode("latin-1", errors="replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_bytes(rows: list[dict], columns: list[str]) -> bytes:
    lines = [" | ".join(columns)]
    for row in rows:
        lines.append(" | ".join("" if row.get(column) is None else str(row.get(column)) for column in columns))

    max_chars = 130
    wrapped: list[str] = []
    for line in lines:
        while len(line) > max_chars:
            wrapped.append(line[:max_chars])
            line = line[max_chars:]
        wrapped.append(line)

    lines_per_page = 62
    pages = [wrapped[i : i + lines_per_page] for i in range(0, max(1, len(wrapped)), lines_per_page)] or [[]]

    objects: dict[int, bytes] = {}
    page_ids: list[int] = []
    font_id = 3
    next_id = 4
    for page_lines in pages:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        page_ids.append(page_id)
        commands = ["BT", "/F1 8 Tf", "36 756 Td", "11 TL"]
        for line in page_lines:
            commands.append(f"({_pdf_escape(line)}) Tj")
            commands.append("T*")
        commands.append("ET")
        stream = "\n".join(commands).encode("latin-1", errors="replace")
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode("latin-1")
        objects[content_id] = f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1") + stream + b"\nendstream"
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")
    objects[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    max_id = max(objects)
    for object_id in range(1, max_id + 1):
        offsets[object_id] = len(out)
        out.extend(f"{object_id} 0 obj\n".encode("latin-1"))
        out.extend(objects[object_id])
        out.extend(b"\nendobj\n")
    xref_offset = len(out)
    out.extend(f"xref\n0 {max_id + 1}\n".encode("latin-1"))
    out.extend(b"0000000000 65535 f \n")
    for object_id in range(1, max_id + 1):
        out.extend(f"{offsets[object_id]:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("latin-1"))
    return bytes(out)


def render_export(rows: list[dict], columns: list[str], fmt: str) -> tuple[bytes, str]:
    if fmt == "csv":
        return _csv_bytes(rows, columns), "text/csv; charset=utf-8"
    if fmt == "xlsx":
        return (
            _xlsx_bytes(rows, columns),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    return _pdf_bytes(rows, columns), "application/pdf"
