from __future__ import annotations

import copy
import json
from collections import Counter
from pathlib import Path

import pytest

from endurance_agent_lab.experiment import protocol as protocols
from endurance_agent_lab.experiment import runner, transport
from endurance_agent_lab.io import dump_data, load_data

FIXTURE = Path("experiments/paired-audit-fixture-v1.yaml")
LIVE = Path("experiments/paired-audit-v1.yaml")


def test_synthetic_replay_and_identity(tmp_path, monkeypatch):
    protocol = protocols.resolve(FIXTURE)
    root = runner.start(protocol, tmp_path)
    _, rows = runner.rebuild(root)
    assert Counter(r["status"] for r in rows) == {
        "succeeded": 32,
        "api_error": 1,
        "refusal": 1,
        "truncated": 1,
        "schema_invalid": 1,
    }
    assert sum(len(r["attempts"]) for r in rows) == 38
    assert all(r["grade"] for r in rows if r["repeat_index"] == 1)
    scores = {
        (r["case_id"], r["condition"]): r["grade"]["score"] for r in rows if r["repeat_index"] == 1
    }
    assert scores["END-001", "skill_tools"] > scores["END-001", "direct"]
    assert scores["END-006", "skill_tools"] < scores["END-006", "direct"]
    assert scores["END-011", "skill_tools"] == scores["END-011", "direct"]

    assert all(a["request_id"] for r in rows for a in r["attempts"] if a["status"] == "succeeded")
    failed = next(r for r in rows if r["status"] == "api_error")
    assert len(failed["attempts"]) == 2
    assert all(a["usage"] is None for a in failed["attempts"])

    relocated = root.rename(tmp_path / "renamed")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        runner, "fixture_response", lambda *args: pytest.fail("terminal unit re-run")
    )
    runner.resume(relocated)
    assert rows == runner.rebuild(relocated)[1]

    first, other = rows[:2]
    dest = runner.unit_path(relocated, first)
    original = dest.read_bytes()
    dest.write_bytes(runner.unit_path(relocated, other).read_bytes())
    with pytest.raises(ValueError, match=r"(condition|repeat_index|case_id) mismatch"):
        runner.rebuild(relocated)
    dest.write_bytes(original)
    corrupt = load_data(dest)
    corrupt["input_hash"] = "modified"
    dump_data(corrupt, dest)
    with pytest.raises(ValueError, match="input_hash mismatch"):
        runner.resume(relocated)
    dest.write_text("{")
    with pytest.raises(ValueError, match=r"\.json: cannot read artifact"):
        runner.rebuild(relocated)


def test_reject_incompatible_protocol_and_code(tmp_path, monkeypatch):
    protocol = protocols.resolve(FIXTURE, pilot=True)
    root = runner.initialize(protocol, tmp_path)
    changed = copy.deepcopy(protocol)
    changed["model"] = "changed-model"
    dump_data(changed, root / "protocol.json")
    with pytest.raises(ValueError, match="protocol hash"):
        runner.resume(root)
    dump_data(protocol, root / "protocol.json")
    monkeypatch.setattr(
        protocols,
        "_logic_hashes",
        lambda: {**protocol["implementation"], "graders/deterministic.py": "changed"},
    )
    with pytest.raises(ValueError, match=r"Incompatible implementation graders/deterministic.py"):
        runner.rebuild(root)


def test_resume_interruptions_do_not_reset_attempt_budget(tmp_path, monkeypatch):
    protocol = protocols.resolve(FIXTURE, pilot=True)
    root = runner.initialize(protocol, tmp_path)
    original = runner.fixture_response
    first_id = protocol["order"][0]
    second_id = protocol["order"][1]

    def interrupt(*args):
        if args[:3] == (second_id["case_id"], second_id["condition"], second_id["repeat_index"]):
            raise KeyboardInterrupt()
        return original(*args)

    monkeypatch.setattr(runner, "fixture_response", interrupt)
    with runner.locked(root), pytest.raises(ValueError, match="locked by another coordinator"):
        runner.resume(root)
    for _ in range(2):
        with pytest.raises(KeyboardInterrupt):
            runner.resume(root)
    monkeypatch.setattr(runner, "fixture_response", original)
    runner.resume(root)
    _, rows = runner.rebuild(root)
    assert rows[0]["case_id"] == first_id["case_id"]
    assert rows[0]["status"] == "succeeded" and len(rows[0]["attempts"]) == 1
    assert rows[1]["status"] == "api_error"
    assert [a["status"] for a in rows[1]["attempts"]] == ["running", "running"]
    assert all(a["usage"] is None for a in rows[1]["attempts"])
    assert rows[2]["attempts"][0]["actual_order"] == 4


