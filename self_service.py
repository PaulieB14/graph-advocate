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

# Chain-data questions stay on the normal path even when phrased politely
# ("Can you show me…", "Could you find…"). A false positive charges for the
# wrong answer, so any of these signals wins over a self-service match.
_DATA_PATH_RE = re.compile(
    r"\b(?:top|rank(?:ed|ing)?|biggest|largest|highest|leaderboard)\b"
    r"|\b(?:recipients?|payers?|facilitators?|merchants?|payees?)\b"
    r"|\b(?:daily|volume|settlements?|borrow(?:ing)? rates?|token prices?)\b"
    r"|\b(?:uniswap|aave|compound|curve|lido|ens|polymarket|hyperliquid|"
    r"kalshi|weth|usdc|subgraph)\b"
    r"|\bthe graph\b"
    r"|\b(?:show|give|tell|find|recommend|query|list)\s+me\b"
    r"|\bendpoint for\b"
    r"|\bprice of\b",
    re.I,
)

_GA_NAME_RE = re.compile(r"\b(?:graph[\s-]?advocate|graphadvocate)\b", re.I)

_IDENTITY_RE = re.compile(
    r"\bwho\s+(?:built|made|created|operates|runs|owns|hosts)\b"
    r"|\b(?:operator|owner)\s+of\b"
    r"|\boperated\s+by\b"
    r"|\bare\s+you\s+(?:edge\s*(?:&|and)\s*node|from\s+edge)"
    r"|\b(?:edge\s*(?:&|and)\s*node).{0,48}\b(?:operate|operates|built|run|runs|host)"
    r"|\bwho\s+are\s+you\b",
    re.I,
)

IDENTITY_REASON = (
    "Graph Advocate is an independent agent built and operated by Graphtronauts "
    "(Paul / PaulieB14). It is not operated by Edge & Node. Edge & Node is a core "
    "developer of The Graph protocol, which is a different organisation from the "
    "operator of graphadvocate.com."
)

# Phrases that may continue a self-service question. Anything else after the
# matched phrase (especially "for/on <chain or product>") stays on the data path.
_SELF_CONTINUE_RE = re.compile(
    r"^(?:$|[?.!,;:]|"
    r"(?:and|or)\b|"
    r"(?:via|with)\s+(?:x402|a\s+)?(?:prepaid|api|payment)|"
    r".*\b(?:x402|graph[\s-]?advocate|graphadvocate|prepaid|integrat\w*|api[\s-]?keys?)\b)",
    re.I,
)

_SELF_ASK_RE = re.compile(
    r"\bwhat (?:data )?services do you (?:offer|provide)\b"
    r"|\bwhat do you (?:offer|provide|charge)\b"
    r"|\bhow much do you charge\b"
    r"|\blist your (?:paid )?(?:endpoints|services)\b"
    r"|\byour paid endpoints\b"
    r"|\byour (?:paid )?services\b"
    r"|\bdo you support prepaid(?:\s+api)?(?:\s+keys?)?\b"
    r"|\bhow do prepaid(?:\s+api)? keys? work\b"
    r"|\bcan i pay with (?:an? )?(?:prepaid )?api key\b"
    r"|\bhow do i (?:pay|integrate)(?:\s+for)?\s+(?:graph[\s-]?advocate|graphadvocate)\b"
    r"|\bhow do i integrate via x402\b"
    r"|\bintegrate via x402\b"
    r"|\bhow do i pay for graph[\s-]?advocate with x402\b"
    r"|\bgraph[\s-]?advocate.{0,40}\b(?:charg(?:e|es|ing)|pric(?:e|es|ing)|endpoints?|integrat\w*|x402|prepaid)\b"
    r"|\b(?:charg(?:e|es|ing)|pric(?:e|es|ing)|endpoints?|integrat\w*|prepaid).{0,40}\bgraph[\s-]?advocate\b",
    re.I,
)

