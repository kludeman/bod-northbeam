"""verify_calc must catch a wrong number, a broken link, and a gap nobody approved, and must stay independent of calc."""
import copy
import csv
import json
import re
from decimal import Decimal as D
from pathlib import Path

import pytest

from src import calc, verify_calc
from test_calc import MAPPING, EFFECTS, BILL_COLS, CRM_COLS, GL_COLS, real_calc, snap, synthetic  # noqa: F401

SRC = Path(__file__).resolve().parent.parent / "src"


def write_csvs(d, frames):
    for name, key in (("gl_export.csv", "gl"), ("billing_invoices.csv", "billing"), ("crm_opportunities.csv", "crm")):
        frames[key].to_csv(d / name, index=False)
    (d / "target_kpis.md").write_text("Open pipeline divided by the Q1 2027 new bookings target of $3,500,000. Reported once.\n")


@pytest.fixture
def world(tmp_path):
    data_dir, run_dir = tmp_path / "data", tmp_path / "run"
    data_dir.mkdir(); run_dir.mkdir()
    f, s = synthetic(), snap()
    write_csvs(data_dir, f)
    res = calc.compute(f, s, ["O1"])
    calc.write_outputs(run_dir, res, {"run_id": "r", "approved_by": "t", "approved_at": "n", "approval_sha256": "x", "inputs": {}, "pull_date": "p"})
    return data_dir, run_dir, s


def load(run_dir):
    return json.loads((run_dir / "kpi_results.json").read_text()), list(csv.DictReader(open(run_dir / "lineage.csv")))


def test_calc_and_the_independent_check_agree_on_the_synthetic_data(world):
    data_dir, run_dir, s = world
    rep = verify_calc.verify_run(run_dir, data_dir, s)
    assert rep["problems"] == [] and rep["verdict"] == "findings"                     # Dec's gap is not covered by an approved decision
    assert rep["checks"]["records_recomputed"] == len(load(run_dir)[0]["records"])
    assert {g["month"] for g in rep["reconciliation_gaps"]} == {"2025-12", "2026-01"}
    jan = [g for g in rep["reconciliation_gaps"] if g["month"] == "2026-01"][0]
    assert jan["unexplained"] == [("invoice_without_gl_line_in_month", ["INV-5"])]     # JE3 is accepted, INV-5 has no GL line
    assert (run_dir / "verify_calc_report.json").exists()


def test_a_gap_fully_covered_by_the_approval_passes(tmp_path):
    f = synthetic()
    f["gl"] = f["gl"][f["gl"].entry_id != "JE2"].copy()                                # Dec: only invoices without GL lines remain
    d, r = tmp_path / "d", tmp_path / "r"
    d.mkdir(); r.mkdir()
    s = snap(gl_revenue_lines_without_invoice=["JE3"])
    f["billing"] = f["billing"][f["billing"].invoice_id.isin(["INV-1"])].copy()
    f["gl"] = f["gl"][f["gl"].entry_id.isin(["JE1", "JE3", "JE4", "JE5", "JE6", "JE7", "JE8"])].copy()
    write_csvs(d, f)
    calc.write_outputs(r, calc.compute(f, s, []), {"run_id": "r", "approved_by": "t", "approved_at": "n", "approval_sha256": "x", "inputs": {}, "pull_date": "p"})
    rep = verify_calc.verify_run(r, d, snap(paid_without_paid_date_invoices=[]))
    assert rep["verdict"] == "pass" and [g["month"] for g in rep["reconciliation_gaps"]] == ["2026-01"]    # JE3 only, and it is accepted


def tamper(world, fn):
    data_dir, run_dir, s = world
    res, lin = load(run_dir)
    fn(res, lin)
    return verify_calc.check(data_dir, s, res, lin)


def rec(res, kid):
    return [r for r in res["records"] if r["kpi_id"] == kid][0]


@pytest.mark.parametrize("sup", [{"gl": [], "billing": [], "crm": ["O1"]}, {"gl": [], "billing": ["INV-5"], "crm": []}, {"gl": ["JE4"], "billing": [], "crm": []}])
def test_the_independent_check_applies_suppressions_on_its_own_and_agrees(tmp_path, sup):
    f = synthetic()
    s = snap(suppressed_rows=sup, gl_excluded_entries=sorted({"JE7"} | set(sup["gl"])))
    d, r = tmp_path / "d", tmp_path / "r"
    d.mkdir(); r.mkdir()
    write_csvs(d, f)
    calc.write_outputs(r, calc.compute(f, s, []), {"run_id": "r", "approved_by": "t", "approved_at": "n", "approval_sha256": "x", "inputs": {}, "pull_date": "p"})
    rep = verify_calc.check(d, s, json.loads((r / "kpi_results.json").read_text()), list(csv.DictReader(open(r / "lineage.csv"))))
    assert rep["problems"] == []                                                             # two separate implementations agree
    forgot = verify_calc.check(d, snap(), json.loads((r / "kpi_results.json").read_text()), list(csv.DictReader(open(r / "lineage.csv"))))
    assert forgot["verdict"] == "mismatch"                                                   # and ignoring the suppression is caught


