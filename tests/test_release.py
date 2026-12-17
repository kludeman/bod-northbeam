"""Release gate tests. Releases here are signed by test code on temp copies; the real run is released only by the person (D37)."""
import json
import re
import shutil
import shutil as sh
import subprocess
import threading
from pathlib import Path

import pytest

from src import approval, calc, data, orchestrator, profiler, release, report, ui, verify_calc
from test_approval import answer
from test_calc import REAL_MAP
from test_mapper_approval import full_proposal
import http.client

DATA = Path(__file__).resolve().parent.parent / "data"
SRC = Path(__file__).resolve().parent.parent / "src"
TOKEN = "tok-r"


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """A complete run folder: approved mapping, calc outputs, independent check. Built once, copied per test."""
    root = tmp_path_factory.mktemp("rel")
    frames = data.load_frames(DATA)
    findings = profiler.run_checks(frames)
    prop = full_proposal(frames, findings)
    for p in prop:
        p["bucket"], p["sub_bucket"], p["needs_review"] = *REAL_MAP[p["label"]], False
    run = orchestrator.Run.start(root / "runs", data.input_paths(DATA))
    run.s["data_dir"] = orchestrator.rel(DATA)
    run.s["stage"] = "APPROVE_RELEASE"
    run.save()
    (run.dir / "mapping_proposal.json").write_text(json.dumps({"labels": prop, "summary": ""}))
    (run.dir / "dq_findings.json").write_text(json.dumps({"findings": findings, "summary": ""}))
    (run.dir / "dq_report.md").write_text("report\n")
    approval.write(run.dir, run.s["run_id"], run.s["inputs"], prop, findings, frames)
    answer(run.dir, prop, mapping={"6200 Rent": {"bucket": "operating_expense", "sub_bucket": "rent"}})
    approval.approve(run.dir, prop, run.s["inputs"], DATA, "mapper-approver")
    snap, arec = approval.load_approved(run.dir, run.s["inputs"])
    res = calc.compute(frames, snap, ["OPP-3185"])
    calc.write_outputs(run.dir, res, {"run_id": run.s["run_id"], "approved_by": arec["approved_by"], "approved_at": arec["approved_at"],
                                      "approval_sha256": arec["sha256"], "inputs": run.s["inputs"], "pull_date": "2026-12-05"})
    report.write(run.dir)
    verify_calc.verify_run(run.dir, DATA, snap)
    return run.dir


@pytest.fixture
def rd(built, tmp_path):
    d = tmp_path / built.name
    sh.copytree(built, d)
    return d


def inputs_of(d):
    return orchestrator.Run.load(d).s["inputs"]


def test_view_tells_the_person_what_to_read_before_releasing(rd):
    v = release.view(rd)
    assert v["verdict"] == "pass" and v["problems"] == [] and v["checks"]["records_recomputed"] == len(json.loads((rd / "kpi_results.json").read_text())["records"]) == 90
    text = " ".join(v["attention"])
    assert "JE-70443" in text and "Accepted in the approval" in text
    assert "OPP-3185" in text and "quarantined" in text and "partial history" in text and "invoice-based" in text
    assert "GL exclusions" in text


def test_release_writes_a_record_bound_to_the_exact_files_and_the_approval(rd):
    inp = inputs_of(rd)
    with pytest.raises(release.ReleaseError, match="not released yet"):
        release.load_released(rd, inp)
    with pytest.raises(release.ReleaseError, match="name"):
        release.release(rd, inp, "  ")
    rec = release.release(rd, inp, "Keith", "ok", now="2026-12-16T12:00:00+00:00")
    assert rec["bundle_sha256"] == release.bundle_hash(rd) and rec["released_by"] == "Keith" and rec["source"] == "approval_ui"
    assert rec["approval_sha256"] == approval.load_approved(rd, inp)[1]["sha256"] and rec["verifier_verdict"] == "pass"
    assert release.load_released(rd, inp) == rec


