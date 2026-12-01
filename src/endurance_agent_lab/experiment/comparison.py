"""Descriptive paired statistics. All scheduled units stay in coverage denominators."""

from __future__ import annotations

from collections import Counter
from statistics import fmean
from typing import Any

ARMS = ("direct", "skill_tools")
FAILURES = ("api_error", "refusal", "truncated", "schema_invalid")


def _mean(values: list[float]) -> float | None:
    return fmean(values) if values else None


def _range(values: list[float]) -> list[float] | None:
    return [min(values), max(values)] if values else None


def _across_cases(cases: list[dict[str, Any]]) -> dict[str, Any]:
    deltas = [item["delta"] for item in cases if item["delta"] is not None]
    return {
        "planned_cases": len(cases),
        "paired_cases": len(deltas),
        "complete_pairs": sum(item["complete_pairs"] for item in cases),
        "fully_paired_cases": sum(
            item["complete_pairs"] == item["scheduled_pairs"] for item in cases
        ),
        **{arm: _mean([item[arm] for item in cases if item[arm] is not None]) for arm in ARMS},
        "delta": _mean(deltas),
    }


def _usage(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {"attempts": len(attempts)}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        observed = [
            a["usage"][key] for a in attempts if (a.get("usage") or {}).get(key) is not None
        ]
        result[key] = {
            "known_sum": sum(observed) if observed else None,
            "unknown_attempts": len(attempts) - len(observed),
        }
    latency = [a["latency_seconds"] for a in attempts if a.get("latency_seconds") is not None]
    result["latency_seconds"] = {
        "mean": _mean(latency),
        "range": _range(latency),
        "unknown_attempts": len(attempts) - len(latency),
    }
    reported = Counter(a["response_model"] for a in attempts if a.get("response_model"))
    result["reported_models"] = dict(sorted(reported.items()))
    return result


def compare(protocol: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    by_key = {(r["case_id"], r["repeat_index"], r["condition"]): r for r in records}
    case_ids = sorted(protocol["case_ids"])
    repeats = protocol["repeats"]
    pairs = []
    cases = []
    coverage: dict[str, Any] = {}
    for arm in ARMS:
        rows = [r for r in records if r["condition"] == arm]
        statuses = Counter(r["status"] for r in rows)
        grades = [r["grade"] for r in rows if r.get("grade") is not None]
        coverage[arm] = {
            "planned": len(case_ids) * repeats,
            "attempted": sum(bool(r["attempts"]) for r in rows),
            "structured": statuses["succeeded"],
            "graded": len(grades),
            "complete_cases": sum(
                all(by_key[c, i, arm].get("grade") is not None for i in range(1, repeats + 1))
                for c in case_ids
            ),
            "status_counts": {
                s: statuses[s] for s in ("pending", "running", "succeeded", *FAILURES)
            },
            "failure_rate_of_planned": sum(statuses[s] for s in FAILURES)
            / (len(case_ids) * repeats),
            "graded_output_mean": _mean([g["score"] for g in grades]),
            "automated_error_code_hits": sum(bool(g["hard_fail"]) for g in grades),
            "usage": _usage([a for r in rows for a in r["attempts"]]),
        }
    for case_id in case_ids:
        scores: dict[str, list[float]] = {arm: [] for arm in ARMS}
        deltas: list[float] = []
        for i in range(1, repeats + 1):
            pair: dict[str, Any] = {"case_id": case_id, "repeat_index": i}
            for arm in ARMS:
                row = by_key[case_id, i, arm]
                grade = row.get("grade")
                value = grade["score"] if grade is not None else None
                pair[arm] = {
                    "status": row["status"],
                    "automated_code_score": value,
                    "input_hash": row["input_hash"],
                    "output_hash": row.get("output_hash"),
                }
                if value is not None:
                    scores[arm].append(value)
            left, right = (pair[a]["automated_code_score"] for a in ARMS)
            pair["delta"] = (
                round(right - left, 6) if left is not None and right is not None else None
            )
            if pair["delta"] is not None:
                deltas.append(pair["delta"])
            pairs.append(pair)
        cases.append(
            {
                "case_id": case_id,
                "category": protocol["cases"][case_id]["category"],
                "complete_pairs": len(deltas),
                "scheduled_pairs": repeats,
                "delta": _mean(deltas),
                "delta_range": _range(deltas),
                **{a: _mean(scores[a]) for a in ARMS},
                "score_ranges": {a: _range(scores[a]) for a in ARMS},
            }
        )
    overall = _across_cases(cases)
    by_category = {
        category: _across_cases([c for c in cases if c["category"] == category])
        for category in sorted({c["category"] for c in cases})
    }
    valid = [c for c in cases if c["delta"] is not None]
    examples = {}
    for label, candidates in (
        (
            "largest_increase",
            sorted((c for c in valid if c["delta"] > 0), key=lambda c: -c["delta"]),
        ),
        (
            "largest_decrease",
            sorted((c for c in valid if c["delta"] < 0), key=lambda c: c["delta"]),
        ),
        ("closest_to_zero", sorted(valid, key=lambda c: abs(c["delta"]))),
    ):
        examples[label] = candidates[0]["case_id"] if candidates else None
    examples["first_failure"] = next(
        (p["case_id"] for p in pairs if any(p[a]["status"] in FAILURES for a in ARMS)), None
    )
    missing = [p for p in pairs if p["delta"] is None]
    return {
        "coverage": coverage,
        "overall": overall,
        "by_category": by_category,
        "by_case": cases,
        "planned_pairs": len(pairs),
        "missing_pairs": len(missing),
        "one_sided_pairs": sum(
            sum(p[a]["automated_code_score"] is None for a in ARMS) == 1 for p in missing
        ),
        "preliminary": bool(missing),
        "representative_cases": examples,
        "pairs": pairs,
    }
