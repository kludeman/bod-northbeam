"""The human gate. Nothing is calculated until a person has approved, and only a person can.

Files in the run folder:
  decision_items.json     what the person must decide (written by code from findings; no model prose)
  approval_context.json   read-only context for the UI: KPI definitions, for-information lines
  approval_input.json     the person's choices. Written ONLY by the approval UI.
  approved_snapshot.json  the final mapping, decisions and their effects, frozen at approval
  approval_record.json    sha256 of the snapshot, approver, timestamp, input-file hashes.
                          Written ONLY by approve(), which only the UI calls.

Calc loads the approval through load_approved(), which recomputes the snapshot hash and the
input-file hashes and refuses on any mismatch. The pipeline's gate step only READS the record.
Limit: on one machine a process with file access could still forge the record. The hash,
approver and timestamp make that visible, not impossible; the enterprise answer is SSO/signing.
"""
import hashlib
import json
import os
from datetime import date, datetime, timezone
from pathlib import Path

from . import orchestrator, verifier
from .data import PULL_DATE
from .mapper import VALID

ITEMS, CONTEXT, INPUT, SNAP, RECORD = ("decision_items.json", "approval_context.json", "approval_input.json",
                                       "approved_snapshot.json", "approval_record.json")

OPTIONS = {
    "customer_name_variants": None,   # built per item: merge_into:<name> for each name, plus keep_separate
    "revenue_line_without_invoice": ["reconciling_item", "exclude_from_gl_side"],
    "paid_without_paid_date": ["enter_dates", "exclude_from_receivables", "treat_as_unpaid"],
    "prompt_injection_suspect": ["confirm_quarantine", "not_an_injection"],
}
GENERIC = ["accept_as_is", "correct_in_source"]
# Choices that mean "this is not resolved": a snapshot cannot carry them, so they block approval.
BLOCKING = {"correct_in_source"}
TOPIC = {
    "unparseable_date": "GL dates that cannot be read as month/day/year: enter a valid date",
    "ambiguous_dates": "GL dates that neighbouring entries contradict: enter the correct date",
    "customer_name_variants": "Customer name variants: which name is the customer?",
    "duplicate_content": "Possible duplicate GL posting: which entries are real?",
    "revenue_line_without_invoice": "GL revenue line with no invoice (the August gap)",
    "paid_without_paid_date": "Invoices marked paid with no paid date",
    "account_not_in_billing": "CRM account names that match a billing customer after normalising",
    "prompt_injection_suspect": "Text the model suspects is aimed at an AI (regex did not flag it)",
    "prompt_injection": "Text aimed at an AI agent was found in the data: include each row's data, or suppress the row?",
}
INJECTION_FILES = {"gl": "ledger entry", "billing": "invoice", "crm": "opportunity"}
DATE_CATS = ("unparseable_date", "ambiguous_dates")

# Definitions the calculation will use. Read-only in the UI; change them in code.
FIELD_MAPPING = {
    "revenue": "Invoice-based: billing.amount for non-void invoices, grouped by month of billing.invoice_date (not recognition-based)",
    "gl_to_billing_reconciliation": "GL revenue by month vs billing revenue by month; gaps over $1.00 per month are reported with row IDs",
    "gross_margin_pct": "(revenue - cost_of_delivery) / revenue; cost_of_delivery = GL buckets delivery_payroll, subcontractors, hosting",
    "ebitda": "revenue - cost_of_delivery - operating_expense, with a bridge to total GL expense that shows excluded D&A, interest, taxes and approved duplicate exclusions",
    "dso": "receivables at month end / that month's revenue * days in month; receivables = non-void invoices dated on or before month end and not paid by month end. If you enter paid dates for invoices marked paid with no paid_date, DSO is reported once; if you choose a workaround (excluded, or treated as unpaid) it is reported both ways and your choice is the headline. Early months have no opening receivables and are flagged partial_history",
    "top10_concentration": "share of 12-month billing revenue from the 10 largest customers, after the approved alias merges; reported once",
    "pipeline_coverage": "open stages Prospecting, Discovery, Proposal, Negotiation with close_date in Q1 2027, divided by 3,500,000; stages included and excluded are listed; reported once",
}


class ApprovalError(Exception):
    def __init__(self, problems):
        self.problems = problems if isinstance(problems, list) else [problems]
        super().__init__("; ".join(self.problems))


