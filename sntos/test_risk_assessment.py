"""
Unit tests for the Project Risk Assessment agent.

Targets:
  - backend/ai/personas/quality/risk_assessment/profiling.py  (deterministic core)
  - backend/ai/personas/quality/risk_assessment/scope.py      (what a request analyses, REQUIRED ACTIONS wording)
  - backend/ai/personas/quality/risk_assessment/tools.py      (request-scoped tools)
  - backend/ai/personas/quality/risk_assessment/agent.py      (factory / prompt wiring)
  - backend/infrastructure/document_generator/xls_generator.py
  - QueryService.set_request_files

Every request stands alone: the files attached to a message are analysed every time the user asks, whatever an
earlier message did with them (TestEveryRequestStandsAlone).

No network: Azure Search, the database and blob storage are replaced by stubs.
"""
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import xlrd
from openpyxl import Workbook

from backend.ai.personas.quality.risk_assessment import profiling as rp
from backend.ai.personas.quality.risk_assessment import scope as sc

PROFILING_ID = str(uuid.uuid4())
SOW_ID = str(uuid.uuid4())
OTHER_ID = str(uuid.uuid4())
CONVERSATION_ID = str(uuid.uuid4())

# Column D values of the real "Project Profiling.xlsx" sample that was used to reproduce the bug.
SAMPLE_SCOPE = [
    ("Billing Type", "Fixed Price Projects"),
    ("Revenue Type", "EN"),
    ("Infosec", "None"),
    ("Contract Complexity", "None"),
    ("Customer SME", "SME required and identified"),
    ("KPI or SLA", "No KPI/SLA"),
    ("Agile Maturity of Customer", "Scrum master is not co-located with the team"),
    ("Co-Owned Development", "No vendor only Hexaware"),
    ("Deliverables or Milestones", "Billing is independent of Deliverable / Milestone signoff"),
    ("NFR Clarity", "None"),
]
SAMPLE_EXECUTION = [
    ("Org Technology Maturity", "Executed projects in this Technology for more than 2 years"),
    ("Org Domain Maturity", "Executed projects in this Domain for more than 2 years"),
    ("Platform", "API,Cloud,Content Management"),
    ("Project Value", "250 to 499K"),
    ("Architecture Solution", "Solution to be provided by Hexaware"),
    ("No.of Scrum teams", "Single Scrum team"),
    ("Scrum Ceremonies", "None"),
    ("Scrum Teams Collaboration Complexity", "Team spread across multiple locations"),
    ("Skilled resource availability in the Organization", ">=50% and <75% of the  resources are available in the Organization"),
    ("Visa readiness is not at par with delivery expectations", "N"),
]


def _workbook_bytes(scope=SAMPLE_SCOPE, execution=SAMPLE_EXECUTION, names=("Scope Complexity", "Execution Complexity"),
                    first_row=4, with_remarks=True) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in zip(names, (scope, execution), strict=False):
        ws = wb.create_sheet(title)
        r = first_row
        for name, value in rows:
            ws.cell(r, 3, name)
            ws.cell(r, 4, value)
            r += 1
            if with_remarks:
                ws.cell(r, 3, f"Remarks for {name}")
                ws.cell(r, 4, "Some remark text that must never be treated as a parameter")
                r += 1
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _xls_bytes(rows_by_sheet: dict[str, list[tuple[str, str]]]) -> bytes:
    import xlwt

    book = xlwt.Workbook()
    for title, rows in rows_by_sheet.items():
        ws = book.add_sheet(title)
        for i, (name, value) in enumerate(rows, start=3):
            ws.write(i, 2, name)
            ws.write(i, 3, value)
    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


# ─── File classification / normalisation ─────────────────────────────────────

class TestClassification:
    @pytest.mark.parametrize("name,role", [
        ("Project Profiling.xlsx", "profiling"),
        ("project_profiling_v2.XLS", "profiling"),
        ("Project Profile.xlsx", "profiling"),
        ("Sample SOW.pdf", "sow"),
        ("Statement of Work.docx", "sow"),
        ("notes.txt", "other"),
        ("Project Profiling.pdf", "other"),      # profiling must be a spreadsheet
        ("", "other"),
    ])
    def test_roles(self, name, role):
        assert rp.classify_filename(name) == role


class TestNormalizeKey:
    def test_ignores_case_and_all_whitespace(self):
        assert rp.normalize_key("< 50 % of the Scope is clear") == rp.normalize_key("<50% of the  scope IS clear")

    def test_nbsp_and_zero_width(self):
        assert rp.normalize_key("Ticketing tool\xa0 provided") == rp.normalize_key("ticketing tool provided\u200b")

    def test_keeps_operators(self):
        assert rp.normalize_key(">= 50%") != rp.normalize_key("> 50%")
        assert rp.normalize_key("< 50%") != rp.normalize_key("> 50%")

    def test_none_is_empty(self):
        assert rp.normalize_key(None) == ""


class TestConditionKey:
    """The comparison key that decides whether a workbook value IS a Risk Modelling condition."""

    def test_ignores_case_spacing_and_decorative_punctuation(self):
        same = rp.condition_key("SME required and yet to be identified")
        assert rp.condition_key("SME required and yet to be identified, ") == same          # trailing comma in two KB rows
        assert rp.condition_key("  sme  REQUIRED and yet to be identified.") == same
        assert rp.condition_key("SOPs  / KEDB / CMDB not available") == rp.condition_key("SOPs/KEDB/CMDB not available")

    def test_dash_variants_and_no_break_space(self):
        kb = "Ticketing tool provided\xa0 few configuration yet to be done"                # a no-break space where a dash was
        assert rp.condition_key(kb) == rp.condition_key("Ticketing tool provided – few configuration yet to be done")
        assert rp.condition_key(kb) == rp.condition_key("Ticketing tool provided - few configuration yet to be done")

    def test_ampersand_and_comparison_symbols(self):
        assert rp.condition_key("Scrum Master & team are from different locations") == \
            rp.condition_key("Scrum Master and team are from different locations")
        assert rp.condition_key("≥ 75% of the Applications are critical") == rp.condition_key(">= 75% of the Applications are critical")

    def test_symbols_that_change_the_meaning_are_kept(self):
        assert rp.condition_key("< 50% of the Applications are stable") != rp.condition_key("> 50% of the Applications are stable")
        assert rp.condition_key(">= 50%") != rp.condition_key("> 50%")
        assert rp.condition_key("24*7") != rp.condition_key("24*5")

    def test_different_conditions_stay_different(self):
        # no substring / fuzzy matching: one condition is a prefix of the other, or differs by one meaningful word
        assert rp.condition_key("No Clarity in Scope") != rp.condition_key("No Clarity in Scope / Requirements")
        assert rp.condition_key("Penalty with Earned back applicable") != rp.condition_key("Penalty without Earned back applicable")

    def test_none_and_punctuation_only_are_empty(self):
        assert rp.condition_key(None) == ""
        assert rp.condition_key(" ,.- ") == ""


# ─── Project Profiling workbook parsing ──────────────────────────────────────

class TestReadProfilingWorkbook:
    def test_reads_column_d_and_skips_remarks(self):
        wb = rp.read_profiling_workbook(_workbook_bytes(), "Project Profiling.xlsx")
        assert len(wb.parameters) == 20
        assert all(not p.name.lower().startswith("remarks") for p in wb.parameters)
        assert "Fixed Price Projects" in wb.values          # first row of the sheet must not be lost
        assert "Some remark text" not in " ".join(wb.values)
        assert wb.missing_sheets == ()

    def test_numbered_sheet_names(self):
        data = _workbook_bytes(names=("1. Scope Complexity", "2. Execution Complexity"))
        wb = rp.read_profiling_workbook(data, "p.xlsx")
        assert wb.sheets == ("1. Scope Complexity", "2. Execution Complexity")
        assert len(wb.parameters) == 20

    def test_legacy_xls_container(self):
        data = _xls_bytes({"Scope Complexity": SAMPLE_SCOPE[:3], "Execution Complexity": SAMPLE_EXECUTION[:2]})
        wb = rp.read_profiling_workbook(data, "Project Profiling.xls")
        assert [p.value for p in wb.parameters] == ["Fixed Price Projects", "EN", "None", "Executed projects in this Technology for more than 2 years",
                                                    "Executed projects in this Domain for more than 2 years"]

    def test_container_is_sniffed_not_trusted_from_extension(self):
        # an .xlsx renamed to .xls (what the old generator produced) must still be readable
        wb = rp.read_profiling_workbook(_workbook_bytes(), "Project Profiling.xls")
        assert len(wb.parameters) == 20

    def test_values_typed_as_numbers(self):
        data = _workbook_bytes(scope=[("Team Size", 12.0), ("Ratio", 0.5)], execution=[("X", "y")], with_remarks=False)
        wb = rp.read_profiling_workbook(data, "p.xlsx")
        assert wb.values[:2] == ["12", "0.5"]

    def test_falls_back_to_first_two_cells_when_columns_shifted(self):
        wb = Workbook()
        ws = wb.active
        ws.title = "Scope Complexity"
        ws.append(["Billing Type", "Fixed Price Projects"])           # columns A/B instead of C/D
        ws.append(["Remarks for Billing Type", "text"])
        buf = io.BytesIO()
        wb.save(buf)
        parsed = rp.read_profiling_workbook(buf.getvalue(), "p.xlsx")
        assert parsed.values == ["Fixed Price Projects"]
        assert parsed.missing_sheets == ("Execution Complexity",)

    def test_header_row_is_not_a_parameter(self):
        data = _workbook_bytes(scope=[("Parameter Name", "Parameter Value"), ("Billing Type", "Fixed")],
                               execution=[("A", "b")], with_remarks=False)
        assert "Parameter Value" not in rp.read_profiling_workbook(data, "p.xlsx").values

    def test_workbook_without_expected_sheets_is_rejected(self):
        wb = Workbook()
        wb.active.title = "Summary"
        buf = io.BytesIO()
        wb.save(buf)
        with pytest.raises(rp.ProfilingWorkbookError, match="Scope Complexity"):
            rp.read_profiling_workbook(buf.getvalue(), "p.xlsx")

    def test_garbage_bytes_are_rejected(self):
        with pytest.raises(rp.ProfilingWorkbookError):
            rp.read_profiling_workbook(b"not an excel file", "p.xlsx")

    def test_stray_cell_in_the_last_row_does_not_make_the_read_scan_a_million_rows(self):
        import time

        wb = Workbook()
        wb.remove(wb.active)
        for title in ("Scope Complexity", "Execution Complexity"):
            ws = wb.create_sheet(title)
            ws.cell(4, 3, "Billing Type")
            ws.cell(4, 4, "Fixed Price Projects")
            ws.cell(1_048_576, 16_384, "stray")          # formatting / data far outside the parameter table
        buf = io.BytesIO()
        wb.save(buf)
        started = time.perf_counter()
        parsed = rp.read_profiling_workbook(buf.getvalue(), "p.xlsx")
        assert parsed.values == ["Fixed Price Projects", "Fixed Price Projects"]
        assert time.perf_counter() - started < 5


