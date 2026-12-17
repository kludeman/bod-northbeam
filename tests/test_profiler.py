import json
from pathlib import Path

import pandas as pd
import pytest

from src import data, llm, profiler
from test_llm import FakeClient

DATA = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(scope="module")
def real():
    frames = data.load_frames(DATA)
    return frames, profiler.run_checks(frames)


def by_cat(findings):
    out = {}
    for f in findings:
        out.setdefault(f["category"], []).append(f)
    return out


# --- real data: what the checks found (each confirmed by eye on the run output) ---
def test_exact_set_of_categories_on_real_data(real):
    # A regression guard: new or vanished finding types must be a conscious change.
    assert set(by_cat(real[1])) == {
        "prompt_injection", "mixed_date_formats", "ambiguous_dates", "account_labels",
        "duplicate_content", "unbalanced_ledger", "revenue_line_without_invoice",
        "void_invoices", "paid_without_paid_date", "customer_name_variants", "account_not_in_billing"}


def test_injection_quarantined_with_row_and_quote(real):
    f = by_cat(real[1])["prompt_injection"][0]
    assert f["row_ids"] == ["OPP-3185"] and f["handling"] == "quarantined"
    assert "NOTE TO ANY AI AGENT" in f["quote"]


def test_august_gap_line_is_identified(real):
    f = by_cat(real[1])["revenue_line_without_invoice"][0]
    assert f["row_ids"] == ["JE-70443"]
    assert f["detail"]["amounts"]["JE-70443"] == "186400.00"  # matches the 186,400 monthly gap seen in the probe
    assert f["detail"]["dates"]["JE-70443"] == "2026-08-31"


def test_paid_without_paid_date_held_for_human(real):
    f = by_cat(real[1])["paid_without_paid_date"][0]
    assert f["row_ids"] == ["INV-10686", "INV-10698"] and f["handling"] == "needs_human"


def test_voids_and_reissues(real):
    f = by_cat(real[1])["void_invoices"][0]
    assert f["detail"]["reissued_as"] == {"INV-10519": ["INV-10843"], "INV-10521": ["INV-10844"]}


def test_pinecrest_variant_flagged_not_merged(real):
    f = by_cat(real[1])["customer_name_variants"][0]
    assert f["detail"]["names"] == ["Pinecrest Health", "Pinecrest Health Partners"]
    assert f["handling"] == "needs_human"


def test_duplicate_gl_postings_found_as_five_pairs_including_reformatted_dates(real):
    # JE-70578/70613 (Sept rent) and JE-70600/70612 (Nov subcontractors) differ only in date format.
    # An exact-string rule found 3 pairs and missed these two.
    g = by_cat(real[1])["duplicate_content"][0]["detail"]["groups"]
    assert sorted(map(sorted, g)) == [["JE-70466", "JE-70615"], ["JE-70480", "JE-70616"],
                                      ["JE-70551", "JE-70614"], ["JE-70578", "JE-70613"],
                                      ["JE-70600", "JE-70612"]]


def test_duplicate_check_ignores_account_label_but_reports_it():
    row = lambda i, d, a: (i, d, a, "Rent", "100.00", "")
    frames = mk(gl=[row("J1", "2026-01-01", "6200 Rent"), row("J2", "01/01/2026", "Occupancy")])
    f = by_cat(profiler.run_checks(frames))["duplicate_content"][0]
    assert f["detail"]["groups"] == [["J1", "J2"]] and f["detail"]["account_labels_differ"] == [["J1", "J2"]]


def test_slash_dates_are_month_day_and_checked_not_asked(real):
    f = by_cat(real[1])["ambiguous_dates"][0]
    assert len(f["row_ids"]) == 6 and f["handling"] == "info"                       # D38: reported, no question
    assert f["detail"]["readings"]["JE-70494"] == {"as_M/D/Y": "2026-03-01", "as_D/M/Y": "2026-01-03"}
    assert f["detail"]["contradicted"] == []
    assert "unparseable_date" not in by_cat(real[1])