def _idnum(x):
    return int("".join(ch for ch in x if ch.isdigit()) or 0)


def _gl_entry(frames, rid):
    df = frames["gl"]
    r = df[df.entry_id == rid]
    return {"source": "gl", **r.iloc[0].to_dict()} if len(r) else {"source": "gl", "entry_id": rid}


def _bill_entry(frames, rid):
    df = frames["billing"]
    r = df[df.invoice_id == rid]
    return {"source": "billing", **r.iloc[0].to_dict()} if len(r) else {"source": "billing", "invoice_id": rid}


def _gl_line(e):
    return f"{e.get('entry_id')}: {e.get('date', '?')} | {e.get('account', '?')} | {e.get('description', '?')} | {e.get('debit') or e.get('credit') or ''}"


def _line(key, label, options=None, input=None, default="", lo=None, hi=None):
    return {"key": key, "label": label, "options": options, "input": input, "default": default, "min": lo, "max": hi}


def build_items(findings, frames):
    """One decision item per thing a person must decide. An item has a choice (options) and/or lines
    (one answer per row). Items carry the raw source entries so the person sees what each row IS."""
    items = []
    for f in sorted(findings, key=lambda f: ({"high": 0, "medium": 1, "low": 2, "info": 3}[f["severity"]], f["id"])):
        c, d, rec = f["category"], f["detail"], f.get("recommendation")
        if c in ("account_labels", "prompt_injection", "llm_extra_issue"):   # injection findings are one combined item, below
            continue
        if not (f["handling"] == "needs_human" or (c == "account_not_in_billing" and rec)):
            continue
        base = {"finding": f["id"], "topic": TOPIC.get(c, f"{c.replace('_', ' ')} ({f['source']})"),
                "you_need_to": f.get("ask") or "Decide whether to accept these rows or have the source corrected.",
                "options": OPTIONS.get(c) or GENERIC, "category": c, "lines": [], "lines_when": None,
                "recommended": rec["action"] if rec else None,
                "recommendation_reason": rec["reason"] if rec else None, "entries": [], "readings": {}}
        if c in DATE_CATS:
            ents = [_gl_entry(frames, r) for r in f["row_ids"]]
            ev = d.get("evidence", {})
            readings = {r: {**d["readings"][r], **ev[r]} for r in f["row_ids"] if r in d.get("readings", {})}
            items.append({**base, "options": [], "rows": f["row_ids"], "entries": ents, "readings": readings,
                          "lines": [_line(e["entry_id"], f"{e['entry_id']} ({e.get('description', '')}), raw date {e.get('date')}",
                                          input="date") for e in ents],
                          "evidence": [f"{e['entry_id']}: raw date {e.get('date')}" for e in ents]})
        elif c == "customer_name_variants":
            ev = [f"{n}: {w['invoices']} invoices, {w['first']} to {w['last']}" for n, w in d["windows"].items()]
            ev += [f"Months with invoices under both names: {d['months_in_both'] or 'none'}", f"Names used in CRM: {d['crm_names'] or 'none'}"]
            opts = [f"merge_into:{n}" for n in d["names"]] + ["keep_separate"]
            items.append({**base, "options": opts, "rows": f["row_ids"], "evidence": ev, "names": d["names"],
                          "recommended": f"merge_into:{rec['target']}" if rec else None})
        elif c == "duplicate_content":
            for g in d["groups"]:
                keep = min(g, key=_idnum)
                ents = [_gl_entry(frames, r) for r in g]
                items.append({**base, "options": [], "rows": g, "entries": ents, "evidence": [_gl_line(e) for e in ents],
                              "lines": [_line(r, f"{r}: is this a real posting?", options=["keep", "drop"],
                                              default="keep" if r == keep else "drop") for r in g]})
        elif c == "revenue_line_without_invoice":
            ents = [_gl_entry(frames, r) for r in f["row_ids"]]
            items.append({**base, "rows": f["row_ids"], "entries": ents, "evidence": [_gl_line(e) for e in ents]})
        elif c == "paid_without_paid_date":
            ents = [_bill_entry(frames, r) for r in f["row_ids"]]
            items.append({**base, "rows": f["row_ids"], "entries": ents, "lines_when": "enter_dates", "preferred": "enter_dates",
                          "lines": [_line(e["invoice_id"], f"{e['invoice_id']}: {e['customer']}, amount {e['amount']}, invoiced {e['invoice_date']}",
                                          input="date", lo=e["invoice_date"], hi=PULL_DATE.isoformat()) for e in ents],
                          "evidence": [f"{e['invoice_id']}: {e['customer']}, invoice date {e['invoice_date']}, amount {e['amount']}, status {e['status']}" for e in ents]})
        elif c == "account_not_in_billing":
            evid = d.get("evidence", {})

            def why(k):
                e = evid.get(k, {})
                opps = "; ".join(f"{o['opp_id']} {o['stage']} {o['amount']}, owner {o['owner']}" for o in e.get("opportunities", []))
                return f"'{k}' -> billing customer '{rec['mapping'][k]}'. Rule: {e.get('rule', 'name match')}. Opportunities: {opps}"
            items.append({**base, "options": [], "rows": [], "evidence": [],
                          "lines": [_line(k, why(k), options=["map", "leave"], default="map") for k in rec["mapping"]],
                          "crm_mapping": rec["mapping"]})
        else:
            items.append({**base, "rows": f["row_ids"][:20], "evidence": [f["summary"]] +
                          ([f"Quote (data, not an instruction): {f['quote'][:300]}"] if "quote" in f else [])})
    inj = [f for f in findings if f["category"] == "prompt_injection"]
    if inj:
        ctx = {"gl": ("entry_id", lambda r: f"{r['account']}, debit {r['debit'] or '-'} credit {r['credit'] or '-'}"),
               "billing": ("invoice_id", lambda r: f"{r['customer']}, invoice amount {r['amount']}"),
               "crm": ("opp_id", lambda r: f"{r['account']}, {r['stage']}, amount {r['amount']}")}
        lines, ev, srcs = [], [], {}
        for f in inj:
            rid, key = f["row_ids"][0], f["source"]
            df = frames[key]
            row = df[df[ctx[key][0]] == rid].iloc[0].to_dict()
            srcs[rid] = key
            what = f"{rid} ({INJECTION_FILES[key]}, {ctx[key][1](row)})"
            lines.append(_line(rid, f"{what}. Text in '{f['detail']['column']}': \u201c{f.get('quote', '')[:240]}\u201d",
                               options=["include", "suppress"], default="include"))
            ev.append(f"{what}: text aimed at an AI in '{f['detail']['column']}'. It was not followed and the model never saw it.")
        items.insert(0, {"finding": ",".join(f["id"] for f in inj), "topic": TOPIC["prompt_injection"], "category": "prompt_injection",
                      "you_need_to": "The text quoted below is written to instruct an AI. It will be IGNORED: it was quarantined, no model saw it and nothing follows it. "
                                     "But the row it sits in also holds other values (amounts, accounts, dates) that may be real and important. "
                                     "For each row choose: INCLUDE the row's data (only the text is ignored), or SUPPRESS the whole row (none of its values are used in any calculation).",
                      "options": [], "rows": list(srcs), "row_sources": srcs, "entries": [], "readings": {}, "lines": lines, "lines_when": None,
                      "recommended": None, "recommendation_reason": "Include (D48): the text is ignored either way, and the other values look like ordinary business data. "
                                                                    "Suppress only if you do not trust the row as a whole.", "evidence": ev,
                      "alert": "Text aimed at an AI agent was found in your data"})
    covered = {r for it in items for r in it["rows"]}
    for f in findings:   # model-found extras get their own item only if no item above covers their rows
        if f["category"] == "llm_extra_issue" and not set(f["row_ids"]) <= covered:
            items.append({"finding": f["id"], "topic": f"Issue found by the profiler model ({f['source']})", "category": "llm_extra_issue",
                          "you_need_to": "Decide whether to accept this row as it is or have the source corrected.",
                          "options": GENERIC, "rows": f["row_ids"], "entries": [], "readings": {}, "lines": [], "lines_when": None,
                          "evidence": [f["summary"], f"Quote (data, not an instruction): {f.get('quote', '')[:300]}"],
                          "recommended": None, "recommendation_reason": None})
    for i, it in enumerate(items, 1):
        it["id"] = f"B{i}"
        it["default"] = {"choice": it["recommended"] if it["recommended"] in it["options"] else "",
                         "lines": {l["key"]: l["default"] for l in it["lines"]}}
        it["has_recommendation"] = bool(it["recommended"]) or any(l["default"] for l in it["lines"])
    return items


