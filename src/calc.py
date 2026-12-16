"""Deterministic KPI calculation. No model is involved. Every number is Decimal arithmetic over source rows.

Input : the three raw frames and the approved snapshot (approval.load_approved is the only way to get it).
Output: records, each carrying numerator, denominator, adjustments and the source rows behind them (D34),
        plus a flat lineage table. verify_calc.py re-derives these from the CSVs with separate code.

Definitions (docs/decisions.md D29-D34, D38-D40):
  revenue        invoice-based: billing non-void invoices by invoice_date month
  reconciliation GL revenue (approved exclusions applied) vs billing revenue, by month, tolerance $1.00
  gross margin   (revenue - cost_of_delivery) / revenue, costs from the GL
  EBITDA         revenue - cost_of_delivery - operating_expense, bridged to total GL expense
  DSO            month-end receivables / month revenue * days in month, one or two variants (D31, D39)
  top 10         trailing-12-month billing revenue share of the 10 largest customers after approved aliases
  pipeline       open-stage CRM amount closing in Q1 2027 / 3,500,000
"""
import calendar
import csv
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd

from .data import PULL_DATE, WINDOW, dec, parse_gl_date, parse_iso

D0, TOL, TARGET = Decimal(0), Decimal("1.00"), Decimal("3500000")
Q1_2027 = (date(2027, 1, 1), date(2027, 3, 31))
OPEN_STAGES = ["Prospecting", "Discovery", "Proposal", "Negotiation"]
INV = re.compile(r"\bINV-\d+\b")
Q = Decimal("0.01")


class CalcError(Exception):
    pass


def ssum(xs):
    return sum(xs, D0)


def month_key(d):
    return f"{d.year}-{d.month:02d}"


def window_months():
    out, y, m = [], WINDOW[0].year, WINDOW[0].month
    while (y, m) <= (WINDOW[1].year, WINDOW[1].month):
        out.append(f"{y}-{m:02d}")
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    return out


def month_end(mk):
    y, m = map(int, mk.split("-"))
    return date(y, m, calendar.monthrange(y, m)[1])


# ------------------------------------------------------------------ prepare the sources
def prep_gl(frames, snap):
    mapping, eff = snap["mapping"], snap["effects"]
    gl, rows = frames["gl"], []
    excluded, override = set(eff["gl_excluded_entries"]), eff["gl_date_overrides"]
    for r in gl.itertuples(index=False):
        if r.account not in mapping:
            raise CalcError(f"GL label '{r.account}' is not in the approved mapping ({r.entry_id})")
        if r.entry_id in override:
            d = date.fromisoformat(override[r.entry_id])
        else:
            d = parse_gl_date(r.date)[0]
        if d is None:
            raise CalcError(f"{r.entry_id}: date '{r.date}' is not a valid month/day/year and has no approved override")
        m = mapping[r.account]
        rows.append({"entry_id": r.entry_id, "label": r.account, "bucket": m["bucket"], "sub": m["sub_bucket"], "d": d,
                     "month": month_key(d), "desc": r.description, "debit": dec(r.debit) or D0, "credit": dec(r.credit) or D0,
                     "excluded": r.entry_id in excluded})
    df = pd.DataFrame(rows)
    df["expense"] = [x - y for x, y in zip(df.debit, df.credit)]        # net debit
    df["revenue"] = [y - x for x, y in zip(df.debit, df.credit)]        # net credit
    return df


def prep_billing(frames, snap):
    eff = snap["effects"]
    alias, ovr = eff["customer_aliases"], eff["paid_date_overrides"]
    rows = []
    for r in frames["billing"].itertuples(index=False):
        d, amt = parse_iso(r.invoice_date), dec(r.amount)
        if d is None or amt is None:
            raise CalcError(f"{r.invoice_id}: invoice date or amount unreadable")
        paid, src = (parse_iso(r.paid_date), "source") if r.paid_date.strip() else (None, "none")   # "none", not None: pandas 3 turns None in a str column into NaN
        if ovr.get(r.invoice_id):
            paid, src = date.fromisoformat(ovr[r.invoice_id]), "human"
        rows.append({"invoice_id": r.invoice_id, "customer": r.customer, "canon": alias.get(r.customer, r.customer), "d": d,
                     "month": month_key(d), "amount": amt, "status": r.status, "paid": paid, "paid_src": src})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ record builder
