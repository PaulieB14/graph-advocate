"""Deterministic answers for questions about Graph Advocate itself.

A paying caller asked "What data services do you offer and how do I integrate
via x402?" and the live-rows fast path treated the word "services" as an x402
recipient ranking. These helpers recognise questions about GA's own paid
endpoints, prices, and payment/integration, then build the answer from
`_PAID_CATALOG` (the same source as openapi.json and the 402 catalog) so the
list cannot drift from what the server actually charges.

Genuine x402 data questions ("top x402 recipients", "top x402 services by
payments on Base") stay on the ranking path.
"""
from __future__ import annotations

import re
from typing import Any

# Ranking / analytics questions about the x402 network. These must keep
# returning recipient (or daily) rows even when they contain "services".
_DATA_RANKING_RE = re.compile(
    r"\b(top|rank(?:ed|ing)?|biggest|largest|highest|leaderboard)\b"
    r"|\bby (?:payments?|volume|settlements?|usdc)\b"
    r"|\b(?:recipients?|payers?|facilitators?|merchants?|payees?)\b"
    r"|\b(?:settlement|payment)s? (?:volume|count|on base)\b"
    r"|\bx402 services by\b",
    re.I,
)

_SELF_REF_RE = re.compile(
    r"\b(?:you|your|yours|graph[\s-]?advocate|graphadvocate)\b",
    re.I,
)

_SELF_INTENT_RE = re.compile(
    r"\b(?:services?|endpoints?|offer(?:s|ed|ing)?|pricing|prices?|costs?|"
    r"charg(?:e|es|ing)|integrat\w*|prepaid|api[\s-]?keys?|"
    r"how (?:do|can|to) (?:i|we|you) (?:pay|call|use|integrate)|"
    r"x402)\b",
    re.I,
)

_INTEGRATE_RE = re.compile(
    r"\b(?:integrat\w*|how (?:do|can|to) (?:i|we) (?:pay|call|use)|"
    r"prepaid api|api[\s-]?key)\b",
    re.I,
)

_PRICE_RE = re.compile(
    r"\b(?:pric(?:e|es|ing)|costs?|how much (?:do|does|is)|what do you charge)\b",
    re.I,
)


def is_self_service_question(text: str | None) -> bool:
    """True when the caller is asking about Graph Advocate itself, not chain data."""
    if not text or not str(text).strip():
        return False
    low = str(text).strip().lower()
    ranking = bool(_DATA_RANKING_RE.search(low))
    self_ref = bool(_SELF_REF_RE.search(low))
    intent = bool(_SELF_INTENT_RE.search(low))
    integrate = bool(_INTEGRATE_RE.search(low))
    pricing = bool(_PRICE_RE.search(low))

    # "top x402 services by payments on Base" / "top x402 recipients"
    if ranking and not self_ref:
        return False
    if self_ref and intent:
        return True
    if integrate and ("x402" in low or "graph" in low or self_ref):
        return True
    if pricing and (self_ref or "/route" in low or "/ask" in low or "graph advocate" in low):
        return True
    return False


def _catalog_and_route_price() -> tuple[dict, int]:
    import a2a_server as srv
    return srv._PAID_CATALOG, int(srv.X402_PRICE_CENTS)


_PAID_NOTES_FALLBACK = {
    "route": "Route a plain-English data question and return the matching source plus a ready query",
    "tip": "Optional tip of any amount",
}


def paid_endpoints(catalog: dict | None = None, route_price_cents: int | None = None) -> list[dict[str, str]]:
    """Paid paths and prices from the live catalog. Never invents an endpoint."""
    if catalog is None or route_price_cents is None:
        catalog, route_price_cents = _catalog_and_route_price()
    rows: list[dict[str, str]] = []
    for key in sorted(catalog):
        entry = catalog[key] or {}
        path = entry.get("path")
        if not path:
            continue
        price = entry.get("price") or ""
        if key == "route" or path == "/route":
            price = f"${route_price_cents / 100:.2f}"
        elif key == "tip" or path == "/tip":
            price = price or "any"
        elif not price:
            continue
        note = entry.get("desc") or _PAID_NOTES_FALLBACK.get(key) or ""
        rows.append({
            "path": path,
            "method": "POST",
            "price": price,
            "description": note,
        })
    return rows


