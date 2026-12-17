"""Local pages for the two human gates and the progress view. Standard library only.

This is the ONLY place that writes the person's input and the approval record (see approval.py).
Safety: binds to 127.0.0.1; checks the Host header (DNS rebinding); POSTs need a per-process token
that only the same-origin page can read (cross-site requests); values are rendered with textContent.
Limit: the agent that runs this process could call the same endpoints. By decision D37 it never does.
"""
import json
import secrets
import socketserver
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import approval, orchestrator, release
from .mapper import BUCKETS

PAGE = Path(__file__).with_name("approve.html")
RELEASE_PAGE = Path(__file__).with_name("release.html")
WORKING_PAGE = Path(__file__).with_name("working.html")

# What the person sees as progress, in plain words.
STEPS = [("PROFILE", "Read and check the three files"), ("MAP", "Propose where each ledger account goes"),
         ("VERIFY_MAP", "Check the proposed mapping"), ("APPROVE_MAPPING", "You approve the mapping and decisions"),
         ("CALC", "Calculate the KPIs"), ("VERIFY_RESULTS", "Re-check every number independently"),
         ("APPROVE_RELEASE", "You release the baseline"), ("DONE", "Publish the baseline and report")]
ORDER = [k for k, _ in STEPS]


def status(run_dir, hooks=None):
    """Where the run is, for the progress page. Read-only: reads state.json and checks which records exist."""
    run_dir = Path(run_dir)
    run = orchestrator.Run.load(run_dir)
    s = run.s
    stage, st = s["stage"], s["status"]
    approved, released = (run_dir / approval.RECORD).exists(), (run_dir / release.RECORD).exists()
    last = s["history"][-1] if s["history"] else {}
    out = {"run_id": s["run_id"], "stage": stage, "status": st, "rejects": s["rejects"], "go": None, "state": "working",
           "message": "", "detail": "", "auto": hooks is not None,
           "resume": ".venv/bin/python -I run.py resume " + orchestrator.rel(run_dir)}
    i = ORDER.index(stage) if stage in ORDER else 0
    out["steps"] = [{"label": lab, "state": "done" if j < i or st == "done" else "active" if j == i else "todo"} for j, (_, lab) in enumerate(STEPS)]
    err = hooks["error"]() if hooks else None
    if err:
        out.update(state="attention", message="Something went wrong while running a step.", detail=err)
    elif st == "escalated":
        reason = next((h.get("reason", "") for h in reversed(s["history"]) if h["event"] == "escalated to human"), "")
        out.update(state="attention", message="The run stopped and needs you.", detail=reason)
    elif st == "done":
        rel_rec = json.loads((run_dir / release.RECORD).read_text()) if released else {}
        pub = next((h.get("published_to") for h in reversed(s["history"]) if h["event"] == "released"), "")
        out.update(state="done", message="Released and published.", released=rel_rec, published_to=pub,
                   approved=approval._read(run_dir / approval.RECORD, {}))
    elif st == "waiting_human" and stage == "APPROVE_MAPPING" and not approved:
        out.update(state="your_turn", go="/approve", message="Your turn: review the mapping and decisions, then press Approve.")
    elif st == "waiting_human" and stage == "APPROVE_RELEASE" and not released:
        out.update(state="your_turn", go="/release", message="Your turn: review the results, then press Release.")
    elif hooks is None and (approved and stage == "APPROVE_MAPPING" or released and stage == "APPROVE_RELEASE" or st == "running"):
        out.update(state="stalled", message="Nothing is running this run. Continue it with: .venv/bin/python -I run.py resume "
                   + orchestrator.rel(run_dir))
    else:
        out["message"] = {"PROFILE": "The model is reading your files and checking them. This usually takes under a minute.",
                          "MAP": "The model is proposing where each ledger account goes. This usually takes under a minute.",
                          "VERIFY_MAP": "The mapping is being checked, by code and by a second model pass. This usually takes under a minute.",
                          "CALC": "Calculating the KPIs.", "VERIFY_RESULTS": "Re-checking every number with separate code.",
                          "APPROVE_MAPPING": "Approved. Starting the calculation.", "APPROVE_RELEASE": "Released. Publishing."}.get(stage, "Working.")
    if last.get("event") == "step failed" and out["state"] == "working":
        out["detail"] = f"Retrying after a problem: {last.get('error', '')}"
    if s["rejects"]:
        out["detail"] = (out["detail"] + " " if out["detail"] else "") + f"The mapping was sent back to the mapper {s['rejects']} time(s)."
    return out


def build_state(run_dir):
    run_dir = Path(run_dir)
    run = orchestrator.Run.load(run_dir)
    prop = json.loads((run_dir / "mapping_proposal.json").read_text())["labels"]
    items = approval._read(run_dir / approval.ITEMS, [])
    ctx = approval._read(run_dir / approval.CONTEXT, {})
    inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}
    problems, stats, st = approval.check(run_dir, prop, inputs_now, run.data_path)
    approved = None
    try:
        _, rec = approval.load_approved(run_dir, inputs_now)
        approved = rec
    except approval.ApprovalError:
        pass
    return {
        "run_id": run.s["run_id"], "stage": run.s["stage"], "status": run.s["status"],
        "buckets": {b: s for b, s in BUCKETS.items() if b != "unmapped"},
        "mapping": [{**{k: p.get(k) for k in ("label", "lines", "debit_total", "credit_total", "sample_descriptions",
                                                "rationale", "confidence", "needs_review", "code_check", "verifier_note",
                                                "verifier_suggests", "bucket", "sub_bucket")},
                     "current": st["mapping"][p["label"]]} for p in prop],
        "items": [{**it, "current": st["decisions"][it["id"]], "note": st["notes"].get(it["id"], "")} for it in items],
        "warnings": approval.warnings(items, st["decisions"]),
        "problems": problems, "stats": stats, "approved": approved,
        "field_mapping": ctx.get("field_mapping", {}), "for_information": ctx.get("for_information", []),
    }


