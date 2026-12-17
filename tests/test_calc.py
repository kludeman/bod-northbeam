"""Calc tests.

Part 1 uses a tiny synthetic dataset where every expected number is worked out by hand in the comments.
Part 2 runs the real data under an approval made by test code on a temp copy. That approval is not Keith's
decisions and its numbers are not the baseline; the real run is signed only by the person (D37).
"""
import copy
import csv
import json
from decimal import Decimal as D
from pathlib import Path

import pandas as pd
import pytest

from src import approval, calc, data, orchestrator, profiler
from test_approval import answer
from test_mapper_approval import full_proposal

DATA = Path(__file__).resolve().parent.parent / "data"


def frame(cols, rows):
    return pd.DataFrame(rows, columns=cols, dtype=str)


GL_COLS = ["entry_id", "date", "account", "description", "debit", "credit"]
BILL_COLS = ["invoice_id", "customer", "invoice_date", "amount", "status", "paid_date"]
CRM_COLS = ["opp_id", "account", "stage", "amount", "close_date", "owner", "notes"]

MAPPING = {"REV": {"bucket": "revenue", "sub_bucket": "services_revenue"},
           "COGS": {"bucket": "cost_of_delivery", "sub_bucket": "delivery_payroll"},
           "OPEX": {"bucket": "operating_expense", "sub_bucket": "rent"},
           "DA": {"bucket": "excluded_from_ebitda", "sub_bucket": "depreciation_amortization"},
           "INT": {"bucket": "excluded_from_ebitda", "sub_bucket": "interest"}}


def synthetic():
    gl = frame(GL_COLS, [
        ["JE1", "2025-12-20", "REV", "Invoice INV-1 A", "", "1000"],
        ["JE2", "2025-12-21", "REV", "Invoice INV-2 B", "", "500"],            # invoice is 400: +100
        ["JE3", "2026-01-05", "REV", "Accrual, contract pending", "", "300"],  # no invoice reference
        ["JE4", "2025-12-22", "COGS", "Delivery payroll", "400", ""],
        ["JE5", "2025-12-22", "OPEX", "Office rent", "200", ""],
        ["JE6", "2025-12-23", "DA", "Depreciation", "50", ""],
        ["JE7", "2025-12-22", "OPEX", "Office rent", "200", ""],               # a duplicate the person dropped
        ["JE8", "2026-01-10", "INT", "Interest", "20", ""]])
    bill = frame(BILL_COLS, [
        ["INV-1", "A", "2025-12-15", "1000.00", "paid", "2026-01-10"],
        ["INV-2", "B", "2025-12-15", "400.00", "open", ""],
        ["INV-3", "C", "2025-12-16", "700.00", "paid", ""],                   # paid, no paid date
        ["INV-4", "A", "2026-01-03", "250.00", "void", ""],
        ["INV-5", "A2", "2026-01-04", "100.00", "open", ""]])                 # A2 is merged into A
    crm = frame(CRM_COLS, [
        ["O1", "x", "Prospecting", "100", "2027-01-15", "o", ""], ["O2", "x", "Negotiation", "200", "2027-03-31", "o", ""],
        ["O3", "x", "Proposal", "50", "2027-04-01", "o", ""], ["O4", "x", "Closed Won", "999", "2027-02-01", "o", ""],
        ["O5", "x", "Closed Lost", "5", "2027-02-01", "o", ""], ["O6", "x", "Discovery", "40", "2026-12-30", "o", ""]])
    return {"gl": gl, "billing": bill, "crm": crm}


EFFECTS = {"date_reading": "US_month_day_year", "gl_date_overrides": {}, "gl_excluded_entries": ["JE7"],
           "customer_aliases": {"A2": "A"}, "crm_aliases": {}, "dso_headline": "exclude_from_receivables", "dso_both_ways": True,
           "paid_date_overrides": {}, "paid_without_paid_date_invoices": ["INV-3"],
           "gl_revenue_line_treatment": "reconciling_item", "gl_revenue_lines_without_invoice": ["JE3"]}


