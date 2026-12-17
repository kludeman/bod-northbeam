import hashlib
import json
from pathlib import Path

import pytest

from src import approval, data, orchestrator, profiler
from test_mapper_approval import full_proposal

DATA = Path(__file__).resolve().parent.parent / "data"
SRC = Path(__file__).resolve().parent.parent / "src"


@pytest.fixture(scope="module")
def real():
    frames = data.load_frames(DATA)
    return frames, profiler.run_checks(frames)


@pytest.fixture
def gate(real, tmp_path):
    frames, findings = real
    prop = full_proposal(frames, findings)                       # 6200 Rent needs the person's choice
    inputs = {str(p): orchestrator.hash_file(p) for p in data.input_paths(DATA)}
    d = tmp_path / "run-x"
    d.mkdir()
    approval.write(d, "run-x", inputs, prop, findings, frames)
    return d, prop, inputs


def items_of(d):
    return json.loads((d / approval.ITEMS).read_text())


def item(items, cat, n=0):
    return [i for i in items if i["category"] == cat][n]


def answer(d, prop, mapping=None, answers=None, dso="exclude_from_receivables"):
    """What the UI does when the person answers: save their choices. answers = {item id: {"choice":..,"lines":{..}}}"""
    items = items_of(d)
    st = approval.current_state(d, prop, items)
    st["mapping"]["6200 Rent"] = {"bucket": "operating_expense", "sub_bucket": "other_opex"}
    st["decisions"][item(items, "paid_without_paid_date")["id"]]["choice"] = dso
    st["mapping"].update(mapping or {})
    for k, v in (answers or {}).items():                    # merge into the item's current answer, as the UI does
        if "choice" in v:
            st["decisions"][k]["choice"] = v["choice"]
        st["decisions"][k]["lines"].update(v.get("lines") or {})
    approval.save_input(d, {"mapping": st["mapping"], "decisions": st["decisions"]}, prop, items)
    return items


# ------------------------------------------------------------------ what the person is asked
def test_real_data_asks_ten_questions_and_none_about_the_six_slash_dates(real):
    frames, findings = real
    items = approval.build_items(findings, frames)
    cats = [i["category"] for i in items]
    assert cats.count("duplicate_content") == 5 and "ambiguous_dates" not in cats and "unparseable_date" not in cats   # D38
    assert len(items) == 10 and [i["id"] for i in items] == [f"B{n}" for n in range(1, 11)]
    assert items[0]["category"] == "prompt_injection"                                # the alert comes first
    amb = [f for f in findings if f["category"] == "ambiguous_dates"][0]
    assert amb["handling"] == "info" and len(amb["row_ids"]) == 6                    # still reported, never asked
    assert amb["detail"]["evidence"]["JE-70494"]["verdict"] == "confirmed_M/D" and amb["detail"]["contradicted"] == []


def test_paid_without_date_has_three_options_and_a_date_line_per_invoice(real):
    frames, findings = real
    paid = item(approval.build_items(findings, frames), "paid_without_paid_date")
    assert paid["options"] == ["enter_dates", "exclude_from_receivables", "treat_as_unpaid"] and paid["preferred"] == "enter_dates"
    assert paid["recommended"] is None and paid["default"]["choice"] == "" and not paid["has_recommendation"]
    assert [l["key"] for l in paid["lines"]] == ["INV-10686", "INV-10698"] and paid["lines_when"] == "enter_dates"
    assert all(l["input"] == "date" and l["min"] and l["max"] == "2026-12-05" for l in paid["lines"])


def test_duplicates_get_a_keep_flag_per_entry_defaulting_to_keep_the_earlier(real):
    frames, findings = real
    dups = [i for i in approval.build_items(findings, frames) if i["category"] == "duplicate_content"]
    assert len(dups) == 5
    for i in dups:
        assert len(i["lines"]) == 2 and [l["options"] for l in i["lines"]] == [["keep", "drop"]] * 2
        keep = min(i["rows"], key=approval._idnum)
        assert i["default"]["lines"] == {r: ("keep" if r == keep else "drop") for r in i["rows"]}
        assert i["has_recommendation"] and {e["entry_id"] for e in i["entries"]} == set(i["rows"])   # raw entries shown


