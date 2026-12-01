"""A single-writer journal for a frozen paired experiment."""

from __future__ import annotations

import json
import math
import os
import platform
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from ..analytics.derived import DerivedMetrics
from ..graders.deterministic import grade_case
from ..io import dump_data
from ..models.audit import AuditOutput
from ..models.benchmark import BenchmarkCase
from ..resources import installed_share_root
from ..utils.git import get_git_commit
from ..utils.hashing import sha256_file
from ..utils.time import compact_timestamp, utc_now
from .inputs import diagnostics
from .protocol import digest, verify_implementation, verify_protocol
from .transport import CallError, Raw, fixture_response, openai_sender, output_parts

Json = dict[str, Any]


@contextmanager
def locked(root: Path) -> Iterator[None]:
    """OS releases the advisory coordinator lock even after process termination."""
    if not (root / "identity.json").is_file():
        raise ValueError(f"{root}: expected an initialized experiment with identity.json.")
    with (root / ".coordinator.lock").open("a+b") as handle:
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"{root}: experiment is locked by another coordinator.") from exc
        yield


def _environment() -> Json:
    versions: dict[str, str | None] = {}
    for package in (
        "endurance-agent-lab",
        "openai",
        "pydantic",
        "httpx",
        "PyYAML",
        "typer",
        "jinja2",
        "rich",
    ):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    source = Path(__file__).resolve().parents[3]
    is_checkout = (source / ".git").exists() and (source / "pyproject.toml").is_file()
    dirty: bool | None = None
    if is_checkout:
        try:
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=source,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            dirty = bool(status.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
    location = source if is_checkout else installed_share_root()
    dependencies = {
        name: {"sha256": sha256_file(path), "content": path.read_text(encoding="utf-8")}
        for name in ("pyproject.toml", "requirements.txt", "requirements-dev.txt")
        if (path := location / name).is_file()
    }
    return {
        "python": platform.python_version(),
        "packages": versions,
        "git_commit": get_git_commit(source) if is_checkout else None,
        "git_dirty": dirty,
        "dependencies": dependencies,
    }


def _read(path: Path) -> Json:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"{path}: cannot read artifact ({exc}). Restore its verified copy from the experiment archive."
        ) from exc


def _check(path: Path, ok: bool, detail: str) -> None:
    if not ok:
        raise ValueError(f"{path}: {detail}. Restore a verified copy before resuming.")


def _save(unit: Json, path: Path) -> None:
    unit["record_hash"] = digest({k: v for k, v in unit.items() if k != "record_hash"})
    dump_data(unit, path)


def unit_path(root: Path, item: Json) -> Path:
    return (
        root
        / "units"
        / str(item["case_id"])
        / str(item["condition"])
        / f"{item['repeat_index']}.json"
    )


def _identity(protocol: Json, experiment_id: str, item: Json) -> Json:
    case_id = item["case_id"]
    request = protocol["requests"][case_id][item["condition"]]
    request_hash = digest(request)
    return {
        **item,
        "experiment_id": experiment_id,
        "protocol_hash": protocol["protocol_hash"],
        "context_hash": digest(protocol["cases"][case_id]["context"]),
        "input_hash": request_hash,
        "request_hash": request_hash,
        "prompt_hash": digest(request["input"]),
    }


def initialize(protocol: Json, runs_dir: Path) -> Path:
    """Expose the run directory only after every planned unit is durable."""
    verify_protocol(protocol)
    verify_implementation(protocol)
    experiment_id = f"paired-{compact_timestamp()}-{uuid4().hex[:12]}"
    runs_dir.mkdir(parents=True, exist_ok=True)
    root = runs_dir / experiment_id
    with tempfile.TemporaryDirectory(dir=runs_dir, prefix=".preparing-") as staging:
        work = Path(staging) / experiment_id
        snapshot = {
            "experiment_id": experiment_id,
            "protocol_hash": protocol["protocol_hash"],
            "created_at": utc_now().isoformat(),
            "environment": _environment(),
        }
        _save(snapshot, work / "identity.json")
        dump_data(protocol, work / "protocol.json")
        for item in protocol["order"]:
            record = _identity(protocol, experiment_id, item) | {
                "status": "pending",
                "attempts": [],
                "audit": None,
                "grade": None,
                "diagnostics": None,
                "output_hash": None,
                "error": None,
            }
            _save(record, unit_path(work, item))
        os.rename(work, root)
    return root


