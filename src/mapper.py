"""Mapper: the model proposes a KPI bucket for each GL account label; code checks it.

The model sees per-label counts and totals (computed here, not by the model), up to
three sample descriptions, and the bucket list. It returns bucket, sub-bucket,
confidence and rationale per label. Code then:
  - requires every label exactly once and a valid bucket/sub-bucket pair,
  - rejects prose that contains figures not in the payload,
  - overrides confidence to 'low' when the debit/credit side contradicts the bucket.
Nothing is calculated for any KPI here.
"""
from decimal import Decimal

from . import guardrails, llm
from .data import dec

# bucket -> allowed sub-buckets. Mirrors target_kpis.md.
BUCKETS = {
    "revenue": ["services_revenue"],
    "cost_of_delivery": ["delivery_payroll", "subcontractors", "hosting"],
    "operating_expense": ["sales_marketing_payroll", "ga_payroll", "rent", "software",
                          "marketing", "travel", "other_opex"],
    "excluded_from_ebitda": ["depreciation_amortization", "interest", "taxes"],
    "unmapped": ["none"],
}
VALID = {(b, s) for b, subs in BUCKETS.items() for s in subs}
CONF = ["high", "medium", "low"]

SCHEMA = {
    "type": "object", "required": ["mappings", "summary"],
    "properties": {
        "mappings": {"type": "array", "items": {
            "type": "object", "required": ["label", "bucket", "sub_bucket", "confidence", "rationale"],
            "properties": {"label": {"type": "string"},
                           "bucket": {"type": "string", "enum": list(BUCKETS)},
                           "sub_bucket": {"type": "string"},
                           "confidence": {"type": "string", "enum": CONF},
                           "rationale": {"type": "string"}}}},
        "summary": {"type": "string"},
    },
}

KPI_DEFINITIONS = {
    "revenue": "Services revenue recognised in the month.",
    "cost_of_delivery": "Delivery payroll, subcontractors and hosting.",
    "operating_expense": "Everything else operating, below cost of delivery.",
    "excluded_from_ebitda": "Depreciation, amortization, interest and taxes.",
    "gross_margin": "(revenue - cost of delivery) / revenue",
    "ebitda": "revenue - cost of delivery - operating expenses",
}


def label_stats(gl_view):
    """Per-label facts computed by code. gl_view is a decision_view of the GL
    (flagged description cells already blanked)."""
    out = []
    for label, g in gl_view.groupby("account", sort=True):
        deb = sum((d for d in map(dec, g.debit) if d is not None), Decimal(0))
        cre = sum((c for c in map(dec, g.credit) if c is not None), Decimal(0))
        descs = sorted({d for d in g.description if d.strip()})[:3] if "description" in g.columns else []
        out.append({"label": label, "lines": len(g), "debit_total": str(deb.quantize(Decimal("0.01"))),
                    "credit_total": str(cre.quantize(Decimal("0.01"))), "sample_descriptions": descs,
                    "entry_ids": g.entry_id.tolist()})
    return out


def sign_ok(bucket, stats):
    """Revenue should be net credit; every other bucket net debit."""
    deb, cre = Decimal(stats["debit_total"]), Decimal(stats["credit_total"])
    if bucket == "unmapped":
        return True
    return cre > deb if bucket == "revenue" else deb > cre


def _flags(findings):
    return [{"source": f["source"], "row_id": f["row_ids"][0], "column": f["detail"]["column"]}
            for f in findings if f["category"] in ("prompt_injection", "prompt_injection_suspect")]


def _payload(stats, feedback):
    return {"buckets": BUCKETS, "kpi_definitions": KPI_DEFINITIONS, "feedback_from_verifier": feedback,
            "labels": [{k: v for k, v in s.items() if k != "entry_ids"} for s in stats]}


def _check(stats, payload):
    want = [s["label"] for s in stats]

    def check(out):
        errs, got = [], [m["label"] for m in out["mappings"]]
        if sorted(got) != sorted(want):
            errs.append(f"labels must match the input exactly once each. missing: {sorted(set(want) - set(got))}, "
                        f"unknown or repeated: {sorted(x for x in set(got) if x not in want or got.count(x) > 1)}")
        for m in out["mappings"]:
            if (m["bucket"], m["sub_bucket"]) not in VALID:
                errs.append(f"{m['label']}: sub_bucket '{m['sub_bucket']}' is not valid for bucket '{m['bucket']}'. "
                            f"Valid: {BUCKETS.get(m['bucket'])}")
        nums = guardrails.invented_numbers([m["rationale"] for m in out["mappings"]] + [out["summary"]], payload)
        if nums:
            errs.append(f"prose contains figures not in the data: {nums}. Remove them; do not count or estimate.")
        return errs
    return check


def propose(frames, findings, feedback=None, **llm_kw):
    """Return (proposal dict, summary). proposal[label] has stats + the model's proposal + code checks."""
    gl_view = guardrails.decision_view(frames["gl"], "gl", "entry_id", _flags(findings), keep_text=("description",))
    stats = label_stats(gl_view)
    payload = _payload(stats, feedback)
    out = llm.call_llm("mapper", payload, SCHEMA, check=_check(stats, payload), **llm_kw)
    by_label = {m["label"]: m for m in out["mappings"]}
    proposal = []
    for s in stats:
        m = by_label[s["label"]]
        sign = sign_ok(m["bucket"], s)
        conf = m["confidence"] if sign else "low"   # code overrides the model on a sign contradiction
        proposal.append({**s, "bucket": m["bucket"], "sub_bucket": m["sub_bucket"],
                         "model_confidence": m["confidence"], "confidence": conf, "sign_check": sign,
                         "rationale": m["rationale"],
                         "needs_review": conf != "high" or m["bucket"] == "unmapped"})
    return proposal, out["summary"]
