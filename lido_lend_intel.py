"""Lido Lend intelligence: live market + borrower health for Lido's
WETH/wstETH lending market on Ethereum mainnet.

Lido Lend is a Morpho Blue fork with a market controller (collateral
activation timer, supply cap, pause/freeze, guardian flags) and a
lender-settlement queue: suppliers can exit by taking borrower collateral
instead of waiting for idle liquidity. Its subgraph
(CYN2yvoiGyJjCrJV3EgTVtWK58MZ31rYhxojeYtdXoYR on The Graph Network) reproduces
on-chain state to the wei, but some of what an agent needs is only correct
when read live:

  * position health: the subgraph prices collateral with the oracle once a
    day and holds debt at the last event's totals, so its healthFactor lags;
  * interest since the last accrual, the controller flags and the settlement
    queue root.

So both paid endpoints combine the subgraph (history, borrower set, events)
with live mainnet eth_calls pinned to one block (one JSON-RPC batch, with
public-RPC fallbacks and short timeouts). Results are cached for
CACHE_TTL_S. Any upstream failure raises LidoLendUpstreamError, which the
HTTP handlers turn into a 502, so the x402 middleware never settles a
payment for an answer that was not produced.

Everything is read-only. No keys besides the gateway API key.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

# ── identifiers ────────────────────────────────────────────────────────────
SUBGRAPH_ID = "CYN2yvoiGyJjCrJV3EgTVtWK58MZ31rYhxojeYtdXoYR"   # Lido Lend (network, Ethereum)
LIDO_STAKING_SUBGRAPH_ID = "Sxx812XgeKyzQPaBpR5YZWmGV5fZuBaPdh7DFhzSwiQ"  # official Lido stETH
GATEWAY_URL = "https://gateway.thegraph.com/api/subgraphs/id/{subgraph_id}"

MARKET_ID = "0xe4af8961b4e5a779b85d8c461be1007e4b78a7933976e0a5f23121682020de29"
CORE = "0x026a770badc7126c7252Ef8d407E5b9C56147491"
CONTROLLER = "0xCF1B266d320CA9c0d4e13eF2C46465962F040e88"
VAULT = "0xd8765FA896be3D30A49B9a7d95453E34E2c7A056"
IRM_ROUTER = "0x81B7cC9523B30429110282d90db2fa90ff443d91"
IRM_MODEL = "0xf6f1565F4fD3d29E6bDAb86764A50BCde381422f"   # AdaptiveCurveIrm behind the router
ORACLE = "0x20a078F9940dC05C46De4153D1bCbd54D2b5b151"
CHAINLINK_STETH_ETH = "0x86392dC19c0b719886221c78AB11eb8Cf5c52812"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
WSTETH = "0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0"
LLTV = 980000000000000000  # 98%

RPC_URLS = (
    "https://ethereum.publicnode.com",
    "https://ethereum-rpc.publicnode.com",
    "https://rpc.mevblocker.io",
    "https://eth.drpc.org",
    "https://1rpc.io/eth",
)
_RPC_TIMEOUT = httpx.Timeout(4.0, connect=2.5)
_GQL_TIMEOUT = httpx.Timeout(10.0, connect=4.0)
CACHE_TTL_S = float(os.environ.get("GA_LIDO_LEND_CACHE_S", "45"))
MAX_BORROWERS = 40

WAD = 10**18
ORACLE_SCALE = 10**36
YEAR = 365 * 24 * 3600
VIRTUAL_SHARES = 10**6
VIRTUAL_ASSETS = 1
_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# 4-byte selectors (keccak of the signature), precomputed so this module needs
# no web3 dependency.
_SEL = {
    "market": "5c60e39a",                    # market(bytes32)
    "position": "93c52062",                  # position(bytes32,address)
    "borrowRateView": "8c00bf6b",            # borrowRateView((address,address,address,address,uint256),(uint128 x6))
    "rateAtTarget": "01977b57",              # rateAtTarget(bytes32)
    "price": "a035b1fe",                     # price()
    "latestRoundData": "feaf968c",           # latestRoundData()
    "isFrozen": "33eeb147",
    "isPaused": "b187bd26",
    "supplyCap": "8f770ad0",
    "maxDeposit": "6083e59a",                # controller maxDeposit()
    "hasBadDebt": "7992a979",
    "settlementBorrowersCount": "139294b2",
    "nextSettlementBorrower": "b9c7a210",    # nextSettlementBorrower(uint256)
    "positionOf": "fd2d39c5",                # positionOf(address)
    "totalAssets": "01e1d114",
    "totalSupply": "18160ddd",
    "balanceOf": "70a08231",
    "convertToAssets": "07a2d13a",
    "isSettlementEnabled": "d7bb876e",
}


class LidoLendIntelError(RuntimeError):
    """Unanswerable request (bad address, no position). Handlers answer 400."""


class LidoLendUpstreamError(RuntimeError):
    """RPC or gateway unavailable. Handlers answer 502; nothing is settled."""


# ── ABI helpers ───────────────────────────────────────────────────────────
def _w(v: int | str) -> str:
    if isinstance(v, str):
        v = int(v, 16)
    if v < 0:
        v += 1 << 256
    return format(v, "064x")


def _addr_w(a: str) -> str:
    return a.lower().removeprefix("0x").rjust(64, "0")


def _calldata(name: str, *words: str) -> str:
    return "0x" + _SEL[name] + "".join(words)


def _words(hexdata: str | None) -> list[int]:
    if not hexdata or hexdata == "0x":
        return []
    h = hexdata.removeprefix("0x")
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def _signed(v: int) -> int:
    return v - (1 << 256) if v >= 1 << 255 else v


def _addr_of(word: int) -> str:
    return "0x" + format(word, "064x")[-40:]


# ── Morpho math (SharesMathLib / MathLib) ─────────────────────────────────
def to_assets_down(shares: int, total_assets: int, total_shares: int) -> int:
    return shares * (total_assets + VIRTUAL_ASSETS) // (total_shares + VIRTUAL_SHARES)


def to_assets_up(shares: int, total_assets: int, total_shares: int) -> int:
    d = total_shares + VIRTUAL_SHARES
    return (shares * (total_assets + VIRTUAL_ASSETS) + d - 1) // d


def to_shares_down(assets: int, total_assets: int, total_shares: int) -> int:
    return assets * (total_shares + VIRTUAL_SHARES) // (total_assets + VIRTUAL_ASSETS)


def w_taylor_compounded(x: int, n: int) -> int:
    first = x * n
    second = first * first // (2 * WAD)
    third = second * first // (3 * WAD)
    return first + second + third


def accrue(m: dict, rate_per_s: int, now_ts: int) -> dict:
    """Project market totals to now_ts the way Morpho's _accrueInterest would."""
    out = dict(m)
    elapsed = max(0, now_ts - m["last_update"])
    if elapsed and m["tba"] and rate_per_s:
        interest = m["tba"] * w_taylor_compounded(rate_per_s, elapsed) // WAD
        out["tba"] = m["tba"] + interest
        out["tsa"] = m["tsa"] + interest
        if m["fee"]:
            fee_amount = interest * m["fee"] // WAD
            out["tss"] = m["tss"] + to_shares_down(fee_amount, out["tsa"] - fee_amount, m["tss"])
    out["elapsed_since_accrual_s"] = elapsed
    return out