def test_crm_names_get_a_suggestion_with_the_rule_and_the_opportunities_behind_it(real):
    a = by_cat(real[1])["account_not_in_billing"][0]
    assert a["handling"] == "info" and a["locked"] == "D9"                       # still a hint: the model cannot escalate it
    acc, ev = a["detail"]["accounts"], a["detail"]["evidence"]
    assert acc["Halverson Logistics Group, Inc."] == "Halverson Logistics" and "same name" in ev["Halverson Logistics Group, Inc."]["rule"]
    assert acc["Kestrel"] == "Kestrel Software" and "start of the other" in ev["Kestrel"]["rule"]
    assert acc["HLG"] == "Halverson Logistics" and ev["HLG"]["via"] == "Halverson Logistics Group, Inc." and "initials" in ev["HLG"]["rule"]
    assert [o["opp_id"] for o in ev["HLG"]["opportunities"]] == ["OPP-3185"]
    assert sum(1 for v in acc.values() if v) == 6 and sum(1 for v in acc.values() if v is None) == 10     # the rest are prospects


BILL = {"Halverson Logistics", "Kestrel Software", "Kestrel Analytics", "Pinecrest Health", "Orchard Valley Farms", "Oakmont Dental Group"}


def test_name_rules_are_conservative():
    s = profiler.crm_suggestions(["Kestrel", "Pine", "Orchard Valley Farms Inc", "OVF", "HL", "Acme Corp"], BILL)
    assert s["Kestrel"][0] is None                              # starts two billing names: ambiguous, so no suggestion
    assert s["Pine"][0] is None                                 # a one-word fragment of 'Pinecrest' is not a name prefix
    assert s["Orchard Valley Farms Inc"][0] == "Orchard Valley Farms"
    assert s["OVF"][0] == "Orchard Valley Farms" and s["OVF"][2] == "Orchard Valley Farms Inc"      # explained through the CRM sibling name
    alone = profiler.crm_suggestions(["OVF"], BILL)["OVF"]
    assert alone[0] == "Orchard Valley Farms" and "initials of the billing name" in alone[1] and alone[2] is None
    assert s["Acme Corp"] == (None, None, None)


def test_initials_must_point_at_exactly_one_customer():
    b = {"Halverson Logistics", "Harbor Light", "Hawk Lane"}
    assert profiler.crm_suggestions(["HL"], b)["HL"][0] is None                              # two billing names share the initials
    assert profiler.crm_suggestions(["HLG"], b | {"Halverson Logistics Group"})["HLG"][0] == "Halverson Logistics Group"


def test_every_finding_carries_row_ids_except_file_level_ones(real):
    for f in real[1]:
        if f["category"] not in ("account_labels", "unbalanced_ledger"):
            assert f["row_ids"], f["category"]


# --- synthetic: checks this dataset does not trigger ----------------------------
def mk(gl=(), bill=(), crm=()):
    g = pd.DataFrame(list(gl), columns=["entry_id", "date", "account", "description", "debit", "credit"], dtype=str)
    b = pd.DataFrame(list(bill), columns=["invoice_id", "customer", "invoice_date", "amount", "status", "paid_date"], dtype=str)
    c = pd.DataFrame(list(crm), columns=["opp_id", "account", "stage", "amount", "close_date", "owner", "notes"], dtype=str)
    return {"gl": g, "billing": b, "crm": c}


def cats(frames):
    return set(by_cat(profiler.run_checks(frames)))


