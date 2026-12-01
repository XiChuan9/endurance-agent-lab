"""Resolve the first paired audit into a location-independent, self-contained snapshot."""

from __future__ import annotations

import json
import random
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field

from ..analytics.derived import DerivedMetrics, derive_metrics
from ..evals.benchmark import load_benchmark
from ..io import load_model
from ..models.common import StrictModel
from ..models.context import AthleteContext
from ..resources import resolve_resource_path
from ..utils.hashing import sha256_bytes, sha256_file
from .inputs import CONDITIONS, build_request, input_profile, output_schema

BENCHMARK = "benchmarks/endurancebench-v0.1"
SKILL = "skills/training-plan-auditor"
PILOT_CASES = ("END-001", "END-006", "END-011", "END-016", "END-021", "END-026")
PUBLIC_PINS = "experiments/paired-audit-public-v1.yaml"
OPENAI_URL = "https://api.openai.com/v1"
PINS_HASH = "d398135f514f6ab54b8f9461bbecc0dfe1d7d2d3455c6077aaaafad6937fe771"
# Report presentation can change without changing experimental scores.
IMPLEMENTATION = (
    "experiment/protocol.py",
    "experiment/inputs.py",
    "experiment/runner.py",
    "experiment/transport.py",
    "experiment/comparison.py",
    "experiment/review.py",
    "analytics/derived.py",
    "graders/deterministic.py",
    "constants.py",
    "evals/benchmark.py",
    "models/audit.py",
    "models/benchmark.py",
    "models/common.py",
    "models/context.py",
    "models/run.py",
    "io.py",
    "utils/hashing.py",
)


class PairedConfig(StrictModel):
    version: Literal["paired-audit-v1"]
    provider: Literal["openai", "synthetic"]
    model: str = Field(min_length=1)
    max_output_tokens: int = Field(ge=16)
    reasoning_effort: Literal["low", "medium", "high"]
    fallback_date: date
    seed: int
    repeats: int = Field(ge=1)
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False)
    max_attempts: Literal[1, 2]


def digest(value: Any) -> str:
    canonical = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return sha256_bytes(canonical.encode("utf-8"))


def _logic_hashes() -> dict[str, str]:
    package = Path(__file__).resolve().parents[1]
    return {name: sha256_file(package / name) for name in IMPLEMENTATION}


def verify_implementation(protocol: dict[str, Any]) -> None:
    saved = protocol["implementation"]
    current = _logic_hashes()
    for name in sorted(set(current) | set(saved)):
        if current.get(name) != saved.get(name):
            raise ValueError(
                f"Incompatible implementation {name}. Use the matching recorded source version "
                "to rebuild or resume. Start a new experiment for changed logic."
            )


def _pins(text: str) -> dict[str, str]:
    if sha256_bytes(text.encode("utf-8")) != PINS_HASH:
        raise ValueError(f"Incompatible public source inventory {PUBLIC_PINS}")
    data: dict[str, str] = yaml.safe_load(text)
    return data


def verify_public_cases(protocol: dict[str, Any]) -> None:
    """Use the pinned inventory inside the snapshot, independent of the working tree."""
    pins = _pins(protocol["public_source_inventory"])
    for case_id, case in protocol["cases"].items():
        if pins.get("snapshot/" + case_id) != digest(case) or case["case_id"] != case_id:
            raise ValueError(f"{case_id}: snapshot differs from the authorized public case.")


def verify_protocol(protocol: dict[str, Any]) -> None:
    if protocol.get("version") != "paired-audit-v1" or protocol.get("protocol_hash") != digest(
        {k: v for k, v in protocol.items() if k != "protocol_hash"}
    ):
        raise ValueError(
            "protocol.json: protocol hash or version mismatch. Restore the original snapshot."
        )
    verify_public_cases(protocol)
    ids = protocol["case_ids"]
    if len(ids) != len(set(ids)) or any(
        set(protocol[key]) != set(ids)
        for key in ("cases", "derived", "requests", "effective_dates")
    ):
        raise ValueError("protocol.json: inconsistent case inventory.")
    settings = PairedConfig.model_validate(protocol["config"])
    config_values = settings.model_dump(mode="json")
    config_values["repeats"] = 1 if protocol["pilot"] else settings.repeats
    if any(protocol[k] != v for k, v in config_values.items()):
        raise ValueError("protocol.json: resolved settings differ from frozen config.")
    if (
        protocol["base_url"] != OPENAI_URL
        or protocol["sdk_retries"] != 0
        or protocol["generation"] != _generation(settings)
    ):
        raise ValueError("protocol.json: unrecognized transport or generation parameters.")
    if protocol["order"] != _planned_order(ids, protocol["repeats"], settings.seed):
        raise ValueError("protocol.json: invalid planned order or logical units.")
    schema = protocol["schema"]
    if digest(schema) != protocol["schema_hash"]:
        raise ValueError("protocol.json: output schema hash mismatch.")
    for case_id in ids:
        context = AthleteContext.model_validate(protocol["cases"][case_id]["context"])
        effective = context.as_of_date or settings.fallback_date
        if protocol["effective_dates"][case_id] != effective.isoformat():
            raise ValueError(f"{case_id}: incorrect effective reference date.")
        metrics = DerivedMetrics.model_validate(protocol["derived"][case_id])
        expected_requests = {
            arm: build_request(
                case_id,
                context,
                effective,
                arm,
                metrics,
                protocol["input_profile"],
                schema,
                settings.model,
                protocol["generation"],
            )
            for arm in CONDITIONS
        }
        if protocol["requests"][case_id] != expected_requests:
            raise ValueError(f"{case_id}: frozen requests differ from the allowed inputs.")


