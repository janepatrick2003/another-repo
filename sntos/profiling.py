"""
Project Risk Assessment Agent — deterministic building blocks
--------------------------------------------------------------
Everything in this module is pure (bytes / text in, data out): no Azure, no
database and no LLM. The same Project Profiling workbook therefore always yields
the same Project Profiling document analysis result, independent of chat history,
search-index format or model behaviour. The LLM is only ever asked to do what
needs reasoning (identifying risks in a SOW); it is never the courier for table data.
"""

from __future__ import annotations

import difflib
import io
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional, Sequence

KB_FILE_PATH = Path(__file__).parent / "knowledge" / "Risk_Modelling.xlsx"

# The two analyses used to be called "Section A" (Project Profiling) and "Section B" (SOW); the user is never told
# those names — the chat says "Project Profiling document analysis result" / "SOW document analysis result".
SECTION_A_TITLE = "Project Profiling Result"
SECTION_B_TITLE = "sow risks analysis result"
SECTION_A_HEADERS = ("Matched Category", "Matched Sub-category", "Risk Description", "Impact Category")
# The table the model writes for the SOW risks it identifies.
SECTION_B_HEADERS = ("Risk Category", "Risk Description", "Impact", "SOW Clause / Evidence")

# What the user gets for a request: one results table in the chat (Project Profiling risks first, then SOW risks) and
# one Smart Base file — the Risk register template with every risk's category (column D) and description (column E).
RESULT_HEADERS = ("Risk Category", "Risk Description", "SOW Clause / Evidence", "Source")
SOURCE_PROFILING = "Project Profiling"
SOURCE_SOW = "SOW"
SMART_BASE_TITLE = "Download link in Smart Base Format"
SMART_BASE_FILENAME = "Download link in Smart Base Format.xls"

ROLE_PROFILING = "profiling"
ROLE_SOW = "sow"
ROLE_OTHER = "other"

# Sheets the Project Profiling workbook must contain. Matching is tolerant of
# numbering ("1. Scope Complexity") and letter case.
PROFILING_SHEET_KEYS = ("scope complexity", "execution complexity")

# Profiling workbook layout: Column C = Parameter Name, Column D = Parameter Value.
_NAME_COL = 2
_VALUE_COL = 3

# The parameter tables are a few dozen rows in the first few columns. Reading only that corner keeps a workbook whose
# formatting reaches row 1,048,576 from making openpyxl build a million empty rows inside a request.
_MAX_SCAN_ROWS = 2_000
_MAX_SCAN_COLS = 12

_SPREADSHEET_EXTS = frozenset({".xlsx", ".xlsm", ".xls"})
_PLACEHOLDER_TEXT = frozenset({"", "n/a", "na", "none", "null", "-", "--", "notprovided", "notavailable"})  # normalize_key form
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)
_OLE_MAGIC = b"\xd0\xcf\x11\xe0"  # legacy .xls container


# ── File classification ────────────────────────────────────────────────────────

def is_profiling_filename(filename: str) -> bool:
    f = (filename or "").lower()
    return "profiling" in f or ("project" in f and "profile" in f) or "complexity" in f


def is_sow_filename(filename: str) -> bool:
    f = (filename or "").lower()
    return "sow" in f or "statement" in f or "scope of work" in f


def classify_filename(filename: str) -> str:
    """'profiling' | 'sow' | 'other' — the only two roles the agent analyses."""
    ext = Path(filename or "").suffix.lower()
    if is_profiling_filename(filename) and ext in _SPREADSHEET_EXTS:
        return ROLE_PROFILING
    if is_sow_filename(filename):
        return ROLE_SOW
    return ROLE_OTHER


# ── Normalisation ──────────────────────────────────────────────────────────────

def normalize_key(text: object) -> str:
    """
    Case- and whitespace-insensitive comparison key.

    Punctuation is deliberately kept: '<' vs '>' or '<=' change the meaning of
    the Risk Modelling conditions, so only spacing/case differences are ignored.
    """
    if text is None:
        return ""
    return re.sub(r"\s+", "", str(text).translate(_ZERO_WIDTH)).casefold()


