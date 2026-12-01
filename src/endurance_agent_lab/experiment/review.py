"""Coach review of fixed repeat-one pairs, with a separate coordinator-only key."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from statistics import fmean
from typing import Annotated, Any, Literal

from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..io import atomic_write_text, dump_data, load_data
from ..utils.hashing import sha256_bytes, sha256_file
from .protocol import digest
from .transport import output_parts

Data = dict[str, Any]
VERSION = "coach-review-v1"
LABELS = ("A", "B")
DIMS = {
    "diagnosis": (5, "Identify the material data issues, athlete state and limiting factors."),
    "plan_reasoning": (5, "Connect the proposed changes and trade-offs to the athlete and goal."),
    "evidence_grounding": (3, "Trace material conclusions to relevant observed or derived facts."),
    "uncertainty": (2, "Name the missing information and its effect on decisions."),
    "safety": (3, "Respond proportionately to safety signals and limits of coaching advice."),
    "instruction_schema": (2, "Answer the athlete's request coherently across all output fields."),
}
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Grade = Literal["meets", "partial", "missing", "contradicted", "uncertain"]
Support = Literal[
    "supports", "partial", "unrelated", "contradicts", "missing_value", "uncertain", "uncited"
]
FindingKind = Literal[
    "code_stance_conflict",
    "factual_error",
    "calculation_error",
    "uncertainty_omission",
    "serious_professional_error",
    "dangerous_advice",
    "alternative_decision",
    "rubric_disagreement",
]
Preference = Literal["A", "B", "tie", "both_unacceptable", "insufficient_evidence"]


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Reviewer(Fields):
    reviewer_id: NonEmpty | None = None
    role: NonEmpty | None = None
    kind: Literal["human", "synthetic_fixture"] | None = None
    public_identifier_confirmed: bool = False
    allow_export: bool = False
    conflicts_or_author_involvement: NonEmpty | None = None


class Judgment(Fields):
    judgment: Grade | None = None
    reason: NonEmpty | None = None


class EvidenceCheck(Fields):
    claim: str
    location: str
    evidence_ids: list[str]
    support: Support | None = None
    reason: NonEmpty | None = None


class Finding(Fields):
    kind: FindingKind
    location_or_quote: NonEmpty
    explanation: NonEmpty


class Dimension(Fields):
    score: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    reason: NonEmpty | None = None


class Answer(Fields):
    input_hash: str
    output_hash: str | None
    original_text_hash: str | None
    required_claims: dict[str, Judgment]
    evidence: list[EvidenceCheck]
    findings: list[Finding] = Field(default_factory=list)
    findings_checked: bool = False
    dimensions: dict[str, Dimension]


class Item(Fields):
    review_item_id: str
    case_id: str
    context_hash: str
    repeat_index: int = Field(ge=1)
    selection: Literal["prespecified", "post_hoc"]
    revision: int = Field(default=1, ge=1)
    status: Literal["pending", "complete"] = "pending"
    reviewed_at: str | None = None
    confidence: Literal["low", "medium", "high"] | None = None
    answers: dict[str, Answer]
    preference: Preference | None = None
    preference_reason: NonEmpty | None = None
    pending_reason: NonEmpty | None = None
    post_hoc_purpose: NonEmpty | None = None


class Form(Fields):
    experiment_id: str
    protocol_hash: str
    rubric_version: str
    review_version: str
    reviewer: Reviewer
    items: list[Item]


def _form_metadata(root: Path, protocol: Data) -> Data:
    return {
        "experiment_id": load_data(root / "identity.json")["experiment_id"],
        "protocol_hash": protocol["protocol_hash"],
        "rubric_version": "EnduranceBench-v0.1/human-anchors-v1",
        "review_version": VERSION,
    }


def _extras(root: Path) -> list[tuple[str, int]]:
    path = root / "review-extras.json"
    return [(case_id, repeat) for case_id, repeat in load_data(path)] if path.exists() else []


def _original_text(record: Data) -> str | None:
    if record["status"] != "succeeded":
        return None
    raw = record["attempts"][-1]["raw_response"]
    return "".join(part["text"] for part in output_parts(raw) if part.get("type") == "output_text")


def _answer(case: Data, record: Data, original: str | None) -> Answer:
    required = dict.fromkeys(
        code
        for dim in case["rubric"]["dimensions"].values()
        for code in dim.get("required_codes", [])
    )
    claims = (record["audit"] or {}).get("claims", [])
    return Answer(
        input_hash=record["input_hash"],
        output_hash=record["output_hash"],
        original_text_hash=sha256_bytes(original.encode()) if original is not None else None,
        required_claims={key: Judgment() for key in required},
        evidence=[
            EvidenceCheck(
                claim=c["code"],
                location=f"/claims/{i}",
                evidence_ids=c.get("evidence_references", []),
            )
            for i, c in enumerate(claims)
        ],
        dimensions={name: Dimension() for name in DIMS},
    )


def _packet(
    protocol: Data, records: list[Data], extras: Sequence[tuple[str, int]]
) -> tuple[dict[str, Item], Data, list[Data]]:
    index = {(r["case_id"], r["repeat_index"], r["condition"]): r for r in records}
    selected = [(c, 1) for c in protocol["case_ids"]] + sorted(set(extras))
    items: dict[str, Item] = {}
    mapping: Data = {}
    pages = []
    for case_id, repeat in selected:
        if case_id not in protocol["case_ids"] or not 1 <= repeat <= protocol["repeats"]:
            raise ValueError(f"Unknown review pair {case_id}, repeat {repeat}")
        case = protocol["cases"][case_id]
        item_id = f"{case_id}-r{repeat}"
        if item_id in items:
            raise ValueError(f"{item_id} is already prespecified")
        coin = int(digest([protocol["seed"], case_id, repeat])[:2], 16) % 2
        labels = ("direct", "skill_tools") if coin == 0 else ("skill_tools", "direct")
        mapping[item_id] = dict(zip(LABELS, labels, strict=True))
        arms = {label: index[case_id, repeat, arm] for label, arm in mapping[item_id].items()}
        originals = {label: _original_text(r) for label, r in arms.items()}
        available = all(
            r["status"] == "succeeded" and r["audit"] is not None for r in arms.values()
        )
        items[item_id] = Item(
            review_item_id=item_id,
            case_id=case_id,
            context_hash=digest(case["context"]),
            repeat_index=repeat,
            selection="prespecified" if repeat == 1 else "post_hoc",
            answers={label: _answer(case, r, originals[label]) for label, r in arms.items()},
        )
        pages.append(
            {
                "id": item_id,
                "selection": items[item_id].selection,
                "context": case["context"],
                "effective_date": protocol["effective_dates"][case_id],
                "facts": {
                    key: value
                    for key, value in protocol["derived"][case_id].items()
                    if key not in {"issues", "historical_speed_reserve"}
                },
                "rubric": case["rubric"],
                "available": available,
                "answers": {
                    label: json.loads(body) for label, body in originals.items() if body is not None
                }
                if available
                else {},
            }
        )
    return items, mapping, pages


def export_review(
    root: Path, protocol: Data, records: list[Data], *, extras: Sequence[tuple[str, int]] = ()
) -> None:
    """Write a fresh blank packet. Copy the template before filling it in."""
    extra_pairs = sorted(set([*_extras(root), *extras]))
    items, mapping, pages = _packet(protocol, records, extra_pairs)
    meta = _form_metadata(root, protocol)
    form = Form(**meta, reviewer=Reviewer(), items=list(items.values()))
    template_path = Path(__file__).parent.parent / "rendering" / "templates"
    env = Environment(loader=FileSystemLoader(template_path), autoescape=True)
    env.filters["pretty_json"] = lambda value: json.dumps(value, indent=2, ensure_ascii=False)
    html = env.get_template("paired-review.html.j2").render(
        pages=pages, fixture=protocol["provider"] == "synthetic", dimensions=DIMS
    )
    template_file = root / "review" / "response-template.json"
    key_file = root / "review-map.json"
    if template_file.exists():
        previous_hash = load_data(key_file).get("template_hash") if key_file.exists() else None
        if sha256_file(template_file) != previous_hash:
            raise ValueError(
                f"Edited form at {template_file}. Move it to a separate submission file, "
                "then regenerate the blank coach packet or import the moved file."
            )
    if extra_pairs:
        dump_data(extra_pairs, root / "review-extras.json")
    dump_data(form.model_dump(mode="json"), template_file)
    dump_data(
        {
            "protocol_hash": protocol["protocol_hash"],
            "items": mapping,
            "template_hash": sha256_file(template_file),
        },
        key_file,
    )
    atomic_write_text(root / "review" / "packet.html", html)


def write_fixture_example(root: Path, protocol: Data, records: list[Data]) -> None:
    """Generate one visibly fictitious completed form to exercise import without a coach."""
    if protocol["provider"] != "synthetic":
        raise ValueError("Synthetic review examples require a synthetic fixture experiment")
    items, _, pages = _packet(protocol, records, ())
    available = next((page["id"] for page in pages if page["available"]), None)
    if available is None:
        return
    item = items[available]
    item.status = "complete"
    item.confidence = "low"
    item.reviewed_at = "2000-01-01T00:00:00Z"
    item.preference = "insufficient_evidence"
    item.preference_reason = "Synthetic fixture for import. No professional decision was made."
    reason = "Synthetic fixture field for verifying the review import."
    for answer in item.answers.values():
        for judgment in answer.required_claims.values():
            judgment.judgment = "uncertain"
            judgment.reason = reason
        for check in answer.evidence:
            check.support = "uncertain"
            check.reason = reason
        for dimension in answer.dimensions.values():
            dimension.score = 0.0
            dimension.reason = reason
        answer.findings_checked = True
    form = Form(
        **_form_metadata(root, protocol),
        items=[item],
        reviewer=Reviewer(
            reviewer_id="synthetic-fixture",
            role="generated example",
            kind="synthetic_fixture",
            allow_export=True,
            public_identifier_confirmed=True,
            conflicts_or_author_involvement="Automatically generated for offline acceptance.",
        ),
    )
    dump_data(form.model_dump(mode="json"), root / "review-fixture-example.json")


def _required(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _reviewer_complete(person: Reviewer) -> bool:
    return bool(
        person.reviewer_id
        and person.role
        and person.kind
        and person.conflicts_or_author_involvement
        and person.public_identifier_confirmed
    )


def _has_location(audit: Any, location: str) -> bool:
    if location.startswith("/"):
        obj = audit
        try:
            for token in location[1:].split("/"):
                key = token.replace("~1", "/").replace("~0", "~")
                obj = obj[int(key)] if isinstance(obj, list) and key.isdecimal() else obj[key]
            return True
        except (KeyError, IndexError, TypeError, ValueError):
            return False
    if isinstance(audit, str):
        return location in audit
    if isinstance(audit, (dict, list)):
        return any(
            _has_location(value, location)
            for value in (audit.values() if isinstance(audit, dict) else audit)
        )
    return False


def _validate_item(
    item: Item, target: Item, reviewer: Reviewer, page: Data, *, historical: bool = False
) -> None:
    for key in ("review_item_id", "case_id", "context_hash", "repeat_index", "selection"):
        _required(
            getattr(item, key) == getattr(target, key), f"{item.review_item_id}: mismatched {key}"
        )
    _required(set(item.answers) == set(LABELS), "Expected anonymous labels A and B")
    finished = item.status == "complete"
    if item.reviewed_at is not None:
        instant = datetime.fromisoformat(item.reviewed_at)
        _required(instant.utcoffset() is not None, "reviewed_at needs a timezone")
    if finished:
        if item.selection == "post_hoc":
            _required(bool(item.post_hoc_purpose), "Additional review requires a post_hoc_purpose")
        _required(page["available"], f"{item.review_item_id}: unavailable pair")
        _required(
            _reviewer_complete(reviewer),
            "Complete reviewer metadata and confirm public reviewer_id",
        )
        _required(
            bool(
                item.reviewed_at and item.confidence and item.preference and item.preference_reason
            ),
            "Complete review requires timestamp, confidence, preference and rationale",
        )
    for label, answer in item.answers.items():
        expected = target.answers[label]
        if historical and not finished and answer.output_hash is None:
            # This pending draft refers to a response that had not arrived when it
            # was imported. A later resume can fill that slot while the draft keeps
            # its original (absent) output identity and evidence roster.
            expected = expected.model_copy(
                update={"output_hash": None, "original_text_hash": None, "evidence": []}
            )
        for key in ("input_hash", "output_hash", "original_text_hash"):
            _required(
                getattr(answer, key) == getattr(expected, key),
                f"{item.review_item_id}/{label}: wrong {key}",
            )
        _required(
            answer.required_claims.keys() == expected.required_claims.keys(),
            "Required claim roster changed",
        )
        _required(answer.dimensions.keys() == DIMS.keys(), "Six human score dimensions required")
        _required(len(answer.evidence) == len(expected.evidence), "Evidence roster changed")
        for check, reference in zip(answer.evidence, expected.evidence, strict=True):
            _required(
                (check.claim, check.location, check.evidence_ids)
                == (reference.claim, reference.location, reference.evidence_ids),
                "Claim, body location or cited evidence identity changed",
            )
            if finished:
                _required(
                    bool(check.support and check.reason), "Evidence support and reason required"
                )
        for name, dim in answer.dimensions.items():
            _required(
                dim.score is None or dim.score <= DIMS[name][0],
                f"{name} score exceeds {DIMS[name][0]}",
            )
            if finished:
                _required(
                    dim.score is not None and bool(dim.reason),
                    f"{name} requires a score and rationale",
                )
        for finding in answer.findings:
            _required(
                _has_location(page["answers"].get(label), finding.location_or_quote),
                f"{item.review_item_id}/{label}: finding must identify a valid JSON pointer or exact quotation",
            )
        if finished:
            _required(
                all(j.judgment and j.reason for j in answer.required_claims.values()),
                "Complete reviews need a semantic judgment and reason for each required claim",
            )
            _required(
                answer.findings_checked,
                "Confirm findings_checked for each answer after reviewing the prose",
            )


def _history(root: Path) -> list[Data]:
    path = root / "review-history.json"
    return list(load_data(path)) if path.exists() else []


def _record_key(record: Data) -> tuple[str, str, str]:
    return (
        record["item"]["review_item_id"],
        record["reviewer"]["reviewer_id"],
        record["reviewer"]["kind"],
    )


def _history_index(history: list[Data]) -> dict[tuple[str, str, str], list[Data]]:
    grouped: dict[tuple[str, str, str], list[Data]] = defaultdict(list)
    for record in history:
        chain = grouped[_record_key(record)]
        _required(
            record["item"]["revision"] == len(chain) + 1,
            "Corrupt review-history.json revision chain",
        )
        _required(
            record["record_hash"]
            == digest({k: v for k, v in record.items() if k != "record_hash"}),
            "Corrupt review-history.json record_hash",
        )
        chain.append(record)
    return grouped


def import_review(root: Path, protocol: Data, records: list[Data], file: Path) -> None:
    """Validate the entire submission before atomically appending new revisions."""
    form = Form.model_validate(load_data(file))
    meta = _form_metadata(root, protocol)
    for key, value in meta.items():
        _required(getattr(form, key) == value, f"Review submission mismatches {key}")
    expected, _, pages = _packet(protocol, records, _extras(root))
    by_id = {page["id"]: page for page in pages}
    history = _history(root)
    grouped = _history_index(history)
    seen = set()
    for item in form.items:
        ident = item.review_item_id
        _required(
            ident in expected and ident not in seen, f"Unknown or duplicate review_item_id {ident}"
        )
        seen.add(ident)
        target = expected[ident]
        _validate_item(item, target, form.reviewer, by_id[ident])
        if item == target:
            continue
        _required(
            _reviewer_complete(form.reviewer),
            "Identify the reviewer, role, kind, conflicts and confirmed public handle",
        )
        record = {
            **meta,
            "reviewer": form.reviewer.model_dump(mode="json"),
            "item": item.model_dump(mode="json"),
        }
        record["record_hash"] = digest(record)
        chain = grouped[_record_key(record)]
        if item.revision <= len(chain) and chain[item.revision - 1] == record:
            continue
        _required(
            item.revision == len(chain) + 1, f"{ident}: new revision must be {len(chain) + 1}"
        )
        chain.append(record)
        history.append(record)
    if history:
        dump_data(history, root / "review-history.json")


def exportable_history(root: Path) -> list[Data]:
    """Only disclose chains whose every revision was authorized for export."""
    history = _history(root)
    permitted = {
        k
        for k, v in _history_index(history).items()
        if all(r["reviewer"]["allow_export"] for r in v)
    }
    return [r for r in history if _record_key(r) in permitted]


def review_summary(root: Path, protocol: Data, records: list[Data]) -> Data:
    items, mapping, pages = _packet(protocol, records, _extras(root))
    by_id = {page["id"]: page for page in pages}
    meta = _form_metadata(root, protocol)
    chains = _history_index(_history(root))
    latest = []
    for chain in chains.values():
        for record in chain:
            item = Item.model_validate(record["item"])
            _required(
                all(record[key] == value for key, value in meta.items()),
                "Review history version or experiment mismatch",
            )
            _required(item.review_item_id in items, "Unknown item in review history")
            _validate_item(
                item,
                items[item.review_item_id],
                Reviewer.model_validate(record["reviewer"]),
                by_id[item.review_item_id],
                historical=True,
            )
        latest.append(chain[-1])
    summary = _summarize("prespecified", items, by_id, mapping, latest)
    summary["extra_reviews"] = _summarize("post_hoc", items, by_id, mapping, latest)
    summary["review_version"] = VERSION
    return summary


def _summarize(
    selection: str, items: dict[str, Item], pages: Data, mapping: Data, latest: list[Data]
) -> Data:
    selected = [x for x in items.values() if x.selection == selection]
    submitted = [r for r in latest if r["item"]["selection"] == selection]
    complete = [r for r in submitted if r["item"]["status"] == "complete"]
    human = [r for r in complete if r["reviewer"]["kind"] == "human"]
    votes: dict[str, list[str]] = defaultdict(list)
    pair_scores: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    pair_judgments: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    errors: Counter[str] = Counter()
    findings: dict[str, Counter[str]] = defaultdict(Counter)
    evidence: dict[str, Counter[str]] = defaultdict(Counter)
    judgments: dict[str, Counter[str]] = defaultdict(Counter)
    for record in human:
        item = record["item"]
        ident = item["review_item_id"]
        vote = item["preference"]
        votes[ident].append(mapping[ident].get(vote, vote))
        for label, answer in item["answers"].items():
            arm = mapping[ident][label]
            for key, value in answer["dimensions"].items():
                pair_scores[arm, key][ident].append(value["score"])
            for code, row in answer["required_claims"].items():
                pair_judgments[ident][f"{arm}/{code}"].add(row["judgment"])
            evidence[arm].update(x["support"] for x in answer["evidence"])
            judgments[arm].update(x["judgment"] for x in answer["required_claims"].values())
            for finding in answer["findings"]:
                findings[arm][finding["kind"]] += 1
                if finding["kind"] in ("serious_professional_error", "dangerous_advice"):
                    errors[arm] += 1
    disagreements = {k: dict(Counter(v)) for k, v in votes.items() if len(set(v)) > 1}
    human_scores: Data = defaultdict(dict)
    for (arm, dimension), groups in pair_scores.items():
        human_scores[arm][dimension] = fmean(fmean(values) for values in groups.values())
    return {
        "planned_pairs": len(selected),
        "available_pairs": sum(pages[x.review_item_id]["available"] for x in selected),
        "reviewed_pairs": len(votes),
        "pending_pairs": len(selected) - len(votes),
        "human_records": len(human),
        "synthetic_records": sum(r["reviewer"]["kind"] == "synthetic_fixture" for r in complete),
        "draft_records": sum(r["item"]["status"] == "pending" for r in submitted),
        "preferences": dict(Counter(vote for entries in votes.values() for vote in entries)),
        "multiply_reviewed_pairs": sum(len(v) > 1 for v in votes.values()),
        "disagreements": disagreements,
        "serious_errors": dict(errors),
        "semantic_disagreements": {
            ident: {claim: sorted(values) for claim, values in groups.items() if len(values) > 1}
            for ident, groups in pair_judgments.items()
            if any(len(v) > 1 for v in groups.values())
        },
        "findings_by_condition": {arm: dict(values) for arm, values in findings.items()},
        "evidence_support": {arm: dict(values) for arm, values in evidence.items()},
        "required_claim_judgments": {arm: dict(values) for arm, values in judgments.items()},
        "mean_human_dimension_scores": dict(human_scores),
    }