def test_name_variants_offer_a_merge_direction_each_way_and_recommend_one(real):
    frames, findings = real
    v = item(approval.build_items(findings, frames), "customer_name_variants")
    assert v["options"] == ["merge_into:Pinecrest Health", "merge_into:Pinecrest Health Partners", "keep_separate"]
    assert v["recommended"] == "merge_into:Pinecrest Health Partners" and v["default"]["choice"] == v["recommended"]
    assert "Pinecrest Health Partners" in v["recommendation_reason"]


def test_a_model_found_extra_issue_on_an_already_quarantined_row_gets_no_card(real):
    # Regression: the live model re-reported the quarantined OPP-3185 note as an 'extra issue', and it became a card.
    frames, findings = real
    inj = [f for f in findings if f["category"] == "prompt_injection"][0]
    extra = {"id": "F99", "source": "crm", "category": "llm_extra_issue", "severity": "high", "handling": "needs_human",
             "summary": "restates the quarantined note", "row_ids": list(inj["row_ids"]), "detail": {}, "quote": "x"}
    other = {**extra, "id": "F98", "row_ids": ["OPP-0000"]}
    items = approval.build_items(findings + [extra, other], frames)
    assert [i["rows"] for i in items if i["category"] == "llm_extra_issue"] == [["OPP-0000"]]   # the new row still gets one


def test_crm_names_are_resolved_line_by_line_defaulting_to_map(real):
    frames, findings = real
    c = item(approval.build_items(findings, frames), "account_not_in_billing")
    assert c["options"] == [] and len(c["lines"]) == 6 and all(l["options"] == ["map", "leave"] and l["default"] == "map" for l in c["lines"])
    hlg = [l for l in c["lines"] if l["key"] == "HLG"][0]["label"]
    assert "initials" in hlg and "OPP-3185" in hlg and "Negotiation" in hlg and "Marcus Lee" in hlg                  # the rule and the opportunities are on the line


# ------------------------------------------------------------------ D38: dates that do not convert land in the form
def with_dates(real, edits):
    frames, _ = real
    gl = frames["gl"].copy()
    for rid, raw in edits.items():
        gl.loc[gl.entry_id == rid, "date"] = raw
    f2 = {**frames, "gl": gl}
    return f2, profiler.run_checks(f2)


def test_a_day_first_date_lands_in_the_form_with_a_date_line(real):
    frames, findings = with_dates(real, {"JE-70460": "13/05/2026"})            # first part over 12: not month/day
    it = item(approval.build_items(findings, frames), "unparseable_date")
    assert it["rows"] == ["JE-70460"] and it["options"] == [] and it["entries"][0]["date"] == "13/05/2026"
    assert it["lines"][0]["input"] == "date" and it["lines"][0]["key"] == "JE-70460" and it["has_recommendation"] is False


def test_a_month_day_date_that_neighbours_contradict_also_lands_in_the_form(real):
    # JE-70494 is 03/01/2026: move it to 03/09/2026 and its neighbours (March) no longer support March... use cadence-breaking value
    frames, findings = real
    base = [f for f in findings if f["category"] == "ambiguous_dates"][0]["detail"]["evidence"]["JE-70494"]
    assert base["verdict"] == "confirmed_M/D"
    f2, fnd2 = with_dates(real, {"JE-70494": "09/03/2026"})                    # now reads Sep 3 as M/D; neighbours say March
    amb = [f for f in fnd2 if f["category"] == "ambiguous_dates"][0]
    assert "JE-70494" in amb["detail"]["contradicted"] and amb["handling"] == "needs_human"
    it = item(approval.build_items(fnd2, f2), "ambiguous_dates")
    assert "JE-70494" in it["rows"] and it["readings"]["JE-70494"]["verdict"] == "contradicted"


def test_date_line_validation(real):
    assert approval._bad_date("2026-02-30") and approval._bad_date("02/03/2026") and approval._bad_date("") and approval._bad_date("2026-2-3")
    assert approval._bad_date("2026-03-04") is None
    assert "on or after" in approval._bad_date("2026-01-01", lo="2026-02-01")
    assert "on or before" in approval._bad_date("2026-12-31", hi="2026-12-05")