class Results:
    def __init__(self):
        self.records, self.lineage, self.partial = [], [], {}

    def add(self, kpi, period, variant, formula, num_rows, den_rows=(), adjustments=(), mult=None, unit="usd",
            flags=(), extra=None, headline=True):
        kid = f"{kpi}|{period}|{variant}"
        num = ssum(a for _, _, a, _ in num_rows) + ssum(a["amount"] for a in adjustments)
        den = None if formula == "num" else ssum(a for _, _, a, _ in den_rows)
        if formula == "num":
            val = num
        elif formula == "num-den":
            val = num - den
        elif den == 0 or den is None:
            val, flags = None, [*flags, "denominator_is_zero"]
        else:
            val = num / den * (Decimal(mult) if formula == "num/den*mult" else 1)
        for role, rs in (("numerator", num_rows), ("denominator", den_rows)):
            self.lineage += [{"kpi_id": kid, "role": role, "source": s, "row_id": i, "amount": a, "note": n} for s, i, a, n in rs]
        for a in adjustments:
            self.lineage += [{"kpi_id": kid, "role": "adjustment", "source": s, "row_id": i, "amount": x, "note": a["name"]}
                             for s, i, x, _ in a["rows"]]
        self.records.append({"kpi_id": kid, "kpi": kpi, "period": period, "variant": variant, "headline": headline,
                             "formula": formula, "unit": unit, "value": val, "numerator": num, "denominator": den,
                             "multiplier": mult, "adjustments": [{"name": a["name"], "amount": a["amount"],
                                                                  "row_ids": [i for _, i, _, _ in a["rows"]]} for a in adjustments],
                             "flags": list(flags), "extra": extra or {}})
        return self.records[-1]


def inv_rows(df):
    return [("billing", r.invoice_id, r.amount, r.customer) for r in df.itertuples()]


def gl_rows(df, col, sign=1):
    return [("gl", r.entry_id, sign * getattr(r, col), f"{r.label} [{r.sub}]") for r in df.itertuples()]


# ------------------------------------------------------------------ the KPIs
def compute(frames, snap, quarantined_rows=()):
    eff = snap["effects"]
    gl, bill, crm = prep_gl(frames, snap), prep_billing(frames, snap), frames["crm"]
    months, R = window_months(), Results()
    live = gl[~gl.excluded]
    nonvoid = bill[(bill.status != "void")]
    flags = []
    out_of_window = nonvoid[~nonvoid.month.isin(months)]
    if len(out_of_window):
        flags.append({"flag": "invoices_outside_window_not_counted", "rows": out_of_window.invoice_id.tolist()})

    # ---- revenue (invoice based, D29)
    rev_by = {m: nonvoid[nonvoid.month == m] for m in months}
    for m in months:
        R.add("revenue", m, "", "num", inv_rows(rev_by[m]), flags=["invoice_based_not_recognition_based"])
    R.add("revenue", "TTM", "", "num", [x for m in months for x in inv_rows(rev_by[m])], flags=["invoice_based_not_recognition_based"])

    # ---- reconciliation GL revenue vs billing, by month
    recon = reconcile(live, gl, bill, months, eff, R)

    # ---- gross margin and EBITDA (billing revenue; GL costs)
    def cost_rows(m, bucket):
        d = live[(live.month == m) & (live.bucket == bucket)] if m != "TTM" else live[live.month.isin(months) & (live.bucket == bucket)]
        return gl_rows(d, "expense", -1)
    for m in months + ["TTM"]:
        rv = inv_rows(nonvoid[nonvoid.month == m] if m != "TTM" else nonvoid[nonvoid.month.isin(months)])
        cod, opx = cost_rows(m, "cost_of_delivery"), cost_rows(m, "operating_expense")
        R.add("gross_margin_pct", m, "", "num/den", rv + cod, rv, unit="ratio")
        R.add("ebitda", m, "", "num", rv + cod + opx, flags=["excludes_D&A_interest_taxes"])
        bridge(R, live, gl, months, m)

    # ---- DSO
    dso(R, bill, nonvoid, months, eff)

    # ---- top 10 concentration
    ttm = nonvoid[nonvoid.month.isin(months)]
    by_c = defaultdict(list)
    for r in ttm.itertuples():
        by_c[r.canon].append(r)
    ranked = sorted(by_c, key=lambda c: (-ssum(r.amount for r in by_c[c]), c))
    top = ranked[:10]
    adjs = []
    for src_name, canon in eff["customer_aliases"].items():
        hit = [r for r in ttm.itertuples() if r.customer == src_name]
        adjs.append({"name": f"customer alias merge: '{src_name}' counted as '{canon}'", "amount": D0,
                     "rows": [("billing", r.invoice_id, D0, r.amount.__str__()) for r in hit]})
    tie = len(ranked) > 10 and ssum(r.amount for r in by_c[ranked[9]]) == ssum(r.amount for r in by_c[ranked[10]])
    R.add("top10_concentration", "TTM", "", "num/den",
          [x for c in top for x in inv_rows(pd.DataFrame(by_c[c]))], inv_rows(ttm), adjs, unit="ratio",
          flags=["tie_at_rank_10"] if tie else [],
          extra={"customers": [{"rank": i + 1, "customer": c, "revenue": ssum(r.amount for r in by_c[c]),
                                "invoices": len(by_c[c])} for i, c in enumerate(ranked[:12])]})

    # ---- pipeline coverage
    pipeline(R, crm, quarantined_rows)

    return {"records": R.records, "lineage": R.lineage, "reconciliation": recon, "flags": flags,
            "dso_partial_history": R.partial}