def route_answer(request: str, catalog: dict | None = None,
                 route_price_cents: int | None = None) -> dict[str, Any]:
    """Routing-shaped answer listing GA endpoints, prices, and payment steps."""
    endpoints = paid_endpoints(catalog, route_price_cents)
    if route_price_cents is None:
        _, route_price_cents = _catalog_and_route_price()
    route_price = f"${route_price_cents / 100:.2f}"

    lines = [
        "Graph Advocate paid data endpoints (prices from the live catalog):",
    ]
    for ep in endpoints:
        desc = (ep["description"] or "").strip()
        if len(desc) > 140:
            desc = desc[:137] + "..."
        bit = f"- POST {ep['path']}  {ep['price']}"
        if desc:
            bit += f" — {desc}"
        lines.append(bit)

    integrate = (
        "How to integrate via x402:\n"
        "1. POST the JSON body to the endpoint with no payment header. The server "
        "returns HTTP 402 with `accepts` (scheme exact, network eip155:8453, USDC "
        "on Base) and a `payment-required` header.\n"
        "2. Sign that challenge with any x402 client (for example @x402/fetch or "
        "the Python x402 package) using a Base wallet that holds USDC. Payment is "
        "a signed authorization; the client retries the same POST with "
        "`PAYMENT-SIGNATURE` (v2) or `X-PAYMENT` (v1).\n"
        "3. A 2xx response is the paid answer. Discovery: "
        "https://graphadvocate.com/.well-known/x402 and "
        "https://graphadvocate.com/openapi.json. Docs: "
        "https://graphadvocate.com/llms.txt.\n"
        "Prepaid API key (live): buy a credit pack at "
        "https://graphadvocate.com or POST https://graphadvocate.com/billing/checkout. "
        "Send the `ga_live_...` key as `X-API-Key` or `Authorization: Bearer`. "
        "Balance: GET https://graphadvocate.com/keys/balance."
    )
    reason = "\n".join(lines) + "\n\n" + integrate

    curl = (
        f"# 1) unpaid POST returns the 402 challenge (free preview included)\n"
        f"curl -i -X POST https://graphadvocate.com/route "
        f"-H 'content-type: application/json' "
        f"-d '{{\"request\": \"top Uniswap V3 pools on Ethereum by volume\"}}'\n"
        f"# 2) pay {route_price} USDC on Base with any x402 client, or:\n"
        f"curl -X POST https://graphadvocate.com/route "
        f"-H 'content-type: application/json' "
        f"-H 'Authorization: Bearer ga_live_YOUR_KEY' "
        f"-d '{{\"request\": \"top Uniswap V3 pools on Ethereum by volume\"}}'"
    )

    return {
        "recommendation": "introduction",
        "name": "Graph Advocate",
        "reason": reason,
        "confidence": "high",
        "query_ready": None,
        "curl_example": curl,
        "get_started": (
            "Pay per call with x402 USDC on Base, or use a prepaid ga_live_ API key. "
            "See https://graphadvocate.com/llms.txt."
        ),
        "services": [f"POST {ep['path']} ({ep['price']})" for ep in endpoints],
        "paid_endpoints": endpoints,
        "how_to_integrate": {
            "x402": [
                "POST the endpoint with no payment; read the HTTP 402 `accepts` and `payment-required` header.",
                "Sign the challenge with an x402 client on Base (eip155:8453) using USDC.",
                "Retry the same POST with PAYMENT-SIGNATURE (v2) or X-PAYMENT (v1).",
            ],
            "prepaid_api_key": {
                "header": "Authorization: Bearer ga_live_... or X-API-Key: ga_live_...",
                "checkout": "POST https://graphadvocate.com/billing/checkout",
                "balance": "GET https://graphadvocate.com/keys/balance",
            },
            "discovery": {
                "x402": "https://graphadvocate.com/.well-known/x402",
                "openapi": "https://graphadvocate.com/openapi.json",
                "docs": "https://graphadvocate.com/llms.txt",
            },
        },
        "alternatives": [],
        "example_requests": [
            "Best subgraph for Uniswap V3 on Arbitrum?",
            "Top x402 recipients on Base",
            "How many settlement rows are in the warehouse and what is the date range?",
        ],
        "_self_service": True,
    }


def preview_teaser(request: str, price: str = "$0.01") -> dict[str, Any]:
    """Free 402/preview body for a self-service question: catalog, not live x402 rows."""
    rec = route_answer(request)
    return {
        "free": True,
        "teaser": (
            "This question is about Graph Advocate's own paid endpoints and how to "
            "pay, not an x402 recipient ranking."
        ),
        "full_answer_includes": rec["reason"],
        "paid_endpoints": rec["paid_endpoints"],
        "how_to_integrate": rec["how_to_integrate"],
        "cta": (
            f"Pay {price} USDC on Base for the full answer: re-POST the same body "
            "with an x402 payment header, or send a prepaid ga_live_ API key."
        ),
        "preview_kind": "source_recommendation",
        "live_rows_note": (
            "No live x402 ranking rows for this question: it asks what Graph "
            "Advocate offers and how to integrate, not for top recipients."
        ),
    }