def start(protocol: Json, runs_dir: Path) -> Path:
    root = initialize(protocol, runs_dir)
    try:
        resume(root)
    except ValueError as exc:
        raise ValueError(
            f"{exc} Frozen experiment: {root}. Resume with eal experiment run --resume {root}"
        ) from exc
    return root


def _load(root: Path) -> tuple[Json, list[Json]]:
    identity_path = root / "identity.json"
    identity = _read(identity_path)
    _check(
        identity_path,
        identity.get("record_hash")
        == digest({k: v for k, v in identity.items() if k != "record_hash"}),
        "identity hash mismatch",
    )
    protocol_path = root / "protocol.json"
    protocol = _read(protocol_path)
    try:
        verify_protocol(protocol)
        verify_implementation(protocol)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            f"{protocol_path}: incompatible snapshot: {exc}. Use the recorded implementation and verified protocol."
        ) from exc
    _check(
        protocol_path,
        identity.get("protocol_hash") == protocol["protocol_hash"],
        "protocol hash differs from identity.json",
    )
    records = []
    orders = []
    for item in protocol["order"]:
        path = unit_path(root, item)
        unit = _read(path)
        expected = _identity(protocol, identity["experiment_id"], item)
        for key, value in expected.items():
            _check(path, key in unit and unit[key] == value, f"{key} mismatch")
        _check(
            path,
            unit.get("record_hash")
            == digest({k: v for k, v in unit.items() if k != "record_hash"}),
            "record hash mismatch",
        )
        attempts = unit["attempts"]
        _check(path, len(attempts) <= protocol["max_attempts"], "attempt budget exceeded")
        for index, attempt in enumerate(attempts, start=1):
            _check(path, attempt["attempt_index"] == index, "attempt index mismatch")
            if attempt["raw_response"] is not None:
                _check(
                    path,
                    attempt["raw_hash"] == digest(attempt["raw_response"]),
                    "raw response hash mismatch",
                )
            orders.append(attempt["actual_order"])
        records.append(unit)
    _check(
        root / "units",
        sorted(orders) == list(range(1, len(orders) + 1)),
        "actual attempt order is incomplete or duplicated",
    )
    return protocol, records


def _parse(raw: Raw, case_id: str) -> tuple[str, AuditOutput | None, str | None]:
    if not isinstance(raw, dict):
        return "schema_invalid", None, "Response body was not a JSON object."
    if raw.get("status") == "incomplete":
        details = raw.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else "unspecified"
        return ("refusal" if reason == "content_filter" else "truncated"), None, str(reason)
    if raw.get("status") == "failed" or raw.get("error"):
        return "api_error", None, str(raw.get("error") or "Provider reported failure.")
    if raw.get("status") != "completed":
        return "schema_invalid", None, "Expected a completed Responses API message."
    fragments = []
    for part in output_parts(raw):
        if part.get("type") == "refusal":
            return "refusal", None, str(part.get("refusal") or "Provider refused.")
        if part.get("type") == "output_text" and isinstance(part.get("text"), str):
            fragments.append(part["text"])
    try:
        audit = AuditOutput.model_validate_json("".join(fragments))
    except ValidationError:
        # Pydantic releases can report different first errors for identical bytes.
        # Keep the replay field stable. The full generated text is in the raw receipt.
        return (
            "schema_invalid",
            None,
            "Model output failed AuditOutput validation. Inspect the saved response text.",
        )
    pace = audit.goal_analysis.target_pace_seconds_per_km
    if pace is not None and not math.isfinite(pace):
        return "schema_invalid", None, "goal_analysis.target_pace_seconds_per_km must be finite."
    if audit.case_id and audit.case_id != case_id:
        return (
            "schema_invalid",
            None,
            f"Output case_id {audit.case_id!r} differs from request {case_id!r}.",
        )
    audit.case_id = case_id
    return "succeeded", audit, None


def _parsed_fields(protocol: Json, unit: Json) -> Json:
    attempt = unit["attempts"][-1]
    case_id = unit["case_id"]
    status, audit, error = _parse(attempt["raw_response"], case_id)
    parsed = grade = diagnostic = output_hash = None
    if audit is not None:
        case = BenchmarkCase.model_validate(protocol["cases"][case_id])
        derived = DerivedMetrics.model_validate(protocol["derived"][case_id])
        parsed = audit.model_dump(mode="json")
        grade = grade_case(case, audit, derived).model_dump(mode="json")
        diagnostic = diagnostics(case, derived, unit["condition"], audit)
        output_hash = digest(parsed)
    return {
        "status": status,
        "audit": parsed,
        "grade": grade,
        "diagnostics": diagnostic,
        "output_hash": output_hash,
        "error": error,
    }