# ─── Strict matching against the Risk Modelling KB ───────────────────────────

def _rules():
    return [
        rp.RiskRule(2, "Multiple Vendors", "< 50 % of the Scope is clear", "d1", "Dependencies"),
        rp.RiskRule(3, "NN", "CICD is not available", "d2", "First Time Experience"),
        rp.RiskRule(4, "Team spread", "No Clarity in Scope", "d3", "Engineering"),
    ]


class TestMatchRisks:
    def test_both_values_required(self):
        assert rp.match_risks(["Multiple Vendors"], _rules()) == []

    def test_pair_matches_in_either_order_and_keeps_kb_order(self):
        got = rp.match_risks(["No Clarity in Scope", "CICD is not available", "NN", "Multiple Vendors",
                              "<50% of the scope is clear", "Team spread"], _rules())
        assert [r.row for r in got] == [2, 3, 4]

    def test_whitespace_and_case_differences_still_match(self):
        assert [r.row for r in rp.match_risks(["multiple  vendors", "<50% OF THE SCOPE IS CLEAR"], _rules())] == [2]

    def test_no_fuzzy_or_substring_matching(self):
        # the old fuzzy matcher returned (almost) every KB row for generic values like these
        assert rp.match_risks(["No", "Yes", "N", "NA", "None", "Multiple", "Scope", "NN"], _rules()) == []

    def test_empty_values(self):
        assert rp.match_risks([], _rules()) == []
        assert rp.match_risks(["", "  ", None], _rules()) == []

    def test_punctuation_differences_do_not_hide_a_risk(self):
        rules = [rp.RiskRule(10, "Multiple Vendors", "SME required and yet to be identified, ", "d", "Customer")]
        assert [r.row for r in rp.match_risks(["Multiple Vendors", "SME required and yet to be identified"], rules)] == [10]

    def test_a_longer_condition_never_matches_its_prefix(self):
        rules = [rp.RiskRule(11, "Multiple Vendors", "No Clarity in Scope", "d", "Customer")]
        assert rp.match_risks(["Multiple Vendors", "No Clarity in Scope / Requirements"], rules) == []


class TestRealKnowledgeBase:
    def test_kb_loads(self):
        kb = rp.load_risk_knowledge_base()
        assert len(kb) > 100
        assert all(r.category and r.sub_category for r in kb)

    def test_sample_profile_yields_the_three_known_risks_not_the_whole_kb(self):
        values = [v for _, v in SAMPLE_SCOPE + SAMPLE_EXECUTION]
        rows = {r.row for r in rp.match_risks(values)}
        assert {107, 141, 142} <= rows
        assert len(rows) <= 6   # regression guard: fuzzy matching used to return 160

    def test_generic_values_do_not_explode_on_the_real_kb(self):
        assert len(rp.match_risks(["No", "Yes", "N", "NA", "None", "Y"])) == 0

    def test_rows_are_excel_row_numbers(self):
        by_row = {r.row: r for r in rp.load_risk_knowledge_base()}
        assert (by_row[107].category, by_row[107].sub_category) == (
            "Team spread across multiple locations", "Scrum master is not co-located with the team")

    def test_analysis_of_the_sample_profile(self):
        # the same three rows the original agent (before the fuzzy matcher / model-supplied value lists) returned
        values = [v for _, v in SAMPLE_SCOPE + SAMPLE_EXECUTION]
        analysis = rp.analyse_profile(values)
        assert [r.row for r in analysis.risks] == [107, 141, 142]
        assert analysis.distinct_values == 17
        assert analysis.condition_values == 4                      # Team spread ..., Scrum master ..., Solution ..., >=50% and <75% ...
        assert analysis.near_misses == ()

    def test_same_values_give_the_same_analysis_whatever_their_order(self):
        values = [v for _, v in SAMPLE_SCOPE + SAMPLE_EXECUTION]
        assert rp.analyse_profile(values).risks == rp.analyse_profile(list(reversed(values))).risks


class TestNearMisses:
    """A spelling slip between the template and Risk_Modelling.xlsx is reported (for the log), never guessed at."""

    RULES = [
        rp.RiskRule(2, "Penalty applicable wihout Earned back for KPI/SLA and goals are at par", "No Governence process", "d", "Contract"),
        rp.RiskRule(3, "Executed projects in this Technology for less than 2 years", "Hexaware is new to this Technology", "d", "Engineering"),
        rp.RiskRule(4, "NN", "CICD is not available", "d", "First Time"),
    ]

    def test_a_misspelt_word_is_reported_but_never_matched(self):
        values = ["Penalty applicable without Earned back for KPI/SLA and goals are at par", "No Governance process", "Multiple Vendors"]
        assert rp.near_miss_conditions(values, self.RULES) == [
            ("Penalty applicable without Earned back for KPI/SLA and goals are at par",
             "Penalty applicable wihout Earned back for KPI/SLA and goals are at par"),
            ("No Governance process", "No Governence process"),
        ]
        assert rp.match_risks(values, self.RULES) == []

    def test_opposite_words_are_not_misspellings(self):
        assert rp.near_miss_conditions(["Executed projects in this Technology for more than 2 years"], self.RULES) == []

    def test_exact_matches_and_short_codes_are_not_reported(self):
        assert rp.near_miss_conditions(["Hexaware is new to this Technology", "NN", "EN", "N"], self.RULES) == []

    def test_the_analysis_carries_them(self):
        analysis = rp.analyse_profile(["No Governance process"], self.RULES)
        assert analysis.risks == ()
        assert analysis.near_misses == (("No Governance process", "No Governence process"),)
        assert (analysis.distinct_values, analysis.condition_values) == (1, 0)

    def test_a_failing_diagnostic_never_costs_the_analysis(self):
        with patch.object(rp, "near_miss_conditions", side_effect=RuntimeError("boom")):
            analysis = rp.analyse_profile(["NN", "CICD is not available"], self.RULES)
        assert [r.row for r in analysis.risks] == [4] and analysis.near_misses == ()


# ─── Markdown helpers ────────────────────────────────────────────────────────

class TestMarkdown:
    def test_render_sanitises_cells(self):
        md = rp.render_markdown_table(["a", "b"], [["x | y", "line1\nline2"]])
        assert md.splitlines()[2] == "| x / y | line1 line2 |"

    def test_round_trip(self):
        md = rp.render_section_a_markdown([rp.RiskRule(1, "C", "S", "Desc", "Impact")])
        headers, rows = rp.parse_markdown_table(md)
        assert tuple(headers) == rp.SECTION_A_HEADERS
        assert rows == [["C", "S", "Desc", "Impact"]]

    def test_parse_ignores_text_around_the_table(self):
        headers, rows = rp.parse_markdown_table("intro\n| a | b |\n|---|---|\n| 1 | 2 |\n\nfooter")
        assert headers == ["a", "b"] and rows == [["1", "2"]]

    def test_no_table(self):
        assert rp.parse_markdown_table("just text") == ([], [])


class TestSowTable:
    GOOD = ("| Risk Category | Risk Description | Impact | SOW Clause / Evidence |\n|---|---|---|---|\n"
            "| Contract / SOW related | Service credits apply whenever the SLA is missed | reduced margin in the first "
            "quarter | Section 7.2 : \"Service credits…apply for every missed SLA\" |\n"
            "| Customer / Vendor Dependencies | Testing waits for customer data that has no delivery date | Delayed UAT "
            "and go-live | Section 3 : \"The customer will provide test data…\" |")

    def test_valid_table(self):
        risks = rp.parse_sow_risks(self.GOOD)
        assert [r.category for r in risks] == ["Contract / SOW related", "Customer / Vendor Dependencies"]
        assert risks[0].impact == "reduced margin in the first quarter"
        assert risks[1].evidence == 'Section 3 : "The customer will provide test data…"'

    def test_header_only_is_rejected(self):
        with pytest.raises(rp.SowTableError, match="no data rows"):
            rp.parse_sow_risks("| Risk Category | Risk Description | Impact | SOW Clause / Evidence |\n|---|---|---|---|")

    def test_placeholder_rows_are_rejected(self):
        with pytest.raises(rp.SowTableError):
            rp.parse_sow_risks("| Category | Risk Description |\n|---|---|\n| x | N/A |\n| x | Not provided |")

    def test_no_table_is_rejected(self):
        with pytest.raises(rp.SowTableError, match="no markdown table"):
            rp.parse_sow_risks("Here are the risks: scope is unclear")

    def test_reordered_columns_and_a_serial_column(self):
        risks = rp.parse_sow_risks(
            "| S.No | SOW Clause / Evidence | Impact | Risk Description | Risk Category |\n|---|---|---|---|---|\n"
            "| 1 | Section 9 | late cash flow | Late payment terms | Commercial |")
        assert (risks[0].category, risks[0].description, risks[0].impact, risks[0].evidence) == (
            "Commercial", "Late payment terms", "late cash flow", "Section 9")

    def test_positional_fallback_for_unknown_headers(self):
        risks = rp.parse_sow_risks("| A | B | C | D |\n|---|---|---|---|\n| cat | desc | imp | ev |")
        assert (risks[0].category, risks[0].description, risks[0].impact, risks[0].evidence) == ("cat", "desc", "imp", "ev")

    def test_render_uses_the_model_table_columns(self):
        assert rp.render_section_b_markdown(rp.parse_sow_risks(self.GOOD)).splitlines()[0] == \
            "| Risk Category | Risk Description | Impact | SOW Clause / Evidence |"


