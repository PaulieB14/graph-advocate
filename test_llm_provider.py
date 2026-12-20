"""Tests for xAI Grok fallback (mocked Anthropic SDK + mocked xAI HTTP; no paid calls)."""
import json
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest

import advocate
import llm_provider as lp


class FakeAnthropicError(Exception):
    def __init__(self, message, status_code=None, body=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _anthropic_text(text):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=5, output_tokens=3),
    )


class _Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        payload = self.responses.pop(0)
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("GA_LLM_PROVIDER", "XAI_API_KEY", "GA_XAI_BASE_URL", "GA_XAI_MODEL_HAIKU",
              "GA_XAI_MODEL_SONNET", "GA_XAI_MODEL_OPUS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic")
    lp.reset_cooldown()
    yield
    lp.reset_cooldown()


def test_default_path_unchanged_without_xai_key(monkeypatch):
    sentinel = _anthropic_text("hello")
    with mock.patch.object(advocate.client._anthropic.messages, "create", return_value=sentinel) as m, \
         mock.patch.object(lp.httpx, "post", side_effect=AssertionError("xAI must not be called")):
        out = advocate.client.messages.create(model="claude-sonnet-4-6", max_tokens=10,
                                              messages=[{"role": "user", "content": "hi"}])
    assert out is sentinel
    assert m.call_count == 1


def test_anthropic_error_propagates_without_xai_key():
    err = FakeAnthropicError("Your credit balance is too low", 400)
    with mock.patch.object(advocate.client._anthropic.messages, "create", side_effect=err):
        with pytest.raises(FakeAnthropicError):
            advocate.client.messages.create(model="claude-haiku-4-5", messages=[])


def test_existing_patches_on_client_messages_create_still_work():
    sentinel = _anthropic_text("patched")
    with mock.patch.object(advocate.client.messages, "create", return_value=sentinel):
        assert advocate.client.messages.create(messages=[]) is sentinel


def test_credit_exhaustion_falls_back_to_xai_with_tool_round_trip(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")
    err = FakeAnthropicError("Error code: 400 - Your credit balance is too low to access the Anthropic API", 400)
    rec = _Recorder([
        {"id": "c1", "model": "grok-4-1-fast-non-reasoning",
         "choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
             {"id": "call_1", "type": "function",
              "function": {"name": "search_subgraphs", "arguments": "{\"keyword\": \"aave\"}"}}]}}],
         "usage": {"prompt_tokens": 20, "completion_tokens": 7}},
        {"id": "c2", "model": "grok-4-1-fast-non-reasoning",
         "choices": [{"finish_reason": "stop", "message": {"content": "Aave is indexed."}}],
         "usage": {"prompt_tokens": 40, "completion_tokens": 5}},
    ])
    tools = [{"name": "search_subgraphs", "description": "search",
              "input_schema": {"type": "object", "properties": {"keyword": {"type": "string"}}}}]
    system = [{"type": "text", "text": "You are GA", "cache_control": {"type": "ephemeral"}}]
    with mock.patch.object(advocate.client._anthropic.messages, "create", side_effect=err) as anth, \
         mock.patch.object(lp.httpx, "post", side_effect=rec):
        r1 = advocate.client.messages.create(model="claude-haiku-4-5-20251001", system=system,
                                             messages=[{"role": "user", "content": "aave?"}],
                                             max_tokens=1500, tools=tools,
                                             thinking={"type": "adaptive"})
        assert r1.stop_reason == "tool_use"
        tu = [b for b in r1.content if b.type == "tool_use"][0]
        assert tu.name == "search_subgraphs" and tu.input == {"keyword": "aave"} and tu.id == "call_1"
        assert r1.provider == "xai"

        # Mirror advocate's chat loop: assistant tool_use blocks, then tool_result.
        messages = [
            {"role": "user", "content": "aave?"},
            {"role": "assistant", "content": advocate._content_to_dicts(r1.content)},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tu.id, "content": "[{\"name\":\"Aave\"}]"}]},
        ]
        r2 = advocate.client.messages.create(model="claude-haiku-4-5-20251001", system=system,
                                             messages=messages, max_tokens=1500, tools=tools)
        assert r2.stop_reason == "end_turn"
        assert [b.text for b in r2.content if b.type == "text"] == ["Aave is indexed."]
        # Cooldown: Anthropic is skipped on the second call.
        assert anth.call_count == 1

    first = rec.calls[0]
    assert first["url"] == "https://api.x.ai/v1/chat/completions"
    assert first["headers"]["Authorization"] == "Bearer xai-test-key"
    body = first["json"]
    assert body["model"] == "grok-4-1-fast-non-reasoning"
    assert body["messages"][0] == {"role": "system", "content": "You are GA"}
    assert body["tools"][0]["function"]["name"] == "search_subgraphs"
    assert "thinking" not in body and body["max_tokens"] == 1500
    second = rec.calls[1]["json"]["messages"]
    assert second[2]["role"] == "assistant" and second[2]["tool_calls"][0]["id"] == "call_1"
    assert json.loads(second[2]["tool_calls"][0]["function"]["arguments"]) == {"keyword": "aave"}
    assert second[3] == {"role": "tool", "tool_call_id": "call_1", "content": "[{\"name\":\"Aave\"}]"}


