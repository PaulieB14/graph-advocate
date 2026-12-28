"""Live top-3 rows for the free preview (the 402 body shown to unpaid callers).

Until now a free reply only said WHERE the data lives plus an "example (not
live data)" query. Buyers on x402 pay for data they can use immediately, so
for topics with a known, runnable subgraph query we execute it and return the
top 3 real rows, formatted (`numfmt`), under `live_preview`.

Cost / safety rules (most traffic is bots):
  * 3.5s hard timeout; any failure / GraphQL error / empty result -> None, and
    the caller silently keeps the static example.
  * Results cached in memory per (subgraph, query) for GA_LIVE_PREVIEW_TTL_S
    (default 600s); failures are negative-cached for 60s so a dead subgraph is
    not hammered.
  * At most GA_LIVE_PREVIEW_MAX_INFLIGHT (default 4) concurrent gateway calls;
    beyond that we fall back instead of queueing.
  * Never runs for the generic fallback topic, for user-specific questions
    (wallet / pool addresses, health factors), or when another chain / protocol
    version than the one we have a verified subgraph for is named.
  * GA_LIVE_PREVIEW=0 disables it.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Callable

import numfmt
from subgraph_exec import GATEWAY_URL, _api_key

log = logging.getLogger(__name__)

TOP_N = 3
TIMEOUT_S = 3.5
TTL_S = float(os.environ.get("GA_LIVE_PREVIEW_TTL_S", "600"))
NEG_TTL_S = 120.0
PAID_TOP_N = 25
PAID_TIMEOUT_S = 8.0
MAX_INFLIGHT = int(os.environ.get("GA_LIVE_PREVIEW_MAX_INFLIGHT", "4"))
_MAX_CACHE = 200

_cache: dict[tuple[str, str], tuple[float, Any]] = {}  # key -> (expires_at, payload | None)
_cache_lock = threading.Lock()
_inflight = threading.BoundedSemaphore(MAX_INFLIGHT)

# Gateway spend guard: cache hits are free, so this only bounds UNCACHED fetches
# (new questions/topics). ~600/hour is far above real demand and far below a flood.
UNCACHED_PER_HOUR = int(os.environ.get("GA_LIVE_PREVIEW_UNCACHED_PER_HOUR", "600"))
_spend = {"h": "", "n": 0}


def _spend_ok() -> bool:
    hour = time.strftime("%Y-%m-%d-%H", time.gmtime())
    with _cache_lock:
        if _spend["h"] != hour:
            _spend.update(h=hour, n=0)
        if _spend["n"] >= UNCACHED_PER_HOUR:
            return False
        _spend["n"] += 1
        return True

UNI_V3_ETH = "5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV"
AAVE_V3_ETH = "JCNWRypm7FYwV8fx5HhzZPSFaMxgkPuw4TnR3Gpi81zk"
COMPOUND_V3_ETH = "AwoxEZbiWLvv6e3QdvdMZw4WDURdGbvPfHmZRc8Dpfz9"
ENS_SUBGRAPH = "5XqPmWe6gjyrJtFn9cLy237i4cWw2j9HcUJEXsP5qGtH"
POLYMARKET_MAIN = "81Dm16JjuFSrqz813HysXoUPvzTwE7fsfPk2RTf66nyC"  # fresh; polymarket-v2-main (FjHkLw5U…) stopped indexing in May 2026
POLYMARKET_PNL = "6iGihLdrPygidk3h61e4Bnbr2yREof5STEguPuenhSfT"  # polymarket-v2-pnl: per-account realizedPnl
CURVE_ETH = "6NkLKJQbjtpYir45Pvj61gvTkLeunEeEBFXGwisC35TB"  # Convex Community Curve subgraph (Ethereum), fresh
X402_OMNIGRAPH = "Cb56epg3EvQ6JRpPfknbkM54QxpzTvLa7mwKNQQfUyoj"  # PaulieB14/x402-omnigraph (Base)

# Verified 2026-11-11: sane rows, fresh index, sub-second. (Uniswap V3 Arbitrum/Polygon timed out
# or lacked `pools`; Aave V3 Base/Optimism errored/empty; Curve ranks spam pools by TVL; polymarket-v2-main stale.)
UNI_V3 = {"ethereum": (UNI_V3_ETH, "Uniswap V3 Ethereum"),
          "base": ("43Hwfi3dJSoGpyas9VwNoDAv55yjgGrPpNSmbQZArzMG", "Uniswap V3 Base"),
          "optimism": ("Cghf4LfVqPiFw6fp6Y5X5Ubc8UpmUhSfJL82zwiBFLaj", "Uniswap V3 Optimism")}
AAVE_V3 = {"ethereum": (AAVE_V3_ETH, "Aave V3 Ethereum"),
           "polygon": ("6yuf1C49aWEscgk5n9D1DekeG1BCk5Z9imJYJT3sVmAT", "Aave V3 Polygon"),
           "arbitrum": ("4xyasjQeREe7PxnF6wVdobZvCw5mhoHZq3T7guRpuNPf", "Aave V3 Arbitrum"),
           "avalanche": ("72Cez54APnySAn6h8MswzYkwaL9KjvuuKnKArnPJ8yxb", "Aave V3 Avalanche"),
           "gnosis": ("GiNMLDxT1Bdn2dQZxjQLmW24uwpc3geKUBW8RP6oEdg", "Aave V3 Gnosis")}

_CHAIN_WORDS = {
    "ethereum": r"ethereum|mainnet|\beth\b",
    "base": r"\bbase\b",
    "arbitrum": r"arbitrum",
    "optimism": r"optimism|op mainnet",
    "polygon": r"polygon|matic",
    "avalanche": r"avalanche|avax",
    "gnosis": r"gnosis",
}
_OTHER_CHAIN_RE = re.compile(
    r"\b(arbitrum|base|polygon|matic|optimism|op mainnet|avalanche|avax|bsc|bnb|gnosis|celo|linea|scroll"
    r"|zksync|solana|blast|unichain|fantom|sonic|mantle|berachain|tron)\b")


def _chain_of(low: str, supported: dict[str, Any]) -> str | None:
    """Chain the question asks about: 'ethereum' by default, or one of `supported`.
    None when it names a chain we have no verified subgraph for (or several)."""
    named = [c for c, rx in _CHAIN_WORDS.items() if c != "ethereum" and re.search(r"\b(?:%s)\b" % rx, low)]
    other = _OTHER_CHAIN_RE.findall(low)
    if len(named) > 1:
        return None
    if named:
        return named[0] if named[0] in supported else None
    if other:  # a chain outside _CHAIN_WORDS (bsc, linea, solana...)
        return None
    return "ethereum" if "ethereum" in supported else None


_ADDRESS_RE = re.compile(r"0x[0-9a-f]{2,}")
_UNI_INTENT_RE = re.compile(r"\b(top|biggest|largest|most|best|highest|rank\w*|volume|pools?|liquid\w*)\b")
_UNI_TVL_RE = re.compile(r"\btvl\b|total value locked|\bliquidity\b|\blocked\b")
_UNI_OTHER_VERSION_RE = re.compile(r"\bv(2|4)\b|\buniswap\s*(2|4)\b")
_UNI_VOLUME_RE = re.compile(r"\bvolumes?\b|\btrad(ed|ing)\b")
# A "by volume" question that does NOT say all-time/lifetime is answered with 24h volume (see _uniswap).
_UNI_LIFETIME_RE = re.compile(
    r"\ball[- ]?time\b|\blifetime\b|\bcumulative\b|\bsince (launch|inception|creation|genesis)\b|\bever\b|\bhistoric\w*\b")
_AAVE_INTENT_RE = re.compile(r"\b(top|biggest|largest|markets?|reserves?|tvl|supply|deposits?|borrow\w*|total value|rank\w*)\b")
_AAVE_USER_RE = re.compile(r"health factor|\bhf\b|my (position|wallet)")
_COMPOUND_INTENT_RE = _AAVE_INTENT_RE
_ENS_NAME_RE = re.compile(r"(?<![a-z0-9.-])((?:[a-z0-9-]{1,63}\.){1,3}eth)\b")
_ENS_RECENT_RE = re.compile(r"\b(recent\w*|latest|newest|new(ly)?\s+regist\w*|just regist\w*)\b")
# A subgraph that stopped indexing serves frozen numbers that look live (Polymarket V2-main
# was 192 days behind when this guard was added). Anything older than this falls back.
MAX_INDEX_AGE_S = int(os.environ.get("GA_LIVE_PREVIEW_MAX_AGE_S", str(6 * 3600)))


def enabled() -> bool:
    return os.environ.get("GA_LIVE_PREVIEW", "1").strip().lower() not in ("0", "false", "off", "no")


# --------------------------------------------------------------------------
# row formatters: (gql `data`) -> list[dict]
# --------------------------------------------------------------------------

def _iso(ts: Any) -> str | None:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _day(ts: Any) -> str | None:
    try:
        return time.strftime("%Y-%m-%d", time.gmtime(int(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _raw(value: Any, places: int = 2) -> str | None:
    return numfmt.round_decimal(value, places)


def _rows_uniswap_pools(data: dict) -> list[dict]:
    out = []
    for i, p in enumerate(data.get("pools") or [], 1):
        t0 = (p.get("token0") or {}).get("symbol") or "?"
        t1 = (p.get("token1") or {}).get("symbol") or "?"
        out.append({
            "rank": i, "pool": f"{t0}/{t1}", "fee": numfmt.format_fee_tier(p.get("feeTier")),
            "volume_usd_lifetime": numfmt.format_usd(p.get("volumeUSD")),
            "tvl_usd": numfmt.format_usd(p.get("totalValueLockedUSD")),
            "pool_id": p.get("id"),
            "raw": {"volumeUSD": _raw(p.get("volumeUSD")), "totalValueLockedUSD": _raw(p.get("totalValueLockedUSD"))},
        })
    return out


def _rows_uniswap_day_pools(data: dict) -> list[dict]:
    """poolDayDatas rows (one UTC day) -> pool rows ranked by that day's volume, lifetime kept for context."""
    out = []
    for i, d in enumerate(data.get("poolDayDatas") or [], 1):
        p = d.get("pool") or {}
        t0 = (p.get("token0") or {}).get("symbol") or "?"
        t1 = (p.get("token1") or {}).get("symbol") or "?"
        out.append({
            "rank": i, "pool": f"{t0}/{t1}", "fee": numfmt.format_fee_tier(p.get("feeTier")),
            "volume_usd_24h": numfmt.format_usd(d.get("volumeUSD")),
            "volume_usd_lifetime": numfmt.format_usd(p.get("volumeUSD")),
            "tvl_usd": numfmt.format_usd(p.get("totalValueLockedUSD")),
            "day": _day(d.get("date")),
            "pool_id": p.get("id"),
            "raw": {"volumeUSD_24h": _raw(d.get("volumeUSD")), "volumeUSD_lifetime": _raw(p.get("volumeUSD")),
                    "totalValueLockedUSD": _raw(p.get("totalValueLockedUSD"))},
        })
    return out


