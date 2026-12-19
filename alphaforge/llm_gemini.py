"""Gemini Developer API client for the free-tier deployment (branch deploy/free-tier).

One class, `GeminiChat`, with the same `.invoke(messages)` surface `alphaforge.llm` expects
from a LangChain chat model. It talks to the REST endpoint with httpx (already a dependency)
and walks a chain of models: the free tier gives each model its own small quota (20 requests
a day and 5 a minute on the larger ones), so when one answers 429 the next one is tried and
the exhausted one is skipped until its quota resets. When every model of the chain is cooling
down the call raises `QuotaExhausted`, and the nodes fall back to their deterministic text.

The API key comes from the environment (GEMINI_API_KEY or GOOGLE_API_KEY), never from code.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger("alphaforge.llm.gemini")

API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_TIMEOUT_S = 300.0  # a slow answer is kept: a timeout would waste a daily request
# Thinking tokens count against the output budget on the current models, so the budget is
# kept well above the size of our largest JSON reply.
MIN_OUTPUT_TOKENS = 12000
# When every model of the chain is pausing for a short reason (503 overload, per-minute limit),
# the call waits for the soonest one instead of failing, up to MAX_WAIT_S in total. A pause
# longer than SHORT_PAUSE_S is a daily quota: no point waiting, the caller falls back.
SHORT_PAUSE_S = 75.0
MAX_WAIT_S = float(os.getenv("AF_GEMINI_MAX_WAIT_S", "150"))

_cooldown_until: dict[str, float] = {}
_lock = threading.Lock()


class QuotaExhausted(RuntimeError):
    """Every model of the chain is rate limited (free-tier quota) or unavailable."""


@dataclass
class GeminiReply:
    content: str
    model: str
    usage_metadata: dict[str, int] = field(default_factory=dict)


def api_key() -> str | None:
    return os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or None


def _seconds_to_quota_reset(now: dt.datetime | None = None) -> float:
    """Daily quotas reset at midnight Pacific time; 08:00 UTC is used (exact in winter, one
    hour late in summer, which only delays the retry)."""
    now = now or dt.datetime.now(dt.UTC)
    reset = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if reset <= now:
        reset += dt.timedelta(days=1)
    return (reset - now).total_seconds()


def cooldown_seconds(status: int, payload: dict[str, Any] | None) -> float:
    """How long to skip a model after an error answer."""
    if status == 404:
        return 24 * 3600.0  # the model id is not served to this key
    if status != 429:
        return 30.0  # 5xx, overloaded
    err = (payload or {}).get("error") or {}
    details = err.get("details") or []
    quota_ids = [
        str(v.get("quotaId", ""))
        for d in details
        if str(d.get("@type", "")).endswith("QuotaFailure")
        for v in d.get("violations") or []
    ]
    message = str(err.get("message", ""))
    if any("PerDay" in q for q in quota_ids) or "per day" in message.lower():
        return _seconds_to_quota_reset()
    for d in details:
        if str(d.get("@type", "")).endswith("RetryInfo"):
            try:
                return float(str(d.get("retryDelay", "")).rstrip("s")) + 1.0
            except ValueError:
                break
    return 60.0


def _set_cooldown(model: str, seconds: float) -> None:
    with _lock:
        _cooldown_until[model] = time.time() + seconds


def _cooling(model: str) -> bool:
    with _lock:
        return _cooldown_until.get(model, 0.0) > time.time()


def _soonest_available(models: list[str]) -> float | None:
    """Seconds until the first cooling model of `models` is tried again (None if none is cooling)."""
    now = time.time()
    with _lock:
        waits = [_cooldown_until[m] - now for m in models if _cooldown_until.get(m, 0.0) > now]
    return min(waits) if waits else None


def reset_cooldowns() -> None:
    """Forget every cooldown (tests)."""
    with _lock:
        _cooldown_until.clear()


def quota_status(models: list[str]) -> dict[str, int]:
    """Seconds left before each cooling model is tried again (0 = available)."""
    now = time.time()
    with _lock:
        return {m: max(0, int(_cooldown_until.get(m, 0.0) - now)) for m in models}


def build_body(
    messages: list[tuple[str, str]], max_tokens: int, json_mode: bool, thinking: str | None = "low"
) -> dict[str, Any]:
    system = "\n\n".join(text for role, text in messages if role == "system")
    contents = [
        {"role": "model" if role in ("ai", "assistant", "model") else "user", "parts": [{"text": text}]}
        for role, text in messages
        if role != "system"
    ]
    config: dict[str, Any] = {"maxOutputTokens": max(int(max_tokens), MIN_OUTPUT_TOKENS)}
    if json_mode:
        config["responseMimeType"] = "application/json"
    # Thinking level chosen per kind in alphaforge.config (None or "off" leaves the model default).
    level = (thinking or "").strip().lower()
    if level and level != "off":
        config["thinkingConfig"] = {"thinkingLevel": level}
    body: dict[str, Any] = {"contents": contents, "generationConfig": config}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    return body


def parse_reply(payload: dict[str, Any], model: str) -> GeminiReply:
    candidates = payload.get("candidates") or []
    if not candidates:
        reason = (payload.get("promptFeedback") or {}).get("blockReason", "no candidates")
        raise RuntimeError(f"Gemini returned no answer ({reason})")
    parts = ((candidates[0].get("content") or {}).get("parts")) or []
    text = "".join(str(p.get("text", "")) for p in parts if not p.get("thought"))
    if not text.strip():
        raise RuntimeError(f"Gemini returned an empty answer (finishReason={candidates[0].get('finishReason')})")
    usage = payload.get("usageMetadata") or {}
    return GeminiReply(
        content=text,
        model=model,
        usage_metadata={
            "input_tokens": int(usage.get("promptTokenCount", 0) or 0),
            "output_tokens": int(usage.get("candidatesTokenCount", 0) or 0)
            + int(usage.get("thoughtsTokenCount", 0) or 0),
        },
    )


class GeminiChat:
    """Chat model over a fallback chain of Gemini models. `client` is injectable for tests."""

    def __init__(
        self,
        models: list[str],
        *,
        max_tokens: int = MIN_OUTPUT_TOKENS,
        key: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        json_mode: bool = True,
        thinking: str | None = "low",
        client: httpx.Client | None = None,
    ) -> None:
        if not models:
            raise ValueError("GeminiChat needs at least one model id")
        self.models = list(models)
        self.model = self.models[0]
        self.max_tokens = max_tokens
        self.json_mode = json_mode
        self.thinking = thinking
        self._key = key
        self._client = client or httpx.Client(timeout=timeout_s)

    def invoke(self, messages: list[tuple[str, str]]) -> GeminiReply:
        key = self._key or api_key()
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        body = build_body(messages, self.max_tokens, self.json_mode, self.thinking)
        waited = 0.0
        while True:
            try:
                return self._try_chain(body, messages, key)
            except QuotaExhausted:
                pause = _soonest_available(self.models)
                if pause is None or pause > SHORT_PAUSE_S or waited + pause > MAX_WAIT_S:
                    raise
                log.warning("gemini: every model is pausing, waiting %.0fs before another try", pause)
                time.sleep(pause + 0.5)
                waited += pause + 0.5

    def _try_chain(self, body: dict[str, Any], messages: list[tuple[str, str]], key: str) -> GeminiReply:
        """One pass over the chain, skipping the models that are cooling down."""
        last = "every model is cooling down"
        for model in self.models:
            if _cooling(model):
                continue
            try:
                resp = self._client.post(
                    f"{API_ROOT}/models/{model}:generateContent",
                    headers={"x-goog-api-key": key},
                    json=body,
                )
            except httpx.HTTPError as exc:
                last = f"{model}: {type(exc).__name__}"
                log.warning("gemini %s transport error: %s", model, type(exc).__name__)
                continue
            if resp.status_code == 200:
                return parse_reply(resp.json(), model)
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            message = str(((payload or {}).get("error") or {}).get("message", ""))[:200]
            if resp.status_code in (404, 429) or resp.status_code >= 500:
                wait = cooldown_seconds(resp.status_code, payload)
                _set_cooldown(model, wait)
                last = f"{model}: HTTP {resp.status_code}"
                log.warning("gemini %s -> HTTP %d, skipped for %ds (%s)", model, resp.status_code, int(wait), message)
                continue
            if resp.status_code == 400 and "thinkingConfig" in body["generationConfig"] and "think" in message.lower():
                # this model does not take the requested thinking level: once more with its default
                plain = build_body(messages, self.max_tokens, self.json_mode, None)
                retry = self._client.post(
                    f"{API_ROOT}/models/{model}:generateContent", headers={"x-goog-api-key": key}, json=plain
                )
                if retry.status_code == 200:
                    return parse_reply(retry.json(), model)
            # 400 (bad request), 401/403 (key): the next model would fail the same way
            raise RuntimeError(f"Gemini {model} refused the request: HTTP {resp.status_code} {message}")
        raise QuotaExhausted(f"no Gemini model available ({last})")
