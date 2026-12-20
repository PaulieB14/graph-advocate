"""LLM provider routing: Anthropic Claude with automatic xAI Grok fallback.

advocate.py keeps calling client.messages.create(...) with Anthropic-style
arguments. This module wraps that call:

- GA_LLM_PROVIDER=auto (default): Anthropic first when ANTHROPIC_API_KEY is
  set; if Anthropic fails with a credit/billing/auth/overload error and
  XAI_API_KEY is set, the same request is retried on xAI Grok. If
  ANTHROPIC_API_KEY is missing and XAI_API_KEY is set, xAI is used directly.
- GA_LLM_PROVIDER=anthropic: Anthropic only (behaviour before this change).
- GA_LLM_PROVIDER=xai: xAI Grok directly.

xAI is called over its OpenAI-compatible /v1/chat/completions endpoint with
httpx (already a dependency). Requests and responses are translated to and from
the Anthropic Messages shape, including tool_use / tool_result blocks, so the
existing tool loops work unchanged.

When XAI_API_KEY is unset and GA_LLM_PROVIDER is auto/anthropic, every call goes
straight to the Anthropic SDK exactly as before.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

import httpx

log = logging.getLogger("graph-advocate")

DEFAULT_XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_XAI_MODELS = {
    "haiku": "grok-4-1-fast-non-reasoning",
    "sonnet": "grok-4.3",
    "opus": "grok-4.20-reasoning",
}
CREDIT_COOLDOWN_S = float(os.environ.get("GA_LLM_FALLBACK_COOLDOWN_S", "300"))
TRANSIENT_COOLDOWN_S = 60.0
XAI_TIMEOUT_S = float(os.environ.get("GA_XAI_TIMEOUT_S", "120"))

_cooldown_lock = threading.Lock()
_anthropic_cooldown_until = 0.0
_anthropic_cooldown_reason = ""


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def provider_mode() -> str:
    mode = _env("GA_LLM_PROVIDER").lower() or "auto"
    return mode if mode in ("auto", "anthropic", "xai") else "auto"


def xai_available() -> bool:
    return bool(_env("XAI_API_KEY"))


def _anthropic_configured() -> bool:
    return bool(_env("ANTHROPIC_API_KEY") or _env("ANTHROPIC_AUTH_TOKEN"))


def _xai_model_for(anthropic_model: str | None) -> str:
    m = (anthropic_model or "").lower()
    if "haiku" in m:
        tier = "haiku"
    elif "opus" in m:
        tier = "opus"
    else:
        tier = "sonnet"
    return _env("GA_XAI_MODEL_" + tier.upper()) or DEFAULT_XAI_MODELS[tier]


_CREDIT_MARKERS = (
    "credit balance is too low", "credit balance", "insufficient credit", "insufficient_quota",
    "insufficient funds", "billing", "purchase credits", "plans & billing",
)


def classify_anthropic_error(exc: BaseException) -> str | None:
    """Return a fallback reason, or None if the error should not trigger fallback."""
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()
    body = getattr(exc, "body", None)
    if body is not None:
        try:
            text += " " + json.dumps(body).lower()
        except Exception:
            pass
    if any(mk in text for mk in _CREDIT_MARKERS):
        return "credit_exhausted"
    if status == 402:
        return "credit_exhausted"
    if status in (401, 403):
        return "auth_" + str(status)
    if status in (429, 500, 502, 503, 529):
        return "unavailable_" + str(status)
    if type(exc).__name__ in ("APIConnectionError", "APITimeoutError"):
        return "connection_error"
    return None


def _cooldown_active() -> tuple[bool, str]:
    with _cooldown_lock:
        if time.time() < _anthropic_cooldown_until:
            return True, _anthropic_cooldown_reason
    return False, ""


def _start_cooldown(reason: str) -> None:
    global _anthropic_cooldown_until, _anthropic_cooldown_reason
    secs = CREDIT_COOLDOWN_S if (reason == "credit_exhausted" or reason.startswith("auth_")) else TRANSIENT_COOLDOWN_S
    with _cooldown_lock:
        _anthropic_cooldown_until = time.time() + secs
        _anthropic_cooldown_reason = reason


def reset_cooldown() -> None:
    global _anthropic_cooldown_until, _anthropic_cooldown_reason
    with _cooldown_lock:
        _anthropic_cooldown_until = 0.0
        _anthropic_cooldown_reason = ""


def _block_dict(block: Any) -> dict:
    if isinstance(block, dict):
        return block
    out: dict[str, Any] = {"type": getattr(block, "type", None)}
    for attr in ("text", "id", "name", "input", "tool_use_id", "content", "is_error"):
        if hasattr(block, attr):
            out[attr] = getattr(block, attr)
    return out


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(_block_dict(b).get("text", "")) for b in content if _block_dict(b).get("type") == "text"
        )
    return str(content)


def _tool_result_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            bd = _block_dict(b)
            parts.append(str(bd.get("text", "")) if bd.get("type") == "text" else json.dumps(bd, default=str))
        return "\n".join(parts)
    return json.dumps(content, default=str)


def to_openai_messages(system: Any, messages: list) -> list[dict]:
    out: list[dict] = []
    sys_text = _text_of(system)
    if sys_text:
        out.append({"role": "system", "content": sys_text})
    for msg in messages or []:
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", "user")
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", "")
        if isinstance(content, str) or content is None:
            out.append({"role": role, "content": content or ""})
            continue
        if role == "assistant":
            texts: list[str] = []
            tool_calls: list[dict] = []
            for b in content:
                bd = _block_dict(b)
                if bd.get("type") == "text":
                    texts.append(str(bd.get("text", "")))
                elif bd.get("type") == "tool_use":
                    tool_calls.append({
                        "id": bd.get("id"),
                        "type": "function",
                        "function": {"name": bd.get("name"), "arguments": json.dumps(bd.get("input") or {})},
                    })
            m: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) if texts else None}
            if tool_calls:
                m["tool_calls"] = tool_calls
            out.append(m)
            continue
        pending_text: list[str] = []
        for b in content:
            bd = _block_dict(b)
            if bd.get("type") == "tool_result":
                if pending_text:
                    out.append({"role": role, "content": "\n".join(pending_text)})
                    pending_text = []
                out.append({
                    "role": "tool",
                    "tool_call_id": bd.get("tool_use_id"),
                    "content": _tool_result_text(bd.get("content")),
                })
            elif bd.get("type") == "text":
                pending_text.append(str(bd.get("text", "")))
        if pending_text:
            out.append({"role": role, "content": "\n".join(pending_text)})
    return out


def to_openai_tools(tools: list | None) -> list[dict] | None:
    if not tools:
        return None
    out = []
    for t in tools:
        td = t if isinstance(t, dict) else {
            "name": getattr(t, "name", ""),
            "description": getattr(t, "description", ""),
            "input_schema": getattr(t, "input_schema", {}),
        }
        if "function" in td:
            out.append(td)
            continue
        out.append({
            "type": "function",
            "function": {
                "name": td.get("name"),
                "description": td.get("description", ""),
                "parameters": td.get("input_schema") or {"type": "object", "properties": {}},
            },
        })
    return out


def to_openai_tool_choice(tc: Any) -> Any:
    if not isinstance(tc, dict):
        return None
    t = tc.get("type")
    if t == "auto":
        return "auto"
    if t == "any":
        return "required"
    if t == "none":
        return "none"
    if t == "tool" and tc.get("name"):
        return {"type": "function", "function": {"name": tc["name"]}}
    return None


class TextBlock:
    type = "text"

    def __init__(self, text: str):
        self.text = text

    def model_dump(self, *a, **k) -> dict:
        return {"type": "text", "text": self.text}


class ToolUseBlock:
    type = "tool_use"

    def __init__(self, id: str, name: str, input: dict):
        self.id = id
        self.name = name
        self.input = input

    def model_dump(self, *a, **k) -> dict:
        return {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}


class Usage:
    def __init__(self, input_tokens: int = 0, output_tokens: int = 0, cached: int = 0):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_input_tokens = cached
        self.cache_creation_input_tokens = 0


class Message:
    type = "message"
    role = "assistant"

    def __init__(self, content: list, stop_reason: str, model: str, usage: Usage, id: str = ""):
        self.id = id
        self.content = content
        self.stop_reason = stop_reason
        self.model = model
        self.usage = usage
        self.provider = "xai"


_FINISH_MAP = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens", "content_filter": "end_turn"}


def from_openai_response(data: dict) -> Message:
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    blocks: list = []
    text = msg.get("content")
    if isinstance(text, list):
        text = "".join(str(p.get("text", "")) for p in text if isinstance(p, dict))
    if text:
        blocks.append(TextBlock(str(text)))
    for i, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        try:
            parsed = json.loads(args) if isinstance(args, str) and args.strip() else (args or {})
        except Exception:
            parsed = {"_raw": args}
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
        blocks.append(ToolUseBlock(tc.get("id") or ("call_" + str(i)), fn.get("name") or "", parsed))
    finish = choice.get("finish_reason") or "stop"
    if msg.get("tool_calls") and finish in ("stop", "tool_calls"):
        stop = "tool_use"
    else:
        stop = _FINISH_MAP.get(finish, "end_turn")
    u = data.get("usage") or {}
    cached = ((u.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0
    usage = Usage(int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0), int(cached or 0))
    return Message(blocks, stop, str(data.get("model") or ""), usage, str(data.get("id") or ""))


def call_xai(**kwargs) -> Message:
    key = _env("XAI_API_KEY")
    if not key:
        raise RuntimeError("XAI_API_KEY is not set")
    base = _env("GA_XAI_BASE_URL") or DEFAULT_XAI_BASE_URL
    model = _xai_model_for(kwargs.get("model"))
    payload: dict[str, Any] = {
        "model": model,
        "messages": to_openai_messages(kwargs.get("system"), kwargs.get("messages") or []),
    }
    if kwargs.get("max_tokens"):
        payload["max_tokens"] = int(kwargs["max_tokens"])
    for k in ("temperature", "top_p"):
        if kwargs.get(k) is not None:
            payload[k] = kwargs[k]
    if kwargs.get("stop_sequences"):
        payload["stop"] = kwargs["stop_sequences"]
    tools = to_openai_tools(kwargs.get("tools"))
    if tools:
        payload["tools"] = tools
        tc = to_openai_tool_choice(kwargs.get("tool_choice"))
        if tc is not None:
            payload["tool_choice"] = tc
    # Anthropic-only options (thinking, cache_control, metadata...) are dropped.
    timeout = kwargs.get("timeout")
    timeout_s = float(timeout) if isinstance(timeout, (int, float)) else XAI_TIMEOUT_S
    r = httpx.post(
        base.rstrip("/") + "/chat/completions",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        json=payload,
        timeout=timeout_s,
    )
    if r.status_code >= 400:
        raise RuntimeError("xAI request failed: HTTP " + str(r.status_code) + ": " + r.text[:300])
    resp = from_openai_response(r.json())
    log.info(
        "USAGE    provider=xai model=%s in=%s cache_read=%s cache_write=0 out=%s",
        model, resp.usage.input_tokens, resp.usage.cache_read_input_tokens, resp.usage.output_tokens,
    )
    return resp


class _MessagesProxy:
    def __init__(self, owner: "LLMClient"):
        self._owner = owner

    def create(self, *args, **kwargs):
        if args:
            raise TypeError("messages.create expects keyword arguments")
        return self._owner._create(**kwargs)

    def __getattr__(self, name):
        return getattr(self._owner._anthropic.messages, name)


class LLMClient:
    """Drop-in for anthropic.Anthropic() exposing .messages.create."""

    def __init__(self, anthropic_client):
        self._anthropic = anthropic_client
        self.messages = _MessagesProxy(self)

    def __getattr__(self, name):
        return getattr(self._anthropic, name)

    def _anthropic_create(self, **kwargs):
        return self._anthropic.messages.create(**kwargs)

    def _create(self, **kwargs):
        mode = provider_mode()
        if mode == "anthropic" or (mode == "auto" and not xai_available()):
            return self._anthropic_create(**kwargs)
        if mode == "xai" or (mode == "auto" and not _anthropic_configured()):
            return call_xai(**kwargs)

        cooling, why = _cooldown_active()
        if cooling:
            log.info("llm_fallback provider=xai reason=anthropic_cooldown:%s", why)
            return call_xai(**kwargs)
        try:
            return self._anthropic_create(**kwargs)
        except Exception as exc:
            reason = classify_anthropic_error(exc)
            if reason is None:
                raise
            _start_cooldown(reason)
            log.warning(
                "llm_fallback provider=xai reason=%s anthropic_error=%s", reason, type(exc).__name__
            )
            try:
                return call_xai(**kwargs)
            except Exception as xexc:
                log.error("llm_fallback provider=xai failed: %s: %s", type(xexc).__name__, str(xexc)[:200])
                raise exc