# Symbols that change what a Risk Modelling condition means; every other punctuation mark is decoration.
_CONDITION_SYMBOLS = str.maketrans({"≥": ">=", "≤": "<=", "&": " and "})
_NOT_PART_OF_A_CONDITION = re.compile(r"[^a-z0-9<>=%*+]")
_CONDITION_WORD = re.compile(r"[a-z0-9<>=%*+]+")


def condition_key(text: object) -> str:
    """
    Comparison key for one Risk Modelling condition ("Multiple Vendors", "< 50 % of the Scope is clear", "24*7", ...).

    Words, numbers and the symbols < > = % * + count; case, spacing and all other punctuation do not. A trailing
    comma, a different dash or "SOPs/KEDB" vs "SOPs / KEDB" therefore can never make a risk disappear, yet there is no
    fuzzy or substring matching: "No Clarity in Scope" and "No Clarity in Scope / Requirements" stay different
    conditions, and so do "<50%" and ">50%".
    """
    if text is None:
        return ""
    return _NOT_PART_OF_A_CONDITION.sub("", str(text).translate(_ZERO_WIDTH).translate(_CONDITION_SYMBOLS).casefold())


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).replace("\xa0", " ").strip()


# ── Project Profiling workbook ─────────────────────────────────────────────────

class ProfilingWorkbookError(ValueError):
    """The uploaded file could not be read as a Project Profiling workbook."""


@dataclass(frozen=True)
class ProfilingParameter:
    sheet: str
    name: str
    value: str
    row: int


@dataclass(frozen=True)
class ProfilingWorkbook:
    filename: str
    sheets: tuple[str, ...]
    missing_sheets: tuple[str, ...]
    parameters: tuple[ProfilingParameter, ...]

    @property
    def values(self) -> list[str]:
        return [p.value for p in self.parameters]


def _load_grids(file_bytes: bytes, filename: str) -> list[tuple[str, list[list[str]]]]:
    """Every sheet as (name, rows-of-text). The container type is sniffed, not trusted from the extension."""
    try:
        if file_bytes[:4] == _OLE_MAGIC or (
            Path(filename or "").suffix.lower() == ".xls" and file_bytes[:2] != b"PK"
        ):
            import xlrd

            book = xlrd.open_workbook(file_contents=file_bytes)
            return [
                (
                    sheet.name,
                    [
                        [_cell_text(v) for v in sheet.row_values(r, 0, _MAX_SCAN_COLS)]
                        for r in range(min(sheet.nrows, _MAX_SCAN_ROWS))
                    ],
                )
                for sheet in book.sheets()
            ]

        from openpyxl import load_workbook

        book = load_workbook(io.BytesIO(file_bytes), data_only=True)
        try:
            return [
                (
                    ws.title,
                    [
                        [_cell_text(v) for v in row]
                        for row in ws.iter_rows(
                            min_row=1,
                            max_row=min(ws.max_row or 1, _MAX_SCAN_ROWS),
                            max_col=min(ws.max_column or 1, _MAX_SCAN_COLS),
                            values_only=True,
                        )
                    ],
                )
                for ws in book.worksheets
            ]
        finally:
            book.close()
    except Exception as exc:  # corrupt / encrypted / not a workbook
        raise ProfilingWorkbookError(f"cannot open '{filename}' as an Excel workbook: {exc}") from exc


def _sheet_key(name: str) -> str:
    key = re.sub(r"^\s*\d+\s*[.)\-:]?\s*", "", name or "")
    return re.sub(r"\s+", " ", key).strip().casefold()


def _at(row: Sequence[str], idx: int) -> str:
    return row[idx].strip() if idx < len(row) else ""


def _is_header_row(name: str, value: str) -> bool:
    return normalize_key(name) in {"parameter", "parametername", "parameters"} or normalize_key(value) in {
        "parametervalue",
        "value",
        "values",
    }


