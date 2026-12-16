"""Verifier: independent structural checks (code) plus an LLM challenge pass.

Independence: the structural checks read the CSV with the `csv` module and use Decimal.
They import no calculation or loading code from data.py, mapper.py or profiler.py,
only the bucket definitions. A bug in one implementation will not be shared by the other.

Only failures caused by the mapping make the verifier reject (D4). Data problems, such as
a duplicate posting, are reported as findings and never sent back to the mapper.
"""
import csv
import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import guardrails, llm
from .mapper import BUCKETS, KPI_DEFINITIONS, VALID
from .orchestrator import MAX_REJECTS

MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
TOL = Decimal("0.005")


def _dec(s):
    try:
        return Decimal(s.replace(",", "").replace("$", "").strip()) if s.strip() else Decimal(0)
    except InvalidOperation:
        return None


def _month(s):
    """(year, month) from the four GL date formats. Slash dates are US month/day (D38); one whose first
    part is over 12 does not convert and returns None (the person supplies a valid date)."""
    s = s.strip()
    if m := re.fullmatch(r"(\d{4})-(\d{2})-\d{2}", s):
        return int(m[1]), int(m[2])
    if m := re.fullmatch(r"(\d{4})/(\d{1,2})/\d{1,2}", s):
        return int(m[1]), int(m[2])
    if m := re.fullmatch(r"\d{1,2}-([A-Za-z]{3})-(\d{4})", s):
        return int(m[2]), MONTHS.get(m[1].lower())
    if m := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s):
        a = int(m[1])
        return (int(m[3]), a) if a <= 12 else None
    return None


def read_gl(data_dir):
    with open(Path(data_dir) / "gl_export.csv", newline="") as f:
        return list(csv.DictReader(f))