def snap(**eff):
    return {"mapping": copy.deepcopy(MAPPING), "effects": {**copy.deepcopy(EFFECTS), **eff}}


def get(res, kpi, period, variant=""):
    return [r for r in res["records"] if (r["kpi"], r["period"], r["variant"]) == (kpi, period, variant)][0]


@pytest.fixture(scope="module")
def syn():
    return calc.compute(synthetic(), snap(), quarantined_rows=["O1"])


# ------------------------------------------------------------------ revenue, reconciliation
def test_revenue_is_invoice_based_and_leaves_void_out(syn):
    dec_, jan = get(syn, "revenue", "2025-12"), get(syn, "revenue", "2026-01")
    assert dec_["value"] == D("2100.00") and dec_["numerator"] == D("2100.00")     # 1000 + 400 + 700
    assert jan["value"] == D("100.00")                                              # INV-4 is void, INV-5 counts
    assert get(syn, "revenue", "TTM")["value"] == D("2200.00")
    assert "invoice_based_not_recognition_based" in dec_["flags"]


def test_reconciliation_explains_every_dollar_of_the_gap(syn):
    dec_ = get(syn, "gl_billing_reconciliation", "2025-12")["extra"]
    assert (dec_["gl_revenue"], dec_["billing_revenue"], dec_["difference"], dec_["status"]) == (D("1500"), D("2100.00"), D("-600.00"), "gap")
    kinds = {i["kind"]: i for i in dec_["items"]}
    assert kinds["amount_difference"]["amount"] == D("100") and kinds["amount_difference"]["rows"][0] == "INV-2"          # GL 500 vs invoice 400
    assert kinds["invoice_without_gl_line_in_month"]["amount"] == D("-700.00") and kinds["invoice_without_gl_line_in_month"]["rows"] == ["INV-3"]
    assert sum(i["amount"] for i in dec_["items"]) == dec_["difference"]
    jan = get(syn, "gl_billing_reconciliation", "2026-01")["extra"]
    assert jan["difference"] == D("200.00") and jan["status"] == "gap"
    accrual = [i for i in jan["items"] if i["kind"] == "gl_line_without_invoice_reference"][0]
    assert accrual["amount"] == D("300") and accrual["rows"] == ["JE3"] and accrual["accepted_by_approval"] is True


def test_exclude_from_gl_side_removes_the_line_and_says_so():
    res = calc.compute(synthetic(), snap(gl_revenue_line_treatment="exclude_from_gl_side"))
    jan = get(res, "gl_billing_reconciliation", "2026-01")["extra"]
    assert jan["gl_revenue"] == D("0") and jan["difference"] == D("-100.00")
    assert jan["applied_gl_side_adjustments"][0]["amount"] == D("-300")
    assert not [i for i in jan["items"] if i["kind"] == "gl_line_without_invoice_reference"]


def test_a_month_inside_tolerance_ties():
    f = synthetic()
    f["gl"] = frame(GL_COLS, [["JE1", "2025-12-20", "REV", "Invoice INV-1 A", "", "1000.50"]])
    f["billing"] = frame(BILL_COLS, [["INV-1", "A", "2025-12-15", "1000.00", "paid", "2026-01-10"]])
    r = get(calc.compute(f, snap(gl_excluded_entries=[], paid_without_paid_date_invoices=[], dso_both_ways=False, dso_headline=None,
                                 gl_revenue_lines_without_invoice=[])), "gl_billing_reconciliation", "2025-12")
    assert r["extra"]["difference"] == D("0.50") and r["extra"]["status"] == "ties"