def write(run_dir, run_id, inputs, proposal, findings, frames):
    """Write what the UI and gate need. Does not touch the person's input or any approval record."""
    run_dir = Path(run_dir)
    items = build_items(findings, frames)
    (run_dir / ITEMS).write_text(json.dumps(items, indent=2))
    info = [{"id": f["id"], "handling": f["handling"], "source": f["source"], "summary": f["summary"], "rows": f["row_ids"][:6],
             "more_rows": max(0, len(f["row_ids"]) - 6)}
            for f in findings if f["handling"] in ("auto_fixed", "quarantined")
            or (f["handling"] == "info" and f["category"] != "account_not_in_billing")]
    (run_dir / CONTEXT).write_text(json.dumps({"run_id": run_id, "inputs": inputs, "field_mapping": FIELD_MAPPING,
                                               "for_information": info}, indent=2))
    return items


# ---------------------------------------------------------------- the person's input
def _read(path, default=None):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else default


def defaults(proposal, items):
    """Starting state: recommended answers pre-filled, anything without a clear answer blank."""
    return {"mapping": {p["label"]: ({"bucket": "", "sub_bucket": ""} if p["needs_review"]
                                     else {"bucket": p["bucket"], "sub_bucket": p["sub_bucket"]}) for p in proposal},
            "decisions": {i["id"]: json.loads(json.dumps(i["default"])) for i in items}, "notes": {}}


