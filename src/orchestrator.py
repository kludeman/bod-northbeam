"""Python state machine. State lives on disk, one JSON file per run.

Flow:  PROFILE -> MAP -> VERIFY_MAP -> APPROVE_MAPPING (human)
       -> CALC -> VERIFY_RESULTS -> APPROVE_RELEASE (human) -> DONE

Rules enforced here, not in the agents:
- a step that raises or returns the wrong shape is retried up to MAX_RETRIES,
  then the run escalates to the human;
- a verifier 'reject' sends work back to MAP with the rationale; after
  MAX_REJECTS rejects the run escalates;
- nothing past APPROVE_MAPPING runs until that gate says 'approved';
- if an input file changes after the run started, the run escalates.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

STAGES = ["PROFILE", "MAP", "VERIFY_MAP", "APPROVE_MAPPING",
          "CALC", "VERIFY_RESULTS", "APPROVE_RELEASE", "DONE"]
MAX_RETRIES = 2   # retries after the first try, per stage
MAX_REJECTS = 2   # verifier rejects allowed before escalating
# verdicts each stage may return; anything else counts as a failed attempt
VERDICTS = {
    "VERIFY_MAP": {"pass", "reject"},
    # 'findings' = data problem (e.g. a billing gap): report it, do not blame the mapper
    "VERIFY_RESULTS": {"pass", "findings", "reject"},
    "APPROVE_MAPPING": {"approved", "pending"},
    "APPROVE_RELEASE": {"approved", "pending"},
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


ROOT = Path(__file__).resolve().parent.parent


def abspath(p):
    """Resolve a stored path. Stored paths are relative to the repo root, so runs carry no machine paths."""
    p = Path(p)
    return p if p.is_absolute() else ROOT / p


def rel(p):
    """Path as stored in state and approvals: relative to the repo root when inside it (outside it, absolute)."""
    p = Path(p).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


def hash_file(path):
    return hashlib.sha256(abspath(path).read_bytes()).hexdigest()


class Run:
    def __init__(self, run_dir, state):
        self.dir, self.s = Path(run_dir), state

    @classmethod
    def start(cls, run_dir, input_paths):
        run_dir = Path(run_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        state = {
            "run_id": run_dir.name, "stage": "PROFILE", "status": "running",
            "inputs": {rel(p): hash_file(p) for p in input_paths},
            "attempts": {}, "rejects": 0, "feedback": None, "history": [],
        }
        run = cls(run_dir, state)
        run.log("run started")
        return run

    @classmethod
    def load(cls, run_dir):
        return cls(run_dir, json.loads((Path(run_dir) / "state.json").read_text()))

    @property
    def data_path(self):
        return abspath(self.s["data_dir"])

    def save(self):
        tmp = self.dir / "state.json.tmp"      # write then rename: a page reading the state never sees half a file
        tmp.write_text(json.dumps(self.s, indent=2))
        os.replace(tmp, self.dir / "state.json")

    def log(self, event, **detail):
        self.s["history"].append({"at": now(), "stage": self.s["stage"], "event": event, **detail})
        self.save()

    def escalate(self, reason):
        self.s["status"] = "escalated"
        self.log("escalated to human", reason=reason)

    def _inputs_unchanged(self):
        bad = [p for p, h in self.s["inputs"].items() if hash_file(p) != h]
        if bad:
            self.escalate(f"input changed after run start: {bad}")
        return not bad

    def step(self, steps):
        """Run the current stage once. steps maps stage name -> fn(run) -> dict."""
        stage = self.s["stage"]
        if self.s["status"] != "running" or stage == "DONE":
            return
        if not self._inputs_unchanged():
            return
        fn = steps.get(stage)
        if fn is None:
            return self.escalate(f"no implementation registered for {stage}")
        try:
            result = fn(self)
            if not isinstance(result, dict):
                raise ValueError("step must return a dict")
            allowed = VERDICTS.get(stage)
            if allowed and result.get("verdict") not in allowed:
                raise ValueError(f"verdict {result.get('verdict')!r} not in {sorted(allowed)}")
        except Exception as e:  # any failure is an attempt, never a crash
            n = self.s["attempts"][stage] = self.s["attempts"].get(stage, 0) + 1
            self.log("step failed", attempt=n, error=f"{type(e).__name__}: {e}")
            if n > MAX_RETRIES:
                self.escalate(f"{stage} failed {n} times: {e}")
            return
        self._advance(stage, result)

    def _advance(self, stage, result):
        verdict = result.get("verdict")
        self.log("step ok", verdict=verdict)
        if verdict == "pending":  # human gate not signed yet
            self.s["status"] = "waiting_human"
            return self.log("waiting for human", gate=stage)
        if verdict == "reject":
            self.s["rejects"] += 1
            if self.s["rejects"] > MAX_REJECTS:
                return self.escalate(f"{self.s['rejects']} rejects; last: {result.get('rationale')}")
            self.s.update(stage="MAP", feedback=result.get("rationale"))
            return self.log("rejected, back to MAP", rationale=result.get("rationale"))
        self.s["attempts"][stage] = 0
        self.s["stage"] = STAGES[STAGES.index(stage) + 1]
        if self.s["stage"] == "DONE":
            self.s["status"] = "done"
        self.save()

    def resume(self):
        """Human has acted on a gate: put the run back to running."""
        if self.s["status"] in ("waiting_human", "escalated"):
            self.s["status"] = "running"
            self.s["attempts"][self.s["stage"]] = 0
            self.log("resumed by human")

    def run(self, steps):
        while self.s["status"] == "running" and self.s["stage"] != "DONE":
            self.step(steps)
        return self.s["status"]
