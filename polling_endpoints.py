"""Deterministic, zero-LLM repeat-polling endpoints ($0.01 each) + unified response contract.

Endpoints:
- POST/GET /v1/lido-lend/risk   (max_hf, limit)
- POST/GET /v1/aave/watch       (mode=liquidations|rates, chain, min_usd, limit)
- POST/GET /v1/uniswap/pools    (chain, token, sort_by=volume|tvl|fees, limit)

Unified contract helper:
- normalize_paid_response(...) adds schema_version, rows, total_rows, subgraph_id,
  graphql_query, block_number, timestamp, payment_method without removing any
  existing fields.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx

import live_preview as lp
import numfmt

log = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
GQL_TIMEOUT_S = 10.0


class PollingValidationError(ValueError):
    """Caller passed invalid query parameters (HTTP 400)."""


class PollingUpstreamError(RuntimeError):
    """Subgraph gateway or RPC failed (HTTP 502; caller is not charged / refunded)."""


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _f(v: Any, digits: int | None = None) -> float | None:
    try:
        x = float(v)
        return round(x, digits) if digits is not None else x
    except (TypeError, ValueError):
        return None


def _iso_ts(ts: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _meta_block(data: dict | None) -> int | None:
    try:
        b = ((data or {}).get("_meta") or {}).get("block") or {}
        n = b.get("number")
        return int(n) if n is not None else None
    except (TypeError, ValueError):
        return None


def _query_gateway(subgraph_id: str, query: str) -> dict:
    key = lp._api_key()
    if not key:
        raise PollingUpstreamError("GRAPH_API_KEY is not configured on this server")
    url = lp.GATEWAY_URL.format(subgraph_id=subgraph_id)
    try:
        r = httpx.post(
            url,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"query": query},
            timeout=httpx.Timeout(GQL_TIMEOUT_S, connect=3.0),
        )
        r.raise_for_status()
        body = r.json()
    except Exception as exc:
        raise PollingUpstreamError(f"Gateway request failed: {type(exc).__name__}") from exc
    if body.get("errors"):
        msg = str(body["errors"][0].get("message", "GraphQL error"))[:200]
        raise PollingUpstreamError(f"Subgraph error: {msg}")
    data = body.get("data")
    if not isinstance(data, dict):
        raise PollingUpstreamError("Empty gateway response")
    return data


def _clamp_limit(limit: Any, default: int = 25, maximum: int = 100) -> int:
    if limit is None or limit == "":
        return default
    try:
        n = int(limit)
    except (TypeError, ValueError):
        raise PollingValidationError("limit must be an integer between 1 and 100")
    if n < 1 or n > maximum:
        raise PollingValidationError(f"limit must be between 1 and {maximum}")
    return n


# ── Unified additive response contract ───────────────────────────────────────

def _extract_rows_from_payload(payload: dict) -> list:
    if isinstance(payload.get("rows"), list):
        return payload["rows"]
    res = payload.get("result")
    if isinstance(res, dict) and isinstance(res.get("rows"), list):
        return res["rows"]
    ex = payload.get("executed")
    if isinstance(ex, dict) and isinstance(ex.get("data"), dict):
        for v in ex["data"].values():
            if isinstance(v, list):
                return v
    if isinstance(payload.get("borrowers"), list):
        return payload["borrowers"]
    if isinstance(payload.get("events"), list):
        return payload["events"]
    if isinstance(payload.get("positions"), list):
        return payload["positions"]
    if isinstance(payload.get("position"), dict):
        return [payload["position"]]
    if isinstance(payload.get("answer"), str):
        return [{"answer": payload["answer"]}]
    return []


def _extract_subgraph_id(payload: dict) -> str | None:
    if isinstance(payload.get("subgraph_id"), str):
        return payload["subgraph_id"]
    res = payload.get("result")
    if isinstance(res, dict):
        if isinstance(res.get("subgraph_id"), str):
            return res["subgraph_id"]
        src = res.get("source")
        if isinstance(src, dict) and isinstance(src.get("subgraph_id"), str):
            return src["subgraph_id"]
    ex = payload.get("executed")
    if isinstance(ex, dict) and isinstance(ex.get("subgraph_id"), str):
        return ex["subgraph_id"]
    src = payload.get("source")
    if isinstance(src, dict) and isinstance(src.get("subgraph_id"), str):
        return src["subgraph_id"]
    qr = payload.get("query_ready")
    if isinstance(qr, dict) and isinstance(qr.get("subgraph_id"), str):
        return qr["subgraph_id"]
    return None


def _extract_graphql_query(payload: dict) -> str | None:
    if isinstance(payload.get("graphql_query"), str):
        return payload["graphql_query"]
    res = payload.get("result")
    if isinstance(res, dict) and isinstance(res.get("query"), str):
        return res["query"]
    ex = payload.get("executed")
    if isinstance(ex, dict) and isinstance(ex.get("query"), str):
        return ex["query"]
    qr = payload.get("query_ready")
    if isinstance(qr, dict):
        args = qr.get("args") if isinstance(qr.get("args"), dict) else {}
        if isinstance(args.get("query"), str):
            return args["query"]
        if isinstance(qr.get("query"), str):
            return qr["query"]
    return None


def _extract_block_number(payload: dict) -> int | None:
    if isinstance(payload.get("block_number"), int):
        return payload["block_number"]
    res = payload.get("result")
    if isinstance(res, dict) and isinstance(res.get("block_number"), int):
        return res["block_number"]
    as_of = payload.get("as_of")
    if isinstance(as_of, dict) and isinstance(as_of.get("block"), int):
        return as_of["block"]
    res = payload.get("result")
    if isinstance(res, dict) and isinstance(res.get("indexed_block"), int):
        return res["indexed_block"]
    ex = payload.get("executed")
    if isinstance(ex, dict) and isinstance(ex.get("indexed_block"), int):
        return ex["indexed_block"]
    return None


def normalize_paid_response(
    payload: dict[str, Any],
    *,
    rows: list[Any] | None = None,
    subgraph_id: str | None = None,
    graphql_query: str | None = None,
    block_number: int | None = None,
    payment_method: str = "x402",
) -> dict[str, Any]:
    """Ensure every paid response carries the additive v1.0 contract fields.

    Preserves all existing keys on payload verbatim.
    """
    out = dict(payload) if isinstance(payload, dict) else {"data": payload}
    resolved_rows = list(rows) if isinstance(rows, list) else _extract_rows_from_payload(out)
    resolved_sid = subgraph_id if subgraph_id is not None else _extract_subgraph_id(out)
    resolved_gql = graphql_query if graphql_query is not None else _extract_graphql_query(out)
    resolved_block = block_number if block_number is not None else _extract_block_number(out)
    pm = payment_method if payment_method in ("x402", "api_key", "free") else "x402"

    out["schema_version"] = SCHEMA_VERSION
    out["rows"] = resolved_rows
    out["total_rows"] = len(resolved_rows)
    out["subgraph_id"] = resolved_sid
    out["graphql_query"] = resolved_gql
    out["block_number"] = resolved_block
    out["timestamp"] = out.get("timestamp") or _utc_iso()
    out["payment_method"] = pm
    return out


# ── Endpoint 1: /v1/lido-lend/risk ───────────────────────────────────────────

def lido_lend_risk(
    *,
    max_hf: Any = 1.05,
    limit: Any = 25,
    payment_method: str = "x402",
) -> dict[str, Any]:
    import lido_lend_intel as ll

    try:
        hf = float(max_hf) if max_hf not in (None, "") else 1.05
    except (TypeError, ValueError):
        raise PollingValidationError("max_hf must be a positive number")
    if hf <= 0 or hf > 1000:
        raise PollingValidationError("max_hf must be between 0 and 1000")
    n = _clamp_limit(limit, default=25, maximum=100)

    sid = ll.SUBGRAPH_ID
    query = (
        "{ _meta { block { number timestamp } } "
        "markets(first: 1) { totalSupply totalBorrow utilization borrowAPY activeBorrowerCount "
        "controller { frozen paused } } "
        f'positions(first: {n}, orderBy: healthFactor, orderDirection: asc, '
        f'where: {{ borrowShares_gt: "0", healthFactor_lte: "{hf}" }}) '
        "{ account { id } borrow collateralBD healthFactor ltv } }"
    )
    data = _query_gateway(sid, query)
    mk = (data.get("markets") or [{}])[0] or {}
    ctrl = mk.get("controller") or {}
    util = _f(mk.get("utilization"), 6)
    apy = _f(mk.get("borrowAPY"), 6)

    # Live RPC reads (best-effort; never break the subgraph response if public RPC flakes).
    oracle_gap_bps = None
    oracle_weth_per_wsteth = None
    chainlink_steth_eth = None
    try:
        odata = lp._load_lido_oracle()
        if odata:
            oracle_weth_per_wsteth = round(odata["oracle_weth_per_wsteth"], 9)
            chainlink_steth_eth = round(odata["chainlink_steth_eth"], 6)
            oracle_gap_bps = round((odata["chainlink_steth_eth"] - 1.0) * 10_000, 2)
    except Exception:
        pass

    queue_count = None
    queue_root = None
    try:
        qdata = lp._load_lido_queue()
        if qdata:
            queue_count = qdata.get("queue_count")
            queue_root = qdata.get("queue_root")
    except Exception:
        pass

    borrowers = []
    for p in data.get("positions") or []:
        borrowers.append({
            "borrower": (p.get("account") or {}).get("id"),
            "debt_weth": _f(p.get("borrow"), 6),
            "collateral_wsteth": _f(p.get("collateralBD"), 6),
            "health_factor": _f(p.get("healthFactor"), 6),
            "ltv": _f(p.get("ltv"), 6),
        })

    payload = {
        "endpoint": "/v1/lido-lend/risk",
        "network": "ethereum",
        "max_hf": hf,
        "limit": n,
        "market": {
            "total_supply_weth": _f(mk.get("totalSupply"), 6),
            "total_borrow_weth": _f(mk.get("totalBorrow"), 6),
            "utilization": util,
            "utilization_pct": round(util * 100, 4) if util is not None else None,
            "borrow_apy": apy,
            "borrow_apy_pct": round(apy * 100, 4) if apy is not None else None,
            "active_borrowers": mk.get("activeBorrowerCount"),
            "paused": ctrl.get("paused"),
            "frozen": ctrl.get("frozen"),
        },
        "oracle_gap_bps": oracle_gap_bps,
        "oracle_weth_per_wsteth": oracle_weth_per_wsteth,
        "chainlink_steth_eth": chainlink_steth_eth,
        "settlement_queue_count": queue_count,
        "settlement_queue_root": queue_root,
        "borrowers": borrowers,
    }
    return normalize_paid_response(
        payload,
        rows=borrowers,
        subgraph_id=sid,
        graphql_query=query,
        block_number=_meta_block(data),
        payment_method=payment_method,
    )


# ── Endpoint 2: /v1/aave/watch ───────────────────────────────────────────────

def aave_watch(
    *,
    mode: Any = "liquidations",
    chain: Any = "ethereum",
    min_usd: Any = 50000,
    limit: Any = 25,
    payment_method: str = "x402",
) -> dict[str, Any]:
    m = str(mode or "liquidations").strip().lower()
    if m not in ("liquidations", "rates"):
        raise PollingValidationError("mode must be 'liquidations' or 'rates'")
    c = str(chain or "ethereum").strip().lower()
    if c not in lp.AAVE_V3:
        raise PollingValidationError(f"Unsupported chain '{c}'; supported: {sorted(lp.AAVE_V3)}")
    n = _clamp_limit(limit, default=25, maximum=100)
    sid, name = lp.AAVE_V3[c]

    if m == "liquidations":
        try:
            floor = float(min_usd) if min_usd not in (None, "") else 50000.0
        except (TypeError, ValueError):
            raise PollingValidationError("min_usd must be a non-negative number")
        if floor < 0:
            raise PollingValidationError("min_usd must be >= 0")
        query = (
            "{ _meta { block { number timestamp } } "
            f'liquidates(first: {n}, orderBy: timestamp, orderDirection: desc, where: {{ amountUSD_gte: "{floor}" }}) '
            "{ hash timestamp amountUSD asset { symbol } market { name } } }"
        )
        data = _query_gateway(sid, query)
        rows = []
        for x in data.get("liquidates") or []:
            amt = _f(x.get("amountUSD"), 2)
            rows.append({
                "tx_hash": x.get("hash"),
                "timestamp": _iso_ts(x.get("timestamp")),
                "asset": (x.get("asset") or {}).get("symbol"),
                "market": (x.get("market") or {}).get("name"),
                "amount_usd": amt,
                "amount_usd_formatted": numfmt.format_usd(amt) if amt is not None else None,
            })
        payload = {
            "endpoint": "/v1/aave/watch",
            "mode": m,
            "chain": c,
            "subgraph_name": name,
            "min_usd": floor,
            "limit": n,
        }
    else:
        query = (
            "{ _meta { block { number timestamp } } "
            f"markets(first: {n}, orderBy: totalValueLockedUSD, orderDirection: desc) "
            "{ id name inputToken { symbol } totalValueLockedUSD totalDepositBalanceUSD totalBorrowBalanceUSD "
            "rates { rate side type } } }"
        )
        data = _query_gateway(sid, query)
        rows = []
        for mk in data.get("markets") or []:
            supply_apy = None
            borrow_variable_apy = None
            borrow_stable_apy = None
            for rt in mk.get("rates") or []:
                side = (rt.get("side") or "").upper()
                rtype = (rt.get("type") or "").upper()
                val = _f(rt.get("rate"), 4)
                if side == "LENDER":
                    supply_apy = val
                elif side == "BORROWER" and rtype == "VARIABLE":
                    borrow_variable_apy = val
                elif side == "BORROWER" and rtype == "STABLE":
                    borrow_stable_apy = val
            tvl = _f(mk.get("totalValueLockedUSD"), 2)
            dep = _f(mk.get("totalDepositBalanceUSD"), 2)
            bor = _f(mk.get("totalBorrowBalanceUSD"), 2)
            rows.append({
                "market_id": mk.get("id"),
                "market": mk.get("name"),
                "token": (mk.get("inputToken") or {}).get("symbol"),
                "tvl_usd": tvl,
                "deposits_usd": dep,
                "borrows_usd": bor,
                "supply_apy_pct": supply_apy,
                "borrow_variable_apy_pct": borrow_variable_apy,
                "borrow_stable_apy_pct": borrow_stable_apy,
            })
        payload = {
            "endpoint": "/v1/aave/watch",
            "mode": m,
            "chain": c,
            "subgraph_name": name,
            "limit": n,
        }

    return normalize_paid_response(
        payload,
        rows=rows,
        subgraph_id=sid,
        graphql_query=query,
        block_number=_meta_block(data),
        payment_method=payment_method,
    )


# ── Endpoint 3: /v1/uniswap/pools ────────────────────────────────────────────

_UNI_SORT_FIELD = {
    "volume": "volumeUSD",
    "tvl": "totalValueLockedUSD",
    "fees": "feesUSD",
}


def _resolve_uni_token(sid: str, symbol: str) -> str | None:
    sym = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,16}", sym):
        raise PollingValidationError("token must be an alphanumeric symbol (e.g. PEPE, WETH, USDC)")
    tdata, _, _ = lp._cached_fetch(sid, lp._TOP_TOKENS_QUERY)
    if not tdata:
        tdata = _query_gateway(sid, lp._TOP_TOKENS_QUERY)
    best = None
    for t in (tdata or {}).get("tokens") or []:
        if (t.get("symbol") or "").upper() == sym:
            if best is None or float(t.get("volumeUSD") or 0) > float(best.get("volumeUSD") or 0):
                best = t
    tid = ((best or {}).get("id") or "").lower()
    return tid if re.fullmatch(r"0x[0-9a-f]{40}", tid) else None


def uniswap_pools(
    *,
    chain: Any = "ethereum",
    token: Any = None,
    sort_by: Any = "volume",
    limit: Any = 25,
    payment_method: str = "x402",
) -> dict[str, Any]:
    c = str(chain or "ethereum").strip().lower()
    if c not in lp.UNI_V3:
        raise PollingValidationError(f"Unsupported chain '{c}'; supported: {sorted(lp.UNI_V3)}")
    sb = str(sort_by or "volume").strip().lower()
    if sb not in _UNI_SORT_FIELD:
        raise PollingValidationError(f"sort_by must be one of {sorted(_UNI_SORT_FIELD)}")
    order_field = _UNI_SORT_FIELD[sb]
    n = _clamp_limit(limit, default=25, maximum=100)
    sid, name = lp.UNI_V3[c]
    fields = "id feeTier volumeUSD totalValueLockedUSD feesUSD token0 { id symbol } token1 { id symbol }"

    tok_sym = str(token).strip().upper() if token not in (None, "") else None
    resolved_token_id = None
    if tok_sym:
        resolved_token_id = _resolve_uni_token(sid, tok_sym)
        if not resolved_token_id:
            payload = {
                "endpoint": "/v1/uniswap/pools",
                "chain": c,
                "subgraph_name": name,
                "token": tok_sym,
                "token_address": None,
                "sort_by": sb,
                "limit": n,
                "note": f"Token symbol '{tok_sym}' not found in top 1,000 Uniswap V3 {c} tokens by volume.",
            }
            return normalize_paid_response(
                payload, rows=[], subgraph_id=sid, graphql_query=None,
                block_number=None, payment_method=payment_method,
            )
        query = (
            "{ _meta { block { number timestamp } } "
            f'a: pools(first: {n}, orderBy: {order_field}, orderDirection: desc, where: {{ token0: "{resolved_token_id}" }}) {{ {fields} }} '
            f'b: pools(first: {n}, orderBy: {order_field}, orderDirection: desc, where: {{ token1: "{resolved_token_id}" }}) {{ {fields} }} }}'
        )
        data = _query_gateway(sid, query)
        merged = {p.get("id"): p for p in (data.get("a") or []) + (data.get("b") or []) if p.get("id")}
        pools = sorted(merged.values(), key=lambda p: float(p.get(order_field) or 0), reverse=True)[:n]
    else:
        query = (
            "{ _meta { block { number timestamp } } "
            f"pools(first: {n}, orderBy: {order_field}, orderDirection: desc) {{ {fields} }} }}"
        )
        data = _query_gateway(sid, query)
        pools = (data.get("pools") or [])[:n]

    rows = []
    for p in pools:
        t0 = p.get("token0") or {}
        t1 = p.get("token1") or {}
        fee_tier = p.get("feeTier")
        fee_pct = None
        try:
            fee_pct = round(int(fee_tier) / 10_000, 4)
        except (TypeError, ValueError):
            pass
        rows.append({
            "pool_id": p.get("id"),
            "pair": f"{t0.get('symbol') or '?'}/{t1.get('symbol') or '?'}",
            "token0_symbol": t0.get("symbol"),
            "token0_address": t0.get("id"),
            "token1_symbol": t1.get("symbol"),
            "token1_address": t1.get("id"),
            "fee_tier": int(fee_tier) if str(fee_tier).isdigit() else fee_tier,
            "fee_pct": fee_pct,
            "volume_usd": _f(p.get("volumeUSD"), 2),
            "tvl_usd": _f(p.get("totalValueLockedUSD"), 2),
            "fees_usd": _f(p.get("feesUSD"), 2),
        })

    payload = {
        "endpoint": "/v1/uniswap/pools",
        "chain": c,
        "subgraph_name": name,
        "token": tok_sym,
        "token_address": resolved_token_id,
        "sort_by": sb,
        "limit": n,
    }
    return normalize_paid_response(
        payload,
        rows=rows,
        subgraph_id=sid,
        graphql_query=query,
        block_number=_meta_block(data),
        payment_method=payment_method,
    )


def preview_query_for_v1(path: str, params: dict[str, Any] | None = None) -> str | None:
    """Synthesize a plain-English query for free_preview on unpaid /v1/* 402 responses."""
    p = params or {}
    if path == "/v1/lido-lend/risk":
        return "Lido Lend market utilization and riskiest borrowers"
    if path == "/v1/aave/watch":
        mode = str(p.get("mode") or "liquidations").strip().lower()
        chain = str(p.get("chain") or "ethereum").strip().lower()
        if mode == "rates":
            return f"top Aave V3 {chain} markets by TVL"
        return "recent Aave V3 Ethereum liquidations"
    if path == "/v1/uniswap/pools":
        chain = str(p.get("chain") or "ethereum").strip().lower()
        token = str(p.get("token") or "").strip().upper()
        sort_by = str(p.get("sort_by") or "volume").strip().lower()
        if token:
            return f"top Uniswap V3 pools for {token} on {chain}"
        if sort_by == "tvl":
            return f"top Uniswap V3 pools on {chain} by TVL"
        return f"top Uniswap V3 pools on {chain} by volume"
    return None