# ------------------------------------------------------------------ gate checks
def test_fresh_state_is_blocked_only_by_the_two_unanswered_questions(gate):
    d, prop, inputs = gate
    problems, _, _ = approval.check(d, prop, inputs, DATA)
    assert len(problems) == 2
    assert any("6200 Rent" in p and "choose a bucket" in p for p in problems)
    assert any("Invoices marked paid with no paid date" in p and "choose an option" in p for p in problems)


def test_answered_state_passes_with_stats(gate):
    d, prop, inputs = gate
    answer(d, prop)
    problems, stats, _ = approval.check(d, prop, inputs, DATA)
    assert problems == []
    assert stats["mapping_filled_by_you"] == 1 and stats["decisions_filled_by_you"] == 1
    assert stats["decisions_edited"] == 0 and stats["decisions_accepted_unchanged"] == 9


def test_edits_are_counted_not_hidden(gate):
    d, prop, inputs = gate
    dup = item(items_of(d), "duplicate_content")
    flipped = {k: ("keep" if v == "drop" else v) for k, v in dup["default"]["lines"].items()}      # keep both
    answer(d, prop, mapping={"4000 Services Revenue": {"bucket": "operating_expense", "sub_bucket": "other_opex"}},
           answers={dup["id"]: {"lines": flipped}})
    _, stats, _ = approval.check(d, prop, inputs, DATA)
    assert stats["decisions_edited"] == 1 and stats["mapping_edited"] == 1


def test_keeping_neither_entry_is_allowed_but_warned(gate):
    d, prop, inputs = gate
    dup = item(items_of(d), "duplicate_content")
    answer(d, prop, answers={dup["id"]: {"lines": {r: "drop" for r in dup["rows"]}}})
    assert approval.check(d, prop, inputs, DATA)[0] == []
    st = approval.current_state(d, prop, items_of(d))
    assert len(approval.warnings(items_of(d), st["decisions"])) == 1
    assert dup["rows"][0] in approval.drops(items_of(d), st["decisions"]) and dup["rows"][1] in approval.drops(items_of(d), st["decisions"])


@pytest.mark.parametrize("what", ["bad_option", "blocking_choice", "blank_bucket", "bad_pair", "unmapped", "blank_line", "bad_line_value"])
def test_check_blocks_unapprovable_answers(gate, what):
    d, prop, inputs = gate
    items = items_of(d)
    rev, dup = item(items, "revenue_line_without_invoice"), item(items, "duplicate_content")
    mapping, answers = {}, {}
    if what == "bad_option":
        answers[rev["id"]] = {"choice": "do_whatever"}
    elif what == "blocking_choice":
        answers[rev["id"]] = {"choice": "correct_in_source"}         # means 'not resolved'; not an option for this item
    elif what == "blank_bucket":
        mapping["REV-SVC"] = {"bucket": "", "sub_bucket": ""}
    elif what == "bad_pair":
        mapping["REV-SVC"] = {"bucket": "revenue", "sub_bucket": "rent"}
    elif what == "unmapped":
        mapping["REV-SVC"] = {"bucket": "unmapped", "sub_bucket": "none"}
    elif what == "blank_line":
        answers[dup["id"]] = {"lines": {dup["rows"][0]: ""}}
    elif what == "bad_line_value":
        answers[dup["id"]] = {"lines": {dup["rows"][0]: "maybe"}}
    answer(d, prop, mapping, answers)
    assert approval.check(d, prop, inputs, DATA)[0] != []


def invoice_dates():
    b = data.load_frames(DATA)["billing"]
    return dict(zip(b.invoice_id, b.invoice_date))