def release_state(run_dir):
    run_dir = Path(run_dir)
    run = orchestrator.Run.load(run_dir)
    inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}
    out = {"run_id": run.s["run_id"], "stage": run.s["stage"], "ready": False, "released": None, "reason": None}
    try:
        out["released"] = release.load_released(run_dir, inputs_now)
    except release.ReleaseError:
        pass
    if run.s["stage"] not in ("APPROVE_RELEASE", "DONE"):
        out["reason"] = f"the run is at {run.s['stage']}: finish the mapping approval, then run resume so calc and the independent check run"
        return out
    try:
        out.update(release.view(run_dir))
        out["ready"] = out["verdict"] in ("pass", "findings")
    except (release.ReleaseError, FileNotFoundError) as e:
        out["reason"] = str(e)
    return out


def make_handler(run_dir, token, hooks=None):
    run_dir = Path(run_dir)
    hooks = hooks or None
    hook = lambda name: hooks[name]() if hooks and name in hooks else None   # noqa: E731

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # quiet
            pass

        def _host_ok(self):
            port = self.server.server_port
            return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            try:
                self._get()
            except Exception as e:     # a page asking too early (no files yet) must not kill the server
                self._send(503, {"error": f"not ready: {type(e).__name__}"})

        def do_POST(self):
            try:
                self._post()
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def _get(self):
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            if self.path == "/":
                return self._send(200, WORKING_PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/approve":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/api/status":
                return self._send(200, status(run_dir, hooks))
            if self.path == "/report":
                f = run_dir / "report.html"
                if not f.exists():
                    return self._send(404, b"The report is written when the calculation finishes.", "text/plain; charset=utf-8")
                self._send(200, f.read_bytes(), "text/html; charset=utf-8")
                return hook("report_served")
            if self.path == "/api/state":
                return self._send(200, {**build_state(run_dir), "token": token})
            if self.path == "/release":
                return self._send(200, RELEASE_PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/api/release":
                return self._send(200, {**release_state(run_dir), "token": token})
            self._send(404, {"error": "not found"})

        def _post(self):
            if not self._host_ok() or self.headers.get("X-Token") != token:
                return self._send(403, {"error": "forbidden"})
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                return self._send(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad json"})
            prop = json.loads((run_dir / "mapping_proposal.json").read_text())["labels"]
            items = approval._read(run_dir / approval.ITEMS, [])
            run = orchestrator.Run.load(run_dir)
            inputs_now = {p: orchestrator.hash_file(p) for p in run.s["inputs"]}
            if self.path == "/api/release":
                if release_state(run_dir).get("released"):
                    return self._send(409, {"error": "already released; start a new run to change anything"})
                if run.s["stage"] != "APPROVE_RELEASE":
                    return self._send(409, {"error": f"the run is at {run.s['stage']}, not at the release gate"})
                try:
                    release.release(run_dir, inputs_now, body.get("released_by", ""), body.get("note", ""))
                except release.ReleaseError as e:
                    return self._send(422, {"error": "cannot release", "problems": e.problems})
                hook("released")
                return self._send(200, release_state(run_dir))
            if self.path == "/api/save":
                if (run_dir / approval.RECORD).exists():
                    return self._send(409, {"error": "already approved: re-open first"})
                approval.save_input(run_dir, body, prop, items)
                return self._send(200, build_state(run_dir))
            if self.path == "/api/approve":
                try:
                    approval.approve(run_dir, prop, inputs_now, run.data_path, body.get("approved_by", ""))
                except approval.ApprovalError as e:
                    return self._send(422, {"error": "cannot approve", "problems": e.problems})
                hook("approved")
                return self._send(200, build_state(run_dir))
            if self.path == "/api/reopen":
                if run.s["stage"] != "APPROVE_MAPPING" or (run_dir / "kpi_results.json").exists():
                    return self._send(409, {"error": "results already exist for this approval; start a new run to change it"})
                for f in (approval.RECORD, approval.SNAP):
                    (run_dir / f).unlink(missing_ok=True)
                return self._send(200, build_state(run_dir))
            self._send(404, {"error": "not found"})

    return Handler


class LocalServer(ThreadingHTTPServer):
    def server_bind(self):
        # The stdlib calls socket.getfqdn() here, a DNS lookup that can stall for tens of seconds on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.socket.getsockname()[1]


def make_server(run_dir, token, port=0, hooks=None):
    return LocalServer(("127.0.0.1", port), make_handler(run_dir, token, hooks))


def serve(run_dir, port=8765, open_browser=True):
    token = secrets.token_urlsafe(24)
    srv = make_server(run_dir, token, port)
    url = f"http://127.0.0.1:{port}/"
    print(f"Approval page for {Path(run_dir).name}: {url}\nRelease page (after calc has run): {url}release\nPress Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
