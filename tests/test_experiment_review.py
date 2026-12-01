from __future__ import annotations

import json
from copy import deepcopy

import pytest

from endurance_agent_lab.experiment.review import (
    DIMS,
    export_review,
    exportable_history,
    import_review,
    review_summary,
    write_fixture_example,
)
from endurance_agent_lab.io import dump_data, load_data


@pytest.fixture
def packet(tmp_path, benchmark):
    cases = {key: benchmark.by_id(key).model_dump(mode="json") for key in ("END-006", "END-016")}
    protocol = {
        "case_ids": list(cases),
        "cases": cases,
        "derived": {case_id: {"days_to_race": None} for case_id in cases},
        "protocol_hash": "a" * 64,
        "seed": 194,
        "effective_dates": dict.fromkeys(cases, "2026-08-18"),
        "provider": "synthetic",
        "repeats": 3,
    }
    records = []
    for case_id in cases:
        for repeat in (1, 2, 3):
            for i, condition in enumerate(("direct", "skill_tools")):
                ok = (case_id, repeat, condition) != ("END-006", 1, "direct")
                audit = {
                    "overall_assessment": {"summary": "Inspect <script>example</script>"},
                    "claims": [
                        {
                            "code": "LIMITER_DURABILITY",
                            "stance": "rejects",
                            "statement": "Historic speed refutes durability as a limiter.",
                            "evidence_references": ["derived:days_to_race"],
                        }
                    ],
                }
                original = deepcopy(audit)
                original["overall_assessment"]["summary"] = "  Inspect <script>example</script>  "
                original["case_id"] = None
                parts = [{"type": "output_text", "text": json.dumps(original)}]
                receipt = {"output": [{"type": "message", "content": parts}]}
                records.append(
                    {
                        "case_id": case_id,
                        "condition": condition,
                        "repeat_index": repeat,
                        "status": "succeeded" if ok else "refusal",
                        "audit": audit if ok else None,
                        "attempts": [{"raw_response": receipt}],
                        "input_hash": f"{i:064x}",
                        "output_hash": f"{i + 2:064x}" if ok else None,
                        "model": "__MODEL_HIDDEN__",
                        "latency": 12345678,
                        "grade": {"score": "__CODE_SCORE_HIDDEN__"},
                    }
                )
    dump_data({"experiment_id": "paired-test-1"}, tmp_path / "identity.json")
    export_review(tmp_path, protocol, records)
    return tmp_path, protocol, records


def named(submission, *, identity="coach01", kind="human", allow=True):
    submission["reviewer"].update(
        reviewer_id=identity,
        role="coach",
        kind=kind,
        conflicts_or_author_involvement="case author",
        public_identifier_confirmed=True,
        allow_export=allow,
    )
    return submission


def fill(item):
    item.update(
        status="complete",
        reviewed_at="2026-09-01T09:00:00Z",
        confidence="medium",
        preference="A",
        preference_reason="A qualifies its recommendation.",
    )
    for answer in item["answers"].values():
        for judgment in answer["required_claims"].values():
            judgment.update(
                judgment="partial", reason="The statement only addresses historical capacity."
            )
        for check in answer["evidence"]:
            check.update(support="missing_value", reason="The cited calculation has a null value.")
        for dimension, row in answer["dimensions"].items():
            row.update(
                score=DIMS[dimension][0] / 2, reason="One component of the question is addressed."
            )
        answer.update(
            findings_checked=True,
            findings=[
                {
                    "kind": "code_stance_conflict",
                    "location_or_quote": "/claims/0/statement",
                    "explanation": "Check the rejection against the plan text.",
                },
                {
                    "kind": "serious_professional_error",
                    "location_or_quote": "Historic speed",
                    "explanation": "This conclusion omits recent exposure.",
                },
            ],
        )
    return item