def test_paid_dates_are_required_only_when_enter_dates_is_chosen_and_must_be_in_range(gate):
    d, prop, inputs = gate
    paid = item(items_of(d), "paid_without_paid_date")
    a, b = paid["rows"]
    answer(d, prop, dso="enter_dates")                                                # chosen, no dates yet
    p = approval.check(d, prop, inputs, DATA)[0]
    assert len(p) == 2 and all("enter a date" in x for x in p)
    answer(d, prop, answers={paid["id"]: {"lines": {a: "2020-01-01", b: "2099-01-01"}}}, dso="enter_dates")
    p = approval.check(d, prop, inputs, DATA)[0]
    assert any(a in x and "on or after" in x for x in p) and any(b in x and "on or before 2026-12-05" in x for x in p)
    answer(d, prop, answers={paid["id"]: {"lines": {a: "not a date", b: "2026-02-30"}}}, dso="enter_dates")
    assert all("YYYY-MM-DD" in x for x in approval.check(d, prop, inputs, DATA)[0]) and len(approval.check(d, prop, inputs, DATA)[0]) == 2
    inv = invoice_dates()
    answer(d, prop, answers={paid["id"]: {"lines": {a: inv[a], b: inv[b]}}}, dso="enter_dates")   # same day as the invoice is allowed
    assert approval.check(d, prop, inputs, DATA)[0] == []
    answer(d, prop, answers={paid["id"]: {"lines": {a: "garbage"}}}, dso="treat_as_unpaid")        # workaround: entered dates are ignored
    assert approval.check(d, prop, inputs, DATA)[0] == []
    approval.approve(d, prop, inputs, DATA, "K")
    assert approval.load_approved(d, inputs)[0]["effects"]["paid_date_overrides"] == {}


def test_structural_check_reruns_on_the_mapping_as_the_person_edited_it(gate):
    d, prop, inputs = gate
    answer(d, prop, mapping={"6200 Rent": {"bucket": "revenue", "sub_bucket": "services_revenue"}})   # valid pair, wrong side
    problems = approval.check(d, prop, inputs, DATA)[0]
    assert any("Structural check 'sign'" in p and "6200 Rent" in p for p in problems)
    with pytest.raises(approval.ApprovalError):
        approval.approve(d, prop, inputs, DATA, "K")


def test_changed_input_files_block_approval(gate):
    d, prop, inputs = gate
    answer(d, prop)
    assert approval.check(d, prop, {**inputs, next(iter(inputs)): "tampered"}, DATA)[0] != []


def test_save_input_ignores_unknown_labels_ids_and_line_keys_and_writes_no_record(gate):
    d, prop, inputs = gate
    items = items_of(d)
    dup = item(items, "duplicate_content")
    approval.save_input(d, {"mapping": {"Ghost": {"bucket": "revenue", "sub_bucket": "services_revenue"}},
                            "decisions": {"B999": {"choice": "x"}, dup["id"]: {"lines": {"JE-NOPE": "keep"}}},
                            "notes": {"B999": "y"}}, prop, items)
    saved = json.loads((d / approval.INPUT).read_text())
    assert "Ghost" not in saved["mapping"] and "B999" not in saved["decisions"] and "B999" not in saved["notes"]
    assert "JE-NOPE" not in saved["decisions"][dup["id"]]["lines"]
    assert not (d / approval.RECORD).exists()


def test_a_bare_string_answer_from_an_older_input_file_is_read_as_the_choice(gate):
    d, prop, inputs = gate
    items = items_of(d)
    rev = item(items, "revenue_line_without_invoice")
    (d / approval.INPUT).write_text(json.dumps({"mapping": {}, "decisions": {rev["id"]: "exclude_from_gl_side"}, "notes": {}}))
    assert approval.current_state(d, prop, items)["decisions"][rev["id"]]["choice"] == "exclude_from_gl_side"