# ------------------------------------------------------------------ margin, EBITDA, bridge
def test_gross_margin_and_ebitda_use_billing_revenue_and_gl_costs(syn):
    gm, eb = get(syn, "gross_margin_pct", "2025-12"), get(syn, "ebitda", "2025-12")
    assert gm["numerator"] == D("1700.00") and gm["denominator"] == D("2100.00") and gm["value"] == D("1700.00") / D("2100.00")
    assert eb["value"] == D("1500.00")                                              # 2100 - 400 - 200; the dropped duplicate JE7 is not counted
    assert get(syn, "ebitda", "2026-01")["value"] == D("100.00")                    # no costs but interest, which is excluded


def test_bridge_ties_to_total_gl_expense_with_the_duplicate_shown(syn):
    b = get(syn, "gl_expense_bridge", "2025-12")
    as_exported = sum((l["amount"] for l in syn["lineage"] if l["kpi_id"] == b["kpi_id"] and l["role"] == "numerator"), D(0))
    assert as_exported == D("850") and b["adjustments"][0]["amount"] == D("-200") and b["adjustments"][0]["row_ids"] == ["JE7"]
    assert b["numerator"] == D("650") and b["value"] == D("650")        # as exported 850, less the dropped duplicate 200
    c = b["extra"]["components"]
    assert (c["cost_of_delivery"], c["operating_expense"], c["depreciation_amortization"]) == (D("400"), D("200"), D("50"))
    assert b["extra"]["identity_holds"] and b["extra"]["ebitda_excludes"] == D("50")
    t = get(syn, "gl_expense_bridge", "TTM")
    assert t["value"] == D("670") and t["extra"]["components"]["interest"] == D("20") and t["extra"]["identity_holds"]


def test_unmapped_label_or_bad_date_stops_calc():
    f = synthetic()
    bad = copy.deepcopy(f)
    bad["gl"].loc[0, "account"] = "NEW LABEL"
    with pytest.raises(calc.CalcError, match="not in the approved mapping"):
        calc.compute(bad, snap())
    bad = copy.deepcopy(f)
    bad["gl"].loc[3, "date"] = "13/05/2026"                                          # D38: day-first does not convert
    with pytest.raises(calc.CalcError, match="no approved override"):
        calc.compute(bad, snap())
    ok = calc.compute(bad, snap(gl_date_overrides={"JE4": "2025-12-22"}))            # the person supplied a valid date
    assert get(ok, "ebitda", "2025-12")["value"] == D("1500.00")


# ------------------------------------------------------------------ DSO
def test_dso_is_reported_both_ways_with_a_chosen_headline(syn):
    ex, un = get(syn, "dso", "2025-12", "excluded_from_receivables"), get(syn, "dso", "2025-12", "treated_as_unpaid")
    assert ex["numerator"] == D("1400.00") and ex["denominator"] == D("2100.00") and ex["multiplier"] == 31
    assert ex["value"] == D("1400.00") / D("2100.00") * 31                           # INV-1 (paid after month end) + INV-2; INV-3 left out
    assert un["numerator"] == D("2100.00") and un["value"] == D(31)
    assert ex["headline"] is True and un["headline"] is False
    jan = get(syn, "dso", "2026-01", "excluded_from_receivables")
    assert jan["numerator"] == D("500.00") and jan["value"] == D("500.00") / D("100.00") * 31   # INV-1 paid 01-10 is out; INV-2, INV-5


def test_dso_headline_follows_the_approval():
    res = calc.compute(synthetic(), snap(dso_headline="treat_as_unpaid"))
    assert get(res, "dso", "2025-12", "treated_as_unpaid")["headline"] and not get(res, "dso", "2025-12", "excluded_from_receivables")["headline"]


def test_entered_paid_dates_give_one_dso_marked_human_supplied():
    res = calc.compute(synthetic(), snap(dso_both_ways=False, dso_headline="paid_dates_entered", paid_date_overrides={"INV-3": "2026-01-20"}))
    assert {r["variant"] for r in res["records"] if r["kpi"] == "dso"} == {"paid_dates_entered"}
    dec_ = get(res, "dso", "2025-12", "paid_dates_entered")
    assert dec_["numerator"] == D("2100.00") and "includes_human_supplied_paid_dates" in dec_["flags"]
    assert get(res, "dso", "2026-01", "paid_dates_entered")["numerator"] == D("500.00")      # INV-3 paid 2026-01-20, before month end


