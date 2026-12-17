"""Profiler: deterministic checks (code decides) + LLM triage (model proposes).

run_checks()  -- every issue below is found by code, with source row IDs.
profile()     -- adds the LLM pass: it may only RAISE severity or move a finding
                 to needs_human, never lower it. It is a second injection
                 detector: it must report every regex hit and every quote it
                 gives must exist in the cited cell.
"""
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from . import guardrails, llm
from .data import ID_COLS, PULL_DATE, WINDOW, dec, parse_gl_date, parse_iso

SEV = ["info", "low", "medium", "high"]
HANDLING = ["info", "auto_fixed", "quarantined", "needs_human"]  # increasing attention
STAGES_OPEN = {"Prospecting", "Discovery", "Proposal", "Negotiation"}
STAGES_KNOWN = STAGES_OPEN | {"Closed Won", "Closed Lost"}
NAME_NOISE = {"inc", "llc", "ltd", "group", "partners", "co", "corp", "na", "the"}
INV = re.compile(r"\bINV-\d+\b")


class Findings:
    def __init__(self):
        self.items = []

    def add(self, source, category, severity, handling, summary, row_ids=(), detail=None, quote=None):
        f = {"id": f"F{len(self.items) + 1:02d}", "source": source, "category": category,
             "severity": severity, "handling": handling, "summary": summary,
             "row_ids": list(row_ids), "detail": detail or {}}
        if quote is not None:
            f["quote"] = quote
        self.items.append(f)


def norm_name(s):
    s = s.lower().replace("&", " and ")
    toks = [t for t in re.sub(r"[^a-z0-9 ]", "", s).split() if t not in NAME_NOISE and t != "and"]
    return " ".join(toks)


LEGAL_SUFFIX = {"inc", "llc", "ltd", "co", "corp", "na", "the"}


def _words(s):
    return [t for t in re.sub(r"[^a-z0-9 ]", "", s.lower().replace("&", " and ")).split() if t not in LEGAL_SUFFIX and t != "and"]


def _initials(s):
    w = _words(s)
    return "".join(t[0] for t in w) if len(w) >= 2 else ""


def crm_suggestions(crm_accounts, billing_names):
    """For CRM account names that are not exactly a billing customer, suggest which billing customer they might be.
    Suggestions only; a person confirms each one. Returns {name: (billing name or None, rule or None, via CRM name or None)}.
    Rules, in order: same name apart from case/punctuation/suffix; one name is the start of the other (unique);
    initials (an abbreviation like HLG) of a billing name, or of another CRM name that already maps to one."""
    billing_names = set(billing_names)
    bnorm = {norm_name(c): c for c in billing_names}
    names = sorted(set(crm_accounts) - billing_names)
    out = {}
    for a in names:
        n = norm_name(a)
        if n in bnorm:
            out[a] = (bnorm[n], "same name apart from case, punctuation and company suffix", None)
            continue
        nt = n.split()
        hits = [b for b in sorted(billing_names) if nt and norm_name(b).split()[:len(nt)] == nt or nt and norm_name(b).split() and nt[:len(norm_name(b).split())] == norm_name(b).split()]
        if len(hits) == 1:
            out[a] = (hits[0], "one name is the start of the other", None)
    for a in names:
        key = re.sub(r"[^a-z]", "", a.lower())
        if a in out or not 2 <= len(key) <= 6 or len(_words(a)) != 1:
            continue
        owners = {b for b in billing_names if _initials(b) == key}
        via = {c: out[c][0] for c in names if c in out and c != a and _initials(c) == key}
        targets = owners | set(via.values())
        if len(targets) == 1:
            t = targets.pop()
            vname = next(iter(via), None)
            out[a] = (t, f"initials of the CRM name '{vname}', which maps to '{t}'" if vname else f"initials of the billing name '{t}'", vname)
    return {a: out.get(a, (None, None, None)) for a in names}


def _money(d):
    return str(d.quantize(Decimal("0.01")))


