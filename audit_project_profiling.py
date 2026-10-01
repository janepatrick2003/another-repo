"""
Explain a Project Profiling workbook: which parameter values were read, which of them are Risk Modelling conditions
and which risks they produce — the same deterministic analysis the agent runs, printed step by step.

Read-only and offline: it loads only risk_assessment/profiling.py and the local Risk_Modelling.xlsx. No application,
no database, no Azure, no network, no .env.

    python scripts/audit_project_profiling.py "Project Profiling.xlsx"
"""

import importlib.util
import sys
from pathlib import Path

PROFILING = (
    Path(__file__).resolve().parent.parent / "backend" / "ai" / "personas" / "quality" / "risk_assessment" / "profiling.py"
)


def load_profiling():
    """profiling.py by path, so that nothing else of the application is imported."""
    spec = importlib.util.spec_from_file_location("risk_assessment_profiling", PROFILING)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up in sys.modules
    spec.loader.exec_module(module)
    return module


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    path = Path(argv[1])
    rp = load_profiling()

    workbook = rp.read_profiling_workbook(path.read_bytes(), path.name)
    analysis = rp.analyse_profile(workbook.values)
    conditions = rp.known_conditions()

    print(f"Workbook          : {path.name}")
    print(f"Sheets read       : {', '.join(workbook.sheets)}" + (f"   (not found: {', '.join(workbook.missing_sheets)})" if workbook.missing_sheets else ""))
    print(f"Parameters read   : {len(workbook.parameters)}  (Column C name -> Column D value; 'Remarks' rows skipped)")
    print(f"Distinct values   : {analysis.distinct_values}, of which {analysis.condition_values} are Risk Modelling conditions")
    print()
    print("  # | sheet / row                  | parameter -> value")
    for number, p in enumerate(workbook.parameters, start=1):
        mark = "*" if rp.condition_key(p.value) in conditions else " "
        print(f"{number:3d} {mark}| {p.sheet[:20]:20s} r{p.row:<4d} | {p.name[:45]} -> {p.value[:70]}")
    print("  (* = the value is a Category / Sub-category of Risk_Modelling.xlsx)")
    print()
    print(f"Matched risks     : {len(analysis.risks)}  (a risk applies only when BOTH of its conditions are values of the workbook)")
    for rule in analysis.risks:
        print(f"  Risk_Modelling.xlsx row {rule.row}: [{rule.category}] + [{rule.sub_category}]  ({rule.impact})")
    if analysis.near_misses:
        print()
        print("Spelling differences (NOT matched — fix the template or Risk_Modelling.xlsx if they should be):")
        for value, condition in analysis.near_misses:
            print(f"  workbook: {value!r}\n  KB      : {condition!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
