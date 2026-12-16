import csv
import json
from pathlib import Path

import pytest

import run as runner
from src import release, approval, data, llm, orchestrator, profiler, verifier
from test_llm import FakeClient
from test_mapper_approval import full_proposal, reply_for, stats_of
from test_profiler import good_reply

DATA = Path(__file__).resolve().parent.parent / "data"


# ------------------------------------------------------------------ structural checks
def gl_dir(tmp_path, lines):
    d = tmp_path / "d"
    d.mkdir(exist_ok=True)
    with open(d / "gl_export.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["entry_id", "date", "account", "description", "debit", "credit"])
        w.writerows(lines)
    return d


def row(label, bucket, sub, deb="", cre="", lines=1):
    return {"label": label, "bucket": bucket, "sub_bucket": sub,
            "debit_total": deb or "0.00", "credit_total": cre or "0.00", "lines": lines}


def checks(d, rows, dup_later=()):
    out = verifier.structural_checks(d, rows, dup_later)
    return {(i["check"], i["severity"]) for i in out}, out


REAL_MAP = {  # the sensible mapping for the 32 real labels (what the live mapper proposed)
    **{k: ("revenue", "services_revenue") for k in ["4000 Services Revenue", "Professional Services Rev", "REV-SVC",
                                                     "Revenue - Services", "Service Revenue"]},
    **{k: ("cost_of_delivery", "delivery_payroll") for k in ["5000 Delivery Payroll", "COGS Salaries", "Payroll - Delivery"]},
    **{k: ("cost_of_delivery", "subcontractors") for k in ["5100 Subcontractors", "Contract Labor - COGS", "Subcontractor Costs"]},
    **{k: ("cost_of_delivery", "hosting") for k in ["5200 Hosting", "Cloud Hosting COGS"]},
    **{k: ("operating_expense", "sales_marketing_payroll") for k in ["6000 S&M Payroll", "Sales Salaries"]},
    **{k: ("operating_expense", "ga_payroll") for k in ["6100 G&A Payroll", "Admin Salaries", "G&A - Wages"]},
    **{k: ("operating_expense", "rent") for k in ["6200 Rent", "Occupancy", "Rent Expense"]},
    **{k: ("operating_expense", "software") for k in ["6300 Software", "SaaS Subscriptions", "Software & Tools"]},
    **{k: ("operating_expense", "marketing") for k in ["6400 Marketing", "Mktg Programs"]},
    **{k: ("operating_expense", "travel") for k in ["6500 Travel", "T&E"]},
    **{k: ("excluded_from_ebitda", "depreciation_amortization") for k in ["7000 Depreciation & Amortization", "Depreciation"]},
    **{k: ("excluded_from_ebitda", "interest") for k in ["7100 Interest Expense", "Interest - Term Loan"]},
}


def real_rows():
    frames = data.load_frames(DATA)
    findings = profiler.run_checks(frames)
    rows = [{**p, "bucket": REAL_MAP[p["label"]][0], "sub_bucket": REAL_MAP[p["label"]][1]}
            for p in full_proposal(frames, findings, review=())]
    dup_later = [max(g) for f in findings if f["category"] == "duplicate_content" for g in f["detail"]["groups"]]
    return rows, dup_later, findings


def test_real_mapping_passes_and_the_verifier_independently_finds_the_five_duplicate_pairs():
    rows, dup_later, findings = real_rows()
    assert len(REAL_MAP) == 32 == len(rows)
    _, issues = checks(DATA, rows, dup_later)
    assert not [i for i in issues if i["severity"] == "reject"]
    cov = [i for i in issues if i["check"] == "month_coverage"]
    assert all(i["severity"] == "info" for i in cov)
    # the surplus lines found per sub-bucket-month are exactly the profiler's five duplicate pairs
    found = sorted(sorted(i["rows"]) for i in cov)
    pairs = sorted(sorted(g) for f in findings if f["category"] == "duplicate_content" for g in f["detail"]["groups"])
    assert found == pairs and len(cov) == 5
    assert sorted(i["detail"].split(" has")[0] for i in cov) == ["rent", "rent", "rent", "software", "subcontractors"]


def test_identical_total_labels_with_disjoint_months_are_a_renamed_account_not_a_double_posting():
    rows, dup_later, _ = real_rows()
    _, issues = checks(DATA, rows, dup_later)
    twins = [i for i in issues if i["check"] == "identical_totals"]
    assert len(twins) == 1 and twins[0]["severity"] == "info"
    assert sorted(twins[0]["labels"]) == ["7000 Depreciation & Amortization", "Depreciation"]
    assert "no month in common" in twins[0]["detail"]


def test_identical_total_labels_that_overlap_in_a_month_are_a_warning(tmp_path):
    d = gl_dir(tmp_path, [("J1", "2026-01-31", "Dep A", "Depreciation", "10.00", ""),
                          ("J2", "2026-01-31", "Dep B", "Depreciation", "10.00", "")])
    rows = [row("Dep A", "excluded_from_ebitda", "depreciation_amortization", "10.00"),
            row("Dep B", "excluded_from_ebitda", "depreciation_amortization", "10.00")]
    tw = [i for i in checks(d, rows)[1] if i["check"] == "identical_totals"]
    assert len(tw) == 1 and tw[0]["severity"] == "warning" and "2026-01" in tw[0]["detail"]


def test_without_the_duplicate_finding_the_same_anomalies_become_warnings():
    rows, _, _ = real_rows()
    _, issues = checks(DATA, rows, dup_later=())
    assert len([i for i in issues if i["severity"] == "warning"]) == 5


@pytest.mark.parametrize("case,expected", [
    ("missing_label", "coverage"), ("unknown_label", "coverage"), ("mapped_twice", "double_count"),
    ("unmapped", "unmapped"), ("bad_pair", "valid_pair"), ("sign", "sign"),
    ("totals", "totals_match_source"), ("same_description", "same_description_different_bucket"),
    ("completeness", "ledger_completeness")])
def test_each_structural_failure_is_caught(tmp_path, case, expected):
    d = gl_dir(tmp_path, [("J1", "2026-01-05", "Rent", "Office rent", "100.00", ""),
                          ("J2", "2026-01-06", "Occupancy", "Office rent", "50.00", ""),
                          ("J3", "2026-01-07", "Rev", "Invoice INV-1 A", "", "300.00")])
    rows = [row("Rent", "operating_expense", "rent", "100.00", lines=1),
            row("Occupancy", "operating_expense", "rent", "50.00", lines=1),
            row("Rev", "revenue", "services_revenue", cre="300.00", lines=1)]
    if case == "missing_label":
        rows.pop(1)
    elif case == "unknown_label":
        rows.append(row("Ghost", "operating_expense", "rent"))
    elif case == "mapped_twice":
        rows.append(dict(rows[0]))
    elif case == "unmapped":
        rows[0].update(bucket="unmapped", sub_bucket="none")
    elif case == "bad_pair":
        rows[0].update(sub_bucket="services_revenue")
    elif case == "sign":
        rows[2].update(bucket="operating_expense", sub_bucket="rent")
    elif case == "totals":
        rows[0]["debit_total"] = "999.00"
    elif case == "same_description":
        rows[1].update(bucket="operating_expense", sub_bucket="travel")
    elif case == "completeness":
        rows.pop(1)
    kinds, _ = checks(d, rows)
    assert (expected, "reject") in kinds


def test_clean_synthetic_mapping_has_no_rejects(tmp_path):
    d = gl_dir(tmp_path, [("J1", "2026-01-05", "Rent", "Office rent", "100.00", ""),
                          ("J3", "2026-01-07", "Rev", "Invoice INV-1 A", "", "300.00")])
    rows = [row("Rent", "operating_expense", "rent", "100.00"), row("Rev", "revenue", "services_revenue", cre="300.00")]
    assert not [i for i in checks(d, rows)[1] if i["severity"] == "reject"]


def test_missing_month_for_a_regular_cost_is_a_warning_never_a_reject(tmp_path):
    lines = [(f"J{m}", f"2026-{m:02d}-01", "Rent", "Office rent", "100.00", "") for m in (1, 2, 4, 5, 6)]  # March missing
    d = gl_dir(tmp_path, lines)
    rows = [row("Rent", "operating_expense", "rent", "500.00", lines=5)]
    issues = checks(d, rows)[1]
    assert not [i for i in issues if i["severity"] == "reject"]
    assert [i for i in issues if i["check"] == "month_coverage"] == []   # a gap is invisible when nothing else posts that month


def test_slash_dates_are_us_month_day_in_the_verifier_and_a_day_first_date_does_not_convert(tmp_path):
    lines = [("J1", "01/05/2026", "Rent", "Office rent", "1.00", ""), ("J2", "2026-02-05", "Rent", "Office rent", "1.00", ""),
             ("J3", "03/05/2026", "Rent", "Office rent", "1.00", ""), ("J4", "2026/4/5", "Rent", "Office rent", "1.00", ""),
             ("J5", "5-May-2026", "Rent", "Office rent", "1.00", ""), ("J6", "13/06/2026", "Rent", "Office rent", "1.00", "")]
    d = gl_dir(tmp_path, lines)
    assert verifier._month("01/05/2026") == (2026, 1) and verifier._month("13/06/2026") is None   # D38
    assert verifier._month("5-May-2026") == (2026, 5)
    assert not [i for i in checks(d, [row("Rent", "operating_expense", "rent", "6.00", lines=6)])[1] if i["severity"] != "info"]


# ------------------------------------------------------------------ LLM challenge
def vreply(rows, disagree=(), verdict=None, **over):
    reviews = []
    for r in rows:
        if r["label"] in disagree:
            reviews.append({"label": r["label"], "agree": False, "concern": "description says otherwise",
                            "alt_bucket": "cost_of_delivery", "alt_sub_bucket": "hosting"})
        else:
            reviews.append({"label": r["label"], "agree": True, "concern": "", "alt_bucket": "", "alt_sub_bucket": ""})
    out = {"label_reviews": reviews, "verdict": verdict or ("reject" if disagree else "pass"), "rationale": "checked"}
    out.update(over)
    return json.dumps(out)


@pytest.fixture
def vfix(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "FIXTURES", tmp_path / "fixtures")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    frames = data.load_frames(DATA)
    findings = profiler.run_checks(frames)
    return findings, full_proposal(frames, findings, review=())


def test_verifier_passes_when_model_agrees(vfix):
    findings, rows = vfix
    res = verifier.verify(DATA, findings, rows, mode="live", client=FakeClient([vreply(rows)]))
    assert res["verdict"] == "pass" and res["unresolved"] == {}


def test_verifier_rejects_on_model_disagreement_with_the_label_named(vfix):
    findings, rows = vfix
    res = verifier.verify(DATA, findings, rows, mode="live", client=FakeClient([vreply(rows, disagree=["6200 Rent"])]))
    assert res["verdict"] == "reject" and "6200 Rent" in res["rationale"]


def test_after_the_reject_budget_disagreement_goes_to_the_human_not_back_to_the_mapper(vfix):
    findings, rows = vfix
    res = verifier.verify(DATA, findings, rows, rejects_so_far=orchestrator.MAX_REJECTS, mode="live",
                          client=FakeClient([vreply(rows, disagree=["6200 Rent"])]))
    assert res["verdict"] == "pass" and list(res["unresolved"]) == ["6200 Rent"]


def test_structural_reject_does_not_call_the_model(vfix):
    findings, rows = vfix
    rows[0] = {**rows[0], "bucket": "unmapped", "sub_bucket": "none"}
    c = FakeClient([])                       # any call would raise IndexError
    res = verifier.verify(DATA, findings, rows, mode="live", client=c)
    assert res["verdict"] == "reject" and c.calls == []


@pytest.mark.parametrize("bad", ["verdict_pass_but_disagrees", "reject_without_disagreement", "missing_label",
                                 "alt_equals_current", "invented_figure"])
def test_inconsistent_verifier_replies_are_rejected_by_code(vfix, bad):
    findings, rows = vfix
    r = json.loads(vreply(rows, disagree=["6200 Rent"]))
    if bad == "verdict_pass_but_disagrees":
        r["verdict"] = "pass"
    elif bad == "reject_without_disagreement":
        r = json.loads(vreply(rows, verdict="reject"))
    elif bad == "missing_label":
        r["label_reviews"].pop()
    elif bad == "alt_equals_current":
        for x in r["label_reviews"]:
            if not x["agree"]:
                x.update(alt_bucket="operating_expense", alt_sub_bucket="other_opex")   # same as the fixture's current pair
    else:
        r["rationale"] = "I counted 987 lines"
    with pytest.raises(llm.LLMFailure):
        verifier.verify(DATA, findings, rows, mode="live", client=FakeClient([json.dumps(r)] * 3))


def test_verifier_payload_has_no_injection_text_and_no_crm_notes(vfix):
    findings, rows = vfix
    p = json.dumps(verifier._payload(DATA, rows))
    assert "NOTE TO ANY AI" not in p and "OPP-3185" not in p


# ------------------------------------------------------------------ full orchestrated flow
def start(tmp_path, client, name="r"):
    run = orchestrator.Run.start(tmp_path / name, data.input_paths(DATA))
    run.s["data_dir"] = str(DATA)
    run.save()
    run.llm_kw = {"mode": "live", "client": client}
    return run


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "FIXTURES", tmp_path / "fixtures")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    frames = data.load_frames(DATA)
    findings = profiler.run_checks(frames)
    stats = stats_of(frames, findings)
    good = reply_for(stats)
    bad = json.loads(json.dumps(good))
    for m in bad["mappings"]:
        if m["label"] == "6200 Rent":
            m.update(bucket="revenue", sub_bucket="services_revenue")     # the mapper gets Rent wrong
    rows = full_proposal(frames, findings, review=())
    return dict(tmp=tmp_path, prof=good_reply(frames), good=json.dumps(good), bad=json.dumps(bad),
                vpass=vreply(rows), vdis=vreply(rows, disagree=["6200 Rent"]), rows=rows)


