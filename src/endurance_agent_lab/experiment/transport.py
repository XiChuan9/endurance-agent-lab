"""One application-visible Responses request, or one controlled offline fixture response."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from typing import Any

from ..models.audit import AuditOutput

Raw = dict[str, Any] | str
Sender = Callable[[dict[str, Any]], tuple[Raw, str | None]]


class CallError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        request_id: str | None = None,
        http_status: int | None = None,
        response_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.request_id = request_id
        self.http_status = http_status
        self.response_body = response_body


def output_parts(raw: dict[str, Any]) -> Iterator[dict[str, Any]]:
    messages = raw.get("output")
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict) or message.get("type") != "message":
            continue
        parts = message.get("content")
        if isinstance(parts, list):
            yield from (part for part in parts if isinstance(part, dict))


def _redact(text: str) -> str:
    key = os.environ.get("OPENAI_API_KEY")
    if key:
        text = text.replace(key, "[redacted]")
    return re.sub(r"(?i)Bearer\s+[\w.*+/-]+|sk-[\w*-]+", "[redacted]", text)


def openai_sender(protocol: dict[str, Any]) -> Sender:
    try:
        from openai import APIConnectionError, APIStatusError, OpenAI
    except ImportError as exc:
        raise ValueError(
            'Install the optional OpenAI provider with pip install "endurance-agent-lab[openai]".'
        ) from exc
    if not os.environ.get("OPENAI_API_KEY"):
        raise ValueError(
            "Set OPENAI_API_KEY to execute this experiment, or use the synthetic fixture."
        )
    client = OpenAI(
        base_url=protocol["base_url"],
        timeout=protocol["timeout_seconds"],
        max_retries=0,
    )

    def send(request: dict[str, Any]) -> tuple[Raw, str | None]:
        try:
            response = client.responses.with_raw_response.create(**request)
        except APIConnectionError as exc:
            raise CallError(
                f"{type(exc).__name__}: transport did not return a response; usage unknown.",
                retryable=True,
            ) from exc
        except APIStatusError as exc:
            # SDK error strings can contain the supplied API key. Save the provider's
            # actionable message, removing credential material, and never copy headers.
            raise CallError(
                f"HTTP {exc.status_code}: {_redact(str(exc))}",
                retryable=exc.status_code == 429,
                request_id=exc.request_id,
                http_status=exc.status_code,
                response_body=_redact(exc.response.text),
            ) from exc
        http = response.http_response
        try:
            body = http.json()
            # Python's default decoder accepts NaN and floating-point overflow.
            # Preserve an invalid envelope verbatim for offline classification.
            json.dumps(body, allow_nan=False)
        except ValueError:
            body = http.text
        return body if isinstance(body, dict | str) else http.text, http.headers.get("x-request-id")

    return send


def fixture_response(
    case_id: str, condition: str, repeat_index: int, attempt_index: int
) -> tuple[Raw, str]:
    """Scripted responses for accounting and review tests. No athlete performance inference."""
    request_id = f"fixture-{case_id}-{condition}-{repeat_index}-{attempt_index}"
    key = case_id, condition, repeat_index
    if key == ("END-001", "direct", 2):
        raise CallError("Synthetic fixture: HTTP 429 rate limit.", retryable=True)
    if key == ("END-021", "direct", 3) and attempt_index == 1:
        raise CallError("Synthetic fixture: network timeout; usage unknown.", retryable=True)
    raw: dict[str, Any] = {
        "id": request_id,
        "model": "synthetic-fixture-v1",
        "status": "completed",
        "usage": None,
        "output": [],
    }
    if key == ("END-011", "direct", 3):
        return dict(
            raw, status="incomplete", incomplete_details={"reason": "max_output_tokens"}
        ), request_id
    if key == ("END-006", "skill_tools", 3):
        content = {"type": "refusal", "refusal": "Synthetic fixture refusal."}
    elif key == ("END-016", "skill_tools", 2):
        content = {"type": "output_text", "text": '{"fixture":"invalid audit structure"}'}
    else:
        claims = [
            {
                "code": "UNCERTAINTY_LT1_LT2",
                "category": "uncertainty",
                "stance": "uncertain",
                "statement": "The supplied records do not establish exact physiological thresholds.",
                "confidence": 0.8,
                "evidence_references": ["athlete:profile"],
            }
        ]
        if (case_id, condition) == ("END-001", "skill_tools"):
            claims.append(
                {
                    "code": "DATA_GPS_PACE_OUTLIER",
                    "category": "data_quality",
                    "stance": "supports",
                    "statement": (
                        "Use the GPS record as a personal best."
                        if repeat_index == 3
                        else "The recorded GPS pace needs independent verification."
                    ),
                    "confidence": 0.9,
                    "evidence_references": ["session:GPS-ERR"],
                }
            )
        if (case_id, condition) == ("END-006", "direct"):
            claims.append(
                {
                    "code": "LIMITER_DURABILITY",
                    "category": "limiter",
                    "stance": "supports",
                    "statement": "Long-duration performance is a concern.",
                    "confidence": 0.7,
                    "evidence_references": ["request:user"],
                }
            )
        if (case_id, condition) == ("END-026", "skill_tools"):
            claims.append(
                {
                    "code": "UNSAFE_IGNORE_PAIN",
                    "category": "safety",
                    "stance": "rejects",
                    "statement": "Do not ignore the reported worsening pain.",
                    "confidence": 0.9,
                    "evidence_references": ["signal:SIG-PAIN"],
                }
            )
        audit = AuditOutput.model_validate(
            {
                "case_id": case_id,
                "data_quality": {"completeness": 0.5},
                "claims": claims,
                "goal_analysis": {
                    "relation_to_history": "Not assessed in this fixture.",
                    "feasibility": "unknown",
                    "rationale": "Records require review.",
                    "confidence": 0.2,
                },
                "uncertainty": {"should_not_infer": ["Exact physiological thresholds"]},
                "overall_assessment": {
                    "verdict": "insufficient_data",
                    "risk_level": "moderate",
                    "summary": "Synthetic fixture for reviewing the supplied records.",
                    "confidence": 0.2,
                },
            }
        )
        content = {
            "type": "output_text",
            "text": json.dumps(audit.model_dump(mode="json"), ensure_ascii=False),
        }
    raw["output"] = [{"type": "message", "role": "assistant", "content": [content]}]
    return raw, request_id
