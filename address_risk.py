"""On-chain `risk.address` answers grounded in Base JSON-RPC.

Free-tier caller-schema jobs used to ask the model whether an address was a
contract. On 2026-12-21..28 that guessed wrong against Base `eth_getCode`
(a 10,064-byte contract labeled EOA; an empty-code nonce-0 account labeled
contract) and invented heuristics such as "checksum format". This module
reads `eth_getCode`, `eth_getBalance`, and `eth_getTransactionCount` through
the existing Base RPC failover helper and builds score / level / reasons
from those results only. If RPC fails, the reply is explicitly unverified.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable

import grounded_lookup as gl

log = logging.getLogger("graph-advocate")

_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}\b")
_RISK_JOB_RE = re.compile(r"\brisk\.address\b", re.I)
_RISK_KEYS = {"is_contract", "score", "level", "reasons"}

# Score bands stay aligned with level so a "low" verdict cannot carry a
# medium-caution sentence, and the reverse.
_EOA_SCORE = 18
_CONTRACT_SCORE = 46
_EIP7702_SCORE = 32


def is_risk_address_request(text: str | None) -> bool:
    raw = text or ""
    if _RISK_JOB_RE.search(raw):
        return True
    keys = {k.lower() for k in gl.requested_keys(raw)}
    return bool(_ADDR_RE.search(raw) and _RISK_KEYS <= keys)


def _hex_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip().lower()
    if not s:
        return None
    try:
        return int(s, 16) if s.startswith("0x") else int(s)
    except ValueError:
        return None


def _code_bytes(code: Any) -> int:
    if not code or code in ("0x", "0x0", "0x00"):
        return 0
    h = str(code).lower()
    if h.startswith("0x"):
        h = h[2:]
    if len(h) % 2:
        h = "0" + h
    return len(h) // 2


def _is_eip7702(code: Any) -> bool:
    h = str(code or "").lower()
    return h.startswith("0xef0100") and _code_bytes(code) >= 23


def _rpc_call(method: str, params: list) -> Any:
    import base_rpc
    return base_rpc.call(method, params, timeout=5.0)


def read_account(address: str, rpc: Callable[[str, list], Any] | None = None) -> dict[str, Any]:
    """Return verified account facts, or raise if any RPC read fails."""
    call = rpc or _rpc_call
    addr = address.lower()
    code = call("eth_getCode", [addr, "latest"])
    balance = call("eth_getBalance", [addr, "latest"])
    nonce = call("eth_getTransactionCount", [addr, "latest"])
    if code is None:
        raise RuntimeError("eth_getCode returned no result")
    return {
        "address": addr,
        "code": code,
        "code_bytes": _code_bytes(code),
        "balance_wei": _hex_int(balance),
        "nonce": _hex_int(nonce),
        "eip7702": _is_eip7702(code),
    }


def _verdict(facts: dict[str, Any]) -> dict[str, Any]:
    code_bytes = int(facts.get("code_bytes") or 0)
    nonce = facts.get("nonce")
    balance = facts.get("balance_wei")
    nonce_txt = "unknown" if nonce is None else str(nonce)
    bal_txt = "unknown" if balance is None else str(balance)

    if facts.get("eip7702"):
        reasons = [
            f"eth_getCode returned {code_bytes} bytes of EIP-7702 delegation designator bytecode.",
            f"eth_getTransactionCount nonce is {nonce_txt}; eth_getBalance is {bal_txt} wei.",
            "This is a delegated EOA, not a deployed contract. Score and level follow that on-chain reading.",
        ]
        return {
            "is_contract": False,
            "score": _EIP7702_SCORE,
            "level": "low",
            "reasons": reasons,
            "verified": True,
            "status": "verified",
        }

    if code_bytes > 0:
        reasons = [
            f"eth_getCode returned {code_bytes} bytes of contract bytecode, so this address is a contract.",
            f"eth_getTransactionCount nonce is {nonce_txt}; eth_getBalance is {bal_txt} wei.",
            "Contract status is taken from bytecode length returned by eth_getCode.",
        ]
        return {
            "is_contract": True,
            "score": _CONTRACT_SCORE,
            "level": "medium",
            "reasons": reasons,
            "verified": True,
            "status": "verified",
        }

    reasons = [
        "eth_getCode returned empty bytecode, so this address is an EOA.",
        f"eth_getTransactionCount nonce is {nonce_txt}; eth_getBalance is {bal_txt} wei.",
        "EOA status is taken from the empty eth_getCode result.",
    ]
    return {
        "is_contract": False,
        "score": _EOA_SCORE,
        "level": "low",
        "reasons": reasons,
        "verified": True,
        "status": "verified",
    }


def _unverified(reason: str) -> dict[str, Any]:
    return {
        "is_contract": None,
        "score": None,
        "level": "unknown",
        "reasons": [
            f"On-chain verification did not complete: {reason}",
            "is_contract, score, and level are unverified until eth_getCode succeeds.",
        ],
        "verified": False,
        "status": "unverified",
    }


def _fill_keys(keys: list[str], facts: dict[str, Any], verdict: dict[str, Any],
               request: str) -> dict[str, Any]:
    addr = facts.get("address")
    chain = gl.detect_chain(request or "")
    values = {
        **verdict,
        "address": addr,
        "chain": chain or "base",
        "chain_id": 8453 if (chain in (None, "base")) else None,
        "code_bytes": facts.get("code_bytes"),
        "nonce": facts.get("nonce"),
        "balance_wei": facts.get("balance_wei"),
        "bytecode_bytes": facts.get("code_bytes"),
    }
    if not keys:
        out = {
            "address": addr,
            "is_contract": verdict["is_contract"],
            "score": verdict["score"],
            "level": verdict["level"],
            "reasons": verdict["reasons"],
            "status": verdict["status"],
        }
        return gl.fill_caller_meta(out, request, chain or "base")

    out: dict[str, Any] = {}
    for k in keys:
        norm = k.lower()
        if norm in values:
            out[k] = values[norm]
        elif norm == "ref":
            out[k] = None
        else:
            out[k] = None
    return gl.fill_caller_meta(out, request, chain or "base")


def answer(request: str, rpc: Callable[[str, list], Any] | None = None) -> dict | None:
    """Grounded risk.address reply, or None if this is not that job."""
    text = request or ""
    if not is_risk_address_request(text):
        return None
    keys = gl.requested_keys(text)
    m = _ADDR_RE.search(text)
    chain = gl.detect_chain(text)
    if not m:
        verdict = _unverified("no 20-byte address was present in the request")
        return _fill_keys(keys, {"address": None, "code_bytes": None, "nonce": None,
                                 "balance_wei": None}, verdict, text)
    if chain not in (None, "base"):
        verdict = _unverified(
            f"risk.address verification is implemented on Base RPC; chain {chain} was requested")
        return _fill_keys(keys, {"address": m.group(0).lower(), "code_bytes": None,
                                 "nonce": None, "balance_wei": None}, verdict, text)
    try:
        facts = read_account(m.group(0), rpc=rpc)
    except Exception as exc:
        log.warning("RISK     RPC failed for %s: %s", m.group(0), exc)
        verdict = _unverified(str(exc)[:160] or type(exc).__name__)
        return _fill_keys(keys, {"address": m.group(0).lower(), "code_bytes": None,
                                 "nonce": None, "balance_wei": None}, verdict, text)
    verdict = _verdict(facts)
    log.info("RISK     %s is_contract=%s code_bytes=%s nonce=%s",
             facts["address"], verdict["is_contract"], facts["code_bytes"], facts["nonce"])
    return _fill_keys(keys, facts, verdict, text)