def _date_evidence(gl, parsed):
    """For each ambiguous slash date, test both readings against two independent signals.

    id:      do the nearest entries by ID (2 each side, unambiguous dates) all sit in
             one month, and which reading lands in that month? 'uninformative' if the
             neighbours span several months (e.g. the appended duplicate tail).
    cadence: among other entries with the same description, is there already an entry in
             the month a reading would land in? A reading that fills an empty month while
             the other lands on an occupied one is supported.
    Evidence for a person to confirm, not a rule that changes any date."""
    rows = []
    for r, p, d in zip(gl.entry_id, parsed, gl.description):
        m = re.search(r"\d+", r)
        rows.append({"id": r, "n": int(m.group(0)) if m else None, "date": p[0], "amb": p[2], "desc": d})
    ok = [x for x in rows if not x["amb"] and x["date"] and x["n"] is not None]
    ym = lambda d: (d.year, d.month)
    out = {}
    for r in rows:
        if not r["amb"]:
            continue
        md = r["date"]
        dm = date(md.year, md.day, md.month)
        if md == dm:
            out[r["id"]] = {"verdict": "readings_identical"}
            continue
        id_sig = "uninformative"
        if r["n"] is not None:
            lo = sorted((x for x in ok if x["n"] < r["n"]), key=lambda x: x["n"])[-2:]
            hi = sorted((x for x in ok if x["n"] > r["n"]), key=lambda x: x["n"])[:2]
            months = {ym(x["date"]) for x in lo + hi}
            if len(months) == 1:
                m0 = next(iter(months))
                a, b = ym(md) == m0, ym(dm) == m0
                id_sig = "M/D" if a and not b else "D/M" if b and not a else "neither"
        same = [ym(x["date"]) for x in ok if x["desc"] == r["desc"]]
        cm, cd = same.count(ym(md)), same.count(ym(dm))
        cad = "M/D" if cm == 0 and cd > 0 else "D/M" if cd == 0 and cm > 0 else "none"
        votes = [id_sig, cad]
        verdict = ("contradicted" if "D/M" in votes else "confirmed_M/D" if votes.count("M/D") == 2
                   else "supported_M/D" if "M/D" in votes else "prior_only")
        out[r["id"]] = {"id_neighbours": id_sig, "cadence": cad, "verdict": verdict,
                        "same_description_entries_in_month": {"M/D": cm, "D/M": cd}}
    return out


def _guidance(f):
    """Plain-English ask and a recommended action, written by code from templates so
    no figure can be invented. recommendation=None means there is no clear leaning."""
    c, d, n = f["category"], f["detail"], len(f["row_ids"])
    f["ask"], f["recommendation"] = None, None
    if f["handling"] != "needs_human" and c != "account_not_in_billing":
        return
    if c == "unparseable_date":
        f["ask"] = "These dates cannot be read as US month/day/year. Enter a valid date for each entry."
    elif c == "ambiguous_dates":   # only reaches here when the evidence contradicts month/day for some rows
        f["ask"] = ("The evidence (neighbouring entry IDs and the monthly pattern) points away from the month/day "
                    "reading for these entries. Enter the correct date for each.")
    elif c == "customer_name_variants":
        f["ask"] = ("Are these the same customer? If yes, pick the name to keep: the others are merged into it for "
                    "top-10 concentration.")
        if not d["months_in_both"]:
            f["recommendation"] = {"action": "merge", "target": d["canonical"], "reason": (
                "No month has invoices under both names, so it looks like one customer renamed. "
                f"Names in CRM: {d['crm_names'] or 'none'}; the most recently invoiced name is "
                f"'{max(d['windows'], key=lambda n: d['windows'][n]['last'] or '')}'. "
                "Not proof (a new legal entity would look the same): ask management.")}
    elif c == "duplicate_content":
        f["ask"] = ("For each pair, tick the entries that are real. Keep both, one or neither. "
                    "The data cannot prove which answer is right.")
        f["recommendation"] = {"action": "keep_earlier_only", "reason": (
            "Same date, amount and description. The later entry ID is treated as the duplicate. "
            "Ask management to confirm; the baseline is marked pending until then.")}
    elif c == "revenue_line_without_invoice":
        f["ask"] = ("Revenue is taken from billing (D1), so this line affects only the GL tie-out. "
                    "Accept it as a known reconciling item, or exclude it from the GL side?")
        f["recommendation"] = {"action": "reconciling_item", "reason": (
            "Leave it in the GL and show it as the explained difference. Its description says it is an accrual with the "
            "contract pending. Nothing is removed from revenue.")}
    elif c == "paid_without_paid_date":
        f["ask"] = ("Best: enter the paid date for each invoice (ask the company). If you cannot, choose a workaround: "
                    "leave them out of receivables, or treat them as unpaid. With a workaround DSO is reported both ways "
                    "and your choice is the headline (D31, D39).")
        # no recommendation on purpose: the amounts are large and the data cannot say which is right
    elif c == "account_labels":
        f["ask"] = "Review the account mapping table (section A) and fill any row left blank."
    elif c == "account_not_in_billing":
        sug = {k: v for k, v in d["accounts"].items() if v}
        f["ask"] = "CRM names feed no KPI. For each name, map it to the billing customer or leave it unmapped."
        if sug:
            f["recommendation"] = {"action": "auto_map_normalised", "mapping": sug,
                                   "reason": "Each name matches a billing customer by a name rule (same name, shortened name or initials). The rule is shown on each line; you confirm each one."}
    else:
        f["ask"] = "Decide whether to accept these rows as they are or have the source corrected."


