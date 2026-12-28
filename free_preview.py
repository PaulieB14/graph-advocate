"""Free preview teaser for unpaid callers who hit the x402 paywall.

Zero-cost: pure keyword -> curated-source templates, no LLM and no gateway call.
The teaser is added as an EXTRA field (`free_preview`) next to the standard
x402 fields; it never alters `x402Version`, `accepts`, `resource` or the
`payment-required` header. GA_FREE_PREVIEW=0 disables it.

Rate limits (in-memory, per process): PER_CALLER_PER_HOUR per caller key and
GLOBAL_PER_DAY overall; over-limit callers just get the normal 402.

Where a verified, runnable subgraph query exists for the matched topic (Uniswap V3,
Aave V3, Compound V3, ENS, Polymarket, Curve, x402, Lido Lend — see live_preview.py) the preview also carries
`live_preview`: the top 3 REAL rows, cached ~10 min, with a 3.5s timeout and a silent
fallback to the static example. build() may therefore block up to ~3.5s on a cache
miss; async callers must run it via asyncio.to_thread.

Each matched topic may include a static `example` (GraphQL stub or HTTP
request shape) clearly labeled as an example, not live data. Served previews
emit a structured `free_preview_served` log line (topic + path only).
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any

log = logging.getLogger(__name__)

# A static preview costs nothing, and a live one is served from a ~10 min cache
# (live_preview.py has its own gateway-spend budget), so these limits only stop
# scripted hammering. They were 3/hour per key and 2,000/day overall; behind
# Railway's edge many unrelated callers can share one client IP, so 3/hour
# silently denied most first-time callers a preview.
PER_CALLER_PER_HOUR = int(os.environ.get("GA_FREE_PREVIEW_PER_HOUR", "30"))
GLOBAL_PER_DAY = int(os.environ.get("GA_FREE_PREVIEW_PER_DAY", "30000"))

_lock = threading.Lock()
_hits: dict[str, list[float]] = {}
_day = {"d": "", "n": 0}

_PROBE_RE = re.compile(
    r"^\s*(ping|pong|hi|hello|hey|test|status|health|healthcheck|ok|ready)\W*$"
    r"|reply (only )?with (just |only )?(the )?(single )?word"
    r"|agentprobe|liveness|conformance probe|capability survey"
    r"|what can you do|state your useful capabilities|who are you|list (your )?(tools|capabilities|skills)"
    r"|do not (execute tools|run a paid|make purchases)|紫薇|hermes",
    re.I,
)

# Partnership / security-swarm pitch spam — conservative; only clear pitches.
_SPAM_PITCH_RE = re.compile(
    r"security\s+swarm|autonomous\s+evm\s+security|pre-?sign\s+protection"
    r"|tx-?firewall|fast-ping\s*\(\$?|workers\.dev/api"
    r"|partner(ship)?\s+with\s+us|integrate\s+our\s+(api|service|agent)"
    r"|we\s+offer\s+(paid\s+)?(protection|security|firewall)"
    r"|list\s+(us|our\s+api)\s+on\s+your"
    r"|deterministic\s+pre-?sign",
    re.I,
)

# Example helpers — always labeled as examples, never claimed live.
def _ex_graphql(query: str, note: str = "Illustrative GraphQL shape; not live data.") -> dict:
    return {"label": "example (not live data)", "kind": "graphql", "query": query.strip(), "note": note}


def _ex_http(method: str, path: str, body: dict, note: str = "Example request the paid answer would run; not live data.") -> dict:
    return {
        "label": "example (not live data)",
        "kind": "http",
        "request": {"method": method, "path": path, "body": body},
        "note": note,
    }


_UNI_V3_POOLS_GQL = """
{
  pools(first: 5, orderBy: volumeUSD, orderDirection: desc) {
    id
    feeTier
    volumeUSD
    token0 { symbol }
    token1 { symbol }
  }
}
""".strip()

_AAVE_LIQ_GQL = """
{
  liquidations(first: 5, orderBy: timestamp, orderDirection: desc, where: { amountUSD_gt: "50000" }) {
    id
    timestamp
    amountUSD
    collateralAsset
    principalAsset
  }
}
""".strip()

_AAVE_HF_GQL = """
{
  users(first: 5, orderBy: id, where: { borrowedReservesCount_gt: 0 }) {
    id
    borrowedReservesCount
    collateralReserve: reserves(where: { currentATokenBalance_gt: "0" }, first: 3) {
      reserve { symbol }
      currentATokenBalance
    }
  }
}
""".strip()

_ENS_GQL = """
{
  domains(first: 3, where: { name_ends_with: ".eth" }, orderBy: createdAt, orderDirection: desc) {
    name
    owner { id }
    expiryDate
    resolver { address }
  }
}
""".strip()

# (keywords, topic_id, source, endpoint, full_answer_includes, example_or_None)
_TOPICS: list[tuple[tuple[str, ...], str, str, str, str, dict | None]] = [
    (("kalshi",), "kalshi",
     "Kalshi public market API + Polymarket cross-venue reconciliation",
     "/kalshi/* and /kalshi-polymarket/*",
     "matched markets, price gaps and trader stats",
     _ex_http("POST", "/kalshi-polymarket/spread", {"query": "fed rate"},
              "Example paid endpoint + body. Not live data.")),
    (("polymarket",), "polymarket",
     "Polymarket subgraphs on The Graph (main 81Dm16Jj…, orderbook B9mm21…, PnL 6iGihL…)",
     "/polymarket/*",
     "trader PnL, positions, order flow and a ready-to-run GraphQL query",
     _ex_http("POST", "/polymarket/pnl-quick", {"wallet": "0xYOUR_WALLET"},
              "Example paid endpoint + body; replace wallet. Not live data.")),
    (("hyperliquid", "leverage", "perp"), "hyperliquid",
     "Hyperliquid info API (fills, positions, vaults)",
     "/hyperliquid/*",
     "wallet PnL, leverage, liquidation risk and fills",
     _ex_http("POST", "/hyperliquid/risk", {"user": "0xYOUR_WALLET"},
              "Example paid endpoint + body; replace user. Not live data.")),
    (("uniswap",), "uniswap",
     "Uniswap V2/V3/V4 official subgraphs (e.g. V3 Ethereum 5zvR82Qo…)",
     "/uniswap/* or /route",
     "ranked pools/tokens with a verified query and field-trap warnings (e.g. TVL fields)",
     _ex_graphql(_UNI_V3_POOLS_GQL,
                 "Example Uniswap V3 pools-by-volume query shape. Paid /route picks the right deployment per chain. Not live data.")),
    (("aave", "health factor", "liquidation"), "aave",
     "Aave V3 subgraphs (16 deployments across chains)",
     "/route",
     "liquidation events and/or position health (thresholds, HF), plus the exact GraphQL for the matching Aave V3 deployment",
     None),  # example chosen dynamically in build()
    (("curve",), "curve",
     "Curve / Messari-standard DEX subgraphs",
     "/route",
     "the right deployment per chain plus a working pool query",
     _ex_graphql(
         '{ pools(first: 5, orderBy: totalValueLockedUSD, orderDirection: desc) { id name totalValueLockedUSD } }',
         "Illustrative Curve/Messari pool query shape. Not live data.")),
    (("x402",), "x402",
     "x402 settlement warehouse (132M+ Base EIP-3009 settlements)",
     "/onchain-x402/address or /ask",
     "payer/payee totals and daily volume with the SQL trace",
     _ex_http("POST", "/onchain-x402/address", {"address": "0xYOUR_ADDRESS"},
              "Example paid endpoint + body. Not live data.")),
    (("ens", ".eth"), "ens",
     "ENS subgraph (5XqPmWe6…)",
     "/route",
     "name ownership, expiries and resolver records",
     _ex_graphql(_ENS_GQL, "Example ENS domains query shape. Not live data.")),
    (("balance", "holder", "transfer", "token", "erc20", "nft", "swap"), "token-api",
     "The Graph Token API (EVM/SVM/TVM balances, transfers, holders, swaps, NFTs)",
     "/route",
     "the exact Token API endpoint + params for your chain",
     _ex_http("GET", "/route", {"request": "top USDC holders on Ethereum"},
              "Paid /route returns the Token API path + params. This body is an example question, not live data.")),
    (("lido", "steth", "wsteth", "liquid staking"), "lido",
     "Official Lido stETH staking subgraph (Sxx812Xg…): rewards, APR, totals",
     "/route",
     "stETH staking APR, oracle reward reports and total pooled ETH, plus a ready query",
     _ex_graphql(
         '{ totalRewards(first: 5, orderBy: block, orderDirection: desc) { apr totalRewards blockTime } }',
         "Example Lido staking rewards query (official Lido subgraph). Not live data.")),
    (("compound", "morpho", "lending", "borrow"), "lending",
     "Messari-standard lending subgraphs",
     "/route",
     "the best deployment for that protocol/chain plus a ready query",
     _ex_graphql(
         '{ markets(first: 5, orderBy: totalValueLockedUSD, orderDirection: desc) { id inputToken { symbol } totalValueLockedUSD } }',
         "Illustrative Messari lending markets query shape. Not live data.")),
]
# Lido Lend (WETH/wstETH lending, Morpho Blue fork) has its own subgraph; it used to
# fall into the Messari "lending" bucket via the word "lido", which does not index it.
_LIDO_LEND_TOPIC = (
    "lido-lend",
    "Lido Lend subgraph (CYN2yvoi…, Ethereum): market, borrower health, settlements; "
    "live health via Graph Advocate /lido-lend",
    "/lido-lend and /lido-lend/position",
    "every borrower's LIVE health factor (riskiest first), LTV and liquidation distance, IRM rates, "
    "oracle vs Chainlink stETH/ETH gap, controller pause/freeze/cap, settlements and 30-day history",
    _ex_http("POST", "/lido-lend/position", {"address": "0xYOUR_ADDRESS"},
             "Example paid endpoint + body ($0.01; the full market report is POST /lido-lend at $0.05). Not live data."),
)
_FALLBACK = ("fallback", "The Graph Network (15,500+ subgraphs), Token API and Substreams",
             "/route", "the best-matching subgraph/endpoint, why, and a ready-to-run query", None)


def enabled() -> bool:
    return os.environ.get("GA_FREE_PREVIEW", "1").strip().lower() not in ("0", "false", "off", "no")


def is_spam_pitch(text: str | None) -> bool:
    """True for obvious partnership / security-swarm pitches (no preview)."""
    if not text:
        return False
    return bool(_SPAM_PITCH_RE.search(text))


_V1_POLL_RE = re.compile(r"(?:^|\b)(?:poll\s+)?/v1/[a-z0-9_./?-]+", re.I)
_BASIS_RE = re.compile(r"\bbasis\b", re.I)
_QUERY_VOLUME_RE = re.compile(
    r"\bsubgraphs?\b.{0,48}\b(?:query[- ]volume|most queried|query volume|leaderboard)\b"
    r"|\b(?:query[- ]volume|most queried|top queried).{0,48}\bsubgraphs?\b"
    r"|\bwhich subgraph has the most (?:query )?volume\b",
    re.I,
)

_BASIS_TOPIC = (
    "uniswap-basis",
    "Uniswap spot vs Hyperliquid perp basis (cross-venue JOIN)",
    "/uniswap/basis",
    "spot price, perp price, basis_pct and a perp_premium/perp_discount/aligned signal",
    _ex_http("POST", "/uniswap/basis", {"coin": "ETH", "chain": "ethereum"},
             "Example paid endpoint + body for Uniswap vs Hyperliquid basis. Not live data."),
)
_QUERY_VOLUME_TOPIC = (
    "subgraph-query-volume",
    "Graph Network subgraph registry ranked by query volume (QoS / registry)",
    "/route",
    "the subgraphs with the most query volume, not DEX pool lifetime volume",
    None,
)


def is_real_question(text: str | None) -> bool:
    if not text:
        return False
    t = text.strip()
    short_ok = bool(re.search(r"[a-z0-9-]\.eth\b|\b0x[0-9a-fA-F]{6,}", t))  # "resolve nick.eth" is a real question
    v1_poll = bool(_V1_POLL_RE.search(t))
    if not v1_poll and (len(t) < 12 or (len(t.split()) < 3 and not (short_ok and len(t.split()) >= 2))):
        return False
    if is_spam_pitch(t):
        return False
    return not _PROBE_RE.search(t)


def caller_key_from_headers(headers: dict[str, str] | None, client_host: str | None = None) -> str:
    """Stable per-caller key for the preview limiter.

    Railway's edge OVERWRITES X-Real-IP / X-Forwarded-For (client-supplied copies are
    dropped), and documents X-Real-IP as the client's remote IP. We never trust the
    leftmost client-supplied hop. Because the edge address can be shared by many
    clients (CDN in front), the IP is combined with a short hash of the User-Agent,
    so two different agents behind the same address get separate budgets.
    `headers` keys must be lower-case.
    """
    import hashlib
    h = headers or {}
    ip = (h.get("x-real-ip") or "").strip()
    if not ip:
        xff = (h.get("x-forwarded-for") or "").split(",")
        ip = xff[-1].strip() if xff and xff[-1].strip() else (client_host or "anon")
    ua = (h.get("user-agent") or "").strip()
    uah = hashlib.sha1(ua.encode("utf-8", "ignore")).hexdigest()[:8] if ua else "noua"
    return f"ip:{ip}:{uah}"


def _allow(key: str) -> bool:
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    with _lock:
        if _day["d"] != today:
            _day.update(d=today, n=0)
        if _day["n"] >= GLOBAL_PER_DAY:
            return False
        h = [x for x in _hits.get(key, []) if now - x < 3600]
        if len(h) >= PER_CALLER_PER_HOUR:
            _hits[key] = h
            return False
        h.append(now)
        _hits[key] = h
        if len(_hits) > 20000:
            _hits.clear()
        _day["n"] += 1
        return True


_ASKS_QUERY_RE = re.compile(r"\bgraphql\b|\bgraph ql\b|\b(the|a|exact|working|ready)\s+query\b|\bquery (for|to)\b")


def _graphql_for_request(live_prev: dict | None, example: dict | None) -> dict | None:
    """GraphQL the caller asked for: the verified live query when rows were fetched,
    else the topic's example query shape (labelled as an example)."""
    if live_prev and live_prev.get("query"):
        q = live_prev["query"]
        kind = "rpc" if str(q).startswith("eth_call") else "graphql"
        return {"kind": kind, "query": q, "live": True,
                "label": "query used for the live rows in live_preview" if kind == "graphql"
                else "on-chain reads used for the live rows in live_preview"}
    if example and example.get("kind") == "graphql" and example.get("query"):
        return {"kind": "graphql", "query": example["query"], "live": False,
                "label": "example query shape (not run; paid answer returns the verified query)"}
    return None


