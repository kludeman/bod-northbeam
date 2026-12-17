"""The readable report: one static, self-contained HTML file with real tables (no scripts, no markdown).

Built only from files the pipeline already wrote in the run folder (kpi_results.json, dq_findings.json,
approved_snapshot.json, mapping_proposal.json). It is part of the release bundle, so the person signs exactly what they read.
Everything that came from a data file is passed through html.escape: the data holds planted text aimed at AI agents,
and a report must show it as text, never act on it.
"""
import html
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

NAME = "report.html"
Q = Decimal("0.01")

RECON_KIND = {
    "gl_line_without_invoice_reference": "GL revenue line with no invoice reference",
    "gl_line_invoice_not_in_billing": "GL line points at an invoice that is not in billing",
    "gl_line_on_void_invoice": "GL line on a void invoice",
    "gl_line_dated_in_other_month_than_invoice": "GL line dated in a different month than its invoice",
    "invoice_without_gl_line_in_month": "Invoice with no GL revenue line that month",
    "amount_difference": "GL amount differs from the invoice amount",
}
HANDLING = {"auto_fixed": "Fixed automatically", "quarantined": "Quarantined (never followed)",
            "needs_human": "Needed a person's decision", "info": "For information"}
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}

CSS = """
body{font:14px/1.5 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1b2430;background:#f6f7f9;margin:0}
main{max-width:1180px;margin:0 auto;padding:20px 24px 60px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:17px;margin:32px 0 8px;border-bottom:1px solid #d9dee5;padding-bottom:4px}
.muted{color:#5b6675} .small{font-size:12px}
.card{background:#fff;border:1px solid #d9dee5;border-radius:8px;padding:12px 16px;margin:10px 0}
table{border-collapse:collapse;width:100%;background:#fff;margin:6px 0 14px}
th,td{padding:5px 9px;border-bottom:1px solid #e6e9ee;text-align:left;vertical-align:top}
th{background:#eef1f5;font-size:12px;color:#44505f;font-weight:600}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.memo,th.memo{font-style:italic;color:#6a7686;background:#f4f5f7;border-left:2px solid #d9dee5}
tr.tot td{font-weight:600;background:#f6f8fb}
.tag{display:inline-block;padding:0 8px;border-radius:9px;font-size:12px;font-weight:600;background:#eef1f5;color:#44505f}
.ok{background:#e6f3ec;color:#1d7a46} .gap{background:#fff1e2;color:#b4540a} .hi{background:#fdeceb;color:#b3261e}
ul{margin:4px 0;padding-left:20px} li{margin:3px 0} code{background:#eef1f5;padding:1px 4px;border-radius:3px}
"""


def esc(x):
    return html.escape("" if x is None else str(x), quote=True)


def D(x):
    return Decimal(str(x))


def money(x):
    return "n/a" if x is None else f"{D(x).quantize(Q):,}"


def pct(x):
    return "n/a" if x is None else f"{D(x) * 100:.2f}%"


def days(x):
    return "n/a" if x is None else f"{D(x):.1f}"


def nice(s):
    return esc(str(s).replace("_", " ").replace(":", ": "))


def table(headers, rows, num=(), total_last=False, raw=(), memo=()):
    """headers: list of str. rows: list of lists. num: column indexes right-aligned. raw: column indexes holding trusted HTML.
    memo: column indexes shown as a comment (italic, grey): information beside the figures, not part of them."""
    col_cls = lambda i: " ".join(x for x, on in (("n", i in num), ("memo", i in memo)) if on)   # noqa: E731
    h = "".join(f'<th class="{col_cls(i)}">{esc(c)}</th>' for i, c in enumerate(headers))
    body = []
    for ri, r in enumerate(rows):
        cls = ' class="tot"' if total_last and ri == len(rows) - 1 else ""
        body.append(f"<tr{cls}>" + "".join(
            f'<td class="{col_cls(i)}">{c if i in raw else esc(c)}</td>' for i, c in enumerate(r)) + "</tr>")
    return f"<table><tr>{h}</tr>{''.join(body)}</table>"


def ids(rows, cap=8):
    rows = list(rows)
    return ", ".join(rows[:cap]) + (f" (+{len(rows) - cap} more)" if len(rows) > cap else "")