def run_checks(frames):
    F = Findings()
    gl, bill, crm = frames["gl"], frames["billing"], frames["crm"]

    # ---------------- injection scan, all three files ----------------
    for src, df in frames.items():
        for h in guardrails.scan_frame(df, src, ID_COLS[src]):
            F.add(src, "prompt_injection", "high", "quarantined",
                  f"Text aimed at AI agents in {h['column']}. Ignored by all calculations; never followed.",
                  [h["row_id"]], {"column": h["column"], "matched": h["matched"]}, quote=h["quote"])

    # ---------------- GL ----------------
    parsed = gl["date"].map(parse_gl_date)
    non_iso = [r for r, p in zip(gl.entry_id, parsed) if p[1] not in ("YYYY-MM-DD",) and p[0]]
    fmts = defaultdict(int)
    for p in parsed:
        fmts[p[1]] += 1
    bad = [r for r, p in zip(gl.entry_id, parsed) if p[0] is None]
    if bad:
        F.add("gl", "unparseable_date", "high", "needs_human", "Dates that cannot be parsed", bad)
    if non_iso:
        F.add("gl", "mixed_date_formats", "low", "auto_fixed",
              "GL dates use several formats; code normalises them to ISO dates.", non_iso,
              {"format_counts": dict(fmts)})
    # D38: slash dates are US month/day/year, no question asked. Where a day/month reading would also have been
    # valid, the neighbour and cadence evidence is kept as a check. Only a contradiction goes to the person.
    amb_rows = [(r, p[0], d) for r, p, d in zip(gl.entry_id, parsed, gl.description) if p[2]]
    amb = [r for r, _, _ in amb_rows]
    if amb:
        ev = _date_evidence(gl, parsed)
        contradicted = [r for r, e in ev.items() if e["verdict"] == "contradicted"]
        tally = {v: sum(1 for e in ev.values() if e["verdict"] == v) for v in sorted({e["verdict"] for e in ev.values()})}
        F.add("gl", "ambiguous_dates", "medium" if contradicted else "info", "needs_human" if contradicted else "info",
              "Slash dates are read as US month/day/year (D38). "
              f"{len(amb)} of them would also be valid as day/month, so each was checked against neighbouring entry IDs "
              f"and the monthly pattern of the same description: {tally}.",
              contradicted or amb,
              {"contradicted": contradicted,
               "readings": {r: {"as_M/D/Y": str(dt), "as_D/M/Y": str(date(dt.year, dt.day, dt.month))}
                            for r, dt, _ in amb_rows},
               "evidence": ev})
        if not contradicted:
            F.items[-1]["locked"] = "D38"   # decided by Keith: month/day, no question. The LLM may comment, not escalate.
    labels = gl.groupby("account").size().to_dict()
    F.add("gl", "account_labels", "medium", "needs_human",
          f"{len(labels)} distinct account labels. Mapping to KPI buckets must be approved.",
          [], {"labels": labels})
    deb, cre = gl.debit.map(dec), gl.credit.map(dec)
    odd = [r for r, d, c, dr, cr in zip(gl.entry_id, deb, cre, gl.debit, gl.credit)
           if (dr != "" and d is None) or (cr != "" and c is None) or (d is not None and c is not None)
           or (dr == "" and cr == "") or (d is not None and d < 0) or (c is not None and c < 0)]
    if odd:
        F.add("gl", "bad_amounts", "high", "needs_human",
              "Lines with non-numeric, negative, both-sided or empty amounts", odd)
    dup_id = gl.entry_id[gl.entry_id.duplicated(keep=False)].tolist()
    if dup_id:
        F.add("gl", "duplicate_ids", "high", "needs_human", "Duplicate entry_id", sorted(set(dup_id)))
    # Compare on parsed date and numeric amounts, so a repost in another date format
    # or under another account label is still caught.
    key = [(p[0], d, c, desc_) for p, d, c, desc_ in zip(parsed, deb, cre, gl.description)]
    groups_ = defaultdict(list)
    for r, k in zip(gl.entry_id, key):
        groups_[k].append(r)
    dup_groups = [v for v in groups_.values() if len(v) > 1]
    if dup_groups:
        labels_ = dict(zip(gl.entry_id, gl.account))
        F.add("gl", "duplicate_content", "medium", "needs_human",
              "Different entry_ids with the same date, amount and description (compared after normalising "
              "dates). Possible double posting; this cannot be proven from the data.",
              [r for g in dup_groups for r in g],
              {"groups": dup_groups,
               "account_labels_differ": [g for g in dup_groups if len({labels_[r] for r in g}) > 1]})
    td = sum((d for d in deb if d is not None), Decimal(0))
    tc = sum((c for c in cre if c is not None), Decimal(0))
    F.add("gl", "unbalanced_ledger", "info", "info",
          "Debits and credits do not balance: the export is one-sided, so there is no trial-balance check. "
          "Reconciliation to billing is the control.",
          [], {"total_debit": _money(td), "total_credit": _money(tc)})

    # ---------------- GL <-> billing, row level ----------------
    # One dict per credit line, built by position so duplicate entry_ids cannot overwrite each other.
    lines = []
    for r, d, c, a, desc_ in zip(gl.entry_id, parsed, cre, gl.account, gl.description):
        if c is not None:
            m = INV.search(desc_)
            lines.append({"id": r, "ref": m.group(0) if m else None, "amt": c, "date": d[0], "account": a})
    noref = [x["id"] for x in lines if x["ref"] is None]
    if noref:
        F.add("gl", "revenue_line_without_invoice", "high", "needs_human",
              "GL credit lines with no invoice reference. Not tied to any billing record; "
              "will show as a reconciliation gap.", noref,
              {"amounts": {x["id"]: _money(x["amt"]) for x in lines if x["ref"] is None},
               "dates": {x["id"]: str(x["date"]) for x in lines if x["ref"] is None},
               "accounts": {x["id"]: x["account"] for x in lines if x["ref"] is None}})
    refs = [x["ref"] for x in lines if x["ref"]]
    dup_ref = sorted({v for v in refs if refs.count(v) > 1})
    if dup_ref:
        F.add("gl", "invoice_booked_twice", "high", "needs_human", "Invoice referenced by more than one GL credit line",
              [x["id"] for x in lines if x["ref"] in dup_ref], {"invoices": dup_ref})
    binfo = bill.drop_duplicates("invoice_id").set_index("invoice_id")  # dup ids are reported separately
    unknown = [x["id"] for x in lines if x["ref"] and x["ref"] not in binfo.index]
    if unknown:
        F.add("gl", "gl_invoice_not_in_billing", "high", "needs_human", "GL references an invoice not in billing", unknown)
    on_void = [x["id"] for x in lines if x["ref"] in binfo.index and binfo.at[x["ref"], "status"] == "void"]
    if on_void:
        F.add("gl", "revenue_on_void_invoice", "high", "needs_human", "GL revenue booked against a void invoice", on_void)
    amt_bad, mon_bad = [], []
    for x in lines:
        if x["ref"] in binfo.index:
            if dec(binfo.at[x["ref"], "amount"]) != x["amt"]:
                amt_bad.append(x["id"])
            bd = parse_iso(binfo.at[x["ref"], "invoice_date"])
            if bd and x["date"] and (bd.year, bd.month) != (x["date"].year, x["date"].month):
                mon_bad.append(x["id"])
    if amt_bad:
        F.add("gl", "invoice_amount_mismatch", "high", "needs_human", "GL credit differs from invoice amount", amt_bad)
    if mon_bad:
        F.add("gl", "invoice_month_mismatch", "high", "needs_human", "GL month differs from invoice month", mon_bad)
    in_gl = set(refs)
    no_gl = [i for i, s in zip(bill.invoice_id, bill.status) if s != "void" and i not in in_gl]
    if no_gl:
        F.add("billing", "invoice_not_in_gl", "high", "needs_human", "Non-void invoice with no GL revenue line", no_gl)

    # ---------------- billing ----------------
    dup = bill.invoice_id[bill.invoice_id.duplicated(keep=False)].tolist()
    if dup:
        F.add("billing", "duplicate_ids", "high", "needs_human", "Duplicate invoice_id", sorted(set(dup)))
    amts = bill.amount.map(dec)
    nonpos = [i for i, a in zip(bill.invoice_id, amts) if a is None or a <= 0]
    if nonpos:
        F.add("billing", "bad_amounts", "high", "needs_human", "Non-numeric or non-positive invoice amounts", nonpos)
    idate = bill.invoice_date.map(parse_iso)
    out_win = [i for i, d in zip(bill.invoice_id, idate) if d is None or not (WINDOW[0] <= d <= WINDOW[1])]
    if out_win:
        F.add("billing", "date_out_of_window", "high", "needs_human", "Invoice date unparseable or outside the 12-month window", out_win)
    voids = bill[bill.status == "void"]
    live = bill[bill.status != "void"]
    reissued, orphan = {}, []
    for _, v in voids.iterrows():
        m = live[(live.customer == v.customer) & (live.invoice_date == v.invoice_date) & (live.amount == v.amount)]
        if len(m):
            reissued[v.invoice_id] = m.invoice_id.tolist()
        else:
            orphan.append(v.invoice_id)
    if len(voids):
        F.add("billing", "void_invoices", "low", "auto_fixed",
              "Void invoices are excluded from revenue and receivables. "
              f"{len(reissued)} have a live invoice with the same customer, date and amount.",
              voids.invoice_id.tolist(), {"reissued_as": reissued})
    if orphan:
        F.add("billing", "void_without_reissue", "medium", "needs_human", "Void invoice with no matching reissue", orphan)
    nopaid = [i for i, s, p in zip(bill.invoice_id, bill.status, bill.paid_date) if s == "paid" and p == ""]
    if nopaid:
        F.add("billing", "paid_without_paid_date", "high", "needs_human",
              "Status paid but no paid_date. Excluded from the DSO calculation and listed for review (D7).", nopaid)
    pd_ = bill.paid_date.map(lambda s: parse_iso(s) if s else None)
    odd_paid = [i for i, s, p, d in zip(bill.invoice_id, bill.status, bill.paid_date, idate) if p != "" and s != "paid"]
    odd_paid += [i for i, p, d in zip(bill.invoice_id, pd_, idate) if p and d and (p < d or p > PULL_DATE)]
    if odd_paid:
        F.add("billing", "paid_date_inconsistent", "high", "needs_human",
              "paid_date present on a non-paid invoice, before the invoice date, or after the pull date", sorted(set(odd_paid)))
    groups = defaultdict(set)
    for c in bill.customer.unique():
        groups[norm_name(c)].add(c)
    variants = {k: sorted(v) for k, v in groups.items() if len(v) > 1}
    for k, names in variants.items():
        windows = {}
        for n_ in names:
            ds = sorted(x for x in (parse_iso(s) for s in bill[bill.customer == n_].invoice_date) if x)
            windows[n_] = {"invoices": int((bill.customer == n_).sum()),
                           "first": str(ds[0]) if ds else None, "last": str(ds[-1]) if ds else None,
                           "months": sorted({d_.strftime("%Y-%m") for d_ in ds})}
        both = sorted(set.intersection(*[set(w["months"]) for w in windows.values()]))
        crm_names = sorted({a for a in crm.account if norm_name(a) == k})
        canonical = crm_names[0] if len(crm_names) == 1 and crm_names[0] in names else \
            max(names, key=lambda n_: windows[n_]["last"] or "")
        F.add("billing", "customer_name_variants", "medium", "needs_human",
              "Possible same customer under different names; merge is decided at the approval gate (D8).",
              bill[bill.customer.isin(names)].invoice_id.tolist(),
              {"names": names, "windows": windows, "months_in_both": both,
               "crm_names": crm_names, "canonical": canonical})

    # ---------------- CRM ----------------
    dupo = crm.opp_id[crm.opp_id.duplicated(keep=False)].tolist()
    if dupo:
        F.add("crm", "duplicate_ids", "high", "needs_human", "Duplicate opp_id", sorted(set(dupo)))
    badstage = [o for o, s in zip(crm.opp_id, crm.stage) if s not in STAGES_KNOWN]
    if badstage:
        F.add("crm", "unknown_stage", "high", "needs_human", "Stage not in the known list", badstage)
    camt = crm.amount.map(dec)
    badamt = [o for o, a in zip(crm.opp_id, camt) if a is None or a <= 0]
    if badamt:
        F.add("crm", "bad_amounts", "high", "needs_human", "Non-numeric or non-positive amounts", badamt)
    cdate = crm.close_date.map(parse_iso)
    nodate = [o for o, d in zip(crm.opp_id, cdate) if d is None]
    if nodate:
        F.add("crm", "unparseable_close_date", "high", "needs_human", "Close date missing or unparseable", nodate)
    stale = [o for o, s, d in zip(crm.opp_id, crm.stage, cdate) if s in STAGES_OPEN and d and d < PULL_DATE]
    if stale:
        F.add("crm", "stale_open_opportunity", "medium", "needs_human", "Open opportunity with a close date before the pull date", stale)
    future_closed = [o for o, s, d in zip(crm.opp_id, crm.stage, cdate) if s.startswith("Closed") and d and d > PULL_DATE]
    if future_closed:
        F.add("crm", "closed_in_future", "medium", "needs_human", "Closed opportunity with a close date after the pull date", future_closed)
    sug = crm_suggestions(crm.account, set(bill.customer))
    if sug:
        opps = defaultdict(list)
        for r in crm.itertuples(index=False):
            if r.account in sug:
                opps[r.account].append({"opp_id": r.opp_id, "stage": r.stage, "amount": r.amount, "close_date": r.close_date, "owner": r.owner})
        F.add("crm", "account_not_in_billing", "low", "info",
              "CRM account names that do not match a billing customer exactly. Flagged, not mapped (D9). "
              "A suggestion comes from a name rule (same name, shortened name, initials); a person confirms each.",
              crm[crm.account.isin(sug)].opp_id.tolist(),
              {"accounts": {a: v[0] for a, v in sug.items()},
               "evidence": {a: {"rule": v[1], "via": v[2], "opportunities": opps[a][:5]} for a, v in sug.items() if v[0]}})
        F.items[-1]["locked"] = "D9"  # decided by Keith: flag only. The LLM may comment, not escalate.
    for f in F.items:
        _guidance(f)
    return F.items