def test_paid_invoice_without_a_date_that_the_approval_does_not_cover_stops_calc():
    with pytest.raises(calc.CalcError, match="does not cover"):
        calc.compute(synthetic(), snap(paid_without_paid_date_invoices=[]))


def test_partial_history_comes_from_the_computed_payment_lag(syn):
    p = syn["dso_partial_history"]
    assert p["payment_lag_days"]["p90"] == 26 and p["first_invoice_date"] == "2025-12-15"      # INV-1: 12-15 to 01-10
    assert p["flagged_months"] == ["2025-12"]                                                  # Dec end is 16 days in; Jan end is 47
    assert p["agrees_with_keith"] is False and p["keith_expected"] == ["2025-12", "2026-01"]
    assert "partial_history" in get(syn, "dso", "2025-12", "treated_as_unpaid")["flags"]
    assert "partial_history" not in get(syn, "dso", "2026-01", "treated_as_unpaid")["flags"]


# ------------------------------------------------------------------ concentration, pipeline
def test_top10_takes_ten_of_eleven_customers():
    f = synthetic()
    f["billing"] = frame(BILL_COLS, [[f"INV-{i}", f"C{i}", "2026-01-05", f"{i * 100}.00", "open", ""] for i in range(1, 12)])
    res = calc.compute(f, snap(customer_aliases={}, paid_without_paid_date_invoices=[], dso_both_ways=False, dso_headline=None))
    t = get(res, "top10_concentration", "TTM")
    assert t["numerator"] == D("6500.00") and t["denominator"] == D("6600.00") and t["value"] == D("6500") / D("6600")   # all but the smallest (100)
    assert [c["customer"] for c in t["extra"]["customers"]][:2] == ["C11", "C10"]


def test_no_paid_invoices_means_no_lag_so_every_month_is_flagged():
    f = synthetic()
    f["billing"] = frame(BILL_COLS, [["INV-2", "B", "2025-12-15", "400.00", "open", ""]])
    res = calc.compute(f, snap(paid_without_paid_date_invoices=[], dso_both_ways=False, dso_headline=None, customer_aliases={}))
    p = res["dso_partial_history"]
    assert p["payment_lag_days"]["p90"] is None and len(p["flagged_months"]) == 12 and "no lag can be computed" in p["rule"]


def test_a_suppressed_opportunity_leaves_pipeline_coverage_and_is_listed():
    res = calc.compute(synthetic(), snap(suppressed_rows={"gl": [], "billing": [], "crm": ["O1"]}), quarantined_rows=["O1"])
    p = get(res, "pipeline_coverage", "Q1-2027")
    assert p["numerator"] == D("200") and p["extra"]["breakdown"]["included"]["ids"] == ["O2"]
    assert p["extra"]["breakdown"]["excluded_suppressed_by_approval"]["ids"] == ["O1"]
    assert sum(v["count"] for v in p["extra"]["breakdown"].values()) == 6                    # every row is still accounted for
    assert p["extra"]["memo_quarantined_rows_counted"] == [] and "includes_row_with_quarantined_text" not in p["flags"]
    assert {"flag": "rows_suppressed_by_approval", "rows": {"crm": ["O1"]}} in res["flags"]


def test_a_suppressed_invoice_is_not_revenue_or_receivable():
    res = calc.compute(synthetic(), snap(suppressed_rows={"gl": [], "billing": ["INV-2"], "crm": []}))
    assert get(res, "revenue", "2025-12")["value"] == D("1700.00")                           # 1000 + 700, INV-2 (400) gone
    assert get(res, "dso", "2025-12", "treated_as_unpaid")["numerator"] == D("1700.00")
    r = get(res, "gl_billing_reconciliation", "2025-12")["extra"]
    assert any(i["kind"] == "gl_line_invoice_not_in_billing" and "INV-2" in i["rows"] for i in r["items"])     # the GL line is now unexplained, and says so