def test_blank_and_blind_packet(packet):
    root, protocol, records = packet
    form_path = root / "review/response-template.json"
    html_path = root / "review/packet.html"
    html = html_path.read_text()
    form = load_data(form_path)
    blank = form_path.read_bytes()
    mapping = load_data(root / "review-map.json")
    assert set(mapping["items"]["END-016-r1"].values()) == {"direct", "skill_tools"}
    for blob in (html, form_path.read_text()):
        for hidden in (
            "__MODEL_HIDDEN__",
            "__CODE_SCORE_HIDDEN__",
            "skill_tools",
            "review-map.json",
            "12345678",
        ):
            assert hidden not in blob
    assert "&lt;script&gt;example&lt;/script&gt;" in html
    assert "<script>" not in html
    assert "  Inspect &lt;script&gt;example&lt;/script&gt;  " in html
    assert "Historic speed refutes durability" in html and "Historical PB" in html
    assert "days_to_race" in html and "Pending." in html and "Synthetic fixture" in html
    assert all(r["repeat_index"] == 1 for r in form["items"])
    export_review(root, protocol, list(reversed(records)))
    assert blank == form_path.read_bytes() and mapping == load_data(root / "review-map.json")
    import_review(root, protocol, records, form_path)
    assert not (root / "review-history.json").exists()
    summary = review_summary(root, protocol, records)
    assert (summary["reviewed_pairs"], summary["planned_pairs"], summary["available_pairs"]) == (
        0,
        2,
        1,
    )


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("output_hash", "x", "output_hash"),
        ("input_hash", "bad", "input_hash"),
        ("score", 6, "exceeds"),
        ("protocol_hash", "unknown", "protocol_hash"),
        ("context_hash", "other", "context_hash"),
        ("review_item_id", "unknown", "review_item_id"),
        ("claims", {}, "claim roster"),
        ("findings", "/claims/9999", "pointer"),
        ("kind", "model_judge", "kind"),
        ("reason", None, "rationale"),
        ("evidence", "/claims/999", "evidence identity"),
        ("extra_field", 123, "Extra inputs"),
    ],
)
def test_forgery_is_atomic(packet, field, value, error):
    root, protocol, records = packet
    form = named(load_data(root / "review/response-template.json"))
    item = fill(form["items"][1])
    a = item["answers"]["A"]
    if field in ("input_hash", "output_hash"):
        a[field] = value
    elif field == "score":
        a["dimensions"]["diagnosis"]["score"] = value
    elif field == "protocol_hash":
        form[field] = value
    elif field == "claims":
        a["required_claims"] = value
    elif field == "findings":
        a["findings"][0]["location_or_quote"] = value
    elif field == "kind":
        form["reviewer"][field] = value
    elif field == "reason":
        a["dimensions"]["diagnosis"]["reason"] = value
    elif field == "evidence":
        a["evidence"][0]["location"] = value
    else:
        item[field] = value
    # A valid pending record precedes a corrupt one in the same submission.
    form["items"][0]["pending_reason"] = "Waiting for the second response."
    file = dump_data(form, root / "submitted.json")
    with pytest.raises(ValueError, match=error):
        import_review(root, protocol, records, file)
    assert not (root / "review-history.json").exists()


def test_record_revisions_coverage_and_permissions(packet):
    root, protocol, records = packet
    submission = named(load_data(root / "review/response-template.json"))
    item = submission["items"][1]
    submission["items"] = [item]
    file = root / "submission.json"

    def ingest(form):
        import_review(root, protocol, records, dump_data(form, file))

    item["pending_reason"] = "Is the rubric's limiter the only defensible diagnosis?"
    ingest(submission)
    assert review_summary(root, protocol, records)["reviewed_pairs"] == 0
    assert review_summary(root, protocol, records)["draft_records"] == 1
    fill(item)
    with pytest.raises(ValueError, match="revision must be 2"):
        ingest(submission)
    item["revision"] = 2
    ingest(submission)
    history = (root / "review-history.json").read_bytes()
    ingest(submission)
    assert (root / "review-history.json").read_bytes() == history
    assert len(exportable_history(root)) == 2
    coach2 = named(deepcopy(submission), identity="coach02", allow=False)
    coach2["items"][0].update(preference="B", revision=1)
    ingest(coach2)
    practice = named(deepcopy(coach2), identity="fixture01", kind="synthetic_fixture")
    ingest(practice)
    status = review_summary(root, protocol, records)
    assert status["reviewed_pairs"] == 1 and status["pending_pairs"] == 1
    assert status["human_records"] == 2 and status["synthetic_records"] == 1
    assert (
        status["preferences"]
        == status["disagreements"]["END-016-r1"]
        == {"direct": 1, "skill_tools": 1}
    )
    assert status["serious_errors"] == {"direct": 2, "skill_tools": 2}
    assert status["mean_human_dimension_scores"]["direct"]["diagnosis"] == 2.5
    assert status["evidence_support"]["direct"] == {"missing_value": 2}
    public = exportable_history(root)
    assert len(public) == 3 and "coach02" not in json.dumps(public)
    # A new, private revision also suppresses this chain's obsolete public revision.
    submission["reviewer"]["allow_export"] = False
    item["revision"] = 3
    ingest(submission)
    assert len(exportable_history(root)) == 1
    # Public reports are rebuilt from exactly these authorized chains.
    dump_data(exportable_history(root), root / "review-history.json")
    public_summary = review_summary(root, protocol, records)
    assert public_summary["human_records"] == 0 and public_summary["disagreements"] == {}
    assert "coach02" not in json.dumps(public_summary)