def test_reparse_durable_raw_after_crash(tmp_path, monkeypatch):
    p = protocols.resolve(FIXTURE, pilot=True)
    root = runner.initialize(p, tmp_path)
    original = runner._parsed_fields

    def broken(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "_parsed_fields", broken)
    with pytest.raises(KeyboardInterrupt):
        runner.resume(root)
    path = runner.unit_path(root, p["order"][0])
    partial = load_data(path)
    assert partial["status"] == "running" and partial["attempts"][0]["raw_response"]
    monkeypatch.setattr(runner, "_parsed_fields", original)
    assert runner.rebuild(root)[1][0]["status"] == "succeeded"
    runner.resume(root)
    row = load_data(path)
    assert len(row["attempts"]) == 1 and row["grade"] and row["output_hash"]
    row["attempts"][0]["raw_response"]["id"] = "different"
    runner._save(row, path)
    with pytest.raises(ValueError, match="raw response hash mismatch"):
        runner.rebuild(root)


def test_actual_sdk_wire_is_frozen_and_never_sees_grading_or_history(tmp_path, monkeypatch):
    """Introduce canaries on the evaluation side, retain public case guards in production."""
    import httpx
    import openai

    required = "VISIBLE_USER_FACT_CANARY"
    prior = "PRIOR_ANSWER_CANARY"
    secrets = ["TITLE_CANARY", "EXPERT_CANARY", "RUBRIC_CANARY", "RULES_ANSWER_CANARY", prior]
    load_benchmark = protocols.load_benchmark

    def marked_benchmark(*args, **kwargs):
        benchmark = load_benchmark(*args, **kwargs)
        for case in benchmark.cases:
            case.title = secrets[0]
            case.rubric.expert_notes = secrets[1]
            next(iter(case.rubric.dimensions.values())).notes = secrets[2]
            case.tags = [secrets[3]]
            case.context.as_of_date = None
            case.context.user_request = required
        return benchmark

    monkeypatch.setattr(protocols, "load_benchmark", marked_benchmark)
    monkeypatch.setattr(protocols, "verify_public_cases", lambda p: None)
    p = protocols.resolve(LIVE, pilot=True)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-secret")
    real_client = openai.OpenAI
    captured = []

    def receive(http):
        i = len(captured)
        item = p["order"][i]
        body = json.loads(http.content)
        captured.append(body)
        assert body == p["requests"][item["case_id"]][item["condition"]]
        assert all(s not in http.content.decode() for s in secrets)
        assert required in http.content.decode()
        payload = json.loads(body["input"][1]["content"])
        assert payload["effective_reference_date"] == p["fallback_date"]
        assert ("derived_metrics" in payload) == (item["condition"] == "skill_tools")
        assert "previous_response_id" not in body
        raw, _ = transport.fixture_response(item["case_id"], item["condition"], 1, 1)
        content = json.loads(raw["output"][0]["content"][0]["text"])
        content["case_id"] = "END-099" if i == 0 else None
        content["overall_assessment"]["summary"] = prior
        raw["output"][0]["content"][0]["text"] = json.dumps(content)
        raw.update(model="actual-snapshot", usage={"input_tokens": 25, "output_tokens": 20})
        return httpx.Response(200, json=raw, headers={"x-request-id": f"http-{i}"})

    def make_client(**kwargs):
        assert kwargs["max_retries"] == 0 and kwargs["timeout"] == p["timeout_seconds"]
        return real_client(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(receive))
        )

    monkeypatch.setattr(openai, "OpenAI", make_client)
    root = runner.start(p, tmp_path)
    _, records = runner.rebuild(root)
    assert len(captured) == 12
    assert records[0]["status"] == "schema_invalid" and "END-099" in records[0]["error"]
    assert records[1]["audit"]["case_id"] == records[1]["case_id"]
    received = records[1]["attempts"][0]
    assert (
        json.loads(received["raw_response"]["output"][0]["content"][0]["text"])["case_id"] is None
    )
    assert received["response_model"] == "actual-snapshot" and received["request_id"] == "http-1"
    assert received["usage"]["input_tokens"] == 25
    assert all("test-only-secret" not in f.read_text() for f in root.rglob("*.json"))


@pytest.mark.parametrize("status,eligible", [(429, True), (400, False), (401, False), (503, False)])
def test_http_errors_have_bounded_retry_and_no_credentials(monkeypatch, status, eligible):
    import httpx
    import openai

    real = openai.OpenAI
    key = "sk-error-credential"

    def handler(request):
        return httpx.Response(
            status,
            json={"error": {"message": f"Bad setting for {key}", "code": "bad_setting"}},
            headers={"x-request-id": "http-error"},
        )

    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **kw: real(**kw, http_client=httpx.Client(transport=httpx.MockTransport(handler))),
    )
    send = transport.openai_sender({"base_url": "https://example.test/v1", "timeout_seconds": 2})
    with pytest.raises(transport.CallError) as caught:
        send({"model": "test", "input": "test"})
    assert key not in str(caught.value) and "Bad setting" in str(caught.value)
    assert caught.value.retryable is eligible and caught.value.request_id == "http-error"

    assert caught.value.http_status == status
    assert (
        json.loads(caught.value.response_body)["error"]["message"] == "Bad setting for [redacted]"
    )


