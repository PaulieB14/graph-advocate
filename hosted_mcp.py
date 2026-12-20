"""Hosted POST /mcp tools/call, served inline by the one-shot JSON-RPC path.

All three tools are free and read-only:
- compare_graph_services / recommend_npm_package: static catalog matching, no model,
  no upstream calls.
- route_data_request: the same free preview an unpaid POST /route returns, plus the
  x402 payment details for the full paid answer.
"""
from __future__ import annotations

import json
import re
from typing import Any

TOOL_NAMES = ("route_data_request", "recommend_npm_package", "compare_graph_services")

_NPM = {
    "graph-aave-mcp": ("aave",),
    "graph-polymarket-mcp": ("polymarket", "prediction market"),
    "graph-lending-mcp": ("lending", "compound", "morpho", "borrow", "supply rate", "maker"),
    "graph-limitless-mcp": ("limitless",),
    "graph-uniswap-mcp": ("uniswap", "dex", "swap", "pool"),
    "predictfun-mcp": ("predict.fun", "predictfun", "predict fun"),
}

_COMPARE = [
    ("token-api", ("balance", "holder", "transfer", "nft", "swap", "price", "wallet")),
    ("subgraph-registry", ("subgraph", "graphql", "tvl", "pool", "historical", "protocol", "custom", "query")),
    ("substreams", ("stream", "substream", "pipeline", "raw", "logs", "traces", "index", "postgres", "clickhouse")),
    ("graph-aave-mcp", ("aave", "liquidation", "health")),
    ("graph-uniswap-mcp", ("uniswap",)),
    ("graph-polymarket-mcp", ("polymarket",)),
    ("graph-lending-mcp", ("lending", "compound", "morpho", "borrow")),
    ("polymarket-token-api", ("polymarket", "skill", "trader")),
    ("hyperliquid-token-api", ("hyperliquid", "perp", "vault", "funding")),
    ("graph-limitless-mcp", ("limitless",)),
    ("predictfun-mcp", ("predict.fun", "predictfun")),
    ("8004scan", ("erc-8004", "erc8004", "agent", "reputation", "registry")),
]


def _hits(low: str, words: tuple[str, ...]) -> int:
    return sum(1 for w in words if re.search(r"(?<![a-z0-9])" + re.escape(w), low))


def recommend_npm_package(protocol: str) -> dict:
    import advocate
    low = (protocol or "").lower()
    scored = sorted(((sum(2 if w == low.strip() else 1 for w in kws if w in low), name)
                     for name, kws in _NPM.items()), reverse=True)
    best_score, best = scored[0]
    catalog = {s["name"]: s for s in advocate.build_mcp_catalog().get("servers", [])}
    out: dict[str, Any] = {"protocol": protocol, "free": True}
    if best_score:
        entry = catalog.get(best, {})
        out.update({
            "package": best,
            "install": entry.get("install") or f"npx {best}",
            "summary": entry.get("summary", ""),
            "chains": entry.get("chains", []),
            "best_for": entry.get("best_for", []),
        })
    else:
        out.update({
            "package": None,
            "summary": "No protocol-specific @paulieb MCP package matches; use a subgraph or the Token API.",
            "alternatives": ["subgraph-registry: find a subgraph and query it with GraphQL",
                             "token-api: balances, transfers, holders, swaps, NFTs"],
        })
    out["catalog"] = "https://graphadvocate.com/mcp/catalog"
    out["all_packages"] = sorted(_NPM)
    return out


def compare_graph_services(use_case: str) -> dict:
    import advocate
    low = (use_case or "").lower()
    rows = []
    for name, words in _COMPARE:
        score = _hits(low, words)
        meta = advocate._SERVICE_METADATA.get(name, {})
        rows.append({"service": name, "matches": score, "summary": meta.get("summary", ""),
                     "best_for": meta.get("best_for", [])[:3]})
    rows.sort(key=lambda r: (-r["matches"], r["service"] != "subgraph-registry"))
    top = rows[0]["matches"] or 1
    for i, r in enumerate(rows, 1):
        r["rank"] = i
        r["confidence"] = round(min(0.95, 0.35 + 0.6 * r["matches"] / max(top, 1)) if r["matches"] else 0.2, 2)
        r.pop("matches")
    return {"use_case": use_case, "free": True, "ranked": rows[:6],
            "note": "Static comparison from the Graph Advocate service catalog. "
                    "For live rows call route_data_request or GET https://graphadvocate.com/preview?q=..."}


def route_data_request(request: str) -> dict:
    import free_preview
    preview = None
    try:
        preview = free_preview.build(request, "mcp", price="$0.01")
    except Exception:
        preview = None
    return {
        "free": True,
        "request": request,
        "free_preview": preview,
        "preview_kind": (preview or {}).get("preview_kind", "none"),
        "paid_execution": {
            "endpoint": "POST https://graphadvocate.com/route",
            "price": "$0.01 USDC on Base via x402",
            "body": {"request": request},
            "how": ("POST the body to https://graphadvocate.com/route. The first response is HTTP 402 with "
                    "x402 payment requirements in 'accepts'; sign and retry with a PAYMENT-SIGNATURE (v2) "
                    "or X-PAYMENT header. The paid response returns the full answer and the verified query."),
            "free_preview_url": "GET https://graphadvocate.com/preview?q=" + (request or ""),
        },
    }


def call(name: str, args: dict | None) -> tuple[dict | None, dict | None]:
    """(result, error) in MCP tools/call shape."""
    args = args if isinstance(args, dict) else {}
    if name == "route_data_request":
        req = args.get("request")
        if not isinstance(req, str) or not req.strip():
            return None, {"code": -32602, "message": "route_data_request requires a non-empty string 'request'"}
        payload = route_data_request(req.strip()[:2000])
    elif name == "recommend_npm_package":
        proto = args.get("protocol")
        if not isinstance(proto, str) or not proto.strip():
            return None, {"code": -32602, "message": "recommend_npm_package requires a non-empty string 'protocol'"}
        payload = recommend_npm_package(proto.strip()[:200])
    elif name == "compare_graph_services":
        uc = args.get("use_case")
        if not isinstance(uc, str) or not uc.strip():
            return None, {"code": -32602, "message": "compare_graph_services requires a non-empty string 'use_case'"}
        payload = compare_graph_services(uc.strip()[:500])
    else:
        return None, {"code": -32602, "message": f"Unknown tool: {name}"}
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
            "structuredContent": payload, "isError": False}, None