def _match_topic(low: str) -> tuple[str, str, str, str, dict | None]:
    """Return (topic_id, source, endpoint, full_answer_includes, example)."""
    try:
        import lido_lend_intel as _ll
        if _ll.is_lido_lend_question(low):
            return _LIDO_LEND_TOPIC
    except Exception:
        pass
    if _BASIS_RE.search(low) and (
            re.search(r"\buniswap\b|\bspot\b", low) and re.search(r"\bhyperliquid\b|\bperp", low)):
        return _BASIS_TOPIC
    if _QUERY_VOLUME_RE.search(low) and not re.search(r"\bcurve\b", low):
        return _QUERY_VOLUME_TOPIC
    for kws, tid, s, e, f, ex in _TOPICS:
        # ".eth" is a suffix ("vitalik.eth"), so the leading-boundary rule below can never
        # match it; names fell through to the generic fallback topic.
        # Leading boundary always; trailing boundary for words that are prefixes of other words
        # ("balance" in "balancer", "ens" in "ensure") - token-api words allow a plural "s".
        tail = r"s?(?![a-z0-9])" if tid == "token-api" else (r"(?![a-z0-9])" if tid == "ens" else "")
        if any(re.search(r"(?<![a-z0-9])" + re.escape(k) + tail, low) for k in kws) or (
                tid == "ens" and re.search(r"[a-z0-9-]\.eth\b", low)):
            if tid == "aave":
                if "liquidation" in low:
                    f = ("recent liquidation events (amounts, collateral/principal assets, "
                         "timestamps) plus the exact GraphQL for the matching Aave V3 deployment")
                    ex = _ex_graphql(
                        _AAVE_LIQ_GQL,
                        "Example liquidation-query shape (field names vary by deployment). "
                        "Paid /route returns the verified query. Not live data.")
                else:
                    f = ("position health / health-factor style fields, liquidation thresholds, "
                         "and the exact GraphQL for the matching Aave V3 deployment")
                    ex = _ex_graphql(
                        _AAVE_HF_GQL,
                        "Example borrowed-user query shape. Paid /route returns the verified query. Not live data.")
            return tid, s, e, f, ex
    tid, s, e, f, ex = _FALLBACK
    return tid, s, e, f, ex


