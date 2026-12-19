"""LLM access for the agent nodes (PRD 2): Amazon Bedrock, or Gemini on the free-tier deployment.

Credentials come from the standard AWS environment (env vars or AWS_PROFILE), never from code.
Model ids and region come from `alphaforge.config`.

Sonnet 5.5 rejects forced `tool_choice`, so structured output is done in the prompt and
validated with Pydantic here, with one repair retry.

Tests and the e2e suite can inject canned replies with `set_llm_override(fn)`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from alphaforge import config

log = logging.getLogger("alphaforge.llm")

ModelKind = Literal["main", "fast", "review"]
Messages = list[tuple[str, str]]
# fn(messages, kind) -> raw reply text. `messages` is [("system", ...), ("human", ...)] and, on a
# repair turn, also the previous ("ai", ...) reply and a new ("human", ...) correction.
Override = Callable[[Messages, str], str]

MAX_OUTPUT_TOKENS = 4096
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_override: Override | None = None

# ContextVar accumulator for LLM node token usage, calls and latency tracking (PRD 2, O-6)
_usage_accumulator: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "usage_accumulator", default=None
)


def get_llm_accumulator() -> list[dict[str, Any]] | None:
    """Return the current context accumulator if active."""
    return _usage_accumulator.get()


@contextmanager
def track_llm_usage() -> Iterator[list[dict[str, Any]]]:
    """Context manager to record LLM calls within a scope (e.g. inside @traced node)."""
    acc: list[dict[str, Any]] = []
    token = _usage_accumulator.set(acc)
    try:
        yield acc
    finally:
        _usage_accumulator.reset(token)


class LLMError(RuntimeError):
    """The model did not return usable JSON after the repair retry, or the call failed."""


def set_llm_override(fn: Override | None) -> None:
    """Route every `call_json` to `fn` instead of Bedrock. Pass None to restore Bedrock."""
    global _override
    _override = fn


@contextmanager
def llm_override(fn: Override) -> Iterator[None]:
    previous = _override
    set_llm_override(fn)
    try:
        yield
    finally:
        set_llm_override(previous)


def provider() -> str:
    return config.LLM_PROVIDER


def model_chain(kind: ModelKind) -> list[str]:
    """Model ids tried in order for `kind` (one id on Bedrock, a fallback chain on Gemini)."""
    if kind not in ("main", "fast", "review"):
        raise ValueError(f"unknown model kind {kind!r}; use 'main', 'fast' or 'review'")
    if provider() == "gemini":
        return {"main": config.GEMINI_MAIN, "fast": config.GEMINI_FAST, "review": config.GEMINI_REVIEW}[kind]
    return [{"main": config.MODEL_MAIN, "fast": config.MODEL_FAST, "review": config.MODEL_REVIEW}[kind]]


def model_id(kind: ModelKind) -> str:
    """The first-choice model id for `kind`."""
    return model_chain(kind)[0]


@lru_cache(maxsize=4)
def get_llm(kind: ModelKind = "main"):
    """The cached chat model for `kind` on the configured provider (AF_LLM_PROVIDER)."""
    return make_llm(kind)


def make_llm(kind: ModelKind = "main", max_tokens: int = MAX_OUTPUT_TOKENS, thinking: str | None = None):
    """A new chat model for `kind` with its own output budget.

    bedrock: ChatBedrockConverse ('main' = Sonnet, 'fast' = Haiku, 'review' = Opus).
    gemini:  GeminiChat over the kind's fallback chain (free tier, see llm_gemini.py).
    """
    if provider() == "gemini":
        from alphaforge.llm_gemini import GeminiChat

        return GeminiChat(
            model_chain(kind),
            max_tokens=max_tokens,
            thinking=thinking or config.GEMINI_THINKING.get(kind, "low"),
            timeout_s=config.GEMINI_TIMEOUT_S.get(kind, 300.0),
        )
    from langchain_aws import ChatBedrockConverse  # lazy: keeps imports cheap in unit tests

    return ChatBedrockConverse(
        model=model_id(kind),
        region_name=config.AWS_REGION,
        max_tokens=max_tokens,
    )


def node_llm(kind: ModelKind = "main", *, max_tokens: int = MAX_OUTPUT_TOKENS, thinking: str | None = None):
    """A client of its own for a node (own output budget or thinking level), or None when calls
    are routed to an override or disabled, so `call_json(llm=None)` keeps its usual behaviour."""
    if _override is not None or os.getenv("AF_LLM_OFFLINE") == "1":
        return None
    return make_llm(kind, max_tokens, thinking)


def _text_of(message: Any) -> str:
    """Plain text of a LangChain message, whether `content` is a string or a list of blocks."""
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type", "text") == "text":
            parts.append(str(block.get("text", "")))
    return "".join(parts)


def extract_json(text: str) -> Any:
    """Parse the first JSON object in `text`, tolerating code fences and surrounding prose."""
    candidates = [text.strip()]
    candidates += [m.strip() for m in _FENCE_RE.findall(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    last_error: Exception | None = None
    for cand in candidates:
        try:
            return json.loads(cand)
        except json.JSONDecodeError as exc:
            last_error = exc
    raise ValueError(f"no valid JSON found: {last_error}")


def schema_hint(schema: type[BaseModel]) -> str:
    return json.dumps(schema.model_json_schema(), ensure_ascii=False)


def _call(llm: Any, messages: Messages, kind: str) -> str:
    """One model call. Logs model id, latency and token usage, and feeds the accumulator."""
    acc = _usage_accumulator.get()
    if llm is None and _override is not None:
        started = time.perf_counter()
        text = _override(messages, kind)
        latency_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        log.info("llm override kind=%s latency_ms=%d", kind, latency_ms)
        if acc is not None:
            acc.append({
                "model": model_id(kind),
                "calls": 1,
                "input_tokens": 0,
                "output_tokens": 0,
                "latency_ms": latency_ms,
            })
        return text
    if llm is None:
        if os.getenv("AF_LLM_OFFLINE") == "1":
            raise LLMError("LLM calls are disabled (AF_LLM_OFFLINE=1)")
        llm = get_llm(kind)  # type: ignore[arg-type]
    started = time.perf_counter()
    msg = llm.invoke(messages)
    latency_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
    usage = getattr(msg, "usage_metadata", None) or {}
    in_tok = int(usage.get("input_tokens", 0) or 0)
    out_tok = int(usage.get("output_tokens", 0) or 0)
    # the reply names the model that answered when the client walks a fallback chain
    mid = getattr(msg, "model", None) or getattr(llm, "model_id", None) or getattr(llm, "model", None) or model_id(kind)
    log.info(
        "llm call model=%s kind=%s latency_ms=%d input_tokens=%s output_tokens=%s",
        mid,
        kind,
        latency_ms,
        usage.get("input_tokens", "?"),
        usage.get("output_tokens", "?"),
    )
    if acc is not None:
        acc.append({
            "model": str(mid),
            "calls": 1,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "latency_ms": latency_ms,
        })
    return _text_of(msg)


_invoke = _call


def call_json[T: BaseModel](
    prompt: str,
    schema: type[T],
    *,
    kind: ModelKind = "main",
    system: str | None = None,
    llm: Any = None,
) -> T:
    """Ask the model for a JSON object and return it validated against `schema`.

    One repair retry: the model is shown its own reply and the validation error. Raises
    LLMError if the second attempt also fails. `llm` (a LangChain-style object with
    `.invoke`) is injectable for tests; so is the global `set_llm_override`.
    """
    instructions = (
        "Reply with a single JSON object that matches this JSON schema. "
        "No prose, no code fences.\n" + schema_hint(schema)
    )
    messages: Messages = [
        ("system", f"{system}\n\n{instructions}" if system else instructions),
        ("human", prompt),
    ]
    error = ""
    for attempt in range(2):
        try:
            reply = _call(llm, messages, kind)
        except LLMError:
            raise
        except Exception as exc:  # network, throttling, ExpiredToken, access denied
            raise LLMError(f"model call failed: {type(exc).__name__}: {exc}") from exc
        try:
            return schema.model_validate(extract_json(reply))
        except (ValueError, ValidationError) as exc:
            error = str(exc)
            if attempt == 0:
                messages += [
                    ("ai", reply),
                    (
                        "human",
                        "Your reply was not valid. Fix it and reply with the corrected JSON "
                        f"object only. Error: {error[:1500]}",
                    ),
                ]
    raise LLMError(f"invalid JSON after one repair attempt: {error[:500]}")


def draft_notes(target, evidence, profile=None, *, llm_client=None):
    """Draft verified LLM notes for scenarios (re-exported from alphaforge.nodes.notes)."""
    from alphaforge.nodes.notes import draft_notes as _draft_notes

    return _draft_notes(target, evidence, profile, llm_client=llm_client)

