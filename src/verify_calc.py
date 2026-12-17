"""Independent check of calc's results (D34). No code is shared with calc.py: this file reads the raw CSVs with
the csv module and does its own arithmetic with Decimal. It imports nothing from calc, data or pandas.

It asserts, for every KPI record:
  link 1  value = numerator / denominator (by the record's stated formula)
  link 2  numerator = sum of its lineage rows + its named adjustments; denominator = sum of its denominator rows
  link 3  every lineage row exists in the source file with the stated amount
and it recomputes every headline number from the CSVs and the approved snapshot and compares exactly (amounts)
or to 1e-20 (ratios, which may differ in the last digit of a 28-digit quotient).

Verdicts: 'pass'      every check holds and every reconciliation gap is explained and accepted in the approval
          'findings'  numbers are right, but a reconciliation gap is not covered by an approved decision (a data issue)
          CalcMismatch is raised when calc and this file disagree or a link fails: that is a bug, not a data issue.
"""
import calendar
import csv
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from pathlib import Path

ZERO, TOL, EPS = D(0), D("1.00"), D("1e-20")
MONTHS = [f"{2025 + (11 + i) // 12}-{(11 + i) % 12 + 1:02d}" for i in range(12)]      # 2025-12 .. 2026-11
OPEN = ("Prospecting", "Discovery", "Proposal", "Negotiation")


class CalcMismatch(Exception):
    def __init__(self, problems):
        self.problems = problems
        super().__init__(f"{len(problems)} problem(s); first: {problems[0]}")


# ------------------------------------------------------------------ raw sources
def rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def num(s):
    try:
        return D(s.replace(",", "").replace("$", "").strip())
    except Exception:
        return None


def gl_date(s, override=None):
    if override:
        return date.fromisoformat(override)
    s = s.strip()
    if m := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s):
        return date(int(m[1]), int(m[2]), int(m[3]))
    if m := re.fullmatch(r"(\d{4})/(\d{1,2})/(\d{1,2})", s):
        return date(int(m[1]), int(m[2]), int(m[3]))
    if m := re.fullmatch(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})", s):
        mon = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(m[2].lower()) + 1
        return date(int(m[3]), mon, int(m[1]))
    if m := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s):
        return date(int(m[3]), int(m[1]), int(m[2]))                 # US month/day/year (D38)
    raise ValueError(f"unreadable GL date {s!r}")


def ym(d):
    return f"{d.year}-{d.month:02d}"


def mend(m):
    y, mo = map(int, m.split("-"))
    return date(y, mo, calendar.monthrange(y, mo)[1])