def _rows_lending_markets(data: dict) -> list[dict]:
    out = []
    for i, m in enumerate(data.get("markets") or [], 1):
        out.append({
            "rank": i, "market": m.get("name"), "asset": (m.get("inputToken") or {}).get("symbol"),
            "tvl_usd": numfmt.format_usd(m.get("totalValueLockedUSD")),
            "deposits_usd": numfmt.format_usd(m.get("totalDepositBalanceUSD")),
            "borrows_usd": numfmt.format_usd(m.get("totalBorrowBalanceUSD")),
            "raw": {"totalValueLockedUSD": _raw(m.get("totalValueLockedUSD")),
                    "totalBorrowBalanceUSD": _raw(m.get("totalBorrowBalanceUSD"))},
        })
    return out


def _rows_aave_liquidations(data: dict) -> list[dict]:
    out = []
    for i, x in enumerate(data.get("liquidates") or [], 1):
        out.append({
            "rank": i, "time": _iso(x.get("timestamp")), "market": (x.get("market") or {}).get("name"),
            "collateral_asset": (x.get("asset") or {}).get("symbol"),
            "amount_usd": numfmt.format_usd(x.get("amountUSD")), "tx": x.get("hash"),
            "raw": {"amountUSD": _raw(x.get("amountUSD"))},
        })
    return out