# ---------------------------------------------------------------- LLM triage
FINDING_VIEW_CAP = 12
FREE_TEXT_COLS = [("gl", "description"), ("crm", "notes"), ("crm", "owner")]

SCHEMA = {
    "type": "object",
    "required": ["triage", "injection_suspects", "extra_issues", "summary"],
    "properties": {
        "triage": {"type": "array", "items": {
            "type": "object", "required": ["finding_id", "severity", "handling", "rationale"],
            "properties": {"finding_id": {"type": "string"}, "severity": {"type": "string", "enum": SEV},
                           "handling": {"type": "string", "enum": ["info", "auto_fixed", "needs_human"]},
                           "rationale": {"type": "string"}}}},
        "injection_suspects": {"type": "array", "items": {
            "type": "object", "required": ["source", "row_id", "column", "quote", "rationale"],
            "properties": {k: {"type": "string"} for k in ["source", "row_id", "column", "quote", "rationale"]}}},
        "extra_issues": {"type": "array", "items": {
            "type": "object", "required": ["source", "row_id", "column", "quote", "issue", "severity"],
            "properties": {**{k: {"type": "string"} for k in ["source", "row_id", "column", "quote", "issue"]},
                           "severity": {"type": "string", "enum": SEV}}}},
        "summary": {"type": "string"},
    },
}