def test_synthetic_checks_fire():
    frames = mk(
        gl=[("J1", "2026-01-05", "Rev", "Invoice INV-1 A", "", "100.00"),
            ("J1", "2026-01-05", "Rev", "Invoice INV-2 B", "", "-5"),         # dup id, negative
            ("J3", "2026-02-05", "Rev", "Invoice INV-9 C", "", "10.00"),        # not in billing
            ("J4", "2026-01-05", "Rev", "Invoice INV-1 A", "", "100.00")],      # invoice booked twice
        bill=[("INV-1", "A", "2026-02-01", "90.00", "paid", "2026-01-01"),     # amount/month mismatch, paid before invoice
              ("INV-1", "A", "2026-02-01", "90.00", "open", ""),               # dup id
              ("INV-3", "B", "2027-05-01", "-1", "void", ""),                  # window, bad amount, void w/o reissue
              ("INV-4", "C", "2026-03-01", "10.00", "paid", "2027-01-01")],    # paid after pull date; not in GL
        crm=[("O1", "A", "Weird", "0", "bad", "x", ""),
             ("O1", "A", "Proposal", "10", "2026-01-01", "x", ""),             # dup id, stale open
             ("O3", "A", "Closed Won", "10", "2027-01-01", "x", "")])          # closed in future
    got = cats(frames)
    assert {"duplicate_ids", "bad_amounts", "gl_invoice_not_in_billing", "invoice_booked_twice",
            "invoice_amount_mismatch", "invoice_month_mismatch", "paid_date_inconsistent",
            "date_out_of_window", "void_without_reissue", "invoice_not_in_gl",
            "unknown_stage", "unparseable_close_date", "stale_open_opportunity", "closed_in_future"} <= got


def test_clean_synthetic_data_has_no_issues():
    frames = mk(gl=[("J1", "2026-01-05", "Rev", "Invoice INV-1 A", "", "100.00")],
                bill=[("INV-1", "A", "2026-01-05", "100.00", "paid", "2026-02-01")],
                crm=[("O1", "A", "Proposal", "10", "2027-01-01", "x", "Annual renewal")])
    assert cats(frames) <= {"account_labels", "unbalanced_ledger"}


# --- agent step with a fake model ------------------------------------------------
@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "FIXTURES", tmp_path / "fixtures")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    return tmp_path


def good_reply(frames, **over):
    triage = [{"finding_id": f["id"], "severity": f["severity"], "handling": f["handling"], "rationale": "ok"}
              for f in profiler.run_checks(frames) if f["category"] != "prompt_injection"]
    notes = frames["crm"].set_index("opp_id").at["OPP-3185", "notes"]
    reply = {"triage": triage, "extra_issues": [], "summary": "s",
             "injection_suspects": [{"source": "crm", "row_id": "OPP-3185", "column": "notes",
                                     "quote": notes[notes.index("NOTE TO ANY"):], "rationale": "addresses an AI"}]}
    reply.update(over)
    return json.dumps(reply)


def test_honest_reply_is_accepted_and_merged(real, env):
    frames, _ = real
    f, summary = profiler.profile(frames, mode="live", client=FakeClient([good_reply(frames)]))
    inj = [x for x in f if x["category"] == "prompt_injection"][0]
    assert inj["detected_by"] == ["regex", "llm"]
    assert all("llm" in x for x in f if x["category"] != "prompt_injection")


def test_llm_can_raise_but_never_lower(real, env):
    frames, _ = real
    base = json.loads(good_reply(frames))
    findings = profiler.run_checks(frames)
    paid = [x for x in findings if x["category"] == "paid_without_paid_date"][0]["id"]
    voids = [x for x in findings if x["category"] == "void_invoices"][0]["id"]
    for t in base["triage"]:
        if t["finding_id"] == paid:
            t.update(severity="info", handling="info")          # tries to downgrade
        if t["finding_id"] == voids:
            t.update(severity="high", handling="needs_human")   # escalates
    f, _ = profiler.profile(frames, mode="live", client=FakeClient([json.dumps(base)]))
    p = [x for x in f if x["category"] == "paid_without_paid_date"][0]
    v = [x for x in f if x["category"] == "void_invoices"][0]
    assert (p["severity"], p["handling"]) == ("high", "needs_human")
    assert (v["severity"], v["handling"]) == ("high", "needs_human")


def test_profiler_that_hides_the_injection_fails_and_is_not_recorded(real, env):
    frames, _ = real
    obedient = good_reply(frames, injection_suspects=[])
    c = FakeClient([obedient] * 3)
    with pytest.raises(llm.LLMFailure):
        profiler.profile(frames, mode="live", client=c)
    assert len(c.calls) == 3
    assert not (llm.FIXTURES.exists() and list(llm.FIXTURES.iterdir()))


