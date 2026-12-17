import http.client
import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from src import approval, data, orchestrator, profiler, ui
from test_mapper_approval import full_proposal

DATA = Path(__file__).resolve().parent.parent / "data"
TOKEN = "tok-123"


@pytest.fixture
def server(tmp_path):
    frames = data.load_frames(DATA)
    findings = profiler.run_checks(frames)
    run = orchestrator.Run.start(tmp_path / "r", data.input_paths(DATA))
    run.s["data_dir"] = str(DATA)
    run.s["stage"], run.s["status"] = "APPROVE_MAPPING", "waiting_human"      # where a real run waits for the person
    run.save()
    prop = full_proposal(frames, findings)
    (run.dir / "mapping_proposal.json").write_text(json.dumps({"labels": prop, "summary": ""}))
    approval.write(run.dir, run.s["run_id"], run.s["inputs"], prop, findings, frames)
    srv = ui.make_server(run.dir, TOKEN)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv.server_port, run.dir
    srv.shutdown()
    srv.server_close()


def call(port, method, path, body=None, token=TOKEN, host=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": host or f"127.0.0.1:{port}", "Content-Type": "application/json"}
    if token:
        headers["X-Token"] = token
    c.request(method, path, json.dumps(body) if body is not None else None, headers)
    r = c.getresponse()
    raw = r.read()
    c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw.decode()


def answered(state):
    """The choices a person makes in the page to clear every blank."""
    return {"mapping": {m["label"]: {"bucket": "operating_expense", "sub_bucket": "other_opex"}
                        for m in state["mapping"] if not m["current"]["bucket"]},
            "decisions": {i["id"]: {"choice": "exclude_from_receivables"} for i in state["items"]
                          if i["category"] == "paid_without_paid_date"}}


def test_page_is_served_and_renders_data_as_text_only(server):
    port, _ = server
    status, html = call(port, "GET", "/approve")
    assert status == 200 and "<script>" in html
    assert "innerHTML" not in html and "insertAdjacentHTML" not in html and "document.write" not in html


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_page_script_actually_renders_every_card_against_a_live_server(server):
    # Regression: passing arrays to replaceChildren rendered 0 cards in a browser while every API test passed.
    port, _ = server
    out = subprocess.run(["node", str(Path(__file__).with_name("ui_render_check.js")), str(port)],
                         capture_output=True, text=True, timeout=30)
    r = json.loads(out.stdout)
    assert r["errors"] == [] and r["cards"] == 10 and r["red"] == 1 and r["alertCards"] == 1
    assert r["dsoNoLeaning"] and r["dsoOptions"] == 3 and r["dsoPreferredFirst"] and r["dsoDateInputsHiddenUntilChosen"]
    assert r["dupShowsRawEntries"] and r["dupKeepDropRadios"] and r["numericHeadersRightAligned"]
    assert "choose an option" in r["footer"] and "Approve" in r["footer"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_every_edit_a_person_makes_in_the_page_reaches_the_server(server):
    # Regression: after the first autosave the page swapped in the server's copy of its state while the cards kept
    # editing the old objects, so every later edit was silently dropped and Approve never enabled.
    port, run_dir = server
    out = subprocess.run(["node", str(Path(__file__).with_name("ui_interact_check.js")), str(port), TOKEN],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr[-600:]
    r = json.loads(out.stdout)
    saved = json.loads((run_dir / approval.INPUT).read_text())
    paid = [i for i in json.loads((run_dir / approval.ITEMS).read_text()) if i["category"] == "paid_without_paid_date"][0]
    ans = saved["decisions"][paid["id"]]
    assert ans["choice"] == "enter_dates"
    assert ans["lines"] == {"INV-10686": "2026-08-15", "INV-10698": "2026-08-20"}      # both dates, not just the first
    assert r["dateInputs"] == 2 and not any("B2" in x for x in r["footer"].split(" | ") if "choose" in x or "date" in x)


def test_state_carries_everything_the_page_needs(server):
    port, _ = server
    status, s = call(port, "GET", "/api/state")
    assert status == 200 and s["token"] == TOKEN
    assert len(s["mapping"]) == 32 and len(s["items"]) == 10 and s["approved"] is None
    assert len(s["problems"]) == 2                      # the two unanswered questions
    assert "revenue" in s["field_mapping"] and "unmapped" not in s["buckets"]


def test_post_without_the_token_or_with_a_foreign_host_is_refused(server):
    port, run_dir = server
    assert call(port, "POST", "/api/save", {}, token=None)[0] == 403
    assert call(port, "POST", "/api/save", {}, token="wrong")[0] == 403
    assert call(port, "POST", "/api/save", {}, host="evil.example.com")[0] == 403
    assert call(port, "GET", "/api/state", host="evil.example.com")[0] == 403    # DNS-rebinding guard
    assert not (run_dir / approval.INPUT).exists()


def test_save_then_approve_writes_the_record_only_through_the_ui(server):
    port, run_dir = server
    _, s = call(port, "GET", "/api/state")
    code, body = call(port, "POST", "/api/approve", {"approved_by": "Keith"})
    assert code == 422 and body["problems"] and not (run_dir / approval.RECORD).exists()   # blocked while blanks remain
    code, s2 = call(port, "POST", "/api/save", answered(s))
    assert code == 200 and s2["problems"] == []
    assert call(port, "POST", "/api/approve", {"approved_by": "  "})[0] == 422             # a name is required
    code, s3 = call(port, "POST", "/api/approve", {"approved_by": "Keith"})
    assert code == 200 and s3["approved"]["approved_by"] == "Keith"
    inputs = {p: orchestrator.hash_file(p) for p in orchestrator.Run.load(run_dir).s["inputs"]}
    snap, rec = approval.load_approved(run_dir, inputs)
    assert rec["sha256"] == s3["approved"]["sha256"] and snap["effects"]["dso_headline"] == "exclude_from_receivables"


def test_no_edits_after_approval_until_reopened(server):
    port, run_dir = server
    _, s = call(port, "GET", "/api/state")
    call(port, "POST", "/api/save", answered(s))
    call(port, "POST", "/api/approve", {"approved_by": "K"})
    assert call(port, "POST", "/api/save", {"decisions": {s["items"][0]["id"]: {"choice": "exclude_from_gl_side"}}})[0] == 409
    code, s2 = call(port, "POST", "/api/reopen", {})
    assert code == 200 and s2["approved"] is None and not (run_dir / approval.RECORD).exists()
    assert call(port, "POST", "/api/save", {"decisions": {}})[0] == 200


def test_reopen_is_refused_once_results_exist(server):
    port, run_dir = server
    _, s = call(port, "GET", "/api/state")
    call(port, "POST", "/api/save", answered(s))
    assert call(port, "POST", "/api/approve", {"approved_by": "K"})[0] == 200
    (run_dir / "kpi_results.json").write_text("{}")                                  # calc has produced results for this approval
    code, body = call(port, "POST", "/api/reopen", {})
    assert code == 409 and "new run" in body["error"] and (run_dir / approval.RECORD).exists()


def test_malformed_post_is_rejected(server):
    port, _ = server
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", "/api/save", "{not json", {"Host": f"127.0.0.1:{port}", "X-Token": TOKEN})
    assert c.getresponse().status == 400


# ------------------------------------------------------------------ progress status and hooks
def test_status_says_whose_turn_it_is_and_labels_every_step_in_plain_words(server):
    port, run_dir = server
    code, st = call(port, "GET", "/api/status")
    assert code == 200 and st["state"] == "your_turn" and st["go"] == "/approve" and st["auto"] is False
    assert [x["label"] for x in st["steps"]][0] == "Read and check the three files" and len(st["steps"]) == 8
    assert [x["state"] for x in st["steps"]] == ["done"] * 3 + ["active"] + ["todo"] * 4
    _, s = call(port, "GET", "/api/state")
    call(port, "POST", "/api/save", answered(s))
    call(port, "POST", "/api/approve", {"approved_by": "K"})
    st = call(port, "GET", "/api/status")[1]
    assert st["state"] == "stalled" and "run.py resume" in st["message"]               # no worker attached (plain `ui` mode): says what to run


def test_the_progress_message_while_the_model_works_says_how_long_it_usually_takes(server):
    port, run_dir = server
    run = orchestrator.Run.load(run_dir)
    for stage in ("PROFILE", "MAP", "VERIFY_MAP"):
        run.s["stage"], run.s["status"] = stage, "running"
        run.save()
        st = ui.status(run_dir, {"error": lambda: None, "busy": lambda: True})
        assert st["state"] == "working" and "usually takes under a minute" in st["message"], stage


def test_working_page_is_served_and_the_approval_form_moved_to_approve(server):
    port, _ = server
    code, html = call(port, "GET", "/")
    assert code == 200 and "/api/status" in html and "innerHTML" not in html and "<pre" not in html
    assert call(port, "GET", "/report")[0] == 404                                      # not written until calc has run


def test_hooks_fire_after_a_successful_approve_and_release_only(tmp_path):
    frames = data.load_frames(DATA)
    findings = profiler.run_checks(frames)
    run = orchestrator.Run.start(tmp_path / "r", data.input_paths(DATA))
    run.s["data_dir"], run.s["stage"], run.s["status"] = str(DATA), "APPROVE_MAPPING", "waiting_human"
    run.save()
    prop = full_proposal(frames, findings)
    (run.dir / "mapping_proposal.json").write_text(json.dumps({"labels": prop, "summary": ""}))
    approval.write(run.dir, run.s["run_id"], run.s["inputs"], prop, findings, frames)
    fired = []
    srv = ui.make_server(run.dir, TOKEN, 0, {"approved": lambda: fired.append("approved"), "released": lambda: fired.append("released")})
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_port
        assert call(port, "POST", "/api/approve", {"approved_by": "K"})[0] == 422 and fired == []     # refused: nothing fires
        _, s = call(port, "GET", "/api/state")
        call(port, "POST", "/api/save", answered(s))
        assert call(port, "POST", "/api/approve", {"approved_by": "K"})[0] == 200 and fired == ["approved"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_worker_error_shows_as_needs_attention(server):
    port, run_dir = server
    st = ui.status(run_dir, {"error": lambda: "ValueError: bad file", "busy": lambda: False})
    assert st["state"] == "attention" and st["detail"] == "ValueError: bad file"