@pytest.mark.parametrize("what", ["results", "summary", "lineage", "report", "inputs", "approval_snapshot", "approval_record"])
def test_anything_changed_after_release_voids_it(rd, what):
    inp = inputs_of(rd)
    release.release(rd, inp, "K")
    if what == "results":
        (rd / "kpi_results.json").write_text((rd / "kpi_results.json").read_text().replace('"headline": true', '"headline": false', 1))
    elif what == "summary":
        (rd / "report.html").write_text((rd / "report.html").read_text() + "x")
    elif what == "lineage":
        (rd / "lineage.csv").write_text((rd / "lineage.csv").read_text() + "x")
    elif what == "report":
        (rd / "verify_calc_report.json").write_text((rd / "verify_calc_report.json").read_text().replace("pass", "findings", 1))
    elif what == "inputs":
        inp = {**inp, next(iter(inp)): "tampered"}
    elif what == "approval_snapshot":
        (rd / approval.SNAP).write_bytes((rd / approval.SNAP).read_bytes().replace(b"exclude_from_receivables", b"treat_as_unpaid") + b" ")
    elif what == "approval_record":
        rec = json.loads((rd / approval.RECORD).read_text())
        rec["sha256"] = "0" * 64
        (rd / approval.RECORD).write_text(json.dumps(rec))
    with pytest.raises(release.ReleaseError):
        release.load_released(rd, inp)


def test_results_from_a_different_approval_cannot_be_released(rd):
    res = json.loads((rd / "kpi_results.json").read_text())
    res["meta"]["approval_sha256"] = "f" * 64
    (rd / "kpi_results.json").write_text(json.dumps(res))
    with pytest.raises(release.ReleaseError, match="not calculated from the current approval"):
        release.release(rd, inputs_of(rd), "K")


def set_report(rd, **kw):
    rep = json.loads((rd / "verify_calc_report.json").read_text())
    rep.update(kw)
    (rd / "verify_calc_report.json").write_text(json.dumps(rep))


def test_findings_need_a_written_reason_and_a_mismatch_cannot_be_released(rd):
    inp = inputs_of(rd)
    set_report(rd, verdict="findings")
    with pytest.raises(release.ReleaseError, match="write a note"):
        release.release(rd, inp, "K")
    assert release.release(rd, inp, "K", "gap understood, management confirming")["verifier_verdict"] == "findings"
    set_report(rd, verdict="mismatch")
    with pytest.raises(release.ReleaseError, match="nothing can be released"):
        release.release(rd, inp, "K", "note")


def test_gate_is_read_only_then_publishes_the_released_bundle(rd, tmp_path):
    run = orchestrator.Run.load(rd)
    run.s["baseline_dir"] = str(tmp_path / "baseline")
    inp = inputs_of(rd)
    out = release.gate(run, inp)
    assert out["verdict"] == "pending" and not (rd / release.RECORD).exists() and not (tmp_path / "baseline").exists()
    release.release(rd, inp, "K")
    assert release.gate(run, inp)["verdict"] == "approved"
    files = {p.name for p in (tmp_path / "baseline").iterdir()}
    assert {"kpi_results.json", "lineage.csv", "report.html", "verify_calc_report.json", "release_record.json", "approved_snapshot.json",
            "approval_record.json", "dq_findings.json", "FROM_RUN.txt"} <= files
    assert (tmp_path / "baseline" / "FROM_RUN.txt").read_text().strip() == rd.name
    assert release.bundle_hash(tmp_path / "baseline") == json.loads((tmp_path / "baseline" / "release_record.json").read_text())["bundle_sha256"]


def test_a_tampered_bundle_is_never_published(rd, tmp_path):
    run = orchestrator.Run.load(rd)
    run.s["baseline_dir"] = str(tmp_path / "baseline")
    release.release(rd, inputs_of(rd), "K")
    (rd / "lineage.csv").write_text((rd / "lineage.csv").read_text() + "x")
    assert release.gate(run, inputs_of(rd))["verdict"] == "pending" and not (tmp_path / "baseline").exists()