def structural_checks(data_dir, rows, dup_later=()):
    """rows: [{label, bucket, sub_bucket, (debit_total, credit_total, lines)}].
    Returns issues: {check, severity: reject|warning|info, label, detail, rows}."""
    gl = read_gl(data_dir)
    issues = []

    def add(check, severity, detail, label=None, ids=()):
        issues.append({"check": check, "severity": severity, "label": label, "detail": detail, "rows": list(ids)})

    by_label = defaultdict(list)
    for r in gl:
        by_label[r["account"]].append(r)
    got = Counter(r["label"] for r in rows)
    for lab in sorted(set(by_label) - set(got)):
        add("coverage", "reject", "GL label has no mapping", lab, [r["entry_id"] for r in by_label[lab]])
    for lab in sorted(set(got) - set(by_label)):
        add("coverage", "reject", "mapping names a label that is not in the GL", lab)
    for lab, n in got.items():
        if n > 1:
            add("double_count", "reject", f"label is mapped {n} times, so it would be counted in more than one bucket", lab)

    sub_of = {}
    totals = {}
    for r in rows:
        lab = r["label"]
        sub_of[lab] = (r["bucket"], r["sub_bucket"])
        if (r["bucket"], r["sub_bucket"]) not in VALID:
            add("valid_pair", "reject", f"({r['bucket']!r}, {r['sub_bucket']!r}) is not a valid bucket/sub_bucket pair", lab)
        if r["bucket"] == "unmapped":
            add("unmapped", "reject", "label is unmapped", lab)
        lines = by_label.get(lab, [])
        deb = sum((_dec(x["debit"]) or Decimal(0) for x in lines), Decimal(0))
        cre = sum((_dec(x["credit"]) or Decimal(0) for x in lines), Decimal(0))
        totals[lab] = (deb, cre)
        if "debit_total" in r and (abs(Decimal(r["debit_total"]) - deb) > TOL or abs(Decimal(r["credit_total"]) - cre) > TOL
                                   or r.get("lines", len(lines)) != len(lines)):
            add("totals_match_source", "reject", "proposal totals or line count differ from the GL file", lab)
        if r["bucket"] != "unmapped" and lab in by_label:
            ok = cre > deb if r["bucket"] == "revenue" else deb > cre
            if not ok:
                add("sign", "reject", f"bucket '{r['bucket']}' contradicts the debit/credit side of this label "
                    f"(debits {deb}, credits {cre})", lab)

    # Labels with identical line counts and totals in the same sub-bucket: renamed label or double posting?
    twins = defaultdict(list)
    for r in rows:
        if "debit_total" in r and r["label"] in by_label and r["bucket"] != "unmapped":
            twins[(r["debit_total"], r["credit_total"], len(by_label[r["label"]]), r["bucket"], r["sub_bucket"])].append(r["label"])
    for labs in twins.values():
        if len(labs) < 2:
            continue
        mo = {lab: {_month(x["date"]) for x in by_label[lab]} - {None} for lab in labs}   # None = date not yet convertible
        both = sorted(set.intersection(*mo.values()))
        if both:
            add("identical_totals", "warning", f"{', '.join(labs)} have identical line counts and totals and both post in "
                f"{', '.join(f'{y}-{m:02d}' for y, m in both)}: possible double posting", None)
        else:
            add("identical_totals", "info", f"{', '.join(labs)} have identical line counts and totals but no month in common: "
                "the same account under two labels in different months, not a double posting", None)
        issues[-1]["labels"] = list(labs)

    all_d = sum((_dec(r["debit"]) or Decimal(0) for r in gl), Decimal(0))
    all_c = sum((_dec(r["credit"]) or Decimal(0) for r in gl), Decimal(0))
    mapped_d = sum((totals[lab][0] for lab in set(got) & set(by_label)), Decimal(0))
    mapped_c = sum((totals[lab][1] for lab in set(got) & set(by_label)), Decimal(0))
    if abs(all_d - mapped_d) > TOL or abs(all_c - mapped_c) > TOL:
        add("ledger_completeness", "reject", "the mapped labels do not account for every debit and credit in the GL")

    # One description (same words) mapped to different sub-buckets is a red flag.
    descs = defaultdict(set)
    for lab, lines in by_label.items():
        for d in {x["description"].strip() for x in lines if x["description"].strip() and not guardrails.scan_text(x["description"])}:
            if lab in sub_of:
                descs[d].add(sub_of[lab])
    for d, subs in sorted(descs.items()):
        if len(subs) > 1:
            add("same_description_different_bucket", "reject",
                f"description '{d}' is mapped to more than one sub-bucket: {sorted(subs)}")

    # Month coverage per sub-bucket: recurring costs should post the same number of lines each month.
    per = defaultdict(lambda: defaultdict(list))
    for lab, lines in by_label.items():
        if lab in sub_of and sub_of[lab][0] != "unmapped":
            for x in lines:
                ym = _month(x["date"])
                if ym:
                    per[sub_of[lab]][ym].append(x["entry_id"])
    for sub, months in sorted(per.items()):
        counts = {ym: len(v) for ym, v in months.items()}
        mode, freq = Counter(counts.values()).most_common(1)[0]
        if freq / len(counts) < 0.5:          # no regular cadence (e.g. revenue): nothing to say
            continue
        for ym, n in sorted(counts.items()):
            if n == mode:
                continue
            ids = months[ym]
            tag = f"{ym[0]}-{ym[1]:02d}"
            if n > mode:
                explained = sum(1 for i in ids if i in set(dup_later)) >= n - mode
                add("month_coverage", "info" if explained else "warning",
                    f"{sub[1]} has {n} lines in {tag} against a usual {mode}"
                    + (": explained by a duplicate-posting finding" if explained else ": not explained by any finding"),
                    None, ids)
            else:
                add("month_coverage", "warning", f"{sub[1]} has {n} lines in {tag} against a usual {mode}: a line may be missing or mapped elsewhere", None, ids)
    return issues


# ---------------------------------------------------------------- LLM challenge
SCHEMA = {
    "type": "object", "required": ["label_reviews", "verdict", "rationale"],
    "properties": {
        "label_reviews": {"type": "array", "items": {
            "type": "object", "required": ["label", "agree", "concern", "alt_bucket", "alt_sub_bucket"],
            "properties": {"label": {"type": "string"}, "agree": {"type": "boolean"}, "concern": {"type": "string"},
                           "alt_bucket": {"type": "string"}, "alt_sub_bucket": {"type": "string"}}}},
        "verdict": {"type": "string", "enum": ["pass", "reject"]},
        "rationale": {"type": "string"},
    },
}