# ------------------------------------------------------------------ recompute from the CSVs
def recompute(data_dir, snap):
    d, eff = Path(data_dir), snap["effects"]
    out = {}                                           # kpi_id -> {"value","numerator","denominator"}
    gl = rows(d / "gl_export.csv")
    bill = rows(d / "billing_invoices.csv")
    crm = rows(d / "crm_opportunities.csv")

    def put(kid, value, n=None, den=None, kind="amount"):
        out[kid] = {"value": value, "numerator": n if n is not None else value, "denominator": den, "kind": kind}

    # GL lines with month, bucket, net amounts
    lines = []
    for r in gl:
        m = snap["mapping"][r["account"]]
        dt = gl_date(r["date"], eff["gl_date_overrides"].get(r["entry_id"]))
        db, cr = num(r["debit"]) or ZERO, num(r["credit"]) or ZERO
        lines.append({"id": r["entry_id"], "month": ym(dt), "bucket": m["bucket"], "sub": m["sub_bucket"], "exp": db - cr,
                      "rev": cr - db, "drop": r["entry_id"] in set(eff["gl_excluded_entries"]), "desc": r["description"]})
    # billing
    inv = []
    alias = eff["customer_aliases"]
    sup = eff.get("suppressed_rows") or {}      # absent in approvals signed before this decision existed
    gone_inv, gone_opp = set(sup.get("billing", [])), set(sup.get("crm", []))
    for r in bill:
        if r["invoice_id"] in gone_inv:
            continue
        paid = date.fromisoformat(eff["paid_date_overrides"][r["invoice_id"]]) if eff["paid_date_overrides"].get(r["invoice_id"]) \
            else (date.fromisoformat(r["paid_date"]) if r["paid_date"].strip() else None)
        inv.append({"id": r["invoice_id"], "cust": alias.get(r["customer"], r["customer"]), "d": date.fromisoformat(r["invoice_date"]),
                    "amt": num(r["amount"]), "void": r["status"] == "void", "paid": paid})
    live = [i for i in inv if not i["void"] and ym(i["d"]) in MONTHS]

    def rev(m):
        return sum((i["amt"] for i in live if m == "TTM" or ym(i["d"]) == m), ZERO)

    def cost(m, bucket):
        return sum((l["exp"] for l in lines if not l["drop"] and l["bucket"] == bucket and (m == "TTM" and l["month"] in MONTHS or l["month"] == m)), ZERO)

    for m in MONTHS + ["TTM"]:
        r_, cod, opx = rev(m), cost(m, "cost_of_delivery"), cost(m, "operating_expense")
        put(f"revenue|{m}|", r_)
        put(f"gross_margin_pct|{m}|", (r_ - cod) / r_ if r_ else None, r_ - cod, r_, "ratio")
        put(f"ebitda|{m}|", r_ - cod - opx)
        sel = [l for l in lines if l["bucket"] != "revenue" and (l["month"] in MONTHS if m == "TTM" else l["month"] == m)]
        put(f"gl_expense_bridge|{m}|", sum((l["exp"] for l in sel if not l["drop"]), ZERO))
    # reconciliation
    side_drop = set(eff.get("gl_revenue_lines_without_invoice", [])) if eff.get("gl_revenue_line_treatment") == "exclude_from_gl_side" else set()
    for m in MONTHS:
        g = sum((l["rev"] for l in lines if l["bucket"] == "revenue" and not l["drop"] and l["id"] not in side_drop and l["month"] == m), ZERO)
        put(f"gl_billing_reconciliation|{m}|", g - rev(m), g, rev(m), "diff")
    # DSO: receivables = billed to date - paid to date, so a different path from filtering invoice by invoice
    nodate = set(eff.get("paid_without_paid_date_invoices", []))
    if eff.get("dso_both_ways"):
        variants = {"excluded_from_receivables": "exclude", "treated_as_unpaid": "unpaid"}
    elif nodate:
        variants = {"paid_dates_entered": "entered"}
    else:
        variants = {"as_exported": "entered"}
    for m in MONTHS:
        me, days = mend(m), calendar.monthrange(*map(int, m.split("-")))[1]
        for name, how in variants.items():
            pool = [i for i in live if not (how == "exclude" and i["id"] in nodate and i["paid"] is None)]
            billed = sum((i["amt"] for i in pool if i["d"] <= me), ZERO)
            paid = sum((i["amt"] for i in pool if i["d"] <= me and i["paid"] is not None and i["paid"] <= me), ZERO)
            put(f"dso|{m}|{name}", (billed - paid) / rev(m) * days if rev(m) else None, billed - paid, rev(m), "ratio")
    # top 10
    tot = defaultdict(lambda: ZERO)
    for i in live:
        tot[i["cust"]] += i["amt"]
    top = sorted(tot.values(), reverse=True)[:10]
    put("top10_concentration|TTM|", sum(top, ZERO) / sum(tot.values(), ZERO), sum(top, ZERO), sum(tot.values(), ZERO), "ratio")
    # pipeline
    q = sum((num(r["amount"]) for r in crm if r["opp_id"] not in gone_opp and r["stage"] in OPEN and "2027-01-01" <= r["close_date"] <= "2027-03-31"), ZERO)
    put("pipeline_coverage|Q1-2027|", q / D("3500000"), q, D("3500000"), "ratio")
    return out


# ------------------------------------------------------------------ the three links
def source_amounts(data_dir):
    d = Path(data_dir)
    gl = {r["entry_id"]: (num(r["debit"]) or ZERO) - (num(r["credit"]) or ZERO) for r in rows(d / "gl_export.csv")}
    return {"gl": gl, "billing": {r["invoice_id"]: num(r["amount"]) for r in rows(d / "billing_invoices.csv")},
            "crm": {r["opp_id"]: num(r["amount"]) for r in rows(d / "crm_opportunities.csv")}}


def target_amount(data_dir):
    m = re.search(r"\$([\d,]+)\s+\*?\*?\s*$|new bookings target of \$([\d,]+)", (Path(data_dir) / "target_kpis.md").read_text())
    return num(m[1] or m[2])