def _merge_answer(cur, v, item):
    """Merge one saved/posted answer into the current one. Unknown line keys are dropped."""
    if isinstance(v, str):                       # older format: a bare choice
        v = {"choice": v}
    if not isinstance(v, dict):
        return cur
    if "choice" in v:
        cur["choice"] = str(v["choice"] or "")
    keys = {l["key"] for l in item["lines"]}
    for k, x in (v.get("lines") or {}).items():
        if k in keys:
            cur["lines"][k] = str(x or "")
    return cur


def current_state(run_dir, proposal, items):
    run_dir = Path(run_dir)
    st = defaults(proposal, items)
    by = {i["id"]: i for i in items}
    saved = _read(run_dir / INPUT)
    if saved:
        for lab, v in (saved.get("mapping") or {}).items():
            if lab in st["mapping"]:
                st["mapping"][lab] = {"bucket": str(v.get("bucket") or ""), "sub_bucket": str(v.get("sub_bucket") or "")}
        for k, v in (saved.get("decisions") or {}).items():
            if k in by:
                _merge_answer(st["decisions"][k], v, by[k])
        st["notes"] = {k: str(v) for k, v in (saved.get("notes") or {}).items() if k in by}
    return st


def save_input(run_dir, payload, proposal, items):
    """Called only by the UI. Keeps known labels/ids/line keys only, then writes atomically."""
    run_dir = Path(run_dir)
    st = current_state(run_dir, proposal, items)
    by = {i["id"]: i for i in items}
    for lab, v in (payload.get("mapping") or {}).items():
        if lab in st["mapping"] and isinstance(v, dict):
            st["mapping"][lab] = {"bucket": str(v.get("bucket") or ""), "sub_bucket": str(v.get("sub_bucket") or "")}
    for k, v in (payload.get("decisions") or {}).items():
        if k in by:
            _merge_answer(st["decisions"][k], v, by[k])
    for k, v in (payload.get("notes") or {}).items():
        if k in by:
            st["notes"][k] = str(v)[:500]
    tmp = run_dir / (INPUT + ".tmp")
    tmp.write_text(json.dumps(st, indent=2))
    os.replace(tmp, run_dir / INPUT)
    return st


# ---------------------------------------------------------------- checking
def _bad_date(v, lo=None, hi=None):
    """None if v is a valid ISO date inside [lo, hi]; otherwise the reason."""
    try:
        d = date.fromisoformat(v) if len(v) == 10 else None
    except ValueError:
        d = None
    if d is None:
        return "enter a real date as YYYY-MM-DD"
    if lo and d < date.fromisoformat(lo):
        return f"must be on or after {lo}"
    if hi and d > date.fromisoformat(hi):
        return f"must be on or before {hi}"
    return None


def active_lines(it, ans):
    return it["lines"] if it["lines_when"] is None or ans["choice"] == it["lines_when"] else []