def _collect_parameters(
    sheet: str, grid: Sequence[Sequence[str]], name_idx: Optional[int], value_idx: Optional[int]
) -> list[ProfilingParameter]:
    """Parameter rows of one sheet. Indices None → use the first two non-empty cells of each row."""
    found: list[ProfilingParameter] = []
    for row_no, row in enumerate(grid, start=1):
        if name_idx is None or value_idx is None:
            cells = [c.strip() for c in row if c and c.strip()]
            if len(cells) < 2:
                continue
            name, value = cells[0], cells[1]
        else:
            name, value = _at(row, name_idx), _at(row, value_idx)
        if not name or not value:
            continue
        if name.casefold().startswith("remarks"):
            continue  # remarks are supporting text, never parameters
        if _is_header_row(name, value):
            continue
        found.append(ProfilingParameter(sheet=sheet, name=name, value=value, row=row_no))
    return found


def read_profiling_workbook(file_bytes: bytes, filename: str = "") -> ProfilingWorkbook:
    """
    Read Column D (Parameter Value) of every non-'Remarks' row of the
    'Scope Complexity' and 'Execution Complexity' sheets.
    """
    grids = _load_grids(file_bytes, filename)
    selected = [(n, g) for n, g in grids if any(k in _sheet_key(n) for k in PROFILING_SHEET_KEYS)]
    if not selected:
        raise ProfilingWorkbookError(
            "the workbook has neither a 'Scope Complexity' nor an 'Execution Complexity' sheet "
            f"(sheets found: {[n for n, _ in grids] or 'none'})"
        )

    present = {k for k in PROFILING_SHEET_KEYS if any(k in _sheet_key(n) for n, _ in selected)}
    missing = tuple(k.title() for k in PROFILING_SHEET_KEYS if k not in present)

    parameters: list[ProfilingParameter] = []
    for name, grid in selected:
        rows = _collect_parameters(name, grid, _NAME_COL, _VALUE_COL) or _collect_parameters(name, grid, None, None)
        parameters.extend(rows)

    return ProfilingWorkbook(
        filename=filename,
        sheets=tuple(n for n, _ in selected),
        missing_sheets=missing,
        parameters=tuple(parameters),
    )


# ── Risk Modelling knowledge base ──────────────────────────────────────────────

@dataclass(frozen=True)
class RiskRule:
    row: int  # Excel row in Risk_Modelling.xlsx
    category: str
    sub_category: str
    description: str
    impact: str


@lru_cache(maxsize=2)
def _read_kb(path: str, mtime_ns: int) -> tuple[RiskRule, ...]:  # noqa: ARG001 - mtime_ns busts the cache
    import pandas as pd

    frame = pd.read_excel(path, dtype=str).fillna("")
    rules: list[RiskRule] = []
    for position, (_, row) in enumerate(frame.iterrows()):
        category, sub, description, impact = (str(row.iloc[i]).strip() for i in (1, 2, 3, 4))
        if category and sub:
            rules.append(RiskRule(position + 2, category, sub, description, impact))  # +2: header row + 1-based Excel rows
    return tuple(rules)


def load_risk_knowledge_base(path: Optional[Path] = None) -> tuple[RiskRule, ...]:
    kb_path = Path(path) if path else KB_FILE_PATH
    return _read_kb(str(kb_path), kb_path.stat().st_mtime_ns)


def match_risks(values: Iterable[str], rules: Optional[Sequence[RiskRule]] = None) -> list[RiskRule]:
    """
    Strict pairwise match, order-insensitive: a rule applies only when BOTH its
    Category and its Sub-category equal (see condition_key) a value that really
    exists in the Project Profiling workbook. No fuzzy matching — fuzzy matching
    is what made results explode (160 of 179 rows) or vanish between runs.
    """
    keys = {k for k in (condition_key(v) for v in values) if k}
    if not keys:
        return []
    kb = rules if rules is not None else load_risk_knowledge_base()
    return [r for r in kb if condition_key(r.category) in keys and condition_key(r.sub_category) in keys]


def known_conditions(rules: Optional[Sequence[RiskRule]] = None) -> dict[str, str]:
    """condition_key → text of every Category / Sub-category used by Risk_Modelling.xlsx."""
    kb = rules if rules is not None else load_risk_knowledge_base()
    conditions: dict[str, str] = {}
    for rule in kb:
        for text in (rule.category, rule.sub_category):
            conditions.setdefault(condition_key(text), text)
    return conditions


def _condition_words(text: object) -> list[str]:
    return _CONDITION_WORD.findall(str(text or "").translate(_ZERO_WIDTH).translate(_CONDITION_SYMBOLS).casefold())