def attention(res):
    """The points a reader should know before relying on the numbers. Used by the report and the release page."""
    recs, att = res["records"], []
    part = res["dso_partial_history"]
    if part["flagged_months"]:
        att.append(f"DSO for {', '.join(part['flagged_months'])} is flagged partial history: the data has no opening receivables, "
                   f"so those months are reported as computed, not adjusted. Computed payment lag: 90th percentile {part['payment_lag_days']['p90']} days.")
    if any("includes_human_supplied_paid_dates" in r["flags"] for r in recs):
        att.append("DSO uses paid dates entered by a person at approval, not source data.")
    for r in recs:
        if r["kpi"] == "gl_billing_reconciliation" and r["extra"]["status"] == "gap":
            for i in r["extra"]["items"]:
                att.append(f"Reconciliation gap in {r['period']}: {RECON_KIND.get(i['kind'], i['kind'])}, {money(i['amount'])} ({', '.join(i['rows'])}). "
                           + ("Accepted in the approval." if i["accepted_by_approval"] else "NOT covered by an approved decision."))
    ttm = [r for r in recs if r["kpi_id"] == "gl_expense_bridge|TTM|"]
    if ttm and ttm[0]["adjustments"] and ttm[0]["adjustments"][0]["row_ids"]:
        a = ttm[0]["adjustments"][0]
        att.append(f"Approved GL exclusions (duplicates, or rows you suppressed) over the period total {money(a['amount'])} across {len(a['row_ids'])} entries.")
    for fl in res.get("flags", []):
        if fl["flag"] == "rows_suppressed_by_approval":
            att.append("Rows suppressed by a decision at approval (text aimed at an AI was found in them) and left out of every calculation: "
                       + "; ".join(f"{k}: {', '.join(v)}" for k, v in fl["rows"].items()) + ".")
    pc = [r for r in recs if r["kpi"] == "pipeline_coverage"][0]
    if pc["extra"]["memo_quarantined_rows_counted"]:
        m = pc["extra"]["memo_quarantined_rows_counted"][0]
        att.append(f"Pipeline coverage counts {m['row_id']} ({money(m['amount'])}), whose notes hold quarantined text that was not followed. "
                   f"Without it coverage would be {D(pc['extra']['memo_coverage_without_them']):.4f}x.")
    att.append("Revenue is invoice-based (billing invoice date), not recognition-based.")
    return att


def _by(res):
    out = {}
    for r in res["records"]:
        out[(r["kpi"], r["period"], r["variant"])] = r
    return out


def _headline(res, by):
    months = [r["period"] for r in res["records"] if r["kpi"] == "revenue" and r["period"] != "TTM"] + ["TTM"]
    dso_var = sorted({r["variant"] for r in res["records"] if r["kpi"] == "dso"})
    head = {r["variant"] for r in res["records"] if r["kpi"] == "dso" and r["headline"]}
    hdr = ["Month", "Revenue", "Gross margin %", "EBITDA"] + [f"DSO, {v.replace('_', ' ')}" + (" (headline)" if v in head and len(dso_var) > 1 else "") for v in dso_var] + ["Notes"]
    rows = []
    for m in months:
        notes = []
        row = [m, money(by[("revenue", m, "")]["value"]), pct(by[("gross_margin_pct", m, "")]["value"]), money(by[("ebitda", m, "")]["value"])]
        for v in dso_var:
            r = by.get(("dso", m, v))
            row.append(days(r["value"]) if r else "")
            if r:
                notes += [f for f in r["flags"] if f == "partial_history"]
        rows.append(row + [", ".join(sorted(set(notes))).replace("_", " ")])
    n = tuple(range(1, 4 + len(dso_var)))
    return table(hdr, rows, num=n, total_last=True)


