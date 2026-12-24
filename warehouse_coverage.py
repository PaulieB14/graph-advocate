"""Warehouse coverage dates and stale-data flag for POST /ask.

Coverage is derived from:
  1. dates observed in a successful /ask answer (when the question is about
     warehouse size or date range),
  2. the public x402-watch /ask page (free GET, cached; never a paid query),
  3. the documented window already recorded in this repo (May 2025 → Jun 2026).

A hard-coded end date is only the last fallback. Refreshing the warehouse is
out of scope; this module only reports the window the answers actually cover.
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

_ISO_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_MDY_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|"
    r"Oct|Nov|Dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
    re.I,
)
_MY_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|"
    r"Oct|Nov|Dec)\.?\s+(20\d{2})\b",
    re.I,
)
_WINDOW_RE = re.compile(
    r"(May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?|Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|"
    r"Apr(?:il)?)\s+(20\d{2})\s*(?:→|->|–|-|to)\s*"
    r"(May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
    r"Nov(?:ember)?|Dec(?:ember)?|Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|"
    r"Apr(?:il)?)\s+(20\d{2})",
    re.I,
)
_COVERAGE_Q_RE = re.compile(
    r"\b(date range|coverage|how many settlement rows|warehouse|"
    r"what is the date|rows are in)\b",
    re.I,
)

_lock = threading.Lock()
_state: dict[str, Any] = {
    "start": DOCUMENTED_START,
    "end": DOCUMENTED_END,
    "precision": "month",
    "source": "documented",
    "row_count": None,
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


def _parse_dates(text: str) -> list[str]:
    found: list[str] = []
    for m in _ISO_RE.finditer(text or ""):
        found.append(m.group(1))
    for m in _MDY_RE.finditer(text or ""):
        month = _MONTHS.get(m.group(1).lower().rstrip("."))
        if not month:
            continue
        try:
            found.append(date(int(m.group(3)), month, int(m.group(2))).isoformat())
        except ValueError:
            continue
    return found


def _parse_month_window(text: str) -> tuple[str, str] | None:
    m = _WINDOW_RE.search(text or "")
    if not m:
        return None
    sm = _MONTHS.get(m.group(1).lower())
    em = _MONTHS.get(m.group(3).lower())
    if not sm or not em:
        return None
    return f"{int(m.group(2)):04d}-{sm:02d}", f"{int(m.group(4)):04d}-{em:02d}"


def observe_from_ask(question: str, answer: str, sql_trace: Any = None) -> None:
    """Update cached coverage when this answer actually states the warehouse window."""
    blob = answer or ""
    if sql_trace:
        blob += "\n" + str(sql_trace)
    if not (_COVERAGE_Q_RE.search(question or "") or _COVERAGE_Q_RE.search(blob)):
        return
    days = _parse_dates(blob)
    row_count = None
    m = re.search(r"\b(\d{1,3}(?:,\d{3}){2,}|\d{6,})\b", answer or "")
    if m:
        try:
            row_count = int(m.group(1).replace(",", ""))
        except ValueError:
            row_count = None
    with _lock:
        if len(days) >= 2:
            start, end = min(days), max(days)
            _state.update(start=start, end=end, precision="day", source="observed_from_answer")
        else:
            window = _parse_month_window(blob)
            if window and _state.get("precision") != "day":
                _state.update(start=window[0], end=window[1], precision="month",
                              source="observed_from_answer")
        if row_count:
            _state["row_count"] = row_count


def _apply_public_page(html: str) -> None:
    window = _parse_month_window(html or "")
    if not window:
        return
    with _lock:
        # Exact day bounds observed from a warehouse answer win over month copy.
        if _state.get("precision") == "day" and _state.get("source") == "observed_from_answer":
            return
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
        row_count = _state["row_count"]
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
        "age_days": age_days,
        "as_of": today.isoformat(),
    }
    if row_count:
        out["row_count"] = row_count
    return out


def coverage_sentence(cov: dict[str, Any] | None = None, now: date | datetime | None = None) -> str:
    cov = cov or snapshot(now)
    start, end = cov["start"], cov["end"]
    text = f"Warehouse coverage: {start} to {end}."
    if cov.get("stale"):
        age = cov.get("age_days")
        age_bit = f"{age} days old" if isinstance(age, int) else "out of date"
        text += (
            f" STALE: the newest settlement in this warehouse is {age_bit} "
            f"(as of {cov.get('as_of')}), so these figures describe that historical "
            "window rather than current x402 activity."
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


def attach_to_payload(payload: dict, question: str, now: date | datetime | None = None) -> dict:
    """Add machine-readable coverage and reader-visible wording. Existing fields stay."""
    observe_from_ask(question, str(payload.get("answer") or ""), payload.get("sql_trace"))
    cov = snapshot(now)
    sentence = coverage_sentence(cov, now)
    payload["warehouse_coverage"] = cov
    payload["data_stale"] = bool(cov["stale"])
    answer = str(payload.get("answer") or "")
    if sentence not in answer:
        payload["answer"] = sentence + ("\n\n" + answer if answer else "")
    return payload


def reset_for_tests(**overrides: Any) -> None:
    with _lock:
        _state.update({
            "start": DOCUMENTED_START,
            "end": DOCUMENTED_END,
            "precision": "month",
            "source": "documented",
            "row_count": None,
            "refreshed_at": time.time(),  # skip public fetch in tests
            "refreshing": False,
        })
        _state.update(overrides)
