"""CLI entry point.

  .venv/bin/python -I run.py go [--input input] [--port 8765] [--no-open]
      The whole chain in one command. Starts a new run, opens a progress page in the browser, and moves on by itself:
      propose and map, then the approval form (you press Approve), then calc and the independent check, then the
      release form (you press Release), then publishes output/baseline/ and shows the report.
      The commands below are the same steps run one at a time.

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
import secrets
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))  # -I drops the script dir from sys.path

from src import approval, calc, data, mapper, orchestrator, profiler, release, report, verifier, verify_calc  # noqa: E402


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
    report.write(run.dir)    # the readable report, built from the files just written; part of the release bundle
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


class Worker:
    """Runs the pipeline in a background thread so the browser stays responsive. One thread at a time; a kick that
    arrives while it is finishing is remembered and run next, so a button press is never lost."""

    def __init__(self, run_dir, quiet=False):
        self.run_dir, self.quiet = Path(run_dir), quiet
        self.mu, self.running, self.pending, self.error = threading.Lock(), False, False, None

    def busy(self):
        with self.mu:
            return self.running or self.pending

    def kick(self):
        with self.mu:
            self.pending = True
            if self.running:
                return
            self.running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            with self.mu:
                if not self.pending:
                    self.running = False
                    return
                self.pending = False
            try:
                run = orchestrator.Run.load(self.run_dir)
                run.resume()                       # acts only if the run was waiting for a person or escalated
                drive(run)
                self.error = None
                if not self.quiet:
                    print(f"  [{run.s['stage']}] {run.s['status']}", flush=True)
            except Exception as e:                 # never let a thread die silently: the page shows this
                self.error = f"{type(e).__name__}: {e}"


def start_go(input_dir, out_dir, port=8765, baseline_dir=None, quiet=False):
    """Create a run and start the page and the worker. Returns (server, worker, run_dir). Does not block."""
    from src import ui   # only the UI process can write an approval
    gone = data.missing_inputs(input_dir)
    if gone:
        sys.exit(f"Missing from {orchestrator.rel(input_dir)}/: {', '.join(gone)}\n"
                 f"Put the three exports and target_kpis.md there. To try the sample pack: cp data/*.csv data/target_kpis.md input/")
    run_dir = Path(out_dir) / datetime.now().strftime("run-%Y%m%d-%H%M%S")
    run = orchestrator.Run.start(run_dir, data.input_paths(input_dir))
    run.s["data_dir"] = orchestrator.rel(input_dir)
    if baseline_dir:
        run.s["baseline_dir"] = str(baseline_dir)
    run.save()
    worker = Worker(run_dir, quiet=quiet)
    worker.report_served = threading.Event()

    def report_served():   # only a view AFTER the run is done counts: the release page also shows the report, earlier
        if orchestrator.Run.load(run_dir).s["status"] == "done":
            worker.report_served.set()
    hooks = {"approved": worker.kick, "released": worker.kick, "busy": worker.busy, "error": lambda: worker.error, "report_served": report_served}
    try:
        srv = ui.make_server(run_dir, secrets.token_urlsafe(24), port, hooks)
    except OSError as e:
        sys.exit(f"Cannot open port {port}: {e}. Try --port <another number>.")
    worker.kick()
    return srv, worker, run_dir


def wait_and_close(srv, worker, run_dir, grace=3.0, cap=60.0):
    """Block until the run is DONE and the browser has fetched the report, then stop the server after a short grace.
    If nobody fetches the report within cap seconds of DONE (tab closed), stop anyway. Returns why it stopped."""
    done_at = None
    while True:
        if orchestrator.Run.load(run_dir).s["status"] == "done":
            done_at = done_at or time.time()
            if worker.report_served.is_set():
                time.sleep(grace)
                reason = "report viewed"
                break
            if time.time() - done_at > cap:
                reason = "report not viewed"
                break
        time.sleep(0.25)
    srv.shutdown()
    return reason


def go(a):
    srv, worker, run_dir = start_go(a.input, a.out, a.port)
    url = f"http://127.0.0.1:{srv.server_port}/"
    print(f"Run {orchestrator.rel(run_dir)} started. Progress page: {url}\n"
          f"It moves on by itself: you approve the mapping, then release the baseline. It exits when the report is on screen. Ctrl+C to stop early.")
    if not a.no_open:
        webbrowser.open(url)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        wait_and_close(srv, worker, run_dir)
        s = orchestrator.Run.load(run_dir).s
        pub = next((h.get("published_to") for h in reversed(s["history"]) if h["event"] == "released"), "output/baseline")
        print(f"Done. Released and published to {pub}\nThe report is {orchestrator.abspath(pub) / 'report.html'} (open it any time).")
    except KeyboardInterrupt:
        print("Stopped. The run can be continued with: .venv/bin/python -I run.py resume " + orchestrator.rel(run_dir))
    finally:
        srv.server_close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["go", "propose", "ui", "resume"])
    ap.add_argument("run_dir", nargs="?")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="do not open a browser (ui command)")
    ap.add_argument("--input", default=str(ROOT / "input"), help="folder holding the files to process (default: input/)")
    ap.add_argument("--out", default=str(ROOT / "output" / "runs"))
    a = ap.parse_args()
    if a.command == "go":
        return go(a)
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