def human_approves(run, name="K"):
    """What a person does in the UI: fill what is blank, then press Approve. Test-only; the agent never does this."""
    prop = json.loads((run.dir / "mapping_proposal.json").read_text())["labels"]
    items = json.loads((run.dir / approval.ITEMS).read_text())
    inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}
    st = approval.current_state(run.dir, prop, items)
    for p in prop:                                   # blank mapping rows: take the mapper's suggestion
        if not st["mapping"][p["label"]]["bucket"]:
            st["mapping"][p["label"]] = {"bucket": "operating_expense", "sub_bucket": "rent"}
    for it in items:                                 # blank choices: first non-blocking option
        if it["options"] and not st["decisions"][it["id"]]["choice"]:
            st["decisions"][it["id"]]["choice"] = [o for o in it["options"] if o not in approval.BLOCKING][-1]
    approval.save_input(run.dir, st, prop, items)
    return approval.approve(run.dir, prop, inputs_now, run.s["data_dir"], name)


def test_flow_reject_loop_then_gate_then_approval(flow):
    # profile ok -> mapper wrong -> structural reject (no model call) -> mapper fixed (sees feedback) -> verifier ok -> human gate
    c = FakeClient([flow["prof"], flow["bad"], flow["good"], flow["vpass"]])
    run = start(flow["tmp"], c)
    assert runner.drive(run) == "waiting_human"
    assert run.s["stage"] == "APPROVE_MAPPING" and run.s["rejects"] == 1
    assert len(c.calls) == 4
    assert "6200 Rent" in c.calls[2]["messages"][0]["content"]                   # the mapper was told why it was rejected
    assert run.s["feedback"] and "contradicts" in run.s["feedback"]

    # resuming without a human approval changes nothing and writes no record
    run.resume()
    assert runner.drive(run) == "waiting_human"
    assert not (run.dir / approval.RECORD).exists()

    rec = human_approves(run)                                                     # the person acts in the UI
    run.resume()
    run.s["baseline_dir"] = str(flow["tmp"] / "baseline")                        # never the real output/baseline
    assert runner.drive(run) == "waiting_human" and run.s["stage"] == "APPROVE_RELEASE"   # calc ran, results independently verified
    assert json.loads((run.dir / "verify_calc_report.json").read_text())["problems"] == []
    assert all((run.dir / f).exists() for f in ("kpi_results.json", "lineage.csv", "kpi_summary.md"))
    meta = json.loads((run.dir / "kpi_results.json").read_text())["meta"]
    assert meta["approval_sha256"] == rec["sha256"] and meta["approved_by"] == "K"       # the results name the approval they came from
    assert not (flow["tmp"] / "baseline").exists()                                       # nothing published before the second signature
    run.resume()
    assert runner.drive(run) == "waiting_human"
    release.release(run.dir, run.s["inputs"], "K2", "")                                  # the person signs the release in the UI
    run.resume()
    assert runner.drive(run) == "done" and run.s["stage"] == "DONE"
    assert (flow["tmp"] / "baseline" / "kpi_summary.md").exists()
    ev = [h for h in run.s["history"] if h["event"] == "approval accepted"][-1]
    assert ev["sha256"] == rec["sha256"] and ev["approved_by"] == "K"


