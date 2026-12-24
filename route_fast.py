"""Latency guard for the paid /route handler.

Problem (2026-12-02): a paying caller waited ~26s for a Sonnet routing step, hung up
at ~15s (HTTP 499) and the x402 middleware settled anyway -> $0.01 taken, no answer.

Design (no env changes, no price changes):
  * The routing LLM step runs as a shared background task keyed by the normalised
    request. The handler waits for it at most LLM_SOFT_TIMEOUT_S.
  * Finished answers are cached for CACHE_TTL_S, and a still-running task is joined
    (not restarted) by an identical retry, so a retry is instant and costs no second
    model call.
  * The verified live-rows fetch runs in parallel with the model (get_rec_or_live): if the model
    has not answered FASTPATH_WAIT_S after the request started and live rows are ready, they are
    served right away instead of waiting out LLM_SOFT_TIMEOUT_S.
  * On timeout the handler serves a deterministic fallback built from verified live
    rows (live_preview.build_paid) when the topic has one; otherwise it answers
    HTTP 503 + Retry-After. The x402 middleware only settles 2xx responses, so a 503
    is not charged.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
import re
import time
from typing import Any, Callable

log = logging.getLogger("graph-advocate")

LLM_SOFT_TIMEOUT_S = float(os.environ.get("GA_ROUTE_LLM_TIMEOUT_S", "8"))
LLM_GRACE_S = float(os.environ.get("GA_ROUTE_LLM_GRACE_S", "5"))
# Total time (from request start) the model gets before verified live rows are served instead, when those rows are ready.
# Capped by LLM_SOFT_TIMEOUT_S, so the model never gets less than this when it is the faster path.
FASTPATH_WAIT_S = float(os.environ.get("GA_ROUTE_FASTPATH_WAIT_S", "3"))
CACHE_TTL_S = 600.0
_MAX_ENTRIES = 100

_cache: dict[str, tuple[float, dict]] = {}
_inflight: dict[str, "asyncio.Task"] = {}


def cache_key(user_text: str, premium: bool) -> str:
    norm = re.sub(r"\s+", " ", (user_text or "").strip().lower())
    return hashlib.sha256(json.dumps([norm, bool(premium)]).encode()).hexdigest()


def _prune(now: float) -> None:
    for k in [k for k, (exp, _) in _cache.items() if exp <= now]:
        _cache.pop(k, None)
    while len(_cache) > _MAX_ENTRIES:
        _cache.pop(next(iter(_cache)), None)


def cached(key: str) -> dict | None:
    now = time.time()
    hit = _cache.get(key)
    if hit and hit[0] > now:
        return copy.deepcopy(hit[1])
    return None


def _store(key: str, rec: dict) -> None:
    if not isinstance(rec, dict) or rec.get("parse_error"):
        return
    # A keyword fallback is not the model answer the caller paid for. Caching it
    # made a retry replay subgraph-registry + an unrelated Uniswap example.
    if rec.get("_fallback"):
        return
    # A repaired truncation may have dropped query_ready; do not replay it as complete.
    if rec.get("_truncated_repair"):
        return
    now = time.time()
    _prune(now)
    _cache[key] = (now + CACHE_TTL_S, copy.deepcopy(rec))


async def get_rec(key: str, compute: Callable[[], dict],
                  timeout_s: float | None = None) -> tuple[dict | None, str]:
    """Return (rec, source). source: "cache" | "fresh" | "timeout" (rec is None).

    `compute` is a blocking callable returning the routing rec; it runs in a thread.
    On timeout the task keeps running and fills the cache for the caller's retry.
    """
    hit = cached(key)
    if hit is not None:
        return hit, "cache"
    task = _inflight.get(key)
    if (task is None or task.done()) and compute is not None:
        async def _run() -> dict:
            try:
                rec = await asyncio.to_thread(compute)
                _store(key, rec)
                return rec
            finally:
                _inflight.pop(key, None)
        task = asyncio.ensure_future(_run())
        _inflight[key] = task
    if task is None:
        return None, "timeout"
    try:
        rec = await asyncio.wait_for(asyncio.shield(task),
                                     LLM_SOFT_TIMEOUT_S if timeout_s is None else timeout_s)
        return copy.deepcopy(rec), "fresh"
    except asyncio.TimeoutError:
        task.add_done_callback(_swallow)  # never log "exception never retrieved"
        return None, "timeout"


async def get_rec_or_live(key: str, compute: Callable[[], dict],
                          live_fn: Callable[[], dict | None] | None) -> tuple[dict | None, str, dict | None]:
    """Run the model step and the verified live-rows fetch IN PARALLEL.

    Returns (rec, source, live):
      * model answer in time           -> (rec, "cache"|"fresh", live-or-None)   [unchanged behaviour]
      * model slow, live rows ready    -> (None, "timeout", live)  FASTPATH_WAIT_S after the request started
      * model slow, no live rows       -> (None, "timeout", None)  after LLM_SOFT_TIMEOUT_S (caller decides 503 / grace)
    The model task is never cancelled: it keeps running and fills the cache for the caller's retry.
    `live` is whatever the live fetch had produced when we returned (None if not finished or unavailable).
    """
    def _safe_live() -> dict | None:
        try:
            return live_fn()
        except Exception:
            log.exception("route live-rows fetch failed")
            return None

    started = time.monotonic()
    live_task = asyncio.ensure_future(asyncio.to_thread(_safe_live)) if live_fn else None
    rec_task = asyncio.ensure_future(get_rec(key, compute))  # waits at most LLM_SOFT_TIMEOUT_S itself
    if live_task is not None:
        await asyncio.wait({rec_task, live_task}, return_when=asyncio.FIRST_COMPLETED)
        if not rec_task.done() and live_task.done() and live_task.result():
            left = max(0.0, min(FASTPATH_WAIT_S, LLM_SOFT_TIMEOUT_S) - (time.monotonic() - started))
            await asyncio.wait({rec_task}, timeout=left)
            if not rec_task.done():
                # rec_task is left running (get_rec's own timeout will reap it); the model task itself is shielded.
                rec_task.add_done_callback(_swallow)
                return None, "timeout", live_task.result()
    rec, src = await rec_task
    live = live_task.result() if (live_task is not None and live_task.done()) else None
    if rec is None and live_task is not None and not live_task.done():
        # model timed out and the live fetch is still going: give it a moment (it has its own 8s timeout).
        try:
            live = await asyncio.wait_for(asyncio.shield(live_task), LLM_GRACE_S)
        except asyncio.TimeoutError:
            live = None
    return rec, src, live


def _swallow(t: "asyncio.Task") -> None:
    try:
        t.exception()
    except (asyncio.CancelledError, Exception):
        pass


def fallback_rec(live: dict, user_text: str) -> dict:
    """Routing answer built only from a verified live result (no model involved)."""
    src = live.get("source") or {}
    sid = src.get("subgraph_id")
    rec: dict[str, Any] = {
        "recommendation": f"{src.get('name') or 'The Graph subgraph'} (subgraph)",
        "reason": (
            f"{live.get('scope') or 'Live rows'}. These rows are already live, verified data. "
            "The full routing answer is still computing in the background. "
            "Repeating this request is a new paid call at the same price; "
            f"within {int(CACHE_TTL_S)}s the finished answer is served instantly from cache."
        ),
        "confidence": "medium",
        "alternatives": [],
        "fast_path": True,
        "full_answer_cached_for_s": int(CACHE_TTL_S),
    }
    if sid and live.get("query"):
        rec["query_ready"] = {"tool": "execute_query_by_subgraph_id",
                              "args": {"subgraph_id": sid, "query": live["query"]}}
    return rec
