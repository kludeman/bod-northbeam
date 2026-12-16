"""CLI entry point.

  .venv/bin/python -I run.py propose [--input input] [--out output/runs]
      Reads the files in input/ (three exports + target_kpis.md). PROFILE -> MAP -> VERIFY_MAP, then stops at the
      human gate (waiting_human).
      Writes dq_report.md, dq_findings.json, mapping_proposal.json, verifier_report.json
      and decision_items.json into a new run folder.

  .venv/bin/python -I run.py ui <run_dir> [--port 8765]
      Opens the approval page. Only this process writes the approval record.

  .venv/bin/python -I run.py resume <run_dir>
      After you pressed Approve in the UI: re-reads the record (never writes one) and
      moves the run on, or prints exactly what is still missing.

After approval, resume runs CALC (deterministic), then VERIFY_RESULTS (independent recompute), then waits at the
release gate: sign on the /release page, resume again, and output/baseline/ is published.
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))  # -I drops the script dir from sys.path

from src import approval, calc, data, mapper, orchestrator, profiler, release, verifier, verify_calc  # noqa: E402


def _kw(run):
    return getattr(run, "llm_kw", {})   # tests inject a fake client here


def _write_proposal(run, rows, summary):
    (run.dir / "mapping_proposal.json").write_text(json.dumps({"labels": rows, "summary": summary}, indent=2))


def _read_proposal(run):
    return json.loads((run.dir / "mapping_proposal.json").read_text())


def step_profile(run):
    frames = data.load_frames(run.data_path)
    findings, summary = profiler.profile(frames, **_kw(run))
    (run.dir / "dq_findings.json").write_text(json.dumps({"findings": findings, "summary": summary}, indent=2))
    profiler.write_report(findings, summary, run.dir / "dq_report.md")
    return {"verdict": "ok", "findings": len(findings)}


def step_map(run):
    frames = data.load_frames(run.data_path)
    findings = json.loads((run.dir / "dq_findings.json").read_text())["findings"]
    rows, summary = mapper.propose(frames, findings, feedback=run.s["feedback"], **_kw(run))
    _write_proposal(run, rows, summary)
    items = approval.write(run.dir, run.s["run_id"], run.s["inputs"], rows, findings, frames)
    return {"verdict": "ok", "labels": len(rows), "decision_items": len(items)}


def step_verify_map(run):
    frames = data.load_frames(run.data_path)
    findings = json.loads((run.dir / "dq_findings.json").read_text())["findings"]
    prop = _read_proposal(run)
    rows = prop["labels"]
    res = verifier.verify(run.data_path, findings, rows, rejects_so_far=run.s["rejects"], **_kw(run))
    (run.dir / "verifier_report.json").write_text(json.dumps(res, indent=2))
    if res["verdict"] == "pass":
        # carry the verifier's view into the approval file; unresolved disagreements go to the human blank
        code_checks = {lab: i["detail"] for i in res["issues"] if i["check"] == "identical_totals" for lab in i.get("labels", [])}
        for r in rows:
            if r["label"] in code_checks:
                r["code_check"] = code_checks[r["label"]]
            if r["label"] in res["notes"]:
                r["verifier_note"] = res["notes"][r["label"]]
            if r["label"] in res["unresolved"]:
                r["needs_review"] = True
                r["verifier_suggests"] = res["unresolved"][r["label"]]["verifier_suggests"]
        _write_proposal(run, rows, prop["summary"])
        approval.write(run.dir, run.s["run_id"], run.s["inputs"], rows, findings, frames)
    return {"verdict": res["verdict"], "rationale": res["rationale"]}


def step_approve_mapping(run):
    inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}   # hashes of the files as they are NOW
    return approval.gate(run, _read_proposal(run)["labels"], inputs_now)


def step_calc(run):
    """Deterministic. Reads the approval only through load_approved, which refuses on any hash mismatch."""
    inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}
    snap, rec = approval.load_approved(run.dir, inputs_now)
    findings = json.loads((run.dir / "dq_findings.json").read_text())["findings"]
    quarantined = [r for f in findings if f["category"] == "prompt_injection" for r in f["row_ids"]]
    res = calc.compute(data.load_frames(run.data_path), snap, quarantined)
    calc.write_outputs(run.dir, res, {"run_id": run.s["run_id"], "approved_by": rec["approved_by"], "approved_at": rec["approved_at"],
                                      "approval_sha256": rec["sha256"], "inputs": inputs_now, "pull_date": str(data.PULL_DATE)})
    return {"verdict": "ok", "records": len(res["records"]), "lineage_rows": len(res["lineage"])}


def step_verify_results(run):
    """Independent recompute from the CSVs (verify_calc shares no code with calc). A mismatch is a calc bug, not a
    mapping problem, so it raises: the orchestrator retries, then escalates to the human. It does not go back to MAP."""
    inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}
    snap, _ = approval.load_approved(run.dir, inputs_now)
    rep = verify_calc.verify_run(run.dir, run.data_path, snap)
    return {"verdict": rep["verdict"], "problems": [], "gaps": [g["month"] for g in rep["reconciliation_gaps"]], **rep["checks"]}


def step_approve_release(run):
    """Read-only on approvals: checks the person's release record, then publishes output/baseline/."""
    inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}
    return release.gate(run, inputs_now)


