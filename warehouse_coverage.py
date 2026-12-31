"""Warehouse coverage dates and stale-data flag for POST /ask.

Coverage is taken only from trustworthy sources:
  1. the public x402-watch /ask page (free GET, cached; never a paid query),
  2. the documented window already recorded in this repo (May 2025 → Jun 2026).

A caller's question or answer never writes this state. Refreshing the
warehouse itself is out of scope.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, datetime, timezone
from typing import Any

log = logging.getLogger("graph-advocate")

# Existing documented window (a2a_server catalog / RouteConfig / agent card).
DOCUMENTED_START = "2025-05"
DOCUMENTED_END = "2026-06"
STALE_AFTER_DAYS = 14
_PUBLIC_ASK_URL = "https://x402-watch.vercel.app/ask"
_REFRESH_TTL_S = 6 * 3600
_FETCH_TIMEOUT_S = 2.0

_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_MONTH_NAMES = {
    1: "January", 2: "February", 3: "March", 4: "April", 5: "May", 6: "June",
    7: "July", 8: "August", 9: "September", 10: "October", 11: "November", 12: "December",
}

_WINDOW_RE = re.compile(
    r"(May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?|Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|"
    r"Apr(?:il)?)\s+(20\d{2})\s*(?:→|->|–|-|to)\s*"
    r"(May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?|Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|"
    r"Apr(?:il)?)\s+(20\d{2})",
    re.I,
)

_lock = threading.Lock()
_state: dict[str, Any] = {
    "start": DOCUMENTED_START,
    "end": DOCUMENTED_END,
    "precision": "month",
    "source": "documented",
    "refreshed_at": 0.0,
    "refreshing": False,
}


def _today(now: date | datetime | None = None) -> date:
    if isinstance(now, datetime):
        return now.date()
    if isinstance(now, date):
        return now
    return datetime.now(timezone.utc).date()


def _month_end(ym: str) -> date:
    y, m = int(ym[:4]), int(ym[5:7])
    if m == 12:
        return date(y, 12, 31)
    nxt = date(y, m + 1, 1)
    return date.fromordinal(nxt.toordinal() - 1)


def _as_date(value: str, *, end: bool) -> date | None:
    if not value:
        return None
    try:
        if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        if re.fullmatch(r"20\d{2}-\d{2}", value):
            return _month_end(value) if end else date.fromisoformat(value + "-01")
    except ValueError:
        return None
    return None


def _month_label(value: str) -> str:
    try:
        if re.fullmatch(r"20\d{2}-\d{2}", value):
            return f"{_MONTH_NAMES[int(value[5:7])]} {value[:4]}"
        if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", value):
            d = date.fromisoformat(value)
            return f"{_MONTH_NAMES[d.month]} {d.year}"
    except (ValueError, KeyError):
        pass
    return value


def _parse_month_window(text: str) -> tuple[str, str] | None:
    m = _WINDOW_RE.search(text or "")
    if not m:
        return None
    sm = _MONTHS.get(m.group(1).lower())
    em = _MONTHS.get(m.group(3).lower())
    if not sm or not em:
        return None
    return f"{int(m.group(2)):04d}-{sm:02d}", f"{int(m.group(4)):04d}-{em:02d}"


def _apply_public_page(html: str) -> None:
    window = _parse_month_window(html or "")
    if not window:
        return
    with _lock:
        _state.update(start=window[0], end=window[1], precision="month",
                      source="x402-watch-ask-page")


def refresh_from_public_page(force: bool = False) -> None:
    """Free GET of the public /ask page. Failures keep the last known window."""
    now = time.time()
    with _lock:
        if not force and _state["refreshed_at"] and now - _state["refreshed_at"] < _REFRESH_TTL_S:
            return
        if _state["refreshing"]:
            return
        _state["refreshing"] = True
    try:
        import httpx
        r = httpx.get(_PUBLIC_ASK_URL, timeout=_FETCH_TIMEOUT_S, follow_redirects=True)
        if r.status_code == 200:
            _apply_public_page(r.text)
        with _lock:
            _state["refreshed_at"] = time.time()
    except Exception as exc:
        log.info("warehouse coverage refresh skipped: %s", type(exc).__name__)
        with _lock:
            _state["refreshed_at"] = time.time()
    finally:
        with _lock:
            _state["refreshing"] = False


def refresh_in_background() -> None:
    with _lock:
        if _state["refreshing"]:
            return
        if _state["refreshed_at"] and time.time() - _state["refreshed_at"] < _REFRESH_TTL_S:
            return
    threading.Thread(target=refresh_from_public_page, daemon=True).start()


def snapshot(now: date | datetime | None = None) -> dict[str, Any]:
    today = _today(now)
    with _lock:
        start, end = _state["start"], _state["end"]
        precision = _state["precision"]
        source = _state["source"]
    end_d = _as_date(end, end=True)
    age_days = (today - end_d).days if end_d else None
    stale = bool(age_days is not None and age_days > STALE_AFTER_DAYS)
    out = {
        "start": start,
        "end": end,
        "precision": precision,
        "source": source,
        "stale": stale,
        "stale_after_days": STALE_AFTER_DAYS,
        "as_of": today.isoformat(),
    }
    # Exact age is only known when the source gave a calendar day.
    if precision == "day" and age_days is not None:
        out["age_days"] = age_days
    return out


def coverage_sentence(cov: dict[str, Any] | None = None, now: date | datetime | None = None) -> str:
    cov = cov or snapshot(now)
    start, end = cov["start"], cov["end"]
    text = f"Warehouse coverage: {start} to {end}."
    if cov.get("stale"):
        if cov.get("precision") == "day" and isinstance(cov.get("age_days"), int):
            age_bit = f"{cov['age_days']} days old"
            text += (
                f" STALE: the newest settlement in this warehouse is {age_bit} "
                f"(as of {cov.get('as_of')}), so these figures describe that historical "
                "window rather than current x402 activity."
            )
        else:
            text += (
                f" STALE: coverage ends in {_month_label(end)}, which is well before "
                f"{cov.get('as_of')}, so these figures describe that historical window "
                "rather than current x402 activity."
            )
    else:
        text += " Coverage is current relative to this answer."
    return text


def ask_catalog_desc(now: date | datetime | None = None) -> str:
    cov = snapshot(now)
    stale = " Data is currently STALE." if cov["stale"] else ""
    return (
        "Natural-language Q&A over the x402 Base settlements warehouse: "
        f"coverage {cov['start']} to {cov['end']}.{stale} "
        "Every answer includes warehouse coverage dates and a stale-data flag. "
        "132M EIP-3009 settlement rows on R2 plus pre-aggregated daily_stats, "
        "answered as JSON with the SQL trace."
    )


def ask_route_description(now: date | datetime | None = None) -> str:
    cov = snapshot(now)
    stale = " STALE." if cov["stale"] else ""
    desc = (
        "Natural-language Q&A over the x402 Base settlements warehouse. "
        f"POST {{question}}. Coverage {cov['start']} to {cov['end']}.{stale} "
        "Every answer states coverage dates and flags stale data. "
        "Returns {answer, sql_trace, model, upstream_ms}. $0.05 USDC on Base."
    )
    return desc[:500]


def ask_skill_description(now: date | datetime | None = None) -> str:
    cov = snapshot(now)
    stale = " Data is currently STALE." if cov["stale"] else ""
    return (
        "POST /ask {question}. NL Q&A over the 132M-row x402 Base settlements warehouse, "
        f"coverage {cov['start']} to {cov['end']}.{stale} "
        "Every answer includes coverage dates and a stale-data flag. "
        "Returns {answer, sql_trace, model, upstream_ms}. $0.05 USDC on Base."
    )


def _warehouse_was_queried(payload: dict) -> bool:
    """True when this /ask answer actually ran warehouse SQL.

    x402-watch names the list `trace`; the paid handler remaps it to `sql_trace`.
    An empty list means the model answered without touching the warehouse.
    """
    trace = payload.get("sql_trace")
    if not isinstance(trace, list):
        trace = payload.get("trace")
    return isinstance(trace, list) and len(trace) > 0


def attach_to_payload(payload: dict, question: str, now: date | datetime | None = None) -> dict:
    """Add machine-readable coverage and reader-visible wording. Does not learn from this answer.

    The coverage/STALE banner is prepended to `answer` only when the warehouse
    was actually queried. Structured `warehouse_coverage` and `data_stale` stay
    on every success payload.
    """
    cov = snapshot(now)
    payload["warehouse_coverage"] = cov
    payload["data_stale"] = bool(cov["stale"])
    if not _warehouse_was_queried(payload):
        return payload
    sentence = coverage_sentence(cov, now)
    answer = str(payload.get("answer") or "")
    if sentence not in answer:
        payload["answer"] = sentence + ("\n\n" + answer if answer else "")
    return payload


def attach_subgraph_fallback(payload: dict, meta: dict | None = None) -> dict:
    """Freshness for the live subgraph fallback. Not warehouse coverage."""
    block = ((meta or {}).get("block") or {}) if isinstance(meta, dict) else {}
    freshness: dict[str, Any] = {
        "source": "x402-omnigraph subgraph",
        "warehouse": False,
    }
    if block.get("number") is not None:
        freshness["indexed_block"] = block.get("number")
    ts = block.get("timestamp")
    indexed_at = None
    if ts is not None:
        try:
            indexed_at = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            freshness["indexed_at"] = indexed_at
        except (TypeError, ValueError, OSError, OverflowError):
            indexed_at = None
    payload["subgraph_freshness"] = freshness
    if indexed_at:
        sentence = (
            f"This answer is from the live x402-omnigraph subgraph, indexed through "
            f"{indexed_at} (block {block.get('number')}). It is not the settlements warehouse."
        )
    else:
        sentence = (
            "This answer is from the live x402-omnigraph subgraph, not the settlements "
            "warehouse. Subgraph index time was not available on this call."
        )
    answer = str(payload.get("answer") or "")
    if sentence not in answer:
        payload["answer"] = sentence + ("\n\n" + answer if answer else "")
    note = str(payload.get("note") or "")
    extra = " Freshness is the subgraph index, not warehouse coverage."
    if extra.strip() not in note:
        payload["note"] = (note + extra).strip()
    return payload


def reset_for_tests(**overrides: Any) -> None:
    with _lock:
        _state.update({
            "start": DOCUMENTED_START,
            "end": DOCUMENTED_END,
            "precision": "month",
            "source": "documented",
            "refreshed_at": time.time(),  # skip public fetch in tests
            "refreshing": False,
        })
        _state.update(overrides)