def test_flow_llm_disagreement_exhausts_budget_then_blank_row_for_the_human(flow):
    c = FakeClient([flow["prof"], flow["good"], flow["vdis"], flow["good"], flow["vdis"], flow["good"], flow["vdis"]])
    run = start(flow["tmp"], c)
    assert runner.drive(run) == "waiting_human"
    assert run.s["rejects"] == orchestrator.MAX_REJECTS
    row = [r for r in json.loads((run.dir / "mapping_proposal.json").read_text())["labels"] if r["label"] == "6200 Rent"][0]
    assert row["needs_review"] and row["verifier_suggests"]
    prop = json.loads((run.dir / "mapping_proposal.json").read_text())["labels"]
    problems, _, _ = approval.check(run.dir, prop, {p: orchestrator.hash_file(p) for p in run.s["inputs"]}, run.s["data_dir"])
    assert any("6200 Rent" in p and "choose a bucket" in p for p in problems)    # the human must choose


def test_flow_repeated_structural_rejects_escalate_to_the_human(flow):
    c = FakeClient([flow["prof"]] + [flow["bad"]] * 3)
    run = start(flow["tmp"], c)
    assert runner.drive(run) == "escalated"
    assert run.s["rejects"] == orchestrator.MAX_REJECTS + 1
    assert run.s["history"][-1]["event"] == "escalated to human"