def test_an_approval_signed_before_suppression_existed_still_calculates():
    s = snap()
    s["effects"].pop("suppressed_rows", None)
    assert get(calc.compute(synthetic(), s), "revenue", "2025-12")["value"] == D("2100.00")


def test_alias_merge_changes_the_ranking_and_is_listed(syn):
    t = get(syn, "top10_concentration", "TTM")
    assert t["extra"]["customers"][0] == {"rank": 1, "customer": "A", "revenue": D("1100.00"), "invoices": 2}   # A 1000 + A2 100
    assert t["adjustments"][0]["row_ids"] == ["INV-5"] and t["adjustments"][0]["amount"] == D(0)


def test_pipeline_lists_stages_and_every_excluded_group(syn):
    p = get(syn, "pipeline_coverage", "Q1-2027")
    assert p["numerator"] == D("300") and p["denominator"] == D("3500000") and p["value"] == D("300") / D("3500000")
    b = p["extra"]["breakdown"]
    assert b["included"]["ids"] == ["O1", "O2"] and b["excluded_open_closing_outside_Q1_2027"]["ids"] == ["O3", "O6"]
    assert b["excluded_closed_won"]["amount"] == D("999") and b["excluded_closed_lost"]["count"] == 1
    assert p["extra"]["stages_included"] == ["Prospecting", "Discovery", "Proposal", "Negotiation"]
    assert p["extra"]["memo_quarantined_rows_counted"] == [{"row_id": "O1", "amount": D("100")}]
    assert p["extra"]["memo_coverage_without_them"] == D("200") / D("3500000") and "includes_row_with_quarantined_text" in p["flags"]


# ------------------------------------------------------------------ traceability (D34), on the synthetic data
def test_every_record_equals_its_lineage_rows_plus_adjustments(syn):
    by = {}
    for l in syn["lineage"]:
        by.setdefault((l["kpi_id"], l["role"]), []).append(l["amount"])
    for r in syn["records"]:
        num = sum(by.get((r["kpi_id"], "numerator"), []), D(0)) + sum((a["amount"] for a in r["adjustments"]), D(0))
        assert num == r["numerator"], r["kpi_id"]
        den = sum(by.get((r["kpi_id"], "denominator"), []), D(0)) if r["denominator"] is not None else None
        assert den == r["denominator"], r["kpi_id"]
        if r["value"] is None:
            continue
        if r["formula"] == "num":
            want = num
        elif r["formula"] == "num-den":
            want = num - den
        else:
            want = num / den * (r["multiplier"] if r["formula"] == "num/den*mult" else 1)
        assert r["value"] == want, r["kpi_id"]


def test_lineage_rows_exist_in_the_sources_with_the_stated_amount(syn):
    f = synthetic()
    amt = {("billing", r.invoice_id): D(r.amount) for r in f["billing"].itertuples()}
    amt.update({("crm", r.opp_id): D(r.amount) for r in f["crm"].itertuples()})
    gl = {r.entry_id: D(r.debit or "0") - D(r.credit or "0") for r in f["gl"].itertuples()}
    for l in syn["lineage"]:
        if l["role"] == "adjustment" or l["source"] == "target_kpis.md":
            continue
        if l["source"] == "gl":
            assert l["row_id"] in gl and abs(l["amount"]) == abs(gl[l["row_id"]]), l
        else:
            assert l["amount"] == amt[(l["source"], l["row_id"])], l


def test_no_float_anywhere_in_the_results(syn):
    def walk(o):
        if isinstance(o, float):
            raise AssertionError(f"float in results: {o}")
        if isinstance(o, dict):
            [walk(v) for v in o.values()]
        elif isinstance(o, (list, tuple)):
            [walk(v) for v in o]
    walk(syn["records"])
    walk(syn["lineage"])