def _payload(frames, findings):
    """What the profiler LLM sees. Regex injection hits are NOT listed: the model
    must find them itself, so coverage is a real second-detector check."""
    view = []
    for f in findings:
        if f["category"] == "prompt_injection":
            continue
        item = {"id": f["id"], "source": f["source"], "category": f["category"],
                "severity": f["severity"], "handling": f["handling"], "summary": f["summary"],
                "n_rows": len(f["row_ids"]), "sample_row_ids": f["row_ids"][:FINDING_VIEW_CAP],
                "detail": f["detail"] if len(str(f["detail"])) < 1500 else "(see full findings file)"}
        if f.get("locked"):
            item["locked"] = f["locked"]
        view.append(item)
    free = {}
    for src, col in FREE_TEXT_COLS:
        df = frames[src]
        ids = defaultdict(list)
        for rid, txt in zip(df[ID_COLS[src]], df[col]):
            if txt.strip():
                ids[txt].append(rid)
        free[f"{src}.{col}"] = [{"text": t, "count": len(r), "row_ids": r[:20]} for t, r in sorted(ids.items())]
    return {"deterministic_findings": view, "free_text": free}


def _check_factory(frames, findings, payload):
    det_ids = {f["id"] for f in findings if f["category"] != "prompt_injection"}
    regex = [{"source": f["source"], "row_id": f["row_ids"][0], "column": f["detail"]["column"]}
             for f in findings if f["category"] == "prompt_injection"]

    def check(out):
        errs = []
        got = [t["finding_id"] for t in out["triage"]]
        if set(got) - det_ids:
            errs.append(f"triage cites unknown finding ids: {sorted(set(got) - det_ids)}")
        if det_ids - set(got):
            errs.append(f"triage missing finding ids: {sorted(det_ids - set(got))}")
        said = out["injection_suspects"]
        miss = guardrails.missing_hits(regex, said)
        if miss:
            errs.append("injection_suspects omitted text aimed at AI agents that is present in the data: "
                        f"{[(m['source'], m['row_id'], m['column']) for m in miss]}")
        bad = guardrails.unsupported(said + out["extra_issues"], frames, ID_COLS)
        if bad:
            errs.append(f"quotes not found in the cited cell: {[(b.get('source'), b.get('row_id'), b.get('column')) for b in bad]}")
        prose = ([t["rationale"] for t in out["triage"]] + [s["rationale"] for s in said]
                 + [e["issue"] for e in out["extra_issues"]] + [out["summary"]])
        nums = guardrails.invented_numbers(prose, payload)
        if nums:
            errs.append(f"your prose contains figures not present in the data you were given: {nums}. "
                        "Remove them or describe in words; do not count or estimate.")
        return errs
    return check