def live_for_text(text: str | None, price: str = "$0.01") -> dict | None:
    """live_preview for a question without building the whole teaser (used on free A2A answers).
    Blocking up to ~3.5s on a cache miss; async callers use asyncio.to_thread."""
    if not enabled() or not is_real_question(text):
        return None
    low = (text or "").lower()
    topic = _match_topic(low)[0]
    if topic == "fallback":
        return None
    try:
        import live_preview as _lp
        return _lp.build(topic, low, price=price)
    except Exception as exc:
        log.warning("live preview failed: %s", type(exc).__name__)
        return None


def _feedback_ask() -> dict | None:
    """Short ERC-8004 rating invite from feedback_invite (no invented addresses)."""
    try:
        from feedback_invite import FEEDBACK
        return FEEDBACK
    except Exception:
        return None


_WAREHOUSE_Q_RE = re.compile(
    r"\b(?:warehouse|settlement rows?|date range|x402 settlements? warehouse|"
    r"settlements warehouse)\b",
    re.I,
)


def _is_ask_pay_url(pay_url: str | None) -> bool:
    path = (pay_url or "").split("?", 1)[0].rstrip("/")
    return path.endswith("/ask")


def _is_warehouse_question(text: str | None) -> bool:
    return bool(text and _WAREHOUSE_Q_RE.search(text))