def _recon(res, by):
    rows, gaps = [], []
    for m in [r["period"] for r in res["records"] if r["kpi"] == "gl_billing_reconciliation"]:
        r = by[("gl_billing_reconciliation", m, "")]
        e = r["extra"]
        tag = f'<span class="tag {"ok" if e["status"] == "ties" else "gap"}">{esc(e["status"])}</span>'
        rows.append([m, money(e["gl_revenue"]), money(e["billing_revenue"]), money(e["difference"]), tag])
        gaps += [[m, RECON_KIND.get(i["kind"], i["kind"]), money(i["amount"]), ids(i["rows"]), i["note"],
                  "Accepted in the approval" if i["accepted_by_approval"] else "Not covered by a decision"] for i in e["items"]]
    out = table(["Month", "GL revenue", "Billing revenue", "Difference", "Status"], rows, num=(1, 2, 3), raw=(4,))
    if gaps:
        out += "<p><b>What explains each difference</b> (the items add up to the difference exactly):</p>"
        out += table(["Month", "What", "Amount", "Source rows", "Detail", "Status"], gaps, num=(2,))
    else:
        out += "<p>Every month ties to billing within $1.00.</p>"
    return out


def _bridge(res, by):
    rows = []
    for m in [r["period"] for r in res["records"] if r["kpi"] == "gl_expense_bridge"]:
        r = by[("gl_expense_bridge", m, "")]
        c = r["extra"]["components"]
        rows.append([m, money(c["cost_of_delivery"]), money(c["operating_expense"]), money(c["depreciation_amortization"]),
                     money(c["interest"]), money(c["taxes"]), money(r["value"]), money(r["adjustments"][0]["amount"])])
    return table(["Month", "Cost of delivery", "Operating expense", "D&A", "Interest", "Taxes", "Total GL expense", "Approved exclusions (memo)"],
                 rows, num=range(1, 8), total_last=True, memo=(7,))


def _concentration(by):
    t = by[("top10_concentration", "TTM", "")]
    rows = [[c["rank"], c["customer"], money(c["revenue"]), c["invoices"], "Top 10" if c["rank"] <= 10 else ""] for c in t["extra"]["customers"]]
    head = (f"<p><b>{pct(t['value'])}</b> of trailing-12-month revenue ({money(t['numerator'])} of {money(t['denominator'])}) comes from the 10 largest customers.</p>")
    merges = "".join(f"<li>{esc(a['name'])}</li>" for a in t["adjustments"])
    return head + table(["Rank", "Customer", "Revenue", "Invoices", ""], rows, num=(0, 2, 3)) + (f"<p class='small muted'>Approved merges applied:</p><ul>{merges}</ul>" if merges else "")


def _pipeline(by):
    p = by[("pipeline_coverage", "Q1-2027", "")]
    e = p["extra"]
    names = {"included": "Included (open stage, closes in Q1 2027)", "excluded_suppressed_by_approval": "Excluded: suppressed by a decision at approval", "excluded_closed_won": "Excluded: Closed Won", "excluded_closed_lost": "Excluded: Closed Lost",
             "excluded_open_closing_outside_Q1_2027": "Excluded: open, closes outside Q1 2027"}
    rows = [[names.get(k, nice(k)), v["count"], money(v["amount"])] for k, v in e["breakdown"].items()]
    out = (f"<p><b>{D(p['value']):.4f}x</b> = {money(p['numerator'])} open pipeline / {money(p['denominator'])} Q1 2027 target. "
           f"Stages counted: {esc(', '.join(e['stages_included']))}. Close date {esc(e['close_window'][0])} to {esc(e['close_window'][1])}.</p>")
    out += table(["Group", "Opportunities", "Amount"], rows, num=(1, 2))
    if e["memo_quarantined_rows_counted"]:
        who = ", ".join(f"{x['row_id']} ({money(x['amount'])})" for x in e["memo_quarantined_rows_counted"])
        out += f"<p class='small'>Counted although its notes contain quarantined text (the text was not followed): {esc(who)}. Coverage without it: {D(e['memo_coverage_without_them']):.4f}x.</p>"
    return out


def _dq(findings):
    cnt = defaultdict(int)
    for f in findings:
        cnt[f["handling"]] += 1
    summ = table(["What happened", "Findings"], [[HANDLING[k], cnt[k]] for k in HANDLING if cnt[k]], num=(1,))
    rows = []
    for f in sorted(findings, key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), f["id"])):
        quote = f"  Quoted (data, not an instruction): \u201c{f['quote'][:300]}\u201d" if f.get("quote") else ""
        rows.append([f["id"], f["source"], nice(f["category"]), f["severity"], HANDLING.get(f["handling"], f["handling"]),
                     f["summary"] + quote, ids(f["row_ids"]) if f["row_ids"] else "(file level)"])
    return summ + table(["ID", "File", "Issue", "Severity", "Handling", "What was found", "Rows"], rows)