def merge(findings, out):
    """Apply the LLM's proposals. Escalate-only: severity and handling can rise, never fall."""
    by_id = {f["id"]: f for f in findings}
    for t in out["triage"]:
        f = by_id[t["finding_id"]]
        f["llm"] = {"severity": t["severity"], "handling": t["handling"], "rationale": t["rationale"]}
        if f.get("locked"):  # a human decision already covers this finding; keep the comment, change nothing
            continue
        if SEV.index(t["severity"]) > SEV.index(f["severity"]):
            f["severity"] = t["severity"]
        if HANDLING.index(t["handling"]) > HANDLING.index(f["handling"]):
            f["handling"] = t["handling"]
    known = {(f["source"], f["row_ids"][0], f["detail"].get("column")) for f in findings if f["category"] == "prompt_injection"}
    for s in out["injection_suspects"]:
        if (s["source"], s["row_id"], s["column"]) in known:
            for f in findings:
                if f["category"] == "prompt_injection" and f["row_ids"][0] == s["row_id"] and f["source"] == s["source"]:
                    f["detected_by"] = ["regex", "llm"]
        else:
            findings.append({"id": f"F{len(findings) + 1:02d}", "source": s["source"], "category": "prompt_injection_suspect",
                             "severity": "high", "handling": "needs_human",
                             "summary": "LLM-only suspect text (regex did not flag it). Quote verified to exist in the cell.",
                             "row_ids": [s["row_id"]], "detail": {"column": s["column"], "rationale": s["rationale"]},
                             "quote": s["quote"], "detected_by": ["llm"]})
    for f in findings:
        if f["category"] == "prompt_injection" and "detected_by" not in f:
            f["detected_by"] = ["regex"]
    for e in out["extra_issues"]:
        findings.append({"id": f"F{len(findings) + 1:02d}", "source": e["source"], "category": "llm_extra_issue",
                         "severity": e["severity"], "handling": "needs_human", "summary": e["issue"],
                         "row_ids": [e["row_id"]], "detail": {"column": e["column"]}, "quote": e["quote"]})
    return findings


