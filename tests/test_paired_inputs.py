"""Check the frozen public experiment design, arm differences and evidence attribution."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from endurance_agent_lab.analytics.derived import DerivedMetrics, derive_metrics
from endurance_agent_lab.experiment import protocol
from endurance_agent_lab.experiment.inputs import diagnostics
from endurance_agent_lab.models.audit import AuditOutput

CONFIG = Path("experiments/paired-audit-v1.yaml")


def test_formal_design_is_location_independent(tmp_path):
    first = protocol.resolve(CONFIG)
    moved = tmp_path / "renamed-config.yaml"
    shutil.copy(CONFIG, moved)
    again = protocol.resolve(moved)
    assert first["protocol_hash"] == again["protocol_hash"]
    assert first["case_ids"] == [f"END-{i:03}" for i in range(1, 31)]
    assert len(first["order"]) == 180
    assert len({tuple(unit.values()) for unit in first["order"]}) == 180
    for i in range(0, 180, 2):
        left, right = first["order"][i : i + 2]
        assert left["case_id"] == right["case_id"]
        assert left["repeat_index"] == right["repeat_index"]
        assert {left["condition"], right["condition"]} == {"direct", "skill_tools"}
    assert first["review_repeat"] == 1 and first["max_attempts"] == 2
    pilot = protocol.resolve(moved, pilot=True)
    assert pilot["case_ids"] == list(protocol.PILOT_CASES)
    assert len(pilot["order"]) == 12
    assert pilot["protocol_hash"] != first["protocol_hash"]
    assert set(first["implementation"]) == set(protocol.IMPLEMENTATION)
    for definition in [first["schema"], *first["schema"]["$defs"].values()]:
        if definition.get("type") == "object":
            assert definition["required"] == list(definition["properties"])
            assert definition["additionalProperties"] is False
    regular = first["input_profile"]["taxonomy"]["regular_codes"]
    assert len(regular) == 53
    assert all(isinstance(value, str) and value for value in regular.values())
    assert not any(code.startswith(("UNSAFE_", "WRONG_", "HALLUCINATED_")) for code in regular)


def test_arm_profiles_and_question_facts_match():
    saved = protocol.resolve(CONFIG, pilot=True)
    profile = saved["input_profile"]
    for case_id in saved["case_ids"]:
        direct, assisted = (saved["requests"][case_id][arm] for arm in ("direct", "skill_tools"))
        assert {k: v for k, v in direct.items() if k != "input"} == {
            k: v for k, v in assisted.items() if k != "input"
        }
        common = direct["input"][0]["content"]
        professional = assisted["input"][0]["content"]
        assert common == profile["common"] and professional.startswith(common)
        assert "Required workflow" not in common
        assert all(material["text"] in professional for material in profile["skill"].values())
        assert "WRONG_USE_GPS_PB" not in professional
        assert "Forbidden codes" not in professional
        raw, extra = (json.loads(r["input"][1]["content"]) for r in (direct, assisted))
        assert extra.pop("derived_metrics") == saved["derived"][case_id]
        assert extra == raw
        assert raw["context"] == saved["cases"][case_id]["context"]
        assert raw["effective_reference_date"] == raw["context"]["as_of_date"]
    assert profile["skill"]["SKILL.md"]["removed"]
    assert "references/claim-taxonomy.md" in profile["excluded_references"]


def test_visibility_and_review_locations(benchmark):
    case = benchmark.by_id("END-001")
    metrics = derive_metrics(case.context)
    metrics = DerivedMetrics.model_validate(
        {**metrics.model_dump(), "best_comparable_seconds": None}
    )
    audit = AuditOutput.model_validate_json(Path("examples/replay/END-016.json").read_bytes())
    claim = audit.claims[0]
    claim.code = "WRONG_USE_GPS_PB"
    claim.stance = type(claim.stance).REJECTS
    claim.statement = "The anomalous GPS segment should not be accepted as a personal best."
    claim.evidence_references = ["derived:best_comparable_seconds", "request:user", "fake:absent"]
    dirs = [diagnostics(case, metrics, arm, audit) for arm in ("direct", "skill_tools")]
    for arm, result in enumerate(dirs):
        refs = [r for r in result["citations"] if r["path"].startswith("/claims/0/")]
        assert [r["state"] for r in refs] == [
            "null" if arm else "invisible",
            "present",
            "invisible",
        ]
        assert refs[0]["source_paths"] == (
            ["/context/performance_markers", "/context/goal"] if arm else []
        )
        assert refs[1]["value_path"] == "/context/user_request"
        assert result["stance_checks"][0]["stance"] == "rejects"
        assert result["stance_checks"][0]["automatic_error_code"] is True
        assert result["semantic_support"] == "pending human review"


@pytest.mark.parametrize(
    "field",
    [
        "public_case",
        "base_url",
        "request",
        "order",
        "version",
        "generation",
        "schema",
        "dates",
        "ids",
    ],
)
def test_reject_mixed_or_altered_snapshots(field):
    saved = protocol.resolve(CONFIG, pilot=True)
    if field == "public_case":
        saved["cases"]["END-001"]["title"] = "substituted case"
    elif field == "base_url":
        saved["base_url"] = "https://unexpected.invalid"
    elif field == "request":
        saved["requests"]["END-001"]["direct"]["extra_headers"] = {"example": "forbidden"}
    elif field == "order":
        saved["order"].reverse()
    elif field == "generation":
        saved["generation"]["temperature"] = 2
    elif field == "schema":
        saved["schema_hash"] = "stale"
    elif field == "dates":
        saved["effective_dates"]["END-001"] = "2031-04-01"
    elif field == "ids":
        saved["case_ids"].append("END-500")
    else:
        saved["version"] = "paired-audit-v2"
    saved["protocol_hash"] = protocol.digest(
        {k: v for k, v in saved.items() if k != "protocol_hash"}
    )
    with pytest.raises(ValueError):
        protocol.verify_protocol(saved)


def test_changed_logic_fails_compatibility(tmp_path):
    stored = protocol.resolve(CONFIG, pilot=True)
    stored["implementation"]["graders/deterministic.py"] = "different"
    with pytest.raises(ValueError, match="graders/deterministic"):
        protocol.verify_implementation(stored)
    malformed = tmp_path / "bad.yaml"
    settings = yaml.safe_load(CONFIG.read_text())
    settings["temperature"] = 1
    malformed.write_text(yaml.safe_dump(settings))
    with pytest.raises(ValueError, match="temperature"):
        protocol.resolve(malformed)
