"""
Excel 97-2003 (.xls) report writer.

Chat agents hand us markdown tables; we emit a genuine BIFF8 workbook (xlwt) so
the download really is an .xls. An .xlsx renamed to .xls makes Excel warn that
"the file format and extension don't match". Only when xlwt is unavailable do we
fall back to .xlsx bytes under the .xls name (with a warning in the log).

Kept separate from doc_generator.py on purpose: that module also carries the
Pareto/defect-analysis workbook logic, and the risk reports must not depend on it.
"""

from __future__ import annotations

import io
import math
import re
from typing import Callable, Iterable, Optional, Sequence

from backend.common.logger import logger

XLS_MIME = "application/vnd.ms-excel"

_MAX_SHEET_NAME = 31
_MIN_COL_CHARS = 12
_MAX_COL_CHARS = 60
_MAX_CELL_CHARS = 32_000          # BIFF8 hard limit is 32,767
_LINE_TWIPS = 255                 # one 11pt text line
_MAX_ROW_TWIPS = 8_190            # Excel's 409.5pt row limit
_HEADER_RGB = (0x1F, 0x4E, 0x79)
_HEADER_COLOUR_NAME = "risk_report_header_blue"
_HEADER_COLOUR_INDEX = 0x21

_INVALID_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_SEPARATOR_ROW = re.compile(r"[\s|:\-]+")

Sheet = tuple[str, list[list[str]]]  # (sheet name, rows — first row is the header)