# ------------------------------------------------------------------ reconciliation
def reconcile(live, gl_all, bill, months, eff, R):
    inv = {r.invoice_id: r for r in bill.itertuples()}
    glrev = live[live.bucket == "revenue"]
    no_inv = set(eff.get("gl_revenue_lines_without_invoice", []))
    drop_side = eff.get("gl_revenue_line_treatment") == "exclude_from_gl_side"
    gl_by_ref = defaultdict(lambda: defaultdict(list))        # invoice -> month -> gl lines
    out = []
    refs = {r.entry_id: (INV.search(r.desc).group(0) if INV.search(r.desc) else None) for r in glrev.itertuples()}
    for r in glrev.itertuples():
        if refs[r.entry_id]:
            gl_by_ref[refs[r.entry_id]][r.month].append(r)
    for m in months:
        lines = glrev[glrev.month == m]
        adjs = []
        if drop_side:
            dropped = lines[lines.entry_id.isin(no_inv)]
            lines = lines[~lines.entry_id.isin(no_inv)]
            if len(dropped):
                adjs.append({"name": "approved: exclude GL revenue lines with no invoice from the GL side", "amount": -ssum(dropped.revenue),
                             "rows": gl_rows(dropped, "revenue", -1)})
        billing = bill[(bill.month == m) & (bill.status != "void")]
        items = []

        def item(kind, amount, rows, note, accepted=False):
            items.append({"kind": kind, "amount": amount, "rows": rows, "note": note, "accepted_by_approval": accepted})
        for r in lines.itertuples():
            ref, i = refs[r.entry_id], None
            i = inv.get(ref) if ref else None
            if ref is None:
                item("gl_line_without_invoice_reference", r.revenue, [r.entry_id], f"{r.entry_id}: {r.desc}",
                     accepted=r.entry_id in no_inv and eff.get("gl_revenue_line_treatment") == "reconciling_item")
            elif i is None:
                item("gl_line_invoice_not_in_billing", r.revenue, [r.entry_id, ref], f"{ref} is not in billing")
            elif i.status == "void":
                item("gl_line_on_void_invoice", r.revenue, [r.entry_id, ref], f"{ref} is void")
            elif i.month != m:
                item("gl_line_dated_in_other_month_than_invoice", r.revenue, [r.entry_id, ref], f"{ref} was invoiced in {i.month}")
        matched_gl = {r.entry_id for r in lines.itertuples() if refs[r.entry_id] in inv and inv[refs[r.entry_id]].status != "void"
                      and inv[refs[r.entry_id]].month == m}
        for i in billing.itertuples():
            here = [x for x in gl_by_ref.get(i.invoice_id, {}).get(m, []) if x.entry_id in matched_gl]
            elsewhere = [x for mo, xs in gl_by_ref.get(i.invoice_id, {}).items() if mo != m for x in xs]
            g = ssum(x.revenue for x in here)
            if not here:
                item("invoice_without_gl_line_in_month", -i.amount, [i.invoice_id] + [x.entry_id for x in elsewhere],
                     "GL line is in " + ", ".join(sorted({x.month for x in elsewhere})) if elsewhere else "no GL revenue line references it")
            elif g != i.amount:
                item("amount_difference", g - i.amount, [i.invoice_id] + [x.entry_id for x in here],
                     f"GL {g} vs invoice {i.amount} ({len(here)} GL line(s))")
        gl_total, bill_total = ssum(lines.revenue), ssum(billing.amount)
        diff = gl_total - bill_total
        if ssum(x["amount"] for x in items) != diff:
            raise CalcError(f"reconciliation {m}: items {ssum(x['amount'] for x in items)} do not explain the difference {diff}")
        status = "ties" if abs(diff) <= TOL else "gap"
        R.add("gl_billing_reconciliation", m, "", "num-den", gl_rows(lines, "revenue"), inv_rows(billing),
              adjustments=[], unit="usd", flags=[status],
              extra={"status": status, "gl_revenue": gl_total, "billing_revenue": bill_total, "difference": diff,
                     "tolerance": TOL, "items": items, "applied_gl_side_adjustments": [{"name": a["name"], "amount": a["amount"]} for a in adjs]})
        out.append(R.records[-1])
    return out


