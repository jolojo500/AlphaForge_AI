"""Free-tier deployment: Gemini client with a model fallback chain (no network: MockTransport)."""

import json

import httpx
import pytest
from pydantic import BaseModel

from alphaforge import config, llm, llm_gemini
from alphaforge.llm_gemini import (
    GeminiChat,
    QuotaExhausted,
    build_body,
    cooldown_seconds,
    parse_reply,
)

OK = {
    "candidates": [{"content": {"parts": [{"text": "pensée", "thought": True}, {"text": '{"answer": "non"}'}]}}],
    "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30, "thoughtsTokenCount": 50},
}
PER_MINUTE = {"error": {"code": 429, "message": "quota", "details": [
    {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
     "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},
    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "23s"},
]}}
PER_DAY = {"error": {"code": 429, "message": "quota", "details": [
    {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
     "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
]}}


@pytest.fixture(autouse=True)
def _fresh_cooldowns():
    llm_gemini.reset_cooldowns()
    yield
    llm_gemini.reset_cooldowns()


def _chat(models, handler):
    """A GeminiChat whose HTTP calls go to `handler(model, request) -> (status, json)`."""
    seen = []

    def transport(request: httpx.Request) -> httpx.Response:
        model = request.url.path.split("/models/")[1].split(":")[0]
        seen.append(model)
        status, body = handler(model, request)
        return httpx.Response(status, json=body)

    chat = GeminiChat(models, key="test-key", client=httpx.Client(transport=httpx.MockTransport(transport)))
    return chat, seen


def test_body_maps_roles_system_json_mode_and_thinking():
    body = build_body([("system", "S"), ("human", "Q"), ("ai", "A"), ("human", "fix")], 4096, True, "medium")
    assert body["systemInstruction"] == {"parts": [{"text": "S"}]}
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user"]
    gen = body["generationConfig"]
    assert gen["responseMimeType"] == "application/json"
    assert gen["thinkingConfig"] == {"thinkingLevel": "medium"}
    assert gen["maxOutputTokens"] >= 12000  # thinking tokens count against the output budget
    for level in (None, "off", ""):
        assert "thinkingConfig" not in build_body([("human", "Q")], 4096, False, level)["generationConfig"]


def test_thinking_level_follows_the_kind_and_the_red_team_has_its_own(monkeypatch):
    from alphaforge.nodes import red_team

    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_THINKING", {"fast": "low", "main": "medium", "review": "high"})
    monkeypatch.setattr(config, "GEMINI_THINKING_RED_TEAM", "high")
    monkeypatch.delenv("AF_LLM_OFFLINE", raising=False)
    assert llm.make_llm("fast").thinking == "low"
    assert llm.make_llm("main").thinking == "medium"
    assert llm.make_llm("main", thinking="high").thinking == "high"
    assert red_team._client("main").thinking == "high"
    with llm.llm_override(lambda messages, kind: "{}"):
        assert red_team._client("main") is None  # canned replies keep working
    monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
    assert red_team._client("main") is None  # Bedrock path unchanged


def test_a_model_that_refuses_the_thinking_level_is_asked_again_without_it():
    bodies = []

    def handler(model, request):
        body = json.loads(request.content)
        bodies.append("thinkingConfig" in body["generationConfig"])
        if "thinkingConfig" in body["generationConfig"]:
            return 400, {"error": {"message": "Thinking level high is not supported by this model."}}
        return 200, OK

    chat, seen = _chat(["a"], handler)
    chat.thinking = "high"
    assert chat.invoke([("human", "Q")]).model == "a"
    assert bodies == [True, False] and seen == ["a", "a"]


def test_reply_skips_thought_parts_and_counts_thinking_tokens():
    reply = parse_reply(OK, "gemini-x")
    assert reply.content == '{"answer": "non"}' and reply.model == "gemini-x"
    assert reply.usage_metadata == {"input_tokens": 120, "output_tokens": 80}
    with pytest.raises(RuntimeError):
        parse_reply({"promptFeedback": {"blockReason": "SAFETY"}}, "gemini-x")


def test_rate_limited_model_falls_back_and_is_skipped_until_its_quota_resets():
    chat, seen = _chat(["a", "b"], lambda m, r: (429, PER_MINUTE) if m == "a" else (200, OK))
    assert chat.invoke([("human", "Q")]).model == "b"
    assert chat.invoke([("human", "Q")]).model == "b"
    assert seen == ["a", "b", "b"]  # "a" is cooling down: not asked again
    wait = llm_gemini.quota_status(["a", "b"])
    assert 0 < wait["a"] <= 24 and wait["b"] == 0


def test_cooldown_lengths():
    assert cooldown_seconds(429, PER_MINUTE) == 24.0
    assert 0 < cooldown_seconds(429, PER_DAY) <= 24 * 3600
    assert cooldown_seconds(429, {"error": {"message": "x"}}) == 60.0
    assert cooldown_seconds(503, None) == 30.0
    assert cooldown_seconds(404, None) == 24 * 3600


def test_every_model_exhausted_raises_quota_exhausted_then_stops_calling():
    chat, seen = _chat(["a", "b"], lambda m, r: (429, PER_DAY))
    with pytest.raises(QuotaExhausted):
        chat.invoke([("human", "Q")])
    with pytest.raises(QuotaExhausted):
        chat.invoke([("human", "Q")])
    assert seen == ["a", "b"]  # the second call makes no request at all


def test_bad_request_or_key_is_not_retried_on_the_next_model():
    chat, seen = _chat(["a", "b"], lambda m, r: (400, {"error": {"message": "API key not valid"}}))
    with pytest.raises(RuntimeError, match="HTTP 400"):
        chat.invoke([("human", "Q")])
    assert seen == ["a"]


def test_key_is_sent_as_a_header_never_in_the_url():
    captured = {}

    def handler(model, request):
        captured["url"] = str(request.url)
        captured["key"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content)
        return 200, OK

    chat, _ = _chat(["a"], handler)
    chat.invoke([("system", "S"), ("human", "Q")])
    assert captured["key"] == "test-key" and "test-key" not in captured["url"]
    assert captured["body"]["contents"][0]["parts"][0]["text"] == "Q"


def test_missing_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        GeminiChat(["a"]).invoke([("human", "Q")])


class Verdict(BaseModel):
    answer: str


def test_call_json_works_on_gemini_and_quota_exhaustion_becomes_llm_error(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
    assert llm.model_chain("main") == config.GEMINI_MAIN and llm.model_id("fast") == config.GEMINI_FAST[0]

    chat, _ = _chat(["a", "b"], lambda m, r: (429, PER_MINUTE) if m == "a" else (200, OK))
    with llm.track_llm_usage() as acc:
        out = llm.call_json("Q", Verdict, llm=chat)
    assert out.answer == "non"
    assert acc[0]["model"] == "b" and acc[0]["input_tokens"] == 120  # the model that answered

    dead, _ = _chat(["a"], lambda m, r: (429, PER_DAY))
    with pytest.raises(llm.LLMError):  # nodes catch LLMError and fall back to their templates
        llm.call_json("Q", Verdict, llm=dead)


def test_gemini_runs_are_priced_at_zero_and_bedrock_stays_default(monkeypatch):
    from alphaforge.tracing import lookup_model_pricing

    assert lookup_model_pricing("gemini-4-hydrogen") == {"input_usd_per_1m": 0.0, "output_usd_per_1m": 0.0}
    monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
    assert llm.model_chain("main") == [config.MODEL_MAIN]


def test_a_short_overload_on_every_model_is_waited_out_not_failed(monkeypatch):
    """503 on the whole chain used to turn the run into template text. The call now waits for
    the soonest model and tries again."""
    slept = []
    monkeypatch.setattr(llm_gemini.time, "sleep", lambda s: (slept.append(s), llm_gemini.reset_cooldowns()))
    state = {"round": 0}

    def handler(model, request):
        if state["round"] < 2:  # both models overloaded on the first pass
            state["round"] += 1
            return 503, {"error": {"message": "high demand"}}
        return 200, OK

    chat, seen = _chat(["a", "b"], handler)
    assert chat.invoke([("human", "Q")]).model == "a"
    assert seen == ["a", "b", "a"] and len(slept) == 1 and 25 <= slept[0] <= 31


def test_a_daily_quota_is_never_waited_for(monkeypatch):
    slept = []
    monkeypatch.setattr(llm_gemini.time, "sleep", lambda s: slept.append(s))
    chat, _ = _chat(["a", "b"], lambda m, r: (429, PER_DAY))
    with pytest.raises(QuotaExhausted):
        chat.invoke([("human", "Q")])
    assert slept == []


def test_waiting_is_bounded(monkeypatch):
    slept = []
    monkeypatch.setattr(llm_gemini.time, "sleep", lambda s: (slept.append(s), llm_gemini.reset_cooldowns()))
    monkeypatch.setattr(llm_gemini, "MAX_WAIT_S", 70.0)
    chat, _ = _chat(["a"], lambda m, r: (503, {"error": {"message": "high demand"}}))
    with pytest.raises(QuotaExhausted):
        chat.invoke([("human", "Q")])
    assert len(slept) == 2  # 30 s + 30 s, a third wait would pass the limit