class TestResultFormatting:
    def test_sow_description_reads_description_then_impact(self):
        assert rp.sow_description("Scope may be misread", "Delays in sign-off") == \
            "Scope may be misread. This will result in delays in sign-off."
        assert rp.sow_description("Scope may be misread.", "This will result in rework.") == \
            "Scope may be misread. This will result in rework."
        assert rp.sow_description("X", "SLA penalties") == "X. This will result in SLA penalties."   # acronym kept
        assert rp.sow_description("X", "which would result in cost overrun") == "X. This will result in cost overrun."
        assert rp.sow_description("X", "") == "X."

    def test_results_table_has_the_four_columns_in_order(self):
        rows = [rp.ResultRow("Transition", "d1", "", rp.SOURCE_PROFILING, "Transition"),
                rp.ResultRow("Interfaces", "d|2", "Section 1 : \"q\"", rp.SOURCE_SOW, "Interfaces")]
        lines = rp.render_results_table(rows).splitlines()
        assert lines[0] == "| Risk Category | Risk Description | SOW Clause / Evidence | Source |"
        assert lines[2] == "| Transition | d1 |  | Project Profiling |"
        assert lines[3] == "| Interfaces | d/2 | Section 1 : \"q\" | SOW |"                 # a | never breaks the table
        assert rp.render_register_markdown(rows).splitlines()[0] == "| Risk Category | Risk Description |"


# ─── .xls writer ─────────────────────────────────────────────────────────────

class TestXlsGenerator:
    def test_real_biff_file_readable_by_xlrd(self):
        from backend.infrastructure.document_generator.xls_generator import build_xls_document

        md = rp.render_section_a_markdown([rp.RiskRule(1, "Cat", "Sub", "Long description " * 40, "Impact")])
        data, mime, filename = build_xls_document(md, rp.SECTION_A_TITLE)
        assert data[:4] == b"\xd0\xcf\x11\xe0"                 # OLE2 / BIFF, not a zip
        assert mime == "application/vnd.ms-excel"
        assert filename == "Project_Profiling_Result.xls"
        sheet = xlrd.open_workbook(file_contents=data).sheets()[0]
        assert sheet.name == "Project Profiling Result"
        assert sheet.row_values(0) == list(rp.SECTION_A_HEADERS)
        assert sheet.row_values(1)[:2] == ["Cat", "Sub"]
        assert sheet.nrows == 2

    def test_sow_filename(self):
        from backend.infrastructure.document_generator.xls_generator import build_xls_document

        assert build_xls_document(TestSowTable.GOOD, rp.SECTION_B_TITLE)[2] == "sow_risks_analysis_result.xls"

    def test_multiple_sections_become_sheets(self):
        from backend.infrastructure.document_generator.xls_generator import generate_xls

        data = generate_xls("## Alpha\n| a | b |\n|---|---|\n| 1 | 2 |\n\n## Beta\n| c |\n|---|\n| 3 |", "T")
        assert [s.name for s in xlrd.open_workbook(file_contents=data).sheets()] == ["Alpha", "Beta"]

    def test_text_without_table_is_kept(self):
        from backend.infrastructure.document_generator.xls_generator import generate_xls

        sheet = xlrd.open_workbook(file_contents=generate_xls("line one\nline two", "Bad:/Name*[]")).sheets()[0]
        assert sheet.name == "Bad  Name"
        assert [sheet.cell_value(r, 0) for r in range(sheet.nrows)] == ["line one", "line two"]

    def test_falls_back_to_xlsx_bytes_when_xlwt_is_missing(self):
        from backend.infrastructure.document_generator import xls_generator

        with patch.object(xls_generator, "_write_biff", side_effect=ImportError("no xlwt")):
            data = xls_generator.generate_xls("| a |\n|---|\n| 1 |", "T")
        assert data[:2] == b"PK"


# ─── Tools (request scope, determinism, guards) ──────────────────────────────

def _payload(title, content, fmt="xls"):
    return json.dumps({"__document_ready__": True, "filename": f"{title.replace(' ', '_')}.{fmt}", "format": fmt,
                       "mime_type": "application/vnd.ms-excel", "blob_filename": "b.xls", "title": title, "content": content})


@pytest.fixture
def make_tools():
    """Factory for RiskAssessmentSearchTools with Azure search, the database and blob storage stubbed out."""
    from backend.ai.personas.quality.risk_assessment import tools as tools_module

    def _make(request_files, *, generator="ok", docs=None, conversation_files=None, profiling_bytes=None):
        with patch.object(tools_module, "AzureAISearchConnector") as connector_cls:
            connector = connector_cls.return_value
            connector.index_name = "test-index"
            connector.search = AsyncMock(return_value=docs or [])
            calls: list[dict] = []

            async def ok_generator(title, content, format):
                calls.append({"title": title, "content": content, "format": format})
                return _payload(title, content, format)

            async def failing_generator(title, content, format):
                calls.append({"title": title})
                return "Sorry, I was unable to generate the document due to an error: boom"

            gen = {"ok": ok_generator, "fail": failing_generator, "none": None}[generator]
            tools = tools_module.RiskAssessmentSearchTools(
                "agent", CONVERSATION_ID, "user-1", request_files=request_files, document_generator=gen,
            )
        tools.calls = calls
        tools._download_file = AsyncMock(return_value=(profiling_bytes or _workbook_bytes(), "Project Profiling.xlsx"))
        tools._list_conversation_files = AsyncMock(return_value=conversation_files or [])
        tools._connector = connector
        return tools

    return _make


PROFILING = {"id": PROFILING_ID, "name": "Project Profiling.xlsx"}
SOW = {"id": SOW_ID, "name": "Sample SOW.pdf"}
SOW_DOCS = [
    {"id": f"{SOW_ID}-p2-c0", "page_number": 2, "filename": "Sample SOW.pdf", "content": "Second page <td>penalty</td>"},
    {"id": f"{SOW_ID}-p1-c1", "page_number": 1, "filename": "Sample SOW.pdf", "content": "Page one chunk B"},
    {"id": f"{SOW_ID}-p1-c0", "page_number": 1, "filename": "Sample SOW.pdf", "content": '<!-- PageHeader="noise" -->Page one chunk A'},
]
GOOD_SOW_TABLE = TestSowTable.GOOD


class TestSectionATool:
    async def test_profiling_risks_are_kept_for_the_results_table_and_no_file_is_made(self, make_tools):
        tools = make_tools([PROFILING])
        result = await tools.risk_generate_profiling_result()
        assert result.startswith("PROFILING_RESULT_READY: 3 risks matched from 20 parameters")
        rows = tools._results[rp.ROLE_PROFILING]
        assert [(r.category, r.source, r.evidence) for r in rows] == [
            ("First Time Experience/Customer / Vendor Dependencies", "Project Profiling", ""),
            ("Engineering Lifecycle", "Project Profiling", ""),
            ("Engineering Lifecycle", "Project Profiling", ""),
        ]
        assert [r.register_category for r in rows] == [r.category for r in rows]     # combined categories kept as they are
        assert rows[1].description.startswith("Team spread across multiple locations and Solution")
        assert tools.calls == []                       # files are published once, after the reply

    async def test_same_input_same_output_every_time(self, make_tools):
        results = []
        for _ in range(3):
            tools = make_tools([PROFILING])
            await tools.risk_generate_profiling_result()
            results.append(tools._results[rp.ROLE_PROFILING])
        assert results[0] == results[1] == results[2]

    async def test_no_match_is_reported_and_publishes_nothing(self, make_tools):
        data = _workbook_bytes(scope=[("Billing Type", "Fixed Price Projects")], execution=[("X", "Y")])
        tools = make_tools([PROFILING], profiling_bytes=data)
        assert (await tools.risk_generate_profiling_result()).startswith("NO_RISK_MATCHES")
        assert await tools.finalize_reply() == ("", [])
        assert tools.calls == []

    async def test_second_call_in_same_request_is_refused(self, make_tools):
        tools = make_tools([PROFILING])
        await tools.risk_generate_profiling_result()
        assert (await tools.risk_generate_profiling_result()).startswith("ALREADY_DONE")

    async def test_parallel_calls_analyse_once(self, make_tools):
        import asyncio

        tools = make_tools([PROFILING])
        results = await asyncio.gather(*(tools.risk_generate_profiling_result() for _ in range(3)))
        assert sum(r.startswith("PROFILING_RESULT_READY") for r in results) == 1

    async def test_refused_when_profiling_is_not_attached_to_this_request(self, make_tools):
        tools = make_tools([SOW])
        assert (await tools.risk_generate_profiling_result()).startswith("NO_PROJECT_PROFILING_FILE")
        assert rp.ROLE_PROFILING not in tools._results

    async def test_unreadable_workbook_reports_instead_of_publishing(self, make_tools):
        tools = make_tools([PROFILING], profiling_bytes=b"garbage")
        assert (await tools.risk_generate_profiling_result()).startswith("PROFILING_FILE_UNREADABLE")
        assert await tools.finalize_reply() == ("", [])

    async def test_says_document_analysis_result_never_section_a(self, make_tools):
        assert "Project Profiling document analysis result" in await make_tools([SOW]).risk_generate_profiling_result()
        for text in (await make_tools([PROFILING], profiling_bytes=b"garbage").risk_generate_profiling_result(),
                     await make_tools([PROFILING]).risk_generate_profiling_result()):
            assert "Section" not in text

    async def test_a_misspelt_condition_is_logged_and_not_guessed(self, make_tools):
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        data = _workbook_bytes(
            scope=[("Support", "Penalty applicable without Earned back for KPI/SLA and goals are at par with the Org. baselines"),
                   ("Tech", "Hexaware is new to this Technology")],
            execution=[("Team", "Team spread across multiple locations"), ("Arch", "Solution to be provided by Hexaware")],
            with_remarks=False,
        )
        tools = make_tools([PROFILING], profiling_bytes=data)
        with patch.object(tools_module, "logger") as log:
            await tools.risk_generate_profiling_result()
        assert len(tools._results[rp.ROLE_PROFILING]) == 1                  # only the exact pair (KB row 141)
        assert "wihout" in " ".join(str(c.args) for c in log.warning.call_args_list)
        assert "[141]" in " ".join(str(c.args) for c in log.info.call_args_list)