def _is_misspelling(a: str, b: str) -> bool:
    """Two different words that are one word with a slip: 'wihout'/'without', 'governence'/'governance'."""
    return (
        a != b
        and min(len(a), len(b)) >= 5   # short words differ by meaning (more/less), not by spelling
        and abs(len(a) - len(b)) <= 1  # with/without and available/unavailable are different words
        and difflib.SequenceMatcher(None, a, b).ratio() >= 0.8
    )


def near_miss_conditions(values: Iterable[str], rules: Optional[Sequence[RiskRule]] = None) -> list[tuple[str, str]]:
    """
    (workbook value, Risk Modelling condition) pairs that are the same sentence except for a misspelt word.

    They are NOT matches — matching stays exact, so a result never depends on guesswork — but a spelling difference
    between the template and Risk_Modelling.xlsx would otherwise silently cost a risk, so the caller logs these.
    """
    conditions = known_conditions(rules)
    words_of = {key: _condition_words(text) for key, text in conditions.items()}
    reported: list[tuple[str, str]] = []
    seen: set[str] = set()
    for value in values:
        key = condition_key(value)
        if len(key) < 12 or key in conditions or key in seen:  # short codes ("NN", "24*7") are never misspellings
            continue
        seen.add(key)
        words = _condition_words(value)
        for other_key, other_words in words_of.items():
            if len(other_words) != len(words):
                continue
            slips = [(a, b) for a, b in zip(words, other_words) if a != b]
            if slips and len(slips) <= 2 and all(_is_misspelling(a, b) for a, b in slips):
                reported.append((str(value).strip(), conditions[other_key]))
                break
    return reported


@dataclass(frozen=True)
class ProfileAnalysis:
    risks: tuple[RiskRule, ...]
    distinct_values: int                       # different values found in the workbook
    condition_values: int                      # ... of which are a Category / Sub-category of some Risk Modelling row
    near_misses: tuple[tuple[str, str], ...]   # see near_miss_conditions — diagnostic only


def analyse_profile(values: Sequence[str], rules: Optional[Sequence[RiskRule]] = None) -> ProfileAnalysis:
    """The whole deterministic Project Profiling analysis in one call (pure; the caller runs it off the event loop)."""
    kb = rules if rules is not None else load_risk_knowledge_base()
    keys = {k for k in (condition_key(v) for v in values) if k}
    try:
        near = tuple(near_miss_conditions(values, kb))
    except Exception:  # a diagnostic must never cost the user their report
        near = ()
    return ProfileAnalysis(
        risks=tuple(match_risks(values, kb)),
        distinct_values=len(keys),
        condition_values=len(keys & known_conditions(kb).keys()),
        near_misses=near,
    )


# ── Markdown tables ────────────────────────────────────────────────────────────

_SEPARATOR_ROW = re.compile(r"[\s|:\-]+")


def _md_cell(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "").replace("|", "/")).strip()