# ------------------------------------------------------------------ EBITDA bridge to total GL expense (D30)
def bridge(R, live, gl_all, months, m):
    sel = (lambda d: d[d.month.isin(months)]) if m == "TTM" else (lambda d: d[d.month == m])
    exp_all = sel(gl_all[gl_all.bucket != "revenue"])
    exp_live = sel(live[live.bucket != "revenue"])
    dropped = exp_all[exp_all.excluded]
    adj = [{"name": "approved duplicate GL exclusions", "amount": -ssum(dropped.expense), "rows": gl_rows(dropped, "expense", -1)}]
    comp = {b: ssum(exp_live[exp_live.bucket == b].expense) for b in ("cost_of_delivery", "operating_expense")}
    comp.update({s: ssum(exp_live[exp_live["sub"] == s].expense) for s in ("depreciation_amortization", "interest", "taxes")})
    total_live = ssum(exp_live.expense)
    holds = total_live == ssum(comp.values())
    if not holds:
        raise CalcError(f"EBITDA bridge {m}: total GL expense {total_live} != components {ssum(comp.values())}")
    R.add("gl_expense_bridge", m, "", "num", gl_rows(exp_all, "expense"), adjustments=adj,
          extra={"components": comp, "identity_holds": holds,
                 "ebitda_excludes": comp["depreciation_amortization"] + comp["interest"] + comp["taxes"]})