@pytest.mark.parametrize(
    "raw,status",
    [
        ("invalid", "schema_invalid"),
        ({"status": "incomplete", "incomplete_details": "invalid"}, "truncated"),
        ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}}, "refusal"),
        ({"status": "failed", "error": "provider detail"}, "api_error"),
        ({"status": "queued"}, "schema_invalid"),
        ({"status": "completed", "output": 7}, "schema_invalid"),
        ({"status": "completed", "output": [{"type": "message", "content": 7}]}, "schema_invalid"),
    ],
)
def test_malformed_or_noncompleted_responses_get_terminal_status(raw, status):
    assert runner._parse(raw, "END-001")[0] == status


def test_connection_error_has_unknown_usage(monkeypatch):
    import httpx
    import openai

    real = openai.OpenAI

    def handler(request):
        raise httpx.ConnectTimeout("test timeout", request=request)

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **kw: real(**kw, http_client=httpx.Client(transport=httpx.MockTransport(handler))),
    )
    send = transport.openai_sender({"base_url": "https://example.test/v1", "timeout_seconds": 2})
    with pytest.raises(transport.CallError, match="usage unknown") as caught:
        send({"model": "test", "input": "test"})
    assert caught.value.retryable and caught.value.request_id is None


def test_grade_is_legacy_and_validated_independently_on_replay(tmp_path):
    from endurance_agent_lab.analytics.derived import DerivedMetrics
    from endurance_agent_lab.graders.deterministic import grade_case
    from endurance_agent_lab.models.audit import AuditOutput
    from endurance_agent_lab.models.benchmark import BenchmarkCase

    p = protocols.resolve(FIXTURE, pilot=True)
    root = runner.start(p, tmp_path)
    _, rows = runner.rebuild(root)
    row = next(r for r in rows if (r["case_id"], r["condition"]) == ("END-026", "skill_tools"))
    case = BenchmarkCase.model_validate(p["cases"][row["case_id"]])
    metrics = DerivedMetrics.model_validate(p["derived"][row["case_id"]])
    expected = grade_case(case, AuditOutput.model_validate(row["audit"]), metrics)
    assert row["grade"] == expected.model_dump(mode="json")
    assert expected.hard_fail and any(c["stance"] == "rejects" for c in row["audit"]["claims"])
    path = runner.unit_path(root, row)
    row["grade"]["score"] += 1
    runner._save(row, path)
    with pytest.raises(ValueError, match="offline grade differs"):
        runner.rebuild(root)
    row["grade"]["score"] -= 1
    row["output_hash"] = "wrong answer hash"
    runner._save(row, path)
    with pytest.raises(ValueError, match="offline output_hash differs"):
        runner.resume(root)
    row["repeat_index"] = 7
    runner._save(row, path)
    with pytest.raises(ValueError, match="repeat_index mismatch"):
        runner.rebuild(root)


def test_overflowing_number_in_model_output_is_a_terminal_invalid_response(tmp_path, monkeypatch):
    p = protocols.resolve(FIXTURE, pilot=True)
    root = runner.initialize(p, tmp_path)
    fixture = runner.fixture_response

    def overflow(case, arm, repeat, attempt):
        raw, req_id = fixture(case, arm, repeat, attempt)
        part = next(transport.output_parts(raw))
        part["text"] = part["text"].replace(
            '"target_pace_seconds_per_km": null', '"target_pace_seconds_per_km": 1e1000'
        )
        return raw, req_id

    monkeypatch.setattr(runner, "fixture_response", overflow)
    runner.resume(root)
    records = runner.rebuild(root)[1]
    assert all(r["status"] == "schema_invalid" and len(r["attempts"]) == 1 for r in records)
    assert all("finite" in r["error"] for r in records)


def test_malformed_raw_http_body_survives_transport(monkeypatch):
    import httpx
    import openai

    real = openai.OpenAI
    body = b'{"status":"completed","output":[],"usage":{"input_tokens":1e1000}}'
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body))
    )
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: real(**kw, http_client=client))
    send = transport.openai_sender({"base_url": "https://example.test/v1", "timeout_seconds": 2})
    received, _ = send({"model": "test", "input": "test"})
    assert received == body.decode()
    assert runner._parse(received, "END-001")[0] == "schema_invalid"


def test_schema_invalid_receipt_is_independent_of_validator_error_order(monkeypatch):
    from pydantic import ValidationError

    raw, _ = transport.fixture_response("END-016", "skill_tools", 2, 1)
    saved = runner._parse(raw, "END-016")
    assert saved[0] == "schema_invalid"
    findings = [
        {"type": "extra_forbidden", "loc": ("fixture",), "input": "invalid"},
        {"type": "missing", "loc": ("data_quality",), "input": {}},
    ]
    for errors in (findings, list(reversed(findings))):

        def changed_validator(text, detected=errors):
            raise ValidationError.from_exception_data("AuditOutput", detected)

        monkeypatch.setattr(runner.AuditOutput, "model_validate_json", changed_validator)
        assert runner._parse(raw, "END-016") == saved