def test_outputs_are_written_with_exact_values(syn, tmp_path):
    meta = {"run_id": "r", "approved_by": "t", "approved_at": "now", "approval_sha256": "abc", "inputs": {}, "pull_date": "2026-12-05"}
    calc.write_outputs(tmp_path, syn, meta)
    out = json.loads((tmp_path / "kpi_results.json").read_text())
    assert out["meta"]["approval_sha256"] == "abc" and len(out["records"]) == len(syn["records"])
    assert [r["value"] for r in out["records"] if r["kpi_id"] == "gross_margin_pct|2025-12|"][0] == str(D("1700.00") / D("2100.00"))
    rows = list(csv.DictReader(open(tmp_path / "lineage.csv")))
    assert len(rows) == len(syn["lineage"]) and {"kpi_id", "role", "source", "row_id", "amount", "note"} <= set(rows[0])
    assert not (tmp_path / "kpi_summary.md").exists()                                                 # the readable report is report.py's job (D51)


# ------------------------------------------------------------------ real data under a test approval
REAL_MAP = {"4000 Services Revenue": ("revenue", "services_revenue"), "Professional Services Rev": ("revenue", "services_revenue"),
            "REV-SVC": ("revenue", "services_revenue"), "Revenue - Services": ("revenue", "services_revenue"), "Service Revenue": ("revenue", "services_revenue"),
            "5000 Delivery Payroll": ("cost_of_delivery", "delivery_payroll"), "COGS Salaries": ("cost_of_delivery", "delivery_payroll"),
            "Payroll - Delivery": ("cost_of_delivery", "delivery_payroll"), "5100 Subcontractors": ("cost_of_delivery", "subcontractors"),
            "Contract Labor - COGS": ("cost_of_delivery", "subcontractors"), "Subcontractor Costs": ("cost_of_delivery", "subcontractors"),
            "5200 Hosting": ("cost_of_delivery", "hosting"), "Cloud Hosting COGS": ("cost_of_delivery", "hosting"),
            "6000 S&M Payroll": ("operating_expense", "sales_marketing_payroll"), "Sales Salaries": ("operating_expense", "sales_marketing_payroll"),
            "6100 G&A Payroll": ("operating_expense", "ga_payroll"), "Admin Salaries": ("operating_expense", "ga_payroll"), "G&A - Wages": ("operating_expense", "ga_payroll"),
            "6200 Rent": ("operating_expense", "rent"), "Occupancy": ("operating_expense", "rent"), "Rent Expense": ("operating_expense", "rent"),
            "6300 Software": ("operating_expense", "software"), "SaaS Subscriptions": ("operating_expense", "software"), "Software & Tools": ("operating_expense", "software"),
            "6400 Marketing": ("operating_expense", "marketing"), "Mktg Programs": ("operating_expense", "marketing"),
            "6500 Travel": ("operating_expense", "travel"), "T&E": ("operating_expense", "travel"),
            "7000 Depreciation & Amortization": ("excluded_from_ebitda", "depreciation_amortization"), "Depreciation": ("excluded_from_ebitda", "depreciation_amortization"),
            "7100 Interest Expense": ("excluded_from_ebitda", "interest"), "Interest - Term Loan": ("excluded_from_ebitda", "interest")}