class TestSectionBTool:
    async def test_requires_the_sow_to_be_read_first(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        assert (await tools.risk_generate_sow_result(GOOD_SOW_TABLE)).startswith("SOW_NOT_READ_YET")
        assert rp.ROLE_SOW not in tools._results

    async def test_read_then_accept(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        text = await tools.risk_read_input_file()
        assert text.index("chunk A") < text.index("chunk B") < text.index("Second page")   # reading order
        assert "PageHeader" not in text and "<td>" not in text                              # parser markup removed
        result = await tools.risk_generate_sow_result(GOOD_SOW_TABLE)
        assert result.startswith("SOW_RESULT_READY: 2 SOW risks identified in 'Sample SOW.pdf'")
        rows = tools._results[rp.ROLE_SOW]
        assert rows[0].description == ("Service credits apply whenever the SLA is missed. This will result in reduced "
                                       "margin in the first quarter.")
        assert rows[1].description.endswith("This will result in delayed UAT and go-live.")
        assert rows[0].evidence == 'Section 7.2 : "Service credits…apply for every missed SLA"'
        assert {r.source for r in rows} == {"SOW"} and tools.calls == []

    async def test_a_22_page_sow_is_read_completely(self, make_tools):
        # guard for the original bug: a 40k cap silently dropped the last third of a ~60k-character SOW
        docs = [
            {"id": f"{SOW_ID}-p{p}-c0", "page_number": p, "filename": "Sample SOW.pdf", "content": f"Page {p} end. " + "x" * 2700}
            for p in range(1, 23)
        ]
        tools = make_tools([SOW], docs=docs)
        text = await tools.risk_read_input_file()
        assert "Page 22 end." in text and "TRUNCATED" not in text
        assert "Note:" not in await tools.risk_generate_sow_result(GOOD_SOW_TABLE)

    async def test_a_sow_beyond_the_reading_limit_is_cut_with_an_explicit_notice(self, make_tools):
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        docs = [
            {"id": f"{SOW_ID}-p{p}-c0", "page_number": p, "filename": "Sample SOW.pdf", "content": f"Page {p} end. " + "x" * 400}
            for p in range(1, 7)
        ]
        tools = make_tools([SOW], docs=docs)
        with patch.object(tools_module, "_READ_CHAR_CAP", 1_500):
            text = await tools.risk_read_input_file()
        assert "Page 3 end." in text and "Page 6 end." not in text          # cut at a chunk boundary, in reading order
        assert "DOCUMENT TRUNCATED: reading stopped in page 4 of 6" in text
        assert "risk_input_search" in text                                  # tells the model how to check the rest
        assert "Note: reading stopped in page 4 of 6" in await tools.risk_generate_sow_result(GOOD_SOW_TABLE)

    async def test_reading_limit_default_is_smaller_than_the_previous_200k(self):
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        assert 60_000 < tools_module._READ_CHAR_CAP <= 100_000            # fits a 22-page SOW, costs at most half of 200k

    async def test_empty_table_is_rejected(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        await tools.risk_read_input_file()
        empty = "| Risk Category | Risk Description | Impact | SOW Clause / Evidence |\n|---|---|---|---|"
        assert (await tools.risk_generate_sow_result(empty)).startswith("SOW_TABLE_REJECTED")
        assert rp.ROLE_SOW not in tools._results

    async def test_rows_without_impact_or_evidence_are_rejected(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        await tools.risk_read_input_file()
        table = ("| Risk Category | Risk Description | Impact | SOW Clause / Evidence |\n|---|---|---|---|\n"
                 "| Transition | a | b | Section 1 |\n| Transition | c |  | Section 2 |\n| Transition | e | f |  |")
        result = await tools.risk_generate_sow_result(table)
        assert result.startswith("SOW_TABLE_REJECTED") and "row(s) 2, 3" in result
        assert rp.ROLE_SOW not in tools._results

    async def test_refused_when_no_sow_in_this_request(self, make_tools):
        tools = make_tools([PROFILING])
        assert (await tools.risk_generate_sow_result(GOOD_SOW_TABLE)).startswith("NO_SOW_FILE")

    async def test_second_call_in_same_request_is_refused(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        await tools.risk_read_input_file()
        await tools.risk_generate_sow_result(GOOD_SOW_TABLE)
        assert (await tools.risk_generate_sow_result(GOOD_SOW_TABLE)).startswith("ALREADY_DONE")

    async def test_docs_are_fetched_by_file_id_within_the_conversation(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        await tools.risk_read_input_file()
        flt = tools._connector.search.call_args.kwargs["filter_expr"]
        assert f"file_id/any(f: f eq '{SOW_ID}')" in flt and f"c eq '{CONVERSATION_ID}'" in flt

    async def test_says_document_analysis_result_never_section_b(self, make_tools):
        text = await make_tools([PROFILING]).risk_generate_sow_result(GOOD_SOW_TABLE)
        assert "SOW document analysis result" in text and "Section" not in text


class TestRequestScope:
    async def test_nothing_attached_means_nothing_is_analysed_even_if_the_conversation_has_files(self, make_tools):
        conversation_files = [MagicMock()]  # would be used only when the attachment list is unknown
        tools = make_tools([], conversation_files=conversation_files)
        assert await tools.risk_list_input_files() == "Kindly upload Project profiling report & SOW to generate the risk"
        assert (await tools.risk_generate_profiling_result()).startswith("NO_PROJECT_PROFILING_FILE")
        assert (await tools.risk_generate_sow_result(GOOD_SOW_TABLE)).startswith("NO_SOW_FILE")
        assert tools.calls == []
        tools._list_conversation_files.assert_not_awaited()

    async def test_only_the_attached_files_are_in_scope(self, make_tools):
        from backend.ai.personas.quality.risk_assessment.tools import InputFile

        other_sow = InputFile(str(uuid.uuid4()), "Old SOW.pdf", rp.ROLE_SOW)
        tools = make_tools([PROFILING], conversation_files=[other_sow])
        scope = await tools.resolve_scope()
        assert [f.name for f in scope] == ["Project Profiling.xlsx"]
        text = await tools.risk_list_input_files()
        assert "SOW Document: Not provided" in text and "do NOT call `risk_generate_sow_result`" in text

    async def test_hallucinated_filename_is_rejected(self, make_tools):
        tools = make_tools([PROFILING])
        result = await tools.risk_read_input_file("SOW.docx")
        assert result.startswith("FILE_NOT_IN_THIS_REQUEST") and "Project Profiling.xlsx" in result

    async def test_reading_or_searching_with_nothing_attached_says_what_to_reply(self, make_tools):
        tools = make_tools([])
        for result in (await tools.risk_read_input_file(), await tools.risk_input_search("penalty clause")):
            assert result.startswith("NO_FILES_IN_SCOPE")
            assert "Kindly upload Project profiling report & SOW to generate the risk" in result
            assert "earlier" not in result and "include_earlier_uploads" not in result

    async def test_unknown_request_files_fall_back_to_the_conversation(self, make_tools):
        from backend.ai.personas.quality.risk_assessment.tools import InputFile

        tools = make_tools(None, conversation_files=[InputFile(SOW_ID, "Sample SOW.pdf", rp.ROLE_SOW)])
        text = await tools.risk_list_input_files()
        assert "whole conversation" in text and "Sample SOW.pdf" in text

    async def test_latest_file_of_a_role_wins(self, make_tools):
        newer = {"id": str(uuid.uuid4()), "name": "Project Profiling v2.xlsx"}
        tools = make_tools([PROFILING, newer])
        scope = await tools.resolve_scope()
        assert tools._pick(scope, rp.ROLE_PROFILING).name == "Project Profiling v2.xlsx"

    async def test_missing_names_are_looked_up_and_bad_ids_dropped(self, make_tools):
        tools = make_tools([{"id": PROFILING_ID, "name": ""}, {"id": "not-a-uuid", "name": "Project Profiling.xlsx"}])
        tools._lookup_file_name = AsyncMock(return_value="Project Profiling.xlsx")
        scope = await tools.resolve_scope()
        assert [(f.name, f.role) for f in scope] == [("Project Profiling.xlsx", rp.ROLE_PROFILING)]

    async def test_injection_attempt_in_file_id_is_ignored(self, make_tools):
        tools = make_tools([{"id": "x' or 1 eq 1 or 'a' eq 'a", "name": "Sample SOW.pdf"}])
        assert await tools.resolve_scope() == []


class TestConversationFileFallback:
    async def test_files_are_read_from_the_database_sorted_by_name_without_duplicates(self, make_tools):
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        library_id = str(uuid.uuid4())
        tools = make_tools([PROFILING])
        del tools._list_conversation_files                               # use the real method
        file_repo = MagicMock()
        file_repo.get_files_for_conversation = AsyncMock(return_value=[
            SimpleNamespace(file_id=uuid.UUID(SOW_ID), file_name="Sample SOW.pdf"),
            SimpleNamespace(file_id=uuid.UUID(PROFILING_ID), file_name="Old Profiling.xlsx"),
        ])
        library_repo = MagicMock()
        library_repo.get_attached_files_for_conversation = AsyncMock(return_value=[
            SimpleNamespace(file_id=uuid.UUID(library_id), file_name="Library SOW.docx"),
            SimpleNamespace(file_id=uuid.UUID(SOW_ID), file_name="Sample SOW.pdf"),        # mirrored row: no duplicate
        ])
        with patch.object(tools_module, "AsyncSessionLocal", return_value=_FakeSession()), \
                patch.object(tools_module, "FileRepository", return_value=file_repo), \
                patch.object(tools_module, "LibraryRepository", return_value=library_repo):
            files = await tools._list_conversation_files()
        assert [(f.name, f.role) for f in files] == [
            ("Library SOW.docx", rp.ROLE_SOW), ("Old Profiling.xlsx", rp.ROLE_PROFILING), ("Sample SOW.pdf", rp.ROLE_SOW),
        ]

    async def test_an_unreadable_database_leaves_nothing_to_analyse_instead_of_failing(self, make_tools):
        tools = make_tools(None)
        tools._list_conversation_files = AsyncMock(side_effect=RuntimeError("database unreachable"))
        assert await tools.resolve_scope() == []


class TestRequestContextBlock:
    async def _block(self, make_tools, files):
        tools = make_tools(files)
        await tools.resolve_scope()
        return tools.request_context_block()

    async def test_both(self, make_tools):
        block = await self._block(make_tools, [PROFILING, SOW])
        assert "Project Profiling workbook: Project Profiling.xlsx" in block and "SOW document: Sample SOW.pdf" in block
        assert "Both reports MUST be generated in this message" in block
        assert 'never reply to it with "Kindly upload Project profiling report & SOW to generate the risk"' in block

    async def test_profiling_only(self, make_tools):
        block = await self._block(make_tools, [PROFILING])
        assert "SOW document: NOT attached" in block
        assert "No SOW document was attached to this message, so the SOW document analysis result was not generated." in block

    async def test_sow_only(self, make_tools):
        block = await self._block(make_tools, [SOW])
        assert "Project Profiling workbook: NOT attached" in block
        assert ("No Project Profiling document was attached to this message, so the Project Profiling document analysis "
                "result was not generated.") in block

    async def test_none(self, make_tools):
        block = await self._block(make_tools, [])
        assert "Kindly upload Project profiling report & SOW to generate the risk" in block
        assert "Files ARE attached" not in block

    async def test_every_request_is_independent_and_nothing_is_called_a_section(self, make_tools):
        for files in ([], [PROFILING], [SOW], [PROFILING, SOW]):
            block = await self._block(make_tools, files)
            assert "Every message is an independent request" in block
            assert "even if the same files were analysed earlier in this chat" in block
            assert "Section A" not in block and "Section B" not in block and "already analysed earlier" not in block

    async def test_unrelated_files_are_listed_as_ignored(self, make_tools):
        block = await self._block(make_tools, [PROFILING, {"id": OTHER_ID, "name": "notes.txt"}])
        assert "ignored" in block and "notes.txt" in block

    async def test_unknown_scope_tells_the_model_to_list_files(self, make_tools):
        tools = make_tools(None)
        await tools.resolve_scope()
        assert "risk_list_input_files" in tools.request_context_block()

    async def test_several_files_of_one_kind_name_the_one_that_is_analysed(self, make_tools):
        newer = {"id": str(uuid.uuid4()), "name": "Project Profiling v2.xlsx"}
        block = await self._block(make_tools, [PROFILING, newer])
        assert "2 Project Profiling workbooks are attached; only the most recent one (Project Profiling v2.xlsx)" in block
        assert "tell the user to remove the other attachments" in block


class TestRequiredActionsText:
    def test_nothing_attached_is_the_plain_sentence(self):
        text = sc.required_actions_text(False, False)
        assert "Kindly upload Project profiling report & SOW to generate the risk" in text
        assert "earlier" not in text

    def test_the_reports_are_named_after_their_documents(self):
        # formerly "Section A" and "Section B"; each is its own document now, so the chat names the document
        assert sc.PROFILING_RESULT_NAME == "Project Profiling document analysis result"
        assert sc.SOW_RESULT_NAME == "SOW document analysis result"

    def test_missing_kind_sentences_name_the_document_analysis_results(self):
        assert "so the SOW document analysis result was not generated." in sc.required_actions_text(True, False)
        assert "so the Project Profiling document analysis result was not generated." in sc.required_actions_text(False, True)
        both = sc.required_actions_text(True, True)
        assert "Both reports MUST be generated" in both
        assert "creates the Project Profiling document analysis result" in both
        assert "creates the SOW document analysis result" in both

    def test_files_that_were_analysed_before_are_analysed_again(self):
        for has_profiling, has_sow in ((True, False), (False, True), (True, True)):
            text = sc.required_actions_text(has_profiling, has_sow)
            assert "analysed before in this chat" in text                     # ... "also when" / "even if"
            assert "skip" not in text.lower() and "not generated again" not in text

    def test_no_section_a_or_b_anywhere(self):
        for flags in ((True, True), (True, False), (False, True), (False, False)):
            text = sc.required_actions_text(*flags)
            assert "Section" not in text

    def test_files_attached_forbid_the_upload_reply(self):
        for flags in ((True, True), (True, False), (False, True)):
            assert 'never reply to it with "Kindly upload' in sc.required_actions_text(*flags)
        assert "never reply to it" not in sc.required_actions_text(False, False)


class TestEveryRequestStandsAlone:
    """
    The requests of the field test, and repeats: what an earlier request did (or produced) never changes what a request
    analyses. Each request is a fresh set of tools; the chat history is never read.
    """

    async def _request(self, make_tools, attached):
        """One request: what REQUIRED ACTIONS tell the model to do, then the publishing step. → (table, documents)."""
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        tools = make_tools(attached, docs=SOW_DOCS)
        with patch.object(tools_module, "AsyncSessionLocal", side_effect=AssertionError("the chat history must not be read")):
            scope = await tools.resolve_scope()
            if tools._pick(scope, rp.ROLE_PROFILING):
                await tools.risk_generate_profiling_result()
            if tools._pick(scope, rp.ROLE_SOW):
                await tools.risk_read_input_file()
                await tools.risk_generate_sow_result(GOOD_SOW_TABLE)
            table, payloads = await tools.finalize_reply()
        return table, tools.calls

    @staticmethod
    def _sources(table):
        return [line.rstrip(" |").rsplit("|", 1)[-1].strip() for line in table.splitlines()[2:]]

    async def test_request_1_profiling_alone(self, make_tools):
        table, calls = await self._request(make_tools, [PROFILING])
        assert self._sources(table) == ["Project Profiling"] * 3
        assert [c["title"] for c in calls] == [rp.SMART_BASE_TITLE]

    async def test_request_2_sow_added_while_profiling_stays_attached_gets_both_in_one_table_and_one_file(self, make_tools):
        table, calls = await self._request(make_tools, [PROFILING, SOW])
        assert self._sources(table) == ["Project Profiling"] * 3 + ["SOW"] * 2          # profiling first, then SOW
        assert [c["title"] for c in calls] == [rp.SMART_BASE_TITLE]

    async def test_request_3_profiling_removed_the_sow_is_analysed_again(self, make_tools):
        table, calls = await self._request(make_tools, [SOW])
        assert self._sources(table) == ["SOW", "SOW"] and len(calls) == 1

    async def test_asking_again_with_the_same_files_gives_the_same_results(self, make_tools):
        runs = [await self._request(make_tools, [PROFILING, SOW]) for _ in range(3)]
        assert runs[0][0] == runs[1][0] == runs[2][0]
        assert runs[0][1][0]["content"] == runs[1][1][0]["content"] == runs[2][1][0]["content"]

    async def test_a_new_file_replaces_the_old_one_of_its_kind(self, make_tools):
        newer = {"id": str(uuid.uuid4()), "name": "EA Project Profiling.xlsx"}
        tools = make_tools([newer])
        assert tools._pick(await tools.resolve_scope(), rp.ROLE_PROFILING).name == "EA Project Profiling.xlsx"

    async def test_nothing_attached_publishes_nothing_and_says_kindly_upload(self, make_tools):
        assert await self._request(make_tools, []) == ("", [])
        assert await make_tools([]).risk_list_input_files() == "Kindly upload Project profiling report & SOW to generate the risk"


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class TestRecallMemory:
    """Earlier turns are not shown to the model; a follow-up question can still look them up."""

    @staticmethod
    def _message(role, text, reports=()):
        meta = {"generated_documents": [{"title": t} for t in reports]} if reports else None
        return SimpleNamespace(message_role=role, message=text, message_metadata=meta)

    async def _recall(self, make_tools, messages, memory=""):
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        tools = make_tools([PROFILING])
        repo = MagicMock()
        repo.get_all_conversation_messages = AsyncMock(return_value=messages)
        with patch.object(tools_module, "AsyncSessionLocal", return_value=_FakeSession()), \
                patch("backend.domains.chat.repository.ChatRepository", return_value=repo), \
                patch.object(tools_module, "retrieve_memory", AsyncMock(return_value=memory)):
            return await tools.risk_recall_memory("how many risks were found?")

    async def test_lists_only_the_replies_that_produced_a_report_oldest_first(self, make_tools):
        text = await self._recall(make_tools, [
            self._message("user", "analyse the risk"),
            self._message("assistant", "3 risks matched from 24 parameters", ["Project Profiling Result"]),
            self._message("assistant", "Kindly upload Project profiling report & SOW to generate the risk"),
            self._message("assistant", "Hello!"),
            self._message("assistant", "10 SOW risks identified", ["sow risks analysis result"]),
        ])
        assert text.index("3 risks matched") < text.index("10 SOW risks")
        assert "[reports: Project Profiling Result]" in text and "[reports: sow risks analysis result]" in text
        assert "Kindly upload" not in text and "Hello!" not in text and "analyse the risk" not in text
        assert "never a reason to skip or repeat work" in text

    async def test_shows_the_latest_six_and_trims_long_replies(self, make_tools):
        messages = [self._message("assistant", f"reply {n} " + "x" * 1000, ["Project Profiling Result"]) for n in range(10)]
        text = await self._recall(make_tools, messages)
        assert "reply 3 " not in text and "reply 4 " in text and "reply 9 " in text
        assert max(len(line) for line in text.splitlines()) < 500

    async def test_semantic_memory_wins_when_it_has_something(self, make_tools):
        assert await self._recall(make_tools, [], memory="earlier: 5 risks") == "earlier: 5 risks"

    async def test_nothing_earlier_says_so(self, make_tools):
        assert await self._recall(make_tools, []) == "No relevant earlier context found for this query."

    async def test_an_unavailable_semantic_memory_falls_back_to_the_replies(self, make_tools):
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        tools = make_tools([PROFILING])
        repo = MagicMock()
        repo.get_all_conversation_messages = AsyncMock(return_value=[self._message("assistant", "3 risks", ["Project Profiling Result"])])
        with patch.object(tools_module, "AsyncSessionLocal", return_value=_FakeSession()), \
                patch("backend.domains.chat.repository.ChatRepository", return_value=repo), \
                patch.object(tools_module, "retrieve_memory", AsyncMock(side_effect=RuntimeError("search down"))):
            assert "3 risks" in await tools.risk_recall_memory("how many?")


class TestToolSurface:
    def test_llm_cannot_reach_the_raw_document_generator_or_pass_profiling_data(self, make_tools):
        from agent_framework import normalize_tools

        tools = make_tools([PROFILING])
        exposed = {t.name: t for t in normalize_tools(tools.get_tools())}
        assert set(exposed) == {
            "risk_list_input_files", "risk_generate_profiling_result", "risk_read_input_file", "risk_input_search",
            "risk_generate_sow_result", "risk_knowledge_search", "risk_recall_memory",
        }
        assert "_generate_document" not in exposed and "risk_knowledge_match" not in exposed
        assert exposed["risk_generate_profiling_result"].parameters()["properties"] == {}
        assert exposed["risk_list_input_files"].parameters()["properties"] == {}      # no "earlier uploads" switch
        assert list(exposed["risk_generate_sow_result"].parameters()["properties"]) == ["risks_table"]


# ─── Agent factory ───────────────────────────────────────────────────────────

class TestAgentFactory:
    async def _create(self, request_files, **patches):
        from contextlib import ExitStack

        from backend.ai.personas.quality.risk_assessment import agent as agent_module
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        async def generator(title, content, format):  # pragma: no cover - never called here
            return "{}"

        with ExitStack() as stack:
            connector_cls = stack.enter_context(patch.object(tools_module, "AzureAISearchConnector"))
            stack.enter_context(patch.object(agent_module, "FoundryChatClient"))
            agent_cls = stack.enter_context(patch.object(agent_module, "Agent"))
            for name, value in patches.items():
                stack.enter_context(patch.object(agent_module, name, value))
            connector_cls.return_value.index_name = "idx"
            await agent_module.get_risk_assessment_agent(
                credentials=MagicMock(), user_access_token="t", conversation_id=CONVERSATION_ID,
                user_id=str(uuid.uuid4()), system_instructions="BASE PROMPT", document_generator=generator,
                request_files=request_files,
            )
        return agent_cls.call_args.kwargs, generator

    async def test_request_files_are_appended_to_the_instructions_and_generator_is_hidden(self):
        kwargs, generator = await self._create([PROFILING])
        assert kwargs["instructions"].startswith("BASE PROMPT")
        assert kwargs["instructions"].rstrip().endswith(
            'so never reply to it with "Kindly upload Project profiling report & SOW to generate the risk".')
        assert "Project Profiling workbook: Project Profiling.xlsx" in kwargs["instructions"]
        assert "so the SOW document analysis result was not generated." in kwargs["instructions"]
        assert generator not in kwargs["tools"]
        assert kwargs["default_options"]["temperature"] <= 0.2

    async def test_earlier_turns_are_not_loaded_into_the_model_input(self):
        kwargs, _ = await self._create([PROFILING])
        providers = kwargs["context_providers"]
        assert len(providers) == 1
        assert providers[0].load_messages is False       # the turn is still stored (store_inputs / store_outputs stay on)
        assert providers[0].store_inputs and providers[0].store_outputs

    async def test_without_the_provider_the_agent_is_still_created_with_the_framework_default(self):
        kwargs, _ = await self._create([PROFILING], _independent_history=lambda: [])
        assert kwargs["context_providers"] is None

    async def test_the_same_files_give_the_same_instructions_every_time(self):
        first, _ = await self._create([PROFILING, SOW])
        second, _ = await self._create([PROFILING, SOW])
        assert first["instructions"] == second["instructions"]

    def test_factory_signature_receives_request_scoped_kwargs(self):
        import inspect
        from backend.ai.personas.quality.risk_assessment.agent import get_risk_assessment_agent

        params = inspect.signature(get_risk_assessment_agent).parameters
        assert {"conversation_id", "user_id", "system_instructions", "document_generator", "request_files"} <= set(params)
        assert "replaces_last_turn" not in params        # nothing from an earlier turn decides what is analysed

    def test_prompt_is_consistent_with_the_tools(self):
        from backend.ai.personas.quality.risk_assessment.agent import RISK_ASSESSMENT_AGENT_CONFIG

        prompt = RISK_ASSESSMENT_AGENT_CONFIG["agent_instructions"]
        for needed in ("risk_generate_profiling_result", "risk_generate_sow_result", "risk_read_input_file",
                       "risk_recall_memory", "Kindly upload Project profiling report & SOW to generate the risk",
                       "Risk_Modelling.xlsx", "Every request stands alone",
                       "Project Profiling document analysis result", "SOW document analysis result"):
            assert needed in prompt
        assert "_generate_document" not in prompt and "risk_knowledge_match" not in prompt
        assert "even if it was called in a previous message" not in prompt

    def test_prompt_never_talks_about_sections_or_earlier_uploads(self):
        from backend.ai.personas.quality.risk_assessment.agent import RISK_ASSESSMENT_AGENT_CONFIG

        prompt = RISK_ASSESSMENT_AGENT_CONFIG["agent_instructions"]
        assert "include_earlier_uploads" not in prompt
        # "Section A/B" appear in one place only: the rule that forbids them and says what they used to mean
        lines = [line for line in prompt.splitlines() if "Section A" in line or "Section B" in line]
        assert len(lines) == 1 and lines[0].startswith("7. **Words to use.**")
        assert 'Never write "Section A" or "Section B"' in lines[0]
        assert "Section A they mean the Project Profiling document analysis result" in lines[0]
        assert "Section B means the SOW document analysis result" in lines[0]
        # the old names without "document" are gone
        assert "Project Profiling analysis result" not in prompt and "SOW analysis result" not in prompt

    def test_prompt_makes_repeat_requests_run_again(self):
        from backend.ai.personas.quality.risk_assessment.agent import RISK_ASSESSMENT_AGENT_CONFIG

        prompt = RISK_ASSESSMENT_AGENT_CONFIG["agent_instructions"]
        assert "even when the same files were analysed before" in prompt
        assert 'never say that a file was "already analysed"' in prompt


# ─── The Risk register template (SOW document analysis result) ───────────────

REGISTER_CATEGORIES = (
    "Business Continuity", "Contract / SOW related", "Customer / Vendor Dependencies", "Data Privacy",
    "Engineering Lifecycle", "First Time Experience", "Incorrect Estimation", "Information Security", "Infrastructure",
    "Interfaces", "Opportunity", "Project Performance", "Skill Related", "Transition",
)


def _register_template() -> bytes:
    from backend.ai.personas.quality.risk_assessment import risk_register as rr

    return rr.TEMPLATE_PATH.read_bytes()


def _biff_records(stream: bytes) -> dict[int, tuple[int, bytes]]:
    import struct

    out, pos = {}, 0
    while pos + 4 <= len(stream):
        rtype, size = struct.unpack_from("<HH", stream, pos)
        out[pos] = (rtype, stream[pos + 4: pos + 4 + size])
        pos += 4 + size
    return out


def _check_navigation_pointers(xls: bytes) -> int:
    """Every absolute pointer Excel navigates by lands on the record it should (independent of xls_template's code)."""
    import struct

    from backend.infrastructure.document_generator.xls_template import read_workbook_stream

    stream = read_workbook_stream(xls)
    recs = _biff_records(stream)
    checked = 0
    for _, (rtype, data) in recs.items():
        if rtype == 0x0085:                                        # BoundSheet8 → the sheet's Bof
            assert recs[struct.unpack_from("<I", data)[0]][0] == 0x0809
            checked += 1
        elif rtype == 0x020B:                                      # Index → DefColWidth and every DbCell
            assert recs[struct.unpack_from("<I", data, 12)[0]][0] == 0x0055
            for j in range((len(data) - 16) // 4):
                at = struct.unpack_from("<I", data, 16 + 4 * j)[0]
                dbtype, db = recs[at]
                assert dbtype == 0x00D7
                if len(db) > 4:                                    # DbCell → first Row record of its block
                    assert recs[at - struct.unpack_from("<I", db)[0]][0] == 0x0208
                checked += 1
        elif rtype == 0x00FF:                                      # ExtSST → the start of every dsst-th string
            for j in range((len(data) - 2) // 8):
                ib, cb = struct.unpack_from("<IH", data, 2 + 8 * j)
                assert ib - cb in recs and recs[ib - cb][0] in (0x00FC, 0x003C)
                checked += 1
    return checked


class TestXlsTemplate:
    """Editing a macro-enabled .xls in place (backend/infrastructure/document_generator/xls_template.py)."""

    def test_rebuilding_without_cells_reproduces_the_template_byte_for_byte(self):
        from backend.infrastructure.document_generator.xls_template import fill_string_cells

        template = _register_template()
        assert fill_string_cells(template, "Risk", {}) == template
        assert fill_string_cells(template, "LOV_Risk", {}) == template      # a 502-row sheet with empty row blocks

    def test_values_land_where_asked_and_nothing_else_changes(self):
        from backend.infrastructure.document_generator.xls_template import fill_string_cells

        template = _register_template()
        out = fill_string_cells(template, "Risk", {(1, 3): "Transition", (1, 4): "First", (2, 3): "Interfaces",
                                                   (2, 4): "Second"}, format_row=1, row_heights={1: 600, 2: 900})
        before = xlrd.open_workbook(file_contents=template, formatting_info=True)
        after = xlrd.open_workbook(file_contents=out, formatting_info=True)
        sheet = after.sheet_by_name("Risk")
        assert [sheet.row_values(r)[3:5] for r in (1, 2)] == [["Transition", "First"], ["Interfaces", "Second"]]
        assert all(v == "" for r in (1, 2) for c, v in enumerate(sheet.row_values(r)) if c not in (3, 4))
        assert sheet.row_values(0) == before.sheet_by_name("Risk").row_values(0)
        assert {sheet.cell_xf_index(r, c) for r in (1, 2) for c in (3, 4)} == {before.sheet_by_name("Risk").cell_xf_index(1, 3)}
        assert (sheet.rowinfo_map[1].height, sheet.rowinfo_map[2].height) == (600, 900)
        for name in before.sheet_names()[1:]:
            old, new = before.sheet_by_name(name), after.sheet_by_name(name)
            assert (new.visibility, new.nrows) == (old.visibility, old.nrows)
            assert all(new.row_values(r) == old.row_values(r) for r in range(old.nrows))
        assert [(n.name, n.result.text) for n in after.name_obj_list] == [(n.name, n.result.text) for n in before.name_obj_list]
        assert _check_navigation_pointers(out) >= _check_navigation_pointers(template)

    def test_only_the_workbook_stream_changes_so_the_macros_are_untouched(self):
        olefile = pytest.importorskip("olefile")
        from backend.infrastructure.document_generator.xls_template import fill_string_cells

        template = _register_template()
        out = fill_string_cells(template, "Risk", {(r, 4): "x" * 3000 for r in range(1, 30)}, format_row=1)
        before, after = olefile.OleFileIO(template), olefile.OleFileIO(out)
        streams = ["/".join(p) for p in before.listdir(streams=True)]
        assert sorted(streams) == sorted("/".join(p) for p in after.listdir(streams=True))
        assert any(s.startswith("_VBA_PROJECT_CUR/") for s in streams)
        assert [s for s in streams if before.openstream(s).read() != after.openstream(s).read()] == ["Workbook"]

    def test_many_rows_long_and_non_ascii_strings(self):
        from backend.infrastructure.document_generator.xls_template import fill_string_cells

        cells = {(1 + i, 4): f"Risk {i}: délai / 納期 ✓ " + "w " * i for i in range(70)}   # 3 row blocks
        cells[(71, 4)] = "z" * 20_000 + "END"                                              # spans SST records
        out = fill_string_cells(_register_template(), "Risk", cells, format_row=1)
        sheet = xlrd.open_workbook(file_contents=out).sheet_by_name("Risk")
        assert all(sheet.cell_value(r, c) == v for (r, c), v in cells.items())
        assert _check_navigation_pointers(out) > 0
        assert fill_string_cells(out, "Risk", {}) == out                                  # the result is itself consistent

    def test_repeated_texts_share_one_string(self):
        from backend.infrastructure.document_generator.xls_template import fill_string_cells, read_workbook_stream

        template = _register_template()
        one = fill_string_cells(template, "Risk", {(1, 3): "Transition"}, format_row=1)
        many = fill_string_cells(template, "Risk", {(r, 3): "Transition" for r in range(1, 20)}, format_row=1)
        # "Transition" is already in the template's string table (the dropdown list), so no string is added at all
        # 18 more cells (LabelSst, 14 bytes each); 17 new rows (Row record 20 + DbCell entry 2 — the template already has
        # a Row record for row 3) — and not a single new string
        assert len(read_workbook_stream(many)) - len(read_workbook_stream(one)) == 18 * 14 + 17 * (20 + 2)

    def test_refuses_what_it_cannot_edit_safely(self):
        from backend.infrastructure.document_generator.xls_template import XlsTemplateError, fill_string_cells

        with pytest.raises(XlsTemplateError, match="not an Excel 97-2003"):
            fill_string_cells(_workbook_bytes(), "Risk", {(1, 1): "x"})                  # an .xlsx
        with pytest.raises(XlsTemplateError, match="not found"):
            fill_string_cells(_register_template(), "No such sheet", {(1, 1): "x"})


class TestRiskRegister:
    def test_categories_are_the_template_dropdown_without_none(self):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        assert rr.categories() == REGISTER_CATEGORIES

    def test_category_spelling_is_forgiven_but_unknown_categories_are_not(self):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        assert rr.canonical_category("contract/sow related") == "Contract / SOW related"
        assert rr.canonical_category(" Customer / Vendor dependencies ") == "Customer / Vendor Dependencies"
        for other in ("Scope Ambiguity", "SLA & Penalties", "Contract", "--None--", "", None):
            assert rr.canonical_category(other) is None

    def test_register_has_category_in_d_description_in_e_and_nothing_else(self):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        risks = [("Contract / SOW related", "Service credits apply (SOW section 7.2)"),
                 ("skill related", "Niche platform skills are scarce " * 12)]
        sheet = xlrd.open_workbook(file_contents=rr.build_risk_register(risks), formatting_info=True).sheet_by_name("Risk")
        assert sheet.ncols == 22 and sheet.nrows == 3
        assert [sheet.row_values(r)[3:5] for r in (1, 2)] == [
            ["Contract / SOW related", "Service credits apply (SOW section 7.2)"],
            ["Skill Related", " ".join(("Niche platform skills are scarce " * 12).split())],
        ]
        assert all(v == "" for r in (1, 2) for c, v in enumerate(sheet.row_values(r)) if c not in (3, 4))
        assert sheet.row_values(0)[3:5] == ["!Category", "!Description"]
        assert sheet.rowinfo_map[2].height > sheet.rowinfo_map[1].height >= 300       # the long description gets room

    def test_unknown_category_never_reaches_the_file(self):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        with pytest.raises(rr.RiskRegisterError, match="not one of the template's categories"):
            rr.build_risk_register([("Scope Ambiguity", "x")])

    def test_missing_template_is_reported(self):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        with patch.object(rr, "TEMPLATE_PATH", rr.TEMPLATE_PATH.with_name("missing.xls")):
            with pytest.raises(rr.RiskRegisterError, match="missing"):
                rr.categories()

    def test_register_category_keeps_combined_categories_made_of_list_values(self):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        assert rr.register_category("First Time Experience/Customer / Vendor Dependencies") == \
            "First Time Experience/Customer / Vendor Dependencies"
        assert rr.register_category("first time experience / infrastructure") == "First Time Experience/Infrastructure"
        assert rr.register_category("Contract / SOW related") == "Contract / SOW related"      # one category with a "/"
        assert rr.register_category("First Time Experience/Something else") == "--None--"      # every part must be listed
        assert rr.register_category("Something else") == "--None--"
        # every Risk_Modelling.xlsx Impact category is a list value or a combination of list values, kept as it is
        for impact in {r.impact for r in rp.load_risk_knowledge_base()}:
            assert rr.register_category(impact) == impact
            assert (rr.canonical_category(impact) or rr.combined_category(impact)) == impact

    def test_combined_categories_reach_column_d_and_sow_categories_stay_single(self):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        sheet = xlrd.open_workbook(file_contents=rr.build_risk_register(
            [("First Time Experience/Customer / Vendor Dependencies", "d")])).sheet_by_name("Risk")
        assert sheet.cell_value(1, 3) == "First Time Experience/Customer / Vendor Dependencies"
        assert rr.canonical_category("First Time Experience/Customer / Vendor Dependencies") is None   # what the SOW tool uses

    def test_the_document_generator_builds_the_smart_base_file_from_the_template(self):
        from backend.ai.personas.quality.risk_assessment import tools as _tools  # noqa: F401 - registers the template
        from backend.infrastructure.document_generator.xls_generator import build_xls_document

        rows = [rp.ResultRow("Engineering Lifecycle", "p", "", rp.SOURCE_PROFILING, "Engineering Lifecycle"),
                rp.ResultRow("Transition", "s", "Section 1", rp.SOURCE_SOW, "Transition")]
        data, mime, filename = build_xls_document(rp.render_register_markdown(rows), rp.SMART_BASE_TITLE)
        book = xlrd.open_workbook(file_contents=data)
        assert (mime, filename) == ("application/vnd.ms-excel", "Download link in Smart Base Format.xls")
        assert book.sheet_names()[:2] == ["Risk", "LOV_Risk"]
        assert [book.sheet_by_name("Risk").row_values(r)[3:5] for r in (1, 2)] == [["Engineering Lifecycle", "p"], ["Transition", "s"]]
        # every other report is still a plain workbook
        other = xlrd.open_workbook(file_contents=build_xls_document("| a | b |\n|---|---|\n| 1 | 2 |", "Other")[0])
        assert other.sheet_names() == ["Other"]

    def test_macro_workbooks_are_recognised_for_download_only(self):
        from backend.infrastructure.document_generator.xls_template import is_macro_workbook

        assert is_macro_workbook(_register_template())
        assert not is_macro_workbook(_xls_bytes({"Scope Complexity": [("a", "b")]}))   # a plain .xls
        assert not is_macro_workbook(_workbook_bytes())                                 # a plain .xlsx
        assert not is_macro_workbook(b"not a workbook")


class TestSowCategories:
    async def test_categories_outside_the_register_are_rejected_with_the_list(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        await tools.risk_read_input_file()
        bad = ("| Risk Category | Risk Description | Impact | SOW Clause / Evidence |\n|---|---|---|---|\n"
               "| Scope Ambiguity | x | y | Section 1 |\n| Transition | y | z | Section 2 |")
        result = await tools.risk_generate_sow_result(bad)
        assert result.startswith("SOW_TABLE_REJECTED") and "Scope Ambiguity" in result
        assert "Contract / SOW related" in result and "Transition;" not in result.split("list:")[1].split(".")[0]
        assert rp.ROLE_SOW not in tools._results

    async def test_category_spelling_is_normalised_to_the_register(self, make_tools):
        tools = make_tools([SOW], docs=SOW_DOCS)
        await tools.risk_read_input_file()
        table = ("| Risk Category | Risk Description | Impact | SOW Clause / Evidence |\n|---|---|---|---|\n"
                 "| contract/sow related | x | y | Section 1 |")
        assert (await tools.risk_generate_sow_result(table)).startswith("SOW_RESULT_READY")
        row = tools._results[rp.ROLE_SOW][0]
        assert (row.category, row.register_category) == ("Contract / SOW related", "Contract / SOW related")

    async def test_a_missing_template_fails_cleanly(self, make_tools):
        from backend.ai.personas.quality.risk_assessment import risk_register as rr

        tools = make_tools([SOW], docs=SOW_DOCS)
        await tools.risk_read_input_file()
        with patch.object(rr, "TEMPLATE_PATH", rr.TEMPLATE_PATH.with_name("missing.xls")):
            result = await tools.risk_generate_sow_result(GOOD_SOW_TABLE)
        assert result.startswith("SOW_RESULT_FAILED") and "template" in result
        assert rp.ROLE_SOW not in tools._results

    async def test_the_instructions_list_the_categories_only_when_a_sow_is_attached(self, make_tools):
        for files, listed in (([SOW], True), ([PROFILING, SOW], True), ([PROFILING], False), ([], False)):
            tools = make_tools(files)
            await tools.resolve_scope()
            block = tools.request_context_block()
            assert ("Customer / Vendor Dependencies" in block) is listed
            assert block.count("--None--") == (1 if listed else 0)       # only in "never --None--"

    def test_required_actions_category_rule(self):
        text = sc.required_actions_text(False, True, REGISTER_CATEGORIES)
        assert "MUST be exactly one of these Risk register categories" in text and "Transition" in text
        assert "Risk register categories" not in sc.required_actions_text(True, False, REGISTER_CATEGORIES)
        assert "Risk register categories" not in sc.required_actions_text(False, True)    # no list → no rule

    def test_prompt_describes_the_four_column_sow_table_and_the_published_results(self):
        from backend.ai.personas.quality.risk_assessment.agent import RISK_ASSESSMENT_AGENT_CONFIG

        prompt = RISK_ASSESSMENT_AGENT_CONFIG["agent_instructions"]
        assert "| Risk Category | Risk Description | Impact | SOW Clause / Evidence |" in prompt
        assert "This will result in" in prompt and 'Section 2.3 : "' in prompt
        assert "Download link in Smart Base Format.xls" in prompt
        assert "Never write a results table" in prompt


class TestPublishing:
    """finalize_reply: one results table (Project Profiling first, then SOW) and one Smart Base file."""

    async def _both(self, make_tools, **kwargs):
        tools = make_tools([PROFILING, SOW], docs=SOW_DOCS, **kwargs)
        await tools.risk_read_input_file()
        await tools.risk_generate_sow_result(GOOD_SOW_TABLE)       # SOW first: the table order must not depend on it
        await tools.risk_generate_profiling_result()
        return tools

    async def test_one_table_profiling_first_then_sow_and_one_smart_base_file(self, make_tools):
        tools = await self._both(make_tools)
        table, payloads = await tools.finalize_reply()
        lines = table.splitlines()
        assert lines[0] == "| Risk Category | Risk Description | SOW Clause / Evidence | Source |" and len(lines) == 2 + 5
        assert [l.rstrip(" |").rsplit("|", 1)[-1].strip() for l in lines[2:]] == ["Project Profiling"] * 3 + ["SOW"] * 2
        assert lines[2].startswith("| First Time Experience/Customer / Vendor Dependencies | Team spread")
        assert "|  | Project Profiling |" in lines[2]                                   # no evidence for profiling
        assert 'This will result in reduced margin in the first quarter. | Section 7.2 : "Service credits' in lines[5]
        assert [c["title"] for c in tools.calls] == [rp.SMART_BASE_TITLE] and len(payloads) == 1
        register = tools.calls[0]["content"].splitlines()
        assert register[0] == "| Risk Category | Risk Description |"
        assert register[2].startswith("| First Time Experience/Customer / Vendor Dependencies | Team spread")  # as in the table
        assert json.loads(payloads[0])["__document_ready__"] is True

    async def test_published_once(self, make_tools):
        tools = await self._both(make_tools)
        await tools.finalize_reply()
        assert await tools.finalize_reply() == ("", []) and len(tools.calls) == 1

    async def test_nothing_analysed_publishes_nothing(self, make_tools):
        tools = make_tools([PROFILING, SOW], docs=SOW_DOCS)
        assert await tools.finalize_reply() == ("", []) and tools.calls == []

    async def test_a_failed_file_still_shows_the_table_with_a_note(self, make_tools):
        tools = await self._both(make_tools, generator="fail")
        table, payloads = await tools.finalize_reply()
        assert payloads == [] and "Smart Base file could not be created" in table and "| Source |" in table

    async def test_without_a_generator_the_table_is_still_shown(self, make_tools):
        tools = await self._both(make_tools, generator="none")
        table, payloads = await tools.finalize_reply()
        assert payloads == [] and table.count("\n") == 6

    async def test_end_to_end_the_real_smart_base_file_holds_every_risk_in_order(self, make_tools):
        from backend.infrastructure.document_generator.xls_generator import build_xls_document

        tools = await self._both(make_tools)
        await tools.finalize_reply()
        data, _, filename = build_xls_document(tools.calls[0]["content"], tools.calls[0]["title"])
        sheet = xlrd.open_workbook(file_contents=data).sheet_by_name("Risk")
        assert filename == "Download link in Smart Base Format.xls" and sheet.nrows == 1 + 5 and sheet.ncols == 22
        assert [sheet.cell_value(r, 3) for r in range(1, 6)] == [
            "First Time Experience/Customer / Vendor Dependencies", "Engineering Lifecycle", "Engineering Lifecycle",
            "Contract / SOW related", "Customer / Vendor Dependencies"]
        assert sheet.cell_value(4, 4).endswith("This will result in reduced margin in the first quarter.")
        assert all(v == "" for r in range(1, 6) for c, v in enumerate(sheet.row_values(r)) if c not in (3, 4))

    async def test_the_agent_hands_the_hook_to_the_chat_service(self):
        from contextlib import ExitStack

        from backend.ai.personas.quality.risk_assessment import agent as agent_module
        from backend.ai.personas.quality.risk_assessment import tools as tools_module

        with ExitStack() as stack:
            connector_cls = stack.enter_context(patch.object(tools_module, "AzureAISearchConnector"))
            stack.enter_context(patch.object(agent_module, "FoundryChatClient"))
            agent_cls = stack.enter_context(patch.object(agent_module, "Agent"))
            connector_cls.return_value.index_name = "idx"
            await agent_module.get_risk_assessment_agent(credentials=MagicMock(), user_access_token="t",
                                                         conversation_id=CONVERSATION_ID, request_files=[PROFILING])
        hook = agent_cls.call_args.kwargs["additional_properties"]["finalize_reply"]
        assert callable(hook) and hook.__name__ == "finalize_reply"


# ─── scripts/audit_project_profiling.py ──────────────────────────────────────

class TestAuditScript:
    def test_explains_the_analysis_of_a_workbook_offline(self):
        import contextlib
        import importlib.util
        import tempfile
        from pathlib import Path

        script = Path(rp.__file__).resolve().parents[5] / "scripts" / "audit_project_profiling.py"
        spec = importlib.util.spec_from_file_location("audit_project_profiling", script)
        audit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(audit)

        path = Path(tempfile.mkdtemp()) / "Project Profiling.xlsx"
        path.write_bytes(_workbook_bytes())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert audit.main(["audit", str(path)]) == 0
        text = out.getvalue()
        assert "Parameters read   : 20" in text and "Distinct values   : 17, of which 4 are Risk Modelling conditions" in text
        assert "Matched risks     : 3" in text
        for row in (107, 141, 142):
            assert f"Risk_Modelling.xlsx row {row}:" in text
        assert "Spelling differences" not in text

    def test_without_a_path_it_prints_the_usage(self):
        import contextlib
        import importlib.util
        from pathlib import Path

        script = Path(rp.__file__).resolve().parents[5] / "scripts" / "audit_project_profiling.py"
        spec = importlib.util.spec_from_file_location("audit_project_profiling", script)
        audit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(audit)
        with contextlib.redirect_stdout(io.StringIO()):
            assert audit.main(["audit"]) == 2


# ─── QueryService.set_request_files ──────────────────────────────────────────

class TestSetRequestFiles:
    def _service(self):
        from backend.domains.chat.query_service import QueryService

        return QueryService(MagicMock())

    def test_defaults_to_unknown(self):
        assert self._service().request_files is None

    def test_frontend_shape(self):
        svc = self._service()
        svc.set_request_files([{"id": PROFILING_ID, "name": "Project Profiling.xlsx"}])
        assert svc.request_files == [{"id": PROFILING_ID, "name": "Project Profiling.xlsx"}]

    def test_persisted_shape_duplicates_and_invalid_entries(self):
        svc = self._service()
        svc.set_request_files([
            {"file_id": SOW_ID, "file_name": "Sample SOW.pdf"},
            {"id": SOW_ID, "name": "Sample SOW.pdf"},          # duplicate
            {"id": "nope", "name": "bad"},                      # invalid id
            "garbage",
        ])
        assert svc.request_files == [{"id": SOW_ID, "name": "Sample SOW.pdf"}]

    def test_empty_list_means_nothing_attached_and_none_means_unknown(self):
        svc = self._service()
        svc.set_request_files([])
        assert svc.request_files == []
        svc.set_request_files(None)
        assert svc.request_files is None

    def test_edit_and_regenerate_flag_the_last_turn_as_replaced(self):
        svc = self._service()
        assert svc.request_replaces_last_turn is False
        svc.set_request_files([{"id": PROFILING_ID, "name": "Project Profiling.xlsx"}], replaces_last_turn=True)
        assert svc.request_replaces_last_turn is True
        svc.set_request_files(None)                      # a plain new message resets it
        assert svc.request_replaces_last_turn is False