def _planned_order(case_ids: list[str], repeats: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    pairs = [(case_id, repeat) for case_id in case_ids for repeat in range(1, repeats + 1)]
    rng.shuffle(pairs)
    order: list[dict[str, Any]] = []
    for case_id, repeat in pairs:
        arms = list(CONDITIONS)
        rng.shuffle(arms)
        order.extend({"case_id": case_id, "condition": arm, "repeat_index": repeat} for arm in arms)
    return order


def _generation(settings: PairedConfig) -> dict[str, Any]:
    return {
        "max_output_tokens": settings.max_output_tokens,
        "reasoning": {"effort": settings.reasoning_effort},
        "store": False,
    }


def resolve(config: Path, pilot: bool = False) -> dict[str, Any]:
    settings = load_model(resolve_resource_path(config), PairedConfig)
    phase = "pilot" if pilot else "fixture" if settings.provider == "synthetic" else "formal"
    repeats = 1 if pilot else settings.repeats
    benchmark_root = resolve_resource_path(BENCHMARK)
    inventory = resolve_resource_path(PUBLIC_PINS).read_text(encoding="utf-8")
    pins = _pins(inventory)
    if sha256_file(benchmark_root / "manifest.yaml") != pins["manifest.yaml"]:
        raise ValueError("Public benchmark manifest changed. Use the paired-audit-v1 release.")
    selected = set(PILOT_CASES) if pilot or settings.provider == "synthetic" else None
    for path, identity in pins.items():
        if (
            path.startswith("cases/")
            and (selected is None or Path(path).stem in selected)
            and sha256_file(benchmark_root / path) != identity
        ):
            raise ValueError(f"{BENCHMARK}/{path}: public source SHA-256 mismatch")
    benchmark = load_benchmark(benchmark_root, case_ids=selected)
    profile = input_profile(
        resolve_resource_path(SKILL),
        resolve_resource_path("experiments/paired-audit-glosses-v1.yaml"),
    )
    schema = output_schema()
    case_ids = [case.case_id for case in benchmark.cases]
    generation = _generation(settings)
    cases = {}
    derived = {}
    dates = {}
    requests = {}
    for case in benchmark.cases:
        cases[case.case_id] = case.model_dump(mode="json")
        effective_date = case.context.as_of_date or settings.fallback_date
        dates[case.case_id] = effective_date.isoformat()
        metrics = derive_metrics(case.context, today=effective_date)
        derived[case.case_id] = metrics.model_dump(mode="json")
        requests[case.case_id] = {
            arm: build_request(
                case.case_id,
                case.context,
                effective_date,
                arm,
                metrics,
                profile,
                schema,
                settings.model,
                generation,
            )
            for arm in CONDITIONS
        }

    protocol: dict[str, Any] = {
        **settings.model_dump(mode="json"),
        "config": settings.model_dump(mode="json"),
        "phase": phase,
        "pilot": pilot,
        "repeats": repeats,
        "conditions": list(CONDITIONS),
        "case_ids": case_ids,
        "cases": cases,
        "public_source_inventory": inventory,
        "benchmark": {
            "path": BENCHMARK,
            "id": benchmark.manifest.benchmark_id,
            "version": benchmark.manifest.version,
            "manifest_sha256": pins["manifest.yaml"],
        },
        "effective_dates": dates,
        "derived": derived,
        "requests": requests,
        "order": _planned_order(case_ids, repeats, settings.seed),
        "schema": schema,
        "schema_hash": digest(schema),
        "input_profile": profile,
        "generation": generation,
        "base_url": OPENAI_URL,
        "sdk_retries": 0,
        "retry_delay_seconds": 1.0 if settings.provider == "openai" else 0.0,
        "retry_rule": "Only API connection errors (including timeout), 429, or interrupted in-flight attempts, within the cumulative cap.",
        "language": "en",
        "review_repeat": 1,
        "review_protocol": {
            "version": "coach-review-v1",
            "label_allocation": "Parity of the first SHA-256 byte over canonical JSON [seed, case_id, repeat_index].",
            "dimension_maxima": [5, 5, 3, 2, 3, 2],
            "revisions": "Preserve prior reviews; resolve the latest revision per reviewer and item.",
        },
        "review_rule": "Preselect repeat 1 for every case. Keep incomplete pairs in the coverage denominator.",
        "statistics": {
            "version": "case-paired-v1",
            "delta": "skill_tools minus direct on matched case and repeat",
            "aggregation": "Mean complete-repeat difference within each case, then equal case weights.",
            "missingness": "Keep all units in coverage. Omit incomplete pairs from score differences. Report available case and repeat counts.",
            "examples": "Largest positive, largest negative, closest to zero, and a failure. Ties by case ID.",
            "inference": "Descriptive. Repeats are not independent cases.",
        },
        "implementation": _logic_hashes(),
    }
    protocol["protocol_hash"] = digest(protocol)
    verify_protocol(protocol)
    return protocol