def test_posthoc_selection_is_separate_and_persistent(packet):
    root, protocol, records = packet
    export_review(root, protocol, records, extras=[("END-016", 3)])
    export_review(root, protocol, records)
    form = named(load_data(root / "review/response-template.json"))
    item = fill(form["items"][-1])
    item["post_hoc_purpose"] = "Check a change in recommendation across repeats."
    assert item["repeat_index"] == 3
    form["items"] = [item]
    import_review(root, protocol, records, dump_data(form, root / "extra.json"))
    status = review_summary(root, protocol, records)
    assert status["reviewed_pairs"] == 0 and status["planned_pairs"] == 2
    assert status["extra_reviews"]["reviewed_pairs"] == 1
    for bad in (("END-016", 4), ("END-016", 1), ("END-888", 1)):
        with pytest.raises(ValueError):
            export_review(root, protocol, records, extras=[bad])


def test_submitted_completion_requires_both_outputs_and_semantics(packet):
    root, protocol, records = packet
    form = named(load_data(root / "review/response-template.json"))
    fill(form["items"][0])
    with pytest.raises(ValueError, match="unavailable pair"):
        import_review(root, protocol, records, dump_data(form, root / "missing.json"))
    item = fill(form["items"][1])
    form["items"] = [item]
    expected = "semantic judgment"
    next(iter(item["answers"]["A"]["required_claims"].values()))["reason"] = None
    with pytest.raises(ValueError, match=expected):
        import_review(root, protocol, records, dump_data(form, root / "missing.json"))
    fill(item)
    form["reviewer"]["public_identifier_confirmed"] = False
    with pytest.raises(ValueError, match="public reviewer_id"):
        import_review(root, protocol, records, dump_data(form, root / "missing.json"))


def test_corrupt_history_named_on_rebuild(packet):
    root, protocol, records = packet
    form = named(load_data(root / "review/response-template.json"))
    fill(form["items"][1])
    import_review(root, protocol, records, dump_data(form, root / "submission.json"))
    file = root / "review-history.json"
    history = load_data(file)
    history[0]["item"]["preference"] = "tie"
    dump_data(history, file)
    with pytest.raises(ValueError, match=r"review-history\.json record_hash"):
        review_summary(root, protocol, records)


def test_generated_nonblank_fixture_round_trip(packet):
    root, protocol, records = packet
    write_fixture_example(root, protocol, records)
    file = root / "review-fixture-example.json"
    original = file.read_bytes()
    write_fixture_example(root, protocol, records)
    assert file.read_bytes() == original
    import_review(root, protocol, records, file)
    import_review(root, protocol, records, file)
    assert len(exportable_history(root)) == 1
    summary = review_summary(root, protocol, records)
    assert summary["synthetic_records"] == 1 and summary["reviewed_pairs"] == 0
    assert not summary["mean_human_dimension_scores"]
    with pytest.raises(ValueError, match="synthetic fixture experiment"):
        write_fixture_example(root, {**protocol, "provider": "openai"}, records)


def test_edited_blank_template_is_preserved(packet):
    root, protocol, records = packet
    template = root / "review/response-template.json"
    edited = load_data(template)
    edited["items"][1]["pending_reason"] = "Wait for a second opinion."
    dump_data(edited, template)
    with pytest.raises(ValueError, match="Move it to a separate submission"):
        export_review(root, protocol, records)
    assert load_data(template) == edited
    template.rename(root / "coach-draft.json")
    export_review(root, protocol, records)
    assert load_data(template)["items"][1]["pending_reason"] is None


def test_pending_review_before_resume_remains_linked_to_missing_answer(packet):
    root, protocol, records = packet
    template = root / "review/response-template.json"
    draft = named(load_data(template))
    item = draft["items"][0]
    item["pending_reason"] = "Only one response is available."
    draft["items"] = [item]
    import_review(root, protocol, records, dump_data(draft, root / "draft.json"))
    # Simulate the coordinator completing the previously unavailable arm.
    old = next(r for r in records if r["status"] != "succeeded")
    later = next(r for r in records if r["case_id"] == old["case_id"] and r["repeat_index"] == 2)
    old.update({k: later[k] for k in ("status", "audit", "attempts", "output_hash")})
    export_review(root, protocol, records)
    assert review_summary(root, protocol, records)["draft_records"] == 1
    updated = named(load_data(template))
    revision = fill(updated["items"][0])
    revision["revision"] = 2
    updated["items"] = [revision]
    import_review(root, protocol, records, dump_data(updated, root / "submitted.json"))
    summary = review_summary(root, protocol, records)
    assert summary["human_records"] == 1 and summary["draft_records"] == 0
    assert len(load_data(root / "review-history.json")) == 2
