import pytest

from src.orchestrator import MAX_REJECTS, MAX_RETRIES, Run


@pytest.fixture
def run(tmp_path):
    f = tmp_path / "in.csv"
    f.write_text("a,b\n1,2\n")
    return Run.start(tmp_path / "run1", [f]), f


def ok(**kw):
    return lambda r: {"verdict": "pass", **kw}


def steps(**over):
    base = {s: ok() for s in ["PROFILE", "MAP", "VERIFY_MAP", "CALC", "VERIFY_RESULTS"]}
    base["APPROVE_MAPPING"] = lambda r: {"verdict": "approved"}
    base["APPROVE_RELEASE"] = lambda r: {"verdict": "approved"}
    base.update(over)
    return base


def test_happy_path_reaches_done_and_persists(run):
    r, _ = run
    assert r.run(steps()) == "done"
    assert Run.load(r.dir).s["stage"] == "DONE"


def test_nothing_calculates_before_mapping_approval(run):
    r, _ = run
    calc = []
    s = steps(APPROVE_MAPPING=lambda r: {"verdict": "pending"},
              CALC=lambda r: calc.append(1) or {"verdict": "pass"})
    assert r.run(s) == "waiting_human"
    assert r.s["stage"] == "APPROVE_MAPPING" and calc == []
    s["APPROVE_MAPPING"] = lambda r: {"verdict": "approved"}  # human signs
    r.resume()
    assert r.run(s) == "done" and calc == [1]


def test_reject_goes_back_to_map_with_rationale(run):
    r, _ = run
    seen = []
    verdicts = iter(["reject", "pass"])
    s = steps(MAP=lambda r: seen.append(r.s["feedback"]) or {"verdict": "pass"},
              VERIFY_MAP=lambda r: {"verdict": next(verdicts), "rationale": "5100 unmapped"})
    assert r.run(s) == "done"
    assert seen == [None, "5100 unmapped"]


def test_escalates_after_max_rejects(run):
    r, _ = run
    s = steps(VERIFY_MAP=lambda r: {"verdict": "reject", "rationale": "bad"})
    assert r.run(s) == "escalated"
    assert r.s["rejects"] == MAX_REJECTS + 1


def test_data_findings_do_not_loop_back_to_mapper(run):
    r, _ = run
    s = steps(VERIFY_RESULTS=lambda r: {"verdict": "findings"})
    assert r.run(s) == "done" and r.s["rejects"] == 0


def test_failing_step_retries_then_escalates(run):
    r, _ = run
    n = []
    def boom(r): n.append(1); raise RuntimeError("bad output")
    assert r.run(steps(PROFILE=boom)) == "escalated"
    assert len(n) == MAX_RETRIES + 1


def test_wrong_verdict_counts_as_failure(run):
    r, _ = run
    assert r.run(steps(VERIFY_MAP=lambda r: {"verdict": "maybe"})) == "escalated"


def test_changed_input_escalates(run):
    r, f = run
    f.write_text("a,b\n9,9\n")
    assert r.run(steps()) == "escalated"
    assert "input changed" in r.s["history"][-1]["reason"]


def test_missing_step_escalates(run):
    r, _ = run
    s = steps()
    del s["MAP"]
    assert r.run(s) == "escalated"


def test_paths_are_stored_relative_to_the_repo_and_resolve_from_any_directory(tmp_path, monkeypatch):
    from src import orchestrator as o
    inside = o.ROOT / "data" / "gl_export.csv"
    assert o.rel(inside) == "data/gl_export.csv" and o.abspath("data/gl_export.csv") == inside
    outside = tmp_path / "x.csv"
    outside.write_text("a")
    assert o.rel(outside) == str(outside.resolve()) and o.abspath(outside) == outside   # outside the repo: absolute
    monkeypatch.chdir(tmp_path)                                                         # not the repo root
    assert o.hash_file("data/gl_export.csv") == o.hash_file(inside)
    run = o.Run.start(tmp_path / "r", [inside])
    assert list(run.s["inputs"]) == ["data/gl_export.csv"]