def test_flow_resume_before_approval_says_to_use_the_ui(flow):
    run = start(flow["tmp"], FakeClient([flow["prof"], flow["good"], flow["vpass"]]))
    runner.drive(run)
    run.resume()
    runner.drive(run)
    pend = [h for h in run.s["history"] if h["event"] == "approval pending"][-1]
    assert pend["problems"][0].startswith("not approved yet")
    assert any("choose" in p for p in pend["problems"])                           # and lists what is still unanswered


def test_no_file_in_a_finished_run_contains_a_machine_path(flow):
    c = FakeClient([flow["prof"], flow["good"], flow["vpass"]])
    run = start(flow["tmp"], c)
    run.s["data_dir"] = orchestrator.rel(DATA)          # what run.py stores
    run.save()
    assert runner.drive(run) == "waiting_human"
    human_approves(run)
    run.resume()
    runner.drive(run)
    files = [f for f in run.dir.rglob("*") if f.is_file()]
    assert {f.name for f in files} >= {"state.json", "approval_context.json", "approval_record.json", "approved_snapshot.json"}
    leaks = [f.name for f in files if str(orchestrator.ROOT) in f.read_text() or str(Path.home()) in f.read_text()]
    assert leaks == []
    assert run.s["data_dir"] == "data" and all(not Path(k).is_absolute() for k in run.s["inputs"])