def test_the_orchestrator_finishes_the_run_after_release(rd, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("runpy_mod", Path(__file__).resolve().parent.parent / "run.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    run = orchestrator.Run.load(rd)
    run.s["baseline_dir"] = str(tmp_path / "baseline")
    run.save()
    assert runner.drive(run) == "waiting_human" and run.s["stage"] == "APPROVE_RELEASE"
    release.release(rd, run.s["inputs"], "K")
    run.resume()
    assert runner.drive(run) == "done" and run.s["stage"] == "DONE"
    assert (tmp_path / "baseline" / "report.html").exists()


def test_only_the_ui_calls_release():
    callers = [p.name for p in SRC.glob("*.py") if p.name != "release.py" and "release.release(" in p.read_text()]
    assert callers == ["ui.py"]
    assert "release.release(" not in (Path(__file__).resolve().parent.parent / "run.py").read_text()


# ------------------------------------------------------------------ through the UI
@pytest.fixture
def server(rd):
    srv = ui.make_server(rd, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_port, rd
    srv.shutdown()
    srv.server_close()


def call(port, method, path, body=None, token=TOKEN):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    h = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", **({"X-Token": token} if token else {})}
    c.request(method, path, json.dumps(body) if body is not None else None, h)
    r = c.getresponse()
    raw = r.read()
    c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw.decode()


def test_release_page_shows_the_report_in_a_frame_not_a_pre_block(server):
    port, _ = server
    code, html = call(port, "GET", "/release")
    assert code == 200 and "<pre" not in html and 'src: "/report"' in html
    code, rep = call(port, "GET", "/report")
    assert code == 200 and "<table>" in rep and "<pre" not in rep


def test_release_page_is_text_only_and_state_is_ready(server):
    port, _ = server
    code, html = call(port, "GET", "/release")
    assert code == 200 and "innerHTML" not in html and "insertAdjacentHTML" not in html and "document.write" not in html
    code, s = call(port, "GET", "/api/release")
    assert code == 200 and s["ready"] and s["verdict"] == "pass" and s["released"] is None and s["token"] == TOKEN


def test_release_through_the_ui_needs_token_name_and_the_right_stage(server):
    port, rd = server
    assert call(port, "POST", "/api/release", {"released_by": "K"}, token=None)[0] == 403
    assert call(port, "POST", "/api/release", {"released_by": "  "})[0] == 422
    assert not (rd / release.RECORD).exists()
    code, s = call(port, "POST", "/api/release", {"released_by": "Keith", "note": "n"})
    assert code == 200 and s["released"]["released_by"] == "Keith" and (rd / release.RECORD).exists()
    assert call(port, "POST", "/api/release", {"released_by": "Keith"})[0] == 409          # once


def test_release_is_refused_before_calc_has_run(server):
    port, rd = server
    run = orchestrator.Run.load(rd)
    run.s["stage"] = "APPROVE_MAPPING"
    run.save()
    code, s = call(port, "GET", "/api/release")
    assert code == 200 and not s["ready"] and "approval" in s["reason"]
    assert call(port, "POST", "/api/release", {"released_by": "K"})[0] == 409


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_release_page_script_works_like_a_person_using_it(server):
    port, rd = server
    out = subprocess.run(["node", str(Path(__file__).with_name("ui_release_check.js")), str(port), "Keith"], capture_output=True, text=True, timeout=40)
    assert out.returncode == 0, out.stderr[-500:]
    r = json.loads(out.stdout)
    assert r["errors"] == [] and "pass" in r["text"] and "JE-70443" in r["text"]
    assert r["disabledAtStart"] and r["disabledWithoutName"] and not r["disabledWithNameAndBox"]       # needs the box AND a name
    assert r["redirect"] == "/"                                                                         # then the progress page takes over
    assert json.loads((rd / release.RECORD).read_text())["released_by"] == "Keith"