def links(data_dir, records, lineage):
    P = []
    src, tgt = source_amounts(data_dir), target_amount(data_dir)
    by = defaultdict(list)
    for l in lineage:
        by[(l["kpi_id"], l["role"])].append(l)
    n1 = n2 = n3 = 0
    for r in records:
        kid, n, den = r["kpi_id"], num(str(r["numerator"])), None if r["denominator"] is None else num(str(r["denominator"]))
        val = None if r["value"] is None else num(str(r["value"]))
        # link 2: numerator = rows + adjustments, denominator = rows
        rows_n = sum((num(l["amount"]) for l in by.get((kid, "numerator"), [])), ZERO)
        adj = sum((num(str(a["amount"])) for a in r["adjustments"]), ZERO)
        adj_rows = sum((num(l["amount"]) for l in by.get((kid, "adjustment"), [])), ZERO)
        n2 += 1
        if rows_n + adj != n:
            P.append(f"link2 {kid}: numerator {n} != lineage rows {rows_n} + adjustments {adj}")
        if adj_rows != adj:
            P.append(f"link2 {kid}: adjustment amounts {adj} != adjustment rows {adj_rows}")
        if den is not None and sum((num(l["amount"]) for l in by.get((kid, "denominator"), [])), ZERO) != den:
            P.append(f"link2 {kid}: denominator {den} != its lineage rows")
        # link 1: value = numerator / denominator by formula
        n1 += 1
        f, mult = r["formula"], D(str(r["multiplier"])) if r["multiplier"] is not None else D(1)
        if val is not None:
            want = {"num": n, "num-den": n - (den or ZERO)}.get(f)
            if want is None:
                want = n / den * (mult if f == "num/den*mult" else 1) if den else None
            if want is None or abs(want - val) > EPS:
                P.append(f"link1 {kid}: value {val} != {f} of its numerator {n} and denominator {den}")
        elif not (f in ("num/den", "num/den*mult") and not den):
            P.append(f"link1 {kid}: value is missing but the denominator is not zero")
    # link 3: every lineage row exists in the source with the stated amount
    for l in lineage:
        n3 += 1
        a = num(l["amount"])
        if l["source"] == "target_kpis.md":
            if a != tgt:
                P.append(f"link3 {l['kpi_id']}: target {a} != target_kpis.md {tgt}")
            continue
        have = src.get(l["source"], {}).get(l["row_id"])
        if have is None:
            P.append(f"link3 {l['kpi_id']}: {l['source']} row {l['row_id']} does not exist in the source file")
        elif l["role"] == "adjustment" and a == 0:
            continue                                          # informational row (alias merge), existence is the check
        elif abs(a) != abs(have):
            P.append(f"link3 {l['kpi_id']}: {l['source']} row {l['row_id']} amount {a} != source {have}")
    return P, {"records_checked_link1": n1, "records_checked_link2": n2, "lineage_rows_checked_link3": n3}


# ------------------------------------------------------------------ put it together
def check(data_dir, snap, results, lineage):
    records = results["records"]
    P, counts = links(data_dir, records, lineage)
    want, have = recompute(data_dir, snap), {r["kpi_id"]: r for r in records}
    compared = 0
    for kid, w in want.items():
        r = have.get(kid)
        if r is None:
            P.append(f"missing: calc produced no record {kid}")
            continue
        compared += 1
        for fld in ("value", "numerator", "denominator"):
            a, b = w[fld], r[fld]
            b = None if b is None else num(str(b))
            same = (a is None and b is None) or (a is not None and b is not None and abs(a - b) <= (EPS if w["kind"] == "ratio" and fld == "value" else ZERO))
            if not same:
                P.append(f"recompute {kid}.{fld}: verifier {a} vs calc {b}")
    extra = sorted(set(have) - set(want))
    if extra:
        P.append(f"calc produced records the verifier did not expect: {extra[:5]}")
    # bridge identity, from the verifier's own numbers
    for m in MONTHS + ["TTM"]:
        c = have.get(f"gl_expense_bridge|{m}|", {}).get("extra", {}).get("components")
        if c and sum((num(str(v)) for v in c.values()), ZERO) != num(str(have[f"gl_expense_bridge|{m}|"]["value"])):
            P.append(f"bridge {m}: components do not add up to total GL expense")
    gaps = []
    for m in MONTHS:
        e = have.get(f"gl_billing_reconciliation|{m}|", {}).get("extra", {})
        if e and abs(num(str(e["difference"]))) > TOL:
            unexplained = [i for i in e["items"] if not i["accepted_by_approval"]]
            gaps.append({"month": m, "difference": str(e["difference"]), "items": [(i["kind"], i["rows"], i["accepted_by_approval"]) for i in e["items"]],
                         "unexplained": [(i["kind"], i["rows"]) for i in unexplained]})
    report = {"checks": {**counts, "records_recomputed": compared}, "problems": P, "reconciliation_gaps": gaps}
    if P:
        report["verdict"] = "mismatch"
    else:
        report["verdict"] = "findings" if any(g["unexplained"] for g in gaps) else "pass"
    return report


def verify_run(run_dir, data_dir, snap):
    run_dir = Path(run_dir)
    results = json.loads((run_dir / "kpi_results.json").read_text())
    lineage = rows(run_dir / "lineage.csv")
    rep = check(data_dir, snap, results, lineage)
    (run_dir / "verify_calc_report.json").write_text(json.dumps(rep, indent=2))
    if rep["verdict"] == "mismatch":
        raise CalcMismatch(rep["problems"])
    return rep