def _apy(rate_per_s: float) -> float:
    return math.expm1(rate_per_s * YEAR)


def _dec(v: int | None, d: int = 18) -> float | None:
    return None if v is None else v / 10**d


def _r(v: float | None, n: int = 6) -> float | None:
    return None if v is None else round(v, n)


def _iso(ts: int | None) -> str | None:
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ts)))


def position_health(borrow_shares: int, collateral: int, mkt: dict, price: int,
                    market_ratio: float | None = None) -> dict:
    """Health of one position against (accrued) market totals and the oracle price."""
    debt = to_assets_up(borrow_shares, mkt["tba"], mkt["tbs"])
    col_value = collateral * price // ORACLE_SCALE
    max_borrow = col_value * LLTV // WAD
    out: dict[str, Any] = {
        "debt_weth": _r(_dec(debt)),
        "collateral_wsteth": _r(_dec(collateral)),
        "collateral_value_weth": _r(_dec(col_value)),
        "max_borrow_weth": _r(_dec(max_borrow)),
        "health_factor": None, "ltv": None, "liquidation_price_drop_pct": None,
        "health_factor_at_market_price": None,
    }
    if debt > 0:
        hf = max_borrow / debt
        out["health_factor"] = _r(hf, 4)
        out["liquidation_price_drop_pct"] = _r(max(0.0, (1 - 1 / hf)) * 100, 3) if hf > 0 else 0.0
        if market_ratio:
            out["health_factor_at_market_price"] = _r(hf * market_ratio, 4)
    if col_value > 0:
        out["ltv"] = _r(debt / col_value, 6)
    out["_debt_raw"] = debt
    return out


def _risk_band(hf: float | None) -> str:
    if hf is None:
        return "no_debt"
    if hf < 1:
        return "liquidatable"
    if hf < 1.02:
        return "critical"
    if hf < 1.05:
        return "high"
    if hf < 1.15:
        return "elevated"
    return "healthy"


# ── transport ─────────────────────────────────────────────────────────────
def _api_key() -> str:
    k = os.getenv("GRAPH_API_KEY") or os.getenv("GATEWAY_API_KEY") or os.getenv("GRAPH_GATEWAY_API_KEY") or ""
    if not k:
        raise LidoLendUpstreamError("GRAPH_API_KEY is not configured on this server")
    return k


async def _gql(client: httpx.AsyncClient, query: str) -> dict:
    url = GATEWAY_URL.format(subgraph_id=SUBGRAPH_ID)
    headers = {"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json",
               "User-Agent": "graph-advocate/lido-lend"}
    last = "unknown"
    for attempt in range(3):
        try:
            r = await client.post(url, json={"query": query}, headers=headers, timeout=_GQL_TIMEOUT)
            if r.status_code >= 500 or r.status_code == 429:
                last = f"gateway HTTP {r.status_code}"
            else:
                body = r.json()
                if body.get("errors"):
                    msg = str(body["errors"][0].get("message", ""))[:200]
                    if any(s in msg.lower() for s in ("timeout", "indexers", "unavailable", "bad indexers")):
                        last = msg
                    else:
                        raise LidoLendUpstreamError(f"subgraph query error: {msg}")
                elif isinstance(body.get("data"), dict):
                    return body["data"]
                else:
                    last = "empty gateway response"
        except (httpx.HTTPError, ValueError) as exc:
            last = type(exc).__name__
        await asyncio.sleep(0.4 * (attempt + 1))
    raise LidoLendUpstreamError(f"The Graph gateway unavailable ({last})")


async def _rpc_one(client: httpx.AsyncClient, url: str, payload: Any) -> Any:
    r = await client.post(url, json=payload, timeout=_RPC_TIMEOUT,
                          headers={"content-type": "application/json", "user-agent": "graph-advocate/lido-lend"})
    r.raise_for_status()
    return r.json()


async def _rpc_block(client: httpx.AsyncClient) -> tuple[int, int, str]:
    """Latest (number, timestamp, rpc_url) from the first healthy RPC."""
    last = "unknown"
    for url in RPC_URLS:
        try:
            d = await _rpc_one(client, url, {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                                             "params": ["latest", False]})
            res = d.get("result") if isinstance(d, dict) else None
            if res and res.get("number"):
                return int(res["number"], 16), int(res["timestamp"], 16), url
            last = f"{url}: bad block response"
        except Exception as exc:
            last = f"{url}: {type(exc).__name__}"
    raise LidoLendUpstreamError(f"Ethereum RPC unavailable ({last})")