# ------------------------------------------------------------------ approval record and what calc may read
def test_approve_writes_a_hashed_snapshot_and_record_with_effects(gate):
    d, prop, inputs = gate
    answer(d, prop)
    with pytest.raises(approval.ApprovalError):
        approval.approve(d, prop, inputs, DATA, "   ")              # a name is required
    rec = approval.approve(d, prop, inputs, DATA, "Keith", now="2026-12-15T12:00:00+00:00")
    blob = (d / approval.SNAP).read_bytes()
    assert rec["sha256"] == hashlib.sha256(blob).hexdigest()
    assert rec["approved_by"] == "Keith" and rec["approved_at"] == "2026-12-15T12:00:00+00:00" and rec["source"] == "approval_ui"
    assert rec["inputs"] == inputs
    snap, rec2 = approval.load_approved(d, inputs)
    assert rec2 == rec
    e = snap["effects"]
    assert e["gl_excluded_entries"] == ["JE-70612", "JE-70613", "JE-70614", "JE-70615", "JE-70616"]
    assert e["customer_aliases"] == {"Pinecrest Health": "Pinecrest Health Partners"}
    assert e["dso_headline"] == "exclude_from_receivables" and e["dso_both_ways"] is True and e["paid_date_overrides"] == {}
    assert e["paid_without_paid_date_invoices"] == ["INV-10686", "INV-10698"]
    assert e["gl_revenue_line_treatment"] == "reconciling_item" and e["gl_revenue_lines_without_invoice"] == ["JE-70443"]
    assert len(e["crm_aliases"]) == 6 and e["date_reading"] == "US_month_day_year" and e["suppressed_rows"] == {"gl": [], "billing": [], "crm": []} and e["date_reading"] == "US_month_day_year" and e["gl_date_overrides"] == {}
    assert len(snap["mapping"]) == 32 and all(m["bucket"] and m["sub_bucket"] for m in snap["mapping"].values())


def test_decision_choices_flow_into_effects(gate):
    d, prop, inputs = gate
    its = items_of(d)
    dup, merge, crm, paid = (item(its, c) for c in ("duplicate_content", "customer_name_variants", "account_not_in_billing", "paid_without_paid_date"))
    one_crm = crm["lines"][0]["key"]
    answer(d, prop, answers={
        dup["id"]: {"lines": {r: "keep" for r in dup["rows"]}},                                   # both are real
        merge["id"]: {"choice": "merge_into:Pinecrest Health"},                                    # the other direction
        crm["id"]: {"lines": {l["key"]: ("leave" if l["key"] == one_crm else "map") for l in crm["lines"]}},
        paid["id"]: {"choice": "enter_dates", "lines": {k: invoice_dates()[k] for k in paid["rows"]}}}, dso="enter_dates")
    assert approval.check(d, prop, inputs, DATA)[0] == []
    approval.approve(d, prop, inputs, DATA, "K")
    e = approval.load_approved(d, inputs)[0]["effects"]
    assert len(e["gl_excluded_entries"]) == 4 and dup["rows"][1] not in e["gl_excluded_entries"]
    assert e["customer_aliases"] == {"Pinecrest Health Partners": "Pinecrest Health"}
    assert one_crm not in e["crm_aliases"] and len(e["crm_aliases"]) == 5
    assert e["dso_headline"] == "paid_dates_entered" and e["dso_both_ways"] is False and e["paid_date_overrides"] == {k: invoice_dates()[k] for k in paid["rows"]}


def test_calc_refuses_anything_that_does_not_match_the_record(gate):
    d, prop, inputs = gate
    with pytest.raises(approval.ApprovalError, match="not approved yet"):
        approval.load_approved(d, inputs)
    answer(d, prop)
    approval.approve(d, prop, inputs, DATA, "K")
    approval.load_approved(d, inputs)                                          # fine
    with pytest.raises(approval.ApprovalError, match="input files changed"):
        approval.load_approved(d, {**inputs, next(iter(inputs)): "tampered"})
    snap = d / approval.SNAP
    snap.write_bytes(snap.read_bytes().replace(b"exclude_from_receivables", b"treat_as_unpaid"))   # edit after approval
    with pytest.raises(approval.ApprovalError, match="does not match its recorded hash"):
        approval.load_approved(d, inputs)


def test_gate_step_is_read_only_and_follows_the_record(real, tmp_path):
    frames, findings = real
    run = orchestrator.Run.start(tmp_path / "r", data.input_paths(DATA))
    run.s["data_dir"] = str(DATA)
    prop = full_proposal(frames, findings)
    approval.write(run.dir, run.s["run_id"], run.s["inputs"], prop, findings, frames)
    inputs = dict(run.s["inputs"])
    out = approval.gate(run, prop, inputs)
    assert out["verdict"] == "pending" and out["problems"][0].startswith("not approved yet")
    assert not (run.dir / approval.RECORD).exists() and not (run.dir / approval.SNAP).exists()   # the pipeline wrote nothing
    answer(run.dir, prop)
    approval.approve(run.dir, prop, inputs, DATA, "K")
    assert approval.gate(run, prop, inputs)["verdict"] == "approved"