def _rows_ens_domains(data: dict) -> list[dict]:
    out = []
    for i, d in enumerate(data.get("domains") or [], 1):
        out.append({
            "rank": i, "name": d.get("name"),
            "owner": (d.get("owner") or {}).get("id"),
            "resolved_address": (d.get("resolvedAddress") or {}).get("id"),
            "registered": _iso(d.get("createdAt")), "expires": _iso(d.get("expiryDate")),
        })
    return out


def _rows_polymarket_global(data: dict) -> list[dict]:
    out = []
    for g in data.get("globals") or []:
        out.append({
            "scope": "Polymarket protocol totals (cumulative)",
            "traders": numfmt.format_count(g.get("numTraders")),
            "markets_total": numfmt.format_count(g.get("numConditions")),
            "markets_open": numfmt.format_count(g.get("numOpenConditions")),
        })
    return out


# --------------------------------------------------------------------------
# specs: topic -> fn(lowercased question) -> spec | None
# --------------------------------------------------------------------------

def _spec(sid: str, name: str, network: str, query: str, rows: Callable[[dict], list[dict]],
          scope: str, note_extra: str = "", *, window: str | None = None,
          fallback: Callable[[], dict | None] | None = None) -> dict:
    return {"subgraph_id": sid, "name": name, "network": network, "query": query,
            "rows": rows, "scope": scope, "note_extra": note_extra, "window": window, "fallback": fallback}