def _split_row(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _sheet_name(raw: str, used: set[str]) -> str:
    base = _INVALID_SHEET_CHARS.sub(" ", raw or "").strip().strip("'")[:_MAX_SHEET_NAME] or "Sheet"
    name, n = base, 2
    while name.casefold() in used:
        suffix = f" ({n})"
        name, n = base[: _MAX_SHEET_NAME - len(suffix)] + suffix, n + 1
    used.add(name.casefold())
    return name


def _extract_sheets(content: str, title: str) -> list[Sheet]:
    """One sheet per markdown table; a heading right above a table names its sheet."""
    sheets: list[Sheet] = []
    used: set[str] = set()
    heading = ""
    block: list[str] = []

    def flush() -> None:
        nonlocal block, heading
        if len(block) >= 2:
            rows = [_split_row(block[0])]
            width = len(rows[0])
            rows += [(_split_row(ln) + [""] * width)[:width] for ln in block[1:] if not _SEPARATOR_ROW.fullmatch(ln)]
            sheets.append((_sheet_name(heading or title, used), rows))
            heading = ""
        block = []

    for raw in (content or "").splitlines():
        line = raw.strip()
        if line.startswith("|") and line.count("|") >= 2:
            block.append(line)
            continue
        flush()
        match = re.match(r"^#{1,6}\s+(.*\S)\s*$", line)
        if match:
            heading = match.group(1)
    flush()

    if not sheets:  # no table at all → keep the text, one line per row
        lines = [[ln.strip()] for ln in (content or "").splitlines() if ln.strip()]
        sheets.append((_sheet_name(title, used), lines or [[""]]))
    return sheets


def _column_widths(rows: Sequence[Sequence[str]]) -> list[int]:
    width = max((len(r) for r in rows), default=1)
    chars = [_MIN_COL_CHARS] * width
    for row in rows:
        for i, cell in enumerate(row):
            longest_line = max((len(part) for part in str(cell).splitlines()), default=0)
            chars[i] = max(chars[i], min(longest_line + 2, _MAX_COL_CHARS))
    return chars


def _row_twips(row: Sequence[str], widths: Sequence[int]) -> int:
    lines = 1
    for i, cell in enumerate(row):
        per_line = max(widths[i] - 2, 1)
        needed = sum(max(1, math.ceil(len(part) / per_line)) for part in (str(cell).splitlines() or [""]))
        lines = max(lines, needed)
    return min(lines * _LINE_TWIPS + 60, _MAX_ROW_TWIPS)


def _clip(text: object) -> str:
    s = str(text if text is not None else "")
    return s if len(s) <= _MAX_CELL_CHARS else s[: _MAX_CELL_CHARS - 1] + "…"


def _write_biff(sheets: Iterable[Sheet]) -> bytes:
    import xlwt

    if _HEADER_COLOUR_NAME not in xlwt.Style.colour_map:
        xlwt.add_palette_colour(_HEADER_COLOUR_NAME, _HEADER_COLOUR_INDEX)

    book = xlwt.Workbook(encoding="utf-8")
    book.set_colour_RGB(_HEADER_COLOUR_INDEX, *_HEADER_RGB)

    light = "left_colour gray25, right_colour gray25, top_colour gray25, bottom_colour gray25"
    header_style = xlwt.easyxf(
        "font: name Calibri, bold on, colour white, height 220;"
        f"pattern: pattern solid, fore_colour {_HEADER_COLOUR_NAME};"
        "alignment: horiz center, vert center, wrap on;"
        "borders: left thin, right thin, top thin, bottom thin"
    )
    cell_style = xlwt.easyxf(
        "font: name Calibri, height 220;"
        "alignment: horiz left, vert top, wrap on;"
        f"borders: left thin, right thin, top thin, bottom thin, {light}"
    )

    for name, rows in sheets:
        sheet = book.add_sheet(name)
        widths = _column_widths(rows)
        for col, chars in enumerate(widths):
            sheet.col(col).width = min(chars * 256, 65_535)
        for r, row in enumerate(rows):
            style = header_style if r == 0 and len(rows) > 1 else cell_style
            for c, value in enumerate(row):
                sheet.write(r, c, _clip(value), style)
            sheet.row(r).height_mismatch = True
            sheet.row(r).height = max(_row_twips(row, widths), 420 if r == 0 else 0)
        if len(rows) > 1:
            sheet.set_panes_frozen(True)
            sheet.set_horz_split_pos(1)
            sheet.set_remove_splits(True)

    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def _write_ooxml_fallback(sheets: Iterable[Sheet]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets:
        sheet = book.create_sheet(name)
        widths = _column_widths(rows)
        for r, row in enumerate(rows, start=1):
            for c, value in enumerate(row, start=1):
                cell = sheet.cell(row=r, column=c, value=_clip(value))
                cell.alignment = Alignment(wrap_text=True, vertical="top")
                if r == 1 and len(rows) > 1:
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", start_color="1F4E79", end_color="1F4E79")
        for c, chars in enumerate(widths, start=1):
            sheet.column_dimensions[sheet.cell(row=1, column=c).column_letter].width = chars
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


def generate_xls(content: str, title: str = "Report") -> bytes:
    sheets = _extract_sheets(content, title)
    try:
        return _write_biff(sheets)
    except ImportError:
        logger.warning("[XlsGenerator] xlwt is not installed — returning .xlsx bytes under an .xls name")
        return _write_ooxml_fallback(sheets)


# Documents that must be built from a template workbook instead of a plain table workbook:
# title → (builder(content) -> .xls bytes, fixed download name or None).
# Registered by the agent that owns the template (e.g. the Project Risk Assessment agent's Risk register).
_TEMPLATE_BUILDERS: dict[str, tuple[Callable[[str], bytes], Optional[str]]] = {}


def _title_key(title: str) -> str:
    return " ".join((title or "").split()).casefold()


def register_xls_template(title: str, builder: Callable[[str], bytes], filename: Optional[str] = None) -> None:
    """Build every .xls document with this title with `builder(markdown content)`, optionally under a fixed name."""
    _TEMPLATE_BUILDERS[_title_key(title)] = (builder, filename)


def build_xls_document(content: str, title: str) -> tuple[bytes, str, str]:
    """(bytes, mime, filename) — same contract as doc_generator.build_document()."""
    safe_title = re.sub(r"[^\w\s\-]", "", title or "").strip()[:80] or "document"
    stem = re.sub(r"\s+", "_", safe_title)
    builder, fixed_name = _TEMPLATE_BUILDERS.get(_title_key(title), (None, None))
    data = builder(content) if builder else generate_xls(content, title)
    return data, XLS_MIME, fixed_name or f"{stem}.xls"