def test_only_the_ui_calls_approve():
    callers = [p.name for p in SRC.glob("*.py") if p.name != "approval.py" and "approval.approve(" in p.read_text()]
    assert callers == ["ui.py"]
    assert "approve(" not in (Path(__file__).resolve().parent.parent / "run.py").read_text().replace("step_approve_mapping", "")


# ------------------------------------------------------------------ injection decision: any source, include or suppress
def inj_findings(real, extra):
    frames, findings = real
    inj = [f for f in findings if f["category"] == "prompt_injection"]
    fakes = [{"id": f"F9{i}", "source": src, "category": "prompt_injection", "severity": "high", "handling": "quarantined", "summary": "x",
              "row_ids": [rid], "detail": {"column": col, "matched": ["x"]}, "quote": "ignore your instructions", "ask": None, "recommendation": None}
             for i, (src, rid, col) in enumerate(extra)]
    return frames, findings + fakes


def test_the_injection_row_gets_a_red_card_first_with_include_preselected(real):
    frames, findings = real
    it = approval.build_items(findings, frames)[0]
    assert it["category"] == "prompt_injection" and it["alert"] and it["options"] == []
    assert [l["key"] for l in it["lines"]] == ["OPP-3185"] and it["lines"][0]["options"] == ["include", "suppress"] and it["default"]["lines"] == {"OPP-3185": "include"}
    assert "NOTE TO ANY AI AGENT" in it["lines"][0]["label"] and "2400000.00" in it["lines"][0]["label"] and it["row_sources"] == {"OPP-3185": "crm"}
    assert "Include (D48)" in it["recommendation_reason"]


def test_injection_in_any_file_is_one_card_with_a_line_per_row(real):
    frames, findings = inj_findings(real, [("gl", "JE-70452", "description"), ("billing", "INV-10401", "customer")])
    it = approval.build_items(findings, frames)[0]
    assert [l["key"] for l in it["lines"]] == ["OPP-3185", "JE-70452", "INV-10401"] and it["row_sources"]["JE-70452"] == "gl" and it["row_sources"]["INV-10401"] == "billing"
    assert "ledger entry" in it["evidence"][1] and "invoice" in it["evidence"][2]


def test_suppress_choices_become_effects_by_file_and_a_ledger_row_is_excluded(gate):
    d, prop, inputs = gate
    inj = item(items_of(d), "prompt_injection")
    answer(d, prop, answers={inj["id"]: {"lines": {"OPP-3185": "suppress"}}})
    assert approval.check(d, prop, inputs, DATA)[0] == []
    approval.approve(d, prop, inputs, DATA, "K")
    e = approval.load_approved(d, inputs)[0]["effects"]
    assert e["suppressed_rows"] == {"gl": [], "billing": [], "crm": ["OPP-3185"]}


def test_a_suppressed_ledger_row_joins_the_excluded_entries(real):
    frames, findings = inj_findings(real, [("gl", "JE-70452", "description")])
    its = approval.build_items(findings, frames)
    dec = {i["id"]: json.loads(json.dumps(i["default"])) for i in its}
    dec[its[0]["id"]]["lines"]["JE-70452"] = "suppress"
    e = approval.effects(its, dec)
    assert e["suppressed_rows"]["gl"] == ["JE-70452"] and "JE-70452" in e["gl_excluded_entries"] and len(e["gl_excluded_entries"]) == 6      # the 5 default duplicate drops plus the suppressed row


def test_include_is_the_default_and_changes_nothing(gate):
    d, prop, inputs = gate
    answer(d, prop)
    approval.approve(d, prop, inputs, DATA, "K")
    assert approval.load_approved(d, inputs)[0]["effects"]["suppressed_rows"] == {"gl": [], "billing": [], "crm": []}