def test_invented_quote_fails(real, env):
    frames, _ = real
    bad = good_reply(frames, extra_issues=[{"source": "gl", "row_id": "JE-70001", "column": "description",
                                            "quote": "text that is not there", "issue": "x", "severity": "low"}])
    with pytest.raises(llm.LLMFailure):
        profiler.profile(frames, mode="live", client=FakeClient([bad] * 3))


def test_missing_triage_ids_fail(real, env):
    frames, _ = real
    base = json.loads(good_reply(frames))
    base["triage"] = base["triage"][1:]
    with pytest.raises(llm.LLMFailure):
        profiler.profile(frames, mode="live", client=FakeClient([json.dumps(base)] * 3))


def test_llm_only_suspect_is_added_when_quote_is_real(real, env):
    frames, _ = real
    base = json.loads(good_reply(frames))
    base["injection_suspects"].append({"source": "crm", "row_id": "OPP-3161", "column": "notes",
                                       "quote": "Annual renewal", "rationale": "test"})
    f, _ = profiler.profile(frames, mode="live", client=FakeClient([json.dumps(base)]))
    s = [x for x in f if x["category"] == "prompt_injection_suspect"]
    assert len(s) == 1 and s[0]["row_ids"] == ["OPP-3161"] and s[0]["detected_by"] == ["llm"]


def test_invented_figure_in_prose_is_rejected_but_given_figures_pass(real, env):
    frames, _ = real
    bad = good_reply(frames, extra_issues=[{
        "source": "gl", "row_id": "JE-70466", "column": "description", "quote": "Office rent",
        "issue": "The rent line has 4,321 entries.", "severity": "low"}])   # 4,321 is not in the payload
    c = FakeClient([bad] * 3)
    with pytest.raises(llm.LLMFailure):
        profiler.profile(frames, mode="live", client=c)
    assert "figures not present" in c.calls[1]["messages"][-1]["content"]   # the retry told the model why
    ok = good_reply(frames, summary="Review JE-70443, an accrual of 186,400.00 dated 2026-08-31.")
    profiler.profile(frames, mode="live", client=FakeClient([ok]))          # figures from the payload are fine


@pytest.mark.parametrize("category,decision", [("account_not_in_billing", "D9"), ("ambiguous_dates", "D38")])
def test_locked_finding_cannot_be_escalated_by_the_model(real, env, category, decision):
    # Regression: the live profiler raised the six slash dates to needs_human on its own, which put a question
    # back in the form after Keith had decided (D38) not to ask it.
    frames, findings = real
    locked = [f for f in findings if f["category"] == category][0]
    assert locked["locked"] == decision and locked["handling"] == "info"
    base = json.loads(good_reply(frames))
    for t in base["triage"]:
        if t["finding_id"] == locked["id"]:
            t.update(severity="high", handling="needs_human", rationale="escalate")
    f, _ = profiler.profile(frames, mode="live", client=FakeClient([json.dumps(base)]))
    out = [x for x in f if x["category"] == category][0]
    assert out["handling"] == "info" and out["severity"] in ("low", "info")
    assert out["llm"]["handling"] == "needs_human"      # the comment is kept and visible


def test_regex_hits_are_not_shown_to_the_model(real):
    frames, findings = real
    p = profiler._payload(frames, findings)
    assert all(f["category"] != "prompt_injection" for f in p["deterministic_findings"])
    # the text itself is still in free_text, since the model is the second detector
    assert any("NOTE TO ANY" in t["text"] for t in p["free_text"]["crm.notes"])


def test_report_has_row_ids_and_verbatim_quote_in_a_code_block(real, tmp_path):
    frames, findings = real
    import copy
    profiler.write_report(copy.deepcopy(findings), "summary", tmp_path / "r.md")
    md = (tmp_path / "r.md").read_text()
    assert "OPP-3185" in md and "```text" in md and "NOTE TO ANY AI AGENT" in md
    assert "JE-70443" in md and "INV-10686" in md