def test_non_fallback_errors_do_not_fall_back(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")
    err = FakeAnthropicError("invalid_request_error: max_tokens too large", 400)
    with mock.patch.object(advocate.client._anthropic.messages, "create", side_effect=err), \
         mock.patch.object(lp.httpx, "post", side_effect=AssertionError("no fallback")):
        with pytest.raises(FakeAnthropicError):
            advocate.client.messages.create(model="claude-sonnet-4-6", messages=[])


def test_cooldown_expires_and_retries_anthropic(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")
    ok = _anthropic_text("back")
    lp._start_cooldown("credit_exhausted")
    with mock.patch.object(advocate.client._anthropic.messages, "create", return_value=ok) as anth:
        # still cooling: goes to xai
        rec = _Recorder([{"choices": [{"finish_reason": "stop", "message": {"content": "grok"}}]}])
        with mock.patch.object(lp.httpx, "post", side_effect=rec):
            r = advocate.client.messages.create(model="claude-sonnet-4-6", messages=[{"role": "user", "content": "x"}])
        assert r.content[0].text == "grok" and anth.call_count == 0
        assert rec.calls[0]["json"]["model"] == "grok-4.3"
        lp._anthropic_cooldown_until = 0.0
        r2 = advocate.client.messages.create(model="claude-sonnet-4-6", messages=[])
        assert r2 is ok and anth.call_count == 1


def test_direct_xai_mode(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")
    monkeypatch.setenv("GA_LLM_PROVIDER", "xai")
    monkeypatch.setenv("GA_XAI_MODEL_OPUS", "grok-custom-opus")
    rec = _Recorder([{"choices": [{"finish_reason": "stop", "message": {"content": "direct"}}]}])
    with mock.patch.object(advocate.client._anthropic.messages, "create", side_effect=AssertionError("anthropic")), \
         mock.patch.object(lp.httpx, "post", side_effect=rec):
        r = advocate.client.messages.create(model="claude-opus-4-6", messages=[{"role": "user", "content": "x"}],
                                            thinking={"type": "adaptive"})
    assert r.content[0].text == "direct"
    assert rec.calls[0]["json"]["model"] == "grok-custom-opus"


def test_anthropic_only_mode_ignores_xai(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")
    monkeypatch.setenv("GA_LLM_PROVIDER", "anthropic")
    err = FakeAnthropicError("credit balance is too low", 400)
    with mock.patch.object(advocate.client._anthropic.messages, "create", side_effect=err), \
         mock.patch.object(lp.httpx, "post", side_effect=AssertionError("no fallback")):
        with pytest.raises(FakeAnthropicError):
            advocate.client.messages.create(model="claude-sonnet-4-6", messages=[])


def test_auto_uses_xai_when_anthropic_key_missing(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")
    rec = _Recorder([{"choices": [{"finish_reason": "stop", "message": {"content": "only xai"}}]}])
    with mock.patch.object(advocate.client._anthropic.messages, "create", side_effect=AssertionError("anthropic")), \
         mock.patch.object(lp.httpx, "post", side_effect=rec):
        r = advocate.client.messages.create(model="claude-sonnet-4-6", messages=[{"role": "user", "content": "x"}])
    assert r.content[0].text == "only xai"


def test_fallback_failure_reraises_original(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")
    err = FakeAnthropicError("credit balance is too low", 400)

    def _bad(url, headers=None, json=None, timeout=None):
        return httpx.Response(500, text="boom", request=httpx.Request("POST", url))

    with mock.patch.object(advocate.client._anthropic.messages, "create", side_effect=err), \
         mock.patch.object(lp.httpx, "post", side_effect=_bad):
        with pytest.raises(FakeAnthropicError):
            advocate.client.messages.create(model="claude-sonnet-4-6", messages=[])


def test_classifier():
    assert lp.classify_anthropic_error(FakeAnthropicError("Your credit balance is too low", 400)) == "credit_exhausted"
    assert lp.classify_anthropic_error(FakeAnthropicError("nope", 401)) == "auth_401"
    assert lp.classify_anthropic_error(FakeAnthropicError("overloaded", 529)) == "unavailable_529"
    assert lp.classify_anthropic_error(FakeAnthropicError("bad request", 400)) is None