async def _eth_batch(client: httpx.AsyncClient, calls: list[tuple[str, str]], block: int,
                     required: set[int], prefer: str | None = None) -> list[str | None]:
    """eth_call each (to, data) at `block` in ONE JSON-RPC batch.

    Returns per-call hex results; a reverted call is None. If any `required`
    call is missing (revert, rate-limit, or transport failure) the next RPC is
    tried; when none answers, LidoLendUpstreamError.
    """
    tag = hex(block)
    payload = [{"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [{"to": to, "data": data}, tag]}
               for i, (to, data) in enumerate(calls)]
    urls = ([prefer] if prefer else []) + [u for u in RPC_URLS if u != prefer]
    last = "unknown"
    for url in urls:
        try:
            d = await _rpc_one(client, url, payload)
            if not isinstance(d, list):
                last = f"{url}: batch not supported"
                continue
            by_id = {x.get("id"): x for x in d if isinstance(x, dict)}
            out = [(by_id.get(i) or {}).get("result") for i in range(len(calls))]
            missing = [i for i in required if not out[i] or out[i] == "0x"]
            if missing:
                err = (by_id.get(missing[0]) or {}).get("error")
                last = f"{url}: required call {missing[0]} failed ({str(err)[:80]})"
                continue
            return out
        except Exception as exc:
            last = f"{url}: {type(exc).__name__}"
    raise LidoLendUpstreamError(f"Ethereum RPC unavailable ({last})")


# ── cache ─────────────────────────────────────────────────────────────────
_cache: dict[str, tuple[float, dict]] = {}
_locks: dict[str, asyncio.Lock] = {}


async def _cached(key: str, ttl: float, fn) -> dict:
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return {**hit[1], "cached": True}
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.time():
            return {**hit[1], "cached": True}
        out = await fn()
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (time.time() + ttl, out)
        return {**out, "cached": False}


# ── shared live reads ─────────────────────────────────────────────────────
def _market_calls(budget_shares: int) -> list[tuple[str, str]]:
    mid = _w(MARKET_ID)
    return [
        (CORE, _calldata("market", mid)),                                  # 0
        (ORACLE, _calldata("price")),                                       # 1
        (CHAINLINK_STETH_ETH, _calldata("latestRoundData")),               # 2
        (IRM_MODEL, _calldata("rateAtTarget", mid)),                        # 3
        (CONTROLLER, _calldata("isFrozen")),                                # 4
        (CONTROLLER, _calldata("isPaused")),                                # 5
        (CONTROLLER, _calldata("supplyCap")),                               # 6
        (CONTROLLER, _calldata("maxDeposit")),                              # 7
        (CONTROLLER, _calldata("hasBadDebt")),                              # 8
        (CONTROLLER, _calldata("settlementBorrowersCount")),                # 9
        (CONTROLLER, _calldata("nextSettlementBorrower", _w(budget_shares))),  # 10
        (VAULT, _calldata("totalAssets")),                                  # 11
        (VAULT, _calldata("totalSupply")),                                  # 12
        (CORE, _calldata("isSettlementEnabled", mid)),                      # 13
    ]


_N_MARKET_CALLS = 14


def _borrow_rate_call(m: dict) -> tuple[str, str]:
    params = _addr_w(WETH) + _addr_w(WSTETH) + _addr_w(ORACLE) + _addr_w(IRM_ROUTER) + _w(LLTV)
    mk = "".join(_w(m[k]) for k in ("tsa", "tss", "tba", "tbs", "last_update", "fee"))
    return IRM_MODEL, _calldata("borrowRateView", params, mk)


def _parse_market(hexdata: str) -> dict:
    w = _words(hexdata)
    return {"tsa": w[0], "tss": w[1], "tba": w[2], "tbs": w[3], "last_update": w[4], "fee": w[5]}


def _bool(hexdata: str | None) -> bool | None:
    w = _words(hexdata)
    return bool(w[0]) if w else None


def _uint(hexdata: str | None) -> int | None:
    w = _words(hexdata)
    return w[0] if w else None


def _parse_dashboard(hexdata: str | None) -> dict | None:
    w = _words(hexdata)
    if len(w) < 11:
        return None
    return {"active": w[0], "activating": w[1], "dust": w[2], "unlock_time": w[3], "flag_count": w[4],
            "banned": bool(w[5]), "debt_assets": w[6], "settlement_ltv": w[7], "is_next_to_settle": bool(w[8]),
            "personal_slice_assets": w[9], "queue_root_slice_assets": w[10]}


async def _live_market(client: httpx.AsyncClient, budget_shares: int,
                       extra: list[tuple[str, str]] | None = None) -> dict:
    """One pinned-block read of everything market-level, plus `extra` calls."""
    block, block_ts, url = await _rpc_block(client)
    # The IRM's borrowRateView needs the stored market struct, so read it first
    # in the same batch as everything else, then one more call for the rate.
    calls = _market_calls(budget_shares) + list(extra or [])
    res = await _eth_batch(client, calls, block, required={0, 1}, prefer=url)
    stored = _parse_market(res[0])
    rate_res = await _eth_batch(client, [_borrow_rate_call(stored)], block, required={0}, prefer=url)
    rate = _uint(rate_res[0]) or 0
    price = _uint(res[1]) or 0
    if price <= 0:
        raise LidoLendUpstreamError("oracle returned no price")
    cl = _words(res[2])
    cl_answer = _signed(cl[1]) if len(cl) >= 5 else None
    cl_updated = cl[3] if len(cl) >= 5 else None
    rat = _words(res[3])
    nsb = _words(res[10])
    return {
        "block": block, "block_ts": block_ts, "rpc": url,
        "stored": stored, "accrued": accrue(stored, rate, block_ts),
        "borrow_rate_per_s": rate,
        "rate_at_target_per_s": _signed(rat[0]) if rat else None,
        "oracle_price": price,
        "chainlink_steth_eth": cl_answer, "chainlink_updated_at": cl_updated,
        "frozen": _bool(res[4]), "paused": _bool(res[5]),
        "supply_cap": _uint(res[6]), "controller_max_deposit": _uint(res[7]),
        "has_bad_debt": _bool(res[8]),
        "settlement_borrowers": _uint(res[9]),
        "queue_root": (_addr_of(nsb[0]) if nsb and nsb[0] else None),
        "queue_root_slice": ({"supply_shares": nsb[1], "borrow_shares": nsb[2], "remaining_borrow_shares": nsb[3]}
                             if len(nsb) >= 4 else None),
        "vault_total_assets": _uint(res[11]), "vault_total_supply": _uint(res[12]),
        "settlement_enabled": _bool(res[13]),
        "extra": res[_N_MARKET_CALLS:],
    }


def _market_block(live: dict) -> dict:
    a = live["accrued"]
    rate = live["borrow_rate_per_s"]
    util = (a["tba"] / a["tsa"]) if a["tsa"] else 0.0
    fee = a["fee"] / WAD
    borrow_apy = _apy(rate / WAD)
    supply_apy = _apy(rate / WAD * util * (1 - fee))
    price = live["oracle_price"] / ORACLE_SCALE  # WETH per wstETH
    cl = live["chainlink_steth_eth"]
    cl_ratio = cl / WAD if cl else None
    cap = live["supply_cap"]
    return {
        "market_id": MARKET_ID,
        "pair": "WETH (loan) / wstETH (collateral)",
        "lltv": LLTV / WAD,
        "fee": fee,
        "total_supply_weth": _r(_dec(a["tsa"])),
        "total_borrow_weth": _r(_dec(a["tba"])),
        "available_liquidity_weth": _r(_dec(max(0, a["tsa"] - a["tba"]))),
        "utilization": _r(util, 6),
        "target_utilization": 0.9,
        "borrow_apy": _r(borrow_apy, 6),
        "borrow_apr": _r(rate * YEAR / WAD, 6),
        "supply_apy": _r(supply_apy, 6),
        "rate_at_target_apr": (_r(live["rate_at_target_per_s"] * YEAR / WAD, 6)
                               if live["rate_at_target_per_s"] is not None else None),
        "interest_accrued_since_last_update_weth": _r(_dec(a["tba"] - live["stored"]["tba"]), 9),
        "seconds_since_last_accrual": a["elapsed_since_accrual_s"],
        "supply_cap_weth": _r(_dec(cap)) if cap is not None else None,
        "supply_cap_usage": (_r(a["tsa"] / cap, 6) if cap else None),
        "vault": {
            "address": VAULT,
            "total_assets_weth": _r(_dec(live["vault_total_assets"])),
            "share_price": (_r(live["vault_total_assets"] / live["vault_total_supply"], 9)
                            if live["vault_total_assets"] and live["vault_total_supply"] else None),
        },
        "oracle": {
            "address": ORACLE,
            "price_weth_per_wsteth": _r(price, 9),
            "note": "Lido Lend's oracle values wstETH at its stETH redemption rate (stETH = 1 ETH).",
        },
        "oracle_vs_market": {
            "chainlink_steth_eth": _r(cl_ratio, 6),
            "chainlink_updated_at": _iso(live["chainlink_updated_at"]),
            "market_price_weth_per_wsteth": _r(price * cl_ratio, 9) if cl_ratio else None,
            "gap_bps": _r((cl_ratio - 1) * 10_000, 2) if cl_ratio else None,
            "meaning": ("Negative gap = stETH trades below 1 ETH on the market. Health uses the oracle, "
                        "so positions look healthier than a market-price valuation would."),
        },
    }


def _controller_block(live: dict) -> dict:
    return {
        "address": CONTROLLER,
        "paused": live["paused"], "frozen": live["frozen"],
        "has_bad_debt": live["has_bad_debt"],
        "settlement_enabled": live["settlement_enabled"],
        "deposit_headroom_weth": _r(_dec(live["controller_max_deposit"])),
        "settlement_queue": {
            "borrowers": live["settlement_borrowers"],
            "root": live["queue_root"],
        },
    }


# ── public: market report ($0.05) ─────────────────────────────────────────
_REPORT_GQL = """
{
  _meta { block { number timestamp } hasIndexingErrors }
  market(id: "%(mid)s") {
    totalSupplyShares activeSupplierCount activeBorrowerCount positionCount
    supplyCount borrowCount settlementCount liquidationCount
    cumulativeSettledDebt cumulativeSettledCollateral cumulativeBadDebt cumulativeInterest
    createdAtTimestamp
  }
  positions(first: %(n)d, where: { market: "%(mid)s", borrowShares_gt: "0" }, orderBy: borrowShares, orderDirection: desc) {
    account { id }
  }
  settlements(first: 10, orderBy: timestamp, orderDirection: desc, where: { market: "%(mid)s" }) {
    timestamp lender { id } borrower { id } debtCanceled collateralSeized impliedPrice transactionHash
  }
  liquidations(first: 5, orderBy: timestamp, orderDirection: desc, where: { market: "%(mid)s" }) {
    timestamp borrower { id } liquidator repaid seized badDebt transactionHash
  }
  marketDailySnapshots(first: 30, orderBy: day, orderDirection: desc, where: { market: "%(mid)s" }) {
    date totalSupply totalBorrow utilization borrowAPY supplyAPY
    dailySupplied dailyWithdrawn dailyBorrowed dailyRepaid dailyCollateralDeposited
    dailyCollateralWithdrawn dailyInterest dailySettledDebt dailyLiquidatedRepaid
    activeBorrowerCount eventCount
  }
  vaults(first: 1) { holderCount depositCount withdrawCount settleCount fallbackExitCount }
  guardianSignals_collection(first: 1) { quorum heartbeatCount lastHeartbeatAt signalCount }
}
"""

# Daily volume fields on MarketDailySnapshot are raw token units (18 decimals).
_DAILY_RAW = {
    "dailySupplied": "supplied_weth", "dailyWithdrawn": "withdrawn_weth",
    "dailyBorrowed": "borrowed_weth", "dailyRepaid": "repaid_weth",
    "dailyCollateralDeposited": "collateral_deposited_wsteth",
    "dailyCollateralWithdrawn": "collateral_withdrawn_wsteth",
    "dailyInterest": "interest_weth", "dailySettledDebt": "settled_debt_weth",
    "dailyLiquidatedRepaid": "liquidated_repaid_weth",
}


def _f(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _history_block(snaps: list[dict]) -> dict:
    days = []
    for s in reversed(snaps or []):
        row = {"date": time.strftime("%Y-%m-%d", time.gmtime(int(s["date"]))),
               "total_supply_weth": _r(_f(s.get("totalSupply")), 4),
               "total_borrow_weth": _r(_f(s.get("totalBorrow")), 4),
               "utilization": _r(_f(s.get("utilization")), 4),
               "borrow_apy": _r(_f(s.get("borrowAPY")), 6),
               "supply_apy": _r(_f(s.get("supplyAPY")), 6),
               "active_borrowers": s.get("activeBorrowerCount"),
               "events": s.get("eventCount")}
        for raw, name in _DAILY_RAW.items():
            row[name] = _r(int(s.get(raw) or 0) / WAD, 6)
        days.append(row)

    def tot(k):
        return _r(sum(d[k] or 0 for d in days), 6)

    apys = [d["borrow_apy"] for d in days if d["borrow_apy"] is not None]
    utils = [d["utilization"] for d in days if d["utilization"] is not None]
    return {
        "window_days": len(days),
        "totals": {name: tot(name) for name in _DAILY_RAW.values()},
        "borrow_apy": {"min": min(apys) if apys else None, "max": max(apys) if apys else None,
                       "avg": _r(sum(apys) / len(apys), 6) if apys else None},
        "utilization": {"min": min(utils) if utils else None, "max": max(utils) if utils else None},
        "daily": days,
        "note": "End-of-day UTC snapshots from the subgraph; daily volumes normalized from wei.",
    }


async def _build_report() -> dict:
    t0 = time.monotonic()
    async with httpx.AsyncClient() as client:
        sg = await _gql(client, _REPORT_GQL % {"mid": MARKET_ID, "n": MAX_BORROWERS})
        mk = sg.get("market")
        if not mk:
            raise LidoLendUpstreamError("subgraph returned no Lido Lend market")
        borrowers = [p["account"]["id"] for p in (sg.get("positions") or []) if p.get("account")]
        mid = _w(MARKET_ID)
        extra = []
        for b in borrowers:
            extra.append((CORE, _calldata("position", mid, _addr_w(b))))
            extra.append((CONTROLLER, _calldata("positionOf", _addr_w(b))))
        live = await _live_market(client, int(mk.get("totalSupplyShares") or 0) or WAD, extra)

    mb = _market_block(live)
    cl_ratio = mb["oracle_vs_market"]["chainlink_steth_eth"]
    rows = []
    for i, b in enumerate(borrowers):
        pw = _words(live["extra"][2 * i])
        if len(pw) < 3 or pw[1] == 0:
            continue  # repaid since the subgraph's last block
        h = position_health(pw[1], pw[2], live["accrued"], live["oracle_price"], cl_ratio)
        dash = _parse_dashboard(live["extra"][2 * i + 1]) or {}
        h.pop("_debt_raw", None)
        rows.append({
            "borrower": b, **h,
            "risk": _risk_band(h["health_factor"]),
            "activating_wsteth": _r(_dec(dash.get("activating"))),
            "settlement_target_ltv": (_r(dash["settlement_ltv"] / WAD, 4) if dash.get("settlement_ltv") else None),
            "next_to_settle": dash.get("is_next_to_settle"),
            "banned": dash.get("banned"),
        })
    rows.sort(key=lambda r: (r["health_factor"] is None, r["health_factor"] or 0))
    total_debt = sum(r["debt_weth"] or 0 for r in rows)
    at_risk = [r for r in rows if r["risk"] in ("liquidatable", "critical", "high")]

    meta = sg.get("_meta") or {}
    sg_ts = ((meta.get("block") or {}).get("timestamp"))
    gs = (sg.get("guardianSignals_collection") or [None])[0] or {}
    report = {
        "protocol": "Lido Lend",
        "chain": "ethereum",
        "as_of": {"block": live["block"], "timestamp": _iso(live["block_ts"])},
        "market": mb,
        "controller": _controller_block(live),
        "borrowers": {
            "count": len(rows),
            "total_debt_weth": _r(total_debt),
            "at_risk_count": len(at_risk),
            "at_risk_debt_weth": _r(sum(r["debt_weth"] or 0 for r in at_risk)),
            "riskiest_first": rows,
            "risk_bands": "liquidatable <1, critical <1.02, high <1.05, elevated <1.15, healthy >=1.15 (health factor)",
            "onchain_borrower_count": live["settlement_borrowers"],
            "coverage_note": (None if live["settlement_borrowers"] in (None, len(rows)) else
                              "On-chain settlement queue size differs from the borrowers listed: a position "
                              "opened or closed after the subgraph's indexed block. Retry in a minute."),
        },
        "activity": {
            "suppliers": mk.get("activeSupplierCount"),
            "lifetime": {
                "supplies": mk.get("supplyCount"), "borrows": mk.get("borrowCount"),
                "settlements": mk.get("settlementCount"), "liquidations": mk.get("liquidationCount"),
                "settled_debt_weth": _r(int(mk.get("cumulativeSettledDebt") or 0) / WAD),
                "settled_collateral_wsteth": _r(int(mk.get("cumulativeSettledCollateral") or 0) / WAD),
                "bad_debt_weth": _r(int(mk.get("cumulativeBadDebt") or 0) / WAD),
                "interest_weth": _r(int(mk.get("cumulativeInterest") or 0) / WAD),
            },
            "recent_settlements": [{
                "time": _iso(s.get("timestamp")), "lender": (s.get("lender") or {}).get("id"),
                "borrower": (s.get("borrower") or {}).get("id"),
                "debt_canceled_weth": _r(_f(s.get("debtCanceled"))),
                "collateral_seized_wsteth": _r(_f(s.get("collateralSeized"))),
                "implied_price_weth_per_wsteth": _r(_f(s.get("impliedPrice")), 9),
                "tx": s.get("transactionHash"),
            } for s in (sg.get("settlements") or [])],
            "recent_liquidations": [{
                "time": _iso(x.get("timestamp")), "borrower": (x.get("borrower") or {}).get("id"),
                "repaid_weth": _r(_f(x.get("repaid"))), "seized_wsteth": _r(_f(x.get("seized"))),
                "bad_debt_weth": _r(_f(x.get("badDebt"))), "tx": x.get("transactionHash"),
            } for x in (sg.get("liquidations") or [])],
            "vault": (sg.get("vaults") or [None])[0],
            "guardians": {"quorum": gs.get("quorum"), "heartbeats": gs.get("heartbeatCount"),
                          "last_heartbeat": _iso(gs.get("lastHeartbeatAt")), "signals": gs.get("signalCount")},
        },
        "history_30d": _history_block(sg.get("marketDailySnapshots") or []),
        "source": {
            "subgraph_id": SUBGRAPH_ID,
            "subgraph_indexed_block": (meta.get("block") or {}).get("number"),
            "subgraph_indexed_at": _iso(sg_ts),
            "subgraph_has_indexing_errors": meta.get("hasIndexingErrors"),
            "live_reads": "Ethereum mainnet eth_call at as_of.block (market, AdaptiveCurveIrm, oracle, "
                          "Chainlink stETH/ETH, controller, vault, every borrower's position)",
            "contracts": {"core": CORE, "controller": CONTROLLER, "vault": VAULT, "irm": IRM_MODEL,
                          "oracle": ORACLE, "chainlink_steth_eth": CHAINLINK_STETH_ETH},
        },
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    return report


async def lido_lend_market_report() -> dict:
    """Full live market report. Raises LidoLendUpstreamError on any outage."""
    return await _cached("report", CACHE_TTL_S, _build_report)


# ── public: position ($0.01) ──────────────────────────────────────────────
_POSITION_GQL = """
{
  _meta { block { number timestamp } }
  market(id: "%(mid)s") { totalSupplyShares }
  positions(where: { market: "%(mid)s", account: "%(a)s" }) {
    supplyShares borrowShares collateral supply borrow collateralBD activatingCollateral activeCollateral
    dustCollateral activatingStart activatingDelay settlementLtv suspectCount strikes banned
    totalSupplied totalWithdrawn totalBorrowed totalRepaid settledDebt settledCollateral liquidatedCollateral
    createdAtTimestamp lastUpdatedTimestamp
  }
  supplies(first: 10, orderBy: timestamp, orderDirection: desc, where: { account: "%(a)s" }) { timestamp amount transactionHash }
  withdraws(first: 10, orderBy: timestamp, orderDirection: desc, where: { account: "%(a)s" }) { timestamp amount transactionHash }
  borrows(first: 10, orderBy: timestamp, orderDirection: desc, where: { account: "%(a)s" }) { timestamp amount transactionHash }
  repays(first: 10, orderBy: timestamp, orderDirection: desc, where: { account: "%(a)s" }) { timestamp amount transactionHash }
  supplyCollaterals(first: 10, orderBy: timestamp, orderDirection: desc, where: { account: "%(a)s" }) { timestamp amount transactionHash }
  withdrawCollaterals(first: 10, orderBy: timestamp, orderDirection: desc, where: { account: "%(a)s" }) { timestamp amount transactionHash }
  asBorrower: settlements(first: 10, orderBy: timestamp, orderDirection: desc, where: { borrower: "%(a)s" }) { timestamp debtCanceled collateralSeized lender { id } transactionHash }
  asLender: settlements(first: 10, orderBy: timestamp, orderDirection: desc, where: { lender: "%(a)s" }) { timestamp debtCanceled collateralSeized borrower { id } transactionHash }
  liquidations(first: 10, orderBy: timestamp, orderDirection: desc, where: { borrower: "%(a)s" }) { timestamp repaid seized badDebt transactionHash }
  collateralActivationEvents(first: 10, orderBy: timestamp, orderDirection: desc, where: { borrower: "%(a)s" }) {
    type amount activating activatingStart activatingDelay timestamp transactionHash
  }
}
"""

_EVENT_KINDS = (
    ("supplies", "supply", "weth"), ("withdraws", "withdraw", "weth"), ("borrows", "borrow", "weth"),
    ("repays", "repay", "weth"), ("supplyCollaterals", "supply_collateral", "wsteth"),
    ("withdrawCollaterals", "withdraw_collateral", "wsteth"),
)


def _norm_address(address: Any) -> str:
    a = str(address or "").strip()
    if not _ADDR_RE.match(a):
        raise LidoLendIntelError("address must be a 0x-prefixed 20-byte hex address")
    return a.lower()


async def _build_position(a: str) -> dict:
    t0 = time.monotonic()
    async with httpx.AsyncClient() as client:
        sg = await _gql(client, _POSITION_GQL % {"mid": MARKET_ID, "a": a})
        budget = int(((sg.get("market") or {}).get("totalSupplyShares")) or 0) or WAD
        mid = _w(MARKET_ID)
        extra = [
            (CORE, _calldata("position", mid, _addr_w(a))),
            (CONTROLLER, _calldata("positionOf", _addr_w(a))),
            (VAULT, _calldata("balanceOf", _addr_w(a))),
        ]
        live = await _live_market(client, budget, extra)
        vault_shares = _uint(live["extra"][2]) or 0
        vault_assets = None
        if vault_shares:
            r = await _eth_batch(client, [(VAULT, _calldata("convertToAssets", _w(vault_shares)))],
                                 live["block"], required=set(), prefer=live["rpc"])
            vault_assets = _uint(r[0])

    pw = _words(live["extra"][0])
    if len(pw) < 3:
        raise LidoLendUpstreamError("position() returned no data")
    supply_shares, borrow_shares, collateral = pw[0], pw[1], pw[2]
    dash = _parse_dashboard(live["extra"][1]) or {}
    sg_pos = (sg.get("positions") or [None])[0]
    events = []
    for key, kind, unit in _EVENT_KINDS:
        for e in sg.get(key) or []:
            events.append({"type": kind, "time": _iso(e.get("timestamp")), "_ts": int(e.get("timestamp") or 0),
                           f"amount_{unit}": _r(_f(e.get("amount"))), "tx": e.get("transactionHash")})
    for s in sg.get("asBorrower") or []:
        events.append({"type": "settled_as_borrower", "time": _iso(s.get("timestamp")), "_ts": int(s["timestamp"]),
                       "debt_canceled_weth": _r(_f(s.get("debtCanceled"))),
                       "collateral_seized_wsteth": _r(_f(s.get("collateralSeized"))),
                       "lender": (s.get("lender") or {}).get("id"), "tx": s.get("transactionHash")})
    for s in sg.get("asLender") or []:
        events.append({"type": "settled_as_lender", "time": _iso(s.get("timestamp")), "_ts": int(s["timestamp"]),
                       "debt_canceled_weth": _r(_f(s.get("debtCanceled"))),
                       "collateral_received_wsteth": _r(_f(s.get("collateralSeized"))),
                       "borrower": (s.get("borrower") or {}).get("id"), "tx": s.get("transactionHash")})
    for x in sg.get("liquidations") or []:
        events.append({"type": "liquidated", "time": _iso(x.get("timestamp")), "_ts": int(x["timestamp"]),
                       "repaid_weth": _r(_f(x.get("repaid"))), "seized_wsteth": _r(_f(x.get("seized"))),
                       "bad_debt_weth": _r(_f(x.get("badDebt"))), "tx": x.get("transactionHash")})
    events.sort(key=lambda e: -e["_ts"])
    for e in events:
        e.pop("_ts", None)

    if not (supply_shares or borrow_shares or collateral or vault_shares or sg_pos or events):
        raise LidoLendIntelError(f"{a} has no Lido Lend position or history")

    mb = _market_block(live)
    cl_ratio = mb["oracle_vs_market"]["chainlink_steth_eth"]
    h = position_health(borrow_shares, collateral, live["accrued"], live["oracle_price"], cl_ratio)
    h.pop("_debt_raw", None)
    acc = live["accrued"]
    now = live["block_ts"]
    unlock = dash.get("unlock_time") or 0
    activ = [{"type": (c.get("type") or "").lower(), "time": _iso(c.get("timestamp")),
              "amount_wsteth": _r(int(c.get("amount") or 0) / WAD),
              "activating_wsteth": _r(int(c.get("activating") or 0) / WAD),
              "delay_s": int(c.get("activatingDelay") or 0) or None, "tx": c.get("transactionHash")}
             for c in (sg.get("collateralActivationEvents") or [])]
    queue_root = live["queue_root"]
    in_queue = borrow_shares > 0 and bool(live["settlement_enabled"])
    out = {
        "protocol": "Lido Lend",
        "address": a,
        "as_of": {"block": live["block"], "timestamp": _iso(now)},
        "health": {**h, "risk": _risk_band(h["health_factor"]), "lltv": LLTV / WAD,
                   "note": ("Oracle-valued (stETH = 1 ETH). health_factor_at_market_price re-values the "
                            "collateral at Chainlink stETH/ETH.")},
        "supply": {
            "direct_supply_weth": _r(_dec(to_assets_down(supply_shares, acc["tsa"], acc["tss"]))),
            "vault_shares": _r(_dec(vault_shares)),
            "vault_assets_weth": _r(_dec(vault_assets)) if vault_assets is not None else None,
        },
        "collateral_activation": {
            "active_wsteth": _r(_dec(dash.get("active"))),
            "activating_wsteth": _r(_dec(dash.get("activating"))),
            "dust_wsteth": _r(_dec(dash.get("dust"))),
            "unlock_time": _iso(unlock) if unlock else None,
            "seconds_until_unlock": max(0, unlock - now) if unlock else 0,
            "timer_elapsed": bool(unlock) and unlock <= now,
            "note": "Only active collateral can back new borrows; activating collateral is on the controller's timer.",
            "recent_events": activ,
        },
        "settlement": {
            "in_settlement_queue": in_queue,
            "is_next_to_settle": dash.get("is_next_to_settle"),
            "queue_root": queue_root,
            "queue_size": live["settlement_borrowers"],
            "personal_target_ltv": (_r(dash["settlement_ltv"] / WAD, 4) if dash.get("settlement_ltv") else None),
            "personal_slice_weth": _r(_dec(dash.get("personal_slice_assets"))),
            "queue_root_slice_weth": _r(_dec(dash.get("queue_root_slice_assets"))),
            "meaning": ("Lenders exiting Lido Lend can cancel borrower debt in exchange for collateral. "
                        "The queue root (lowest health) is settled first; a personal target LTV lets any "
                        "lender settle you down to that LTV."),
        },
        "guardian": {"flags": dash.get("flag_count"), "banned": dash.get("banned"),
                     "suspect_count": (sg_pos or {}).get("suspectCount"),
                     "strikes": (sg_pos or {}).get("strikes")},
        "lifetime": ({
            "supplied_weth": _r(int(sg_pos["totalSupplied"]) / WAD),
            "withdrawn_weth": _r(int(sg_pos["totalWithdrawn"]) / WAD),
            "borrowed_weth": _r(int(sg_pos["totalBorrowed"]) / WAD),
            "repaid_weth": _r(int(sg_pos["totalRepaid"]) / WAD),
            "settled_debt_weth": _r(int(sg_pos["settledDebt"]) / WAD),
            "settled_collateral_wsteth": _r(int(sg_pos["settledCollateral"]) / WAD),
            "liquidated_collateral_wsteth": _r(int(sg_pos["liquidatedCollateral"]) / WAD),
            "first_seen": _iso(sg_pos.get("createdAtTimestamp")),
            "last_activity": _iso(sg_pos.get("lastUpdatedTimestamp")),
        } if sg_pos else None),
        "recent_events": events[:20],
        "market": {k: mb[k] for k in ("utilization", "borrow_apy", "supply_apy")} | {
            "oracle_vs_market_gap_bps": mb["oracle_vs_market"]["gap_bps"],
            "paused": live["paused"], "frozen": live["frozen"]},
        "source": {"subgraph_id": SUBGRAPH_ID,
                   "subgraph_indexed_block": ((sg.get("_meta") or {}).get("block") or {}).get("number"),
                   "live_reads": "Ethereum mainnet eth_call at as_of.block"},
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    return out


async def lido_lend_position(address: Any) -> dict:
    """Live health + settlement status for one address. Raises LidoLendIntelError
    (bad/unknown address) or LidoLendUpstreamError (outage)."""
    a = _norm_address(address)
    return await _cached(f"pos:{a}", min(CACHE_TTL_S, 30.0), lambda: _build_position(a))


# ── routing helpers (free /route + previews) ──────────────────────────────
_LIDO_LEND_EXPLICIT_RE = re.compile(r"\blido[\s_-]*lend(ing)?\b|\blidolend\b|\blendwethwsteth\b", re.I)
_LIDO_LENDING_INTENT_RE = re.compile(
    r"\b(borrow(er|ers|ing|s)?|loans?|collateral|ltv|health|liquidat\w*|settle\w*|supply cap|"
    r"utili[sz]ation|lenders?|lending)\b", re.I)
_OTHER_LENDING_RE = re.compile(r"\b(aave|morpho|spark|compound|euler|fluid|maker|sky|kamino|venus)\b", re.I)


def is_lido_lend_question(text: str | None) -> bool:
    """Lido Lend, not Lido staking and not wstETH on another lending protocol."""
    t = text or ""
    if _LIDO_LEND_EXPLICIT_RE.search(t):
        return True
    return bool(re.search(r"\blido\b", t, re.I) and _LIDO_LENDING_INTENT_RE.search(t)
                and not _OTHER_LENDING_RE.search(t))


_MARKET_FIELDS = ("id totalSupply totalBorrow utilization borrowAPY supplyAPY rateAtTargetAPR oraclePriceBD "
                  "activeBorrowerCount settlementEnabled controller { frozen paused supplyCap }")

ROUTE_QUERIES = {
    "health": (
        "{\n  markets(first: 1) { " + _MARKET_FIELDS + " }\n"
        "  positions(first: 10, orderBy: healthFactor, orderDirection: asc, where: { borrowShares_gt: \"0\" }) {\n"
        "    account { id } borrow collateralBD healthFactor ltv liquidationPriceDrop activatingCollateral\n  }\n}"
    ),
    "settlement": (
        "{\n  settlements(first: 10, orderBy: timestamp, orderDirection: desc) {\n"
        "    timestamp lender { id } borrower { id } debtCanceled collateralSeized impliedPrice transactionHash\n  }\n}"
    ),
    "history": (
        "{\n  marketDailySnapshots(first: 30, orderBy: day, orderDirection: desc) {\n"
        "    date totalSupply totalBorrow utilization borrowAPY supplyAPY dailyBorrowed dailyRepaid dailySupplied\n  }\n}"
    ),
    "vault": (
        "{\n  vaults(first: 1) { id name totalAssets totalSupply sharePrice holderCount settleCount fallbackExitCount }\n}"
    ),
}


def _route_query_for(text: str) -> tuple[str, str]:
    low = (text or "").lower()
    m = re.search(r"0x[0-9a-fA-F]{40}", text or "")
    if m:
        a = m.group(0).lower()
        return "address", (
            "{\n  positions(where: { account: \"%s\" }) {\n"
            "    market { id } supply borrow collateralBD healthFactor ltv liquidationPriceDrop\n"
            "    activatingCollateral activeCollateral settlementLtv banned\n  }\n}" % a)
    if re.search(r"settle|lender exit|exit queue", low):
        return "settlement", ROUTE_QUERIES["settlement"]
    if re.search(r"histor|daily|30.?d|trend|over time|volume", low):
        return "history", ROUTE_QUERIES["history"]
    if re.search(r"vault|erc-?4626|share price", low):
        return "vault", ROUTE_QUERIES["vault"]
    return "health", ROUTE_QUERIES["health"]


def route_rec(text: str) -> dict | None:
    """Deterministic routing answer for a Lido Lend question (no model call)."""
    if not is_lido_lend_question(text):
        return None
    kind, query = _route_query_for(text)
    endpoint = GATEWAY_URL.format(subgraph_id=SUBGRAPH_ID)
    one_line = " ".join(query.split()).replace('"', '\\"')
    has_addr = kind == "address"
    return {
        "recommendation": "subgraph-registry",
        "confidence": "high",
        "reason": (
            "Lido Lend (Lido's WETH/wstETH lending market on Ethereum, a Morpho Blue fork with a "
            "settlement queue and collateral activation) is indexed by its own subgraph "
            f"{SUBGRAPH_ID} on The Graph Network. Messari lending subgraphs do not cover it, and the "
            "official Lido subgraph only covers stETH staking."
        ),
        "query_ready": {"tool": "execute_query_by_subgraph_id",
                        "args": {"subgraph_id": SUBGRAPH_ID, "query": query}},
        "curl_example": (
            f"curl -X POST {endpoint} \\\n"
            f"  -H \"Authorization: Bearer <API_KEY>\" \\\n"
            f"  -H \"Content-Type: application/json\" \\\n"
            f"  -d '{{\"query\":\"{one_line}\"}}'"
        ),
        "endpoint": endpoint,
        "field_warning": (
            "Subgraph healthFactor/ltv use a once-a-day oracle read and the totals at the position's last "
            "event, so they lag. MarketDailySnapshot daily* volume fields are raw wei (divide by 1e18). "
            "For live health use POST /lido-lend/position."
        ),
        "alternatives": [
            {"service": "graph-advocate POST /lido-lend/position" if has_addr else "graph-advocate POST /lido-lend",
             "reason": ("$0.01: live health, LTV, liquidation distance, activation buckets and settlement-queue "
                        "status for one address" if has_addr else
                        "$0.05: live market report with every borrower's live health (riskiest first), IRM "
                        "rates, oracle vs Chainlink stETH/ETH gap, controller state and 30-day history"),
             "confidence": "high"},
            {"service": "official Lido subgraph",
             "reason": f"stETH staking (APR, rewards, holders): subgraph {LIDO_STAKING_SUBGRAPH_ID}",
             "confidence": "medium"},
        ],
        "lido_lend": True,
    }


def preview_rows(data: dict) -> list[dict]:
    """live_preview rows for the free 402 teaser: market summary + riskiest borrowers."""
    out = []
    for m in data.get("markets") or []:
        c = m.get("controller") or {}
        out.append({
            "rank": 0, "market": "WETH/wstETH",
            "total_supply_weth": _r(_f(m.get("totalSupply")), 2),
            "total_borrow_weth": _r(_f(m.get("totalBorrow")), 2),
            "utilization_pct": _r((_f(m.get("utilization")) or 0) * 100, 2),
            "borrow_apy_pct": _r((_f(m.get("borrowAPY")) or 0) * 100, 3),
            "borrowers": m.get("activeBorrowerCount"),
            "paused": c.get("paused"), "frozen": c.get("frozen"),
        })
    for i, p in enumerate(data.get("positions") or [], 1):
        out.append({
            "rank": i, "borrower": (p.get("account") or {}).get("id"),
            "debt_weth": _r(_f(p.get("borrow")), 3),
            "collateral_wsteth": _r(_f(p.get("collateralBD")), 3),
            "health_factor": _r(_f(p.get("healthFactor")), 4),
            "ltv_pct": _r((_f(p.get("ltv")) or 0) * 100, 2),
        })
    return out