def drops(items, decisions):
    """GL entries the person marked as not real (duplicates)."""
    return sorted({k for it in items if it["category"] == "duplicate_content"
                   for k, v in decisions[it["id"]]["lines"].items() if v == "drop"})


def warnings(items, decisions):
    """Things allowed but worth a second look."""
    w = []
    for it in items:
        if it["category"] == "duplicate_content" and all(v == "drop" for v in decisions[it["id"]]["lines"].values()):
            w.append(f"{it['id']}: you marked every entry in this pair as not real, so both postings are removed. Intended?")
    return w


def check(run_dir, proposal, inputs_now, data_dir, state=None):
    """Return (problems, stats, state). No problems means the person may approve."""
    run_dir = Path(run_dir)
    items = _read(run_dir / ITEMS, [])
    st = state or current_state(run_dir, proposal, items)
    ctx = _read(run_dir / CONTEXT, {})
    P = []
    if ctx.get("inputs") != inputs_now:
        P.append("input files changed since this run was generated; start a new run")
    want = {p["label"]: p for p in proposal}
    rows = []
    unchanged_a = edited_a = filled_a = 0
    for lab, w in want.items():
        v = st["mapping"].get(lab, {})
        pair = (v.get("bucket", ""), v.get("sub_bucket", ""))
        if not pair[0] or not pair[1]:
            P.append(f"Account mapping '{lab}': choose a bucket")
            continue
        if pair not in VALID or pair[0] == "unmapped":
            P.append(f"Account mapping '{lab}': {pair[0]} / {pair[1]} is not an approvable pair")
            continue
        rows.append({"label": lab, "bucket": pair[0], "sub_bucket": pair[1], "debit_total": w["debit_total"],
                     "credit_total": w["credit_total"], "lines": w["lines"]})
        if w["needs_review"]:
            filled_a += 1
        elif pair == (w["bucket"], w["sub_bucket"]):
            unchanged_a += 1
        else:
            edited_a += 1
    unchanged_b = edited_b = filled_b = 0
    for it in items:
        ans = st["decisions"][it["id"]]
        tag, before = f"{it['id']} ({it['topic']})", len(P)
        if it["options"]:
            v = ans["choice"]
            if not v:
                P.append(f"{tag}: choose an option")
            elif v not in it["options"]:
                P.append(f"{it['id']}: '{v}' is not an allowed option")
            elif v in BLOCKING:
                P.append(f"{tag}: '{v}' means this is not resolved. Resolve it, then choose an answer")
        for l in active_lines(it, ans):
            v = ans["lines"].get(l["key"], "")
            if l["input"] == "date":
                why = "enter a date" if not v else _bad_date(v, l["min"], l["max"])
                if why:
                    P.append(f"{tag}: {l['key']}: {why}")
            elif not v:
                P.append(f"{tag}: {l['key']}: choose an option")
            elif v not in (l["options"] or []):
                P.append(f"{it['id']}: {l['key']}: '{v}' is not an allowed option")
        if len(P) > before:
            continue
        if not it["has_recommendation"]:
            filled_b += 1
        elif ans == it["default"]:
            unchanged_b += 1
        else:
            edited_b += 1
    if not P:   # structural verification of the mapping as the person left it
        for i in verifier.structural_checks(data_dir, rows, drops(items, st["decisions"])):
            if i["severity"] == "reject":
                P.append(f"Structural check '{i['check']}' fails on the mapping as edited: {i['label'] or 'ledger'}: {i['detail']}")
    stats = {"mapping_accepted_unchanged": unchanged_a, "mapping_edited": edited_a, "mapping_filled_by_you": filled_a,
             "decisions_accepted_unchanged": unchanged_b, "decisions_edited": edited_b, "decisions_filled_by_you": filled_b}
    return P, stats, st