def render_markdown_table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    lines = [
        "| " + " | ".join(_md_cell(h) for h in headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines.extend("| " + " | ".join(_md_cell(c) for c in row) + " |" for row in rows)
    return "\n".join(lines)


def render_section_a_markdown(rules: Sequence[RiskRule]) -> str:
    return render_markdown_table(
        SECTION_A_HEADERS, [(r.category, r.sub_category, r.description, r.impact) for r in rules]
    )


def parse_markdown_table(text: str) -> tuple[list[str], list[list[str]]]:
    """First markdown table found in `text` → (headers, rows); ([], []) when there is none."""
    block: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("|") and line.count("|") >= 2:
            block.append(line)
        elif block:
            break
    if len(block) < 2:
        return [], []

    def split(line: str) -> list[str]:
        return [c.strip() for c in line.strip().strip("|").split("|")]

    headers = split(block[0])
    body = [ln for ln in block[1:] if not _SEPARATOR_ROW.fullmatch(ln)]
    rows = [(split(ln) + [""] * len(headers))[: max(len(headers), 1)] for ln in body]
    return headers, rows


# ── SOW document analysis result: validation of the risk table the model writes ──

class SowTableError(ValueError):
    """The SOW risk table supplied by the model is unusable (never turned into a file)."""


@dataclass(frozen=True)
class SowRisk:
    category: str
    description: str
    impact: str = ""
    evidence: str = ""


_SERIAL_HEADERS = frozenset({"sno", "s.no", "no", "no.", "#", "sr", "srno", "sl.no", "slno", "id"})


def _map_sow_columns(headers: Sequence[str]) -> dict[str, Optional[int]]:
    keys = [normalize_key(h) for h in headers]

    def find(*needles: str, exclude: Sequence[str] = ()) -> Optional[int]:
        for i, key in enumerate(keys):
            if any(n in key for n in needles) and not any(x in key for x in exclude):
                return i
        return None

    mapping = {
        "description": find("description"),
        "impact": find("impact", "consequence"),
        "evidence": find("clause", "evidence", "reference", "section"),
        "category": find("category", "type", exclude=("description",)),
    }
    if mapping["description"] is not None and mapping["category"] is not None:
        return mapping

    # Header names not recognised → positional (optionally after a serial-number column).
    if len(headers) < 2:
        raise SowTableError(f"the SOW risk table needs the columns {' | '.join(SECTION_B_HEADERS)}")
    offset = 1 if keys and keys[0] in _SERIAL_HEADERS and len(headers) >= 3 else 0
    return {
        "category": offset,
        "description": offset + 1,
        "impact": offset + 2 if len(headers) > offset + 2 else None,
        "evidence": offset + 3 if len(headers) > offset + 3 else None,
    }


def parse_sow_risks(markdown: str) -> list[SowRisk]:
    """Rows of a SOW risk table (missing optional columns become ""); raises SowTableError when unusable."""
    headers, rows = parse_markdown_table(markdown)
    if not headers:
        raise SowTableError("no markdown table was found in the supplied content")

    cols = _map_sow_columns(headers)

    def pick(row: Sequence[str], key: str) -> str:
        idx = cols.get(key)
        return _md_cell(row[idx]) if idx is not None and idx < len(row) else ""

    risks: list[SowRisk] = []
    for row in rows:
        description = pick(row, "description")
        if normalize_key(description) in _PLACEHOLDER_TEXT:
            continue
        risks.append(SowRisk(category=pick(row, "category"), description=description,
                             impact=pick(row, "impact"), evidence=pick(row, "evidence")))
    if not risks:
        raise SowTableError("the table has no data rows with a risk description")
    return risks


def render_section_b_markdown(risks: Sequence[SowRisk]) -> str:
    return render_markdown_table(SECTION_B_HEADERS, [(r.category, r.description, r.impact, r.evidence) for r in risks])


# ── The results table and the Smart Base file ─────────────────────────────────

_RESULT_LEAD = re.compile(r"^(?:and\s+)?(?:this|which|it)?\s*(?:will|would|could|may)?\s*(?:result|results|resulting)\s+in\s+",
                          re.IGNORECASE)


def sow_description(description: str, impact: str) -> str:
    """'<description>. This will result in <impact>.' — the Risk Description of a SOW risk."""
    text = _md_cell(description).rstrip(" .;:")
    effect = _RESULT_LEAD.sub("", _md_cell(impact)).strip().rstrip(" .;:")
    if not effect:
        return f"{text}."
    if effect[0].isupper() and (len(effect) == 1 or effect[1].islower()):  # "Delays" → "delays"; "SLA …" stays
        effect = effect[0].lower() + effect[1:]
    return f"{text}. This will result in {effect}."


@dataclass(frozen=True)
class ResultRow:
    category: str            # Risk Category shown in the results table
    description: str         # Risk Description
    evidence: str            # SOW Clause / Evidence ("" for Project Profiling risks)
    source: str              # SOURCE_PROFILING | SOURCE_SOW
    register_category: str   # column D of the Smart Base file (a value of the template's Category list)


def render_results_table(rows: Sequence[ResultRow]) -> str:
    return render_markdown_table(RESULT_HEADERS, [(r.category, r.description, r.evidence, r.source) for r in rows])


def render_register_markdown(rows: Sequence[ResultRow]) -> str:
    """Category | Description of every risk — the content of the Smart Base file."""
    return render_markdown_table(("Risk Category", "Risk Description"), [(r.register_category, r.description) for r in rows])
