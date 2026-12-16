"""The release gate: the second human sign-off, after calc and the independent check, before anything is called a baseline.

  release_record.json  written ONLY by release(), which only the approval UI calls.
                       Holds a sha256 over the exact result files, the approval hash those results came from,
                       the verifier verdict, the releaser, the time and an optional note.
The pipeline's gate() only READS the record, re-checks every hash, then publishes output/baseline/.
Same limit as the mapping approval: a process with file access on this machine could forge a record.
"""
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import approval, orchestrator

RECORD = "release_record.json"
BUNDLE = ("kpi_results.json", "lineage.csv", "kpi_summary.md", "verify_calc_report.json")
PUBLISH_ALSO = ("dq_report.md", "dq_findings.json", "mapping_proposal.json", "approved_snapshot.json", "approval_record.json", RECORD)


class ReleaseError(Exception):
    def __init__(self, problems):
        self.problems = problems if isinstance(problems, list) else [problems]
        super().__init__("; ".join(self.problems))


def bundle_hash(run_dir):
    h = hashlib.sha256()
    for f in BUNDLE:
        p = Path(run_dir) / f
        if not p.exists():
            raise ReleaseError(f"{f} is missing: calc or the independent check has not finished")
        h.update(f.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def _json(run_dir, name):
    return json.loads((Path(run_dir) / name).read_text())


def view(run_dir):
    """What the person sees before releasing. Everything here is read from files the code wrote."""
    run_dir = Path(run_dir)
    rep, res = _json(run_dir, "verify_calc_report.json"), _json(run_dir, "kpi_results.json")
    recs = res["records"]
    att = []
    part = res["dso_partial_history"]
    att.append(f"DSO months flagged partial_history (no opening receivables): {', '.join(part['flagged_months']) or 'none'}. "
               f"Payment lag p90 {part['payment_lag_days']['p90']} days.")
    if any("includes_human_supplied_paid_dates" in r["flags"] for r in recs):
        att.append("DSO uses paid dates entered by a person at approval, not source data.")
    for r in recs:
        if r["kpi"] == "gl_billing_reconciliation" and r["extra"]["status"] == "gap":
            for i in r["extra"]["items"]:
                att.append(f"Reconciliation gap {r['period']}: {i['kind']} {i['amount']} ({', '.join(i['rows'])}) "
                           + ("accepted in the approval" if i["accepted_by_approval"] else "NOT covered by an approved decision"))
    ttm = [r for r in recs if r["kpi_id"] == "gl_expense_bridge|TTM|"]
    if ttm and ttm[0]["adjustments"]:
        att.append(f"Approved duplicate GL exclusions over the period: {ttm[0]['adjustments'][0]['amount']} across "
                   f"{len(ttm[0]['adjustments'][0]['row_ids'])} entries.")
    pc = [r for r in recs if r["kpi"] == "pipeline_coverage"][0]
    if pc["extra"]["memo_quarantined_rows_counted"]:
        m = pc["extra"]["memo_quarantined_rows_counted"][0]
        att.append(f"Pipeline coverage counts {m['row_id']} ({m['amount']}), whose notes hold quarantined text (D48). "
                   f"Without it: {pc['extra']['memo_coverage_without_them']}.")
    att.append("Revenue is invoice-based, not recognition-based (D29).")
    return {"verdict": rep["verdict"], "checks": rep["checks"], "problems": rep["problems"], "gaps": rep["reconciliation_gaps"],
            "attention": att, "summary_md": (run_dir / "kpi_summary.md").read_text(), "results_approval_sha256": res["meta"]["approval_sha256"]}


def release(run_dir, inputs_now, approved_by, note="", now=None):
    """Write the release record. Called only by the approval UI."""
    run_dir = Path(run_dir)
    name = (approved_by or "").strip()
    if not name:
        raise ReleaseError("type your name to release")
    try:
        _, arec = approval.load_approved(run_dir, inputs_now)
    except approval.ApprovalError as e:
        raise ReleaseError(f"the mapping approval is not valid: {e}")
    v = view(run_dir)
    if v["verdict"] not in ("pass", "findings"):
        raise ReleaseError(f"the independent check says '{v['verdict']}'; nothing can be released")
    if v["results_approval_sha256"] != arec["sha256"]:
        raise ReleaseError("these results were not calculated from the current approval")
    if v["verdict"] == "findings" and not note.strip():
        raise ReleaseError("the independent check has findings (gaps not covered by an approved decision): write a note saying why you release anyway")
    rec = {"bundle_sha256": bundle_hash(run_dir), "files": list(BUNDLE), "approval_sha256": arec["sha256"], "verifier_verdict": v["verdict"],
           "released_by": name, "released_at": now or datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "note": note.strip()[:1000], "source": "approval_ui", "inputs": inputs_now}
    (run_dir / RECORD).write_text(json.dumps(rec, indent=2))
    return rec


def load_released(run_dir, inputs_now):
    """Raises ReleaseError unless the record exists and every hash still matches."""
    run_dir = Path(run_dir)
    if not (run_dir / RECORD).exists():
        raise ReleaseError("not released yet")
    rec = json.loads((run_dir / RECORD).read_text())
    if bundle_hash(run_dir) != rec.get("bundle_sha256"):
        raise ReleaseError("the result files changed after release was signed")
    if rec.get("inputs") != inputs_now:
        raise ReleaseError("input files changed since release was signed")
    try:
        _, arec = approval.load_approved(run_dir, inputs_now)
    except approval.ApprovalError as e:
        raise ReleaseError(f"the mapping approval no longer holds: {e}")
    if rec.get("approval_sha256") != arec["sha256"]:
        raise ReleaseError("the release was signed against a different mapping approval")
    return rec


def publish(run_dir, out_dir):
    """Copy the released bundle and its supporting evidence to out_dir, replacing what was there."""
    run_dir, out_dir = Path(run_dir), Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    for f in (*BUNDLE, *PUBLISH_ALSO):
        if (run_dir / f).exists():
            shutil.copy2(run_dir / f, out_dir / f)
    (out_dir / "FROM_RUN.txt").write_text(f"{run_dir.name}\n")
    return sorted(p.name for p in out_dir.iterdir())


def gate(run, inputs_now, out_dir=None):
    """Orchestrator step for APPROVE_RELEASE. Read-only on approvals: it never writes a release record."""
    try:
        rec = load_released(run.dir, inputs_now)
    except ReleaseError as e:
        run.log("release pending", problems=[str(e)])
        return {"verdict": "pending", "problems": [str(e)]}
    out = Path(out_dir) if out_dir else orchestrator.abspath(run.s.get("baseline_dir") or "output/baseline")   # tests point baseline_dir at a temp folder
    files = publish(run.dir, out)
    run.log("released", released_by=rec["released_by"], released_at=rec["released_at"], bundle_sha256=rec["bundle_sha256"],
            published_to=orchestrator.rel(out), files=len(files))
    return {"verdict": "approved", "bundle_sha256": rec["bundle_sha256"]}
