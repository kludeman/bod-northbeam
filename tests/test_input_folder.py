import shutil
import subprocess
from pathlib import Path

import pytest

from src import data

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def test_missing_inputs_names_every_absent_file(tmp_path):
    assert data.missing_inputs(tmp_path) == ["gl_export.csv", "billing_invoices.csv", "crm_opportunities.csv", "target_kpis.md"]
    shutil.copy(DATA / "gl_export.csv", tmp_path)
    assert "gl_export.csv" not in data.missing_inputs(tmp_path)
    for f in data.REQUIRED_INPUTS:
        shutil.copy(DATA / f, tmp_path)
    assert data.missing_inputs(tmp_path) == []


def test_propose_on_an_empty_input_folder_stops_with_a_clear_message_and_creates_no_run(tmp_path):
    out = tmp_path / "runs"
    r = subprocess.run([str(ROOT / ".venv/bin/python"), "-I", str(ROOT / "run.py"), "propose", "--input", str(tmp_path / "empty"), "--out", str(out)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "Missing from" in r.stderr and "cp data/*.csv data/target_kpis.md input/" in r.stderr and "gl_export.csv" in r.stderr
    assert not out.exists()


def test_the_repo_input_folder_holds_only_its_readme_in_git():
    ignored = subprocess.run(["git", "check-ignore", "input/gl_export.csv", "input/target_kpis.md"], cwd=ROOT, capture_output=True, text=True)
    assert ignored.stdout.split() == ["input/gl_export.csv", "input/target_kpis.md"]
    assert subprocess.run(["git", "check-ignore", "input/README.md"], cwd=ROOT, capture_output=True).returncode == 1     # tracked
    assert (ROOT / "input" / "README.md").exists()