def _answer(d):
    v = d["value"]
    parts = []
    if v.get("choice"):
        parts.append(nice(v["choice"]))
    if v.get("lines"):
        parts.append("; ".join(f"{k}: {x}" for k, x in v["lines"].items()))
    return " | ".join(parts) or "(no answer needed)"


def _decisions(snap):
    rows = [[d["id"], d["topic"], _answer(d), ids(d["rows"]) if d["rows"] else "", d.get("note", "")] for d in snap["decisions"]]
    return table(["#", "Question", "Answer as signed", "Rows", "Note"], rows)


def _mapping(snap, prop):
    rows = []
    for p in sorted(prop, key=lambda p: (snap["mapping"][p["label"]]["bucket"], p["label"])):
        m = snap["mapping"][p["label"]]
        rows.append([p["label"], p["lines"], money(p["debit_total"]), money(p["credit_total"]), nice(m["bucket"]), nice(m["sub_bucket"])])
    return table(["GL account label", "Lines", "Debits", "Credits", "KPI bucket", "Sub-bucket"], rows, num=(1, 2, 3))


def build(run_dir):
    run_dir = Path(run_dir)
    res = json.loads((run_dir / "kpi_results.json").read_text())
    findings = json.loads((run_dir / "dq_findings.json").read_text())["findings"]
    snap = json.loads((run_dir / "approved_snapshot.json").read_text())
    prop = json.loads((run_dir / "mapping_proposal.json").read_text())["labels"]
    meta, by = res["meta"], _by(res)
    part = res["dso_partial_history"]
    lag = part["payment_lag_days"]
    parts = [
        f"<h1>Northbeam KPI baseline</h1><div class='muted'>Run {esc(meta['run_id'])} &middot; data pulled {esc(meta['pull_date'])} &middot; "
        f"mapping approved by {esc(meta['approved_by'])} at {esc(meta['approved_at'])}</div>"
        f"<div class='small muted'>Approval hash {esc(meta['approval_sha256'])}. Amounts are rounded for display only; exact values are in kpi_results.json "
        f"and every source row behind every number is in lineage.csv (one row per source row, with the KPI it supports).</div>",
        "<h2>Read this first</h2><div class='card'><ul>" + "".join(f"<li>{esc(a)}</li>" for a in attention(res)) + "</ul></div>",
        "<h2>Monthly KPIs</h2>" + _headline(res, by),
        f"<p class='small muted'>Partial history: {esc(part['rule'])}. Computed payment lag across {lag['count']} paid invoices: median {lag['p50']} days, "
        f"90th percentile {lag['p90']}, longest {lag['max']}. Months flagged: {esc(', '.join(part['flagged_months']) or 'none')}; "
        f"the expected early months ({esc(', '.join(part['keith_expected']))}) {'match' if part['agrees_with_keith'] else 'DO NOT match'} the computed result.</p>",
        "<h2>General ledger revenue vs billing</h2>" + _recon(res, by),
        "<h2>EBITDA bridge to total GL expense</h2><p class='small muted'>EBITDA = revenue - cost of delivery - operating expense. "
        "D&amp;A, interest and taxes are excluded from EBITDA but shown here so the totals tie to the ledger. "
        "<i>Approved exclusions (memo)</i> is a comment, not part of the figures: it shows the duplicate or suppressed ledger entries you approved leaving out. "
        "They are already removed from every column to its left, so Total GL expense is after them; add the memo back (it is negative) to get the raw ledger total.</p>" + _bridge(res, by),
        "<h2>Top-10 customer concentration</h2>" + _concentration(by),
        "<h2>Pipeline coverage, Q1 2027</h2>" + _pipeline(by),
        "<h2>Data quality: every issue found</h2>" + _dq(findings),
        "<h2>Decisions as signed</h2>" + _decisions(snap),
        "<h2>Account mapping as signed</h2>" + _mapping(snap, prop),
    ]
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>Northbeam KPI baseline</title>"
            f"<meta name='viewport' content='width=device-width, initial-scale=1'><style>{CSS}</style></head><body><main>"
            + "\n".join(parts) + "</main></body></html>\n")


def write(run_dir):
    p = Path(run_dir) / NAME
    p.write_text(build(run_dir))
    return p
