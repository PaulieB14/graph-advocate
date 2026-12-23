"""Resilient Base mainnet JSON-RPC with automatic failover.

Dashboard balance checks, USDC Transfer scans, /agent/score, and the admin
paid-wallet backfill all read Base over HTTP JSON-RPC. Those calls used to pin
every request to ``BASE_RPC_URL`` or ``https://mainnet.base.org``. The official
public endpoint rate-limits aggressively (HTTP 429 / JSON-RPC ``-32011``),
which showed up in production logs even when the higher-level handlers
recovered.

This module:
  * keeps ``BASE_RPC_URL`` as the primary endpoint when it is set
  * otherwise starts with public RPCs that support the methods this repo
    actually uses, including ``eth_getLogs`` over 2k–10k block windows
  * fails over immediately on 429, 5xx, timeout, and network errors
  * cools down a rate-limited host so later calls skip it
  * retries a 413 / range refusal on the next provider, then re-raises so
    the existing payer-scan bisect still works

No new Railway env vars are required.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

log = logging.getLogger("base-rpc")

# Verified 2026-12-23 against eth_chainId=8453 plus the methods this repo
# uses: eth_call, eth_getBalance, eth_blockNumber, eth_getBlockByNumber,
# eth_getLogs. PublicNode and Tenderly accepted 2000- and 9999-block log
# windows. Official mainnet.base.org is kept as a last resort; it is the
# host that was returning 429s.
#
# Not in the default list:
#   * https://base.drpc.org — free plan rejects eth_getLogs ranges > 100 blocks
#   * https://1rpc.io/base — eth_getLogs limited to 50 blocks
#   * https://base.meowrpc.com — eth_call / eth_getLogs unsupported
#   * https://rpc.ankr.com/base — requires an API key
DEFAULT_PUBLIC_RPCS = (
    "https://base-rpc.publicnode.com",
    "https://base.gateway.tenderly.co",
    "https://mainnet.base.org",
)

# Extra public endpoints that can serve simple reads if the log-capable
# providers are down. Skipped for eth_getLogs because of the range caps above.
_SIMPLE_READ_EXTRAS = (
    "https://base.drpc.org",
    "https://1rpc.io/base",
)

_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "graph-advocate-base-rpc/1.0",
}

_RATE_LIMIT_COOLDOWN_S = 45.0
_TRANSIENT_COOLDOWN_S = 8.0
_MAX_RETRY_AFTER_S = 120.0
_CONNECT_TIMEOUT_S = 2.5

_TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504}
_RANGE_HTTP = {413}

_RATE_LIMIT_MARKERS = (
    "429",
    "too many requests",
    "rate limit",
    "request limit reached",
    "over rate limit",
)
_RANGE_MARKERS = (
    "413",
    "payload too large",
    "response size",
    "too many results",
    "query returned more than",
    "limit exceeded",
    "range is too large",
    "block range",
    "ranges over",
    "limited to",
)

_cooldown_until: dict[str, float] = {}
_lock = threading.Lock()


class BaseRpcError(RuntimeError):
    """All configured Base RPC endpoints failed for this call."""

    def __init__(self, message: str, *, kind: str = "error", status_code: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


def _normalize(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _host(url: str) -> str:
    try:
        return urlparse(url).hostname or "unknown-host"
    except Exception:
        return "unknown-host"


def configured_primary() -> str | None:
    """Return BASE_RPC_URL when set, else None. Never logs the value."""
    raw = os.environ.get("BASE_RPC_URL", "").strip()
    return _normalize(raw) or None


def rpc_urls(method: str | None = None) -> list[str]:
    """Ordered Base RPC endpoints for ``method``.

    ``BASE_RPC_URL`` stays first when configured. Public fallbacks follow,
    de-duplicated. ``eth_getLogs`` skips providers whose free tier cannot
    serve this repo's scan widths.
    """
    urls: list[str] = []
    primary = configured_primary()
    if primary:
        urls.append(primary)
    for url in DEFAULT_PUBLIC_RPCS:
        n = _normalize(url)
        if n not in urls:
            urls.append(n)
    if method != "eth_getLogs":
        for url in _SIMPLE_READ_EXTRAS:
            n = _normalize(url)
            if n not in urls:
                urls.append(n)
    return urls


def primary_url() -> str:
    """First endpoint a caller should try. Honors BASE_RPC_URL when set."""
    urls = rpc_urls()
    return urls[0]


def reset_for_tests() -> None:
    """Clear cooldown state between unit tests."""
    with _lock:
        _cooldown_until.clear()


def _cooled_down(url: str, now: float) -> bool:
    with _lock:
        until = _cooldown_until.get(url, 0.0)
    return until > now


def _mark_cooldown(url: str, seconds: float) -> None:
    until = time.monotonic() + max(0.0, seconds)
    with _lock:
        prev = _cooldown_until.get(url, 0.0)
        if until > prev:
            _cooldown_until[url] = until


def _retry_after_seconds(response: httpx.Response | None) -> float | None:
    if response is None:
        return None
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return min(_MAX_RETRY_AFTER_S, max(0.0, float(raw)))
    except ValueError:
        return None


def _text_has(text: str, markers: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(m in lowered for m in markers)


def _json_error_text(payload: Any) -> str:
    if isinstance(payload, dict) and payload.get("error") is not None:
        return str(payload.get("error"))
    return ""


def _classify_http_error(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "transient"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429:
            return "rate"
        if code in _RANGE_HTTP:
            return "range"
        if code in _TRANSIENT_HTTP or code >= 500:
            return "transient"
        body = ""
        try:
            body = exc.response.text or ""
        except Exception:
            body = ""
        if _text_has(body, _RATE_LIMIT_MARKERS):
            return "rate"
        if _text_has(body, _RANGE_MARKERS):
            return "range"
        if code >= 400:
            return "transient"
    if isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return "transient"
    msg = str(exc)
    if _text_has(msg, _RATE_LIMIT_MARKERS):
        return "rate"
    if _text_has(msg, _RANGE_MARKERS):
        return "range"
    return "fatal"


def _classify_rpc_error(error_text: str) -> str:
    if _text_has(error_text, _RATE_LIMIT_MARKERS):
        return "rate"
    if _text_has(error_text, _RANGE_MARKERS):
        return "range"
    return "fatal"


def _timeout(timeout: float) -> httpx.Timeout:
    read = max(0.5, float(timeout))
    return httpx.Timeout(read, connect=min(_CONNECT_TIMEOUT_S, read))


def _payload(method: str, params: list) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def _ordered_urls(method: str) -> list[str]:
    now = time.monotonic()
    urls = rpc_urls(method)
    ready = [u for u in urls if not _cooled_down(u, now)]
    cooling = [u for u in urls if u not in ready]
    # If every endpoint is cooling down, try them anyway rather than fail closed.
    return ready + cooling


def _parse_result(response: httpx.Response) -> Any:
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and "error" in payload:
        err_text = _json_error_text(payload)[:200]
        kind = _classify_rpc_error(err_text)
        raise BaseRpcError(err_text or "JSON-RPC error", kind=kind)
    if not isinstance(payload, dict) or "result" not in payload:
        raise BaseRpcError("JSON-RPC response missing result", kind="transient")
    return payload["result"]


def _pick_failure(failures: list[tuple[str, Exception]]) -> Exception:
    """Choose the error callers already know how to handle.

    Range/413 must surface so the payer scan can bisect. Rate limits must
    surface so the scan can stop instead of splitting. Otherwise raise the
    last failure.
    """
    if not failures:
        return BaseRpcError("Base RPC unavailable", kind="transient")
    kinds = [_classify_http_error(exc) if not isinstance(exc, BaseRpcError) else exc.kind
             for _, exc in failures]
    if kinds and all(k == "range" for k in kinds):
        return failures[-1][1]
    if any(k == "rate" for k in kinds):
        for _, exc in reversed(failures):
            kind = exc.kind if isinstance(exc, BaseRpcError) else _classify_http_error(exc)
            if kind == "rate":
                return exc
    if any(k == "range" for k in kinds):
        for _, exc in reversed(failures):
            kind = exc.kind if isinstance(exc, BaseRpcError) else _classify_http_error(exc)
            if kind == "range":
                return exc
    return failures[-1][1]


def _handle_attempt_error(url: str, method: str, exc: Exception) -> tuple[str, Exception]:
    kind = exc.kind if isinstance(exc, BaseRpcError) else _classify_http_error(exc)
    if kind == "rate":
        retry_after = None
        if isinstance(exc, httpx.HTTPStatusError):
            retry_after = _retry_after_seconds(exc.response)
        _mark_cooldown(url, retry_after if retry_after is not None else _RATE_LIMIT_COOLDOWN_S)
        log.warning("Base RPC %s rate-limited on %s; failing over", method, _host(url))
    elif kind == "transient":
        _mark_cooldown(url, _TRANSIENT_COOLDOWN_S)
        log.warning("Base RPC %s transient error on %s (%s); failing over",
                    method, _host(url), type(exc).__name__)
    elif kind == "range":
        log.info("Base RPC %s range refusal on %s; trying next provider", method, _host(url))
    return kind, exc


def call(method: str, params: list, timeout: float = 5.0) -> Any:
    """Synchronous Base JSON-RPC with failover. Returns the ``result`` field."""
    failures: list[tuple[str, Exception]] = []
    urls = _ordered_urls(method)
    budget = max(float(timeout) * 2.0, float(timeout) + 4.0)
    deadline = time.monotonic() + budget
    payload = _payload(method, params)

    for url in urls:
        remaining = deadline - time.monotonic()
        if remaining <= 0.2:
            break
        attempt_timeout = min(float(timeout), remaining)
        try:
            response = httpx.post(
                url, json=payload, headers=_HEADERS, timeout=_timeout(attempt_timeout)
            )
            return _parse_result(response)
        except Exception as exc:
            kind, err = _handle_attempt_error(url, method, exc)
            failures.append((url, err))
            if kind == "fatal":
                raise
    raise _pick_failure(failures)


async def acall(
    method: str,
    params: list,
    timeout: float = 8.0,
    client: httpx.AsyncClient | None = None,
) -> Any:
    """Async Base JSON-RPC with failover. Returns the ``result`` field."""
    failures: list[tuple[str, Exception]] = []
    urls = _ordered_urls(method)
    budget = max(float(timeout) * 2.0, float(timeout) + 4.0)
    deadline = time.monotonic() + budget
    payload = _payload(method, params)

    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=_timeout(timeout), headers=_HEADERS)
    assert client is not None
    try:
        for url in urls:
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                break
            attempt_timeout = min(float(timeout), remaining)
            try:
                response = await client.post(
                    url, json=payload, headers=_HEADERS, timeout=_timeout(attempt_timeout)
                )
                return _parse_result(response)
            except Exception as exc:
                kind, err = _handle_attempt_error(url, method, exc)
                failures.append((url, err))
                if kind == "fatal":
                    raise
        raise _pick_failure(failures)
    finally:
        if owns_client:
            await client.aclose()
