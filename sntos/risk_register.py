"""
Project Risk Assessment Agent — the Smart Base file (Risk register)
-------------------------------------------------------------------
"Download link in Smart Base Format.xls" holds every risk of a request — Project Profiling and SOW — in the
organisation's Risk register template, knowledge/Risk.xls: a macro-enabled Excel 97-2003 workbook whose "Risk" sheet
has 22 columns (A–V), dropdown lists, hidden list sheets and VBA forms. One risk per row from row 2: column D
(Category) and column E (Description); every other cell is left for the user. The template itself is kept intact
(backend/infrastructure/document_generator/xls_template.py).

Column D only accepts the values of the template's own Category dropdown (the defined name "Category__", which points
at the hidden LOV_Risk sheet), so the allowed categories are read from the template rather than written down twice.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional, Sequence

from backend.ai.personas.quality.risk_assessment import profiling as rp
from backend.infrastructure.document_generator.xls_template import fill_string_cells

TEMPLATE_PATH = Path(__file__).parent / "knowledge" / "Risk.xls"
SHEET = "Risk"
CATEGORY_COLUMN = 3            # D
DESCRIPTION_COLUMN = 4         # E
FIRST_DATA_ROW = 1             # row 2 — row 1 holds the headers; row 2 carries the data-cell formatting
_CATEGORY_LIST_NAME = "category__"
_NO_CATEGORY = "--None--"
_LINE_TWIPS = 300              # one Calibri 11 line (the template's data rows are 15 pt high)
_MAX_ROW_TWIPS = 8_190         # Excel's 409.5 pt limit


class RiskRegisterError(ValueError):
    """The Risk register template is missing or not usable."""


@dataclass(frozen=True)
class _Template:
    data: bytes
    categories: tuple[str, ...]
    column_chars: dict[int, float]   # column → width in characters
    min_row_twips: int


@lru_cache(maxsize=2)
def _load(path: str, mtime_ns: int) -> _Template:  # noqa: ARG001 - mtime_ns refreshes the cache when the file changes
    import xlrd

    data = Path(path).read_bytes()
    book = xlrd.open_workbook(file_contents=data, formatting_info=True)
    names = book.name_map.get(_CATEGORY_LIST_NAME)
    if not names:
        raise RiskRegisterError(f"the template has no {_CATEGORY_LIST_NAME!r} list for column D")
    sheet, row_lo, row_hi, col_lo, col_hi = names[0].area2d(clipped=True)
    categories = tuple(
        dict.fromkeys(
            str(sheet.cell_value(r, c)).strip()
            for r in range(row_lo, row_hi)
            for c in range(col_lo, col_hi)
            if str(sheet.cell_value(r, c)).strip() and str(sheet.cell_value(r, c)).strip() != _NO_CATEGORY
        )
    )
    if not categories:
        raise RiskRegisterError("the template's Category list is empty")
    risk_sheet = book.sheet_by_name(SHEET)
    if risk_sheet.ncols < DESCRIPTION_COLUMN + 1:
        raise RiskRegisterError(f"the template's {SHEET!r} sheet has no column E")
    widths = {
        col: (risk_sheet.colinfo_map[col].width / 256 if col in risk_sheet.colinfo_map else 8.43)
        for col in (CATEGORY_COLUMN, DESCRIPTION_COLUMN)
    }
    row_info = risk_sheet.rowinfo_map.get(FIRST_DATA_ROW)
    return _Template(data, categories, widths, max(row_info.height if row_info else 0, _LINE_TWIPS))


def _template() -> _Template:
    if not TEMPLATE_PATH.is_file():
        raise RiskRegisterError(f"the Risk register template is missing: {TEMPLATE_PATH}")
    try:
        return _load(str(TEMPLATE_PATH), TEMPLATE_PATH.stat().st_mtime_ns)
    except RiskRegisterError:
        raise
    except Exception as exc:
        raise RiskRegisterError(f"the Risk register template cannot be read: {exc}") from exc


def categories() -> tuple[str, ...]:
    """The categories column D accepts, in the template's order (its "--None--" placeholder excluded)."""
    return _template().categories


def canonical_category(text: object) -> Optional[str]:
    """The template category `text` names (ignoring case, spacing and punctuation), or None when it names none."""
    key = rp.condition_key(text)
    if not key:
        return None
    return next((c for c in categories() if rp.condition_key(c) == key), None)


def combined_category(text: object) -> Optional[str]:
    """
    A combined value whose every part is a template category, written with the template's spelling — e.g.
    "First Time Experience/Customer / Vendor Dependencies" (two categories joined by "/"). None otherwise. Parts are
    found by trying every split at "/", since a category may itself contain "/" ("Contract / SOW related").
    """
    pieces = str(text or "").split("/")

    def split(start: int) -> Optional[list[str]]:
        if start == len(pieces):
            return []
        for end in range(len(pieces), start, -1):           # longest category first
            found = canonical_category("/".join(pieces[start:end]))
            if found:
                rest = split(end)
                if rest is not None:
                    return [found] + rest
        return None

    parts = split(0)
    return "/".join(parts) if parts and len(parts) > 1 else None


def register_category(text: object) -> str:
    """
    Column D value for a category from elsewhere (a Risk_Modelling.xlsx "Impact category"): the template category it
    names; a combined value made only of template categories is kept as it is; anything else becomes the template's
    own "--None--".
    """
    return canonical_category(text) or combined_category(text) or _NO_CATEGORY


def _lines(text: str, chars_per_line: float) -> int:
    per_line = max(int(chars_per_line), 1)
    return sum(max(1, math.ceil(len(part) / per_line)) for part in (text.splitlines() or [""]))


def build_risk_register(risks: Sequence[tuple[str, str]]) -> bytes:
    """
    The template with one risk per row from row 2: the category in column D, the description in column E.
    Every category must be one of categories(), a combination of them joined by "/" (Project Profiling only), or
    "--None--"; nothing else in the workbook changes.
    """
    template = _template()
    cells: dict[tuple[int, int], str] = {}
    heights: dict[int, int] = {}
    for i, (category, description) in enumerate(risks):
        canonical = (_NO_CATEGORY if str(category).strip() == _NO_CATEGORY
                     else canonical_category(category) or combined_category(category))
        if canonical is None:
            raise RiskRegisterError(f"{category!r} is not one of the template's categories")
        row = FIRST_DATA_ROW + i
        text = " ".join(str(description).split()) if "\n" not in str(description) else str(description).strip()
        cells[(row, CATEGORY_COLUMN)] = canonical
        cells[(row, DESCRIPTION_COLUMN)] = text
        lines = max(_lines(canonical, template.column_chars[CATEGORY_COLUMN]),
                    _lines(text, template.column_chars[DESCRIPTION_COLUMN]))
        heights[row] = min(max(lines * _LINE_TWIPS, template.min_row_twips), _MAX_ROW_TWIPS)
    return fill_string_cells(template.data, SHEET, cells, format_row=FIRST_DATA_ROW, row_heights=heights)


def build_risk_register_from_markdown(markdown: str) -> bytes:
    """Document-generator hook: a Category | Description table (profiling.render_register_markdown) → the register."""
    return build_risk_register([(risk.category, risk.description) for risk in rp.parse_sow_risks(markdown)])
