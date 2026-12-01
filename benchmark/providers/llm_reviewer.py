"""Genuine API-backed LLM pull-request reviewer adapters (BYOK)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import time
from typing import Any, Callable
import httpx

from benchmark.models import (
    AttemptStatus,
    ExtractedFinding,
    IsolatedReviewInput,
    ReviewAttempt,
    utc_now_iso,
)
from benchmark.providers.base import (
    AttemptContext,
    ProviderReadiness,
    QuotaExceededError,
    ReviewerProvider,
    TransientProviderError,
    build_base_attempt,
    format_isolated_review_prompt,
    normalize_line_number,
    redact_secrets,
    run_with_retries,
)


@dataclass(frozen=True)
class LLMBackendSpec:
    provider_name: str
    dialect: str  # "openai_compatible", "anthropic", "gemini"
    api_url: str
    env_key: str
    default_model: str
    model_env_var: str


LLM_BACKEND_SPECS: dict[str, LLMBackendSpec] = {
    "openai_reviewer": LLMBackendSpec(
        provider_name="openai_reviewer",
        dialect="openai_compatible",
        api_url="https://api.openai.com/v1/chat/completions",
        env_key="OPENAI_API_KEY",
        default_model="gpt-4o-mini",
        model_env_var="OPENAI_REVIEW_MODEL",
    ),
    "groq_reviewer": LLMBackendSpec(
        provider_name="groq_reviewer",
        dialect="openai_compatible",
        api_url="https://api.groq.com/openai/v1/chat/completions",
        env_key="GROQ_API_KEY",
        default_model="llama-3.3-70b-versatile",
        model_env_var="GROQ_REVIEW_MODEL",
    ),
    "anthropic_reviewer": LLMBackendSpec(
        provider_name="anthropic_reviewer",
        dialect="anthropic",
        api_url="https://api.anthropic.com/v1/messages",
        env_key="ANTHROPIC_API_KEY",
        default_model="claude-3-5-haiku-latest",
        model_env_var="ANTHROPIC_REVIEW_MODEL",
    ),
    "gemini_reviewer": LLMBackendSpec(
        provider_name="gemini_reviewer",
        dialect="gemini",
        api_url="https://generativelanguage.googleapis.com/v1beta/models",
        env_key="GEMINI_API_KEY",
        default_model="gemini-2.5-flash",
        model_env_var="GEMINI_REVIEW_MODEL",
    ),
}


def parse_structured_findings(text: str, prefix: str) -> list[ExtractedFinding]:
    """Parse structured JSON findings from model output, falling back to plain-text capture."""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    candidate = fence.group(1) if fence else cleaned
    try:
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise TypeError("Expected JSON object")
        raw_findings = parsed.get("findings", [])
        if not isinstance(raw_findings, list):
            raise TypeError("Expected 'findings' list")
        out: list[ExtractedFinding] = []
        for idx, item in enumerate(raw_findings, start=1):
            if not isinstance(item, dict):
                continue
            summary = str(item.get("summary") or item.get("details") or "").strip()
            details = str(item.get("details") or summary).strip()
            if not summary:
                continue
            out.append(
                ExtractedFinding(
                    finding_id=f"{prefix}-{idx}",
                    file_path=item.get("file_path") or item.get("file"),
                    line=normalize_line_number(item.get("line")),
                    severity=str(item.get("severity") or "medium"),
                    summary=summary[:180],
                    raw_text=details,
                )
            )
        return out
    except (json.JSONDecodeError, AttributeError, TypeError):
        if not cleaned:
            return []
        return [
            ExtractedFinding(
                finding_id=f"{prefix}-1",
                file_path=None,
                line=None,
                severity="comment",
                summary=cleaned.splitlines()[0][:180],
                raw_text=cleaned,
            )
        ]


class LLMAPIReviewerProvider(ReviewerProvider):
    """Real HTTP API reviewer using isolated prompts (no mock outputs)."""

    integration_type = "api_byok"

    def __init__(
        self,
        spec: LLMBackendSpec,
        api_key: str | None = None,
        model: str | None = None,
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.spec = spec
        self.name = spec.provider_name
        self._api_key = api_key if api_key is not None else os.environ.get(spec.env_key, "")
        self._model = model or os.environ.get(spec.model_env_var) or spec.default_model
        self._client = client
        self._sleep = sleep_fn

    def check_readiness(self) -> ProviderReadiness:
        if not self._api_key:
            return ProviderReadiness(
                provider=self.name,
                ready=False,
                integration_type=self.integration_type,
                summary=f"Missing {self.spec.env_key} environment variable.",
                setup_steps=[f"Export {self.spec.env_key} to run {self.name} ({self._model})."],
                detected_model_or_plan=self._model,
            )
        return ProviderReadiness(
            provider=self.name,
            ready=True,
            integration_type=self.integration_type,
            summary=f"API key configured for {self._model}.",
            setup_steps=[],
            detected_model_or_plan=self._model,
        )

    def _invoke_api(self, client: httpx.Client, prompt: str, timeout: int) -> tuple[dict[str, Any], str]:
        try:
            if self.spec.dialect == "openai_compatible":
                resp = client.post(
                    self.spec.api_url,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={
                        "model": self._model,
                        "temperature": 0.0,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                    timeout=float(timeout),
                )
            elif self.spec.dialect == "anthropic":
                resp = client.post(
                    self.spec.api_url,
                    headers={
                        "x-api-key": self._api_key,
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": self._model,
                        "max_tokens": 1500,
                        "temperature": 0.0,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                    timeout=float(timeout),
                )
            elif self.spec.dialect == "gemini":
                url = f"{self.spec.api_url}/{self._model}:generateContent"
                resp = client.post(
                    url,
                    headers={"x-goog-api-key": self._api_key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.0},
                    },
                    timeout=float(timeout),
                )
            else:
                raise ValueError(f"Unsupported dialect: {self.spec.dialect}")
        except httpx.TimeoutException as exc:
            raise TimeoutError(
                redact_secrets(f"{self.name} timed out after {timeout}s: {exc}", [self._api_key])
            ) from exc
        except httpx.HTTPError as exc:
            raise TransientProviderError(
                redact_secrets(f"HTTP error: {exc}", [self._api_key])
            ) from exc

        if resp.status_code in (500, 502, 503, 504):
            raise TransientProviderError(
                redact_secrets(f"Upstream {resp.status_code}: {resp.text[:200]}", [self._api_key])
            )
        if resp.status_code == 429:
            low = resp.text.lower()
            if "insufficient_quota" in low or "quota" in low or "billing" in low:
                raise QuotaExceededError(
                    f"{self.name} quota exhausted",
                    {"status": 429, "body": redact_secrets(resp.text[:300], [self._api_key])},
                )
            raise TransientProviderError(f"{self.name} HTTP 429 rate limited")
        if resp.status_code in (401, 402, 403):
            raise QuotaExceededError(
                f"{self.name} auth/billing error ({resp.status_code})",
                {"status": resp.status_code, "body": redact_secrets(resp.text[:300], [self._api_key])},
            )
        if resp.status_code >= 400:
            raise RuntimeError(
                redact_secrets(f"{self.name} HTTP {resp.status_code}: {resp.text[:300]}", [self._api_key])
            )
        payload = resp.json()
        text = self._extract_response_text(payload)
        return payload, text

    def _extract_response_text(self, payload: dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            raise RuntimeError(f"{self.name} returned non-object JSON payload.")

        reason_parts: list[str] = []
        if self.spec.dialect == "openai_compatible":
            choices = payload.get("choices") or []
            if not isinstance(choices, list) or not choices:
                raise RuntimeError(f"{self.name} returned no choices.")
            first = choices[0] or {}
            msg = first.get("message") or {}
            if first.get("finish_reason"):
                reason_parts.append(f"finish_reason={first['finish_reason']}")
            if msg.get("refusal"):
                reason_parts.append(f"refusal={msg['refusal']}")
            raw_content = msg.get("content")
            text = raw_content if isinstance(raw_content, str) else ""
        elif self.spec.dialect == "anthropic":
            if payload.get("stop_reason"):
                reason_parts.append(f"stop_reason={payload['stop_reason']}")
            blocks = payload.get("content") or []
            text = "".join(
                str(b.get("text", ""))
                for b in blocks
                if isinstance(b, dict) and b.get("type", "text") == "text"
            )
        else:
            prompt_fb = payload.get("promptFeedback") or {}
            if prompt_fb.get("blockReason"):
                reason_parts.append(f"blockReason={prompt_fb['blockReason']}")
            candidates = payload.get("candidates") or []
            if not isinstance(candidates, list) or not candidates:
                detail = f" ({', '.join(reason_parts)})" if reason_parts else ""
                raise RuntimeError(f"{self.name} returned no candidates{detail}.")
            first = candidates[0] or {}
            if first.get("finishReason"):
                reason_parts.append(f"finishReason={first['finishReason']}")
            parts = (first.get("content") or {}).get("parts") or []
            text = "".join(
                str(p.get("text", ""))
                for p in parts
                if isinstance(p, dict)
            )

        if not text.strip():
            detail = f" ({', '.join(reason_parts)})" if reason_parts else ""
            raise RuntimeError(f"{self.name} returned empty response content{detail}.")
        return text

    def run_review(self, review_input: IsolatedReviewInput, ctx: AttemptContext) -> ReviewAttempt:
        readiness = self.check_readiness()
        attempt = build_base_attempt(
            provider=self.name,
            review_input=review_input,
            ctx=ctx,
            trigger=self.integration_type,
            pr_ref=f"api:{self._model}",
            model_or_plan=self._model,
        )
        if not readiness.ready:
            attempt.status = AttemptStatus.PENDING_MANUAL_SETUP
            attempt.error = "; ".join(readiness.setup_steps)
            attempt.completed_at = utc_now_iso()
            return attempt

        prompt = format_isolated_review_prompt(review_input)

        def _execute() -> tuple[dict[str, Any], str]:
            if self._client is not None:
                return self._invoke_api(self._client, prompt, ctx.timeout_seconds)
            with httpx.Client() as client:
                return self._invoke_api(client, prompt, ctx.timeout_seconds)

        try:
            (payload, text), retries = run_with_retries(_execute, ctx.retry_policy, sleep_fn=self._sleep)
            attempt.retry_count = retries
            attempt.raw_response = {"model": self._model, "response": payload, "text": text}
            attempt.findings = parse_structured_findings(text, prefix=self.name)
            attempt.status = AttemptStatus.COMPLETED
            attempt.completed_at = utc_now_iso()
        except QuotaExceededError as exc:
            attempt.status = AttemptStatus.QUOTA_STOPPED
            attempt.error = redact_secrets(str(exc), [self._api_key])
            attempt.quota_info = exc.quota_info
            attempt.completed_at = utc_now_iso()
        except TimeoutError as exc:
            attempt.status = AttemptStatus.TIMED_OUT
            attempt.error = redact_secrets(str(exc), [self._api_key])
            attempt.completed_at = utc_now_iso()
        except Exception as exc:
            attempt.status = AttemptStatus.FAILED
            attempt.error = redact_secrets(str(exc), [self._api_key])
            attempt.completed_at = utc_now_iso()

        return attempt