def _payload(data_dir, rows, flagged_texts=()):
    gl = read_gl(data_dir)
    descs = defaultdict(set)
    for r in gl:
        d = r["description"].strip()
        if d and not guardrails.scan_text(d):
            descs[r["account"]].add(d)
    return {"buckets": BUCKETS, "kpi_definitions": KPI_DEFINITIONS,
            "mapping_to_review": [{k: r.get(k) for k in ("label", "bucket", "sub_bucket", "confidence", "rationale",
                                                          "lines", "debit_total", "credit_total")}
                                  | {"descriptions": sorted(descs.get(r["label"], []))[:8]} for r in rows]}


def _check(rows, payload):
    want = sorted(r["label"] for r in rows)
    current = {r["label"]: (r["bucket"], r["sub_bucket"]) for r in rows}

    def check(out):
        errs = []
        got = sorted(x["label"] for x in out["label_reviews"])
        if got != want:
            errs.append(f"label_reviews must cover every label exactly once. Differences: "
                        f"{sorted(set(want) ^ set(got))}")
        dis = 0
        for x in out["label_reviews"]:
            if not x["agree"]:
                dis += 1
                alt = (x["alt_bucket"], x["alt_sub_bucket"])
                if alt not in VALID or alt == current.get(x["label"]) or alt[0] == "unmapped":
                    errs.append(f"{x['label']}: when you disagree you must give a different, valid alternative pair")
                if not x["concern"].strip():
                    errs.append(f"{x['label']}: say what is wrong")
        if out["verdict"] == "reject" and dis == 0:
            errs.append("verdict is reject but you disagree with no label")
        if out["verdict"] == "pass" and dis:
            errs.append("you disagree with at least one label, so the verdict must be reject")
        nums = guardrails.invented_numbers([x["concern"] for x in out["label_reviews"]] + [out["rationale"]], payload)
        if nums:
            errs.append(f"prose contains figures not in the data: {nums}. Remove them.")
        return errs
    return check


def verify(data_dir, findings, rows, rejects_so_far=0, **llm_kw):
    """Return a result dict: verdict (pass|reject), rationale, issues, label_reviews, notes, unresolved."""
    dup_later = [max(g, key=lambda x: int("".join(c for c in x if c.isdigit()) or 0))
                 for f in findings if f["category"] == "duplicate_content" for g in f["detail"]["groups"]]
    issues = structural_checks(data_dir, rows, dup_later)
    hard = [i for i in issues if i["severity"] == "reject"]
    res = {"issues": issues, "label_reviews": [], "notes": {}, "unresolved": {}}
    if hard:   # mapping-attributable, deterministic: no need to ask the model
        res.update(verdict="reject", rationale="Structural checks failed: " + "; ".join(
            f"{i['label'] or 'ledger'}: {i['detail']}" for i in hard))
        return res
    payload = _payload(data_dir, rows)
    out = llm.call_llm("verifier", payload, SCHEMA, check=_check(rows, payload), **llm_kw)
    res["label_reviews"] = out["label_reviews"]
    dis = [x for x in out["label_reviews"] if not x["agree"]]
    res["notes"] = {x["label"]: x["concern"] for x in out["label_reviews"] if x["concern"].strip()}
    if dis and rejects_so_far < MAX_REJECTS:
        res.update(verdict="reject", rationale="Verifier disagrees with: " + "; ".join(
            f"{x['label']} -> {x['alt_bucket']}/{x['alt_sub_bucket']} ({x['concern']})" for x in dis))
    else:
        res.update(verdict="pass", rationale=out["rationale"])
        if dis:   # reject budget spent: the person chooses between the two positions
            res["unresolved"] = {x["label"]: {"verifier_suggests": f"{x['alt_bucket']} / {x['alt_sub_bucket']}",
                                              "concern": x["concern"]} for x in dis}
    return res