def _ask_warehouse_preview(question: str, pay_url: str, price: str) -> dict[str, Any]:
    """Unpaid /ask preview for a warehouse question. No row count, no paid answer."""
    from warehouse_coverage import coverage_sentence, snapshot
    cov = snapshot()
    sentence = coverage_sentence(cov)
    return {
        "free": True,
        "teaser": (
            "POST /ask answers this from the x402 Base settlements warehouse. "
            + sentence
        ),
        "full_answer_includes": (
            "a natural-language answer plus the SQL trace, and the warehouse "
            "coverage window with a stale-data flag"
        ),
        "warehouse_coverage": cov,
        "cta": (
            f"Pay {price} USDC on Base for the full answer: re-POST the same body to {pay_url} "
            "with an x402 `X-PAYMENT` header (any x402 SDK, e.g. x402-fetch / x402-axios, signs and retries automatically)."
        ),
        "preview_kind": "source_recommendation",
        "live_rows_note": (
            "No live rows for this question: the paid /ask answer is warehouse Q&A "
            "with the SQL trace, not a subgraph ranking."
        ),
    }


def build(text: str | None, caller_key: str | None, pay_url: str = "https://graphadvocate.com/route",
          price: str = "$0.01", live: bool = True) -> dict | None:
    """Return the teaser dict, or None (disabled / probe / spam / rate-limited).

    Synchronous and may block ~3.5s on a live-preview cache miss (see module doc).
    """
    if not enabled() or not is_real_question(text):
        return None
    if not _allow(caller_key or "anon"):
        return None
    try:
        import self_service as _ss
        if _ss.is_self_service_question(text):
            out = _ss.preview_teaser(text or "", price=price)
            log.info("free_preview_served topic=self-service path=/route live=False")
            return out
    except Exception as exc:
        log.warning("self-service preview failed: %s", type(exc).__name__)
    if _is_ask_pay_url(pay_url) and _is_warehouse_question(text):
        out = _ask_warehouse_preview(text or "", pay_url=pay_url, price=price)
        fb = _feedback_ask()
        if fb:
            out["feedback"] = fb
        log.info("free_preview_served topic=ask-warehouse path=/ask live=False")
        return out
    low = (text or "").lower()
    topic, src, ep, full, example = _match_topic(low)
    out: dict[str, Any] = {
        "free": True,
        "teaser": f"Best source for this: {src}. Graph Advocate serves it via {ep}.",
        "full_answer_includes": full,
        "cta": f"Pay {price} USDC on Base for the full breakdown: re-POST the same body to {pay_url} "
               "with an x402 `X-PAYMENT` header (any x402 SDK, e.g. x402-fetch / x402-axios, signs and retries automatically).",
    }
    live_prev = None
    if live and topic != "fallback":
        try:
            import live_preview as _lp
            live_prev = _lp.build(topic, low, price=price)
        except Exception as exc:  # never let the live path break the free preview
            log.warning("live preview failed: %s", type(exc).__name__)
    if live_prev:
        out["live_preview"] = live_prev
        out["teaser"] = (f"Live from {live_prev['source']['name']} (top {live_prev['row_count']} rows below). "
                         f"Best source for this: {src}. Graph Advocate serves it via {ep}.")
        out["cta"] = (f"These are real, live rows. Pay {price} USDC on Base to get the full list, other chains, "
                      f"filters/time windows and follow-up questions plus the verified query: re-POST the same body to "
                      f"{pay_url} with an x402 `PAYMENT-SIGNATURE` (v2) or `X-PAYMENT` header "
                      "(any x402 SDK, e.g. x402-fetch / x402-axios, signs and retries automatically).")
    if example:
        if live_prev:
            example = dict(example, label="example query shape (illustrative; the real rows are in live_preview)")
        out["example"] = example
    out["preview_kind"] = "live_rows" if live_prev else "source_recommendation"
    if not live_prev:
        out["live_rows_note"] = ("No live rows for this question: this preview is a source recommendation. "
                                 "Live top-3 rows are included when a verified live query matches the topic.")
    if _ASKS_QUERY_RE.search(low):
        gq = _graphql_for_request(live_prev, example)
        if gq:
            out["graphql_query"] = gq
    fb = _feedback_ask()
    if fb:
        out["feedback"] = fb
    # Structured line for daily checks — topic + path only (no question text / PII).
    log.info("free_preview_served topic=%s path=%s live=%s", topic, ep.split()[0] if ep else "/route",
             bool(live_prev))
    return out