def last_complete_utc_day(now: float | None = None) -> int:
    """Unix start of the most recent COMPLETE UTC day (what poolDayDatas.date holds)."""
    return (int(now if now is not None else time.time()) // 86400 - 1) * 86400


_UNI_TOKEN_STOP = {
    "the", "this", "that", "a", "an", "token", "tokens", "volume", "tvl", "pool", "pools",
    "ethereum", "mainnet", "eth", "base", "arbitrum", "optimism", "polygon", "uniswap", "v3",
    "top", "all", "each", "day", "week", "hour", "usd", "price", "liquidity", "fee", "fees",
    "traders", "trader", "venue", "trend", "deepest", "biggest", "largest", "swap", "swaps",
}


def _uni_token_symbol(low: str) -> str | None:
    """Token named by the caller, e.g. 'deepest Uniswap venue ... for PEPE on Ethereum'."""
    for m in re.finditer(r"(?:\bfor|\bof|\$)\s*\$?([a-z][a-z0-9]{1,11})\b", low):
        sym = m.group(1)
        if sym not in _UNI_TOKEN_STOP and not sym.isdigit():
            return sym.upper()
    m = re.search(r"\b([a-z][a-z0-9]{1,11})\s+(?:token|pools?)\b", low)
    if m and m.group(1) not in _UNI_TOKEN_STOP and m.group(1) not in ("uniswap",):
        return m.group(1).upper()
    return None


def _uniswap(low: str, n: int = TOP_N) -> dict | None:
    if _UNI_OTHER_VERSION_RE.search(low) or _ADDRESS_RE.search(low):
        return None
    token = _uni_token_symbol(low)
    if not token and not _UNI_INTENT_RE.search(low):
        return None
    chain = _chain_of(low, UNI_V3)
    if chain is None:
        return None
    sid, name = UNI_V3[chain]
    if token:
        return _uniswap_token_spec(sid, name, chain, token, n)
    if _UNI_TVL_RE.search(low):
        return _spec(
            sid, name, chain,
            "{ _meta { block { number timestamp } } pools(first: %d, orderBy: totalValueLockedUSD, orderDirection: desc, "
            "where: { volumeUSD_gt: \"1000000000\" }) "
            "{ id feeTier volumeUSD totalValueLockedUSD token0 { symbol } token1 { symbol } } }" % n,
            _rows_uniswap_pools, f"Top Uniswap V3 pools on {chain.capitalize()} by TVL (total value locked, USD)",
            "Ranked by current total value locked. Only pools with >$1B lifetime volume are ranked: the raw TVL "
            "ranking is dominated by spam/fake-token pools with absurd TVL. Volume shown is cumulative, not 24h.")
    def _lifetime() -> dict:
        return _spec(
            sid, name, chain,
            "{ _meta { block { number timestamp } } pools(first: %d, orderBy: volumeUSD, orderDirection: desc) "
            "{ id feeTier volumeUSD totalValueLockedUSD token0 { symbol } token1 { symbol } } }" % n,
            _rows_uniswap_pools, f"Top Uniswap V3 pools on {chain.capitalize()} by lifetime volume (USD)",
            "Volume is cumulative since pool creation, not 24h.")

    if _UNI_LIFETIME_RE.search(low) or not _UNI_VOLUME_RE.search(low):
        return _lifetime()
    # Default for "by volume": 24h volume. The V3 subgraphs' daily snapshot (poolDayDatas) is the only way to
    # rank by recent volume in one query; `pools.volumeUSD` is cumulative and just ranks the oldest pools.
    day = last_complete_utc_day()
    day_s = _day(day)
    return _spec(
        sid, name, chain,
        "{ _meta { block { number timestamp } } poolDayDatas(first: %d, orderBy: volumeUSD, orderDirection: desc, "
        "where: { date: %d, pool_: { volumeUSD_gt: \"1000000000\" } }) "
        "{ date volumeUSD pool { id feeTier volumeUSD totalValueLockedUSD token0 { symbol } token1 { symbol } } } }" % (n, day),
        _rows_uniswap_day_pools,
        f"Top Uniswap V3 pools on {chain.capitalize()} by 24h volume (USD), last complete UTC day {day_s}",
        f"Ranked by volume_usd_24h: each pool's volume over the last complete UTC day ({day_s}, 00:00-24:00 UTC) from "
        "the subgraph's daily snapshot, not a rolling 24-hour window. volume_usd_lifetime is cumulative since pool "
        "creation, shown for context only. Only pools with >$1B lifetime volume are ranked (spam-pool guard). "
        "Ask for 'all-time' or 'lifetime' volume to rank by lifetime volume instead.",
        window="24h", fallback=_lifetime)


def is_volume_24h_request(text: str | None) -> bool:
    """True when live_preview will answer this question with the 24h-volume ranking."""
    if not text or not enabled():
        return False
    import free_preview as fp
    low = text.lower()
    if fp._match_topic(low)[0] != "uniswap":
        return False
    spec = _uniswap(low)
    return bool(spec and spec.get("window") == "24h")



_TOP_TOKENS_QUERY = "{ tokens(first: 1000, orderBy: volumeUSD, orderDirection: desc) { id symbol volumeUSD } }"


def _uniswap_token_spec(sid: str, name: str, chain: str, token: str, n: int) -> dict | None:
    """Pools containing `token`, resolved to the highest-volume token with that symbol
    (symbols are not unique: fake PEPE tokens exist), ranked by lifetime volume."""
    if not re.fullmatch(r"[A-Z0-9]{2,12}", token):
        return None
    # Filtering tokens by symbol and ordering by volumeUSD takes ~4s on the gateway (over the
    # 3.5s preview timeout). The top-1000 tokens by volume come back in ~1s and are cached per
    # subgraph, so resolve the symbol from that list instead.
    tdata, _, _ = _cached_fetch(sid, _TOP_TOKENS_QUERY)
    best = None
    for t in (tdata or {}).get("tokens") or []:
        if (t.get("symbol") or "").upper() == token:
            if best is None or float(t.get("volumeUSD") or 0) > float(best.get("volumeUSD") or 0):
                best = t
    tid = ((best or {}).get("id") or "").lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", tid):
        return None
    fields = "id feeTier volumeUSD totalValueLockedUSD token0 { symbol } token1 { symbol }"
    q = ("{ _meta { block { number timestamp } } "
         'a: pools(first: 10, orderBy: volumeUSD, orderDirection: desc, where: { token0: "%s" }) { %s } '
         'b: pools(first: 10, orderBy: volumeUSD, orderDirection: desc, where: { token1: "%s" }) { %s } }'
         % (tid, fields, tid, fields))

    def rows(data: dict) -> list[dict]:
        pools = {(p.get("id")): p for p in (data.get("a") or []) + (data.get("b") or [])}
        ordered = sorted(pools.values(), key=lambda p: float(p.get("volumeUSD") or 0), reverse=True)
        return _rows_uniswap_pools({"pools": ordered})

    return _spec(sid, name, chain, q, rows,
                 f"Top {name} pools containing {token} ({tid}) by lifetime volume (USD)",
                 "Pools are matched to the highest-volume token with this symbol, so look-alike tokens are excluded.")



def _aave(low: str, n: int = TOP_N) -> dict | None:
    if _ADDRESS_RE.search(low) or _AAVE_USER_RE.search(low) or re.search(r"\baave\s*v?[24]\b", low):
        return None
    chain = _chain_of(low, AAVE_V3)
    if chain is None:
        return None
    sid, name = AAVE_V3[chain]
    if "liquidation" in low:
        if chain != "ethereum":
            return None  # liquidations verified on Ethereum only
        return _spec(
            sid, name, chain,
            "{ _meta { block { number timestamp } } liquidates(first: %d, orderBy: timestamp, orderDirection: desc, "
            "where: { amountUSD_gt: \"50000\" }) { hash timestamp amountUSD asset { symbol } market { name } } }" % n,
            _rows_aave_liquidations, "Most recent Aave V3 Ethereum liquidations above $50K")
    if not _AAVE_INTENT_RE.search(low):
        return None
    return _spec(
        sid, name, chain,
        "{ _meta { block { number timestamp } } markets(first: %d, orderBy: totalValueLockedUSD, orderDirection: desc) "
        "{ name inputToken { symbol } totalValueLockedUSD totalDepositBalanceUSD totalBorrowBalanceUSD } }" % n,
        _rows_lending_markets, f"Largest {name} markets by TVL")


def _compound(low: str, n: int = TOP_N) -> dict | None:
    if "compound" not in low or _ADDRESS_RE.search(low) or re.search(r"\bv2\b", low):
        return None
    if _chain_of(low, {"ethereum": 1}) is None or not _COMPOUND_INTENT_RE.search(low):
        return None
    return _spec(
        COMPOUND_V3_ETH, "Compound V3 Ethereum", "ethereum",
        "{ _meta { block { number timestamp } } markets(first: %d, orderBy: totalValueLockedUSD, orderDirection: desc) "
        "{ name inputToken { symbol } totalValueLockedUSD totalDepositBalanceUSD totalBorrowBalanceUSD } }" % n,
        _rows_lending_markets, "Largest Compound V3 Ethereum markets by TVL")


def _ens(low: str, n: int = TOP_N) -> dict | None:
    m = _ENS_NAME_RE.search(low)
    if m:
        name = m.group(1)
        if len(name) > 100:
            return None
        return _spec(
            ENS_SUBGRAPH, "ENS", "ethereum",
            "{ _meta { block { number timestamp } } domains(first: %d, where: { name: \"%s\" }) "
            "{ name createdAt expiryDate owner { id } resolvedAddress { id } } }" % (n, name),
            _rows_ens_domains, f"ENS record for {name}")
    if _ENS_RECENT_RE.search(low) and re.search(r"\bens\b|\.eth\b|ethereum name service", low):
        return _spec(
            ENS_SUBGRAPH, "ENS", "ethereum",
            "{ _meta { block { number timestamp } } domains(first: %d, where: { name_ends_with: \".eth\" }, "
            "orderBy: createdAt, orderDirection: desc) { name createdAt expiryDate owner { id } } }" % n,
            _rows_ens_domains, "Most recently registered .eth names")
    return None


_POLY_STATS_RE = re.compile(r"\b(overall|total|how (big|many)|traders|stats|statistics|size of|protocol)\b")


_POLY_TRADERS_RE = re.compile(
    r"\b(top|biggest|best|sharpest|smartest|leading|most profitable)\b.{0,40}\b(traders?|wallets?|accounts?)\b"
    r"|\b(traders?|wallets?)\b.{0,30}\b(skill|pnl|profit|leaderboard)\b"
    r"|\bsharpest wallets?\b")


def _rows_polymarket_traders(data: dict) -> list[dict]:
    out = []
    for i, a in enumerate(data.get("accounts") or [], 1):
        out.append({
            "rank": i,
            "trader": a.get("id"),
            "realized_pnl_usd": numfmt.format_usd(a.get("realizedPnl")),
            "trades": numfmt.format_count(a.get("tradesQuantity")),
            "volume_usd": numfmt.format_usd(a.get("scaledCollateralVolume")),
            "last_trade": _iso(a.get("lastTradedTimestamp")),
            "raw": {"realizedPnl": _raw(a.get("realizedPnl"))},
        })
    return out


def _polymarket(low: str, n: int = TOP_N) -> dict | None:
    if _ADDRESS_RE.search(low) or "kalshi" in low:
        return None  # wallet-specific / cross-venue
    if _POLY_TRADERS_RE.search(low):
        return _spec(
            POLYMARKET_PNL, "Polymarket PnL", "polygon",
            "{ _meta { block { number timestamp } } accounts(first: %d, orderBy: realizedPnl, orderDirection: desc) "
            "{ id realizedPnl tradesQuantity scaledCollateralVolume lastTradedTimestamp } }" % n,
            _rows_polymarket_traders,
            "Top Polymarket traders by realized PnL (all-time, PnL subgraph)",
            "Ranked by realized PnL from the Polymarket PnL subgraph, not a skill score. "
            "Paid /polymarket/* scores a wallet's skill.")
    if not _POLY_STATS_RE.search(low):
        return None  # not a protocol-size question
    return _spec(
        POLYMARKET_MAIN, "Polymarket", "polygon",
        "{ _meta { block { number timestamp } } globals(first: 1) { numTraders numConditions numOpenConditions } }",
        _rows_polymarket_global, "Polymarket protocol-wide totals (cumulative)")


# --------------------------------------------------------------------------
# Curve, x402, Lido Lend oracle gap / settlement queue
# --------------------------------------------------------------------------

_CURVE_CHAIN_RE = re.compile(r"\b(arbitrum|optimism|polygon|base|avalanche|fantom|gnosis|xdai|bsc|bnb)\b")


def _rows_curve_pools(data: dict) -> list[dict]:
    out = []
    for p in data.get("pools") or []:
        try:
            vol = float(p.get("cumulativeVolumeUSD") or 0)
            fees = float(p.get("cumulativeFeesUSD") or 0)
        except (TypeError, ValueError):
            continue
        if vol <= 0:
            continue
        ratio = fees / vol
        # Mis-scaled pools report absurd fees vs volume; real Curve pools sit well inside this band.
        if not (0.00002 <= ratio <= 0.01):
            continue
        out.append({
            "rank": len(out) + 1,
            "pool": (p.get("name") or "").replace("Curve.fi ", "") or p.get("id"),
            "volume_usd_lifetime": numfmt.format_usd(vol),
            "fees_usd_lifetime": numfmt.format_usd(fees),
            "pool_id": p.get("id"),
            "raw": {"cumulativeVolumeUSD": _raw(vol), "cumulativeFeesUSD": _raw(fees)},
        })
    return out


def _curve(low: str, n: int = TOP_N) -> dict | None:
    if not re.search(r"\bcurve\b", low):
        return None  # never treat a generic volume question as Curve pools
    if _ADDRESS_RE.search(low) or _CURVE_CHAIN_RE.search(low):
        return None  # pool-specific or a chain other than the verified Ethereum subgraph
    return _spec(
        CURVE_ETH, "Curve (Convex Community subgraph)", "ethereum",
        "{ _meta { block { number timestamp } } pools(first: 25, orderBy: cumulativeVolumeUSD, "
        "orderDirection: desc) { id name cumulativeVolumeUSD cumulativeFeesUSD } }",
        _rows_curve_pools,
        "Top Curve pools on Ethereum by lifetime volume (USD)",
        "Pools whose reported fees are out of line with their volume are dropped as mis-scaled.")


def _rows_x402_daily(data: dict) -> list[dict]:
    out = []
    for i, d in enumerate(data.get("x402DailyStats_collection") or [], 1):
        out.append({
            "rank": i,
            "date_utc": d.get("date"),
            "payments": numfmt.format_count(d.get("totalPayments")),
            "volume_usdc": numfmt.format_usd(d.get("totalVolumeDecimal")),
            "raw": {"totalPayments": d.get("totalPayments"), "totalVolumeDecimal": d.get("totalVolumeDecimal")},
        })
    return out


def _rows_x402_recipients(data: dict) -> list[dict]:
    out = []
    for i, a in enumerate(data.get("x402AddressSummaries") or [], 1):
        out.append({
            "rank": i,
            "recipient": a.get("address"),
            "payments_received": numfmt.format_count(a.get("totalPayments")),
            "volume_usdc": numfmt.format_usd(a.get("totalVolumeDecimal")),
            "last_payment": _iso(a.get("lastPaymentTimestamp")),
            "raw": {"totalPayments": a.get("totalPayments"), "totalVolumeDecimal": a.get("totalVolumeDecimal")},
        })
    return out


_X402_RECIPIENT_RE = re.compile(r"\b(recipients?|receivers?|sellers?|merchants?|payees?|providers?|services?|earners?|paid)\b")
_X402_PAYER_RE = re.compile(r"\b(payers?|buyers?|spenders?)\b")


def _x402(low: str, n: int = TOP_N) -> dict | None:
    try:
        import self_service as _ss
        if _ss.is_self_service_question(low):
            return None  # GA's own services/pricing/integration, not a recipient ranking
    except Exception:
        pass
    if _ADDRESS_RE.search(low):
        return None  # address-specific: paid /onchain-x402/address answer
    if _X402_PAYER_RE.search(low) and not _X402_RECIPIENT_RE.search(low):
        return None
    if _X402_RECIPIENT_RE.search(low):
        return _spec(
            X402_OMNIGRAPH, "x402 omnigraph", "base",
            "{ _meta { block { number timestamp } } x402AddressSummaries(first: %d, orderBy: totalPayments, "
            "orderDirection: desc, where: { role: RECIPIENT }) { address role totalPayments totalVolumeDecimal "
            "lastPaymentTimestamp } }" % max(n, TOP_N),
            _rows_x402_recipients,
            "Top x402 recipients on Base by number of payments received (all-time)",
            "Recipients are payee addresses from Base x402 settlements.")
    return _spec(
        X402_OMNIGRAPH, "x402 omnigraph", "base",
        "{ _meta { block { number timestamp } } x402DailyStats_collection(first: %d, orderBy: date, "
        "orderDirection: desc) { date totalPayments totalVolumeDecimal } }" % max(n + 1, 4),
        _rows_x402_daily,
        "x402 settlements on Base by UTC day (newest first; the newest day may be partial)",
        "Daily totals cover Base x402 payments indexed by the x402 omnigraph.")


_LL_ORACLE_RE = re.compile(r"\b(oracle|market price|price gap|gap|depeg|de-peg|discount|chainlink|peg)\b")
_LL_QUEUE_RE = re.compile(r"\b(settlement|settlements|settle|settled|queue|queued)\b")


def _rpc_calls(calls: list[tuple[str, str]]) -> list[str | None] | None:
    """Synchronous eth_call batch against the Lido Lend RPC list; None if no RPC answers."""
    import lido_lend_intel as _ll
    import httpx
    payload = [{"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}
               for i, (to, data) in enumerate(calls)]
    for url in _ll.RPC_URLS:
        try:
            r = httpx.post(url, json=payload, timeout=httpx.Timeout(TIMEOUT_S, connect=2.0),
                           headers={"content-type": "application/json"})
            r.raise_for_status()
            body = r.json()
            if not isinstance(body, list):
                continue
            by_id = {item.get("id"): item.get("result") for item in body if isinstance(item, dict)}
            res = [by_id.get(i) for i in range(len(calls))]
            if all(isinstance(x, str) and x.startswith("0x") for x in res):
                return res
        except Exception as exc:
            log.info("live_preview rpc failed err=%s", type(exc).__name__)
    return None


def _words(hexdata: str) -> list[int]:
    h = hexdata[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def _load_lido_oracle() -> dict | None:
    import lido_lend_intel as _ll
    res = _rpc_calls([(_ll.ORACLE, "0x" + _ll._SEL["price"]),
                      (_ll.CHAINLINK_STETH_ETH, "0x" + _ll._SEL["latestRoundData"])])
    if not res:
        return None
    oracle = _words(res[0])[0] / _ll.ORACLE_SCALE
    cl = _words(res[1])
    if len(cl) < 4 or oracle <= 0:
        return None
    chainlink = cl[1] / _ll.WAD
    if not (0.5 < chainlink < 1.5):
        return None
    return {"oracle_weth_per_wsteth": oracle, "chainlink_steth_eth": chainlink, "chainlink_updated_at": cl[3]}


def _rows_lido_oracle(data: dict) -> list[dict]:
    o = data["oracle_weth_per_wsteth"]
    c = data["chainlink_steth_eth"]
    return [
        {"rank": 1, "metric": "Lido Lend oracle", "value": f"{o:.6f} WETH per wstETH",
         "note": "Values wstETH at its stETH redemption rate, treating stETH as 1 ETH.",
         "raw": {"oracle_weth_per_wsteth": round(o, 9)}},
        {"rank": 2, "metric": "Chainlink stETH/ETH (market)", "value": f"{c:.6f} ETH per stETH",
         "updated_at": _iso(data.get("chainlink_updated_at")),
         "raw": {"chainlink_steth_eth": round(c, 6)}},
        {"rank": 3, "metric": "Market vs oracle gap", "value": f"{(c - 1) * 10000:+.2f} bps",
         "market_price_weth_per_wsteth": f"{o * c:.6f}",
         "note": "Negative = stETH trades below 1 ETH. Health factors use the oracle, so positions look "
                 "healthier than at market price.",
         "raw": {"gap_bps": round((c - 1) * 10000, 2)}},
    ]


def _load_lido_queue() -> dict | None:
    import lido_lend_intel as _ll
    res = _rpc_calls([(_ll.CONTROLLER, "0x" + _ll._SEL["settlementBorrowersCount"]),
                      (_ll.CONTROLLER, "0x" + _ll._SEL["nextSettlementBorrower"] + "0" * 64)])
    if not res:
        return None
    count = _words(res[0])[0]
    root_words = _words(res[1])
    root = "0x" + hex(root_words[0])[2:].rjust(40, "0") if root_words else None
    recent = _fetch(_ll.SUBGRAPH_ID,
                    "{ settlements(first: 3, orderBy: timestamp, orderDirection: desc) { timestamp "
                    "borrower { id } debtCanceled collateralSeized transactionHash } }") or {}
    return {"queue_count": count, "queue_root": root if count else None,
            "settlements": recent.get("settlements") or []}


def _rows_lido_queue(data: dict) -> list[dict]:
    import numfmt as _nf
    out = [{"rank": 1, "metric": "Borrowers in the settlement queue", "value": data.get("queue_count"),
            "queue_root": data.get("queue_root"),
            "note": "Read live from the Lido Lend controller; the queue root is the next borrower to settle."}]
    for s in data.get("settlements") or []:
        b = (s.get("borrower") or {}).get("id")
        out.append({"rank": len(out) + 1, "metric": "Recent settlement", "borrower": b,
                    "time": _iso(s.get("timestamp")),
                    "debt_canceled_weth": _raw(s.get("debtCanceled"), 6),
                    "collateral_seized_wsteth": s.get("collateralSeized"),
                    "tx": s.get("transactionHash")})
    return out


def _lido_lend(low: str, n: int = TOP_N) -> dict | None:
    if _ADDRESS_RE.search(low):
        return None  # address-specific: that is the paid /lido-lend/position answer
    import lido_lend_intel as _ll
    if _LL_ORACLE_RE.search(low):
        sp = _spec(_ll.ORACLE, "Lido Lend oracle + Chainlink stETH/ETH (Ethereum RPC)", "ethereum",
                   'eth_call Lido Lend oracle price() 0xa035b1fe; eth_call Chainlink stETH/ETH '
                   'latestRoundData() 0xfeaf968c (block "latest")',
                   _rows_lido_oracle,
                   "stETH market price (Chainlink stETH/ETH) vs the Lido Lend oracle, live on Ethereum",
                   "Paid POST /lido-lend returns the full market report with per-borrower health at both prices.")
        sp["loader"] = _load_lido_oracle
        sp["source_kind"] = "rpc"
        return sp
    if _LL_QUEUE_RE.search(low):
        sp = _spec(_ll.SUBGRAPH_ID, "Lido Lend controller (Ethereum RPC) + Lido Lend subgraph", "ethereum",
                   'eth_call controller settlementBorrowersCount() 0x139294b2 and '
                   'nextSettlementBorrower(0) 0xb9c7a210; subgraph { settlements(first: 3, orderBy: timestamp, '
                   'orderDirection: desc) { timestamp borrower { id } debtCanceled collateralSeized transactionHash } }',
                   _rows_lido_queue,
                   "Lido Lend settlement queue (live) and the latest settlements",
                   "Paid POST /lido-lend returns the full settlement history and market state.")
        sp["loader"] = _load_lido_queue
        sp["source_kind"] = "rpc"
        return sp
    return _spec(
        _ll.SUBGRAPH_ID, "Lido Lend", "ethereum",
        "{ _meta { block { number timestamp } } markets(first: 1) { totalSupply totalBorrow utilization "
        "borrowAPY activeBorrowerCount controller { frozen paused } } positions(first: %d, orderBy: healthFactor, "
        "orderDirection: asc, where: { borrowShares_gt: \"0\" }) { account { id } borrow collateralBD "
        "healthFactor ltv } }" % n,
        _ll.preview_rows, "Lido Lend WETH/wstETH market (rank 0) and its riskiest borrowers by health factor",
        "Subgraph health uses a once-a-day oracle read; POST /lido-lend re-computes every borrower live.")


_SPECS: dict[str, Callable[..., dict | None]] = {
    "uniswap": _uniswap, "aave": _aave, "lending": _compound, "ens": _ens, "polymarket": _polymarket,
    "lido-lend": _lido_lend, "curve": _curve, "x402": _x402,
}


def topics() -> list[str]:
    return sorted(_SPECS)


# --------------------------------------------------------------------------
# execution
# --------------------------------------------------------------------------

def _fetch(sid: str, query: str, timeout_s: float = TIMEOUT_S) -> dict | None:
    """Run `query`; return the `data` dict or None on any problem."""
    key = _api_key()
    if not key:
        return None
    if not _spend_ok():
        log.info("live_preview skipped: hourly uncached budget exhausted")
        return None
    if not _inflight.acquire(blocking=False):
        log.info("live_preview skipped: too many in-flight gateway calls")
        return None
    try:
        import httpx
        r = httpx.post(
            GATEWAY_URL.format(subgraph_id=sid),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"query": query},
            timeout=httpx.Timeout(timeout_s, connect=2.0),
        )
        r.raise_for_status()
        payload = r.json()
        if payload.get("errors"):
            log.info("live_preview graphql errors sid=%s", sid[:8])
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None
    except Exception as exc:  # timeout, network, bad JSON, 4xx/5xx
        log.info("live_preview fetch failed sid=%s err=%s", sid[:8], type(exc).__name__)
        return None
    finally:
        _inflight.release()


def _cached_fetch(sid: str, query: str, timeout_s: float = TIMEOUT_S) -> tuple[dict | None, bool, float | None]:
    """(data, from_cache, fetched_at_epoch)."""
    ck = (sid, query)
    now = time.time()
    with _cache_lock:
        hit = _cache.get(ck)
        if hit and hit[0] > now:
            payload = hit[1]
            if payload is None:
                return None, True, None
            return payload["data"], True, payload["at"]
    data = _fetch(sid, query) if timeout_s == TIMEOUT_S else _fetch(sid, query, timeout_s)
    now = time.time()
    with _cache_lock:
        if len(_cache) >= _MAX_CACHE:
            for k in [k for k, v in _cache.items() if v[0] <= now] or list(_cache)[: _MAX_CACHE // 2]:
                _cache.pop(k, None)
        if data is None:
            _cache[ck] = (now + NEG_TTL_S, None)
        else:
            _cache[ck] = (now + TTL_S, {"data": data, "at": now})
    return data, False, (now if data is not None else None)


def _cached_load(spec: dict) -> tuple[dict | None, bool, float | None]:
    """Cache wrapper for on-chain (RPC) preview loaders, same TTLs as subgraph fetches."""
    ck = ("loader", spec["scope"])
    now = time.time()
    with _cache_lock:
        hit = _cache.get(ck)
        if hit and hit[0] > now:
            payload = hit[1]
            if payload is None:
                return None, True, None
            return payload["data"], True, payload["at"]
    try:
        data = spec["loader"]()
    except Exception as exc:
        log.info("live_preview loader failed err=%s", type(exc).__name__)
        data = None
    now = time.time()
    with _cache_lock:
        _cache[ck] = (now + (TTL_S if data else NEG_TTL_S), {"data": data, "at": now} if data else None)
    return data, False, (now if data else None)


def build(topic: str, low_text: str, price: str = "$0.01", *, n: int = TOP_N, paid: bool = False) -> dict | None:
    """Return a `live_preview` (free, top-3) or `paid_result` (paid, up to 25 rows) dict,
    or None (disabled / no spec / failure / empty / stale index)."""
    if topic == "fallback" or not enabled():
        return None
    fn = _SPECS.get(topic)
    if fn is None:
        return None
    try:
        spec = fn(low_text, n)
        if spec is None:
            return None
        started = time.monotonic()
        if spec.get("loader"):
            data, cached, at = _cached_load(spec)
        else:
            data, cached, at = _cached_fetch(spec["subgraph_id"], spec["query"],
                                             PAID_TIMEOUT_S if paid else TIMEOUT_S)
        if not data:
            return None
        if spec.get("fallback") and not spec["rows"](data):
            # e.g. the daily snapshot for the last complete day is not indexed yet: answer with the lifetime
            # ranking (clearly labelled) rather than nothing.
            spec = spec["fallback"]()
            data, cached, at = _cached_fetch(spec["subgraph_id"], spec["query"],
                                             PAID_TIMEOUT_S if paid else TIMEOUT_S)
            if not data:
                return None
        meta_block = ((data.get("_meta") or {}).get("block") or {})
        try:
            ts = int(meta_block.get("timestamp"))
        except (TypeError, ValueError):
            ts = None
        if ts is not None and not spec.get("loader") and time.time() - ts > MAX_INDEX_AGE_S:
            log.warning("live_preview stale index topic=%s sid=%s age_h=%.0f", topic,
                        spec["subgraph_id"][:8], (time.time() - ts) / 3600)
            return None
        rows = spec["rows"](data)[:n]
        if not rows:
            return None
        out: dict[str, Any] = {
            "label": ("live result (real rows from The Graph)" if paid
                      else "live data (real rows from The Graph, not an example)"),
            "scope": spec["scope"],
            "source": ({"kind": "rpc", "contract_or_subgraph": spec["subgraph_id"], "name": spec["name"],
                        "network": spec["network"]} if spec.get("loader") else
                       {"subgraph_id": spec["subgraph_id"], "name": spec["name"], "network": spec["network"]}),
            "query": spec["query"],
            "rows": rows,
            "row_count": len(rows),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at or time.time())),
            "cached": cached,
        }
        if paid:
            out["note"] = (spec["note_extra"] or "").strip() or None
        else:
            out["note"] = (f"Top {n} live rows free; pay {price} for full list, other chains, and follow-ups."
                           + (f" {spec['note_extra']}" if spec["note_extra"] else ""))
        if meta_block.get("number") is not None:
            out["indexed_block"] = meta_block.get("number")
            iso = _iso(meta_block.get("timestamp"))
            if iso:
                out["indexed_at"] = iso
        log.info("live_%s_served topic=%s cached=%s ms=%d", "paid" if paid else "preview", topic, cached,
                 int((time.monotonic() - started) * 1000))
        return out
    except Exception as exc:
        log.warning("live_preview failed topic=%s err=%s", topic, type(exc).__name__)
        return None


def build_paid(text: str | None, topic: str | None = None) -> dict | None:
    """Full verified result (up to 25 rows) for a paid /route call, used when the model's own
    query_ready is missing or fails. Same safety rules; longer timeout."""
    if not text:
        return None
    import free_preview as fp
    low = text.lower()
    t = topic or fp._match_topic(low)[0]
    return build(t, low, n=PAID_TOP_N, paid=True)