@pytest.fixture(scope="module")
def real_calc(tmp_path_factory):
    frames = data.load_frames(DATA)
    findings = profiler.run_checks(frames)
    prop = full_proposal(frames, findings)
    for p in prop:      # buckets from the mapper's real proposal for these 32 labels
        p["bucket"], p["sub_bucket"] = REAL_MAP[p["label"]]
        p["needs_review"] = False
    inputs = {orchestrator.rel(p): orchestrator.hash_file(p) for p in data.input_paths(DATA)}
    d = tmp_path_factory.mktemp("rc") / "run-r"
    d.mkdir(parents=True)
    approval.write(d, "run-r", inputs, prop, findings, frames)
    answer(d, prop, mapping={"6200 Rent": REAL_MAP["6200 Rent"] and {"bucket": "operating_expense", "sub_bucket": "rent"}})
    approval.approve(d, prop, inputs, DATA, "test-approver")
    s, _ = approval.load_approved(d, inputs)
    quarantined = [r for f in findings if f["category"] == "prompt_injection" for r in f["row_ids"]]
    return calc.compute(frames, s, quarantined), s


def test_real_data_produces_every_kpi_with_the_expected_shape(real_calc):
    res, s = real_calc
    ids = [r["kpi_id"] for r in res["records"]]
    assert len(ids) == len(set(ids))
    n = lambda k: len([r for r in res["records"] if r["kpi"] == k])
    assert (n("revenue"), n("gl_billing_reconciliation"), n("gross_margin_pct"), n("ebitda"), n("gl_expense_bridge")) == (13, 12, 13, 13, 13)
    assert n("dso") == 24 and n("top10_concentration") == 1 and n("pipeline_coverage") == 1          # two DSO variants x 12 months
    assert all(r["extra"]["identity_holds"] for r in res["records"] if r["kpi"] == "gl_expense_bridge")


def test_real_reconciliation_isolates_the_known_august_gap(real_calc):
    res, _ = real_calc
    gaps = [r for r in res["records"] if r["kpi"] == "gl_billing_reconciliation" and r["extra"]["status"] == "gap"]
    assert [g["period"] for g in gaps] == ["2026-08"]
    aug = gaps[0]["extra"]
    assert aug["difference"] == D("186400.00")
    kinds = [(i["kind"], i["rows"], i["accepted_by_approval"]) for i in aug["items"]]
    assert kinds == [("gl_line_without_invoice_reference", ["JE-70443"], True)]


def test_real_pipeline_counts_only_the_listed_stages_and_flags_the_quarantined_row(real_calc):
    res, _ = real_calc
    p = get(res, "pipeline_coverage", "Q1-2027")
    crm = data.load_frames(DATA)["crm"]
    stage = dict(zip(crm.opp_id, crm.stage))
    assert p["extra"]["breakdown"]["included"]["ids"] and all(stage[i] in calc.OPEN_STAGES for i in p["extra"]["breakdown"]["included"]["ids"])
    assert "OPP-3185" in p["extra"]["breakdown"]["included"]["ids"] and p["extra"]["memo_quarantined_rows_counted"][0]["row_id"] == "OPP-3185"
    assert sum(v["count"] for v in p["extra"]["breakdown"].values()) == len(crm)                      # every CRM row is in exactly one group


def test_real_dso_has_both_variants_and_a_flagged_early_period(real_calc):
    res, _ = real_calc
    assert {r["variant"] for r in res["records"] if r["kpi"] == "dso"} == {"excluded_from_receivables", "treated_as_unpaid"}
    assert sum(1 for r in res["records"] if r["kpi"] == "dso" and r["headline"]) == 12
    assert res["dso_partial_history"]["flagged_months"][0] == "2025-12"


def test_real_alias_merge_is_reflected_in_concentration(real_calc):
    res, _ = real_calc
    t = get(res, "top10_concentration", "TTM")
    assert t["adjustments"] and "Pinecrest Health Partners" in t["adjustments"][0]["name"]
    assert 0 < t["value"] <= 1 and len(t["extra"]["customers"]) == 12


def test_calc_refuses_to_run_without_an_approval(tmp_path):
    inputs = {orchestrator.rel(p): orchestrator.hash_file(p) for p in data.input_paths(DATA)}
    with pytest.raises(approval.ApprovalError, match="not approved yet"):
        approval.load_approved(tmp_path, inputs)