STEPS = {"PROFILE": step_profile, "MAP": step_map, "VERIFY_MAP": step_verify_map, "APPROVE_MAPPING": step_approve_mapping,
         "CALC": step_calc, "VERIFY_RESULTS": step_verify_results, "APPROVE_RELEASE": step_approve_release}


def drive(run, steps=STEPS):
    """Run until the run needs a human, escalates, finishes, or reaches a stage not built yet."""
    while run.s["status"] == "running" and run.s["stage"] in steps:
        run.step(steps)
    return run.s["status"]


def describe(run):
    where = orchestrator.rel(run.dir)   # repo-relative, so the commands below can be pasted from the repo root
    print(f"run: {where}\nstage: {run.s['stage']}   status: {run.s['status']}   rejects: {run.s['rejects']}")
    for h in run.s["history"][-4:]:
        extra = h.get("error") or h.get("reason") or h.get("rationale") or ""
        print("  -", h["event"], extra if isinstance(extra, str) else "")
        for p in (h.get("problems") or [])[:12]:
            print("      *", p)
    if run.s["status"] == "waiting_human":
        gate = run.s["stage"]
        page = "release page (http://127.0.0.1:8765/release)" if gate == "APPROVE_RELEASE" else "approval page"
        print(f"\nNext: .venv/bin/python -I run.py ui {where}   (open the {page}, review and sign)"
              f"\nthen: .venv/bin/python -I run.py resume {where}")
    elif run.s["stage"] not in STEPS and run.s["status"] == "running":
        print(f"\nStage {run.s['stage']} is not built yet. Everything before it is approved and saved.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["propose", "ui", "resume"])
    ap.add_argument("run_dir", nargs="?")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="do not open a browser (ui command)")
    ap.add_argument("--input", default=str(ROOT / "input"), help="folder holding the files to process (default: input/)")
    ap.add_argument("--out", default=str(ROOT / "output" / "runs"))
    a = ap.parse_args()
    if a.command == "propose":
        gone = data.missing_inputs(a.input)
        if gone:
            sys.exit(f"Missing from {orchestrator.rel(a.input)}/: {', '.join(gone)}\n"
                     f"Put the three exports and target_kpis.md there. To try the sample pack: cp data/*.csv data/target_kpis.md input/")
        run_dir = Path(a.out) / datetime.now().strftime("run-%Y%m%d-%H%M%S")
        run = orchestrator.Run.start(run_dir, data.input_paths(a.input))
        run.s["data_dir"] = orchestrator.rel(a.input)
        run.save()
    elif a.command == "ui":
        if not a.run_dir:
            ap.error("ui needs a run folder")
        from src import ui   # only the UI process can write an approval
        return ui.serve(a.run_dir, a.port, open_browser=not a.no_open)
    else:
        if not a.run_dir:
            ap.error("resume needs a run folder")
        run = orchestrator.Run.load(a.run_dir)
        run.resume()
    drive(run)
    describe(run)


if __name__ == "__main__":
    main()