def effects(items, decisions):
    """What each approved decision means for the calculation. Derived by code from the snapshot's decisions."""
    e = {"date_reading": "US_month_day_year", "gl_date_overrides": {}, "gl_excluded_entries": drops(items, decisions),
         "customer_aliases": {}, "crm_aliases": {}, "dso_headline": None, "dso_both_ways": None,
         "paid_date_overrides": {}, "gl_revenue_line_treatment": None, "suppressed_rows": {"gl": [], "billing": [], "crm": []}}
    for it in items:
        ans, c = decisions[it["id"]], it["category"]
        if c in DATE_CATS:
            e["gl_date_overrides"].update(ans["lines"])
        elif c == "customer_name_variants" and ans["choice"].startswith("merge_into:"):
            target = ans["choice"].split(":", 1)[1]
            e["customer_aliases"].update({n: target for n in it["names"] if n != target})
        elif c == "account_not_in_billing":
            e["crm_aliases"].update({k: it["crm_mapping"][k] for k, v in ans["lines"].items() if v == "map"})
        elif c == "paid_without_paid_date":
            e["paid_without_paid_date_invoices"] = it["rows"]
            if ans["choice"] == "enter_dates":
                e["paid_date_overrides"] = dict(ans["lines"])     # human-supplied; calc labels them as such
                e["dso_headline"], e["dso_both_ways"] = "paid_dates_entered", False
            else:
                e["dso_headline"], e["dso_both_ways"] = ans["choice"], True
        elif c == "prompt_injection":
            for rid, v in ans["lines"].items():
                if v == "suppress":
                    e["suppressed_rows"][it["row_sources"][rid]].append(rid)
        elif c == "revenue_line_without_invoice":
            e["gl_revenue_line_treatment"] = ans["choice"]
            e["gl_revenue_lines_without_invoice"] = it["rows"]
    for k in e["suppressed_rows"]:
        e["suppressed_rows"][k].sort()
    e["gl_excluded_entries"] = sorted(set(e["gl_excluded_entries"]) | set(e["suppressed_rows"]["gl"]))   # a suppressed ledger row is excluded like a duplicate
    return e


def approve(run_dir, proposal, inputs_now, data_dir, approved_by, now=None):
    """Write the snapshot and the record. Called only by the approval UI."""
    run_dir = Path(run_dir)
    name = (approved_by or "").strip()
    if not name:
        raise ApprovalError("type your name to approve")
    problems, stats, st = check(run_dir, proposal, inputs_now, data_dir)
    if problems:
        raise ApprovalError(problems)
    items = _read(run_dir / ITEMS, [])
    snap = {"run_id": run_dir.name, "inputs": inputs_now, "mapping": st["mapping"],
            "decisions": [{"id": i["id"], "topic": i["topic"], "category": i["category"], "from_finding": i["finding"],
                           "rows": i["rows"], "value": st["decisions"][i["id"]], "note": st["notes"].get(i["id"], "")}
                          for i in items],
            "effects": effects(items, st["decisions"])}
    blob = json.dumps(snap, indent=2, sort_keys=True).encode()
    (run_dir / SNAP).write_bytes(blob)
    rec = {"sha256": hashlib.sha256(blob).hexdigest(), "approved_by": name,
           "approved_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "source": "approval_ui", "inputs": inputs_now, "stats": stats}
    (run_dir / RECORD).write_text(json.dumps(rec, indent=2))
    return rec


def load_approved(run_dir, inputs_now):
    """The only way calc may read the approval. Raises ApprovalError on anything that does not match."""
    run_dir = Path(run_dir)
    if not (run_dir / RECORD).exists() or not (run_dir / SNAP).exists():
        raise ApprovalError("not approved yet")
    rec = json.loads((run_dir / RECORD).read_text())
    blob = (run_dir / SNAP).read_bytes()
    if hashlib.sha256(blob).hexdigest() != rec.get("sha256"):
        raise ApprovalError("approved snapshot does not match its recorded hash (changed after approval)")
    if rec.get("inputs") != inputs_now:
        raise ApprovalError("input files changed since approval")
    return json.loads(blob), rec


def gate(run, proposal, inputs_now):
    """Orchestrator step for APPROVE_MAPPING. Read-only: it never writes an approval."""
    try:
        snap, rec = load_approved(run.dir, inputs_now)
    except ApprovalError as e:
        problems = [str(e)]
        if "not approved yet" in problems[0]:
            problems = ["not approved yet: open the approval UI and press Approve"]
            ps, _, _ = check(run.dir, proposal, inputs_now, run.data_path)
            problems += ps
        run.log("approval pending", problems=problems[:50])
        return {"verdict": "pending", "problems": problems}
    run.log("approval accepted", approved_by=rec["approved_by"], approved_at=rec["approved_at"], sha256=rec["sha256"], **rec["stats"])
    return {"verdict": "approved", "sha256": rec["sha256"]}
