import json
import os
import subprocess
import sys
from zipfile import ZipFile

import pytest
from typer.testing import CliRunner

from endurance_agent_lab.cli import app
from endurance_agent_lab.experiment.comparison import ARMS, compare
from endurance_agent_lab.io import load_data
from endurance_agent_lab.utils.hashing import sha256_file

cli = CliRunner()


def invoke(*args):
    result = cli.invoke(app, ["experiment", *map(str, args)])
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def check_manifest(root):
    for line in (root / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        assert sha256_file(root / name) == digest


def test_unequal_repeats_case_weighting():
    protocol = {
        "case_ids": ["x", "y"],
        "repeats": 3,
        "cases": {"x": {"category": "a"}, "y": {"category": "a"}},
    }
    rows = []
    for c in protocol["case_ids"]:
        for i in range(1, 4):
            for arm in ARMS:
                score = 0 if arm == "direct" else 12 if c == "x" else 3 if i == 1 else None
                rows.append(
                    dict(
                        case_id=c,
                        condition=arm,
                        repeat_index=i,
                        status="succeeded" if score is not None else "refusal",
                        grade={"score": score, "hard_fail": False} if score is not None else None,
                        attempts=[{"usage": {"input_tokens": 0}}],
                        input_hash="h",
                        output_hash=None,
                    )
                )
    r = compare(protocol, rows)
    assert r["overall"]["delta"] == 7.5
    assert r["coverage"]["skill_tools"]["graded_output_mean"] == 9.75
    assert r["coverage"]["skill_tools"]["usage"]["input_tokens"]["known_sum"] == 0
    assert r["overall"]["fully_paired_cases"] == 1
    assert r["missing_pairs"] == r["one_sided_pairs"] == 2
    assert r["preliminary"] and r["by_category"]["a"]["paired_cases"] == 2


def test_cli_fixture_review_and_portable_package(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    invoke("run", "--config", "experiments/paired-audit-fixture-v1.yaml", "--runs-dir", runs)
    (root,) = runs.iterdir()
    before = load_data(root / "report.json")
    assert before["data_source"] == "synthetic fixture"
    assert before["overall"]["complete_pairs"] == 14
    assert before["representative_cases"]["largest_increase"] == "END-001"
    assert before["human_review"]["reviewed_pairs"] == 0
    assert len(load_data(root / "paired-table.json")) == 18
    assert all((root / "cases" / (c["case_id"] + ".html")).is_file() for c in before["by_case"])
    invoke("run", "--resume", root)
    assert before == load_data(root / "report.json")
    invoke("review-export", root, "--extra", "END-006:2")
    invoke("review-import", root, "--file", root / "review/response-template.json")
    invoke("review-import", root, "--file", root / "review-fixture-example.json")
    expected = load_data(root / "report.json")
    assert expected["human_review"]["reviewed_pairs"] == 0
    assert expected["human_review"]["synthetic_records"] == 1
    check_manifest(root)
    # Stray files placed beside artifacts belong to the operator.
    (root / "private-review-notes.txt").write_text("local only")
    output = tmp_path / "paired.zip"
    invoke("export", root, "--output", output)
    detached = tmp_path / "different-name"
    with ZipFile(output) as archive:
        assert all(
            not n.startswith(("private", "runs/", ".git", ".env")) for n in archive.namelist()
        )
        archive.extractall(detached)
    check_manifest(detached)
    assert json.loads((detached / "report.json").read_bytes()) == expected
    saved = {
        n: sha256_file(detached / n) for n in ("report.json", "paired-table.json", "SHA256SUMS")
    }
    monkeypatch.chdir(detached)
    env = {**os.environ, "PYTHONPATH": "runtime", "PYTHONDONTWRITEBYTECODE": "1"}
    subprocess.run(
        [sys.executable, "-m", "endurance_agent_lab", "experiment", "report", "."],
        check=True,
        env=env,
        capture_output=True,
    )
    assert saved == {n: sha256_file(detached / n) for n in saved}
    preview = json.loads(invoke("run", "--from-snapshot", detached, "--dry-run"))
    assert preview["planned_units"] == 36 and preview["maximum_visible_attempts"] == 72


def test_formal_preparation_requires_no_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    formal = json.loads(invoke("validate", "--config", "experiments/paired-audit-v1.yaml"))
    assert (formal["planned_units"], formal["maximum_visible_attempts"]) == (180, 360)
    pilot = json.loads(invoke("run", "--pilot", "--dry-run"))
    assert pilot["phase"] == "pilot" and pilot["planned_units"] == 12
    invoke("run", "--prepare-only", "--runs-dir", tmp_path)
    (root,) = tmp_path.iterdir()
    data = load_data(root / "report.json")
    assert data["coverage"]["direct"]["planned"] == 90
    assert data["coverage"]["skill_tools"]["status_counts"]["pending"] == 90
    assert data["human_review"]["planned_pairs"] == 30
    assert data["overall"]["delta"] is None
    assert data["human_review"]["reviewed_pairs"] == data["overall"]["complete_pairs"] == 0
    assert data["representative_cases"] == dict.fromkeys(data["representative_cases"])


@pytest.mark.parametrize(
    "opts",
    [
        ["run", "--resume", ".", "--dry-run"],
        ["run", "--from-snapshot", ".", "--pilot"],
        ["review-export", ".", "--extra", "bad"],
    ],
)
def test_cli_conflicting_flags(opts):
    assert cli.invoke(app, ["experiment", *opts]).exit_code == 2