def _replay(root: Path, protocol: Json, unit: Json) -> bool:
    attempts = unit["attempts"]
    if not attempts or attempts[-1]["raw_response"] is None:
        return False
    fields = _parsed_fields(protocol, unit)
    if attempts[-1]["status"] == "running":
        # Raw receipt was saved before parsing. No new model call is necessary.
        unit.update(fields)
        attempts[-1]["status"] = fields["status"]
        attempts[-1]["error"] = fields["error"]
        return True
    for key, value in fields.items():
        _check(
            unit_path(root, unit),
            unit.get(key) == value,
            f"offline {key} differs from saved result",
        )
    return False


def rebuild(root: Path) -> tuple[Json, list[Json]]:
    """Recompute parsed audits, diagnostics and grades solely from the frozen inputs and receipts.

    Hold locked(root) around multi-file report, review and export operations.
    """
    protocol, records = _load(root)
    for unit in records:
        _replay(root, protocol, unit)
    return protocol, records


def _needs_attempt(unit: Json, maximum: int) -> bool:
    attempts = unit["attempts"]
    if not attempts:
        return True
    last = attempts[-1]
    if len(attempts) >= maximum or last["raw_response"] is not None:
        return False
    return bool(last["retryable"] or last["status"] == "running")


def resume(root: Path) -> None:
    with locked(root):
        protocol, records = _load(root)
        for unit in records:
            if _replay(root, protocol, unit):
                _save(unit, unit_path(root, unit))
        sender = None
        maximum = protocol["max_attempts"]
        if protocol["provider"] == "openai" and any(_needs_attempt(u, maximum) for u in records):
            sender = openai_sender(protocol)
        actual_order = sum(len(u["attempts"]) for u in records)
        for unit in records:
            path = unit_path(root, unit)
            attempts = unit["attempts"]
            while _needs_attempt(unit, maximum):
                if attempts and sender is not None:
                    time.sleep(protocol["retry_delay_seconds"])
                actual_order += 1
                index = len(attempts) + 1
                attempt: Json = {
                    "attempt_index": index,
                    "actual_order": actual_order,
                    "status": "running",
                    "started_at": utc_now().isoformat(),
                    "finished_at": None,
                    "retryable": False,
                    "raw_response": None,
                    "raw_hash": None,
                    "error": None,
                    "request_id": None,
                    "http_status": None,
                    "error_response_body": None,
                    "response_id": None,
                    "response_model": None,
                    "usage": None,
                    "latency_seconds": None,
                }
                attempts.append(attempt)
                unit.update(status="running", error=None)
                _save(unit, path)  # Count the attempt durably before dispatch.
                started = time.perf_counter()
                request_id: str | None
                try:
                    if sender is None:
                        raw, request_id = fixture_response(
                            unit["case_id"], unit["condition"], unit["repeat_index"], index
                        )
                    else:
                        raw, request_id = sender(
                            protocol["requests"][unit["case_id"]][unit["condition"]]
                        )
                except CallError as exc:
                    attempt.update(
                        status="api_error",
                        error=str(exc),
                        retryable=exc.retryable,
                        request_id=exc.request_id,
                        http_status=exc.http_status,
                        error_response_body=exc.response_body,
                    )
                    unit.update(
                        status="pending" if exc.retryable and index < maximum else "api_error",
                        error=str(exc),
                    )
                else:
                    body = raw if isinstance(raw, dict) else {}
                    usage = body.get("usage")
                    tokens = {
                        key: usage[key]
                        for key in ("input_tokens", "output_tokens", "total_tokens")
                        if isinstance(usage, dict)
                        and type(usage.get(key)) is int
                        and usage[key] >= 0
                    }
                    attempt.update(
                        raw_response=raw,
                        raw_hash=digest(raw),
                        request_id=request_id,
                        response_id=body.get("id"),
                        response_model=body.get("model")
                        if isinstance(body.get("model"), str)
                        else None,
                        usage=tokens or None,
                    )
                attempt.update(
                    finished_at=utc_now().isoformat(), latency_seconds=time.perf_counter() - started
                )
                _save(unit, path)  # A crash in grading resumes offline from this receipt.
                if _replay(root, protocol, unit):
                    _save(unit, path)
            if unit["status"] == "running":
                # The coordinator disappeared before a receipt. The provider may have
                # processed the request. Preserve its running journal entry and unknown usage.
                unit.update(
                    status="api_error",
                    error="Interrupted request; outcome and usage unknown. Attempt budget exhausted.",
                )
                _save(unit, path)