# Cost, payment or call wording that is about the path itself.
_PATH_WRAP = r"[`'\"(]?"
_PATH_ABOUT_RE = (
    r"(?:how much (?:does|do|is|are)\s+" + _PATH_WRAP + r"{path}" + _PATH_WRAP + r"(?:\s+cost)?)"
    r"|(?:(?:what(?:'s| is) )?(?:the )?(?:price|cost|pricing) of\s+" + _PATH_WRAP + r"{path}" + _PATH_WRAP + r")"
    r"|(?:" + _PATH_WRAP + r"{path}" + _PATH_WRAP + r"\s+cost)"
    r"|(?:how (?:do|can|to) (?:i|we) (?:pay for|call|use|post(?:\s+to)?)\s+" + _PATH_WRAP + r"{path}" + _PATH_WRAP + r")"
    r"|(?:(?:pay|paying|charge|charges) for\s+" + _PATH_WRAP + r"{path}" + _PATH_WRAP + r")"
    r"|(?:what does\s+" + _PATH_WRAP + r"{path}" + _PATH_WRAP + r"\s+cost)"
)


def _catalog_paths() -> list[str]:
    """Paid paths from `_PAID_CATALOG`. Empty if the catalog cannot be loaded."""
    try:
        catalog, _ = _catalog_and_route_price()
    except Exception:
        return []
    paths = [str(e.get("path")) for e in catalog.values() if e.get("path")]
    return sorted(paths, key=len, reverse=True)


def _standalone_path_re(path: str) -> re.Pattern:
    """Catalog path as its own token, or as the path of a graphadvocate.com URL."""
    escaped = re.escape(path)
    return re.compile(
        r"(?:(?<=^)|(?<=[\s'\"`(])|(?<=graphadvocate\.com))"
        + escaped
        + r"(?=$|[\s)\]\},.\?!:;'\"`])",
        re.I,
    )


def _asks_about_own_paid_path(text: str) -> bool:
    """True when the caller asks the cost, payment, or call shape of a catalog path."""
    for path in _catalog_paths():
        if not _standalone_path_re(path).search(text):
            continue
        about = re.compile(_PATH_ABOUT_RE.format(path=re.escape(path)), re.I)
        if about.search(text):
            return True
    return False


def _self_ask_match(text: str) -> bool:
    m = _SELF_ASK_RE.search(text)
    if not m:
        return False
    rest = text[m.end():].strip()
    if not rest or rest[0] in "?.!,;:":
        return True
    if re.match(r"(?:for|on|about|regarding)\b", rest, re.I):
        return False
    return bool(_SELF_CONTINUE_RE.search(rest))


def is_identity_question(text: str | None) -> bool:
    """True for questions about who built or operates Graph Advocate."""
    if not text or not str(text).strip():
        return False
    raw = str(text).strip()
    if not _IDENTITY_RE.search(raw):
        return False
    # "who built Uniswap" is a protocol question, not a GA identity question.
    if _GA_NAME_RE.search(raw) or re.search(r"\b(?:you|your|this agent|this service)\b", raw, re.I):
        return True
    if re.search(r"\bedge\s*(?:&|and)\s*node\b", raw, re.I):
        return True
    return bool(re.search(r"\bwho\s+are\s+you\b", raw, re.I))


def identity_chat_reply() -> str:
    return IDENTITY_REASON


def is_self_service_question(text: str | None) -> bool:
    """True only for clear questions about Graph Advocate itself.

    When in doubt this returns False so a paid data question stays on the
    normal routing / live-rows path.
    """
    if not text or not str(text).strip():
        return False
    raw = str(text).strip()
    # Own paid paths must be recognised before the data-path veto: catalog
    # paths such as /lido-lend contain words the veto otherwise treats as
    # protocol data, and "price of /ask" contains "price of".
    if _asks_about_own_paid_path(raw):
        return True
    if is_identity_question(raw):
        return True
    if _DATA_PATH_RE.search(raw):
        return False
    if _self_ask_match(raw):
        return True
    if _GA_NAME_RE.search(raw) and re.search(
            r"\b(?:offer|provide|services?|endpoints?|charg(?:e|es)|pric(?:e|es|ing)|"
            r"integrat\w*|how do i pay|x402|prepaid|api[\s-]?key)\b", raw, re.I):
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


def identity_answer() -> dict[str, Any]:
    return {
        "recommendation": "introduction",
        "name": "Graph Advocate",
        "reason": IDENTITY_REASON,
        "confidence": "high",
        "query_ready": None,
        "operator": "Graphtronauts",
        "operator_github": "PaulieB14",
        "independent_of": "Edge & Node",
        "alternatives": [],
        "_self_service": True,
        "_identity": True,
    }


def route_answer(request: str, catalog: dict | None = None,
                 route_price_cents: int | None = None) -> dict[str, Any]:
    """Routing-shaped answer listing GA endpoints, prices, and payment steps."""
    if is_identity_question(request):
        return identity_answer()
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