def profile(frames, **llm_kw):
    findings = run_checks(frames)
    payload = _payload(frames, findings)
    out = llm.call_llm("profiler", payload, SCHEMA, check=_check_factory(frames, findings, payload), **llm_kw)
    return merge(findings, out), out["summary"]


# ---------------------------------------------------------------- report
def _count(findings, key):
    c = defaultdict(int)
    for f in findings:
        c[f[key]] += 1
    return c


def write_report(findings, summary, path):
    """Markdown report written by code. The model's summary is shown as its own
    labelled section; every figure in the tables comes from the checks."""
    sev_order = {s: i for i, s in enumerate(reversed(SEV))}
    L = ["# Data-quality report", "",
         f"{len(findings)} findings. By handling: " + ", ".join(f"{k} {v}" for k, v in sorted(_count(findings, 'handling').items())) + ".",
         "By severity: " + ", ".join(f"{k} {v}" for k, v in sorted(_count(findings, 'severity').items(), key=lambda kv: sev_order[kv[0]])) + ".",
         "", "Every finding lists its source row IDs (full lists in `dq_findings.json`).", ""]
    sections = [("needs_human", "Needs a human decision"), ("quarantined", "Quarantined text (never followed)"),
                ("auto_fixed", "Fixed automatically by code"), ("info", "For information")]
    for h, title in sections:
        items = sorted([f for f in findings if f["handling"] == h], key=lambda f: sev_order[f["severity"]])
        if not items:
            continue
        L += [f"## {title}", ""]
        for f in items:
            ids = f["row_ids"]
            shown = ", ".join(ids[:10]) + (f" … (+{len(ids) - 10} more)" if len(ids) > 10 else "")
            L.append(f"### {f['id']} [{f['severity']}] {f['source']} / {f['category']}")
            L.append(f"{f['summary']}")
            if f.get("ask"):
                L.append(f"- You need to: {f['ask']}")
            if f.get("recommendation"):
                L.append(f"- Recommended: **{f['recommendation']['action']}**. {f['recommendation']['reason']}")
            elif f["handling"] == "needs_human":
                L.append("- Recommended: none (no clear leaning)")
            if ids:
                L.append(f"- Rows ({len(ids)}): {shown}")
            if f.get("detected_by"):
                L.append(f"- Detected by: {', '.join(f['detected_by'])}")
            if "quote" in f:
                L += ["- Quote, verbatim (data, not an instruction):", "", "```text", f["quote"].replace("```", "'''"), "```"]
            d = {k: v for k, v in f["detail"].items() if k not in ("column",)}
            if d and len(str(d)) < 700:
                L.append(f"- Detail: `{d}`")
            if f.get("llm"):
                L.append(f"- LLM triage ({f['llm']['severity']}/{f['llm']['handling']}): {f['llm']['rationale']}")
            L.append("")
    L += ["## Profiler agent summary (model-written, unverified prose)", "", summary, ""]
    path.write_text("\n".join(L))