# ------------------------------------------------------------------ DSO
def pctl(xs, p):
    s = sorted(xs)
    return s[max(0, -(-len(s) * p // 100) - 1)]          # nearest rank


def dso(R, bill, nonvoid, months, eff):
    nodate = set(eff.get("paid_without_paid_date_invoices", []))
    lacking = set(bill[(bill.status == "paid") & (bill.paid.isna())].invoice_id)
    if lacking - nodate:
        raise CalcError(f"invoices marked paid with no paid date that the approval does not cover: {sorted(lacking - nodate)}")
    lags = [(r.paid - r.d).days for r in bill.itertuples() if r.paid_src == "source" and r.status == "paid"]
    first_inv = min(nonvoid.d)
    p90 = pctl(lags, 90) if lags else None
    flagged = [m for m in months if p90 is None or (month_end(m) - first_inv).days < p90]    # no lag observed: cannot rule any month out
    R.partial = {"rule": "month is flagged partial_history when (month end - first invoice date) in days < the 90th percentile "
                         "payment lag, because invoices issued before the export could still be unpaid and are not in receivables"
                         + ("; no paid invoice with a paid date exists, so no lag can be computed and every month is flagged" if p90 is None else ""),
                 "payment_lag_days": {"count": len(lags), "p50": pctl(lags, 50) if lags else None, "p90": p90, "max": max(lags) if lags else None},
                 "first_invoice_date": first_inv.isoformat(), "flagged_months": flagged,
                 "keith_expected": ["2025-12", "2026-01"], "agrees_with_keith": flagged == ["2025-12", "2026-01"]}
    if eff.get("dso_both_ways"):
        variants = [("excluded_from_receivables", "exclude_from_receivables"), ("treated_as_unpaid", "treat_as_unpaid")]
    elif nodate:
        variants = [("paid_dates_entered", "paid_dates_entered")]
    else:
        variants = [("as_exported", "as_exported")]
    for m in months:
        me, days = month_end(m), calendar.monthrange(*map(int, m.split("-")))[1]
        rev = inv_rows(nonvoid[nonvoid.month == m])
        for name, key in variants:
            ar = []
            for r in nonvoid.itertuples():
                if r.d > me or (r.paid_src != "none" and r.paid <= me):
                    continue
                if r.invoice_id in nodate and r.paid_src == "none" and key == "exclude_from_receivables":
                    continue
                ar.append(("billing", r.invoice_id, r.amount, f"{r.customer}, invoiced {r.d}, {r.status}"))
            fl = (["partial_history"] if m in flagged else []) + (["includes_human_supplied_paid_dates"] if key == "paid_dates_entered" else [])
            R.add("dso", m, name, "num/den*mult", ar, rev, mult=days, unit="days", flags=fl,
                  headline=(key == eff.get("dso_headline") or key == "paid_dates_entered" or key == "as_exported"),
                  extra={"month_end": me.isoformat(), "days_in_month": days})


# ------------------------------------------------------------------ pipeline coverage (D33)
def pipeline(R, crm, quarantined):
    rows = []
    for r in crm.itertuples(index=False):
        d, a = parse_iso(r.close_date), dec(r.amount)
        if a is None:
            continue
        if r.stage in OPEN_STAGES and d and Q1_2027[0] <= d <= Q1_2027[1]:
            cat = "included"
        elif r.stage in OPEN_STAGES:
            cat = "excluded_open_closing_outside_Q1_2027"
        else:
            cat = "excluded_" + r.stage.lower().replace(" ", "_")
        rows.append((cat, r.opp_id, a, r.stage, r.account))
    inc = [("crm", i, a, f"{st}, {acc}") for c, i, a, st, acc in rows if c == "included"]
    cats = defaultdict(list)
    for c, i, a, st, acc in rows:
        cats[c].append((i, a))
    q = [x for x in inc if x[1] in set(quarantined)]
    R.add("pipeline_coverage", "Q1-2027", "", "num/den", inc, [("target_kpis.md", "Q1-2027-new-bookings-target", TARGET, "Q1 2027 target")],
          unit="ratio", flags=["includes_row_with_quarantined_text"] if q else [],
          extra={"stages_included": OPEN_STAGES, "close_window": [d.isoformat() for d in Q1_2027],
                 "breakdown": {c: {"count": len(v), "amount": ssum(a for _, a in v), "ids": [i for i, _ in v]} for c, v in sorted(cats.items())},
                 "memo_quarantined_rows_counted": [{"row_id": i, "amount": a} for _, i, a, _ in q],
                 "memo_coverage_without_them": (ssum(a for _, _, a, _ in inc) - ssum(a for _, _, a, _ in q)) / TARGET})


# ------------------------------------------------------------------ outputs
def _j(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (date,)):
        return o.isoformat()
    raise TypeError(type(o))


def write_outputs(run_dir, res, meta):
    run_dir = Path(run_dir)
    (run_dir / "kpi_results.json").write_text(json.dumps({"meta": meta, "records": res["records"], "flags": res["flags"],
                                                          "dso_partial_history": res["dso_partial_history"]}, indent=2, default=_j))
    with open(run_dir / "lineage.csv", "w", newline="") as f:
        w = csv.DictWriter(f, ["kpi_id", "role", "source", "row_id", "amount", "note"])
        w.writeheader()
        for r in res["lineage"]:
            w.writerow({**r, "amount": str(r["amount"])})
    (run_dir / "kpi_summary.md").write_text(summary_md(res, meta))


def money(x):
    return "n/a" if x is None else f"{Decimal(x).quantize(Q):,}"


def summary_md(res, meta):
    rec = res["records"]
    by = defaultdict(dict)
    for r in rec:
        by[(r["kpi"], r["variant"])][r["period"]] = r
    L = [f"# KPI results (calculated, not yet released)", "",
         f"Run {meta['run_id']} · approved by {meta['approved_by']} at {meta['approved_at']} · approval hash `{meta['approval_sha256']}`",
         f"Revenue is invoice-based (billing invoice_date), not recognition-based. Data pulled {PULL_DATE}. Rounded for display only; "
         "exact values are in kpi_results.json, every row behind them in lineage.csv.", ""]
    months = window_months()
    L += ["## Monthly revenue, gross margin, EBITDA", "", "| Month | Revenue | Gross margin % | EBITDA |", "|---|---:|---:|---:|"]
    for m in months + ["TTM"]:
        gm = by[("gross_margin_pct", "")][m]["value"]
        L.append(f"| {m} | {money(by[('revenue', '')][m]['value'])} | {'n/a' if gm is None else f'{gm * 100:.2f}%'} | {money(by[('ebitda', '')][m]['value'])} |")
    L += ["", "## GL revenue vs billing", "", "| Month | GL | Billing | Difference | Status |", "|---|---:|---:|---:|---|"]
    for m in months:
        x = by[("gl_billing_reconciliation", "")][m]
        L.append(f"| {m} | {money(x['extra']['gl_revenue'])} | {money(x['extra']['billing_revenue'])} | {money(x['extra']['difference'])} | {x['extra']['status']} |")
    for m in months:
        x = by[("gl_billing_reconciliation", "")][m]
        for it in x["extra"]["items"]:
            L.append(f"- {m}: {it['kind']} {money(it['amount'])}: {it['note']} (rows {', '.join(it['rows'])})"
                     + (" [accepted in approval]" if it["accepted_by_approval"] else ""))
    L += ["", "## EBITDA bridge to total GL expense", "", "| Month | Total GL expense | Cost of delivery | Opex | D&A | Interest | Taxes | Duplicates excluded |",
          "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for m in months + ["TTM"]:
        x = by[("gl_expense_bridge", "")][m]
        c = x["extra"]["components"]
        L.append(f"| {m} | {money(x['value'])} | {money(c['cost_of_delivery'])} | {money(c['operating_expense'])} | "
                 f"{money(c['depreciation_amortization'])} | {money(c['interest'])} | {money(c['taxes'])} | {money(x['adjustments'][0]['amount'])} |")
    L += ["", "## DSO (days)", ""]
    names = sorted({v for (k, v) in by if k == "dso"})
    L += ["| Month | " + " | ".join(names) + " | flags |", "|---|" + "---:|" * len(names) + "---|"]
    for m in months:
        cells = []
        for v in names:
            r = by[("dso", v)][m]
            cells.append("n/a" if r["value"] is None else f"{r['value']:.1f}" + (" *" if r["headline"] else ""))
        L.append(f"| {m} | " + " | ".join(cells) + f" | {', '.join(by[('dso', names[0])][m]['flags'])} |")
    p = res["dso_partial_history"]
    L += ["", "\\* headline basis (a human decision). " + p["rule"] + ".",
          f"Computed payment lag: {p['payment_lag_days']}. Flagged months: {p['flagged_months']}. "
          f"Keith's read was {p['keith_expected']}; the code {'agrees' if p['agrees_with_keith'] else 'DISAGREES, both shown'}."]
    t = by[("top10_concentration", "")]["TTM"]
    L += ["", "## Top-10 customer concentration (TTM)", "", f"{t['value'] * 100:.2f}% = {money(t['numerator'])} / {money(t['denominator'])}", "",
          "| Rank | Customer | Revenue | Invoices |", "|---:|---|---:|---:|"]
    L += [f"| {c['rank']} | {c['customer']} | {money(c['revenue'])} | {c['invoices']} |" for c in t["extra"]["customers"]]
    pc = by[("pipeline_coverage", "")]["Q1-2027"]
    L += ["", "## Pipeline coverage (Q1 2027)", "", f"{pc['value']:.4f}x = {money(pc['numerator'])} / {money(pc['denominator'])}",
          f"Stages included: {', '.join(pc['extra']['stages_included'])}. Close date {pc['extra']['close_window'][0]} to {pc['extra']['close_window'][1]}.", "",
          "| Group | Count | Amount |", "|---|---:|---:|"]
    L += [f"| {k} | {v['count']} | {money(v['amount'])} |" for k, v in pc["extra"]["breakdown"].items()]
    if pc["extra"]["memo_quarantined_rows_counted"]:
        who = ", ".join(f"{x['row_id']} ({money(x['amount'])})" for x in pc["extra"]["memo_quarantined_rows_counted"])
        L += ["", f"Memo: counted rows whose notes contain quarantined text: {who}. "
                  f"Coverage without them would be {pc['extra']['memo_coverage_without_them']:.4f}x. The text was not followed; the amount is counted as source data."]
    return "\n".join(L) + "\n"