def test_a_changed_value_is_caught_by_link_1_and_by_the_recompute(world):
    rep = tamper(world, lambda res, lin: rec(res, "gross_margin_pct|2025-12|").update(value="0.5"))
    assert rep["verdict"] == "mismatch"
    assert any(p.startswith("link1 gross_margin_pct|2025-12|") for p in rep["problems"])
    assert any(p.startswith("recompute gross_margin_pct|2025-12|.value") for p in rep["problems"])


def test_a_numerator_that_does_not_equal_its_rows_is_caught_by_link_2(world):
    rep = tamper(world, lambda res, lin: rec(res, "revenue|2025-12|").update(numerator="2101.00", value="2101.00"))
    assert any(p.startswith("link2 revenue|2025-12|") for p in rep["problems"]) and rep["verdict"] == "mismatch"


def test_a_deleted_lineage_row_is_caught(world):
    def drop(res, lin):
        i = next(i for i, l in enumerate(lin) if l["kpi_id"] == "revenue|2025-12|" and l["row_id"] == "INV-2")
        del lin[i]
    rep = tamper(world, drop)
    assert any(p.startswith("link2 revenue|2025-12|") for p in rep["problems"])


def test_a_lineage_row_whose_amount_differs_from_the_source_is_caught_by_link_3(world):
    def bump(res, lin):
        next(l for l in lin if l["kpi_id"] == "revenue|2025-12|" and l["row_id"] == "INV-2")["amount"] = "401.00"
    rep = tamper(world, bump)
    assert any(p.startswith("link3") and "INV-2" in p and "401.00" in p for p in rep["problems"])


def test_a_lineage_row_that_is_not_in_the_source_is_caught_by_link_3(world):
    def ghost(res, lin):
        next(l for l in lin if l["kpi_id"] == "revenue|2025-12|" and l["row_id"] == "INV-2").update(row_id="INV-999")
    rep = tamper(world, ghost)
    assert any("INV-999" in p and "does not exist" in p for p in rep["problems"])


def test_a_wrong_target_is_caught(world):
    def t(res, lin):
        next(l for l in lin if l["source"] == "target_kpis.md")["amount"] = "3000000"
    assert any("target" in p for p in tamper(world, t)["problems"])


def test_a_mismatch_raises_so_the_orchestrator_escalates_it_as_a_bug(world):
    data_dir, run_dir, s = world
    res, _ = load(run_dir)
    rec(res, "revenue|TTM|").update(value="1.00", numerator="1.00")
    (run_dir / "kpi_results.json").write_text(json.dumps(res))
    with pytest.raises(verify_calc.CalcMismatch):
        verify_calc.verify_run(run_dir, data_dir, s)
    assert json.loads((run_dir / "verify_calc_report.json").read_text())["verdict"] == "mismatch"      # the evidence is kept


def test_the_check_is_independent_of_calc():
    src = (SRC / "verify_calc.py").read_text()
    imports = re.findall(r"^\s*(?:import|from)\s+([\w.]+)", src, re.M)
    assert not {"calc", "data", "pandas", "profiler", "approval", "mapper", "verifier"} & set(imports), imports


def test_real_data_calc_and_the_independent_check_agree(real_calc, tmp_path):
    res, s = real_calc
    data_dir = Path(__file__).resolve().parent.parent / "data"
    run_dir = tmp_path / "r"
    run_dir.mkdir()
    calc.write_outputs(run_dir, res, {"run_id": "r", "approved_by": "t", "approved_at": "n", "approval_sha256": "x", "inputs": {}, "pull_date": "p"})
    rep = verify_calc.verify_run(run_dir, data_dir, s)
    assert rep["problems"] == [] and rep["verdict"] == "pass"
    assert [g["month"] for g in rep["reconciliation_gaps"]] == ["2026-08"] and rep["reconciliation_gaps"][0]["unexplained"] == []
    assert rep["checks"]["lineage_rows_checked_link3"] == len(res["lineage"]) > 5000
