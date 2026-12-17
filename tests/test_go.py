"""The chained `go` flow: worker thread + progress page + the two gates, end to end in replay mode (no API key).
The 'person' here is test code posting to the same endpoints the pages use, on temp copies; the real run is signed by Keith (D37)."""
import http.client
import json
import threading
import time
from pathlib import Path

import pytest

import run as runner
from src import approval, data, orchestrator, release, ui
from test_ui import answered

DATA = Path(__file__).resolve().parent.parent / "data"


SERVERS = {}


def srv_of(chain):
    return SERVERS[chain[0]]


def call(port, method, path, body=None, token=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    h = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", **({"X-Token": token} if token else {})}
    c.request(method, path, json.dumps(body) if body is not None else None, h)
    r = c.getresponse()
    raw = r.read()
    c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw.decode()


def wait_for(port, pred, what, timeout=90):
    end, last = time.time() + timeout, None
    while time.time() < end:
        code, st = call(port, "GET", "/api/status")
        last = st
        if code == 200 and pred(st):
            return st
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}; last status: {last}")


@pytest.fixture
def chain(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODE", "replay")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    srv, worker, run_dir = runner.start_go(DATA, tmp_path / "runs", port=0, baseline_dir=tmp_path / "baseline", quiet=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    SERVERS[srv.server_port] = srv
    yield srv.server_port, worker, run_dir, tmp_path / "baseline"
    srv.shutdown()
    srv.server_close()


def test_go_runs_the_whole_chain_with_only_two_human_actions(chain):
    port, worker, run_dir, baseline = chain
    assert call(port, "GET", "/")[0] == 200                                           # the progress page is available immediately
    st = wait_for(port, lambda s: s["state"] == "your_turn", "the approval gate")     # the worker profiled, mapped and verified on its own
    assert st["go"] == "/approve" and st["stage"] == "APPROVE_MAPPING" and not (run_dir / approval.RECORD).exists()
    assert [x["state"] for x in st["steps"]] == ["done"] * 3 + ["active"] + ["todo"] * 4

    code, s = call(port, "GET", "/api/state")                                         # the person answers and approves, as the page does
    token = s["token"]
    ans = answered(s)
    for it in s["items"]:        # which model-found extra cards appear depends on the recorded reply; a person answers any that are blank
        if it["category"] == "llm_extra_issue":
            ans["decisions"][it["id"]] = {"choice": "accept_as_is"}
    assert call(port, "POST", "/api/save", ans, token)[0] == 200
    assert call(port, "POST", "/api/approve", {"approved_by": "test-approver"}, token)[0] == 200
    st = wait_for(port, lambda s: s["state"] == "your_turn" and s["go"] == "/release", "the release gate")   # calc and the independent check ran by themselves
    assert (run_dir / "report.html").exists() and not baseline.exists()               # nothing published before the second signature

    code, r = call(port, "GET", "/api/release")
    assert code == 200 and r["verdict"] == "pass" and r["ready"]
    assert call(port, "POST", "/api/release", {"released_by": "test-releaser"}, r["token"])[0] == 200
    st = wait_for(port, lambda s: s["state"] == "done", "the end")
    assert st["released"]["released_by"] == "test-releaser" and st["approved"]["approved_by"] == "test-approver"
    assert {"report.html", "kpi_results.json", "lineage.csv", "release_record.json", "FROM_RUN.txt"} <= {p.name for p in baseline.iterdir()}
    code, rep = call(port, "GET", "/report")
    assert code == 200 and "<table>" in rep and "186,400.00" in rep
    assert (baseline / "report.html").read_bytes() == (run_dir / "report.html").read_bytes()
    assert orchestrator.Run.load(run_dir).s["stage"] == "DONE" and worker.error is None

    # the process ends once the report has been served after DONE (it does not wait for Ctrl+C), then refuses connections
    t0 = time.time()
    assert runner.wait_and_close(srv_of(chain), worker, run_dir, grace=0.3, cap=30) == "report viewed" and time.time() - t0 < 10
    srv_of(chain).server_close()                                  # what go() does next, in its finally block
    with pytest.raises(OSError):
        http.client.HTTPConnection("127.0.0.1", port, timeout=2).request("GET", "/api/status")


def test_a_wrong_release_is_refused_and_the_chain_waits(chain):
    port, worker, run_dir, baseline = chain
    wait_for(port, lambda s: s["state"] == "your_turn", "the approval gate")
    _, s = call(port, "GET", "/api/state")
    # releasing before approval is refused: the run is not at the release gate
    assert call(port, "POST", "/api/release", {"released_by": "x"}, s["token"])[0] == 409
    assert not (run_dir / release.RECORD).exists() and not baseline.exists()


def test_a_kick_that_arrives_while_the_worker_is_finishing_is_not_lost(tmp_path, monkeypatch):
    run = orchestrator.Run.start(tmp_path / "r", data.input_paths(DATA))
    calls, hold = [], threading.Event()

    def slow_drive(r):
        calls.append(1)
        if len(calls) == 1:
            hold.wait(5)
        return r.s["status"]
    monkeypatch.setattr(runner, "drive", slow_drive)
    w = runner.Worker(run.dir, quiet=True)
    w.kick()
    end = time.time() + 5
    while not calls and time.time() < end:
        time.sleep(0.01)
    w.kick()                                  # a button pressed while the first pass is still running
    hold.set()
    while w.busy() and time.time() < end:
        time.sleep(0.01)
    assert len(calls) == 2 and not w.busy()


def test_a_crash_in_the_worker_is_shown_to_the_person_not_swallowed(tmp_path, monkeypatch):
    run = orchestrator.Run.start(tmp_path / "r", data.input_paths(DATA))
    monkeypatch.setattr(runner, "drive", lambda r: (_ for _ in ()).throw(RuntimeError("boom")))
    w = runner.Worker(run.dir, quiet=True)
    w.kick()
    end = time.time() + 5
    while w.busy() and time.time() < end:
        time.sleep(0.01)
    assert w.error == "RuntimeError: boom"
    st = ui.status(run.dir, {"error": lambda: w.error, "busy": w.busy})
    assert st["state"] == "attention" and "boom" in st["detail"] and "run.py resume" in st["resume"]


def test_a_report_viewed_before_the_run_is_done_does_not_end_the_process(chain):
    port, worker, run_dir, baseline = chain
    wait_for(port, lambda s: s["state"] == "your_turn", "the approval gate")
    call(port, "GET", "/report")                                  # 404 now; and even a 200 before DONE must not count
    assert not worker.report_served.is_set()


def test_the_process_also_ends_when_nobody_ever_views_the_finished_report(tmp_path):
    run = orchestrator.Run.start(tmp_path / "r", data.input_paths(DATA))
    run.s["stage"], run.s["status"] = "DONE", "done"
    run.save()
    w = runner.Worker(run.dir, quiet=True)
    w.report_served = threading.Event()
    srv = ui.make_server(run.dir, "t", 0, None)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    t0 = time.time()
    assert runner.wait_and_close(srv, w, run.dir, grace=0.1, cap=1.0) == "report not viewed" and 0.9 < time.time() - t0 < 6
    srv.server_close()
