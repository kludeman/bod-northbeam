"""Local approval page. Standard library only.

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


def make_handler(run_dir, token):
    run_dir = Path(run_dir)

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
            if not self._host_ok():
                return self._send(403, {"error": "bad host"})
            if self.path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/api/state":
                return self._send(200, {**build_state(run_dir), "token": token})
            if self.path == "/release":
                return self._send(200, RELEASE_PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/api/release":
                return self._send(200, {**release_state(run_dir), "token": token})
            self._send(404, {"error": "not found"})

        def do_POST(self):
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
                return self._send(200, build_state(run_dir))
            if self.path == "/api/reopen":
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


def make_server(run_dir, token, port=0):
    return LocalServer(("127.0.0.1", port), make_handler(run_dir, token))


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
