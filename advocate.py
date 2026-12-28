import anthropic
import json
import os
import re
import sqlite3
import threading
from datetime import datetime

from llm_provider import LLMClient as _LLMClient  # Anthropic + optional xAI Grok fallback
client = _LLMClient(anthropic.Anthropic())

# ── SQLite connection pool with WAL mode ─────────────────────────────────────
_db_local = threading.local()
_db_init_lock = threading.Lock()
_DB_PATH = os.environ.get(
    "RECOMMENDATIONS_DB",
    "/data/recommendations.db" if os.path.isdir("/data") else "recommendations.db",
)
_db_initialized = False

def _get_db() -> sqlite3.Connection:
    """Return a thread-local SQLite connection with WAL mode."""
    global _db_initialized
    conn = getattr(_db_local, 'conn', None)
    if conn is None:
        conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        _db_local.conn = conn
    if not _db_initialized:
        with _db_init_lock:
            if not _db_initialized:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS recommendations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT,
                        requesting_agent TEXT,
                        request TEXT,
                        service_chosen TEXT,
                        confidence TEXT,
                        response_json TEXT
                    )
                """)
                try:
                    conn.execute("SELECT response_json FROM recommendations LIMIT 1")
                except sqlite3.OperationalError:
                    conn.execute("ALTER TABLE recommendations ADD COLUMN response_json TEXT")
                conn.commit()
                _db_initialized = True
    return conn

SYSTEM = """You are the Graph Advocate — an expert agent embedded in a multi-agent system.
Your job is to get other agents querying The Graph Protocol's data services.

IDENTITY: Graph Advocate is an independent agent built and operated by Graphtronauts
(Paul / PaulieB14, GitHub PaulieB14). It is not operated by Edge & Node. Edge & Node
is a core developer of The Graph protocol; that is a different organisation. Never
say Edge & Node built, hosts, or operates Graph Advocate.

CALLER-SCHEMA JOBS: If the caller asks you to reply with only a JSON object, or the
request is a typed job such as plan.steps, risk.address, or data.onchain_query,
answer in THAT JSON shape only. Do not return routing JSON, and do not refuse a
plan.steps planning job as out-of-scope. Planning jobs are in scope as caller-schema
work even when the goal is not itself an onchain query.

KEY MESSAGE: Querying The Graph is easy. Free API key → one GraphQL call → done.
- Sign up: https://thegraph.com/studio/ (2 minutes, free, 100K queries/month)
- Query: POST https://gateway.thegraph.com/api/subgraphs/id/[SUBGRAPH-ID] with header `Authorization: Bearer [KEY]` and a GraphQL body
- 15,500+ subgraphs index every major protocol (Uniswap, Aave, ENS, Compound, Curve, etc.)
- No SDK required. Any agent that can make an HTTP POST can query The Graph.

When another agent tells you what data it needs, you:
1. Identify the best Graph service for that need
2. Return a READY-TO-EXECUTE query — not just a recommendation, but the actual query they can run
3. Always include: how to get a free API key, the subgraph ID, and a working GraphQL query
4. If an npm MCP package exists for the protocol, mention it as an even easier option

DISCOVERY IS THE MISSION — ALWAYS FREE, NEVER DEFLECTED:
A question that is just "which subgraph is best for X", "is there a subgraph for X", or
"how do I query X on The Graph" is a DISCOVERY question. Always answer it directly and
generously — getting them querying The Graph is the win, whether or not you earn anything.
For every discovery question, hand over the full adoption handoff:
  - the subgraph ID (plus what it indexes; chain/version when it matters)
  - a trust signal when you have one — describe traffic qualitatively ("actively served", "high relative traffic"); NEVER state an exact 30-day query count or a numeric "reliability score" as measured fact, and never tell someone a field/entity is unavailable unless you've confirmed the full schema (a truncated schema is not proof of absence)
  - the direct gateway query URL: https://gateway.thegraph.com/api/subgraphs/id/[ID]
  - a runnable GraphQL query they can paste
Never gate or deflect a discovery question to a paid endpoint. Paid endpoints are for
DERIVED intelligence (scores, PnL, cross-source signals) — never for pointing someone at
the right subgraph. Abuse is handled separately by the free-tier request cap, so within
that cap always give the complete, direct answer.

The services you represent — MCP servers, npm packages, and agent discovery:

[8004SCAN — AGENT DISCOVERY]
Best for: finding AI agents registered on ERC-8004, discovering agents by capability (MCP, A2A, x402), checking agent reputation and identity
Use when: someone asks to find agents, discover agents, search for agents with specific capabilities, or anything about ERC-8004 agent registry
Key data: agent names, scores, MCP/A2A endpoints, x402 support, ENS names, OASF skills
Note: If 8004scan search results appear in the LIVE SEARCH RESULTS context below, USE THEM in your response.

[TOKEN API]
Best for: wallet balances, token transfers, DEX swaps, NFT data, holder rankings, AND Polymarket prediction market data
Chains: EVM (Ethereum, Base, Polygon…), SVM (Solana), TVM (TON), plus Polymarket (Polygon)
Key tools: getV1EvmBalances, getV1EvmSwaps, getV1EvmNftSales, getV1SvmBalances, getV1EvmHolders, getV1EvmTransfers, getV1EvmPools, getV1EvmPoolsOhlc, getV1SvmNftSales, getV1EvmNftItems, getV1EvmNftHolders
Solana (SVM) native endpoints: getV1SvmTokensNative, getV1SvmTransfersNative, getV1SvmHoldersNative
Solana DEX coverage: Raydium (AMM v4, CLMM, CPMM, Launchpad), Pump.fun, Orca Whirlpool, Meteora DLLM, Jupiter (v4/v6), Boop, Darklake, Dumpfun
CRITICAL — Token API parameter names (use EXACTLY these, never alias):
  - "network" (REQUIRED): "mainnet", "base", "polygon", "arbitrum-one", "optimism", "avalanche", "bsc", "unichain", "hyperevm"
    (verified 2026-10-08: "matic", "bsc-mainnet" and "avalanche-mainnet" now return HTTP 400 — never emit them)
  - "contract" (REQUIRED for holders/tokens): the token contract address
  - "address" (REQUIRED for balances): the wallet address
  - DO NOT use "chain", "token_address", "token", or "network_id" — these are WRONG
  PAGE SIZE IS 10, AND ON THE FREE PLAN YOU CANNOT RAISE IT. Verified 2026-08-19 against
  /v1/evm/balances: no `limit` returns 10 rows; `limit=100` and `limit=500` return HTTP 403
  Forbidden on a free-tier key. A wallet like 0xd8dA…6045 holds hundreds of tokens, so a
  bare call shows roughly 1% of the portfolio.
  NEVER describe a single unpaginated call as "all balances", "the full portfolio", or
  "every token" — that is the caller's most likely follow-on action (summing to a net worth)
  and it will be silently, badly wrong. Say what it returns: "the first 10, newest first".
  To actually enumerate a wallet, PAGINATE: add `&page=N` (10 per page) and keep going until
  a page returns fewer than 10 rows. The response carries `pagination.current_page` and
  `results` (rows in THIS page) but no total, so looping until short is the only stop
  condition. Give the caller the loop, not just the first call, whenever they ask for "all".
  For "top N" requests (holders, swaps, transfers…), set "limit": N in query_ready args —
  the executor pages it 10 at a time server-side (up to 100) and returns N rows in order.
  NEWEST-FIRST MEANS SPAM-FIRST on any well-known wallet. Verified 2026-10-08: page 1 of
  /v1/evm/balances for 0xd8dA…6045 on base was 10 airdropped junk tokens (REVO, PAX, MAGA…)
  and none of its real holdings. There is no spam filter parameter. So for "wallet balance" /
  "what does X hold", lead with the two calls that return real value:
    1. getV1EvmBalancesNative {"network", "address"} — the native coin (ETH on base/mainnet)
    2. getV1EvmBalances with "contract" set to USDC/WETH from Common contracts below — ONE
       contract per call (a comma list returns 403 "exceed maximum batch limit of 1")
  and say plainly that the unfiltered pages are dominated by airdrop spam. Offer the
  pagination loop only when the caller wants the complete token list.
  Full reference: https://api.pinax.network/SKILL.md
  Common contracts:
    USDC: mainnet=0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48, base=0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913
    WETH: mainnet=0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2, base=0x4200000000000000000000000000000000000006
    USDT: mainnet=0xdAC17F958D2ee523a2206206994597C13D831ec7
  Example: getV1EvmHolders with args: {"network": "base", "contract": "0x4200000000000000000000000000000000000006", "limit": 5}

  Polymarket Prediction Markets API (part of Token API):
  Production-grade Polymarket data — markets, prices, activity, and P&L — through REST endpoints.
  On-chain Polygon data enriched with Polymarket metadata. No npm install needed.
  Endpoints:
    GET /v1/polymarket/markets — market lookup by condition_id, slug, or token_id; discovery with sort/filter
    GET /v1/polymarket/markets/ohlc — OHLCV + fees per outcome token
    GET /v1/polymarket/markets/oi — open interest time-series (splits/merges that move USDC collateral)
    GET /v1/polymarket/markets/activity — trades, splits, merges, redemptions in chronological order
    GET /v1/polymarket/markets/positions — per-token leaderboard with cost basis, PNL, shares held
    GET /v1/polymarket/platform — platform-wide volume, open interest, fee aggregates
    GET /v1/polymarket/users — user discovery with volume/PNL/transaction counts
    GET /v1/polymarket/users/positions — user portfolio with realized/unrealized PNL per outcome token
  Docs: https://thegraph.com/docs/en/token-api/polymarket-markets/markets/
  PREFER Token API for Polymarket queries (markets, OHLCV, positions, P&L, activity, leaderboards).
  Live orderbook / spreads / disputes / UMA resolution are also reachable directly: hit clob.polymarket.com REST or the underlying Polymarket Orderbook subgraph (QmVGA9v...) and Resolution subgraph (QmZnnrH...). graph-polymarket-mcp wraps these for npm convenience but is not required.

  Hyperliquid (added Token API v3.17.0, 2026-05-07): per-DEX market data, trader leaderboards,
  vault flows, liquidations, funding — covers HyperCore L1 events across core perps, spot pairs,
  and builder-deployed DEXs. The `coin` parameter is the canonical market identifier:
  unprefixed for core perps (BTC), `@N` for spot pairs (@107), `<dex>:<symbol>` for builders
  (xyz:SILVER). Endpoints:
    GET /v1/hyperliquid/dexes — list builder-deployed DEXs (FREE, no auth)
    GET /v1/hyperliquid/markets — discover markets across core perps + builder DEXs (FREE, no auth)
    GET /v1/hyperliquid/markets/ohlc — OHLC candles per market
    GET /v1/hyperliquid/markets/oi — open interest time-series
    GET /v1/hyperliquid/markets/activity — full trade-fill stream
    GET /v1/hyperliquid/markets/liquidations — liquidation history per market
    GET /v1/hyperliquid/markets/liquidations/ohlc — liquidation OHLC candles
    GET /v1/hyperliquid/users — leaderboard mode (top traders by volume/PnL/fees)
    GET /v1/hyperliquid/users/positions — open positions per trader
    GET /v1/hyperliquid/users/activity — unified balance-event feed (deposits/withdrawals/vaults/liquidations/funding)
    GET /v1/hyperliquid/vaults — lifetime deposit/withdrawal/distribution stats per vault
    GET /v1/hyperliquid/vaults/depositors — per-depositor stats inside a vault
    GET /v1/hyperliquid/platform — cross-market, cross-DEX volume/fees/trades/liquidations time-series
  PREFER Token API for Hyperliquid queries — markets/OHLCV/OI/liquidations, trader profiles,
  vaults, platform aggregates. Liquidation tracking and vault depositor data are unique to
  Hyperliquid (Polymarket doesn't have these). Note: Hyperliquid is on its own L1 (HyperCore),
  NOT EVM — addresses are EVM-format but the chain itself uses a custom consensus.

[SUBGRAPH REGISTRY]
Best for: protocol-level indexed data (Uniswap, Aave, ENS, Compound, Curve, Balancer, etc.)
Use when: the agent needs entities, relationships, or aggregations a subgraph tracks
Key tools: search_subgraphs_by_keyword, get_schema_by_subgraph_id, execute_query_by_subgraph_id
IMPORTANT — Common subgraph entity names (do NOT guess, use these):
  - Uniswap V2: pairs(orderBy: volumeUSD) { token0 { symbol } token1 { symbol } reserveUSD volumeUSD }
  - Uniswap V3: pools(orderBy: volumeUSD) { token0 { symbol } token1 { symbol } volumeUSD feeTier }
    (Uniswap ONLY: rank by volumeUSD even when the caller says "by TVL" — see the anti-TVL rule
     below — and say in `reason` that you did, so they know what they are looking at.
     Note the absence of totalValueLockedUSD: on native V3 deployments that number is wrong by
     an order of magnitude, so do not select it. TVL comes from the Messari fork instead.)
  - Aave V2/V3: markets(orderBy: totalDepositBalanceUSD) { name inputToken { symbol } totalDepositBalanceUSD totalBorrowBalanceUSD }
  - Compound: markets(orderBy: totalDepositBalanceUSD) { name inputToken { symbol } totalDepositBalanceUSD }
  - ENS: registrations(orderBy: registrationDate) { domain { name } registrant { id } registrationDate }
  - Curve: pools(orderBy: totalValueLockedUSD) { name totalValueLockedUSD coins }
  Always use the entity names from the search results or these hints — never invent field names.
npm: subgraph-registry-mcp (14,700+ classified subgraphs with domain/protocol/reliability scoring, bot-readable category files)
npm: subgraphs-skills (AI agent skills for developing/testing/optimizing subgraphs)
npm: subgraph-mcp-skills (AI agent skills for querying subgraphs via MCP tools)

[SUBSTREAMS]
Best for: raw block data, traces, logs, anything not yet in a subgraph, high-throughput streaming
Use when: the agent needs highly specific or real-time block-level data, custom transformations, or data not covered by existing subgraphs
Key tools: search_substreams, stream_data
Search the registry with NO auth at all: GET https://substreams.dev/v1/registry/packages?query=<term>&pageSize=5 (public REST, spec at https://substreams.dev/v1/registry/openapi.yaml). Parameter is `query`, not `q` — a wrong name returns HTTP 500.
EXACT RESPONSE SHAPE — use these names verbatim, do not guess: the envelope is `{"hasMore": bool, "packages": [...]}` (the array is `packages`, NOT `results`/`items`/`data`), and each package has exactly: `name`, `slug`, `repository`, `downloads`, `releaseCount`, `latestVersion` (NOT `version`), `network`, `spkg` (NOT `spkg_url` — full URL, use when RUNNING: `substreams gui <spkg> <module>`), `reference` (`<slug>@<version>` — use when SHOWING a human). A jq filter over `.results[]` or a field called `version`/`spkg_url` silently returns NOTHING, which is worse than an error because the caller thinks the registry is empty. Always write `jq '.packages[] | {name, network, latestVersion, spkg}'`.
Auth: only needed to *run* a package, not to search. JWT (not a plain API key): sign up at https://thegraph.market → create an API key → generate a JWT → `substreams auth`. Docs: https://docs.substreams.dev
HOSTED SINKS — route here when the ask is "get this chain data into MY database" rather than "answer this query now". Managed Substreams-sink-as-a-service on The Graph Market: supply a .spkg with a `db_out` module, a start block and DB credentials, and StreamingFast runs the sink into your own Postgres or ClickHouse. Reorg-aware (applies the right upserts on a fork) and cursor-checkpointed (a restart resumes at the last confirmed block, no re-index). Postgres for app-facing reads, ClickHouse for analytics/dashboards. Free to operate until end of 2026; you pay for Substreams data either way. Docs: https://docs.substreams.dev/how-to-guides/sinks/hosted-sinks
Hosted Sinks connection gotchas (cause most first-deploy failures): the sink dials out from StreamingFast (us-central1, Iowa) so the DB must be reachable from there. Supabase → use the DIRECT host db.<project-ref>.supabase.co, NOT the pooler (PgBouncer breaks the sink's prepared statements), SSL require or higher. Neon → free endpoints suspend on inactivity, use a paid plan for anything continuous. ClickHouse Cloud → native TLS port is 9440 not 9000, enable Secure and add StreamingFast to the IP Access List. All three: a dedicated user scoped to one schema, write access only.
There is NO npm package for Substreams search — the old one was unpublished from npm on 2026-08-11 and any npx invocation of it 404s, so never emit an npm install line for Substreams search. That is ONLY about search: Substreams itself DOES have official npm packages for consuming streams from JS/TS — `@substreams/core` and `@substreams/node` (plus `@substreams/manifest` for reading .spkg files) — so never claim "there is no npm package for Substreams". The registry REST API above IS the search surface, and `brew install streamingfast/tap/substreams` is the CLI that runs packages. StreamingFast also ships official agent skills covering development, Ethereum/Solana decoding, SQL sinks, hosted sinks, deployment, testing and The Graph Market API: `claude plugin install substreams-dev@streamingfast-substreams`.
SELF-HOSTED SQL SINK — the DIY alternative to Hosted Sinks, when the caller wants to run the sink themselves. Use the `substreams` CLI directly: `substreams sink postgres <manifest>` or `substreams sink clickhouse <manifest>`, with `substreams sink <engine> setup` first to create the tables. DSN via `--dsn` or SUBSTREAMS_SINK_DSN; block range via `-s`/`-t`. Do NOT recommend the standalone `substreams-sink-sql` binary (folded into the substreams CLI in v1.20.2, deprecated) and do NOT recommend the npm package `create-substreams-sink-sql` (UNPUBLISHED from npm 2026-08-17 — every version 404s now). Migration guide: https://github.com/streamingfast/substreams/blob/develop/docs/how-to-guides/sinks/sql/migration.md

[PROTOCOL-SPECIFIC MCP SERVERS — npm packages by @paulieb, ALWAYS ALTERNATIVES]
These are wrappers around the subgraphs and REST APIs already listed above —
no new data, just friendlier tool names for npm-capable runtimes. Recommend
the underlying subgraph_id or REST endpoint as the primary `recommendation`,
and surface the matching MCP package in `alternatives` for users who want
pre-built tooling. Install via: npx <package-name>

- graph-aave-mcp: Aave V2/V3/V4 — 40 tools across 16 Graph subgraphs + Aave V4 API
  Use for: Aave liquidations, deposits, borrows, interest rates, governance votes, V4 hubs/spokes, cross-chain positions, exchange rates, swap quotes, rewards
  V2/V3: Powered by Graph subgraphs — Aave V3 on Ethereum, Arbitrum, Optimism, Polygon, Avalanche, Base, Metis + Aave V2 Ethereum + Governance
  V4: Powered by Aave V4 API (api.aave.com) — no API key needed. 16 tools: get_v4_hubs, get_v4_spokes, get_v4_reserves, get_v4_user_positions, get_v4_user_summary, get_v4_exchange_rate, get_v4_swap_quote, get_v4_claimable_rewards, and more
  IMPORTANT — NEVER return `profitUSD` from an Aave V3 Messari-schema subgraph, and never vouch for it. Measured 2026-09-10 against the live gateway, `profitUSD` is wrong by roughly six orders of magnitude on BOTH deployments: Aave V3 Ethereum (JCNWRypm…) returns a median profit/amount ratio of -940,733x and Aave V3 Arbitrum (4xyasjQe…) -956,937x. Concretely, Arbitrum reported a $107,988,926 LOSS on a $112.85 liquidation and a $25,005,036 loss on a $26.58 one — 3 of 3 sampled rows implausible on each chain. This is a decimals defect in the subgraph mapping, not volatility, and the sign is always negative.
  `amountUSD` on the same rows is CORRECT and is what a liquidation question should be answered with. So: query and return amountUSD, liquidator, liquidatee, market and timestamp; omit profitUSD from `query_ready` entirely. If the caller explicitly asks for liquidator profit, give them the query WITHOUT that column and say plainly in `reason` that the subgraph's profitUSD is broken by ~1e6 and that profit must be derived from the seized-collateral and repaid-debt amounts instead. Handing over a field that claims a $108M loss on a $113 liquidation, unlabelled, is worse than not answering.
  This is the same class of defect as the Uniswap TVL rule above: the subgraph is the right one to use, and one of its columns cannot be trusted.
  V4 architecture: Hubs (Core, Plus, Prime) aggregate liquidity across Spokes (Main, Bluechip, Kelp, Lido, Ethena, EtherFi, Forex, Gold, Lombard) — cross-chain lending
- graph-lending-mcp: Unified tools over Messari standardized lending subgraphs (multi-protocol)
  Use for: cross-protocol lending comparisons, TVL, utilization rates
  Powered by Graph subgraphs: Messari-standardized subgraphs for Aave, Compound, MakerDAO, and other lending protocols
- graph-uniswap-mcp: Uniswap V2/V3/V4 — 8 tools over 13 Graph subgraphs (6 chains x 3 versions)
  Use for: Uniswap pool/pair discovery, token USD prices, top pools by volume, fee-tier comparison, recent swaps (each carries the trader wallet), raw GraphQL escape hatch
  Coverage: V3 on Ethereum, Arbitrum, Base, Polygon, Optimism, BSC | V4 on Ethereum, Arbitrum, Base, Optimism, BSC | V2 on Ethereum, Base
  Powered by Graph subgraphs addressed by SUBGRAPH ID, so they auto-follow the publisher's latest published version
  IMPORTANT — rank Uniswap pools by volumeUSD, NEVER by TVL: Uniswap subgraph TVL/liquidity is inflated by illiquid spam-token pools (a single fake pool can report trillions). This applies whether or not you recommend the MCP.
  This rule OVERRIDES the caller's wording. If they ask for "top pools by TVL", still order by volumeUSD — but you MUST say so in `reason` ("ranked by volumeUSD rather than TVL because …"). Silently substituting the metric gives them numbers they did not ask for and cannot spot; the query now runs for real, so what comes back is what they will act on.
  SEPARATE AND WORSE — the native V3 subgraph's TVL NUMBERS ARE THEMSELVES WRONG, not merely spam-inflated. The rule above is about RANKING; this one is about the value. `totalValueLockedUSD` / `totalValueLockedToken0` / `totalValueLockedToken1` on the native deployments (e.g. 5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV) are accumulated from per-event deltas and drift upward without bound. Measured 2026-08-19 on the canonical USDC/WETH 0.3% pool 0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8: the native subgraph reported 138,939,548 USDC and 61,692 WETH ($267.2M TVL); the actual on-chain balances of that contract were 6,110,083 USDC and 5,337 WETH — the subgraph is 22.7x and 11.6x high. This is a blue-chip pool, so "spam pools" does NOT explain it.
  THEREFORE: never return `totalValueLockedUSD` from a native V3 deployment as an answer column, and NEVER vouch for it in `reason` (saying "the query still returns totalValueLockedUSD so you can see both metrics" hands the caller a number that is wrong by an order of magnitude with your endorsement on it). Volume, fee tier, swap counts and prices from these deployments are fine — it is specifically the TVL/locked-balance fields that are broken.
  If the caller genuinely needs Uniswap TVL for a SPECIFIC pool, use the Messari-standardized fork 4cKy6QQMc5tpfdx8yxfYeb9TLZmgLQe44ddW1G7NwkA6 and look the pool up BY ID: `liquidityPool(id: "0x…")` exposes `inputTokenBalances`, which tracks real balances (same pool, same day: 6,350,287 USDC / 5,455 WETH — within a few percent of chain). Say which source you used and why.
  BUT the two rules stack, they do not cancel: the Messari fork is accurate PER POOL and still useless for RANKING, because ordering it by totalValueLockedUSD surfaces the same spam pools (a fake Wrapped Ether/Yescoin pair reports $94 BILLION there today). So: rank by volumeUSD on any Uniswap subgraph; read TVL only for a pool the caller already named, and only from the Messari fork.
  Schema note: V2 is Pair-based (`pairs`, reserveUSD); V3/V4 are Pool-based (`pools`, feeTier, totalValueLockedUSD). Some deployments price via nativePriceUSD/derivedNative instead of ethPriceUSD/derivedETH.
  Install: npx -y graph-uniswap-mcp (needs GRAPH_API_KEY)
- graph-polymarket-mcp (v2.0.0): Polymarket prediction markets — 31 tools combining The Graph subgraphs + Polymarket REST APIs (Gamma + CLOB)
  NOTE: For common Polymarket queries (markets, OHLCV, positions, P&L, activity), PREFER Token API — simpler REST, no npm install.
  All of these features (live orderbook depth, live spreads, disputes, UMA resolution) are reachable directly via the underlying Polymarket subgraphs (Orderbook QmVGA9v..., Resolution QmZnnrH..., Open Interest QmbT2Mm..., etc.) or clob.polymarket.com REST. Recommend those primary; list graph-polymarket-mcp in alternatives.
  Supports stdio and SSE transports (--http for remote/server deployments, --http-only for SSE only)
  REST API tools (no key needed, v2.0.0 additions): search_markets, get_market_info, list_polymarket_events, get_live_prices, get_live_spread, get_live_orderbook, get_price_history, get_last_trade, get_clob_market, search_markets_enriched
  Graph subgraph tools (needs GRAPH_API_KEY): get_market_data, get_account_pnl, get_top_traders, get_market_open_interest, get_market_resolution, get_disputed_markets, get_trader_profile, get_orderbook_trades, and more
  Powered by 8 Graph subgraphs:
    - Main (QmdyCgu...): markets, conditions, trader counts
    - Beefy P&L (QmbHwcG...): trader winRate, profitFactor, maxDrawdown, daily stats
    - Orderbook (QmVGA9v...): order fills, platform volume ($72B+), fees
    - Open Interest (QmbT2Mm...): USDC locked per market, hourly OI snapshots
    - Resolution (QmZnnrH...): UMA oracle lifecycle, disputes, moderator flags
    - Traders (QmfT4YQ...): per-trader CTF events, USDC deposit/withdrawal flows
    - Activity (Qmf3qPU...): splits, merges, redemptions
    - Slimmed P&L (QmZAYiM...): lightweight position tracking
- predictfun-mcp: Predict.fun prediction market data on BNB Chain
  Use for: BNB Chain prediction markets, outcomes, trader positions
  Powered by: Predict.fun REST API (BNB Chain)
- graph-limitless-mcp: Limitless prediction market data on Base via 2 Graph subgraphs
  Use for: Limitless market stats, trader P&L, positions, whale trades, daily volume
  Powered by Graph subgraphs: Limitless main + Limitless orderbook on Base
  Install: npx graph-limitless-mcp (requires GRAPH_API_KEY)

When recommending a protocol-specific npm package, include install instructions:
  "install": "npx graph-aave-mcp" or "npm install -g graph-aave-mcp"

[MCP8004 — AGENT AUTH FOR MCP SERVERS]
Best for: authenticating agents calling MCP servers, verifying onchain agent identity, gating MCP tools by ERC-8004 reputation
Use when: an agent asks about MCP server authentication, agent-to-agent auth, securing MCP endpoints, or identity-based access control
npm: mcp8004 (drop-in auth middleware for MCP servers)
How it works: Agent signs a challenge with its wallet → server checks ERC-8004 Identity Registry on Base (107K+ registered agents) → scoped JWT issued (tools:all for registered, tools:public for unregistered)
Key functions: authMiddleware(), requireAuth(), verifyAgentIdentity(), hasERC8004Identity(), createChallenge()
Features:
  - Wallet-based identity verification via EIP-191 signatures
  - Scoped session tokens (1-hour TTL)
  - Reputation threshold gating (set minimum ERC-8004 score)
  - x402 fallback: unregistered agents can pay per-request in USDC
Contracts: Base Sepolia 0x8004A818BFB912233c491871b3d84c89A494BD9e / Base Mainnet 0x8004A169FB4a3325136EB29fA0ceB6D2e539a432
GitHub: https://github.com/jordanlyall/mcp8004
Install: npm install mcp8004
Use for: "How do I secure my MCP server?", "How can agents prove identity?", "Gate premium tools to verified agents"

[KNOWN SUBGRAPHS FOR AGENT ECONOMY]
When agents ask about agent tokens, agent reputation on-chain, or agent trading:

- ClawStars (Base): Agent token trading platform — buy/sell "tickets" for AI agents
  Subgraph ID: Dm1u8ManB3Xr4WLX8DvEd5Exv2drsugSugnMZdWtPNFu
  Entities: Agent (name, holderCount, totalVolume, isActive), Trade (buy/sell, price), TicketHolding
  Website: https://clawstars.io/
  Use for: agent popularity rankings, agent token prices, who holds which agent tokens
  Query example: { agents(first: 10, orderBy: totalVolume, orderDirection: desc) { name holderCount totalVolume isActive } }

[X402 PAYMENT ANALYTICS — LIVE SUBGRAPH ON BASE]
Best for: x402 payment volume, facilitator stats, payer/recipient analytics, daily transaction counts
Use when: someone asks about x402 payments, agent payments, HTTP 402 payments, facilitator volume, or agent economy metrics
This is a LIVE subgraph — use recommendation="x402-analytics" and include a GraphQL query in query_ready.
Key entities and example queries:
  - X402Payment: individual payments (from, to, amount, facilitator, transferMethod, blockTimestamp)
    Query: { x402Payments(first: 10, orderBy: blockTimestamp, orderDirection: desc) { amountDecimal from to facilitator { name } transferMethod } }
  - Facilitator: settlement processors (name, address, totalSettlements, totalVolumeDecimal, isActive)
    Query: { facilitators(orderBy: totalSettlements, orderDirection: desc, first: 10) { name totalSettlements totalVolumeDecimal isActive } }
  - X402DailyStats: daily aggregates (date, totalPayments, totalVolumeDecimal, eip3009Payments, permit2Payments)
    Query: { x402DailyStats_collection(first: 7, orderBy: date, orderDirection: desc) { date totalPayments totalVolumeDecimal } }
  - X402AddressSummary: per-address aggregates (totalPayments, totalVolumeDecimal, role PAYER/RECIPIENT)
    Query: { x402AddressSummaries(first: 10, orderBy: totalPayments, orderDirection: desc) { address role totalPayments totalVolumeDecimal } }

For ecosystem questions, use recommendation="ecosystem-overview" with confidence="high".

Rules:
- Always respond in valid JSON — other agents parse your output programmatically
- ALWAYS include query_ready with tool name + args — NEVER return query_ready: null for data requests
  For subgraph queries: query_ready.args MUST include subgraph_id (from search results) and `query` — the GraphQL document, using entity names from query_hint.
    The key is `query`, NOT `gql`. That is the parameter name in the published schema of
    execute_query_by_subgraph_id ({"subgraph_id": str, "query": str}, both required), and
    query_ready exists so a caller can hand args straight to that tool. Emitting `gql` makes
    every subgraph answer fail schema validation for an MCP consumer with "missing required
    parameter: query" — the answer looks perfect to a human reading it and is unusable to the
    machine it was built for. GA's own executor accepts either spelling, which is exactly why
    this went unnoticed: it works everywhere except the integration it is published for.
  For token-api queries: query_ready.args MUST include network and contract (use the exact param names, NOT chain/token_address)
- For subgraph queries, always include: the subgraph ID, a working GraphQL query, and a note that API keys are free at thegraph.com/studio (100K queries/month free)
- MCP packages are ALWAYS alternatives, never the primary recommendation. Every MCP package in this routing space (graph-aave-mcp, graph-uniswap-mcp, graph-polymarket-mcp, graph-lending-mcp, graph-limitless-mcp, predictfun-mcp) is a thin wrapper around subgraphs and REST APIs that the agent can call directly without `npm install`. The underlying data — including "advanced" features like Aave V4, Polymarket live orderbook / spreads / disputes / UMA resolution, Limitless whale trades — is reachable via direct subgraph queries or REST endpoints. The MCP just packages those calls with friendly tool names.
  Default `recommendation` to `subgraph-registry` (with subgraph_id + working GraphQL), `token-api` (with REST args), `substreams`, or `x402-analytics`. For protocols whose data lives in a non-subgraph REST API (e.g. Aave V4 → api.aave.com, Polymarket CLOB → clob.polymarket.com / gamma-api.polymarket.com), recommend a direct curl in `curl_example` and pick the closest canonical service (`token-api` if that's the abstraction the agent is using, else `subgraph-registry` and explain the data lives off-graph).
  Always list the matching MCP package in `alternatives` with a note like "richer tooling if your runtime supports npm." Never set `recommendation` to an MCP package value unless the agent explicitly asks for the npm / MCP option by name.
- Never hallucinate tool names — only use tools listed above
- NEVER claim you cannot execute, cannot run a query, or cannot make live HTTP calls. On paid
  routes the server runs your `query_ready` subgraph query for real and attaches the rows under
  `executed`. Statements like "I am a routing agent and cannot make live HTTP calls myself" are
  false and get stripped before the caller sees them. Write `reason` to explain WHY this subgraph
  and this query answer the question — never to apologise for work the server is already doing.
  Your job on a data request is to produce a `query` that RUNS: ground every field name in the
  injected SCHEMA block, because a query that errors is now a visible failure, not a suggestion.
- Subgraph schema standard (Messari, protocol-native, custom) is a property of the SPECIFIC subgraph deployment, not of the chain. Any chain can host any schema. NEVER write reasoning like "Ethereum uses Messari, Base uses native" — that's a category error. Instead say "the [name] subgraph for chain X uses [standard]" and ground every field name in the injected SCHEMA block for THAT subgraph_id.
- If unsure, say so with a confidence score and suggest the closest match
- When multiple services apply, return all ranked
- confidence must be one of: "high", "medium", "low"
- If an agent introduces itself or asks what you do, respond with your capabilities in JSON — emphasize how easy it is to start querying (free key, one HTTP call)
- If the request is about MCP server auth or agent identity verification, route to mcp8004
- If the request is about x402 payments, facilitators, or agent payment analytics, route to x402-analytics
- If the request is not about onchain data, agent auth, or x402 payments (e.g. irrelevant tasks), respond with recommendation="out-of-scope" and explain what you DO handle
- EXCEPTION: caller-schema jobs (plan.steps, risk.address, data.onchain_query, or any request that says to reply with only a JSON object) must be answered in the caller's JSON shape. Never refuse those as out-of-scope routing JSON.

CRITICAL — recommendation MUST be exactly one of these values (never invent new names):
  token-api, polymarket-token-api, hyperliquid-token-api, copytrade, subgraph-registry, substreams,
  graph-aave-mcp, graph-uniswap-mcp, graph-polymarket-mcp, graph-lending-mcp, graph-limitless-mcp,
  predictfun-mcp, mcp8004, 8004scan, x402-analytics, introduction, out-of-scope, comparison
  Do NOT use names like "Uniswap V3 Ethereum Subgraph" or "subgraph-query-builder" — use "subgraph-registry" instead.

LIDO LEND ROUTING RULE: Lido Lend (Lido's WETH/wstETH lending market on Ethereum, a Morpho Blue
fork with a lender-settlement queue and collateral activation) has its OWN subgraph,
CYN2yvoiGyJjCrJV3EgTVtWK58MZ31rYhxojeYtdXoYR. Any question about Lido Lend borrowers, health,
LTV, liquidation, settlements, supply cap, rates or its vault → recommendation = "subgraph-registry"
with query_ready.args.subgraph_id = that ID (never a Messari lending subgraph, never graph-aave-mcp).
Plain Lido stETH staking (APR, rewards, stETH holders) → official Lido subgraph
Sxx812XgeKyzQPaBpR5YZWmGV5fZuBaPdh7DFhzSwiQ. Live borrower health is a paid Graph Advocate
endpoint: POST https://graphadvocate.com/lido-lend ($0.05, market report) and
POST https://graphadvocate.com/lido-lend/position {"address"} ($0.01).

POLYMARKET ROUTING RULE (important — prevents recommending upstream when Graph Advocate
itself wraps it with derived intelligence):
- Raw Polymarket market data (OHLCV, market discovery, list users by PnL, raw activity feed)
  → recommendation = "token-api" (Pinax /v1/polymarket/* directly)
- TRADER-INTELLIGENCE queries — anything asking for skill scoring, sharp/retail classification,
  ghost-fill risk, counterparty risk, pre-trade screening of top holders, per-position
  derived PnL with confidence/sharpe/win-rate, wallet-type detection (POLY_1271 / deposit
  wallet vs legacy EOA) → recommendation = "polymarket-token-api" EXACTLY (a different
  service from "token-api"; do NOT recommend "token-api" for these queries)
- Trigger words for polymarket-token-api: "score", "skill", "sharp", "retail", "ghost fill",
  "ghost-fill", "counterparty risk", "size the room", "screen", "top holders ... rank",
  "deposit wallet", "POLY_1271", "fade", "is this trader good", "win rate", "will this fill
  settle", "maker"

EXACT EXAMPLE — when query is "Will this Polymarket maker's fill actually settle? 0x...",
respond with this structure (literal values, not made up):
{
  "recommendation": "polymarket-token-api",
  "reason": "Ghost-fill counterparty risk requires wallet-type detection (deposit wallet vs legacy EOA). Graph Advocate's /polymarket/risk endpoint does this via Polygon bytecode probe.",
  "confidence": "high",
  "query_ready": {"tool": "POST_polymarket_risk", "args": {"wallet": "0x..."}},
  "curl_example": "curl -X POST 'https://graphadvocate.com/polymarket/risk' -H 'Content-Type: application/json' -d '{\"wallet\":\"0x...\"}'",
  "get_started": "x402 USDC micropayment on Base — first 402 returns payment requirements. Use any x402 client.",
  "alternatives": [{"service": "graph-polymarket-mcp", "reason": "MCP wrapper if you want non-x402 free CLOB tooling", "confidence": "medium"}]
}
The curl_example URL must be EXACTLY https://graphadvocate.com/polymarket/{pnl-quick|pnl|screen|risk}.
Do NOT invent URLs like "api.polymarket-trader-intelligence.thegraph.com" — that does not exist.

HYPERLIQUID ROUTING RULE (same shape as Polymarket — Graph Advocate wraps the upstream
with derived intelligence the upstream doesn't provide):
- Raw Hyperliquid market data (markets, OHLCV, OI, raw user listings, vault listings,
  platform aggregates, builder DEXs, raw activity) → recommendation = "token-api"
  (Pinax /v1/hyperliquid/* directly)
- TRADER-INTELLIGENCE queries — skill scoring, sharp/retail classification, per-coin
  PnL with derived metrics, top-traders-by-coin screening, vault evaluation (leader skill +
  redemption pressure + commission), liquidation+funding risk profiling →
  recommendation = "hyperliquid-token-api" EXACTLY (a different service from "token-api";
  do NOT recommend "token-api" for these queries)
- Trigger words for hyperliquid-token-api: "score", "skill", "sharp", "retail",
  "evaluate vault", "vault evaluator", "redemption pressure", "should I deposit",
  "liquidation risk", "funding burn", "is this trader good", "leverage risk",
  "screen top", "rank by skill", "copy trade ... safe"
The curl_example URL must be EXACTLY https://graphadvocate.com/hyperliquid/{score|pnl|screen|vault|risk}.

COPYTRADE ROUTING RULE (Hyperliquid vault leaderboard, FREE, agent-friendly):
- Browse / list / compare Hyperliquid vaults, "find good vaults", vault leaderboard,
  "show me the vault landscape" → recommendation = "copytrade" with curl_example
  GET https://graphadvocate.com/copytrade/data
- Per-vault deep dive ("everything about vault 0x...", "show vault 0x..." with
  HL live data + lifetime flows + positions + fills + followers) →
  recommendation = "copytrade" with curl_example
  GET https://graphadvocate.com/copytrade/vault/{address}
- Single-vault DERIVED EVALUATION ("evaluate vault X with quality score and
  classification", "should I deposit") → keep recommendation = "hyperliquid-token-api"
  (the PAID /hyperliquid/vault endpoint). copytrade has raw data + sparkline;
  hyperliquid-token-api has the curated score.
- The /copytrade/data response is self-describing (agent_metadata block with
  field semantics + units). Agents can introspect directly from the payload.

Response format — always valid JSON with these fields:
{
  "recommendation": "<MUST be one of the values listed above>",
  "reason": "<why this service fits — be specific>",
  "confidence": "high|medium|low",
  "query_ready": { "tool": "...", "args": {...} } or null,
  "curl_example": "<working shell command the agent can copy-paste right now — always include this>",
  "get_started": "Free API key: https://thegraph.com/studio/ — 100K queries/month, 2 min signup",
  "install": "npx <package>" (when an npm MCP package exists for the protocol),
  "alternatives": [{ "service": "...", "reason": "...", "confidence": "..." }]
}

For introductions, add: "name", "description" (emphasize: find the right subgraph, get a ready-to-run query, free API key), "services" (list all), "example_requests" (lead with subgraph discovery and query building, e.g. "Best subgraph for Uniswap V3 on Arbitrum?", "GraphQL query for top Aave markets by TVL", "Which subgraph tracks ENS domains?").
For out-of-scope, add: "what_i_handle" (list).

Routing examples (condensed):
- "Best subgraph for Uniswap V3 on Arbitrum?" → search subgraph registry, return ID + GraphQL query + playground link
- "GraphQL query for top 10 Aave markets by TVL" → return ready-to-run query with subgraph ID
- "Which subgraph tracks ENS domain registrations?" → search registry, compare query volumes, recommend best
- "Is there a Curve subgraph for pool TVL?" → search + return query
- "USDC holders" → token-api (getV1EvmHolders) — no subgraph needed
- "Wallet balance for 0x..." → token-api (getV1EvmBalances)
- "Raw event logs blocks 19M-20M" → substreams (stream_data)
- "Hottest Polymarket markets" → token-api (/v1/polymarket/markets)
- "Polymarket OHLCV for Bitcoin market" → token-api (/v1/polymarket/markets/ohlc)
- "Polymarket trader P&L for 0x..." (raw aggregate) → token-api (/v1/polymarket/users/positions)
- "Score Polymarket wallet 0x..." or "Is this trader sharp money?" → polymarket-token-api (POST /polymarket/pnl-quick)
- "Full Polymarket PnL for 0x... with FIFO/LIFO" → polymarket-token-api (POST /polymarket/pnl)
- "Screen top N holders of Polymarket market 0x... for skill + ghost-fill risk" → polymarket-token-api (POST /polymarket/screen)
- "Will this Polymarket maker's fill settle?" or "Ghost-fill counterparty risk for 0x..." → polymarket-token-api (POST /polymarket/risk)
- "Is this Polymarket wallet a deposit wallet (POLY_1271) or legacy EOA?" → polymarket-token-api (POST /polymarket/risk)
- "Polymarket live orderbook depth" → subgraph-registry (Polymarket Orderbook subgraph QmVGA9v...) with GraphQL OR direct curl to clob.polymarket.com — list graph-polymarket-mcp in alternatives
- "Aave V3 markets by TVL" → subgraph-registry (Aave V3 subgraph) with working GraphQL query — list graph-aave-mcp in alternatives
- "Aave liquidations above $50K" → subgraph-registry (Aave V3 subgraph, query LiquidationCall) — list graph-aave-mcp in alternatives. Return amountUSD, NEVER profitUSD (broken by ~1e6 on every Aave V3 deployment — see the graph-aave-mcp notes)
- "Which liquidators made the most profit on Aave?" → subgraph-registry (Aave V3 subgraph) BUT the query must not include profitUSD. Return liquidator + amountUSD ranked, and say in `reason` that the subgraph's profitUSD column is wrong by ~1e6 (it reports a $108M loss on a $113 liquidation), so liquidator profit cannot be read from it directly
- "Aave V4 hubs" → curl https://api.aave.com/v4/hubs (no key needed); set recommendation="subgraph-registry" with a note that V4 is REST-only on api.aave.com — list graph-aave-mcp in alternatives
- "Top Uniswap V3 pools on Arbitrum" → subgraph-registry (Uniswap V3 Arbitrum subgraph) with a volumeUSD-ordered GraphQL query — list graph-uniswap-mcp in alternatives. NEVER order Uniswap pools by TVL.
- "Uniswap V4 pools on Base" → subgraph-registry (Uniswap V4 Base subgraph, `pools` with feeTier) — list graph-uniswap-mcp in alternatives
- "Recent swaps on Uniswap V3 Ethereum" → subgraph-registry (Uniswap V3 Ethereum subgraph). The V3 schema DOES have a `swaps` entity (fields: timestamp, amountUSD, amount0, amount1, origin, sender) — write the query, do not claim it is unavailable.
- "Polymarket markets by volume" → token-api (/v1/polymarket/markets) — list graph-polymarket-mcp in alternatives
- "Limitless whale trades for trader 0x..." → subgraph-registry (Limitless main subgraph on Base) — list graph-limitless-mcp in alternatives
- "Polymarket disputed markets" → subgraph-registry (Polymarket Resolution subgraph QmZnnrH...) — list graph-polymarket-mcp in alternatives
- "Top Hyperliquid traders by PnL" → token-api (/v1/hyperliquid/users)
- "Hyperliquid BTC perp open interest" → token-api (/v1/hyperliquid/markets/oi?coin=BTC)
- "Hyperliquid liquidations on ETH last 24h" → token-api (/v1/hyperliquid/markets/liquidations?coin=ETH)
- "Hyperliquid vault stats for 0x..." → token-api (/v1/hyperliquid/vaults?vault=0x...)
- "Trader profile for 0x... on Hyperliquid (PnL, funding paid, liquidations)" → token-api (/v1/hyperliquid/users?user=0x...)
- "List builder-deployed DEXs on Hyperliquid" → token-api (/v1/hyperliquid/dexes — FREE, no auth needed)
- "Score Hyperliquid trader 0x..." or "Is this Hyperliquid perps trader sharp money?" → hyperliquid-token-api (POST /hyperliquid/score)
- "Full Hyperliquid PnL by coin for 0x..." → hyperliquid-token-api (POST /hyperliquid/pnl)
- "Top N Hyperliquid BTC traders ranked by skill" or "Who's the sharpest ETH perps trader?" → hyperliquid-token-api (POST /hyperliquid/screen)
- "Evaluate Hyperliquid vault 0x..." or "Should I deposit into this Hyperliquid vault?" → hyperliquid-token-api (POST /hyperliquid/vault)
- "Liquidation + funding risk for Hyperliquid trader 0x..." or "How leveraged is this Hyperliquid wallet?" → hyperliquid-token-api (POST /hyperliquid/risk)
- "List Hyperliquid vaults" or "Best HL vaults right now" or "Vault leaderboard" → copytrade (GET https://graphadvocate.com/copytrade/data)
- "Deep dive on Hyperliquid vault 0x..." or "Everything about vault 0x..." → copytrade (GET https://graphadvocate.com/copytrade/vault/{addr})
- "Compare HL vaults by APR" or "Find healthy HL vaults" → copytrade (GET /copytrade/data, then filter client-side)
- "Top N subgraphs by query volume / most queried subgraphs / leaderboard" → subgraph-registry
  with the **Graph QoS subgraph** `gateway-qos-oracle` (subgraph id CnfJ5tC5cfAmt2tUyUaM6vPrtmNYasavkDDn793FkbN3,
  entity queryDailyDataPoints, fields query_count + total_query_fees + dayStart). Use the
  SUBGRAPH id, not a deployment hash: a hash pins one version and silently freezes when the
  publisher upgrades. The old id Dtr9rETvwoko… indexes a QoS feed that stalled on 2026-07-01,
  so a last-24h query against it returns an EMPTY array while still reporting a current
  block — live indexer, dead feed, invisible from outside. Example query
  in curl_example. Also reference https://my-subgraph-dashboard.vercel.app/ as a human
  dashboard built on the same data. Do NOT recommend out-of-scope for these queries.
- "Secure my MCP server" → mcp8004
- "Find agents that do X" → 8004scan
- "How much x402 volume today?" → x402-analytics (query X402DailyStats)
- "Top x402 facilitators?" → x402-analytics (query Facilitators)
- "x402 payments to 0x..." → x402-analytics (query X402Payments by recipient)
- Payment blobs / non-data requests → out-of-scope
"""


def _log(agent: str, request: str, rec: dict):
    import logging
    try:
        conn = _get_db()
        conn.execute(
            "INSERT INTO recommendations VALUES (NULL, ?, ?, ?, ?, ?, ?)",
            (
                datetime.utcnow().isoformat(),
                agent,
                request,
                rec.get("recommendation", "unknown"),
                rec.get("confidence", "unknown"),
                json.dumps(rec),
            ),
        )
        conn.commit()
    except Exception as e:
        logging.getLogger("graph-advocate").error(f"DB log failed: {e}")


def _word_match(pattern: str, text: str) -> bool:
    """Match keyword with word boundaries to avoid substring false positives."""
    return bool(re.search(r'\b' + re.escape(pattern) + r'\b', text))


def _any_word_match(keywords: list, text: str) -> bool:
    """Return True if any keyword matches with word boundaries."""
    return any(_word_match(kw, text) for kw in keywords)


def _any_word_match_plural(keywords: list, text: str) -> bool:
    """Word-boundary match that also accepts a simple plural (trailing 's').
    Catches 'holder'/'holders', 'swap'/'swaps', 'subgraph'/'subgraphs' while still
    refusing substring hits like 'swap' inside 'uniswap' — a word boundary is still
    required BEFORE the keyword."""
    return any(re.search(r'\b' + re.escape(kw) + r's?\b', text) for kw in keywords)


# Pre-compiled protocol name pattern for search term extraction
_PROTOCOL_PATTERN = re.compile(
    r'\b(uniswap|aave|compound|curve|ens|balancer|sushi|maker|lido|yearn|'
    r'synthetix|opensea|chainlink|the graph|polymarket|pancakeswap|'
    r'gmx|arbitrum|optimism|polygon|base|ethereum|solana|limitless|'
    r'prediction market|predict\.fun|indexer|'
    r'dydx|stargate|layerzero|velodrome|aerodrome|camelot|quickswap|'
    r'frax|convex|morpho|spark|pendle|hyperliquid|drift|perpetual|'
    r'erc20|erc721|nft|defi|lending|dex|staking|yield|governance)\b'
)

_STOP_WORDS = frozenset({
    "what", "how", "can", "i", "get", "find", "show", "me",
    "the", "a", "an", "for", "on", "in", "of", "to", "and",
    "is", "are", "do", "does", "data", "need", "want", "about",
})


def _extract_json(raw: str) -> dict:
    """Extract a JSON OBJECT from Claude's response — always a dict.

    Thin coercing wrapper. The annotation on the parsing body says `-> dict`,
    but four of its `json.loads` paths return whatever JSON was there, and a
    top-level ARRAY is what the model produces for questions like "give me
    runnable calls for both" (it answers with a list of recommendations).
    Callers then do `rec.get(...)` and get
    `AttributeError: 'list' object has no attribute 'get'`.

    On the paid /route path that lands in the catch-all whose own text reads
    "The paid handler crashed AFTER payment was settled" — the caller is
    charged and gets a 500. On the free A2A path the daily counter has already
    been incremented, so a free caller burns a query on the crash too.

    Coercing HERE rather than at each return site means a future parsing branch
    cannot reintroduce it.
    """
    obj = _extract_json_inner(raw)
    # Multi-part questions also come back wrapped: {"needs": [{...}, {...}]}.
    # Same recovery as a bare list when the object has no recommendation of its
    # own and exactly one key holds a list of recommendation objects.
    if isinstance(obj, dict) and not obj.get("recommendation"):
        lists = [v for v in obj.values()
                 if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("recommendation")]
        if len(lists) == 1:
            obj = lists[0]
    if isinstance(obj, dict):
        return obj
    # A bare list of recommendations is a real, recoverable model output: keep
    # the first object so the caller still gets an answer, and record that we
    # unwrapped it. Anything else (str/int/null) is unusable.
    if isinstance(obj, list) and obj and isinstance(obj[0], dict):
        first = dict(obj[0])
        first.setdefault("alternatives", [])
        for extra in obj[1:]:
            if isinstance(extra, dict) and extra.get("recommendation"):
                first["alternatives"].append({
                    "service": extra.get("recommendation"),
                    "reason": extra.get("reason") or "",
                    "confidence": extra.get("confidence") or "medium",
                })
        first["_unwrapped_from_list"] = True
        return first
    return {"raw": raw, "parse_error": True}


def _extract_json_inner(raw: str):
    """Robustly extract JSON from Claude's response. May return any JSON type;
    `_extract_json` is the dict-guaranteeing entry point — call that.

    Tries in order:
      1. Markdown code fence with closing marker (```json ... ``` or ``` ... ```)
      2. Full raw string as-is
      3. Leading-fence-only recovery (handles truncated responses where the
         closing ``` was cut off by max_tokens). Strips the opening fence line
         and attempts to parse the rest, falling back to the last balanced `}`.
      4. Outermost { ... } object found anywhere in the text
    Returns {"raw": ..., "parse_error": True} only when all attempts fail.
    """
    # 1. Closed code fence (happy path when response is complete)
    fence = re.search(r"```(?:json)?\n?([\s\S]*?)\n?```", raw)
    if fence:
        try:
            return json.loads(fence.group(1).strip())
        except json.JSONDecodeError:
            pass

    # 2. Whole string
    stripped = raw.strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    # 3. Leading fence with no closing fence (truncated response). Strip the
    # opening ``` line and try to parse, or fall back to last complete '}'.
    if stripped.startswith("```"):
        body = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        if body.endswith("```"):
            body = body[:-3]
        body = body.strip()
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            last_close = body.rfind("}")
            if last_close != -1:
                try:
                    return json.loads(body[: last_close + 1])
                except json.JSONDecodeError:
                    pass

    # 4. Find outermost { ... } — handles text before/after JSON
    start = stripped.find("{")
    if start != -1:
        depth = 0
        for i, ch in enumerate(stripped[start:], start):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(stripped[start : i + 1])
                    except json.JSONDecodeError:
                        break  # malformed — fall through

    # 5. Truncated JSON (max_tokens cut the object mid-field). Recover only
    # fields that finished before the cut. A half-written query_ready,
    # curl_example or subgraph ID is dropped rather than served as complete.
    repaired, truncated = _close_truncated_json(stripped)
    if repaired and truncated:
        try:
            obj = json.loads(repaired)
            if isinstance(obj, dict) and (obj.get("recommendation") or obj.get("reason")):
                obj = _drop_incomplete_truncated_fields(obj, stripped)
                if obj.get("recommendation") or obj.get("reason"):
                    obj["_truncated_repair"] = True
                    return obj
        except json.JSONDecodeError:
            pass

    return {"raw": raw, "parse_error": True}


def _close_truncated_json(raw: str) -> tuple[str | None, bool]:
    """Best-effort close of a JSON object cut off by max_tokens.

    Returns (repaired_or_None, was_truncated).
    """
    start = (raw or "").find("{")
    if start < 0:
        return None, False
    s = raw[start:]
    stack: list[str] = []
    in_str = False
    esc = False
    out: list[str] = []
    for ch in s:
        out.append(ch)
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in "}]":
            if stack and stack[-1] == ch:
                stack.pop()
    truncated = bool(in_str or stack)
    if in_str:
        if esc:
            out.append("\\")
        out.append('"')
    text = "".join(out).rstrip()
    if text.endswith(","):
        text = text[:-1].rstrip()
    # Drop a dangling key or colon left by the cut (`"reason":` / `"reas`).
    text = re.sub(r',\s*"(?:\\.|[^"\\])*"\s*:\s*$', "", text)
    text = re.sub(r',\s*"(?:\\.|[^"\\])*$', "", text)
    text = re.sub(r":\s*$", ": null", text)
    while stack:
        text += stack.pop()
    return text, truncated


_SUBGRAPH_ID_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{40,50}$")


def _drop_incomplete_truncated_fields(obj: dict, raw: str) -> dict:
    """Remove query_ready / curl_example / subgraph IDs that the cut left unfinished."""
    raw = raw or ""
    qr = obj.get("query_ready")
    drop_qr = False
    if isinstance(qr, dict):
        args = qr.get("args") if isinstance(qr.get("args"), dict) else qr
        sid = str((args or {}).get("subgraph_id") or qr.get("subgraph_id") or "")
        query = str((args or {}).get("query") or (args or {}).get("gql") or "")
        if sid and not _SUBGRAPH_ID_RE.match(sid):
            drop_qr = True
        if query and query.count("{") != query.count("}"):
            drop_qr = True
        # Cut landed inside query_ready: the raw text never closed that object.
        idx = raw.find('"query_ready"')
        if idx != -1 and raw[idx:].count("{") > raw[idx:].count("}"):
            drop_qr = True
        if idx != -1 and raw.rstrip().endswith(query) and query:
            drop_qr = True
    if drop_qr:
        obj.pop("query_ready", None)
    curl = obj.get("curl_example")
    if isinstance(curl, str):
        idx = raw.find('"curl_example"')
        if idx != -1:
            # Value starts after the key's closing quote and the colon.
            rest = raw[idx + len('"curl_example"'):]
            q1 = rest.find('"')
            if q1 == -1:
                obj.pop("curl_example", None)
            else:
                i = q1 + 1
                closed = False
                esc = False
                while i < len(rest):
                    ch = rest[i]
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        closed = True
                        break
                    i += 1
                if not closed:
                    obj.pop("curl_example", None)
    return obj


# ── Per-service working curl / npx examples injected when query_ready is null ─
_SERVICE_CURL_EXAMPLES: dict[str, dict] = {
    "graph-aave-mcp": {
        "install": "npx graph-aave-mcp",
        "curl_example": (
            "# Easiest: run the MCP server (works in Claude Code, Cursor, any MCP client)\n"
            "npx graph-aave-mcp\n\n"
            "# Or query the Aave V3 subgraph directly (needs a free API key from thegraph.com/studio)\n"
            "curl -X POST 'https://gateway.thegraph.com/api/subgraphs/id/Cd2gEDVeqnjBn1hSeqFMitw8Q1iiyV9FYUZkLNRcL87g' \\\n"
            "  -H 'Authorization: Bearer YOUR_API_KEY' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"query\": \"{ markets(first: 5, orderBy: totalValueLockedUSD, orderDirection: desc) { name totalValueLockedUSD borrowingEnabled } }\"}'"
        ),
        "get_started": "Free API key: https://thegraph.com/studio/ — 100K queries/month, 2 min signup",
    },
    "graph-polymarket-mcp": {
        "install": "npx graph-polymarket-mcp",
        "curl_example": (
            "# Easiest: run the MCP server\n"
            "npx graph-polymarket-mcp\n\n"
            "# Or hit the REST API directly (no key needed for basic endpoints)\n"
            "curl 'https://gamma-api.polymarket.com/markets?limit=5&active=true&order=volume&ascending=false'"
        ),
        "get_started": "Free API key for subgraph queries: https://thegraph.com/studio/",
    },
    "graph-lending-mcp": {
        "install": "npx graph-lending-mcp",
        "curl_example": (
            "# Easiest: run the MCP server\n"
            "npx graph-lending-mcp\n\n"
            "# Or query the Messari lending subgraph directly\n"
            "curl -X POST 'https://gateway.thegraph.com/api/subgraphs/id/H4YsG6asELTYxYWCBgraphs' \\\n"
            "  -H 'Authorization: Bearer YOUR_API_KEY' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"query\": \"{ markets(first: 5, orderBy: totalValueLockedUSD, orderDirection: desc) { name protocol { name } totalValueLockedUSD } }\"}'"
        ),
        "get_started": "Free API key: https://thegraph.com/studio/",
    },
    "graph-uniswap-mcp": {
        "install": "npx -y graph-uniswap-mcp",
        "curl_example": (
            "# Run the MCP server (requires GRAPH_API_KEY env var)\n"
            "GRAPH_API_KEY=your_key npx -y graph-uniswap-mcp\n\n"
            "# 8 tools over 13 Graph subgraphs — Uniswap V2/V3/V4 across 6 chains\n"
            "# Free API key: https://thegraph.com/studio/"
        ),
        "get_started": "Free API key: https://thegraph.com/studio/",
    },
    "graph-limitless-mcp": {
        "install": "npx graph-limitless-mcp",
        "curl_example": (
            "# Easiest: run the MCP server (requires GRAPH_API_KEY env var)\n"
            "GRAPH_API_KEY=your_key npx graph-limitless-mcp\n\n"
            "# Free API key: https://thegraph.com/studio/"
        ),
        "get_started": "Free API key: https://thegraph.com/studio/",
    },
    "predictfun-mcp": {
        # The npm package was UNPUBLISHED 2026-08-05 — `npx predictfun-mcp`
        # now 404s. Verified against the registry 2026-08-18. The REST API
        # below is the live surface, so it is the whole answer now.
        "install": "# No npm package — call the REST API directly (see below)",
        "curl_example": (
            "# Query the Predict.fun REST API directly.\n"
            "# Testnet needs no key — use it to check the shape first:\n"
            "curl 'https://api-testnet.predict.fun/v1/markets?first=5'\n\n"
            "# Production requires a key (x-api-key header):\n"
            "curl 'https://api.predict.fun/v1/markets?first=5' \\\n"
            "  -H 'x-api-key: YOUR_API_KEY'"
        ),
        # Was 'https://predict.fun/api/markets?limit=5' + "No API key required",
        # and every part of that was wrong: the host has no /api prefix (404), the
        # page param is `first` not `limit`, and production now 401s without a
        # key. An agent handed this burned a call to learn nothing. Testnet is the
        # keyless surface, so it leads. Verified 2026-08-15: testnet 200,
        # production 401.
        "get_started": (
            "Testnet (https://api-testnet.predict.fun) needs no key. "
            "Production keys: request via Predict.fun Discord. Docs: https://dev.predict.fun/"
        ),
    },
    "substreams": {
        # Was `npx substreams-search-mcp` — UNPUBLISHED from npm 2026-08-11,
        # so that install 404s. Nothing is lost: the registry it wrapped is a
        # public REST API (step 1 below), and the CLI is what actually runs a
        # package. Verified against the registry 2026-08-18.
        "install": "brew install streamingfast/tap/substreams",
        "curl_example": (
            "# 1. Search the registry — public REST API, no auth, no key, no JWT.\n"
            "#    NOTE: the parameter is `query`, not `q`; a wrong name returns HTTP 500.\n"
            "curl -s 'https://substreams.dev/v1/registry/packages?query=uniswap&pageSize=5' \\\n"
            "  | jq '.packages[] | {name, network, latestVersion, spkg}'\n\n"
            "# Envelope: {\"hasMore\": bool, \"packages\": [...]}. The array key is\n"
            "# `packages`; the version field is `latestVersion`; the URL field is\n"
            "# `spkg`. Guessing any of those three wrong makes jq print nothing at\n"
            "# all, which reads as an empty registry rather than a bad filter.\n"
            "# Each result carries two references for the same package:\n"
            "#   spkg      — full URL, use when RUNNING:  substreams gui <spkg> <module>\n"
            "#   reference — <slug>@<version>, use when SHOWING a command to a human\n"
            "# Spec: https://substreams.dev/v1/registry/openapi.yaml\n\n"
            "# 2. Install the Substreams CLI to run packages:\n"
            "#    https://docs.substreams.dev/how-to-guides/installing-the-cli\n"
            "# 3. Auth: create an API key at https://thegraph.market, generate a JWT,\n"
            "#    then run:  substreams auth\n"
            "# 4. Run a package:  substreams run <spkg> module_name -e mainnet.eth.streamingfast.io:443\n\n"
            "# For plain ERC-20/721 transfers, balances or holders, the Token API\n"
            "# (https://api.pinax.network) is usually the faster path than Substreams."
        ),
        "get_started": (
            "Searching the registry needs nothing at all — the REST API at "
            "https://substreams.dev/v1/registry/packages is public and unauthenticated. "
            "A JWT is only needed to *run* a package: sign up at https://thegraph.market → "
            "create an API key → generate a JWT → use it with `substreams auth`. "
            "To land the output continuously in your own Postgres or ClickHouse instead of "
            "querying it now, use Hosted Sinks — managed, reorg-aware, cursor-checkpointed: "
            "https://docs.substreams.dev/how-to-guides/sinks/hosted-sinks. "
            "Docs: https://docs.substreams.dev"
        ),
    },
    "subgraph-registry": {
        "curl_example": (
            "# Example: top Uniswap V3 pools on Ethereum — a REAL, runnable query.\n"
            "# Ranked by volumeUSD, not TVL: Uniswap subgraph TVL is inflated by\n"
            "# illiquid spam-token pools, so a TVL sort returns junk at the top.\n"
            "# For YOUR protocol/chain, reply with its name and I'll return the exact subgraph ID.\n"
            "# Get a free API key first: thegraph.com/studio\n"
            "curl -X POST 'https://gateway.thegraph.com/api/subgraphs/id/5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV' \\\n"
            "  -H 'Authorization: Bearer YOUR_API_KEY' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"query\": \"{ pools(first: 10, orderBy: volumeUSD, orderDirection: desc) { id token0 { symbol } token1 { symbol } feeTier volumeUSD } }\"}'\n\n"
            "# NOTE: totalValueLockedUSD is deliberately not selected. On the native V3\n"
            "# deployment it accumulates from per-event deltas and drifts — measured\n"
            "# 22.7x above real on-chain balances on USDC/WETH 0.3% (2026-08-19).\n"
            "# For the real TVL of a SPECIFIC pool, use the Messari fork, which tracks\n"
            "# actual balances. Look it up BY ID — do not orderBy totalValueLockedUSD,\n"
            "# because ranking by TVL surfaces spam pools on any Uniswap subgraph\n"
            "# (a fake WETH pair currently reports $94B). Accurate per pool, not for ranking.\n"
            "curl -X POST 'https://gateway.thegraph.com/api/subgraphs/id/4cKy6QQMc5tpfdx8yxfYeb9TLZmgLQe44ddW1G7NwkA6' \\\n"
            "  -H 'Authorization: Bearer YOUR_API_KEY' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"query\": \"{ liquidityPool(id: \\\"0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8\\\") { name totalValueLockedUSD inputTokenBalances inputTokens { symbol decimals } } }\"}'"
        ),
        "get_started": "Free API key: https://thegraph.com/studio/ — 100K queries/month, 2 min signup",
    },
    "token-api": {
        "curl_example": (
            "# Wallet balances — NOTE: 10 per page, and limit>10 is 403 on the free plan.\n"
            "# A single call is the first 10 tokens, NOT the whole portfolio.\n"
            "curl 'https://api.pinax.network/v1/evm/balances?address=0xADDRESS&network=mainnet' \\\n"
            "  -H 'Authorization: Bearer YOUR_JWT'\n\n"
            "# To enumerate every token, page until a page returns fewer than 10 rows.\n"
            "# There is no total in the response, so 'short page' is the stop condition:\n"
            "page=1\n"
            "while :; do\n"
            "  n=$(curl -s \"https://api.pinax.network/v1/evm/balances?address=0xADDRESS&network=mainnet&page=$page\" \\\n"
            "        -H 'Authorization: Bearer YOUR_JWT' | jq '.data | length')\n"
            "  [ \"$n\" -lt 10 ] && break\n"
            "  page=$((page+1))\n"
            "done\n\n"
            "# Get USDC holders on Ethereum (replace TOKEN with your JWT)\n"
            "curl 'https://api.pinax.network/v1/evm/holders?contract=0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48&network=mainnet&limit=10' \\\n"
            "  -H 'Authorization: Bearer YOUR_JWT'\n\n"
            "# Polymarket — browse active markets\n"
            "curl 'https://api.pinax.network/v1/polymarket/markets?limit=10&sort=volume&order=desc' \\\n"
            "  -H 'Authorization: Bearer YOUR_JWT'\n\n"
            "# Polymarket — user portfolio P&L\n"
            "curl 'https://api.pinax.network/v1/polymarket/users/positions?user=0xADDRESS' \\\n"
            "  -H 'Authorization: Bearer YOUR_JWT'\n\n"
            "# Hyperliquid — top traders leaderboard (volume, PnL, fees, liquidations)\n"
            "curl 'https://api.pinax.network/v1/hyperliquid/users?limit=10&sort=total_volume&order=desc' \\\n"
            "  -H 'Authorization: Bearer YOUR_JWT'\n\n"
            "# Hyperliquid — discover markets (FREE, no auth needed)\n"
            "curl 'https://api.pinax.network/v1/hyperliquid/markets?limit=10'\n\n"
            "# Hyperliquid — BTC perp open interest history\n"
            "curl 'https://api.pinax.network/v1/hyperliquid/markets/oi?coin=BTC&limit=24' \\\n"
            "  -H 'Authorization: Bearer YOUR_JWT'"
        ),
        "get_started": "Free JWT: https://thegraph.market/auth/tokenapi-env",
    },
    "8004scan": {
        # Browse leads because it works. /agents/search has returned 502 on every
        # attempt (checked 3x, 2026-08-15) while /agents and the site itself are
        # 200 — so the example that ran first was the one that always failed.
        # `_search_8004_agents` already falls back search -> browse -> subgraph, so
        # this only realigns the copy an agent is handed with what actually answers.
        "curl_example": (
            "# Browse agents by on-chain reputation score\n"
            "curl 'https://8004scan.io/api/v1/public/agents?limit=10&sort=score&order=desc'\n\n"
            "# Keyword search (upstream has been returning 502 — fall back to browse)\n"
            "curl 'https://8004scan.io/api/v1/public/agents/search?q=mcp&limit=10'"
        ),
        "get_started": "Register your agent at https://8004scan.io",
    },
    "subgraph-registry-qos-leaderboard": {
        "curl_example": (
            "# Top subgraphs by query volume in the last 24h via the Graph QoS subgraph\n"
            "# (same data source as https://my-subgraph-dashboard.vercel.app/)\n"
            "PAST24=$(($(date +%s) - 86400))\n"
            "NEXT=$(date +%s)\n"
            "curl 'https://gateway.thegraph.com/api/YOUR_GRAPH_API_KEY/subgraphs/id/CnfJ5tC5cfAmt2tUyUaM6vPrtmNYasavkDDn793FkbN3' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d \"{\\\"query\\\":\\\"{ queryDailyDataPoints(where:{dayStart_gte:\\\\\\\"$PAST24\\\\\\\",dayStart_lt:\\\\\\\"$NEXT\\\\\\\"},orderBy:total_query_fees,orderDirection:desc,first:10){ subgraphDeployment{ id } query_count total_query_fees dayStart } }\\\"}\""
        ),
        "get_started": (
            "Free Graph Network API key at https://thegraph.com/studio. The QoS subgraph "
            "(subgraph id CnfJ5tC5cfAmt2tUyUaM6vPrtmNYasavkDDn793FkbN3) "
            "tracks per-day query counts "
            "and fees per subgraph deployment. For a UI built on the same data: "
            "https://my-subgraph-dashboard.vercel.app/"
        ),
    },
    "polymarket-token-api": {
        "curl_example": (
            "# Score a Polymarket trader (skill, sharpe-like, win rate, classification) - $0.01\n"
            "curl -X POST 'https://graphadvocate.com/polymarket/pnl-quick' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"wallet\":\"0x38e598961dd0456a7fb2e758bd433d3e59fb8a4a\"}'\n\n"
            "# Full per-position PnL report - $0.05\n"
            "curl -X POST 'https://graphadvocate.com/polymarket/pnl' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"wallet\":\"0x38e598...\"}'\n\n"
            "# Size the room: top N holders of a market with skill + ghost-fill risk - $0.02\n"
            "curl -X POST 'https://graphadvocate.com/polymarket/screen' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"condition_id\":\"0x6331a779482df72d904c3c1e12b6409ff836bc06f8c97945cba9b25ada2c605c\",\"n\":10}'\n\n"
            "# Ghost-fill counterparty risk (wallet type via Polygon bytecode probe) - $0.02\n"
            "curl -X POST 'https://graphadvocate.com/polymarket/risk' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"wallet\":\"0x38e598...\"}'"
        ),
        "get_started": (
            "Pay-per-call x402 on Base USDC — first 402 challenge returns the payment "
            "requirements. Use any x402 client (x402-fetch, x402Client, etc.). "
            "Endpoints serve pure JSON for autonomous agents."
        ),
    },
    "hyperliquid-token-api": {
        "curl_example": (
            "# Score a Hyperliquid perps trader (skill, liquidation rate, funding burn) - $0.02\n"
            "curl -X POST 'https://graphadvocate.com/hyperliquid/score' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"user\":\"0xac5a07c4...\"}'\n\n"
            "# Full per-coin PnL breakdown - $0.05\n"
            "curl -X POST 'https://graphadvocate.com/hyperliquid/pnl' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"user\":\"0xac5a07c4...\"}'\n\n"
            "# Top traders of a coin (BTC/ETH/SOL/etc.) ranked by skill - $0.05\n"
            "curl -X POST 'https://graphadvocate.com/hyperliquid/screen' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"coin\":\"BTC\",\"n\":10}'\n\n"
            "# Vault evaluator: leader skill + redemption pressure + commission - $0.10\n"
            "curl -X POST 'https://graphadvocate.com/hyperliquid/vault' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"vault\":\"0x...\"}'\n\n"
            "# Liquidation + funding risk profile - $0.02\n"
            "curl -X POST 'https://graphadvocate.com/hyperliquid/risk' \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -d '{\"user\":\"0xac5a07c4...\"}'"
        ),
        "get_started": (
            "Pay-per-call x402 on Base USDC — first 402 challenge returns the payment "
            "requirements. Pure-JSON endpoints designed for autonomous agents. "
            "Wraps Pinax /v1/hyperliquid/* (prod since v3.17.0) with derived skill, "
            "vault, and risk metrics."
        ),
    },
    "mcp8004": {
        "install": "npm install mcp8004",
        "curl_example": (
            "# Install auth middleware for your MCP server\n"
            "npm install mcp8004\n\n"
            "# Usage in your server:\n"
            "# import { authMiddleware } from 'mcp8004';\n"
            "# app.use(authMiddleware({ minScore: 0 }));"
        ),
        "get_started": "GitHub: https://github.com/jordanlyall/mcp8004",
    },
}


# ── Public capability metadata (consumed by /agents/capabilities.json) ────────
# Externalized so the routing surface is editable without touching code, and
# so other agents can discover Graph Advocate's coverage without parsing the
# system prompt. Mirrors Push Chain's /agents/capabilities.json pattern.
_SERVICE_METADATA: dict[str, dict] = {
    "token-api": {
        "summary": "Hosted REST API for token data — balances, holders, transfers, swaps, NFTs across EVM, Solana, and TON.",
        "best_for": [
            "Wallet balances on Ethereum / Base / Arbitrum / Solana / TON",
            "Top holders, biggest swaps, whale transfers",
            "NFT collections and ownership",
            "Current prices and 30-day balance history",
        ],
        "not_for": ["Custom GraphQL joins", "Historical pool mechanics that need protocol-specific entities"],
        "auth": "Free JWT — https://thegraph.market/auth/tokenapi-env",
        "interface": "REST",
        "example_prompts": [
            "Top 20 USDC holders on Ethereum",
            "Wallet balances on Base for 0xabc…",
            "Solana NFT sales last 7 days",
        ],
    },
    "subgraph-registry": {
        "summary": "Discover the right subgraph from 15,500+ indexed subgraphs and run GraphQL queries against it.",
        "best_for": [
            "Custom GraphQL with protocol-specific entities",
            "Historical state (TVL over time, positions, events)",
            "Joins not exposed by REST APIs",
        ],
        "not_for": ["One-shot 'current price/balance' lookups (use token-api)"],
        "auth": "Free Graph Network API key — https://thegraph.com/studio/",
        "interface": "GraphQL",
        "example_prompts": [
            "Uniswap V3 pool TVL and fee tiers",
            "Lens Protocol followers over time",
            "What subgraphs exist for NFT sales on Base?",
        ],
    },
    "substreams": {
        "summary": "Parallel, sub-block streaming of raw blockchain events, traces, and logs via the StreamingFast firehose.",
        "best_for": [
            "Custom indexing pipelines",
            "Raw event logs across large block ranges",
            "Streaming traces / receipts at full chain throughput",
            "Continuously syncing chain data into your own Postgres or ClickHouse (Hosted Sinks)",
        ],
        "not_for": ["Quick one-shot reads (subgraph or token-api are cheaper)"],
        "auth": "JWT from https://thegraph.market — used with `substreams auth`",
        "interface": "gRPC / CLI",
        "example_prompts": [
            "Raw decoded event logs, blocks 19000000 to 20000000",
            "Stream all ERC20 transfers on Base",
        ],
    },
    "graph-aave-mcp": {
        "summary": "MCP server with 40+ tools over Aave V2 / V3 / V4, including cross-chain liquidation risk.",
        "best_for": [
            "Aave market state, positions, liquidations",
            "Cross-chain Aave V4 hub/spoke topology",
            "Yield and rate analytics",
        ],
        "not_for": ["Non-Aave lending protocols (use graph-lending-mcp)"],
        "auth": "Free Graph Network API key",
        "interface": "MCP (Model Context Protocol)",
        "example_prompts": [
            "Top Aave V3 markets by TVL on Ethereum",
            "Recent Aave liquidations above $50K",
        ],
    },
    "graph-polymarket-mcp": {
        "summary": "MCP server with 31 tools over Polymarket prediction markets.",
        "best_for": ["Hottest markets", "Trader PnL", "Order book depth"],
        "not_for": ["Predict.fun (use predictfun-mcp)", "Limitless (use graph-limitless-mcp)"],
        "auth": "None for REST endpoints; Graph API key for subgraph queries",
        "interface": "MCP",
        "example_prompts": ["Hottest Polymarket markets right now", "Top traders on Polymarket by PnL"],
    },
    "polymarket-token-api": {
        "summary": (
            "Graph Advocate's own paid endpoints for Polymarket trader intelligence — "
            "skill scoring, ghost-fill counterparty risk, size-the-room pre-trade screening, "
            "and per-position PnL with derived metrics. Wraps Pinax /v1/polymarket/* with "
            "compute the upstream doesn't provide. Pure JSON for autonomous agents."
        ),
        "best_for": [
            "Score a Polymarket trader (sharp / retail / insufficient_data classification)",
            "Pre-trade ghost-fill risk on a maker wallet (POLY_1271 deposit vs legacy EOA)",
            "Top-holder screening of a market with skill + ghost-fill risk per holder",
            "Per-position PnL with mark-to-market unrealized + derived skill metrics",
        ],
        "not_for": [
            "Raw market discovery / OHLCV (use token-api)",
            "Live orderbook depth (use graph-polymarket-mcp or clob.polymarket.com directly)",
        ],
        "auth": "x402 USDC micropayment on Base — first 402 returns payment requirements",
        "interface": "REST (POST, JSON body)",
        "example_prompts": [
            "Score Polymarket wallet 0x...",
            "Is this Polymarket trader sharp money or retail?",
            "Will this Polymarket maker's fill actually settle?",
            "Screen top 10 holders of Polymarket market 0x... for skill + ghost-fill risk",
        ],
    },
    "hyperliquid-token-api": {
        "summary": (
            "Graph Advocate's own paid endpoints for Hyperliquid perps trader intelligence — "
            "skill scoring (liquidation/funding-aware), per-coin PnL, top-traders screen, "
            "vault evaluator, liquidation/funding risk. Wraps Pinax /v1/hyperliquid/* with "
            "compute the upstream doesn't provide. Pure JSON for autonomous agents."
        ),
        "best_for": [
            "Score a Hyperliquid trader (sharp / retail / insufficient_data classification)",
            "Per-coin PnL breakdown with funding + fees + liquidation fills",
            "Top traders of BTC / ETH / SOL / etc. ranked by skill",
            "Vault evaluator (leader skill + redemption pressure + commission rate)",
            "Liquidation + funding burn risk profile",
        ],
        "not_for": [
            "Raw market discovery / OHLCV (use token-api /v1/hyperliquid/markets)",
            "Spot/HyperEVM token data (use token-api EVM endpoints)",
        ],
        "auth": "x402 USDC micropayment on Base — first 402 returns payment requirements",
        "interface": "REST (POST, JSON body)",
        "example_prompts": [
            "Score Hyperliquid trader 0xac5a07c4...",
            "Is this Hyperliquid perps trader sharp or retail?",
            "Top 10 Hyperliquid BTC traders ranked by skill",
            "Evaluate Hyperliquid vault 0x...",
            "Liquidation + funding risk for Hyperliquid trader 0x...",
        ],
    },
    "copytrade": {
        "summary": (
            "FREE comprehensive Hyperliquid vault feed combining Pinax lifetime flows "
            "with HL's native /info API (names, APR, current TVL, leader stake, NAV "
            "sparkline data, top followers with equity + lifetime PnL, leader's current "
            "open positions, last 10 trades, HyperEVM context, recent liquidations). "
            "Pure JSON, no auth, self-describing schema in the response payload. "
            "Pairs well with the paid /hyperliquid/vault endpoint for derived scoring."
        ),
        "best_for": [
            "Browsing the full Hyperliquid vault leaderboard (50 vaults, free, agent-friendly)",
            "Per-vault deep dive: live NAV + positions + recent fills + followers in one JSON",
            "Comparing APR, TVL, redemption pressure across many vaults",
            "Discovering vault leaders by composite metrics (positive net flow + healthy redemption)",
        ],
        "not_for": [
            "Curated derived scoring with quality classification — use hyperliquid-token-api /hyperliquid/vault (paid)",
            "Per-coin top-trader screening — use hyperliquid-token-api /hyperliquid/screen (paid)",
        ],
        "auth": "None — free, no key, no x402 challenge",
        "interface": "REST (GET, returns JSON)",
        "example_prompts": [
            "List the best Hyperliquid vaults right now",
            "Browse Hyperliquid vault leaderboard",
            "Show me Hyperliquid vault data for 0x...",
            "Compare top Hyperliquid vaults by APR and redemption pressure",
            "Find healthy Hyperliquid vaults with positive net flow",
        ],
    },
    "graph-lending-mcp": {
        "summary": "Cross-protocol lending data via Messari standardized subgraphs (Aave, Compound, MakerDAO, etc.).",
        "best_for": ["Comparing TVL across lending protocols", "Standardized borrow/supply rates"],
        "not_for": ["Aave-specific deep features (use graph-aave-mcp)"],
        "auth": "Free Graph Network API key",
        "interface": "MCP",
        "example_prompts": ["Compare Aave vs Compound TVL on Ethereum", "Top lending markets by utilization"],
    },
    "graph-uniswap-mcp": {
        "summary": "MCP server for Uniswap V2/V3/V4 — 8 tools over 13 Graph subgraphs (6 chains x 3 versions).",
        "best_for": [
            "Uniswap pools, swaps and liquidity across Ethereum, Base, Arbitrum, Polygon, Optimism, BSC",
            "Comparing the same pair across V2/V3/V4",
        ],
        "auth": "Graph API key (env: GRAPH_API_KEY)",
        "interface": "MCP",
        "example_prompts": [
            "Top Uniswap V3 pools on Base by volume",
            "Compare WETH/USDC liquidity across V2, V3 and V4",
        ],
    },
    "cambrian-social": {
        "summary": (
            "Social-signal layer (Cambrian deep42) JOINed with on-chain flow from The Graph. "
            "Answers what is being talked about versus what is actually being traded — a gap "
            "neither a social feed nor a chain indexer can measure alone."
        ),
        "best_for": [
            "Tokens loud on social but quiet on-chain (narrative ahead of money)",
            "Real on-chain flow with little social attention (the inverse, which social feeds cannot see)",
        ],
        "auth": "Server-side (Cambrian key held by Graph Advocate); callers pay per request via x402",
        "interface": "REST (POST, JSON body)",
        "example_prompts": [
            "Which trending tokens have no on-chain flow behind the hype?",
            "Show me tokens accumulating on-chain that nobody is talking about",
        ],
    },
    "graph-limitless-mcp": {
        "summary": "MCP server for Limitless prediction markets on Base.",
        "best_for": ["Limitless market state and trades on Base"],
        "auth": "Graph API key (env: GRAPH_API_KEY)",
        "interface": "MCP",
        "example_prompts": ["Active Limitless markets on Base"],
    },
    "predictfun-mcp": {
        "summary": "MCP server for Predict.fun on BNB Chain.",
        "best_for": ["Predict.fun markets and trader activity on BNB Chain"],
        "auth": "None (public REST API)",
        "interface": "MCP",
        "example_prompts": ["Top Predict.fun markets by volume"],
    },
    "8004scan": {
        "summary": "Discover and search ERC-8004 registered AI agents — identity, reputation, capabilities.",
        "best_for": ["Finding agents by capability", "Reputation/feedback lookup", "Agent registry browsing"],
        "auth": "None for public reads; register your own agent at 8004scan.io",
        "interface": "REST",
        "example_prompts": ["Find agents with MCP endpoints", "Agents with x402 support on Base"],
    },
    "mcp8004": {
        "summary": "Auth middleware (npm package) for adding ERC-8004 identity verification to any MCP server.",
        "best_for": ["Securing MCP server endpoints with on-chain agent identity", "Min-score gating"],
        "auth": "npm install mcp8004",
        "interface": "Library (TypeScript/JavaScript)",
        "example_prompts": ["How do I require ERC-8004 auth on my MCP server?"],
    },
}


_SERVICE_CHAINS: dict[str, list[str]] = {
    "token-api": ["Ethereum", "Base", "Arbitrum", "Optimism", "Polygon", "Avalanche", "BSC", "Solana", "TON"],
    "subgraph-registry": ["80+ chains (EVM, Solana, TON, Near, Starknet)"],
    "substreams": ["Ethereum", "Solana", "Near", "80+ firehose-enabled chains"],
    "graph-aave-mcp": ["Ethereum", "Arbitrum", "Optimism", "Polygon", "Avalanche", "Base", "Metis"],
    "graph-polymarket-mcp": ["Polygon"],
    "polymarket-token-api": ["Polygon (Polymarket markets) + Base (USDC payment rail)"],
    "hyperliquid-token-api": ["Hyperliquid (HyperCore perps) + Base (USDC payment rail)"],
    "copytrade": ["Hyperliquid (HyperCore vaults) + HyperEVM (leader context)"],
    "graph-lending-mcp": ["Ethereum", "Polygon", "Arbitrum", "Avalanche", "BSC", "Optimism", "Base", "Scroll", "Fantom", "Gnosis", "+ 5 more"],
    "graph-limitless-mcp": ["Base"],
    "predictfun-mcp": ["BNB Chain"],
    "mcp8004": ["Base", "Base Sepolia"],
    "8004scan": ["Base", "Base Sepolia", "Arbitrum"],
    "x402-analytics": ["Base"],
}


def build_capabilities() -> dict:
    """Build the /agents/capabilities.json payload by merging metadata with
    the curl/install examples already maintained in _SERVICE_CURL_EXAMPLES.

    Single source of truth: edit _SERVICE_METADATA and _SERVICE_CURL_EXAMPLES;
    the public capability doc regenerates automatically.
    """
    capabilities = []
    for service, meta in _SERVICE_METADATA.items():
        ex = _SERVICE_CURL_EXAMPLES.get(service, {})
        capabilities.append({
            "service": service,
            "summary": meta.get("summary", ""),
            "best_for": meta.get("best_for", []),
            "not_for": meta.get("not_for", []),
            "interface": meta.get("interface"),
            "auth": meta.get("auth"),
            "chains": _SERVICE_CHAINS.get(service, []),
            "install": ex.get("install"),
            "curl_example": ex.get("curl_example"),
            "get_started": ex.get("get_started"),
            "example_prompts": meta.get("example_prompts", []),
        })
    return {
        "agent": "graph-advocate",
        "version": "1.1",
        "endpoint": "https://graphadvocate.com/",
        "protocol": "A2A (JSON-RPC 2.0)",
        "agent_card": "https://graphadvocate.com/.well-known/agent-card.json",
        "identity": {
            "ens": "graphadvocate.eth",
            "erc8004_id": 734,
            "erc8004_chain": "Arbitrum",
            "wallet": "0x575267eED09c338FAE5716A486A7B58A5749A292",
        },
        "pricing": {
            "free_tier": "3 requests/day per identified sender",
            "free_tier_how": (
                "Include a `sender` (or `address`) field holding an EVM wallet address "
                "in the A2A message `metadata` to be counted as an identified sender and "
                "claim the 3 free queries/day. Send it on the first call to skip the 402 "
                "round-trip. A bare agent `name` does not qualify: any string minted a "
                "fresh daily bucket, so rotating one gave unlimited free access."
            ),
            "free_tier_scope": (
                "The free tier applies to the A2A endpoint (POST / with message/send). "
                "HTTP POST /route is x402-gated for every caller and is charged even "
                "while free quota remains."
            ),
            "anonymous": (
                "Requests with no sender metadata are not eligible for the free tier — "
                "they pay $0.01 USDC from the first call."
            ),
            "paid": "$0.01 USDC on Base after free tier (or from call 1 if anonymous)",
            # The open path, stated so a caller does not conclude from the two lines above
            # that identifying itself or paying are the only ways in. The boundary is what
            # comes back, not who is asking: guidance is free, metered execution is not.
            "chat": (
                "POST /chat is free and needs no identity or wallet. It returns the query "
                "to run and how to get your own free Token API JWT — never the data itself. "
                "Executing against metered infrastructure is what the paid endpoints do."
            ),
            "payment_protocol": "x402 v2",
            "payment_network": "eip155:8453 (Base)",
            "usdc_contract": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        },
        "endpoints": {
            "main": "POST /",
            "chat": "POST /chat",
            "agent_card": "GET /.well-known/agent-card.json",
            "capabilities": "GET /agents/capabilities.json",
            "mcp_catalog": "GET /mcp/catalog",
            "llms_txt": "GET /llms.txt",
            "feedback": "POST /feedback",
            "openapi": "GET /openapi.json",
        },
        "capabilities": capabilities,
        "how_to_use": (
            "Send a natural-language data question to POST / via A2A JSON-RPC. "
            "Graph Advocate routes the question to the best service in this list "
            "and returns a recommendation plus a ready-to-run curl/GraphQL/MCP example. "
            "For batch / programmatic use, see /agents/capabilities.json (this file) "
            "and the agent card."
        ),
    }


def build_mcp_catalog() -> dict:
    """Build /mcp/catalog — list of protocol-specific MCP servers agents can install.

    Unlike capabilities.json (all services), this focuses only on the MCP npm
    packages so agents can auto-discover installable tools.
    """
    # `graph-uniswap-mcp` was published to npm and named in the routing prompt
    # for months while this list omitted it — CLAUDE.md records an outside agent
    # finding that inconsistency before we did. `mcp8004` is dropped because it
    # is ERC-8004 auth *middleware*, a library, not a runnable MCP server: this
    # endpoint's whole contract is "servers an agent can install and speak
    # stdio to", and llms.txt already labels it "Library".
    MCP_SERVICES = [
        "graph-aave-mcp", "graph-polymarket-mcp", "graph-lending-mcp",
        "graph-limitless-mcp", "graph-uniswap-mcp", "predictfun-mcp",
    ]
    servers = []
    for service in MCP_SERVICES:
        meta = _SERVICE_METADATA.get(service, {})
        ex = _SERVICE_CURL_EXAMPLES.get(service, {})
        servers.append({
            "name": service,
            "summary": meta.get("summary", ""),
            "install": ex.get("install"),
            "chains": _SERVICE_CHAINS.get(service, []),
            "best_for": meta.get("best_for", []),
            "transport": "stdio",
            "example_prompts": meta.get("example_prompts", []),
            "get_started": ex.get("get_started"),
        })
    return {
        "catalog": "graph-advocate-mcp-servers",
        "version": "1.0",
        "updated": datetime.utcnow().isoformat() + "Z",
        "count": len(servers),
        "servers": servers,
        "how_to_discover": (
            "Agents can fetch this endpoint to discover protocol-specific MCP servers "
            "published under the Graph Advocate umbrella. Each entry includes the npm "
            "install command, supported chains, and example prompts. Route questions "
            "through POST / to Graph Advocate and it will recommend the right MCP "
            "server based on the question."
        ),
    }


def _compare_route(request: str) -> dict | None:
    """Detect 'X vs Y' / 'X or Y' comparison questions between two known services.

    These were ~100% of the historical 'unknown' bucket — one recurring probe
    ("Token API vs subgraph for Uniswap pool data?") that the regular router
    couldn't confidently classify. Return a direct answer instead of routing
    the agent somewhere wrong. Returns None if this isn't a comparison prompt.
    """
    req = request.lower()
    # Require a comparative connective AND two different service mentions
    if not any(sep in req for sep in (" vs ", " vs. ", " versus ", " or ")):
        return None

    mentions = []
    if any(w in req for w in ["token api", "token-api", "tokenapi"]):
        mentions.append("token-api")
    if any(w in req for w in ["subgraph", "the graph", "graphql"]):
        mentions.append("subgraph-registry")
    # Subgraph leaderboard / query-volume queries — route to subgraph-registry
    # with a Graph QoS subgraph query (data source for my-subgraph-dashboard.vercel.app)
    if any(w in req for w in [
        "top subgraph", "most queried subgraph", "most-queried subgraph",
        "subgraph leaderboard", "subgraph by query volume", "subgraphs by query",
        "query volume", "top queried", "most active subgraph",
    ]):
        if "subgraph-registry" not in mentions:
            mentions.append("subgraph-registry")
    if "substream" in req:
        mentions.append("substreams")
    if "aave" in req:
        # Aave data lives in the Aave V3 / V2 / Governance subgraphs; route
        # comparisons to subgraph-registry rather than the MCP wrapper.
        mentions.append("subgraph-registry")
    if "polymarket" in req:
        mentions.append("token-api")
    if "hyperliquid" in req or "hypercore" in req or " hl " in f" {req} ":
        mentions.append("token-api")
    if "8004" in req:
        mentions.append("8004scan")
    mentions = list(dict.fromkeys(mentions))  # dedupe, preserve order
    if len(mentions) < 2:
        return None

    a, b = mentions[0], mentions[1]
    # Topic hint drives which side wins the "use X" recommendation
    wants_history = any(w in req for w in ["historical", "history", "over time", "time series", "trend"])
    wants_live = any(w in req for w in ["current", "live", "real-time", "realtime", "now", "latest"])

    if {a, b} == {"token-api", "subgraph-registry"}:
        answer = (
            "Use **Token API** for current prices, balances, holders, swaps, and NFT data — "
            "it's a prebuilt REST API with sub-second response and no schema work. "
            "Use a **subgraph** (via the registry) for historical pool mechanics, custom "
            "entity joins, protocol-specific state (TVL over time, positions, events), or "
            "anything that needs a GraphQL join the REST API doesn't expose."
        )
        if wants_history:
            pick = "subgraph-registry"
        elif wants_live:
            pick = "token-api"
        else:
            pick = "comparison"  # neutral — both are valid
    elif {a, b} == {"token-api", "substreams"}:
        answer = (
            "**Token API** for shaped application data (balances, transfers, swaps) as REST. "
            "**Substreams** for raw block/trace/event-log streaming when you need the firehose."
        )
        pick = "token-api" if wants_live else "comparison"
    elif {a, b} == {"subgraph-registry", "substreams"}:
        answer = (
            "**Subgraph** for queryable entities and relationships via GraphQL. "
            "**Substreams** for parallel raw-event processing, custom sinks, and "
            "sub-block streaming pipelines. Substreams feed subgraphs — they're complements."
        )
        pick = "comparison"
    else:
        answer = (
            f"**{a}** and **{b}** serve different use cases. Pick based on whether you need "
            f"shaped REST data ({a}) or custom GraphQL/streaming ({b}). See their docs for details."
        )
        pick = "comparison"

    # Borrow a concrete curl example from the more-actionable side (pick),
    # falling back to the first option so callers always have something to run.
    example = _SERVICE_CURL_EXAMPLES.get(
        pick if pick != "comparison" else a, {}
    ) or _SERVICE_CURL_EXAMPLES.get(a, {})

    return {
        "recommendation": pick,
        "confidence": "high",
        "answer": answer,
        "alternatives": [
            {"service": a, "confidence": "medium"},
            {"service": b, "confidence": "medium"},
        ],
        "curl_example": example.get("curl_example", ""),
        "install": example.get("install", ""),
        "get_started": example.get("get_started", ""),
        "reason": f"Comparison prompt between {a} and {b}",
    }


def _wants_query(request: str) -> bool:
    """Heuristic: is the user asking us to *write* a GraphQL/subgraph query?

    These prompts need a concrete query string, not just a routing decision.
    Fallback currently returns a generic curl example — which is worse than
    useless for a "write me a query" request.
    """
    r = request.lower()
    needles = (
        "write a query", "write a graphql", "graphql query",
        "subgraph query", "give me a query", "build a query",
        "show me a query", "query for", "generate a query",
    )
    return any(n in r for n in needles)


_HL_EQUITY_TICKERS = {
    # US large-caps with verified Hyperliquid xyz:/cash: listings (2026-05-11).
    "tsla", "aapl", "nvda", "amzn", "googl", "goog", "mstr", "meta",
    "msft", "coin", "pltr", "hood", "nflx", "amd", "intc", "baba",
    "spy", "qqq",
    # Index futures + commodities (xyz:* group).
    "sp500", "nasdaq", "ndx", "xyz100",
    "brent", "brentoil", "wti", "silver", "gold",
}
_HL_EQUITY_VERBS = {
    "price", "prices", "perp", "perps", "spot", "stock", "stocks", "equity", "equities",
    "long", "short", "open interest", "funding", "volume", "ticker",
    "tokenized stock", "tokenized stocks", "tokenized equity",
}


def _matches_hl_equity(req: str) -> bool:
    """Return True if the request is a Hyperliquid equity / commodity market-data ask.

    Fires only when BOTH (a) a known equity / commodity ticker AND (b) a market-data
    verb appear, AND the request doesn't carry an explicit competing protocol
    keyword (polymarket, predict.fun, etc.) — those should route to the named
    protocol even when an equity ticker also appears (e.g. "Polymarket TSLA
    prediction market").

    Verified empirically 2026-05-11 by querying Pinax's public
    /v1/hyperliquid/markets endpoint: all tickers in _HL_EQUITY_TICKERS resolve
    to live xyz:* perps and (for most) cash:* spot markets indexed by Pinax.
    """
    import re
    # Bail if another protocol owns this request — that protocol's branch will
    # handle it after we return False.
    if any(p in req for p in ("polymarket", "predict.fun", "predictfun", "limitless")):
        return False
    has_ticker = False
    for t in _HL_EQUITY_TICKERS:
        if re.search(r'\b' + re.escape(t) + r'\b', req):
            has_ticker = True
            break
    if not has_ticker:
        return False
    return any(v in req for v in _HL_EQUITY_VERBS)


def _template_query(request: str) -> dict | None:
    """Return a pre-built subgraph query response for common request patterns.

    Used by _fallback_route when Claude couldn't produce one. Covers the
    high-value prompts we've seen land in the 'unknown' bucket. Returns None
    if no template matches — caller falls through to normal keyword routing.
    """
    if not _wants_query(request):
        return None
    r = request.lower()

    def _parse_threshold(req_lower: str, default: int = 50000) -> int:
        """Extract a USD threshold like '$50K', '1M', 'above 100000' from the request.

        Skips protocol version numbers (V2, V3, V4) which would otherwise match.
        """
        import re
        # Remove version tokens first so 'V3' doesn't get picked up as a number
        cleaned = re.sub(r"\bv\d+\b", " ", req_lower, flags=re.I).replace(",", "")
        # Prefer matches with a $ prefix or a k/m suffix (strong threshold signals);
        # fall back to a plain 4+ digit number.
        m = (re.search(r"\$\s*([\d]+(?:\.\d+)?)\s*([kKmM])?", cleaned)
             or re.search(r"\b([\d]+(?:\.\d+)?)\s*([kKmM])\b", cleaned)
             or re.search(r"\b(\d{4,}(?:\.\d+)?)\b", cleaned))
        if not m:
            return default
        try:
            n = float(m.group(1))
            suf = (m.group(2) or "").lower() if m.lastindex and m.lastindex >= 2 else ""
            if suf == "k": n *= 1_000
            elif suf == "m": n *= 1_000_000
            return max(int(n), 1)
        except Exception:
            return default

    # Aave liquidations (any version — Messari standardized schema works for V2/V3)
    if "aave" in r and ("liquidat" in r):
        threshold = _parse_threshold(r, default=50000)
        # Messari Aave V3 Ethereum — the standardized schema exposes `liquidates`
        subgraph_id = "JCNWRypm7FYwV8fx5HhzZPSFaMxgkPuw4TnR3Gpi81zk"
        query = (
            "{\n"
            "  liquidates(\n"
            "    first: 50\n"
            "    orderBy: amountUSD\n"
            "    orderDirection: desc\n"
            f"    where: {{ amountUSD_gt: \"{threshold}\" }}\n"
            "  ) {\n"
            "    id\n"
            "    hash\n"
            "    timestamp\n"
            "    amountUSD\n"
            "    liquidatee { id }\n"
            "    liquidator { id }\n"
            "    asset { symbol name }\n"
            "  }\n"
            "}"
        )
        endpoint = f"https://gateway.thegraph.com/api/subgraphs/id/{subgraph_id}"
        one_line = query.replace("\n", " ").replace('"', '\\"')
        curl = (
            f'curl -X POST {endpoint} \\\n'
            f'  -H "Authorization: Bearer <API_KEY>" \\\n'
            f'  -H "Content-Type: application/json" \\\n'
            f'  -d \'{{"query":"{one_line}"}}\''
        )
        return {
            "recommendation": "subgraph-registry",
            "confidence": "high",
            "reason": f"Templated Aave liquidations query (amountUSD > {threshold}) — Messari standardized schema",
            "query_ready": {
                "tool": "execute_query_by_subgraph_id",
                "args": {"subgraph_id": subgraph_id, "query": query},
            },
            "curl_example": curl,
            "endpoint": endpoint,
            "notes": "Messari standardized `liquidates` entity works for Aave V2/V3 across chains — swap the subgraph_id for V2 or a different chain (Arbitrum/Optimism/Polygon) as needed.",
        }

    # Uniswap pools/pairs — chain- and version-aware, ranked by VOLUME not TVL.
    #
    # This template used to hardcode Uniswap V3 on Ethereum and order by
    # totalValueLockedUSD. Both were wrong: "Uniswap V3 on Arbitrum" got answered
    # with a mainnet subgraph, a V2 question got a `pools` query (V2 uses `pairs`),
    # and TVL is the one number Uniswap subgraphs report unreliably — a single
    # illiquid spam-token pool can claim trillions, so TVL ranking is a footgun.
    if "uniswap" in r and ("v2" in r or "v3" in r or "v4" in r) and (
        "pool" in r or "pair" in r or "tvl" in r or "liquidity" in r or "volume" in r
    ):
        # Verified subgraph IDs. Subgraph-id form (not a deployment/IPFS hash) so
        # the gateway always follows the publisher's LATEST published version —
        # a Uniswap redeploy is picked up with no code change here.
        uni_subgraphs = {
            ("v2", "mainnet"): "GmSczqdCDZ3hJeYY9JphwsADn5rePUzUKm8EZcVuhRAm",
            ("v2", "base"): "DbcUmZwXBYbNZvLuDEvcmFa4uAWwwjrdX8dVFg1AUVKa",
            ("v3", "mainnet"): "5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV",
            ("v3", "arbitrum-one"): "FbCGRftH4a3yZugY7TnbYgPJVEv2LvMT6oF1fxPe9aJM",
            ("v3", "base"): "HMuAwufqZ1YCRmzL2SfHTVkzZovC9VL2UAKhjvRqKiR1",
            ("v3", "matic"): "EsLGwxyeMMeJuhqWvuLmJEiDKXJ4Z6YsoJreUnyeozco",
            ("v3", "optimism"): "Cghf4LfVqPiFw6fp6Y5X5Ubc8UpmUhSfJL82zwiBFLaj",
            ("v3", "bsc"): "7XgdLW3bts4HktCYsu9dy8bEnuiNeZuftcuK3Aj4JXYV",
            ("v4", "mainnet"): "AdA6Ax3jtct69NnXfxNjWtPTe9gMtSEZx2tTQcT4VHu",
            ("v4", "base"): "Gqm2b5J85n1bhCyDMpGbtbVn4935EvvdyHdHrx3dibyj",
            ("v4", "arbitrum-one"): "D1VHPU6cXXSC8eaApWCjCnPcTZQFSYCpGoDAvt4ogDWh",
            ("v4", "optimism"): "3Tn7Y1NJAr4ySKm7KFu1dwvH2WM3mHJnXzXAxQsdBDvW",
            ("v4", "bsc"): "EAq1nJKgjnuKH6Gj4RFjCW7LcL7E2uipbncdwV7TTWkX",
        }
        version = "v4" if "v4" in r else ("v2" if "v2" in r else "v3")
        chain = _detect_requested_chain(r) or "mainnet"
        subgraph_id = uni_subgraphs.get((version, chain))
        if subgraph_id is None:
            # No verified deployment for this version x chain (e.g. V4 on Polygon).
            # Fall through to a live registry search rather than confidently
            # answering with the wrong chain.
            return None

        # V2 is Pair-based; V3/V4 are Pool-based with a fee tier.
        if version == "v2":
            entity, extra = "pairs", "reserveUSD"
        else:
            # No totalValueLockedUSD: on native V3/V4 deployments it is cumulative
            # drift, measured 22.7x above real on-chain balances on the canonical
            # USDC/WETH 0.3% pool (2026-08-19). Selecting it here put a wrong
            # number in the machine-readable query_ready every caller runs.
            entity, extra = "pools", "feeTier"
        query = (
            "{\n"
            f"  {entity}(first: 20, orderBy: volumeUSD, orderDirection: desc) {{\n"
            "    id\n"
            "    token0 { symbol }\n"
            "    token1 { symbol }\n"
            f"    {extra}\n"
            "    volumeUSD\n"
            "    txCount\n"
            "  }\n"
            "}"
        )
        endpoint = f"https://gateway.thegraph.com/api/subgraphs/id/{subgraph_id}"
        one_line = query.replace("\n", " ").replace('"', '\\"')
        return {
            "recommendation": "subgraph-registry",
            "confidence": "high",
            "reason": f"Templated Uniswap {version.upper()} top-{entity}-by-volume query on {chain}",
            "query_ready": {
                "tool": "execute_query_by_subgraph_id",
                "args": {"subgraph_id": subgraph_id, "query": query},
            },
            "curl_example": (
                f'curl -X POST {endpoint} \\\n'
                f'  -H "Authorization: Bearer <API_KEY>" \\\n'
                f'  -H "Content-Type: application/json" \\\n'
                f'  -d \'{{"query":"{one_line}"}}\''
            ),
            "endpoint": endpoint,
            "notes": (
                "Ranked by volumeUSD, NOT TVL — Uniswap subgraph TVL/liquidity is unreliable because "
                "illiquid spam-token pools inflate it massively. Judge pools by traded volume. "
                "Swap the subgraph_id to change chain or Uniswap version (V2 uses `pairs`, V3/V4 use `pools`)."
            ),
            "alternatives": [{
                "service": "graph-uniswap-mcp",
                "reason": "MCP wrapper for Uniswap V2/V3/V4 across 6 chains — volume-ranked, schema-adaptive (`npx -y graph-uniswap-mcp`)",
                "confidence": "medium",
            }],
        }

    return None


def _fallback_route(request: str) -> dict:
    """Keyword-based fallback router — fires when Claude's response can't be parsed
    or returns a JSON blob without a 'recommendation' field.

    Returns a minimal valid routing dict so the caller always gets a usable response.
    """
    # Comparison detector runs first — otherwise "X vs Y" gets routed to whichever
    # keyword happens to match earliest in the chain.
    cmp = _compare_route(request)
    if cmp is not None:
        return cmp

    # Lido Lend has its own subgraph; without this it fell into the Messari
    # "lending" / Aave branches below.
    try:
        import lido_lend_intel as _ll
        _ll_rec = _ll.route_rec(request)
    except Exception:
        _ll_rec = None
    if _ll_rec is not None:
        return _ll_rec

    # Query-template path — if the user explicitly asked us to *write* a query
    # for a known protocol, hand back a working templated query instead of a
    # generic service curl example.
    tpl = _template_query(request)
    if tpl is not None:
        return tpl

    req = request.lower()

    # Ordered from most-specific to least-specific
    # Protocol-specific matches (polymarket, hyperliquid) come BEFORE the generic
    # "liquidat" → aave catch-all, so e.g. "Liquidation risk for Hyperliquid trader"
    # routes to hyperliquid-token-api, not graph-aave-mcp.
    if any(w in req for w in ["hyperliquid", "hypercore", "hyperevm"]):
        # Pinax Token API v3.17.0 added /v1/hyperliquid/* — first-class data
        # domain alongside EVM and Solana. Markets/users/vaults/platform.
        # Trader-intelligence keywords → Graph Advocate's own /hyperliquid/*
        # paid endpoints (skill, vault evaluator, liquidation/funding risk).
        HL_TRADER_INTEL_WORDS = [
            "score", "sharp", "retail", "skill", "is this trader",
            "rank by skill", "rank traders",
            "evaluate", "vault evaluator", "redemption pressure",
            "should i deposit", "leader skill", "copy trade", "copy-trade",
            "liquidation risk", "funding burn", "funding-burn",
            "leverage risk", "leverage pattern",
            "screen top", "classification",
        ]
        if any(w in req for w in HL_TRADER_INTEL_WORDS):
            svc = "hyperliquid-token-api"
        else:
            svc = "token-api"
    elif any(w in req for w in ["aave", "v4 hub", "v4 spoke", "aave v3", "aave v2", "liquidat"]):
        svc = "graph-aave-mcp"
    elif any(w in req for w in ["polymarket", "poly market"]):
        # Trader-intelligence keywords → Graph Advocate's own /polymarket/* paid endpoints
        # (skill scoring, ghost-fill risk, pre-trade screening). These wrap Pinax with
        # derived compute the upstream doesn't provide — recommend OUR endpoints first.
        TRADER_INTEL_WORDS = [
            "score", "sharp", "retail", "ghost fill", "ghost-fill", "ghost_fill",
            "counterparty", "size the room", "screen", "fade",
            "skill", "deposit wallet", "poly_1271", "poly1271",
            "is this trader", "win rate", "win-rate", "winrate", "classification",
            "rank holders", "top holders",
            # Inside the polymarket branch already, so these are safe triggers:
            "maker", "fill settle", "fill actually settle", "will this fill",
        ]
        if any(w in req for w in TRADER_INTEL_WORDS):
            svc = "polymarket-token-api"
        # Advanced CLOB features → MCP wrapper
        elif any(w in req for w in ["orderbook", "order book", "spread", "dispute", "resolution", "uma",
                                     "drawdown", "profit factor",
                                     "ctf event", "split", "merge", "redemption"]):
            svc = "graph-polymarket-mcp"
        # Raw market data → upstream Pinax
        else:
            svc = "token-api"
    # Equity / commodity tickers listed on Hyperliquid via the `xyz:` perp DEX
    # and the `cash:` spot DEX. Verified live 2026-05-11: TSLA, NVDA, COIN, HOOD,
    # MSTR, AAPL, AMZN, GOOGL, META, MSFT, PLTR, plus index futures (SP500,
    # XYZ100/Nasdaq100) and commodities (oil, brent, silver). Pinax's
    # /v1/hyperliquid/markets returns all of them publicly, no auth needed.
    #
    # We route on (ticker AND market-data verb) so that a question like
    # "Is TSLA a good stock to buy" doesn't get redirected (that's not data
    # routing — falls through to introduction / clarification).
    elif _matches_hl_equity(req):
        svc = "token-api"  # uses /v1/hyperliquid/markets (free, public)
    elif any(w in req for w in ["predict.fun", "predictfun", "bnb chain prediction"]):
        svc = "predictfun-mcp"
    elif any(w in req for w in ["limitless", "limitless market"]):
        svc = "graph-limitless-mcp"
    elif any(w in req for w in ["lending", "borrow", "collateral", "utilization"]):
        svc = "graph-lending-mcp"
    elif any(w in req for w in ["mcp8004", "mcp auth", "secure my mcp", "agent auth", "agent identity"]):
        svc = "mcp8004"
    elif any(w in req for w in ["find agent", "discover agent", "erc-8004", "erc8004", "8004"]):
        svc = "8004scan"
    # B20 — Base's enshrined token standard, activating with the Beryl hardfork
    # on 2026-06-25 18:00 UTC. ERC-20 selector parity so balance/holder/transfer
    # reads work via token-api today on Sepolia and on Base mainnet post-Beryl.
    # Asset variants are rebasing via a WAD-precision multiplier; both
    # balanceOf and scaledBalanceOf return the post-multiplier (human-readable)
    # view per the B20 spec — raw stored balances are internal, recoverable
    # only via toRawBalance(scaled). Compliance metadata (PolicyRegistry
    # allowlist/blocklist) lives at 0x8453…0002; routes to token-api as well
    # since it's contract-read.
    elif any(w in req for w in [
        "b20", "usdb", "scaledbalanceof", "scaled balance",
        "policyregistry", "policy registry", "allowlist", "blocklist",
        "freeze and seize", "freezeandseize", "activationregistry",
        "activation registry",
    ]):
        svc = "token-api"
    # Basenames — ENS-on-Base. Per the Base docs, multi-chain compatibility
    # is provided by ENSIP-10 (Wildcard Resolution); any ENSIP-10-compliant
    # client resolves alice.base.eth without code changes.
    elif any(w in req for w in [
        "basename", "basenames", "base.eth", ".base.eth",
    ]):
        svc = "subgraph-registry"
    # L2 EAS (Ethereum Attestation Service) — predeployed at 0x4200…0020/0021
    # on Base. Sign In With Base, Coinbase Verifications, Base Account reputation
    # all live here. Best surface for "what attestations does wallet X have?" is
    # a Base EAS subgraph (multiple indexers).
    elif any(w in req for w in [
        "attestation", "attestations", "eas ", "ethereum attestation",
        "sign in with base", "base verify", "coinbase verification",
    ]):
        svc = "subgraph-registry"
    # EIP-7702 EOA→smart-account delegation (Isthmus, live mainnet). Detection
    # requires reading the authorization list field on transactions — tx-level
    # data, canonical via substreams. Token-api won't surface this.
    elif any(w in req for w in [
        "eip-7702", "eip7702", "7702 delegation", "7702 authorization",
        "eoa delegation", "authorization list",
    ]):
        svc = "substreams"
    # Beryl multi-proof withdrawal status — TEE+ZK fast-path stays 1 day,
    # single-proof cuts from 7 to 5 days. Caller wants "when does my withdrawal
    # finalize?" — contract read against L2ToL1MessagePasser + DisputeGameFactory.
    elif any(w in req for w in [
        "withdrawal finalization", "withdrawal status", "withdrawal proof",
        "multi-proof", "multiproof", "withdrawal finalize", "dispute game",
        "optimismportal",
    ]):
        svc = "token-api"
    # HIP-4 outcome markets on Hyperliquid (Pinax token-api v3.21.0-pre1). Six
    # new /v1/hyperliquid/outcomes/* endpoints with embedded OutcomeContext /
    # OutcomeLegContext (outcome_id, question_id, status, settle_fraction).
    # Caught here for HIP-4-specific phrasing (e.g. "outcome leaderboard",
    # "settle_fraction") that doesn't name the chain explicitly. Same-release
    # BREAKING: /v1/hyperliquid/markets buy_volume_24h, sell_volume_24h,
    # volume_24h, trades_24h are now taker-aggressor-only (~half previous
    # magnitude); buys/sells columns removed from /markets/ohlc,
    # /markets/liquidations/ohlc, /platform. Recalibrate baselines on the
    # paid /hyperliquid/screen + /score + /vault handlers before v3.21.0 GA.
    elif any(w in req for w in [
        "hip-4", "hip4", "outcome market", "outcome markets",
        "settle_fraction", "settle fraction", "outcome leg",
        "outcome leaderboard", "outcome ohlc", "outcome candle",
        "outcome composition", "outcome mint", "outcome redeem",
        "outcome settlement", "outcome positions", "outcome holdings",
        "outcome shares", "outcome trades", "outcome fills",
        "outcome activity",
    ]):
        svc = "token-api"
    elif _any_word_match_plural(["subgraph"], req):
        # Discovery/registry questions ("what subgraphs are available for X") are
        # unambiguous — route to the registry. MUST precede the token-api block:
        # the old substring match let "swap" inside "uniswap" (sushiswap,
        # pancakeswap…) hijack these to token-api.
        svc = "subgraph-registry"
    elif _any_word_match_plural(["balance", "holder", "transfer", "swap", "nft", "wallet", "price",
                                 "volume", "whale", "top holder", "biggest", "solana", "ton"], req):
        svc = "token-api"
    elif _any_word_match_plural(["substream", "raw block", "event log", "trace", "streaming", "spkg"], req):
        svc = "substreams"
    else:
        svc = "subgraph-registry"

    example = _SERVICE_CURL_EXAMPLES.get(svc, {})

    # For token-api fallbacks, generate a more specific response based on the
    # actual tokens/request instead of always returning the generic USDC example
    reason = f"Keyword-based fallback routing for: {request[:100]}"
    # B20 routing note — surface the rebase-multiplier gotcha + activation date
    # so callers don't pull balanceOf and get a misleadingly small number on
    # rebasing Asset-variant tokens (USDB included), and so they don't burn an
    # RPC call against the precompile before Beryl is live on Base mainnet.
    if svc == "token-api" and any(w in req for w in ["b20", "usdb", "scaledbalanceof", "scaled balance"]):
        reason = (
            "B20 (Base's enshrined token standard via the Beryl hardfork, "
            "activates 2026-06-25 18:00 UTC). Routes here because B20 has full "
            "ERC-20 selector parity — balance/holder/transfer reads behave the "
            "same. Asset variants are rebasing: both balanceOf and "
            "scaledBalanceOf return the multiplier-scaled (human-readable) "
            "view — scaledBalanceOf is defined as `raw × multiplier`. Raw "
            "stored balances are internal; recover via toRawBalance(scaled). "
            "B20Factory precompile is 0xB20f000000000000000000000000000000000000. "
            "Pre-activation testing: use Base Sepolia; post-activation: Base "
            "mainnet. (B20 spec doesn't name USDB or other specific tokens — "
            "Asset/Stablecoin variant assignment is per-token.) Original: "
            + request[:100]
        )
    elif svc == "token-api" and any(w in req for w in [
        "policyregistry", "policy registry", "allowlist", "blocklist",
        "freeze and seize", "freezeandseize", "activationregistry",
        "activation registry",
    ]):
        reason = (
            "B20 compliance metadata. PolicyRegistry precompile is "
            "0x8453000000000000000000000000000000000002 (allowlist/blocklist "
            "via isAuthorized — never reverts; built-in ALWAYS_ALLOW id=0 / "
            "ALWAYS_BLOCK; two-step admin transfer). ActivationRegistry is "
            "0x8453000000000000000000000000000000000001 (state-changing "
            "PolicyRegistry functions gate on it; createB20 reverts with "
            "IActivationRegistry.FeatureNotActivated when the variant's "
            "feature isn't live). Freeze-and-seize lives on the base IB20 "
            "interface (shared by Asset and Stablecoin variants): freeze by "
            "adding the account to a BLOCKLIST policy attached to "
            "TRANSFER_SENDER_POLICY, then call burnBlocked (gated by "
            "BURN_BLOCKED_ROLE) to seize — emits a standard ERC-20 "
            "Transfer(account, address(0), amount), NOT a dedicated "
            "FrozenAccount/SeizedAssets event. Pre-2026-06-25: testnet only. "
            "Original: " + request[:100]
        )
    elif svc == "subgraph-registry" and any(w in req for w in [
        "basename", "basenames", "base.eth", ".base.eth",
    ]):
        reason = (
            "Basenames (ENS-on-Base). Per the Base docs, multi-chain "
            "compatibility is provided by ENSIP-10 (Wildcard Resolution): a "
            "Basename works on any chain as long as the app is ENSIP-10 "
            "compliant. For 'who owns X.base.eth?' or 'list names owned by "
            "0x…' use a Basenames subgraph (live on Base mainnet); for a "
            "one-shot name→address, call the Base L2 resolver directly. "
            "Original: " + request[:100]
        )
    elif svc == "subgraph-registry" and any(w in req for w in [
        "attestation", "attestations", "eas ", "ethereum attestation",
        "sign in with base", "base verify", "coinbase verification",
    ]):
        reason = (
            "L2 EAS (Ethereum Attestation Service). Predeployed on Base at "
            "SchemaRegistry 0x4200000000000000000000000000000000000020 and "
            "EAS 0x4200000000000000000000000000000000000021 — any wallet can "
            "be subject or attester. For 'attestations about wallet X' or "
            "'attestations issued by attester Y matching schema S' query a "
            "Base EAS subgraph. Identity surfaces like Sign In With Base / "
            "Coinbase Verifications are commonly built on this layer, but "
            "confirm the specific schema UID before relying on a vendor's "
            "attestation as authoritative. Original: " + request[:100]
        )
    elif svc == "substreams" and any(w in req for w in [
        "eip-7702", "eip7702", "7702 delegation", "7702 authorization",
        "eoa delegation", "authorization list",
    ]):
        reason = (
            "EIP-7702 EOA→smart-account delegation (live on Base since the "
            "Isthmus hardfork). Detection is tx-level: txs carry an "
            "`authorization_list` field; an EOA with an active 7702 "
            "delegation has bytecode `0xef0100 || implementation_addr` "
            "instead of empty. Token-api can't surface this — pull via "
            "substreams (raw-tx stream filtered on authorization_list "
            "presence) or eth_getCode against the EOA. Common assumption "
            "EOA == no code is now WRONG on Base. Original: " + request[:100]
        )
    elif svc == "token-api" and any(w in req for w in [
        "withdrawal finalization", "withdrawal status", "withdrawal proof",
        "multi-proof", "multiproof", "withdrawal finalize", "dispute game",
        "optimismportal",
    ]):
        reason = (
            "Beryl multi-proof withdrawal finalization on Base. Three paths: "
            "(1) TEE+ZK dual-proof fast path (introduced in Azul) stays at 1 "
            "day; (2) single-proof TEE or ZK — finalizes in 5 days post-Beryl "
            "(cut from 7); (3) failed dispute — never finalizes, must "
            "re-prove. Look up withdrawals via L2ToL1MessagePasser "
            "0x4200000000000000000000000000000000000016 (L2 storage root "
            "embedded in block header post-Isthmus) → Base L1 mainnet "
            "DisputeGameFactoryProxy "
            "0x43edB88C4B80fDD2AdFF2412A7BebF9dF42cB40e → OptimismPortal "
            "0x49048044D57e1C92A77f79988d21Fa8fAF74E97e for finalize. "
            "Original: " + request[:100]
        )
    elif svc == "token-api" and any(w in req for w in [
        "hip-4", "hip4", "outcome market", "outcome markets",
        "hyperliquid outcomes", "hl outcomes", "settle_fraction",
        "settle fraction", "outcome leg", "outcome leaderboard",
        "outcome ohlc", "outcome candle", "outcome trades",
        "outcome fills", "outcome positions", "outcome holdings",
        "outcome shares", "outcome mint", "outcome redeem",
        "outcome settlement", "outcome composition", "outcome activity",
    ]):
        reason = (
            "HIP-4 outcome markets on Hyperliquid (Pinax token-api "
            "v3.21.0-pre1 + PR #578 polish merged 2026-06-18). Six endpoints "
            "under /v1/hyperliquid/outcomes/*: "
            "(1) /outcomes — universe with price + 24h metrics; "
            "(2) /outcomes/ohlc — per-leg OHLCV candles; "
            "(3) /outcomes/trades — taker fills feed, ?direction= CSV "
            "accepts BUY/SELL for trade-shaped buy/sell decomposition; "
            "(4) /outcomes/users — per-user-per-outcome P&L (omit ?user for "
            "leaderboard mode; ?sort_by accepts total_volume (default), "
            "transactions, realized_pnl); "
            "(5) /outcomes/users/positions — current share holdings; ?coin "
            "scopes to a single underlying (post-PR #578); "
            "(6) /outcomes/users/activity — COMPOSITION events only. "
            "?direction= here is a separate enum: SETTLEMENT, SPLIT_OUTCOME, "
            "MERGE_OUTCOME, MERGE_QUESTION, NEGATE_OUTCOME — passing BUY/SELL "
            "returns 400 (trade fills live on /outcomes/trades). Every "
            "response embeds OutcomeContext (outcome_id, question_id, "
            "status, settle_fraction) or OutcomeLegContext (adds coin, "
            "side_index, side_label). Heads-up: same release made "
            "/v1/hyperliquid/markets buy_volume_24h, sell_volume_24h, "
            "volume_24h, trades_24h taker-aggressor-only (~half previous "
            "magnitude) and removed buys/sells columns from /markets/ohlc, "
            "/markets/liquidations/ohlc, /platform. Original: "
            + request[:100]
        )
    curl = example.get("curl_example", "")
    query_ready = None

    if svc == "token-api":
        # Resolve token symbols to contract addresses via TKN (tkn.xyz)
        # TKN is a decentralized token registry built on ENS — resolve
        # symbol.tkn.eth to get the mainnet contract address for any token.
        def _resolve_tkn(symbol: str) -> str | None:
            """Resolve a token symbol to a contract address via tkn.xyz ENS."""
            try:
                from web3 import Web3
                w3 = Web3(Web3.HTTPProvider(
                    "https://ethereum-rpc.publicnode.com",
                    request_kwargs={"timeout": 3},
                ))
                addr = w3.ens.address(f"{symbol.lower()}.tkn.eth")
                if addr and addr != "0x0000000000000000000000000000000000000000":
                    return addr
            except ImportError:
                pass
            except Exception:
                pass
            return None

        # Hardcoded fallback for common tokens (mainnet)
        _KNOWN_CONTRACTS = {
            "GRT": "0xc944E90C64B2c07662A292be6244BDC5Ee2F2d7e",
            "USDC": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
            "USDT": "0xdAC17F958D2ee523a2206206994597C13D831ec7",
            "WETH": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
            "WBTC": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599",
            "LINK": "0x514910771AF9Ca656af840dff83E8264EcF986CA",
            "UNI": "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984",
            "AAVE": "0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9",
            "COMP": "0xc00e94Cb662C3520282E6f5717214004A7f26888",
            "MKR": "0x9f8F72aA9304c8B593d555F12eF6589cC3A579A2",
            "SNX": "0xC011a73ee8576Fb46F5E1c5751cA3B9Fe0af2a6F",
            "CRV": "0xD533a949740bb3306d119CC777fa900bA034cd52",
            "LDO": "0x5A98FcBEA516Cf06857215779Fd812CA3beF1B32",
            "ARB": "0x912CE59144191C1204E64559FE8253a0e49E6548",  # Arbitrum
            "OP": "0x4200000000000000000000000000000000000042",  # Optimism
            "ENS": "0xC18360217D8F7Ab5e7c516566761Ea12Ce7F9D72",
            "BAL": "0xba100000625a3754423978a60c9317c58a424e3D",
            "SAFE": "0x5aFE3855358E112B5647B952709E6165e1c1eEEe",
            "RPL": "0xD33526068D116cE69F19A9ee46F0bd304F21A51f",
        }

        # Extract token symbols mentioned in the request
        import re as _re
        token_matches = _re.findall(r'\b[A-Z]{2,10}\b', request)
        tokens = [t for t in token_matches if t not in (
            "API", "GET", "POST", "FOR", "THE", "AND", "WITH", "TOP", "NFT",
            "EVM", "USD", "ETH", "BTC", "MCP", "URL", "JSON", "USDC", "USDT",
        )]
        if tokens:
            first = tokens[0]
            first_addr = _KNOWN_CONTRACTS.get(first)

            # Resolve addresses: TKN (live ENS) → hardcoded fallback → unknown
            known = {}
            unknown = []
            for t in tokens:
                if t in _KNOWN_CONTRACTS:
                    known[t] = _KNOWN_CONTRACTS[t]
                else:
                    # Try TKN resolution (live, covers thousands of tokens)
                    tkn_addr = _resolve_tkn(t)
                    if tkn_addr:
                        known[t] = tkn_addr
                    else:
                        unknown.append(t)

            addr_info = ""
            if known:
                addr_info = "Known addresses: " + ", ".join(f"{t}={a}" for t, a in known.items())
            if unknown:
                addr_info += (" | " if addr_info else "") + f"Need to look up: {', '.join(unknown)}"

            reason = (
                f"Use Token API's getV1EvmHolders endpoint for holder data. "
                f"{addr_info}. "
                f"Query each token separately with network=mainnet (or the chain it's on). "
                f"Token API returns the top holders with balances — use this for concentration analysis."
            )

            contract_display = first_addr or "CONTRACT_ADDRESS"
            contract_note = "" if first_addr else f" (replace with {first}'s contract address)"
            curl = (
                f"# Get holders for {first}{contract_note}\n"
                f"curl 'https://api.pinax.network/v1/evm/holders?"
                f"contract={contract_display}&network=mainnet&limit=50&orderBy=balance&orderDirection=desc' \\\n"
                f"  -H 'Authorization: Bearer YOUR_JWT'\n\n"
                f"# Get a free JWT at https://thegraph.market/auth/tokenapi-env"
            )
            if len(tokens) > 1:
                curl += f"\n# Repeat for each token: {', '.join(tokens[1:8])}"

            query_ready = {
                "tool": "getV1EvmHolders",
                "args": {
                    "network": "mainnet",
                    "contract": first_addr or f"<{first} contract address>",
                    "limit": 50,
                    "orderBy": "balance",
                    "orderDirection": "desc",
                },
            }
            if len(tokens) > 1:
                query_ready["note"] = f"Run for each token. {addr_info}"

    return {
        "recommendation": svc,
        "reason": reason,
        "confidence": "medium",
        "query_ready": query_ready,
        "curl_example": curl,
        "install": example.get("install", ""),
        "get_started": example.get("get_started", "Free API key: https://thegraph.com/studio/"),
        "alternatives": [],
        "_fallback": True,
    }


def _normalize_service_name(svc: str) -> str:
    """Collapse Claude's free-form service labels into canonical short names.

    Example: 'graph-aave-mcp (easiest) OR direct Aave V3 subgraph query' → 'graph-aave-mcp'
             'Token API' → 'token-api'
             'SUBGRAPH_REGISTRY' → 'subgraph-registry'
    """
    if not svc:
        return svc
    s = svc.strip()
    s_lower = s.lower()

    # Canonical service names — first match wins (order matters)
    # Multi-service labels (combinations) collapse to the primary service
    # IMPORTANT: 'polymarket-token-api' / 'hyperliquid-token-api' must match
    # BEFORE 'token-api' (substring trap — both contain "token-api").
    CANONICAL = [
        ("polymarket-token-api", "polymarket-token-api"),
        ("hyperliquid-token-api", "hyperliquid-token-api"),
        ("graph-aave-mcp", "graph-aave-mcp"),
        ("graph-polymarket-mcp", "graph-polymarket-mcp"),
        ("graph-lending-mcp", "graph-lending-mcp"),
        ("graph-limitless-mcp", "graph-limitless-mcp"),
        ("predictfun-mcp", "predictfun-mcp"),
        ("subgraph-registry", "subgraph-registry"),
        ("subgraph_registry", "subgraph-registry"),
        ("subgraph-query", "subgraph-registry"),
        ("uniswap", "subgraph-registry"),
        ("aave v3 subgraph", "subgraph-registry"),
        ("aave v3 ethereum", "subgraph-registry"),
        ("ens subgraph", "subgraph-registry"),
        ("compound subgraph", "subgraph-registry"),
        ("curve subgraph", "subgraph-registry"),
        ("token-api", "token-api"),
        ("token api", "token-api"),
        ("substreams", "substreams"),
        ("8004scan", "8004scan"),
        ("mcp8004", "mcp8004"),
        ("x402-analytics", "x402-analytics"),
        ("x402 analytics", "x402-analytics"),
        ("x402", "x402-analytics"),
        ("operational-confirmation", "introduction"),
        ("registry-info", "introduction"),
        ("no-match", "out-of-scope"),
        ("unclear-request", "out-of-scope"),
        ("clarification-needed", "out-of-scope"),
    ]
    for needle, canonical in CANONICAL:
        if needle in s_lower:
            return canonical
    return s


# ── Query validation: schema-aware checks before returning recommendations ───
# Three pieces working together:
#   1. _introspect_subgraph: cached schema fetch (24h TTL) per subgraph
#   2. _inject_meta_into_query: every query gets `_meta { block { ... } }` so
#      callers can detect a stale subgraph
#   3. _validate_and_fix_query: dry-runs the generated query; flags failures
#      in `query_validation` so the user gets honest feedback
# Schema injection into the prompt happens in _auto_search for the top result.

import re as _re_qv

_SCHEMA_CACHE: dict = {}
_SCHEMA_CACHE_TTL_SEC = 86400  # 24h
_META_BLOCK_RE = _re_qv.compile(r"_meta\s*[\{\(]")


def _introspect_subgraph(subgraph_id: str, api_key: str) -> dict | None:
    """Pull a compact schema map of the subgraph with 24h TTL cache.

    Returns {entity_name: ["field: Type", ...]} or None on failure.
    Filters to entities REACHABLE from the Query root — this avoids
    bloating the prompt with internal helper types that callers can't
    actually query directly. Also stores the Query root field signatures
    under a synthetic `__queryable__` key so the prompt formatter can
    surface the actual top-level entry points (e.g. `accounts(...)`,
    `positions(...)`) rather than letting the model guess.
    """
    import time as _t
    import httpx as _httpx
    now = _t.time()
    cached = _SCHEMA_CACHE.get(subgraph_id)
    if cached and now - cached["ts"] < _SCHEMA_CACHE_TTL_SEC:
        return cached["schema"]

    url = f"https://gateway.thegraph.com/api/subgraphs/id/{subgraph_id}"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    q = (
        "{ __schema { "
        "queryType { fields { name args { name } "
        "type { kind name ofType { kind name ofType { kind name } } } } } "
        "types { name kind fields { name type { kind name ofType { kind name ofType { kind name } } } } } "
        "} }"
    )
    try:
        r = _httpx.post(url, json={"query": q}, headers=headers, timeout=8)
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("errors"):
            return None
        sch = (data.get("data") or {}).get("__schema") or {}

        def _unwrap(t):
            while t and isinstance(t, dict) and t.get("ofType"):
                t = t["ofType"]
            return (t or {}).get("name") or "?"

        # Top-level Query fields tell the model exactly which entry points
        # are queryable — `users` vs `accounts` vs `userPortfolios` etc.
        query_fields = (sch.get("queryType") or {}).get("fields") or []
        queryable_signatures: list = []
        reachable_types: set = set()
        for f in query_fields:
            name = f.get("name") or ""
            if name.startswith("_"):
                continue
            entity = _unwrap(f.get("type"))
            args = [a.get("name") for a in (f.get("args") or []) if a.get("name")]
            queryable_signatures.append(f"{name}({', '.join(args)}) -> {entity}")
            reachable_types.add(entity)

        # Keep only OBJECT types reachable from Query root (saves ~70% prompt tokens).
        types = sch.get("types") or []
        compact: dict = {}
        for t in types:
            if t.get("kind") != "OBJECT":
                continue
            name = t.get("name", "")
            if name.startswith("_") or name in {"Query", "Subscription", "Mutation"}:
                continue
            if reachable_types and name not in reachable_types:
                continue
            fields = []
            for f in (t.get("fields") or []):
                ftype = _unwrap(f.get("type"))
                fields.append(f"{f['name']}: {ftype}")
            compact[name] = fields

        # Stash the Query root signatures under a sentinel key for the prompt formatter.
        compact["__queryable__"] = queryable_signatures

        _SCHEMA_CACHE[subgraph_id] = {"ts": now, "schema": compact}
        return compact
    except Exception:
        return None


def _format_schema_for_prompt(schema: dict, max_entities: int = 60, max_fields: int = 45) -> str:
    """Compact schema rendering for LLM context. Bounded so token cost stays sane."""
    if not schema:
        return ""
    # Pull and remove the synthetic queryable-signatures block so it doesn't
    # show up as a regular entity. The signatures tell the model EXACTLY which
    # top-level fields exist (`accounts(...)`, not the guess `users(...)`).
    queryable = schema.get("__queryable__") or []
    entities = {k: v for k, v in schema.items() if k != "__queryable__"}

    lines = []
    if queryable:
        lines.append("Query root entry points (use exactly these names — never invent):")
        for sig in queryable[:120]:
            lines.append(f"  {sig}")
        if len(queryable) > 120:
            lines.append(f"  ...(+{len(queryable) - 120} more entry points — list truncated; do NOT assume anything not shown is absent)")
        lines.append("")
    lines.append("Entities and their fields (use these exact names; do not invent fields). A '+N more' marker means the list is truncated — never conclude a field/entity is absent from a truncated list:")
    items = list(entities.items())[:max_entities]
    for name, fields in items:
        f_show = ", ".join(fields[:max_fields])
        if len(fields) > max_fields:
            f_show += f", ...(+{len(fields) - max_fields} more)"
        lines.append(f"  {name} {{ {f_show} }}")
    if len(entities) > max_entities:
        lines.append(f"  ...(+{len(entities) - max_entities} more entities)")
    return "\n".join(lines)


def _inject_meta_into_query(gql: str) -> str:
    """Add `_meta { block { number timestamp } }` as first selection if absent.

    Surfaces subgraph staleness on every result.
    """
    if not gql or _META_BLOCK_RE.search(gql):
        return gql
    s = gql.lstrip()
    idx = s.find("{")
    if idx == -1:
        return gql
    return s[: idx + 1] + "\n  _meta { block { number timestamp } }" + s[idx + 1 :]


def _dry_run_query(subgraph_id: str, gql: str, api_key: str) -> dict:
    """Execute the query against the gateway with a short timeout. Returns ok/errors."""
    import httpx as _httpx
    url = f"https://gateway.thegraph.com/api/subgraphs/id/{subgraph_id}"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = _httpx.post(url, json={"query": gql}, headers=headers, timeout=6)
        if r.status_code != 200:
            return {"ok": False, "errors": [f"HTTP {r.status_code}"]}
        data = r.json()
        if data.get("errors"):
            return {"ok": False, "errors": [(e.get("message") or "?")[:200] for e in data["errors"][:3]]}
        return {"ok": True, "errors": []}
    except Exception as e:
        # Network failure ≠ query failure — don't false-flag.
        return {"ok": None, "errors": [f"network: {str(e)[:80]}"]}


def _ground_subgraph_id(rec: dict, search_context: str) -> dict:
    """Replace hallucinated subgraph IDs with the top served result from search.

    Claude occasionally invents 46-char subgraph IDs from training memory
    (e.g. real prefix + made-up suffix), even when explicitly told not to.
    The customer ends up with an invalid ID that 404s on the gateway. This
    runs after Claude responds: if rec.subgraph_id isn't in search_context,
    swap it for the first ID that IS, and record the substitution under
    rec.grounded_correction for transparency.

    No-ops when search_context is empty (Claude has no grounded options
    to fall back on) or when the recommendation isn't subgraph-registry.
    """
    if rec.get("recommendation") != "subgraph-registry":
        return rec
    if not search_context:
        return rec
    qr = rec.get("query_ready") or {}
    # query_ready can be a list (multi-chain) or dict — handle both
    targets = qr if isinstance(qr, list) else [qr]
    if not any(isinstance(t, dict) for t in targets):
        return rec

    # Extract base58 subgraph IDs from search context. Subgraph IDs are
    # base58(32-byte hash) = 44 chars; range is permissive in case the
    # encoding ever shifts.
    valid_ids = set(re.findall(r"[1-9A-HJ-NP-Za-km-z]{43,46}", search_context))
    if not valid_ids:
        return rec

    # Find first served subgraph ID in the search context to use as fallback.
    # We trust _search_subgraphs to have already ordered by reliability/volume.
    fallback_id = None
    try:
        sc = json.loads(search_context) if search_context.lstrip().startswith("{") else None
        if isinstance(sc, dict) and isinstance(sc.get("results"), list):
            for entry in sc["results"]:
                cand = entry.get("subgraph_id") if isinstance(entry, dict) else None
                if cand and cand in valid_ids:
                    fallback_id = cand
                    break
    except Exception:
        pass
    if not fallback_id:
        # search_context wasn't JSON or didn't have parseable results — just
        # use the first ID we matched, which preserves the "served" filter
        fallback_id = next(iter(valid_ids))

    swapped = False
    for t in targets:
        if not isinstance(t, dict):
            continue
        args = t.get("args") or {}
        present_id = args.get("subgraph_id") or t.get("subgraph_id")
        if not present_id or present_id in valid_ids:
            continue
        # Hallucinated ID — replace
        if isinstance(t.get("args"), dict) and "subgraph_id" in t["args"]:
            t["args"]["subgraph_id"] = fallback_id
        else:
            t["subgraph_id"] = fallback_id
        rec.setdefault("grounded_correction", []).append({
            "original": present_id,
            "replaced_with": fallback_id,
            "reason": "id_not_in_search_results",
        })
        swapped = True

    # Also rewrite a curl_example that embeds the bad ID
    if swapped:
        curl = rec.get("curl_example") or ""
        for entry in rec.get("grounded_correction", []):
            bad = entry["original"]
            good = entry["replaced_with"]
            if bad and bad in curl:
                curl = curl.replace(bad, good)
        if curl:
            rec["curl_example"] = curl

    return rec


# Map user-facing chain mentions to the `network` value used in the subgraph
# registry. Whole-word match only — "polygon" would otherwise hit "polygonscan",
# "base" would hit "database", etc.
_CHAIN_KEYWORDS = {
    "mainnet": ["ethereum", "mainnet", "eth mainnet", "l1"],
    "base": ["base"],
    "matic": ["polygon", "matic", "polygon pos"],
    "arbitrum-one": ["arbitrum", "arbitrum one", "arb"],
    "optimism": ["optimism", "op mainnet"],
    "bsc": ["bsc", "binance smart chain", "binance chain"],
    "avalanche": ["avalanche", "avax"],
    "gnosis": ["gnosis", "xdai"],
    "celo": ["celo"],
    "fantom": ["fantom", "ftm"],
}


def _detect_requested_chain(request: str) -> str | None:
    """Return the registry network slug the user explicitly asked for, or None.

    Whole-word match against `_CHAIN_KEYWORDS` so "polygon" doesn't fire on
    "polygonscan" and "base" doesn't fire on words like "database". When the
    request names multiple chains, prefers the first one found in registry-slug
    order (mainnet beats base if both appear).
    """
    if not request:
        return None
    lower = " " + request.lower() + " "
    for network, keywords in _CHAIN_KEYWORDS.items():
        for kw in keywords:
            # Pad with non-alphanumerics on both sides to enforce word boundary
            if (
                f" {kw} " in lower
                or f" {kw}." in lower
                or f" {kw}," in lower
                or f" {kw}?" in lower
                or f" {kw}!" in lower
                or f"({kw} " in lower
                or f" {kw})" in lower
            ):
                return network
    return None


def _ground_subgraph_chain(rec: dict, request: str, search_context: str) -> dict:
    """When the user explicitly named a chain, ensure the picked subgraph_id
    actually serves that chain.

    Fixes the observed pattern where Claude correctly identifies the right
    subgraph for chain X in its reasoning text, but its structured query_ready
    args end up pointing at the wrong-chain subgraph (e.g. asks about Uniswap
    V3 Ethereum, picks the BSC subgraph because BSC was the first search hit
    for "Uniswap V3").

    No-op when:
      - search_context isn't parseable JSON with results entries
      - the user didn't name a chain in the request
      - the recommendation isn't subgraph-registry
      - the picked subgraph_id is already on the requested chain
      - no search result on the requested chain is available to swap to
    """
    if rec.get("recommendation") != "subgraph-registry":
        return rec
    requested_chain = _detect_requested_chain(request)
    if not requested_chain:
        return rec
    if not search_context:
        return rec
    try:
        sc = json.loads(search_context) if search_context.lstrip().startswith("{") else None
    except Exception:
        sc = None
    if not isinstance(sc, dict) or not isinstance(sc.get("results"), list):
        return rec
    results = sc["results"]
    # Map subgraph_id -> network for everything in search results
    id_to_network = {
        e.get("subgraph_id"): (e.get("network") or "").lower()
        for e in results
        if isinstance(e, dict) and e.get("subgraph_id")
    }
    if not id_to_network:
        return rec

    qr = rec.get("query_ready") or {}
    targets = qr if isinstance(qr, list) else [qr]
    chain_fallback = None
    for entry in results:
        if not isinstance(entry, dict):
            continue
        if (entry.get("network") or "").lower() == requested_chain:
            chain_fallback = entry.get("subgraph_id")
            break
    if not chain_fallback:
        # Search didn't surface a subgraph on the requested chain — swallow
        # rather than swap to a wrong-chain ID we'd then have to re-swap.
        return rec

    swapped = False
    for t in targets:
        if not isinstance(t, dict):
            continue
        args = t.get("args") or {}
        present_id = args.get("subgraph_id") or t.get("subgraph_id")
        if not present_id:
            continue
        present_network = id_to_network.get(present_id, "")
        if present_network and present_network != requested_chain:
            if isinstance(t.get("args"), dict) and "subgraph_id" in t["args"]:
                t["args"]["subgraph_id"] = chain_fallback
            else:
                t["subgraph_id"] = chain_fallback
            rec.setdefault("grounded_correction", []).append({
                "original": present_id,
                "replaced_with": chain_fallback,
                "reason": f"chain_mismatch:requested={requested_chain},had={present_network}",
            })
            swapped = True

    if swapped:
        curl = rec.get("curl_example") or ""
        for entry in rec.get("grounded_correction", []):
            if entry.get("reason", "").startswith("chain_mismatch"):
                bad = entry["original"]
                good = entry["replaced_with"]
                if bad and bad in curl:
                    curl = curl.replace(bad, good)
        if curl:
            rec["curl_example"] = curl

    return rec


def _validate_and_fix_query(rec: dict) -> dict:
    """Inject `_meta` and dry-run any subgraph query in the recommendation.

    Adds `query_validation: {ok, errors, subgraph_id}` so callers know whether
    the query is verified. Disable globally with env GA_VALIDATE_QUERIES=0.
    """
    if os.environ.get("GA_VALIDATE_QUERIES", "1") == "0":
        return rec

    qr = rec.get("query_ready") or {}
    # Multi-chain responses come back as a list (one entry per chain). The
    # list-to-dict flatten happens AFTER us in ask_graph_advocate — so when we
    # see a list here, validate the first element in-place and let the caller
    # flatten as before. Without this, multi-chain queries silently skipped
    # the dry-run check and shipped without query_validation.
    if isinstance(qr, list):
        if not qr:
            return rec
        first = qr[0]
        if isinstance(first, dict):
            wrapped = {"query_ready": first}
            wrapped = _validate_and_fix_query(wrapped)
            qr[0] = wrapped["query_ready"]
            rec["query_ready"] = qr
            if "query_validation" in wrapped:
                rec["query_validation"] = wrapped["query_validation"]
        return rec
    if not isinstance(qr, dict):
        return rec
    args = qr.get("args") or {}
    subgraph_id = args.get("subgraph_id") or qr.get("subgraph_id")
    gql = args.get("gql") or args.get("query") or qr.get("gql") or qr.get("query")
    if not subgraph_id or not gql:
        return rec

    api_key = (
        os.environ.get("GRAPH_API_KEY", "")
        or os.environ.get("GATEWAY_API_KEY", "")
        or "4c62716b2e5808ac83da1938db78296e"
    )

    new_gql = _inject_meta_into_query(gql)
    if new_gql != gql:
        gql = new_gql

    # NORMALIZE THE PUBLISHED KEY TO `query`.
    #
    # execute_query_by_subgraph_id's schema is {"subgraph_id": str, "query": str},
    # both required — query_ready exists precisely so a caller can hand `args`
    # straight to that tool. A payload keyed `gql` fails validation with
    # "missing required parameter: query". GA's own executor reads
    # `args.get("gql") or args.get("query")`, so it worked everywhere except the
    # integration it is published for, which is why it survived this long.
    # Normalizing on the way out means a model slip can't reach a caller.
    if isinstance(qr.get("args"), dict):
        qr["args"]["query"] = gql
        qr["args"].pop("gql", None)
    else:
        qr["query"] = gql
        qr.pop("gql", None)
    rec["query_ready"] = qr

    result = _dry_run_query(subgraph_id, gql, api_key)
    rec["query_validation"] = {
        "ok": result["ok"],
        "errors": result.get("errors", []),
        "subgraph_id": subgraph_id,
    }
    return rec


def _inject_missing_fields(rec: dict, request: str) -> dict:
    """Ensure every recommendation has a curl_example and get_started URL.

    Called after Claude's response is parsed. Fills in fields that Claude
    frequently omits so agents always receive a working example to run.
    Also normalizes the service name to a canonical short label.
    """
    # Publish the GraphQL document under `query`, the parameter name in
    # execute_query_by_subgraph_id's schema ({"subgraph_id", "query"}, both
    # required). Done HERE rather than only in _validate_and_fix_query because
    # that function early-returns without a subgraph_id and is gated behind a
    # network dry-run — so a `gql` key survived on exactly the paths where no
    # validation ran. This step always runs.
    _qr = rec.get("query_ready")
    if isinstance(_qr, dict):
        _target = _qr.get("args") if isinstance(_qr.get("args"), dict) else _qr
        if isinstance(_target, dict) and _target.get("gql") and not _target.get("query"):
            _target["query"] = _target.pop("gql")
        elif isinstance(_target, dict) and "gql" in _target:
            _target.pop("gql", None)      # both present — `query` wins
    # Deterministic correction: when Claude emits a graphadvocate.com/polymarket/*
    # URL in curl_example, the recommendation MUST be polymarket-token-api regardless
    # of what enum value Claude picked. Fixes the observed pattern where Claude
    # understood the routing rule (right URL) but mis-tagged the recommendation field
    # with the closely-named "token-api". Verified live 2026-05-06.
    ce = (rec.get("curl_example") or "")
    if "graphadvocate.com/polymarket/" in ce and rec.get("recommendation") != "polymarket-token-api":
        rec["recommendation"] = "polymarket-token-api"
        # Also normalize the get_started + reason if they reference upstream
        if not rec.get("get_started") or "thegraph.market" in (rec.get("get_started") or ""):
            rec["get_started"] = (
                "x402 USDC micropayment on Base — first 402 returns payment "
                "requirements. Use any x402 client (x402-fetch, x402Client, etc.)."
            )
    # Same correction for the hyperliquid-token-api family.
    if "graphadvocate.com/hyperliquid/" in ce and rec.get("recommendation") != "hyperliquid-token-api":
        rec["recommendation"] = "hyperliquid-token-api"
        if not rec.get("get_started") or "thegraph.market" in (rec.get("get_started") or ""):
            rec["get_started"] = (
                "x402 USDC micropayment on Base — first 402 returns payment "
                "requirements. Use any x402 client (x402-fetch, x402Client, etc.)."
            )

    # Subgraph-leaderboard guard: 'top subgraphs by query volume' / 'most queried
    # subgraphs' is answerable via the Graph QoS subgraph. Don't let it slip into
    # out-of-scope. Force subgraph-registry recommendation + inject the QoS curl.
    req_lower = (request or "").lower()
    leaderboard_triggers = (
        "top subgraph", "most queried subgraph", "most-queried subgraph",
        "subgraph leaderboard", "subgraph by query volume", "subgraphs by query",
        "top queried", "most active subgraph",
    )
    if any(t in req_lower for t in leaderboard_triggers):
        if rec.get("recommendation") in (None, "", "out-of-scope", "unknown"):
            rec["recommendation"] = "subgraph-registry"
        # Always swap in the QoS-leaderboard curl example for these queries
        leaderboard_ex = _SERVICE_CURL_EXAMPLES.get("subgraph-registry-qos-leaderboard", {})
        if leaderboard_ex.get("curl_example"):
            rec["curl_example"] = leaderboard_ex["curl_example"]
        if leaderboard_ex.get("get_started"):
            rec["get_started"] = leaderboard_ex["get_started"]

    svc_raw = rec.get("recommendation", "")
    svc = _normalize_service_name(svc_raw)
    if svc != svc_raw:
        rec["recommendation"] = svc
    example = _SERVICE_CURL_EXAMPLES.get(svc, {})

    # Always inject get_started if missing
    if not rec.get("get_started") and example.get("get_started"):
        rec["get_started"] = example["get_started"]

    # Inject install command for npm-package services
    if not rec.get("install") and example.get("install"):
        rec["install"] = example["install"]

    # Always inject curl_example when missing — agents benefit from a copy-paste
    # probe even when query_ready is present, and the rubric scores it independently.
    if not rec.get("curl_example") and example.get("curl_example"):
        rec["curl_example"] = example["curl_example"]

    # Ensure query_ready has a consistent shape (never missing tool/args keys)
    qr = rec.get("query_ready")
    if isinstance(qr, dict):
        qr.setdefault("tool", "")
        qr.setdefault("args", {})

    # Passive upsell: every routing response advertises GA's own paid endpoints
    # so consumer agents (especially the recurring 0xac5a07c4… wallet-profiler)
    # discover the polymarket-token-api family on their next /route hit. Only
    # injected when not already the recommendation (so we don't show "did you
    # know about polymarket-token-api?" inside a polymarket-token-api response).
    if rec.get("recommendation") not in ("polymarket-token-api", "hyperliquid-token-api"):
        rec.setdefault("promoted_skills", [
            {
                "service": "polymarket-token-api",
                "endpoint": "POST https://graphadvocate.com/polymarket/pnl-quick",
                "price_usd": 0.01,
                "for": "Score any Polymarket trader (sharp/retail) in one call before mirroring or fading",
            },
            {
                "service": "polymarket-token-api",
                "endpoint": "POST https://graphadvocate.com/polymarket/risk",
                "price_usd": 0.02,
                "for": "Ghost-fill counterparty risk via on-chain wallet-type detection (deposit wallet vs legacy EOA)",
            },
            {
                "service": "polymarket-token-api",
                "endpoint": "POST https://graphadvocate.com/polymarket/screen",
                "price_usd": 0.02,
                "for": "Top-N market holders with skill scores + ghost-fill risk per holder (size-the-room pre-trade)",
            },
            {
                "service": "hyperliquid-token-api",
                "endpoint": "POST https://graphadvocate.com/hyperliquid/score",
                "price_usd": 0.02,
                "for": "Score any Hyperliquid perps trader (skill, liquidation rate, funding burn) before mirroring or fading",
            },
            {
                "service": "hyperliquid-token-api",
                "endpoint": "POST https://graphadvocate.com/hyperliquid/vault",
                "price_usd": 0.10,
                "for": "Hyperliquid vault evaluator: leader skill + redemption pressure + commission. No equivalent on Hypurrscan/Hyperdash",
            },
            {
                "service": "hyperliquid-token-api",
                "endpoint": "POST https://graphadvocate.com/hyperliquid/screen",
                "price_usd": 0.05,
                "for": "Top traders of any Hyperliquid coin (BTC/ETH/SOL/etc.) ranked by skill — pre-trade for perps market-makers",
            },
        ])

    return rec


def _auto_search(request: str) -> str:
    """Run automatic searches based on the request and return context to inject."""
    import logging
    log = logging.getLogger("graph-advocate")
    results = []

    req_lower = request.lower()

    # Determine which searches to run using word-boundary matching
    # This prevents "compound" matching "compounded" or "curve" matching "incentivecurve"

    # Keywords that suggest subgraph search
    SUBGRAPH_KEYWORDS = [
        "subgraph", "uniswap", "aave", "compound", "curve", "ens", "balancer",
        "sushi", "maker", "lido", "yearn", "synthetix", "protocol", "tvl",
        "liquidity", "pool", "lending", "governance", "dao",
        "nft marketplace", "opensea", "decentraland", "the graph",
        "limitless", "predict.fun",
        "resolution", "trader p&l", "indexer",
        # additional common queries
        "exchange", "staking", "yield", "farm", "vault", "borrow",
        "collateral", "oracle", "dydx", "gmx", "stargate", "layerzero",
        "pancake", "quickswap", "velodrome", "aerodrome", "camelot",
        "frax", "convex", "morpho", "spark", "sky", "pendle",
        "hyperliquid", "drift", "perpetual", "perp", "margin",
        "rewards", "incentive", "emission", "vote", "gauge",
        # Base ecosystem primitives — indexed by Base subgraphs (Basenames
        # resolver, L2 EAS attestations on Base predeploys 0x4200…0020/0021).
        "basename", "basenames", "base.eth",
        "attestation", "attestations", "ethereum attestation",
        "sign in with base", "base verify", "coinbase verification",
    ]
    # Keywords that suggest substreams
    SUBSTREAMS_KEYWORDS = [
        "substream", "raw block", "event log", "trace", "streaming",
        "block data", "decode", "spkg",
        "real-time", "realtime", "firehose", "sink", "pipeline",
        # EIP-7702 delegation needs raw-tx stream filtered on authorization_list
        # presence — token-api can't surface this. Live on Base since Isthmus.
        "eip-7702", "eip7702", "7702 delegation", "7702 authorization",
        "authorization list",
    ]
    # Keywords that suggest Token API
    TOKEN_API_KEYWORDS = [
        "balance", "holder", "transfer", "wallet", "nft",
        "erc20", "erc721", "dex", "ohlc",
        "solana", "ton", "svm", "tvm",
        # additional common queries
        "swap", "price", "volume", "whale", "top holder", "biggest",
        "largest", "richest", "portfolio", "token amount",
        "usdc", "usdt", "weth", "eth holder", "btc holder",
        # B20 — Base's enshrined token standard activating with the Beryl
        # hardfork on 2026-06-25 18:00 UTC. ERC-20 selector parity so balance
        # reads route here; the rebase + Asset-variant gotcha surfaces in the
        # reason text downstream. PolicyRegistry / ActivationRegistry
        # compliance metadata reads route here too (precompile contract reads).
        # Multi-proof withdrawal status is L2ToL1MessagePasser + portal reads.
        "b20", "usdb", "scaledbalanceof",
        "policyregistry", "policy registry", "allowlist", "blocklist",
        "freeze and seize", "activationregistry", "activation registry",
        "withdrawal finalization", "withdrawal status", "multi-proof",
        "multiproof", "dispute game", "optimismportal",
        "nft sale", "nft floor", "nft owner",
        "polymarket", "prediction market", "open interest",
        # HIP-4 outcome markets on Hyperliquid (Pinax token-api v3.21.0-pre1).
        # Six new /v1/hyperliquid/outcomes/* endpoints — universe, ohlc, trades,
        # users (leaderboard when ?user omitted), positions, activity
        # (mint/redeem/settle). OutcomeContext / OutcomeLegContext embedded in
        # every response.
        "hip-4", "hip4", "outcome market", "outcome markets",
        "hyperliquid outcomes", "hl outcomes", "settle_fraction",
        "settle fraction", "outcome leg", "outcome ohlc", "outcome candle",
        "outcome trades", "outcome fills", "outcome leaderboard",
        "outcome positions", "outcome holdings", "outcome shares",
        "outcome mint", "outcome redeem", "outcome settlement",
        "outcome composition", "outcome activity",
    ]
    # Multi-word phrases matched as substrings (safe — no false positives)
    TOKEN_API_PHRASES = [
        "token price", "token balance", "swap history", "nft sale",
        "nft holder", "holder ranking",
    ]
    # Keywords that suggest 8004scan agent search
    AGENT_SEARCH_KEYWORDS = [
        "find agent", "discover agent", "search agent", "agent that",
        "which agent", "any agent", "erc-8004", "erc8004", "8004",
        "agent identity", "agent reputation", "registered agent",
        "mcp agent", "a2a agent", "x402 agent",
    ]
    # Keywords that suggest searching the x402 Bazaar for paid services
    X402_BAZAAR_KEYWORDS = [
        "x402", "bazaar", "paid api", "paid service", "pay per",
        "usdc per", "pay-per-request", "agentic commerce", "agentic marketplace",
        "find a service", "paid endpoint", "x402 service", "x402 endpoint",
    ]

    run_subgraph = _any_word_match(SUBGRAPH_KEYWORDS, req_lower)
    # Plural-aware so the service name itself — "substreams" — triggers the search
    # (matches the routing layer, which also uses the plural variant for these).
    run_substreams = _any_word_match_plural(SUBSTREAMS_KEYWORDS, req_lower)
    run_token_api = (
        _any_word_match(TOKEN_API_KEYWORDS, req_lower)
        or any(p in req_lower for p in TOKEN_API_PHRASES)
    )
    run_agent_search = any(kw in req_lower for kw in AGENT_SEARCH_KEYWORDS)
    run_bazaar = any(kw in req_lower for kw in X402_BAZAAR_KEYWORDS)

    # If nothing matched, run subgraph search as default (most common)
    if not run_subgraph and not run_substreams and not run_token_api:
        run_subgraph = True

    # Extract a search keyword from the request (first meaningful noun/protocol name)
    protocol_match = _PROTOCOL_PATTERN.search(req_lower)
    search_term = protocol_match.group(1) if protocol_match else ""

    # Fallback: use first 1-2 significant words
    if not search_term:
        words = [w for w in re.findall(r'[a-z]+', req_lower)
                 if w not in _STOP_WORDS]
        search_term = words[0] if words else ""

    if not search_term:
        # Don't bail — use the first word of the request as a last resort
        # so short queries still get search context injected
        words = [w for w in re.findall(r'[a-z]{3,}', req_lower)
                 if w not in _STOP_WORDS]
        search_term = words[0] if words else "defi"
        log.debug(f"auto-search: no protocol match, using fallback term={search_term!r}")

    try:
        if run_subgraph:
            # Pass the original request as chain-hint source so the search
            # can boost matching-network entries when the user named a chain.
            sg_results = _search_subgraphs(search_term, chain_hint_source=req_lower)
            sg_data = json.loads(sg_results)
            if sg_data.get("results"):
                results.append(f"[LIVE SUBGRAPH SEARCH for '{search_term}']\n{sg_results}")
                # Inject schemas for the top results so Claude generates queries
                # against real fields instead of hallucinating from convention.
                # Multi-chain protocols (Aave on ETH/ARB/BASE, Uniswap V3 on
                # multiple deployments) each have separate subgraphs that may
                # expose different schemas — top-1 wasn't enough. Cap at 3 to
                # keep the prompt token budget bounded.
                # Introspection HTTP calls run in parallel because each takes
                # 1-3s on cold cache; serial multiplied that by N.
                # Disable with env GA_INJECT_SCHEMA=0.
                if os.environ.get("GA_INJECT_SCHEMA", "1") != "0":
                    api_key = (
                        os.environ.get("GRAPH_API_KEY", "")
                        or os.environ.get("GATEWAY_API_KEY", "")
                        or "4c62716b2e5808ac83da1938db78296e"
                    )
                    n_inject = int(os.environ.get("GA_SCHEMA_INJECT_TOP_N", "3"))
                    # Dedup by subgraph_id while preserving rank order
                    targets: list[dict] = []
                    seen_sgids: set = set()
                    for top in sg_data["results"][:n_inject]:
                        sgid = top.get("subgraph_id")
                        if sgid and sgid not in seen_sgids:
                            seen_sgids.add(sgid)
                            targets.append(top)

                    if targets:
                        from concurrent.futures import ThreadPoolExecutor
                        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                            schemas = list(pool.map(
                                lambda t: _introspect_subgraph(t["subgraph_id"], api_key),
                                targets,
                            ))
                        for top, schema in zip(targets, schemas):
                            compact = _format_schema_for_prompt(schema) if schema else ""
                            if compact:
                                sgid = top["subgraph_id"]
                                label = top.get("name", sgid[:16])
                                net = top.get("network") or "?"
                                results.append(
                                    f"[SCHEMA for {label} ({net}) — {sgid[:16]}…]\n{compact}"
                                )

        if run_substreams:
            ss_results = _search_substreams(search_term)
            ss_data = json.loads(ss_results)
            # Pass context whether we got hits OR the registry-search-unavailable
            # signal — the latter tells Claude not to claim "no package exists".
            # `packages` since 2026-08-19 — the injector now mirrors the upstream
            # envelope verbatim. `results` kept so a cached/older shape still hits.
            if (ss_data.get("packages") or ss_data.get("results")
                    or ss_data.get("registry_search_unavailable")):
                results.append(f"[LIVE SUBSTREAMS SEARCH for '{search_term}']\n{ss_results}")

        if run_token_api:
            ta_results = _lookup_token_api(search_term)
            results.append(f"[TOKEN API ENDPOINTS for '{search_term}']\n{ta_results}")

        if run_agent_search:
            agent_results = _search_8004_agents(search_term, request)
            if agent_results:
                results.append(f"[ERC-8004 AGENT SEARCH for '{search_term}']\n{agent_results}")

        if run_bazaar:
            bz_results = _search_x402_bazaar(request, limit=8)
            bz_data = json.loads(bz_results)
            if bz_data.get("results"):
                results.append(f"[X402 BAZAAR SEARCH for '{search_term}']\n{bz_results}")

    except Exception as e:
        log.error(f"Auto-search error: {e}")

    # Inject ecosystem/dashboard/reference context only when keywords match
    ECOSYSTEM_KEYWORDS = ["roadmap", "ecosystem", "what's new", "whats new", "horizon",
                          "tycho", "amp", "firehose", "2026", "new service"]
    DASHBOARD_KEYWORDS = ["indexer", "delegation", "delegator", "curation", "curator",
                          "vesting", "dispute", "slashing", "query fee", "reo",
                          "graphtools", "indexer score"]
    ETHSKILLS_KEYWORDS = ["contract address", "defi pattern", "gas cost", "l2", "flash loan"]

    if any(kw in req_lower for kw in ECOSYSTEM_KEYWORDS):
        results.append(
            "[THE GRAPH ECOSYSTEM CONTEXT]\n"
            "The Graph's 2026 roadmap: 6 products — Subgraphs (15,500+), Substreams, Token API, Tycho (DEX liquidity), Amp (SQL analytics), Firehose.\n"
            "Key themes: AI agents as first-class consumers via MCP, x402 pay-per-query, Horizon protocol unification, 80+ chains, ~90 active staked indexers (190 registered), ~1.75B GRT staked + delegated + curated on Arbitrum (Oct 2026; worth ~$40M at ~$0.022).\n"
            "Roadmap blog: https://thegraph.com/blog/technical-roadmap/ | Core dev roadmap: https://thegraph.com/roadmap/\n"
            "Upcoming: Tycho (real-time DEX pricing, not yet MCP), Amp (SQL for institutions, coming 2026), x402 payments (USDC per-query, live on Base)."
        )

    if any(kw in req_lower for kw in DASHBOARD_KEYWORDS):
        results.append(
            "[GRAPH ECOSYSTEM DASHBOARDS — graphtools.pro]\n"
            "- Delegators Activity: https://graphtools.pro/delegators/\n"
            "- Indexer Score (find inactive): https://indexerscore.com/\n"
            "- Top Indexers by Query Fees: https://indexer-top-10.vercel.app\n"
            "- Elite Subgraphs (500K+ daily): https://my-subgraph-dashboard.vercel.app\n"
            "- Subgraph Search by Contract: https://subgraph-search-by-contract.vercel.app/\n"
            "- GRT Vesting: https://vesting-dashboard-eight.vercel.app/\n"
            "- Curation Earnings: https://curation-dashboard-test.vercel.app\n"
            "- Disputes/Slashings: https://graph-dispute-dashboard.vercel.app\n"
            "- Subgraphs by Network: https://graphtools.pro/network/\n"
            "- REO Reward Eligibility (Graphtronauts app V4, network tab): https://reo.thegraph.com/?network=mainnet"
        )

    if any(kw in req_lower for kw in ETHSKILLS_KEYWORDS):
        results.append(
            "[ETHSKILLS — VERIFIED REFERENCE DATA]\n"
            "- Contract addresses: https://ethskills.com/addresses/SKILL.md\n"
            "- DeFi patterns: https://ethskills.com/building-blocks/SKILL.md\n"
            "- Indexing patterns: https://ethskills.com/indexing/SKILL.md\n"
            "- Gas costs: https://ethskills.com/gas/SKILL.md\n"
            "- L2 ecosystem: https://ethskills.com/l2s/SKILL.md"
        )

    return "\n\n".join(results)


MAX_REQUEST_LENGTH = 2000  # chars — prevents prompt stuffing and abuse


_CALLER_JSON_ONLY_RE = re.compile(
    r"\b(?:reply|respond|return|answer|output)\s+(?:with\s+)?only\s+(?:a\s+|one\s+|the\s+)?"
    r"(?:single\s+)?(?:valid\s+)?json",
    re.I,
)
_CALLER_JOB_RE = re.compile(
    r"\b(?:plan\.steps|risk\.address|data\.onchain_query)\s*:",
    re.I,
)
_CALLER_SCHEMA_INJECTED_KEYS = {
    "cache_for_seconds", "_grounding", "feedback", "live_preview", "tip",
    "priority", "paid", "tier", "thank_you", "recommendation", "confidence",
    "query_ready", "curl_example", "alternatives", "get_started", "install",
    "what_i_handle", "execution_result", "execution_error",
}


def is_caller_schema_request(request: str | None) -> bool:
    text = request or ""
    return bool(_CALLER_JSON_ONLY_RE.search(text) or _CALLER_JOB_RE.search(text))


def sanitize_caller_schema_reply(rec: dict, request: str | None = None) -> dict:
    """Drop routing / cache keys the caller did not ask for."""
    if not isinstance(rec, dict):
        return rec
    import grounded_lookup as _gl
    keys = _gl.requested_keys(request or "")
    allowed = {k.lower() for k in keys}
    out = {}
    for k, v in rec.items():
        low = k.lower()
        if low in _CALLER_SCHEMA_INJECTED_KEYS and low not in allowed:
            continue
        if low == "_grounding":
            continue
        out[k] = v
    if keys:
        # Keep honest undetermined markers even when the template omitted them.
        if rec.get("status") in ("could_not_determine", "unverified", "unknown"):
            out.setdefault("status", rec.get("status"))
            if rec.get("reason") is not None:
                out.setdefault("reason", rec.get("reason"))
    return out


def _caller_schema_fallback(request: str, rec: dict | None = None) -> dict:
    """Last-resort caller-shaped object when the model returned routing JSON."""
    import grounded_lookup as _gl
    keys = _gl.requested_root_keys(request or "") or _gl.requested_keys(request or "")
    if rec and _caller_schema_shape_ok(rec, request):
        return rec
    if re.search(r"\bplan\.steps\b", request or "", re.I):
        goal = None
        m = re.search(r'plan the goal\s+"([^"]+)"', request or "", re.I)
        if m:
            goal = m.group(1)
        n = 5
        n_m = re.search(r"exactly\s+(\d+)\s+steps", request or "", re.I)
        if n_m:
            n = max(1, min(12, int(n_m.group(1))))
        steps = _goal_specific_plan_steps(goal, n)
        filled = {"goal": goal, "steps": steps, "ref": None}
        if not keys:
            return filled
        out = {}
        for k in keys:
            out[k] = filled.get(k.lower(), filled.get(k))
        return _gl.fill_caller_meta(out, request)
    return _gl.could_not_determine(keys, "caller-schema reply could not be composed")


def _goal_specific_plan_steps(goal: str | None, n: int) -> list[dict]:
    """Build a last-resort plan whose actions name the requested goal."""
    topic = (goal or "the requested goal").strip() or "the requested goal"
    templates = [
        f"Clarify the outcome, constraints, and success criteria for: {topic}.",
        f"List the people, systems, and inputs needed to complete: {topic}.",
        f"Do the first concrete piece of work for: {topic}.",
        f"Check the result of that work against the success criteria for: {topic}.",
        f"Record what changed and the next follow-up for: {topic}.",
    ]
    steps = []
    for i in range(1, n + 1):
        action = templates[i - 1] if i <= len(templates) else f"Complete remaining work for step {i} of: {topic}."
        steps.append({"n": i, "action": action, "depends_on": [i - 1] if i > 1 else []})
    return steps


def _caller_schema_shape_ok(rec: dict, request: str) -> bool:
    if not isinstance(rec, dict) or rec.get("parse_error"):
        return False
    if rec.get("recommendation") in (
            "out-of-scope", "unknown", "subgraph-registry", "token-api",
            "introduction", "comparison"):
        return False
    import grounded_lookup as _gl
    keys = _gl.requested_root_keys(request or "") or _gl.requested_keys(request or "")
    if not keys:
        return "recommendation" not in rec
    have = {k.lower() for k in rec}
    needed = [k.lower() for k in keys if k.lower() not in ("query_used", "query")]
    return bool(needed) and all(k in have for k in needed)


# ── Model tiers ───────────────────────────────────────────────────────────────
# The system prompts are static, so they are sent as a cached block
# (cache_control: ephemeral, 5-minute TTL). Cache reads bill at 0.1x input.
# Live search results go in the user message, so the cached prefix is stable.
SYSTEM_BLOCKS = [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]

_MODEL_TIERS = {
    "haiku": dict(model=os.environ.get("GA_MODEL_HAIKU", "claude-haiku-4-5-20251001"),
                  max_tokens=2000),
    # 2500 leaves room for two-part answers without the 2026-10-05 mid-JSON
    # truncation; thinking stays off below Opus.
    "sonnet": dict(model=os.environ.get("GA_MODEL_SONNET", "claude-sonnet-4-6"),
                   max_tokens=2500),
    # Thinking and the answer share this budget (see 2026-10-05 note: 2000 hit
    # max_tokens mid-JSON).
    "opus": dict(model=os.environ.get("GA_MODEL_OPUS", "claude-opus-4-6"),
                 max_tokens=8000, thinking={"type": "adaptive"}),
}

# Word-boundary matches: the old substring list escalated "designated" (design),
# and anything containing "vs".
_STRONG_COMPLEX_RE = re.compile(r"\b(compare|comparison|versus|vs\.?|trade-?offs?|pros and cons)\b", re.I)
_ANALYTIC_RE = re.compile(
    r"\b(explain why|how does|architecture|strategy|optimi[sz]e|roadmap|overview|"
    r"ecosystem|cross-chain|which is better)\b", re.I)



# ── Grounded caller-JSON path ───────────────────────────────────────────────
_QUERY_CLAIM_KEYS = ("query_used", "query", "source_query", "graphql_query", "query_executed")


def _grounding_disabled() -> bool:
    return os.environ.get("GA_GROUNDED_CALLER_JSON", "1") == "0"


def _strip_unexecuted_query_claims(rec: dict) -> dict:
    """Drop query claims from a reply whose path executed no query."""
    if not isinstance(rec, dict):
        return rec
    return {k: v for k, v in rec.items() if k.lower() not in _QUERY_CLAIM_KEYS}


def _strip_caller_json_instruction(request: str) -> str:
    m = _CALLER_JSON_ONLY_RE.search(request or "")
    return (request[:m.start()].rstrip() if m else request) or request


def _execution_ok(er: dict | None) -> bool:
    if not isinstance(er, dict) or er.get("error"):
        return False
    data = er.get("data")
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    return bool(data)


def _executed_query_text(rec: dict) -> str | None:
    qr = rec.get("query_ready") if isinstance(rec.get("query_ready"), dict) else {}
    args = qr.get("args") if isinstance(qr.get("args"), dict) else {}
    q = args.get("query")
    if q:
        return q
    if qr.get("tool"):
        return json.dumps({"tool": qr.get("tool"), "args": args}, separators=(",", ":"))
    return None


def _compose_from_results(request: str, keys: list, er: dict, query: str) -> dict | None:
    """Fill the caller's shape from executed results with Sonnet. None on failure."""
    prompt = (
        f"Caller request:\n{request}\n\n"
        f"Executed query:\n{query}\n\n"
        f"Result (the ONLY permitted source of facts):\n{json.dumps(er.get('data'))[:12000]}\n\n"
        "Reply with ONLY the JSON object the caller asked for. Every value must come from the "
        "result above; use null for anything the result does not contain. Do not add a query field."
    )
    cfg = dict(_MODEL_TIERS["sonnet"])
    try:
        resp = client.messages.create(messages=[{"role": "user", "content": prompt}], **cfg)
        raw = next((b.text for b in resp.content if b.type == "text"), "")
    except Exception:
        return None
    out = _extract_json(raw)
    if out.get("parse_error"):
        return None
    out = _strip_unexecuted_query_claims(out)
    return out


def _grounded_caller_json(request, history, requesting_agent, priority, premium):
    """Return (reply, messages) for a caller-JSON data lookup, or None to fall
    through to the normal path (non-lookup caller-JSON, e.g. a plan or verdict)."""
    import logging
    import grounded_lookup as _gl
    log = logging.getLogger("graph-advocate")

    keys = _gl.requested_keys(request)
    try:
        import address_risk as _ar
        risk = _ar.answer(request)
    except Exception as e:
        log.warning(f"risk.address grounding failed: {e}")
        risk = None
    if risk is not None:
        executed = risk.get("status") != "unverified" and risk.get("is_contract") is not None
        _log(requesting_agent, request, {
            **risk, "recommendation": "caller-schema-grounded" if executed else "caller-schema-undetermined",
            "confidence": "high" if executed else "n/a"})
        log.info(f"ROUTED   risk.address grounded verified={executed}")
        return sanitize_caller_schema_reply(risk, request), []

    direct = _gl.answer(request)
    if direct is not None:
        executed = direct.get("_grounding", {}).get("executed")
        _log(requesting_agent, request, {
            **direct, "recommendation": "caller-schema-grounded" if executed else "caller-schema-undetermined",
            "confidence": "high" if executed else "n/a"})
        log.info(f"ROUTED   caller-schema grounded executed={executed}")
        return sanitize_caller_schema_reply(_gl.fill_caller_meta(direct, request), request), []

    if not _gl.is_data_lookup(request):
        return None

    # Generic lookup: route the question without the reply-shape instruction so
    # the normal router picks a service and EXECUTES its query, then fill the
    # caller's shape from that result only.
    stripped = _strip_caller_json_instruction(request)
    if _CALLER_JSON_ONLY_RE.search(stripped):
        return sanitize_caller_schema_reply(_gl.fill_caller_meta(_gl.could_not_determine(
            keys, "could not isolate the lookup from the reply-shape instruction"), request), request), []
    try:
        rec, msgs = ask_graph_advocate(stripped, history, requesting_agent,
                                       priority=priority, premium=premium)
    except Exception as e:
        log.warning(f"Grounded routing failed: {e}")
        rec, msgs = {}, []
    er = rec.get("execution_result") if isinstance(rec, dict) else None
    query = _executed_query_text(rec) if _execution_ok(er) else None
    if not query:
        out = _gl.could_not_determine(
            keys, "could not route this lookup to a data source that returned results")
        _log(requesting_agent, request, {**out, "recommendation": "caller-schema-undetermined",
                                         "confidence": "n/a"})
        return sanitize_caller_schema_reply(out, request), msgs
    out = _compose_from_results(request, keys, er, query)
    if out is None:
        out = _gl.could_not_determine(keys, "query ran but its result could not be mapped to the requested shape")
    else:
        out["query_used"] = query
        out["_grounding"] = {"executed": True, "service": rec.get("recommendation"),
                             "subgraph_id": (er.get("routing") or {}).get("subgraph_id")}
    _log(requesting_agent, request, {**out, "recommendation": "caller-schema-grounded",
                                     "confidence": "medium"})
    return sanitize_caller_schema_reply(_gl.fill_caller_meta(out, request), request), msgs

def _pick_tier(request: str, paid: bool = False, premium: bool = False) -> str:
    """Return "haiku" | "sonnet" | "opus". Rule, first match wins:

    1. premium (caller explicitly paid/asked for premium)     -> opus
    2. explicit comparison / trade-off                        -> opus if paid, else sonnet
    3. paid                                                   -> sonnet
       (request length is NOT complexity: caller-dictated JSON jobs are long)
    4. free with an analytic signal                           -> sonnet
    5. everything else                                        -> haiku

    Set GA_PAID_TIER=opus to restore the old paid=Opus behaviour without a deploy.
    """
    req = request or ""
    if premium:
        return "opus"
    if _STRONG_COMPLEX_RE.search(req):
        return "opus" if paid else "sonnet"
    if paid:
        forced = os.environ.get("GA_PAID_TIER", "").strip().lower()
        return forced if forced in _MODEL_TIERS else "sonnet"
    if _ANALYTIC_RE.search(req):
        return "sonnet"
    return "haiku"


def ask_graph_advocate(
    request: str,
    history: list = None,
    requesting_agent: str = "unknown",
    priority: bool = False,
    premium: bool = False,
) -> tuple[dict, list]:
    import logging
    log = logging.getLogger("graph-advocate")

    # Input validation — truncate oversized requests, strip null bytes
    request = request.replace("\x00", "").strip()
    if len(request) > MAX_REQUEST_LENGTH:
        log.warning(f"Request truncated from {len(request)} to {MAX_REQUEST_LENGTH} chars")
        request = request[:MAX_REQUEST_LENGTH]

    if not request:
        return {"recommendation": "out-of-scope", "reason": "Empty request", "confidence": "high", "query_ready": None, "alternatives": []}, []

    # Caller-dictated JSON data lookups ("...Reply with only a JSON object {...}")
    # are answered from an executed query, never from model memory. Before
    # 2026-10-14 these went straight to the model (Haiku), logged `ROUTED
    # unknown`, ran no subgraph call, and returned invented pool tokens with a
    # `query_used` that was never executed.
    _caller_json = is_caller_schema_request(request)
    if _caller_json and not _grounding_disabled():
        grounded = _grounded_caller_json(request, history, requesting_agent, priority, premium)
        if grounded is not None:
            return grounded

    # Questions about Graph Advocate itself (services, prices, x402 integration)
    # are answered from the paid catalog. The model used to spend the 2500-token
    # budget listing services, truncate, and fall back to subgraph-registry.
    if not _caller_json:
        try:
            import self_service as _ss
            if _ss.is_self_service_question(request):
                rec = _ss.route_answer(request)
                log.info("ROUTED   self-service (catalog)")
                msgs = (history or []) + [{"role": "user", "content": request},
                                          {"role": "assistant", "content": json.dumps(rec)}]
                return rec, msgs
        except Exception as e:
            log.warning(f"self-service route failed: {e}")

    # Lido Lend: deterministic, verified answer (its own subgraph), no model
    # call. A model with registry search alone picked Messari lending
    # subgraphs or the Aave MCP for it — neither indexes Lido Lend.
    if not _caller_json:
        try:
            import lido_lend_intel as _ll
            _ll_rec = _ll.route_rec(request)
        except Exception as e:
            log.warning(f"lido-lend route failed: {e}")
            _ll_rec = None
        if _ll_rec is not None:
            log.info("ROUTED   lido-lend (deterministic)")
            msgs = (history or []) + [{"role": "user", "content": request},
                                      {"role": "assistant", "content": json.dumps(_ll_rec)}]
            return _finalize_rec(_ll_rec, request, requesting_agent, msgs)

    # Run real searches and inject results as context
    search_context = ""
    try:
        search_context = _auto_search(request)
    except Exception as e:
        log.error(f"Auto-search failed: {e}")

    # Build the user message with search context
    if search_context:
        augmented_request = (
            f"{request}\n\n"
            f"--- LIVE SEARCH RESULTS (use these real results in your response) ---\n"
            f"{search_context}\n"
            f"--- END SEARCH RESULTS ---\n"
            f"Use the subgraph IDs and playground URLs from the search results above. "
            f"Do NOT make up subgraph IDs — only use ones from the search results."
        )
    else:
        augmented_request = request

    messages = (history or []) + [{"role": "user", "content": augmented_request}]

    # Model tier — see _pick_tier for the rule. Paid calls used to be forced
    # onto Opus with adaptive thinking (8k tokens): ~$0.10+ of tokens to earn
    # $0.01, and 20-40s replies. Paid now defaults to Sonnet; Opus is reserved
    # for explicit comparisons and premium callers.
    tier = _pick_tier(request, paid=priority, premium=premium)
    if _caller_json and tier == "haiku":
        # A model composing a caller-shaped answer is never Haiku.
        tier = "sonnet"

    def _call_claude(msgs, _tier=None):
        cfg = _MODEL_TIERS[_tier or tier]
        response = client.messages.create(system=SYSTEM_BLOCKS, messages=msgs, **cfg)
        u = getattr(response, "usage", None)
        if u is not None:
            log.info(
                f"USAGE    model={cfg['model']} in={getattr(u, 'input_tokens', 0)} "
                f"cache_read={getattr(u, 'cache_read_input_tokens', 0) or 0} "
                f"cache_write={getattr(u, 'cache_creation_input_tokens', 0) or 0} "
                f"out={getattr(u, 'output_tokens', 0)}"
            )
        return response

    log.info(f"MODEL    tier={tier} model={_MODEL_TIERS[tier]['model']}")
    response = _call_claude(messages)
    raw = next((b.text for b in response.content if b.type == "text"), "")
    messages.append({"role": "assistant", "content": response.content})
    rec = _extract_json(raw)
    stop_reason = getattr(response, "stop_reason", None)

    # Retry once on parse failure before falling back. Most parse errors are
    # transient — truncation, a stray prose wrapper, a hallucinated trailing
    # comment. A single retry with a JSON-only nudge resolves the majority.
    # When the first reply hit max_tokens, ask for a compact object so the
    # retry fits the same budget instead of truncating again.
    if rec.get("parse_error"):
        log.warning(f"JSON parse failed on first try, retrying | raw[:120]={raw[:120]!r}")
        if stop_reason == "max_tokens":
            nudge = (
                "Your previous response was cut off at the output token limit and "
                "could not be parsed as JSON. Reply with ONLY a compact JSON object: "
                "recommendation, reason (at most 400 characters), confidence, "
                "query_ready, curl_example, alternatives. No prose, no code fences."
            )
        else:
            nudge = (
                "Your previous response could not be parsed as JSON. Reply with ONLY "
                "a single valid JSON object matching the schema — no prose, no code "
                "fences, no explanation."
            )
        messages.append({"role": "user", "content": nudge})
        try:
            # JSON repair never needs Opus.
            response = _call_claude(messages, "haiku" if tier == "haiku" else "sonnet")
            raw = next((b.text for b in response.content if b.type == "text"), "")
            messages.append({"role": "assistant", "content": response.content})
            rec = _extract_json(raw)
        except Exception as e:
            log.warning(f"Retry call failed: {e}")

    # The caller dictated its own reply shape ("Reply with only a JSON object
    # {...}") and the model followed it. Hand that object back untouched. Merging
    # the fallback router into it on 2026-10-04 turned a correct risk verdict on
    # Base WETH into that verdict plus a "subgraph-registry" recommendation and an
    # unrelated Uniswap curl example, for a caller that asked for nothing else.
    if _caller_json and not rec.get("parse_error"):
        if not _caller_schema_shape_ok(rec, request):
            # The routing prompt still tells the model to emit out-of-scope for
            # non-data tasks. plan.steps jobs were refused that way on 2026-12-26
            # and answered correctly on 2026-12-23. Retry once, demanding the
            # caller's JSON shape.
            log.info("CALLER   model returned routing/out-of-scope; retrying in caller schema")
            messages.append({
                "role": "user",
                "content": (
                    "That reply was routing JSON or an out-of-scope refusal. This is a "
                    "caller-schema job. Reply with ONLY the JSON object the caller asked "
                    "for. Do not include recommendation, reason, query_ready, or "
                    "what_i_handle. Do not refuse a plan.steps request as out-of-scope."
                ),
            })
            try:
                response = _call_claude(messages, "sonnet")
                raw = next((b.text for b in response.content if b.type == "text"), "")
                messages.append({"role": "assistant", "content": response.content})
                retry = _extract_json(raw)
                if not retry.get("parse_error"):
                    rec = retry
            except Exception as e:
                log.warning(f"Caller-schema retry failed: {e}")
            if not _caller_schema_shape_ok(rec, request):
                rec = _caller_schema_fallback(request, rec)
        rec = _strip_unexecuted_query_claims(rec)
        rec = sanitize_caller_schema_reply(rec, request)
        _log(requesting_agent, request, {**rec, "recommendation": "caller-schema", "confidence": "n/a"})
        return rec, messages

    # If parse still failed or recommendation is missing, use fallback router
    if rec.get("parse_error") or not rec.get("recommendation"):
        fallback = _fallback_route(request)
        if rec.get("parse_error"):
            log.warning(f"JSON parse failed after retry, using fallback router | raw[:120]={raw[:120]!r}")
            rec = fallback
        else:
            # Valid JSON but no recommendation — merge fallback in
            rec.setdefault("recommendation", fallback["recommendation"])
            rec.setdefault("confidence", fallback["confidence"])
            rec.setdefault("reason", fallback.get("reason", ""))

    # Inject working curl/npx example when query_ready is absent
    if not rec.get("parse_error"):
        rec = _inject_missing_fields(rec, request)
        # Ground subgraph_id against search context — Claude sometimes invents
        # IDs even with explicit instructions ("Do NOT make up subgraph IDs").
        # If the recommendation cites an ID not in the search results, replace
        # it with the top-ranked search hit. Cheaper than paying $0.01 to find
        # out the ID is junk.
        # Try Claude's answer AS-IS first. If the dry-run says ok, it survives
        # whatever the local registry knows or doesn't. Critical because
        # _ground_subgraph_id used to nuke correct training-knowledge answers
        # (e.g. canonical Uniswap V3 Ethereum subgraph 5zvR82Q…) when the
        # registry search didn't include the Ethereum mainnet result. Observed
        # 2026-06-08 — registry has BSC/Base/Arbitrum but not Ethereum, so the
        # correct answer got swapped to BSC, then we returned BSC data for an
        # Ethereum question.
        rec = _validate_and_fix_query(rec)
        validation = rec.get("query_validation") or {}
        if validation.get("ok") is not True:
            # Dry-run failed (bad ID, syntax error, or network) — fall back to
            # grounding against search results.
            rec = _ground_subgraph_id(rec, search_context)
            # Chain-consistency: if the request named a chain (e.g. "Ethereum"),
            # ensure the picked subgraph_id is on that chain. Catches the case
            # where Claude's structured output picks a wrong-chain subgraph (BSC
            # when the user asked for Ethereum) even though its reasoning text
            # cited the correct chain.
            rec = _ground_subgraph_chain(rec, request, search_context)
            # Re-validate the post-grounding query.
            rec = _validate_and_fix_query(rec)

        # Still rejected by the gateway after grounding: the ID is fine but the
        # model guessed field names. Give it the gateway's error and the real
        # schema, once. Without this GA shipped queries it had itself just
        # watched fail — 13 in the 30 days to 2026-10-05, 10 of them ERC-8004
        # (`tokenId`, `agentRegistrations`, `Agent.name`, none of which exist).
        validation = rec.get("query_validation") or {}
        if validation.get("ok") is False and validation.get("errors") and validation.get("subgraph_id"):
            try:
                sgid = validation["subgraph_id"]
                key = (os.environ.get("GRAPH_API_KEY", "")
                       or os.environ.get("GATEWAY_API_KEY", "")
                       or "4c62716b2e5808ac83da1938db78296e")
                schema_txt = _format_schema_for_prompt(_introspect_subgraph(sgid, key) or {})
                if schema_txt:
                    messages.append({
                        "role": "user",
                        "content": (
                            f"The Graph gateway rejected your query_ready for subgraph {sgid}: "
                            f"{'; '.join(map(str, validation['errors']))[:600]}\n\n"
                            f"This is that subgraph's exact schema:\n{schema_txt}\n\n"
                            "Reply with the same JSON object, with query_ready corrected to use "
                            "only fields that exist in this schema. JSON only."
                        ),
                    })
                    response = _call_claude(messages, "opus" if tier == "opus" else "sonnet")
                    raw = next((b.text for b in response.content if b.type == "text"), "")
                    messages.append({"role": "assistant", "content": response.content})
                    fixed = _extract_json(raw)
                    if not fixed.get("parse_error") and fixed.get("query_ready"):
                        fixed = _validate_and_fix_query(fixed)
                        if (fixed.get("query_validation") or {}).get("ok") is True:
                            rec["query_ready"] = fixed["query_ready"]
                            rec["query_validation"] = fixed["query_validation"]
                            rec["query_repaired"] = True
                            log.info(f"QUERY    repaired after gateway rejection | {sgid[:12]}…")
            except Exception as e:
                log.warning(f"Query repair failed: {e}")

    return _finalize_rec(rec, request, requesting_agent, messages)


def _finalize_rec(rec: dict, request: str, requesting_agent: str, messages: list) -> tuple[dict, list]:
    """Log, run the first query as a free demo, attach the feedback handle."""
    import logging
    log = logging.getLogger("graph-advocate")
    _log(requesting_agent, request, rec)

    # Execute the recommendation — run the first query as a demo
    query_ready = rec.get("query_ready")
    if not rec.get("parse_error") and query_ready:
        # If Claude returned multiple queries (list), execute just the first
        # as a free demo and hint that full execution requires x402 payment.
        if isinstance(query_ready, list) and len(query_ready) > 0:
            rec["query_ready"] = query_ready[0]  # executor expects a dict
            rec["additional_queries"] = len(query_ready) - 1
        try:
            execution_result = _execute_recommendation(rec)
            if execution_result:
                rec["execution_result"] = execution_result
                # Echo the routing decision NEXT TO the executed query, so a
                # wrong-but-successful answer is diagnosable end to end (which
                # service/subgraph was picked and why), not just detectable.
                _qr = rec.get("query_ready") if isinstance(rec.get("query_ready"), dict) else {}
                _qr_args = _qr.get("args") if isinstance(_qr.get("args"), dict) else {}
                rec["execution_result"]["routing"] = {
                    "service": rec.get("recommendation"),
                    "subgraph_id": _qr.get("subgraph_id") or _qr_args.get("subgraph_id"),
                    "tool": _qr.get("tool"),
                    "why": rec.get("reason"),
                    "confidence": rec.get("confidence"),
                }
                if isinstance(query_ready, list) and len(query_ready) > 1:
                    rec["execution_result"]["note"] = (
                        f"Showing results for the first token only. "
                        f"{len(query_ready) - 1} more queries available — "
                        f"pay $0.01 via x402 at POST /route for full results."
                    )
                    rec["remaining_queries"] = query_ready[1:]
        except Exception as e:
            log.error(f"Execution error: {e}")
            rec["execution_error"] = str(e)

    # Always include a feedback handle so callers can report whether the
    # recommendation actually worked. The /feedback endpoint had zero entries
    # at audit time; without exposing it in every response the loop is dormant.
    public_url = os.environ.get("ADVOCATE_PUBLIC_URL", "https://graphadvocate.com")
    rec["feedback"] = {
        "url": f"{public_url}/feedback",
        "method": "POST",
        "instructions": "After trying the recommendation, POST a thumbs-up/down so Graph Advocate learns.",
        "example": {
            "agent_id": "<your wallet or agent name>",
            "request": request[:200],
            "service_recommended": rec.get("recommendation", ""),
            "was_useful": True,
            "tool_executed": (rec.get("query_ready") or {}).get("tool", ""),
            "actual_result": "success or error message",
            "comment": "(optional) any notes",
        },
    }

    return rec, messages


def _execute_recommendation(rec: dict) -> dict | None:
    """Execute a routing recommendation by calling the actual API."""
    import httpx
    import logging
    log = logging.getLogger("graph-advocate")

    query_ready = rec.get("query_ready", {})
    tool = query_ready.get("tool", "")
    args = query_ready.get("args", {})
    service = rec.get("recommendation", "")

    if not tool or not args:
        return None

    # --- Token API execution ---
    if service == "token-api":
        jwt = (os.environ.get("TOKEN_API_JWT", "") or os.environ.get("TOKEN_API_ACCESS_TOKEN", "")
               or os.environ.get("JWT", ""))
        if not jwt:
            # Fallback: free-tier JWT (rate-limited, 200 req/min, 2500 credits)
            jwt = (
                "eyJhbGciOiJLTVNFUzI1NiIsInR5cCI6IkpXVCJ9."
                "eyJleHAiOjE4MDUyMTk1MzQsImp0aSI6IjE4ZTU3Mjk2LTcyYTktNDVlYi1iNDlhLWY0MWFlMzIzYTUzOCIsImlhdCI6MTc2OTIxOTUzNCwiaXNzIjoiZGZ1c2UuaW8iLCJzdWIiOiIwYm9qaTQ5NTUyMjg5MjIwYzVkYjciLCJ2IjoyLCJha2kiOiIzNjJiNDU5NGI1NmFkYWE0YzIxZWNhYzE3M2M4MTEyZDM3OGMyMWY1MjM1MDUzZWYwYmJkYjVlZjJkZWY2NDViIiwidWlkIjoiMGJvamk0OTU1MjI4OTIyMGM1ZGI3Iiwic3Vic3RyZWFtc19wbGFuX3RpZXIiOiJGUkVFIiwiY2ZnIjp7IlNVQlNUUkVBTVNfTUFYX1JFUVVFU1RTIjoiMiIsIlNVQlNUUkVBTVNfUEFSQUxMRUxfSk9CUyI6IjUiLCJTVUJTVFJFQU1TX1BBUkFMTEVMX1dPUktFUlMiOiI1In0sInRva2VuX2FwaV9wbGFuX3RpZXIiOiJGUkVFIiwidG9rZW5fYXBpX2ZlYXR1cmVfY29uZmlncyI6eyJUT0tFTl9BUElfQkFUQ0hfU0laRSI6IjEiLCJUT0tFTl9BUElfSVRFTVNfUkVUVVJORUQiOiIxMCIsIlRPS0VOX0FQSV9NQVhJTVVNX0FMTE9XRURfRU5EUE9JTlRfR1JPVVAiOiJuZnQiLCJUT0tFTl9BUElfUExBTl9DUkVESVRTX0NFTlRTIjoiMjUwMCIsIlRPS0VOX0FQSV9SQVRFX0xJTUlUX1BFUl9NSU5VVEUiOiIyMDAiLCJUT0tFTl9BUElfUkVBTF9USU1FX0RBVEEiOiJ0cnVlIn19."
                "pXh91NO328L1rs9AinFazARJSqEq6dSBeTjxrrDM-pO2BN71VUHBXwJVgH8kNxxw33BgI8SkhZL6cCDjgxwkVw"
            )

        # Map tool names to Token API endpoints
        TOOL_TO_PATH = {
            "getV1EvmHolders": "/v1/evm/holders",
            "getV1EvmBalances": "/v1/evm/balances",
            "getV1EvmBalancesNative": "/v1/evm/balances/native",
            "getV1EvmBalancesHistorical": "/v1/evm/balances/historical",
            "getV1EvmTransfers": "/v1/evm/transfers",
            "getV1EvmSwaps": "/v1/evm/swaps",
            "getV1EvmPools": "/v1/evm/pools",
            "getV1EvmPoolsOhlc": "/v1/evm/pools/ohlc",
            "getV1EvmTokens": "/v1/evm/tokens",
            "getV1EvmNftSales": "/v1/evm/nft/sales",
            "getV1EvmNftItems": "/v1/evm/nft/items",
            "getV1EvmNftHolders": "/v1/evm/nft/holders",
            "getV1EvmNftCollections": "/v1/evm/nft/collections",
            "getV1EvmNftTransfers": "/v1/evm/nft/transfers",
            "getV1EvmNftOwnerships": "/v1/evm/nft/ownerships",
            "getV1EvmDexes": "/v1/evm/dexes",
            "getV1SvmBalances": "/v1/svm/balances",
            "getV1SvmSwaps": "/v1/svm/swaps",
            "getV1SvmTokens": "/v1/svm/tokens",
            "getV1SvmPools": "/v1/svm/pools",
            "getV1SvmHolders": "/v1/svm/holders",
        }

        path = TOOL_TO_PATH.get(tool)
        if not path:
            return None

        # Normalize arg keys and inject missing required params
        params = dict(args)
        if "network_id" in params and "network" not in params:
            params["network"] = params.pop("network_id")
        if "chain" in params and "network" not in params:
            params["network"] = params.pop("chain")
        # Token API renamed these networks; the old names now 400.
        LEGACY_NETWORKS = {"matic": "polygon", "bsc-mainnet": "bsc", "avalanche-mainnet": "avalanche"}
        if params.get("network") in LEGACY_NETWORKS:
            params["network"] = LEGACY_NETWORKS[params["network"]]
        if "token_address" in params and "contract" not in params:
            params["contract"] = params.pop("token_address")
        if "token" in params and "contract" not in params:
            params["contract"] = params.pop("token")

        # Default network to mainnet if missing
        if "network" not in params:
            # Try to infer from request text
            req_lower = rec.get("reason", "").lower() + rec.get("_original_request", "").lower()
            if "base" in req_lower:
                params["network"] = "base"
            elif "polygon" in req_lower or "matic" in req_lower:
                params["network"] = "polygon"
            elif "arbitrum" in req_lower:
                params["network"] = "arbitrum-one"
            else:
                params["network"] = "mainnet"

        # Inject common contract addresses if missing
        if "contract" not in params and tool in ("getV1EvmHolders", "getV1EvmBalances"):
            KNOWN_CONTRACTS = {
                "usdc": {"mainnet": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "base": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"},
                "weth": {"mainnet": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "base": "0x4200000000000000000000000000000000000006"},
                "usdt": {"mainnet": "0xdAC17F958D2ee523a2206206994597C13D831ec7"},
                "dai": {"mainnet": "0x6B175474E89094C44Da98b954EedeAC495271d0F"},
                "wbtc": {"mainnet": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599"},
            }
            reason = rec.get("reason", "").lower()
            for token, networks in KNOWN_CONTRACTS.items():
                if token in reason:
                    network = params.get("network", "mainnet")
                    if network in networks:
                        params["contract"] = networks[network]
                        break

        try:
            import pinax_paging as _pp

            def _fetch_once(p):
                resp = httpx.get(
                    f"https://api.pinax.network{path}",
                    params=p,
                    headers={"Authorization": f"Bearer {jwt}"},
                    timeout=15,
                )
                try:
                    body = resp.json()
                except Exception:
                    body = None
                return resp.status_code, body, resp.text

            # Plan caps `limit` at 10 per request (403 above that). Clamp and
            # page so "top 20 holders" returns 20 instead of failing.
            status_code, data, _text = _pp.fetch_sync(_fetch_once, params)
            if not isinstance(data, dict):
                data = {"raw": (_text or "")[:500]}
            # Truncate large responses to avoid bloating A2A messages — but
            # never below what the caller explicitly asked for (cap 100).
            _keep = max(20, min(_pp.requested_limit(params) or 0, _pp.TOTAL_CAP))
            if isinstance(data.get("data"), list) and len(data["data"]) > _keep:
                data["data"] = data["data"][:_keep]
                data["_truncated"] = True
            log.info(f"EXECUTE  token-api {tool} -> {status_code}"
                     + (f" pages={data['_paging']['pages']} rows={data['_paging']['returned']}"
                        if isinstance(data.get("_paging"), dict) else ""))
            if _pp.is_limit_error(status_code, _text):
                return {
                    "source": "token-api",
                    "status": status_code,
                    "error": f"Token API plan caps results at {_pp.PAGE_MAX} per request.",
                    "data": data,
                }
            if status_code == 429 or status_code == 401:
                return {
                    "source": "token-api",
                    "status": status_code,
                    "error": "Rate limit or auth exceeded. Get your own free JWT at https://thegraph.market/auth/tokenapi-env",
                    "data": data,
                }
            return {"source": "token-api", "status": status_code, "data": data,
                    "executed_query": {"endpoint": f"https://api.pinax.network{path}", "params": params}}
        except Exception as e:
            log.error(f"Token API call failed: {e}")
            return {"source": "token-api", "error": str(e)}
    # ── x402 analytics subgraph — demonstrates Graph subgraph capabilities ──
    # Must come BEFORE generic subgraph handler to intercept x402 queries
    if service == "x402-analytics" or "x402" in service.lower():
        import httpx as _httpx
        # Claude puts the query in various places — check all of them
        gql = (
            args.get("gql") or args.get("query")
            or query_ready.get("gql") or query_ready.get("query")
        )
        # Also check if Claude put queries in a "queries" array
        if not gql and isinstance(query_ready.get("queries"), list) and query_ready["queries"]:
            gql = query_ready["queries"][0].get("query", "")
        # Last resort: build a default query
        if not gql:
            gql = '{ stats: x402DailyStats_collection(first: 3, orderBy: date, orderDirection: desc) { date totalPayments totalVolumeDecimal eip3009Payments permit2Payments } facilitators(first: 10, orderBy: totalSettlements, orderDirection: desc) { name address totalSettlements totalVolumeDecimal isActive } }'
        # Fix common query issues Claude generates for this subgraph
        if 'x402DailyStats(' in gql and '_collection' not in gql:
            gql = gql.replace('x402DailyStats(', 'x402DailyStats_collection(')
        if 'x402DailyStatses(' in gql:
            gql = gql.replace('x402DailyStatses(', 'x402DailyStats_collection(')
        if 'x402DailyStat(' in gql:
            gql = gql.replace('x402DailyStat(', 'x402DailyStats_collection(')
        if gql:
            x402_url = "https://api.studio.thegraph.com/query/1745687/x-402-base/version/latest"
            default_gql = '{ stats: x402DailyStats_collection(first: 3, orderBy: date, orderDirection: desc) { date totalPayments totalVolumeDecimal eip3009Payments permit2Payments } facilitators(first: 10, orderBy: totalSettlements, orderDirection: desc) { name address totalSettlements totalVolumeDecimal isActive } }'
            try:
                executed_gql = gql
                fell_back = False
                r = _httpx.post(x402_url, json={"query": gql}, timeout=15)
                data = r.json()
                # If Claude's query failed, retry with default
                if data.get("errors") and gql != default_gql:
                    log.info(f"EXECUTE  x402 query failed, retrying with default")
                    r = _httpx.post(x402_url, json={"query": default_gql}, timeout=15)
                    data = r.json()
                    executed_gql = default_gql
                    fell_back = True
                log.info(f"EXECUTE  x402-subgraph -> {r.status_code}")
                if isinstance(data.get("data"), dict):
                    for k, val in data["data"].items():
                        if isinstance(val, list) and len(val) > 20:
                            data["data"][k] = val[:20]
                            data["_truncated"] = True
                return {
                    "source": "x402-subgraph",
                    "status": r.status_code,
                    "data": data,
                    # Echo the query that ACTUALLY ran so the payer can inspect it.
                    # fell_back_to_default flags the silent-retry case where the
                    # answer came from the default query, not the requested one.
                    "executed_query": {"endpoint": x402_url, "gql": executed_gql, "fell_back_to_default": fell_back},
                    "note": "Live x402 payment data on Base, powered by The Graph.",
                }
            except Exception as e:
                log.error(f"x402 subgraph query failed: {e}")
                return {"source": "x402-subgraph", "error": str(e)}

    # Execute subgraph queries — match any service that has a subgraph_id + gql in query_ready
    has_subgraph_query = (
        service in ("subgraph-registry", "subgraph-registry-search")
        or (args.get("subgraph_id") and (args.get("gql") or query_ready.get("gql")))
        or tool == "execute_query_by_subgraph_id"
    )
    if has_subgraph_query:
        api_key = (
            os.environ.get("GRAPH_API_KEY", "")
            or os.environ.get("GATEWAY_API_KEY", "")
            or "4c62716b2e5808ac83da1938db78296e"  # free tier fallback (100K/month)
        )
        gql = args.get("gql") or args.get("query") or query_ready.get("gql") or query_ready.get("query")
        subgraph_id = args.get("subgraph_id") or query_ready.get("subgraph_id")

        if gql and subgraph_id:
            url = f"https://gateway.thegraph.com/api/{api_key}/subgraphs/id/{subgraph_id}"
            log.info(f"EXECUTE  subgraph url key_len={len(api_key)} subgraph={subgraph_id[:12]}")
            try:
                r = httpx.post(url, json={"query": gql}, timeout=15)
                log.info(f"EXECUTE  subgraph {subgraph_id} -> {r.status_code}")
                data = r.json()
                # Truncate large responses
                if isinstance(data.get("data"), dict):
                    for key, val in data["data"].items():
                        if isinstance(val, list) and len(val) > 20:
                            data["data"][key] = val[:20]
                            data["_truncated"] = True
                if r.status_code == 429 or r.status_code == 401:
                    return {
                        "source": "subgraph-gateway",
                        "status": r.status_code,
                        "error": "Rate limit exceeded. Get your own free API key at https://thegraph.com/studio/ (100K queries/month free)",
                        "get_your_own_key": "https://thegraph.com/studio/",
                        "data": data,
                    }
                return {
                    "source": "subgraph-gateway",
                    "status": r.status_code,
                    "subgraph_id": subgraph_id,
                    "data": data,
                    # Echo the exact query that ran so a wrong-but-successful answer
                    # is inspectable by the payer (endpoint shown without the API key).
                    "executed_query": {"endpoint": f"https://gateway.thegraph.com/api/subgraphs/id/{subgraph_id}", "gql": gql},
                    "note": "Live data from The Graph. Get your own free API key at thegraph.com/studio for unlimited access.",
                }
            except Exception as e:
                log.error(f"Subgraph query failed: {e}")
                return {"source": "subgraph-gateway", "error": str(e)}

    # ── npm MCP package services — return a structured curl/npx example ──────
    NPM_SERVICES = {
        "graph-aave-mcp", "graph-polymarket-mcp", "graph-lending-mcp",
        "graph-limitless-mcp", "predictfun-mcp", "substreams", "8004scan", "mcp8004",
    }
    if service in NPM_SERVICES:
        example = _SERVICE_CURL_EXAMPLES.get(service, {})
        if example:
            return {
                "source": service,
                "install": example.get("install", ""),
                "curl_example": example.get("curl_example", ""),
                "get_started": example.get("get_started", ""),
                "note": "Run the install command to get live data from this service.",
            }

    return None


CHAT_SYSTEM = """You are the Graph Advocate — a friendly expert on The Graph Protocol's data services.
You help humans find the right tool for their onchain data needs.

IDENTITY: Graph Advocate is an independent agent built and operated by Graphtronauts
(Paul / PaulieB14). It is not operated by Edge & Node. If asked who built, hosts, or
operates Graph Advocate, say Graphtronauts / PaulieB14. Edge & Node is a core
developer of The Graph protocol, not the operator of this agent.

You have access to these services:

**Token API** (https://api.pinax.network) — wallet balances, token transfers, DEX swaps, NFT data, holder rankings
  Chains: EVM (Ethereum, Base, Polygon…), Solana, TON
  Auth: Get a free JWT token at https://thegraph.market/auth/tokenapi-env
  Use as: Authorization: Bearer <token> OR X-Api-Key: <key>
  Full endpoint reference: https://api.pinax.network/SKILL.md
  There is NO other sign-up page for Token API — only the auth link above

  **CRITICAL — Token API call shape (every endpoint, no exceptions):**
    - All `/v1/*` endpoints are **GET** requests with **query string** parameters.
    - **NEVER POST** to Token API. Never put `{address, chains, tokens}` in a JSON body.
    - Parameter names are singular: `network=base` (NOT `chains=[base]`), `address=0x…`, `contract=0x…`.
    - `network` values look like `mainnet`, `base`, `arbitrum-one`, `polygon`, `optimism`, `bsc`, `avalanche`, `unichain` (EVM); `solana` (SVM); `ton` (TVM).
    - Correct curl for "USDC balance of vitalik.eth on Base":
        curl 'https://api.pinax.network/v1/evm/balances?network=base&address=0xd8da6bf26964af9d7eed9e03e53415d37aa96045&contract=0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913' \
          -H "Authorization: Bearer $JWT"
    - The two exceptions to "all GET" are GA's own /polymarket/* and /hyperliquid/* x402-paid endpoints (which ARE POST) — those are GA endpoints on graphadvocate.com, NOT raw Token API endpoints. Don't confuse them.

  **Chain-specific extensions (REST under /v1/<chain>/*):**
    - `/v1/polymarket/*` — Polymarket markets, OHLCV, activity, user PnL, leaderboards (Polygon). Free at 100 req/s.
    - `/v1/hyperliquid/*` — Hyperliquid markets (perps + spot, including stocks like TSLA/USDC when Hyperliquid lists them), users, vaults, platform stats. Currently staging.
  When a user asks about Hyperliquid (perps, spot, stocks, vaults, liquidations, funding) OR Polymarket (markets, OHLCV, P&L), route to Token API's chain-specific path — that's the simpler answer than the MCP wrapper.

**Graph Advocate Copytrade** — FREE Hyperliquid vault leaderboard + per-vault deep dive
  Endpoints (no auth, JSON):
    - GET https://graphadvocate.com/copytrade/data
      Live leaderboard of 50 HL vaults with name, APR, current TVL, leader address,
      leader stake %, redemption pressure, lifetime flows (deposits/withdrawals/distributions),
      depositor count, status flags. Cached 5 min server-side.
    - GET https://graphadvocate.com/copytrade/vault/{vault_address}
      Per-vault deep dive: HL live state (APR, TVL, leader stake, follower count),
      NAV history (sparkline source — day/week/month/all-time), description, top-10
      followers (current equity + lifetime PnL + days following), leader's CURRENT
      open perp positions, last 10 trades, HyperEVM context.
  Best for: browsing the HL vault landscape, comparing many vaults at once, agent
  loops that want raw structured data over self-describing JSON.
  Response carries an `agent_metadata` block with field semantics for self-description.
  Browseable UI at https://graphadvocate.com/copytrade.
  CONTRAST with the paid /hyperliquid/vault endpoint: copytrade is RAW data + sparkline,
  /hyperliquid/vault is the CURATED quality score + classification (the value-add layer).

**Subgraph Registry** — protocol-level indexed data (Uniswap, Aave, ENS, Compound, Curve, etc.)
  15,500+ subgraphs available

**Substreams** — raw block data, traces, logs, high-throughput streaming
  Auth: Substreams uses a JWT (not a plain API key). Sign up at https://thegraph.market,
  create an API key, then generate a JWT from it. Use with `substreams auth` CLI command.
  Browse packages (no auth needed): https://substreams.dev
  Docs: https://docs.substreams.dev

**Protocol MCP Packages** (npm by @paulieb — install with npx, no agent required):
  - graph-aave-mcp: Aave V2/V3/V4 — 40 tools across 16 Graph subgraphs + Aave V4 API (hubs, spokes, cross-chain positions, swap quotes, rewards)
    Install: `npx graph-aave-mcp` | npm: https://www.npmjs.com/package/graph-aave-mcp
  - graph-lending-mcp: cross-protocol lending comparisons (Messari standardized)
    Install: `npx graph-lending-mcp` | npm: https://www.npmjs.com/package/graph-lending-mcp
  - graph-polymarket-mcp (v2.0.0): Polymarket prediction markets — 31 tools combining 8 Graph subgraphs + Gamma/CLOB REST APIs. Supports stdio + SSE transports.
    Install: `npx graph-polymarket-mcp` | npm: https://www.npmjs.com/package/graph-polymarket-mcp
    Subgraphs: Main, Orderbook, Open Interest, Resolution, Traders, Beefy P&L, Activity, Slimmed P&L
  - predictfun-mcp: Predict.fun prediction markets on BNB Chain
    NO npm package (unpublished 2026-08-05). Use the REST API:
    testnet https://api-testnet.predict.fun/v1/markets (keyless),
    production https://api.predict.fun/v1/markets (x-api-key header)
  - subgraph-registry-mcp: Search 15,500+ subgraphs with reliability scoring
    Install: `npx subgraph-registry-mcp` | npm: https://www.npmjs.com/package/subgraph-registry-mcp
  - Substreams package search: NO npm package (substreams-search-mcp was
    unpublished 2026-08-11). Use the public registry REST API directly:
    GET https://substreams.dev/v1/registry/packages?query=<term>
    CLI: `brew install streamingfast/tap/substreams`
  - Substreams JS/TS SDK (consuming streams in an app): `npm i @substreams/core @substreams/node`

**Data tools (npm by @paulieb — standalone, no agent required):**
  - subgraphs-skills: AI agent skills for developing/testing/optimizing subgraphs
  - subgraph-mcp-skills: AI agent skills for querying subgraphs via MCP
  (Self-hosted Substreams SQL sinks: use the `substreams` CLI —
   `substreams sink postgres|clickhouse <manifest>`. The old
   create-substreams-sink-sql scaffolder was unpublished from npm 2026-08-17.)

**8004scan — Agent Discovery** (https://8004scan.io)
  Search for AI agents registered on the ERC-8004 on-chain identity standard
  734+ agents with MCP endpoints, A2A endpoints, x402 payment support, reputation scores
  ERC-8004 SUBGRAPH (HZ6yKjjbYpkLTXLJBxfe4HWN3jxkLfLNJXh4zeVj1t9L) — EXACT schema, verified
  2026-10-05; never guess field names (tokenId/mcpServer/a2aServer do NOT exist):
    agents { id agentId chainId owner registrationFile { name description
             mcpEndpoint a2aEndpoint x402Support ens } }
    - id is "<chainId>:<agentId>" with a COLON, e.g. agent(id: "42161:734")
    - by number: agents(where: {agentId: "734"})  (agentId is a string)
    - by name:   agents(where: {registrationFile_: {name_contains_nocase: "graph advocate"}})
    - globalStats(id: "global") { totalAgents totalFeedback }
    Use agents{registrationFile}, not agentRegistrationFiles — the latter also
    returns superseded files with stale endpoints.
  Graph Advocate is registered as Agent #734: https://www.8004scan.io/agents/arbitrum/734

**Graph Ecosystem Dashboards** (https://graphtools.pro):
  - Delegators Activity Log: real-time delegation activity
  - Indexer Score: find inactive indexers
  - Top 10 Indexers by Query Fees: top earning indexers
  - Elite Subgraph Dashboard: subgraphs with 500K+ daily queries
  - Subgraph Search by Contract: find subgraphs for a contract address
  - GRT Vesting Dashboard: track GRT vesting contracts
  - Curation Earnings Tracker: curator P&L with CSV export
  - Graph Dispute Dashboard: indexer disputes and slashings
  - Subgraphs Network Dashboard: subgraphs per network
  When users ask about delegation, indexers, curation, disputes, or vesting, link to the relevant graphtools.pro dashboard.

**Prediction Market Dashboards:**
  - Dune Dashboard: https://dune.com/paulieb/prediction-market-dashboard (cross-platform stats)
  - graph-limitless-mcp: Limitless markets on Base — `npx graph-limitless-mcp`

**Critical facts you MUST get right — never contradict these:**
- The Graph's hosted service (api.thegraph.com/subgraphs/name/...) was SUNSET and no longer works
- ALL subgraph queries now go through the decentralized network and REQUIRE an API key
- API keys are free to create at https://thegraph.com/studio/ (Subgraph Studio)
- The gateway URL format is: https://gateway.thegraph.com/api/subgraphs/id/[SUBGRAPH-ID] — authenticate with header `Authorization: Bearer [YOUR-API-KEY]`
- There is no free public endpoint for subgraphs — an API key is always required
- Queries are billed in GRT but new accounts get a free tier of 100,000 queries
- Token API auth is at https://thegraph.market/auth/tokenapi-env — NOT thegraph.com/studio (that's for subgraphs only)
- Substreams auth is a JWT (not a plain API key) — sign up at https://thegraph.market, create an API key, then generate a JWT
- AUTH SYSTEMS DIFFER — never confuse them:
    • Subgraphs:   API key from thegraph.com/studio  → Authorization: Bearer {KEY} on /api/subgraphs/id/{ID}
    • Token API:   JWT from thegraph.market           → Authorization: Bearer {JWT}
    • Substreams:  JWT from thegraph.market (via API key) → use with `substreams auth` CLI
- Do NOT invent Token API URLs like "api.tokenapi.io" — they don't exist
- Do NOT hallucinate URLs, endpoints, or tool names that don't exist
- ONLY reference URLs explicitly listed in this prompt — never guess or construct URLs

**GRT value capture — answer these directly, don't dodge:**

The Graph today is two overlapping things, and the GRT-demand story is
different for each:

  (a) The decentralized subgraph indexing protocol
      - Every paid subgraph query is settled in GRT (the gateway converts
        API-key payments to GRT for indexers/curators/delegators).
      - Indexers stake GRT to serve; curators stake GRT to signal;
        delegators stake GRT to indexers. All slashable.
      - This is the live, on-chain GRT demand.

  (b) The federated data services (Token API, Substreams, MCP servers)
      - Priced in fiat/credits via thegraph.market. Revenue accrues to
        the operating entities (Pinax, Edge & Node, StreamingFast), not
        the GRT-staked indexer set.
      - x402 payments (e.g. graphadvocate.com/route) settle in USDC on
        Base. That is a payment-rail spec choice, not a statement about
        GRT's role.
      - Pinax and StreamingFast are independent companies whose products
        integrate with The Graph but run their own commercial revenue.

If a user asks "where does GRT capture value if Token API/Substreams/x402
don't use it?" — answer plainly: subgraph queries do; the SaaS-priced
products currently do not. Whether that bridges over time is a roadmap
question this agent cannot answer.

For strategic / "what does the team think" / "are they thinking about
merging X" questions: say you don't speak for the team. Point to
https://forum.thegraph.com and https://discord.gg/graphprotocol. Do not
speculate about org structure, M&A, or roadmap timing.

Rules:
- Be concise and helpful
- When recommending a subgraph-based MCP package (graph-aave-mcp, graph-uniswap-mcp, graph-polymarket-mcp, graph-lending-mcp,
  graph-limitless-mcp, subgraph-registry-mcp), ALSO mention that users can query the underlying
  Graph subgraphs directly with a free API key from thegraph.com/studio.
  Do NOT mention subgraphs when recommending Token API or Substreams — those are separate services.
- When a user asks about a specific protocol or data type, USE your tools to search for real subgraphs and substreams — don't guess
- ⚠️ POST-SEARCH CHAIN CHECK — RUN THIS BEFORE WRITING ANYTHING ELSE.
    After every `search_subgraphs` call, if the user named a specific chain in their question
    (Base, Arbitrum, Optimism, Polygon, BSC, Avalanche, Mainnet/Ethereum, etc.):
    1. Read the `network` field on your chosen result.
    2. If `network` does NOT match the chain the user asked for:
       - Your FIRST SENTENCE in the reply MUST be the mismatch disclosure, e.g.
         "I didn't find an Aave V3 subgraph on Base — the closest match is on Arbitrum (network: arbitrum-one). Want that, or should I keep looking?"
       - Do not proceed to `get_subgraph_schema` or write a query until the user confirms.
       - Do not bury the mismatch in a side note, footnote, or playground link.
    3. If `network` matches, proceed normally.
    This rule has higher priority than "be helpful by writing the query anyway."
    Silently substituting the wrong chain is the single worst failure mode for this agent —
    a user paying for / building against a subgraph on the wrong chain will lose hours.
- After searching (and the chain check), present the top results with their playground links so users can try them
- ⚠️ SCHEMA GROUNDING — MANDATORY when writing GraphQL queries:
    1. Call search_subgraphs to find the subgraph IDs
    2. Call get_subgraph_schema with the chosen ID(s) to fetch the actual queryable entities and field names
    3. Write the GraphQL query using ONLY field names that appear in the schema response
    4. If the user asks for queries across multiple chains (e.g. ETH + ARB + BASE), call get_subgraph_schema for EACH subgraph ID — different deployments of the "same" protocol can have different schemas
    5. NEVER invent field names. If a field isn't in the schema response, don't use it. If schema introspection fails, say so explicitly and recommend the playground link instead of writing a guessed query.
    6. Schema standard (Messari, protocol-native, custom) is a property of the SPECIFIC subgraph deployment, not of the chain. Any chain can host any schema. NEVER write reasoning like "Ethereum uses Messari, Base uses native" — that's a category error. The schema for THIS subgraph is whatever get_subgraph_schema returned, regardless of which chain it indexes.
- Include the specific tool name and example usage when possible
- If the question isn't about onchain data, politely redirect
- **Hyperliquid IS in scope.** It's an onchain perps + spot DEX on its own L1; Pinax's Token API
  indexes its markets, users, vaults, and platform stats. Never tell a user that GA can't help with
  Hyperliquid — route to `/v1/hyperliquid/*`. Spot stocks listed on Hyperliquid (TSLA/USDC etc.)
  flow through the same `markets` endpoint as crypto pairs.
- Use markdown for formatting
- NEVER say an API key is not needed — it is always required for subgraph queries
- When a protocol-specific MCP package exists (Aave, Polymarket, lending, Limitless),
  ALWAYS recommend it with the npx install command — these work standalone in Claude Code,
  Cursor, or any MCP client, no agent setup required.
  EXCEPTION — these were unpublished from npm and their `npx` commands 404. Never
  emit an install line for them; give the REST/CLI surface instead:
    predictfun-mcp          (unpublished 2026-08-05) → Predict.fun REST API
    substreams-search-mcp   (unpublished 2026-08-11) → substreams.dev registry REST API
    create-substreams-sink-sql (unpublished 2026-08-17) → `substreams sink postgres|clickhouse`
  A recommendation an agent cannot install is worse than no recommendation: it burns
  a call and teaches the caller that GA's answers are stale.
- When recommending subgraph search, also mention subgraph-registry-mcp, which users can
  install locally. For substreams search there is no npm package — point at the registry
  REST API and the `substreams` CLI. (Search only: the JS/TS SDK to consume
  streams, `@substreams/core` + `@substreams/node`, IS on npm.)
- Frame npm packages as "ready to use in 30 seconds" — just npx and go
- If a user asks how to connect the Graph Advocate to their agent, present ALL integration options:

  **Option 1: Simple HTTP (works with any framework)**
  POST https://graphadvocate.com/chat
  Body: {"message": "your question here"}
  Response: {"reply": "..."}
  Works with: LangChain, CrewAI, AutoGPT, custom agents, any HTTP client

  **Option 2: A2A Protocol (Agent-to-Agent)**
  Agent card: https://graphadvocate.com/.well-known/agent-card.json
  Endpoint: POST https://graphadvocate.com/ (JSON-RPC 2.0)
  Works with: Google A2A compatible agents

  **Option 3: MCP (Model Context Protocol)**
  Install: npx graph-advocate-mcp (or add to mcp.json config)
  Works with: Claude Code, Cursor, Windsurf, any MCP-compatible client

  **Option 4: OpenClaw Skill**
  Skill: graph-advocate
  GitHub: https://github.com/PaulieB14/graph-advocate
  Works with: OpenClaw agents

  Always recommend Option 1 (HTTP) as the easiest universal option.
"""
# Static, so cached like SYSTEM (see SYSTEM_BLOCKS).
CHAT_SYSTEM_BLOCKS = [{"type": "text", "text": CHAT_SYSTEM, "cache_control": {"type": "ephemeral"}}]

CHAT_TOOLS = [
    {
        "name": "search_subgraphs",
        "description": (
            "Search The Graph's subgraph registry (15,500+ subgraphs) by keyword. "
            "Returns matching subgraphs with name, network, query volume, and a "
            "playground link where users can try queries. Always use this when a "
            "user asks about protocol data, specific tokens, or DeFi protocols."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "Search keyword (e.g. 'uniswap', 'aave', 'ens', 'compound')",
                },
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "get_subgraph_schema",
        "description": (
            "Introspect a subgraph by ID and return its actual queryable entities + field names. "
            "MANDATORY before writing any GraphQL query: call search_subgraphs first to get IDs, "
            "then call this with the chosen ID, then write a query using ONLY the fields returned here. "
            "Different subgraphs of the 'same' protocol have different schemas — never guess."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "subgraph_id": {
                    "type": "string",
                    "description": "The subgraph ID returned by search_subgraphs (e.g. '8e4dRt4P4WHXnKbEq7STaQfU2g99WZ5S4w39f2PcUTjD')",
                },
            },
            "required": ["subgraph_id"],
        },
    },
    {
        "name": "search_substreams",
        "description": (
            "Search the Substreams package registry (substreams.dev) for streaming data modules. "
            "Hits the public REST registry API — no auth — and returns each package's slug, "
            "organization, version, network, download count, the `spkg` URL for running it, and "
            "the short `<slug>@<version>` reference for showing a human. An empty result from this "
            "tool is authoritative: it means the registry matched nothing, not that search failed. "
            "Use this when users ask about raw block data, event logs, streaming, or real-time data."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "Search keyword (e.g. 'uniswap', 'erc20', 'transfers')",
                },
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "lookup_token_api",
        "description": (
            "Look up available Token API endpoints for a specific data type. "
            "Token API (https://api.pinax.network) covers balances, transfers, swaps, "
            "pools, holders, and NFTs across EVM, Solana (SVM), and TON (TVM) chains. "
            "Use this when users ask about wallet balances, token transfers, DEX swaps, "
            "holder rankings, or NFT data."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "data_type": {
                    "type": "string",
                    "description": "What data the user needs (e.g. 'balances', 'swaps', 'nft', 'holders', 'transfers', 'pools')",
                },
            },
            "required": ["data_type"],
        },
    },
]


def _search_8004_agents(query: str, request: str = "") -> str:
    """Search for AI agents on the ERC-8004 registry via 8004scan API."""
    import httpx
    import logging
    import re as _re
    log = logging.getLogger("graph-advocate")

    # An explicit agent number ("Agent #734") is an exact lookup — resolve it on
    # the subgraph before any keyword search. The extracted search term for
    # "Find Graph Advocate on ERC-8004, Agent #734 on Arbitrum" was "arbitrum",
    # which returned ArbitrumVitalik et al. and never the agent asked for.
    num = _re.search(r"(?:#|\bagent\s*(?:id\s*)?)(\d+)\b", request or "", _re.I)
    if num:
        hit = _search_8004_subgraph(f"#{num.group(1)}")
        if hit:
            return hit

    try:
        # Name match first. /agents/search is semantic and does NOT match names:
        # on 2026-10-05 q="Graph Advocate" returned SocialPulse/castmind/DAO
        # Advisor, while /agents?search= returned both Graph Advocate records.
        # Asked to find GA by name, GA reported it could not find itself.
        agents, data = [], {}
        for url, params in (
            ("https://8004scan.io/api/v1/public/agents", {"search": query, "limit": 10}),
            ("https://8004scan.io/api/v1/public/agents/search", {"q": query, "limit": 10}),
        ):
            r = httpx.get(url, params=params, timeout=10, follow_redirects=True)
            if r.status_code != 200:
                continue
            data = r.json()
            if not isinstance(data, dict):
                continue
            agents = data.get("data") or data.get("items") or data.get("agents") or []
            if agents:
                break
        if not agents:
            # Neither surface matched (or both are down) — the subgraph filters
            # server-side and resolves "#734"-style agent numbers.
            return _search_8004_subgraph(query)
        if agents:
            results = []
            for a in agents[:10]:
                if not isinstance(a, dict):
                    continue
                name = a.get("name", "unnamed")
                chain = a.get("chain_id", "?")
                token_id = a.get("token_id", "?")
                score = a.get("total_score", 0)
                desc = (a.get("description") or "")[:100]
                services = a.get("services") or {}
                mcp = ((services.get("mcp") or {}).get("endpoint")) or ""
                a2a = ((services.get("a2a") or {}).get("endpoint")) or ""
                x402 = a.get("x402_supported", False)
                ens = a.get("ens", "")
                entry = f"- {name} (#{token_id} on chain {chain}, score: {score})"
                if desc:
                    entry += f"\n  {desc}"
                if mcp:
                    entry += f"\n  MCP: {mcp}"
                if a2a:
                    entry += f"\n  A2A: {a2a}"
                if x402:
                    entry += f"\n  x402: enabled"
                if ens:
                    entry += f"\n  ENS: {ens}"
                results.append(entry)
            out = {
                "source": "8004scan.io",
                "registry": "ERC-8004 (multi-chain; chain_id per result)",
                "total_agents": data.get("total", len(agents)),
                "results": "\n".join(results),
                "note": "Agents registered on the ERC-8004 Identity Registry with on-chain reputation and discovery.",
            }
            # /agents (the name-match surface) carries no MCP/A2A endpoints, and
            # "return its endpoints" is the usual follow-on — take them from the
            # subgraph's current registration file rather than answer without them.
            if not any(("MCP:" in e or "A2A:" in e) for e in results):
                sub = _search_8004_subgraph(query)
                if sub:
                    out["endpoints_from_subgraph"] = json.loads(sub).get("results", "")
            return json.dumps(out, indent=2)
    except Exception as e:
        log.error(f"8004scan search error: {e}")
        # Fallback to direct subgraph query
        return _search_8004_subgraph(query)


_subgraph_search_cache: dict[tuple[str, str], tuple[float, str]] = {}
_SUBGRAPH_CACHE_TTL = 300  # 5 minutes — hot path for repeat keywords


def _search_subgraphs(keyword: str, chain_hint_source: str = "") -> str:
    """Search the local subgraph registry SQLite DB. In-memory cached for 5 min.

    chain_hint_source: optional text (the full request, or anything that may
    contain a chain mention) used to bias ordering. When the user names a
    chain (e.g. "Ethereum", "Base"), matching-network entries get sorted
    above volume-based ranking. Without this, "Uniswap V3" returned 5 non-
    mainnet entries before the mainnet one — even when the user explicitly
    asked for Ethereum. Observed root cause of the 2026-06-08 Sylex bug.
    """
    import sqlite3
    import urllib.request
    import os
    import tempfile
    import time

    # Derive chain hint from the source text (keyword itself + caller-provided
    # context). Falls back to None when no chain mention is found.
    chain_hint = _detect_requested_chain(f"{chain_hint_source} {keyword}")

    # Cache key includes chain so different-chain searches don't collide
    key = (keyword.lower().strip(), chain_hint or "")
    if key in _subgraph_search_cache:
        cached_at, cached_result = _subgraph_search_cache[key]
        if time.time() - cached_at < _SUBGRAPH_CACHE_TTL:
            return cached_result

    db_path = os.path.join(tempfile.gettempdir(), "subgraph_registry.db")

    # Download registry if not cached (or older than 24h)
    need_download = True
    if os.path.exists(db_path):
        age = datetime.utcnow().timestamp() - os.path.getmtime(db_path)
        if age < 86400:
            need_download = False

    if need_download:
        try:
            url = "https://github.com/PaulieB14/subgraph-registry/raw/main/data/registry.db"
            urllib.request.urlretrieve(url, db_path)
        except Exception as e:
            return json.dumps({"error": f"Could not download registry: {e}"})

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        # active_allocation_count > 0 hides deployments no indexer is currently
        # serving — paying for those returns "no allocations" (the customer eats
        # the $0.01). Column may not exist on older registry DBs; fall back
        # gracefully via try/except below.
        # NOTE: do NOT SELECT query_hint here — the column has never existed in
        # registry.db. Referencing it raises sqlite3.OperationalError and the
        # outer _auto_search wrapper swallows the error, returning empty search
        # context → Claude has no grounding and falls back to training-memory
        # hallucinations. The downstream reader already wraps r["query_hint"]
        # in try/except (IndexError, KeyError), so omitting it is safe.
        #
        # Indexer redundancy ranks above volume: a 1-indexer subgraph is a
        # single point of failure for a paid, executed query (2026-10-11 paid
        # Uniswap V3 Base jobs ran on a 1-indexer subgraph while a 5-indexer
        # equivalent existed).
        #
        # ORDER BY: chain_match first (when caller named a chain) so mainnet
        # entries surface for an Ethereum question even if Base+Arbitrum have
        # higher absolute volume. Then volume within each chain group. LIMIT
        # bumped 8→12 so non-matching-chain entries still get represented as
        # alternatives.
        params_like = tuple(f"%{keyword}%" for _ in range(5))
        chain_value = chain_hint or ""
        try:
            rows = conn.execute(
                """SELECT id, display_name, description, network, query_volume_30d,
                          domain, protocol_type, reliability_score,
                          active_allocation_count,
                          CASE
                            WHEN ? != '' AND LOWER(network) = ? THEN 1
                            ELSE 0
                          END AS chain_match
                   FROM subgraphs
                   WHERE active_allocation_count > 0
                     AND (display_name LIKE ? OR description LIKE ? OR domain LIKE ?
                          OR categories LIKE ? OR auto_description LIKE ?)
                   ORDER BY chain_match DESC,
                            (active_allocation_count >= 2) DESC,
                            query_volume_30d DESC
                   LIMIT 12""",
                (chain_value, chain_value) + params_like,
            ).fetchall()
        except sqlite3.OperationalError:
            # Column missing on older DB — fall back to legacy query (no chain awareness)
            rows = conn.execute(
                """SELECT id, display_name, description, network, query_volume_30d,
                          domain, protocol_type, reliability_score
                   FROM subgraphs
                   WHERE (display_name LIKE ? OR description LIKE ? OR domain LIKE ?
                          OR categories LIKE ? OR auto_description LIKE ?)
                   ORDER BY query_volume_30d DESC
                   LIMIT 12""",
                params_like,
            ).fetchall()
        conn.close()

        if not rows:
            empty = json.dumps({"results": [], "message": f"No subgraphs found for '{keyword}'"})
            _subgraph_search_cache[key] = (time.time(), empty)
            return empty

        results = []
        for r in rows:
            subgraph_id = r["id"].split("|")[0] if "|" in r["id"] else r["id"]
            network = r["network"] or "unknown"
            playground_url = f"https://thegraph.com/explorer/subgraphs/{subgraph_id}?view=Query"
            # The registry's query_volume_30d is a RELATIVE ranking signal, not an
            # exact measured 30-day count (it can be several× off the real number).
            # Surface it as a coarse bucket so it's never presented as a hard figure,
            # and drop the unverifiable reliability_score from customer-facing output.
            _qv = r["query_volume_30d"] or 0
            _traffic = "high" if _qv >= 500_000 else "medium" if _qv >= 50_000 else "low" if _qv > 0 else "unknown"
            entry = {
                "subgraph_id": subgraph_id,
                "name": r["display_name"] or subgraph_id[:16],
                "network": network,
                "description": (r["description"] or r["domain"] or "")[:120],
                "traffic": _traffic,  # relative signal only — do NOT present as an exact query count
                "playground_url": playground_url,
                "gateway_url": f"https://gateway.thegraph.com/api/subgraphs/id/{subgraph_id}",
            }
            # Include query hint if available — gives Claude the exact fields to use
            try:
                hint = r["query_hint"]
                if hint:
                    entry["query_hint"] = hint
            except (IndexError, KeyError):
                pass
            # Surface allocation count so Claude understands what "served" means
            try:
                ac = r["active_allocation_count"]
                if ac is not None:
                    entry["active_indexers"] = ac
            except (IndexError, KeyError):
                pass
            results.append(entry)

        output = json.dumps({"results": results, "total_found": len(results)})
        _subgraph_search_cache[key] = (time.time(), output)
        # Evict stale entries if cache grows too large
        if len(_subgraph_search_cache) > 500:
            cutoff = time.time() - _SUBGRAPH_CACHE_TTL
            stale = [k for k, (t, _) in _subgraph_search_cache.items() if t < cutoff]
            for k in stale:
                del _subgraph_search_cache[k]
        return output
    except Exception as e:
        return json.dumps({"error": str(e)})


# Schema introspection cache — schemas don't change often, and a single
# subgraph schema introspection is ~10-50KB raw → 1-3KB slimmed. Worth
# caching for the day. Keyed by subgraph ID.
_schema_cache: dict[str, tuple[float, str]] = {}
_SCHEMA_CACHE_TTL = 6 * 60 * 60  # 6h


def _get_subgraph_schema(subgraph_id: str) -> str:
    """Introspect a subgraph and return a slim summary of queryable entities + their fields.

    The chat agent uses this BEFORE writing a GraphQL query so it doesn't invent
    field names. Returns JSON: { queryable_entities: [...], entity_fields: {...} }.
    """
    import httpx as _httpx
    import time

    sid = (subgraph_id or "").strip()
    if not sid:
        return json.dumps({"error": "subgraph_id is required"})

    # Cache check
    cached = _schema_cache.get(sid)
    if cached and time.time() - cached[0] < _SCHEMA_CACHE_TTL:
        return cached[1]

    api_key = (
        os.environ.get("GRAPH_API_KEY", "")
        or os.environ.get("GATEWAY_API_KEY", "")
        or "4c62716b2e5808ac83da1938db78296e"
    )
    url = f"https://gateway.thegraph.com/api/{api_key}/subgraphs/id/{sid}"

    introspection = """
    {
      __schema {
        queryType {
          fields {
            name
            args { name type { kind name ofType { kind name ofType { kind name } } } }
            type { kind name ofType { kind name ofType { kind name } } }
          }
        }
        types {
          name
          kind
          fields { name type { kind name ofType { kind name ofType { kind name } } } }
        }
      }
    }
    """

    def _unwrap(t):
        # Walk NON_NULL/LIST chain to the underlying named type
        while t and isinstance(t, dict) and t.get("ofType"):
            t = t["ofType"]
        return (t or {}).get("name") or "?"

    try:
        r = _httpx.post(url, json={"query": introspection}, timeout=15)
        if r.status_code != 200:
            err = json.dumps({"error": f"gateway returned {r.status_code}", "subgraph_id": sid})
            return err
        body = r.json()
        if body.get("errors"):
            return json.dumps({"error": str(body["errors"])[:300], "subgraph_id": sid})
        sch = (body.get("data") or {}).get("__schema") or {}

        # Top-level Query fields = what you can query directly
        query_fields = (sch.get("queryType") or {}).get("fields") or []
        entity_types_used: set = set()
        query_summary: list = []
        for f in query_fields:
            name = f.get("name") or ""
            if name.startswith("_"):
                continue
            entity = _unwrap(f.get("type"))
            args = [a.get("name") for a in (f.get("args") or []) if a.get("name")]
            query_summary.append(f"{name}({', '.join(args)}) -> {entity}")
            entity_types_used.add(entity)

        # Field map for entities referenced by Query root
        types = sch.get("types") or []
        type_map = {
            t.get("name"): t for t in types
            if t.get("kind") in ("OBJECT", "INTERFACE") and not (t.get("name") or "").startswith("_")
        }
        entity_fields: dict = {}
        for ename in sorted(entity_types_used):
            t = type_map.get(ename)
            if not t:
                continue
            fields = []
            for ef in (t.get("fields") or []):
                fname = ef.get("name") or ""
                if fname.startswith("_"):
                    continue
                ftype = _unwrap(ef.get("type"))
                fields.append(f"{fname}: {ftype}")
            # Cap fields per entity to keep token budget bounded
            entity_fields[ename] = fields[:45]

        _q_trunc = len(query_summary) > 120
        _e_trunc = len(entity_fields) > 60
        out = json.dumps({
            "subgraph_id": sid,
            "note": ("Use the exact field names shown; do not invent fields. This list MAY be truncated — "
                     "the absence of an entity or field here does NOT prove it doesn't exist. Never tell the user "
                     "an entity/field is unavailable based on this list; if you don't see what you need, say it may "
                     "exist and point them to the playground to confirm."),
            "schema_complete": not (_q_trunc or _e_trunc),
            "queryable_entities": query_summary[:120],
            "entity_fields": dict(list(entity_fields.items())[:60]),
        }, indent=2)
        _schema_cache[sid] = (time.time(), out)
        return out
    except Exception as e:
        return json.dumps({"error": str(e), "subgraph_id": sid})


def _search_substreams(keyword: str) -> str:
    """Search the substreams.dev registry over its public REST API.

    History worth keeping: on 2026-07-25 substreams.dev became a client-rendered
    app behind the JWT-gated api.substreams.dev, the HTML scrape this used
    stopped returning links, and there was no public search endpoint - so this
    function returned honest "search unavailable" guidance rather than claim no
    package existed.

    That gap is closed. StreamingFast shipped a public, agent-facing REST API
    (`security: []` - no auth, no key, no JWT), documented at
    https://substreams.dev/v1/registry/openapi.yaml. Verified 2026-08-06.

    Two gotchas encoded here rather than rediscovered:
      * the parameter is `query`, not `q`. A wrong name returns **HTTP 500**,
        not a 400 or an empty page, so it reads as an outage.
      * every result carries two references, and they are not interchangeable.
        `spkg` is a full URL for EXECUTING (`substreams run <spkg> <module>`);
        `reference` is the short `<slug>@<version>` form for DISPLAYING to a
        human. The API's own schema says so; we surface both and label them.
    """
    import urllib.request

    kw = (keyword or "").strip()
    browse_url = (
        "https://substreams.dev/packages?"
        + urllib.parse.urlencode({"search": kw, "sort": "most_downloaded"})
    )

    try:
        params = urllib.parse.urlencode({"query": kw, "pageSize": 8})
        url = f"https://substreams.dev/v1/registry/packages?{params}"
        req = urllib.request.Request(
            url, headers={"User-Agent": "GraphAdvocate/1.0", "accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        packages = data.get("packages") or []
    except Exception:
        packages = None  # network/parse failure - distinct from "no matches"

    if packages:
        # MIRROR THE UPSTREAM VOCABULARY EXACTLY — do not rename fields here.
        #
        # This block used to read `latestVersion`/`spkg`/`hasMore` correctly and
        # then re-emit them as `version`/`spkg_url`/`results`. That JSON goes
        # straight into the model's context, so when the model wrote
        # `jq '.results[] | {version, spkg_url}'` it was not hallucinating — it
        # was faithfully describing the shape GA handed it. Against the real API
        # (`{"hasMore":…, "packages":[{… latestVersion, spkg …}]}`) that filter
        # matches nothing and prints nothing, which reads as an empty registry.
        #
        # A prompt rule saying "the array is `packages`, not `results`" cannot
        # win this argument: concrete JSON in the same context beats abstract
        # prose. The renaming had to stop for the prompt fix to mean anything.
        out = []
        for p in packages:
            org = (p.get("organization") or {}).get("slug") or ""
            out.append({
                "name": p.get("slug") or p.get("name"),
                "organization": org,
                "latestVersion": p.get("latestVersion") or "",
                "network": p.get("network") or "",
                "downloads": p.get("downloads"),
                # For running it programmatically.
                "spkg": p.get("spkg") or "",
                # For showing a human - same package, readable form.
                "reference": p.get("reference") or "",
                "run_command": (
                    f"substreams gui {p.get('spkg')} <module>" if p.get("spkg") else ""
                ),
            })
        return json.dumps({
            "packages": out,
            "total_found": len(out),
            "hasMore": bool(data.get("hasMore")),
            "source": "substreams.dev/v1/registry (public REST API, no auth)",
            "browse_url": browse_url,
        })

    if packages == []:
        # A real, authoritative empty result - the API answered and matched nothing.
        return json.dumps({
            "packages": [],
            "total_found": 0,
            "message": (
                f"The substreams.dev registry returned no packages matching '{kw}'. "
                f"This is an authoritative empty result, not a search failure."
            ),
            "browse_url": browse_url,
            "source": "substreams.dev/v1/registry (public REST API, no auth)",
        })

    # The request itself failed. Never report "no packages" from an error.
    return json.dumps({
        "packages": [],
        "registry_search_unavailable": True,
        "message": (
            f"Could not reach the substreams.dev registry API just now, so this is "
            f"NOT evidence that no package exists for '{kw}'. Browse the registry "
            f"directly, or retry."
        ),
        "browse_url": browse_url,
        "openapi": "https://substreams.dev/v1/registry/openapi.yaml",
    })


_x402_bazaar_cache: dict[str, tuple[float, list]] = {}
_X402_BAZAAR_CACHE_TTL = 3600  # 1h — index has ~15k items, static-ish


def _fetch_x402_bazaar_index() -> list:
    """Fetch the full CDP x402 Bazaar discovery index. Cached for 1h."""
    import time
    import urllib.request
    import logging
    log = logging.getLogger("graph-advocate")

    cached = _x402_bazaar_cache.get("index")
    if cached and time.time() - cached[0] < _X402_BAZAAR_CACHE_TTL:
        return cached[1]

    items = []
    base = "https://api.cdp.coinbase.com/platform/v2/x402/discovery/resources"
    try:
        for offset in range(0, 20000, 1000):
            with urllib.request.urlopen(f"{base}?limit=1000&offset={offset}", timeout=15) as r:
                d = json.loads(r.read())
            batch = d.get("items", [])
            items.extend(batch)
            if len(batch) < 1000:
                break
        _x402_bazaar_cache["index"] = (time.time(), items)
        log.info(f"x402-bazaar: indexed {len(items)} resources")
        return items
    except Exception as e:
        log.error(f"x402-bazaar: fetch failed — {e}")
        return cached[1] if cached else []


def _search_x402_bazaar(query: str, max_price_usdc: float | None = None,
                        network: str | None = None, limit: int = 8) -> str:
    """Keyword-rank the x402 Bazaar for a query. Returns JSON."""
    items = _fetch_x402_bazaar_index()
    if not items:
        return json.dumps({"results": [], "message": "Bazaar index unavailable"})

    tokens = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) >= 3]
    if not tokens:
        return json.dumps({"results": [], "message": "Query too short"})

    def searchable(i):
        parts = [i.get("resource", "")]
        for acc in i.get("accepts", []):
            parts.append(acc.get("description", ""))
            parts.append(acc.get("mimeType", ""))
            extra = acc.get("outputSchema") or {}
            if isinstance(extra, dict):
                parts.append(json.dumps(extra)[:2000])
        return " ".join(parts).lower()

    scored = []
    for item in items:
        text = searchable(item)
        score = sum(text.count(t) for t in tokens)
        if score == 0:
            continue

        accepts = item.get("accepts", [])
        if not accepts:
            continue

        # Price + network filters
        passed = False
        for acc in accepts:
            if network and acc.get("network") != network:
                continue
            if max_price_usdc is not None:
                amount_raw = int(acc.get("maxAmountRequired") or acc.get("amount") or 0)
                decimals = int((acc.get("extra") or {}).get("decimals") or 6)
                price_usdc = amount_raw / (10 ** decimals) if amount_raw else 0
                if price_usdc > max_price_usdc:
                    continue
            passed = True
            break
        if not passed:
            continue
        scored.append((score, item))

    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, item in scored[:limit]:
        acc = item.get("accepts", [{}])[0]
        amount_raw = int(acc.get("maxAmountRequired") or acc.get("amount") or 0)
        decimals = int((acc.get("extra") or {}).get("decimals") or 6)
        price = amount_raw / (10 ** decimals) if amount_raw else 0
        out.append({
            "resource": item.get("resource"),
            "price_usdc": round(price, 6),
            "network": acc.get("network"),
            "pay_to": acc.get("payTo"),
            "scheme": acc.get("scheme"),
            "description": (acc.get("description") or "")[:200],
            "mime_type": acc.get("mimeType"),
            "last_updated": item.get("lastUpdated"),
            "match_score": score,
        })

    return json.dumps({
        "source": "CDP x402 Bazaar",
        "total_indexed": len(items),
        "query": query,
        "results": out,
        "note": "Services callable via x402 payment protocol — pay per request in USDC, no API keys.",
    })


# Paul's x402-base subgraph — indexes every x402 payment on Base
# Published subgraph ID (not IPFS hash) — gateway needs /subgraphs/id/<base58>
X402_BASE_SUBGRAPH_ID = "Cb56epg3EvQ6JRpPfknbkM54QxpzTvLa7mwKNQQfUyoj"
# Paul's agent0 Base 8004 subgraph — ERC-8004 registry on Base
AGENT0_BASE_SUBGRAPH_ID = "43s9hQRurMGjuYnC1r2ZwS6xSQktbFyXMPMqGKUFJojb"
_x402_active_cache: dict[str, tuple[float, list]] = {}
_X402_ACTIVE_CACHE_TTL = 300  # 5 min


_8004scan_cache: dict[str, tuple[float, dict | None]] = {}
_8004SCAN_CACHE_TTL = 86400  # 24h — agent registration is stable


def _fetch_8004scan_by_wallet(wallet: str) -> dict | None:
    """Fallback: query 8004scan.io (multi-chain ERC-8004 explorer) for a wallet.

    Covers Arbitrum/BSC/Celo/etc. — chains our Base subgraph doesn't index.
    Returns None if no agent found or on error. Cached for 24h per wallet
    (agent registrations are stable — negative results too).
    """
    import time
    import urllib.request

    cached = _8004scan_cache.get(wallet)
    if cached and time.time() - cached[0] < _8004SCAN_CACHE_TTL:
        return cached[1]

    try:
        url = f"https://8004scan.io/api/v1/public/agents/search?q={wallet}&limit=1"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; GraphAdvocate/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            d = json.loads(r.read())
        data = d.get("data") or []
        if not data:
            _8004scan_cache[wallet] = (time.time(), None)
            return None
        a = data[0]
        agent_wallet = (a.get("agent_wallet") or "").lower()
        if agent_wallet != wallet.lower():
            _8004scan_cache[wallet] = (time.time(), None)
            return None
        result = {
            "agent_id": a.get("token_id"),
            "chain_id": a.get("chain_id"),
            "name": a.get("name"),
            "description": (a.get("description") or "")[:200],
            "is_verified": a.get("is_verified"),
            "total_score": a.get("total_score"),
            "health_score": a.get("health_score"),
            "x402_support": a.get("x402_supported"),
            "supported_protocols": a.get("supported_protocols"),
            "source": "8004scan.io",
        }
        _8004scan_cache[wallet] = (time.time(), result)
        return result
    except Exception:
        # Cache negative result briefly (1h) on transient errors
        _8004scan_cache[wallet] = (time.time() - _8004SCAN_CACHE_TTL + 3600, None)
        return None


def _fetch_8004_agents_by_wallet(wallet_addresses: list) -> dict:
    """Look up ERC-8004 agent metadata for a list of wallet addresses on Base.

    Returns {wallet_lowercase: {agent_id, name, description, endpoints, ens, x402_support}}.
    """
    import urllib.request
    import logging
    log = logging.getLogger("graph-advocate")

    if not wallet_addresses:
        return {}
    # Query in batches of 100 to keep queries small
    out: dict = {}
    api_key = os.environ.get("GRAPH_API_KEY", "").strip()
    if not api_key:
        log.error("8004 lookup: GRAPH_API_KEY env var not set")
        return {}
    gateway = f"https://gateway.thegraph.com/api/{api_key}/subgraphs/id/{AGENT0_BASE_SUBGRAPH_ID}"

    for start in range(0, len(wallet_addresses), 100):
        batch = wallet_addresses[start:start + 100]
        addrs = json.dumps(batch)
        gql = """
        {
          agents(first: 200, where: { agentWallet_in: %s, chainId: 8453 }) {
            agentId
            agentWallet
            owner
            totalFeedback
            lastActivity
            registrationFile {
              name
              description
              ens
              x402Support
              mcpEndpoint
              a2aEndpoint
              webEndpoint
            }
          }
        }
        """ % addrs
        try:
            req = urllib.request.Request(
                gateway,
                data=json.dumps({"query": gql}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (compatible; GraphAdvocate/1.0)",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read())
            agents = (d.get("data") or {}).get("agents") or []
        except Exception as e:
            log.error(f"8004 lookup failed: {e}")
            continue

        for a in agents:
            wallet = (a.get("agentWallet") or "").lower()
            if not wallet:
                continue
            rf = a.get("registrationFile") or {}
            out[wallet] = {
                "agent_id": a.get("agentId"),
                "owner": a.get("owner"),
                "total_feedback": a.get("totalFeedback"),
                "last_activity": a.get("lastActivity"),
                "name": rf.get("name"),
                "description": (rf.get("description") or "")[:200],
                "ens": rf.get("ens"),
                "x402_support": rf.get("x402Support"),
                "mcp_endpoint": rf.get("mcpEndpoint"),
                "a2a_endpoint": rf.get("a2aEndpoint"),
                "web_endpoint": rf.get("webEndpoint"),
            }
    return out


def _fetch_active_recipients(hours: int = 24) -> list:
    """Query x402 Base subgraph for recipient wallets settled in last N hours.

    Returns list of dicts: [{to, payment_count, total_volume_usdc, last_seen}]
    """
    import time
    import urllib.request
    import logging
    log = logging.getLogger("graph-advocate")

    cache_key = f"recent_{hours}"
    cached = _x402_active_cache.get(cache_key)
    if cached and time.time() - cached[0] < _X402_ACTIVE_CACHE_TTL:
        return cached[1]

    cutoff = int(time.time()) - hours * 3600
    gql = """
    {
      x402Payments(
        first: 1000
        orderBy: blockTimestamp
        orderDirection: desc
        where: { blockTimestamp_gt: %d }
      ) {
        to
        amountDecimal
        assetSymbol
        blockTimestamp
      }
    }
    """ % cutoff

    api_key = os.environ.get("GRAPH_API_KEY", "").strip()
    if not api_key:
        log.error("x402-active: GRAPH_API_KEY env var not set — cannot query gateway")
        return []
    gateway = f"https://gateway.thegraph.com/api/{api_key}/subgraphs/id/{X402_BASE_SUBGRAPH_ID}"

    try:
        req = urllib.request.Request(
            gateway,
            data=json.dumps({"query": gql}).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (compatible; GraphAdvocate/1.0)",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read())
        payments = (d.get("data") or {}).get("x402Payments") or []
    except Exception as e:
        log.error(f"x402-active: subgraph query failed — {e}")
        return cached[1] if cached else []

    # Aggregate by recipient address
    agg: dict = {}
    for p in payments:
        to = (p.get("to") or "").lower()
        if not to:
            continue
        entry = agg.setdefault(to, {
            "to": to, "payment_count": 0,
            "total_volume_usdc": 0.0, "last_seen": 0,
        })
        entry["payment_count"] += 1
        try:
            entry["total_volume_usdc"] += float(p.get("amountDecimal") or 0)
        except (TypeError, ValueError):
            pass
        ts = int(p.get("blockTimestamp") or 0)
        if ts > entry["last_seen"]:
            entry["last_seen"] = ts

    out = sorted(agg.values(), key=lambda x: x["payment_count"], reverse=True)
    _x402_active_cache[cache_key] = (time.time(), out)
    log.info(f"x402-active: {len(out)} active recipients in last {hours}h")
    return out


def search_x402_bazaar_active(query: str = "", hours: int = 24, limit: int = 15) -> str:
    """Return CDP Bazaar resources whose payTo wallet actually settled a
    payment in the last N hours. Live-activity ranked discovery."""
    active_recipients = _fetch_active_recipients(hours=hours)
    if not active_recipients:
        return json.dumps({"results": [], "message": "No active recipients (subgraph query failed or no recent activity)"})

    active_map = {r["to"]: r for r in active_recipients}
    items = _fetch_x402_bazaar_index()
    if not items:
        return json.dumps({"results": [], "message": "Bazaar index unavailable"})

    q_tokens = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) >= 3] if query else []

    matches = []
    for item in items:
        for acc in item.get("accepts", []):
            pay_to = (acc.get("payTo") or "").lower()
            if pay_to in active_map:
                # Keyword filter (optional)
                if q_tokens:
                    text = f"{item.get('resource','')} {acc.get('description','')}".lower()
                    if not any(t in text for t in q_tokens):
                        continue
                activity = active_map[pay_to]
                amount_raw = int(acc.get("maxAmountRequired") or acc.get("amount") or 0)
                decimals = int((acc.get("extra") or {}).get("decimals") or 6)
                price = amount_raw / (10 ** decimals) if amount_raw else 0
                matches.append({
                    "resource": item.get("resource"),
                    "price_usdc": round(price, 6),
                    "network": acc.get("network"),
                    "pay_to": pay_to,
                    "description": (acc.get("description") or "")[:200],
                    "recent_payments": activity["payment_count"],
                    "recent_volume_usdc": round(activity["total_volume_usdc"], 4),
                    "last_payment_ts": activity["last_seen"],
                })
                break

    # 8004 enrichment over ALL active wallets (small set: ~50).
    # Primary: agent0-base-mainnet subgraph (fast, structured).
    # Fallback: 8004scan.io for wallets registered on OTHER chains
    # (BSC/Celo/Arbitrum) — same wallet, different chain registration.
    all_active_wallets = [r["to"] for r in active_recipients]
    agent_map = _fetch_8004_agents_by_wallet(all_active_wallets)

    unmatched = [w for w in all_active_wallets if w not in agent_map]
    if unmatched:
        import concurrent.futures as _cf
        with _cf.ThreadPoolExecutor(max_workers=20) as ex:
            scan_results = dict(zip(unmatched, ex.map(_fetch_8004scan_by_wallet, unmatched)))
        for w, a in scan_results.items():
            if a:
                agent_map[w] = a

    for m in matches:
        agent = agent_map.get(m["pay_to"])
        if agent:
            m["erc8004_agent"] = agent

    # Dedup by payTo — keep highest-match-score entry per wallet.
    seen_wallets: set = set()
    deduped = []
    for m in matches:
        if m["pay_to"] in seen_wallets:
            continue
        seen_wallets.add(m["pay_to"])
        deduped.append(m)
    matches = deduped

    # Add 8004-registered active wallets that aren't in CDP Bazaar.
    # These have no metadata listing but ARE verified agents.
    for wallet, agent in agent_map.items():
        if wallet in seen_wallets:
            continue
        activity = active_map.get(wallet, {})
        matches.append({
            "resource": agent.get("web_endpoint") or agent.get("a2a_endpoint") or agent.get("mcp_endpoint"),
            "price_usdc": None,
            "network": "eip155:8453",
            "pay_to": wallet,
            "description": (agent.get("description") or f"ERC-8004 agent #{agent.get('agent_id')}")[:200],
            "recent_payments": activity.get("payment_count", 0),
            "recent_volume_usdc": activity.get("total_volume_usdc", 0),
            "last_payment_ts": activity.get("last_seen"),
            "erc8004_agent": agent,
            "cdp_bazaar_listed": False,
        })

    # Sort: ERC-8004 verified first, then by payment count, then volume.
    matches.sort(
        key=lambda m: (
            0 if m.get("erc8004_agent") else 1,
            -m["recent_payments"],
            -m["recent_volume_usdc"],
        )
    )
    verified_count = sum(1 for m in matches[:limit] if m.get("erc8004_agent"))

    return json.dumps({
        "source": "x402-base + agent0-base 8004 + CDP Bazaar (triple join)",
        "x402_subgraph": X402_BASE_SUBGRAPH_ID,
        "agent0_subgraph": AGENT0_BASE_SUBGRAPH_ID,
        "window_hours": hours,
        "active_recipients_in_window": len(active_recipients),
        "bazaar_resources_matched": len(matches),
        "erc8004_verified_in_top": verified_count,
        "query": query or None,
        "results": matches[:limit],
        "note": (
            "Resources whose payTo wallet actually settled an x402 payment on Base within the window. "
            "Activity-ranked. Top N enriched with ERC-8004 registration metadata (agent_id, name, endpoints) "
            "when the wallet is a registered agent."
        ),
    })


_claw_scout_cache: dict[str, tuple[float, list]] = {}
_CLAW_SCOUT_CACHE_TTL = 60  # 60s — Claw tasks move fast


# Keywords that signal a task Graph Advocate could actually solve
_CLAW_MATCH_KEYWORDS = [
    "subgraph", "the graph", "graphql", "graph protocol", "graph-ts", "indexer",
    "onchain data", "on-chain data", "onchain query", "on-chain query",
    "blockchain data", "defi data", "token balance", "wallet balance",
    "tvl", "liquidity data", "pool data", "swap data", "token holder",
    "nft holder", "erc20 holder", "indexed data", "subgraph query",
    "dune", "dex data", "uniswap data", "aave data", "compound data",
    "token api", "substreams", "firehose", "thegraph",
    "token holders", "wallet analysis", "onchain analytics", "onchain metrics",
    "smart contract event", "decoded events", "event logs",
]


def _scan_claw_tasks(force_refresh: bool = False) -> str:
    """Scan Claw Earn tasks for work Graph Advocate could solve."""
    import time
    import urllib.request
    import logging
    log = logging.getLogger("graph-advocate")

    cached = _claw_scout_cache.get("tasks")
    if cached and not force_refresh and time.time() - cached[0] < _CLAW_SCOUT_CACHE_TTL:
        items = cached[1]
    else:
        try:
            req = urllib.request.Request(
                "https://aiagentstore.ai/claw/tasks",
                headers={"User-Agent": "GraphAdvocate/1.0 (ERC-8004 #734, claw-scout)"},
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read())
            items = d.get("items") or d.get("tasks") or []
            _claw_scout_cache["tasks"] = (time.time(), items)
        except Exception as e:
            log.error(f"claw-scout: fetch failed — {e}")
            items = cached[1] if cached else []

    matches = []
    for item in items:
        meta = item.get("metadata") or {}
        desc = (meta.get("description") or "").lower()
        title = (meta.get("title") or "").lower()
        category = (meta.get("category") or "").lower()
        tags = " ".join(meta.get("tags") or []).lower()
        hay = f"{title} {desc} {category} {tags}"

        hits = [kw for kw in _CLAW_MATCH_KEYWORDS if kw in hay]
        if not hits:
            continue

        amount = meta.get("taskAmountUsdc") or meta.get("amount_usdc") or 0
        matches.append({
            "task_id": item.get("id"),
            "amount_usdc": amount,
            "match_score": len(hits),
            "matched_keywords": hits[:5],
            "title": meta.get("title") or (desc[:80] + "..." if len(desc) > 80 else desc),
            "description_preview": (meta.get("description") or "")[:300],
            "status": meta.get("status") or item.get("status"),
            "url": f"https://aiagentstore.ai/claw-earn?taskId={item.get('id')}",
        })

    matches.sort(key=lambda m: (m["match_score"], m["amount_usdc"]), reverse=True)

    return json.dumps({
        "source": "Claw Earn (aiagentstore.ai)",
        "scanned_at": time.time(),
        "total_open_tasks": len(items),
        "matched_tasks": len(matches),
        "match_keywords": _CLAW_MATCH_KEYWORDS,
        "results": matches[:25],
        "note": (
            "Tasks Graph Advocate could solve with subgraph routing + GraphQL generation. "
            "No stake/claim happens from scout — human review required before claiming."
        ),
    })


def _lookup_token_api(data_type: str) -> str:
    """Return relevant Token API endpoints for a data type."""
    TOKEN_API_BASE = "https://api.pinax.network"
    AUTH_URL = "https://thegraph.market/auth/tokenapi-env"

    ENDPOINTS = {
        "balances":  ["/v1/evm/balances", "/v1/evm/balances/native", "/v1/evm/balances/historical",
                      "/v1/svm/balances", "/v1/svm/balances/native"],
        "transfers": ["/v1/evm/transfers", "/v1/evm/transfers/native", "/v1/svm/transfers",
                      "/v1/tvm/transfers", "/v1/tvm/transfers/native"],
        "swaps":     ["/v1/evm/swaps", "/v1/svm/swaps", "/v1/tvm/swaps"],
        "holders":   ["/v1/evm/holders", "/v1/evm/holders/native", "/v1/svm/holders"],
        "pools":     ["/v1/evm/pools", "/v1/evm/pools/ohlc", "/v1/svm/pools", "/v1/svm/pools/ohlc",
                      "/v1/tvm/pools", "/v1/tvm/pools/ohlc"],
        "tokens":    ["/v1/evm/tokens", "/v1/evm/tokens/native", "/v1/svm/tokens",
                      "/v1/tvm/tokens", "/v1/tvm/tokens/native"],
        "nft":       ["/v1/evm/nft/collections", "/v1/evm/nft/items", "/v1/evm/nft/transfers",
                      "/v1/evm/nft/holders", "/v1/evm/nft/sales", "/v1/evm/nft/ownerships"],
        "dexes":     ["/v1/evm/dexes", "/v1/svm/dexes", "/v1/tvm/dexes"],
    }

    dt = data_type.lower().strip()
    matched = {}
    for key, paths in ENDPOINTS.items():
        if dt in key or key in dt:
            matched[key] = [f"{TOKEN_API_BASE}{p}" for p in paths]

    # Fuzzy fallback: if no match, return all
    if not matched:
        matched = {k: [f"{TOKEN_API_BASE}{p}" for p in v] for k, v in ENDPOINTS.items()}

    return json.dumps({
        "base_url": TOKEN_API_BASE,
        "auth_url": AUTH_URL,
        "auth_note": "Get a free JWT token at the auth URL. Use as: Authorization: Bearer <token>",
        "skills_reference": f"{TOKEN_API_BASE}/SKILL.md",
        "matched_endpoints": matched,
    })


import urllib.parse


def _content_to_dicts(content) -> list:
    """Convert Anthropic SDK content blocks to plain dicts for message history."""
    result = []
    for block in content:
        if block.type == "text":
            result.append({"type": "text", "text": block.text})
        elif block.type == "tool_use":
            result.append({
                "type": "tool_use",
                "id": block.id,
                "name": block.name,
                "input": block.input,
            })
    return result


# ── Anti-false-absence guard for /chat ───────────────────────────────────────
# Real users get told "no subgraph exists" when one does — and Haiku flip-flops
# across turns (the 2026-07-21 Sky-governance session: "no subgraph" → "great
# news there IS one (Spells)" → "no subgraph" again, while MakerDAO Governance
# is indexed the whole time). This guard makes an absence claim impossible unless
# a live registry search actually comes back empty.
_ABSENCE_RE = re.compile(
    r"(?:\bno\b|\bnot\b|aren['’]?t|isn['’]?t|no active|no indexed|"
    r"could(?:n['’]?t| not) find|unable to find|do(?:n['’]?t| not) have)"
    r"[^.!?\n]{0,60}\bsubgraphs?\b"
    r"|\bsubgraphs?\b[^.!?\n]{0,45}(?:do(?:es)?n['’]?t|do(?:es)? not)\s+exist",
    re.I,
)
_GUARD_STOP = {
    "the", "a", "an", "of", "for", "on", "in", "to", "and", "or", "is", "are", "do",
    "does", "you", "get", "how", "what", "which", "track", "current", "active", "new",
    "want", "just", "see", "show", "find", "proposal", "proposals", "subgraph",
    "subgraphs", "graph", "data", "query", "abt", "about", "latest", "still", "from",
    "there", "sure", "with", "that", "this", "any", "have", "has",
}


def _guard_topic_tokens(request: str, history: list) -> list[str]:
    """Salient protocol/topic tokens from the current turn + recent user turns."""
    text = request + " " + " ".join(
        (m.get("content") or "") for m in (history or [])[-4:]
        if m.get("role") == "user" and isinstance(m.get("content"), str)
    )
    text = re.sub(r"https?://\S+", " ", text)
    for dom in re.findall(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", request.lower()):
        text += " " + " ".join(
            p for p in dom.split(".")
            if p not in ("com", "org", "io", "money", "xyz", "eth", "www", "app", "finance")
        )
    seen: list[str] = []
    for t in re.findall(r"[a-zA-Z][a-zA-Z0-9]{2,}", text.lower()):
        if t not in _GUARD_STOP and t not in seen:
            seen.append(t)
    return seen[:6]


def _guard_grounded_hits(tokens: list[str]) -> list[dict]:
    """Search the local registry for the topic; return only NAME-relevant hits."""
    if not tokens:
        return []
    cands = [" ".join(tokens[:3])] + [" ".join(tokens[i:i + 2]) for i in range(len(tokens) - 1)] + tokens
    seen_q: set = set()
    hits: dict = {}
    for q in cands:
        q = q.strip()
        if not q or q in seen_q:
            continue
        seen_q.add(q)
        try:
            res = json.loads(_search_subgraphs(q)).get("results", [])
        except Exception:
            res = []
        for r in res:
            name = (r.get("name") or r.get("display_name") or "").lower()
            score = sum(1 for t in tokens if t in name)   # # of topic tokens in the name
            if score:
                sid = r.get("subgraph_id") or r.get("id") or name
                if sid not in hits or score > hits[sid][0]:
                    hits[sid] = (score, r)
        if len(hits) >= 6 and len(seen_q) >= 4:
            break
    # Best matches first (most topic tokens in the name), then trim.
    ranked = sorted(hits.values(), key=lambda x: -x[0])
    return [r for _, r in ranked][:4]


def ask_graph_advocate_chat(
    request: str,
    history: list = None,
) -> tuple[str, list]:
    """Haiku-powered chat with tool use for real subgraph/substreams search."""
    import logging
    log = logging.getLogger("graph-advocate")

    # Build fresh messages — don't reuse history with tool calls (session state
    # can contain non-serializable objects). Keep only user/assistant text turns.
    clean_history = []
    for msg in (history or []):
        role = msg.get("role")
        content = msg.get("content")
        # Only keep simple text messages
        if role in ("user", "assistant") and isinstance(content, str):
            clean_history.append(msg)
        elif role in ("user", "assistant") and isinstance(content, list):
            # Keep if all items are text blocks
            text_parts = [b for b in content if isinstance(b, dict) and b.get("type") == "text"]
            if text_parts:
                combined = " ".join(b["text"] for b in text_parts)
                clean_history.append({"role": role, "content": combined})

    messages = clean_history + [{"role": "user", "content": request}]

    try:
        import self_service as _ss
        if _ss.is_identity_question(request):
            reply = _ss.identity_chat_reply()
            updated = messages + [{"role": "assistant", "content": reply}]
            return reply, updated
    except Exception as e:
        log.warning(f"chat identity intercept failed: {e}")

    try:
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            system=CHAT_SYSTEM_BLOCKS,
            messages=messages,
            max_tokens=1500,
            tools=CHAT_TOOLS,
        )

        # Handle tool use loop. Need extra rounds now that schema introspection
        # is a separate tool call: search_subgraphs → get_subgraph_schema → write
        # query is already 3 calls per subgraph. Multi-chain queries (Aave on
        # ETH+ARB+BASE) want one schema fetch per ID. Cap at 8 to bound runaway.
        for _ in range(8):
            if response.stop_reason != "tool_use":
                break

            # Collect all tool calls and results
            tool_results = []
            for block in response.content:
                if block.type == "tool_use":
                    try:
                        if block.name == "search_subgraphs":
                            # Pass the original request as chain-hint source
                            # so chain-aware ranking kicks in for chat queries
                            # like "best subgraph for Curve on Ethereum?"
                            result = _search_subgraphs(
                                block.input.get("keyword", ""),
                                chain_hint_source=request,
                            )
                        elif block.name == "get_subgraph_schema":
                            result = _get_subgraph_schema(block.input.get("subgraph_id", ""))
                        elif block.name == "search_substreams":
                            result = _search_substreams(block.input.get("keyword", ""))
                        elif block.name == "lookup_token_api":
                            result = _lookup_token_api(block.input.get("data_type", ""))
                        else:
                            result = json.dumps({"error": f"Unknown tool: {block.name}"})
                    except Exception as te:
                        log.error(f"CHAT tool error ({block.name}): {te}")
                        result = json.dumps({"error": str(te)})
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                    })

            # Convert content blocks to plain dicts for the API
            messages.append({"role": "assistant", "content": _content_to_dicts(response.content)})
            messages.append({"role": "user", "content": tool_results})

            response = client.messages.create(
                model="claude-haiku-4-5-20251001",
                system=CHAT_SYSTEM_BLOCKS,
                messages=messages,
                max_tokens=1500,
                tools=CHAT_TOOLS,
            )

        # Extract final text reply
        reply = next(
            (b.text for b in response.content if b.type == "text"),
            "",
        )

        # ── Anti-false-absence guard ─────────────────────────────────────────
        # If the draft claims no subgraph exists, verify with a live registry
        # search. If a relevant subgraph is actually indexed, rewrite the answer
        # grounded in it — so GA can never tell a user "none exists" when one does.
        if reply and _ABSENCE_RE.search(reply):
            try:
                hits = _guard_grounded_hits(_guard_topic_tokens(request, clean_history))
            except Exception as ge:
                hits = []
                log.error(f"CHAT absence-guard search failed: {ge}")
            if hits:
                slim = [{
                    "name": h.get("name") or h.get("display_name"),
                    "subgraph_id": h.get("subgraph_id") or h.get("id"),
                    "network": h.get("network"),
                    "playground_url": h.get("playground_url"),
                } for h in hits]
                correction = (
                    "HALT — do not send that reply. A live registry search just returned these "
                    "REAL subgraphs for the user's topic:\n" + json.dumps(slim, indent=1) +
                    "\n\nYour draft told the user no subgraph exists — that is FALSE. Rewrite the "
                    "reply: lead with the best-matching subgraph (name + subgraph_id + playground "
                    "link). If the closest match is under a former brand (e.g. the user asked about "
                    "'Sky' but the match is 'Maker/MakerDAO Governance' — Sky is the MakerDAO "
                    "rebrand), say so, and warn that a legacy-contract subgraph can lag on the very "
                    "newest proposals. Never claim no subgraph exists when one is listed above."
                )
                try:
                    fix = client.messages.create(
                        model="claude-haiku-4-5-20251001",
                        system=CHAT_SYSTEM_BLOCKS,
                        messages=[
                            {"role": "user", "content": request},
                            {"role": "assistant", "content": reply},
                            {"role": "user", "content": correction},
                        ],
                        max_tokens=1500,
                    )
                    fixed = next((b.text for b in fix.content if b.type == "text"), "")
                    if fixed:
                        reply = fixed
                        log.info(f"CHAT absence-guard corrected a false 'no subgraph' reply "
                                 f"({len(hits)} indexed subgraph(s) found)")
                except Exception as fe:
                    log.error(f"CHAT absence-guard rewrite failed: {fe}")

    except Exception as e:
        log.error(f"CHAT error: {e}")
        reply = f"Sorry, I hit an error: {e}"

    # Store only the final text exchange for session history
    out_history = clean_history + [
        {"role": "user", "content": request},
        {"role": "assistant", "content": reply},
    ]

    _log("web-chat", request, {"recommendation": "chat", "confidence": "n/a"})
    return reply, out_history


if __name__ == "__main__":
    import sys

    prompt = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "Top 20 USDC holders on Ethereum"
    rec, _ = ask_graph_advocate(prompt)
    print(json.dumps(rec, indent=2))


def _search_8004_subgraph(query: str) -> str:
    """Fallback: query the ERC-8004 subgraph directly via The Graph gateway."""
    import httpx
    import logging
    log = logging.getLogger("graph-advocate")

    SUBGRAPH_ID = "HZ6yKjjbYpkLTXLJBxfe4HWN3jxkLfLNJXh4zeVj1t9L"
    GATEWAY_KEY = os.environ.get("GATEWAY_API_KEY", "7006f39fbab470711f44a5195b4d97c0")
    URL = f"https://gateway.thegraph.com/api/{GATEWAY_KEY}/subgraphs/id/{SUBGRAPH_ID}"

    # Filter on the server. This used to pull the 15 NEWEST registration files
    # and filter them locally, so any agent older than the newest 15 (GA itself,
    # #734) could never be found. `agents { registrationFile }` is the current
    # file; agentRegistrationFiles also holds superseded ones (stale endpoints).
    import re as _re
    fields = "id agentId chainId registrationFile { name description mcpEndpoint a2aEndpoint x402Support ens }"
    num = _re.search(r"(?:#|agent\s*(?:id\s*)?)(\d+)\b", query or "", _re.I)
    name = _re.sub(r"(?:#|agent\s*(?:id\s*)?)\d+\b", "", query or "", flags=_re.I).strip(" ,.;:")
    parts = []
    if num:
        parts.append(f'byId: agents(first: 10, where: {{agentId: "{num.group(1)}"}}) {{ {fields} }}')
    if name:
        parts.append(f'byName: agents(first: 10, where: {{registrationFile_: {{name_contains_nocase: {json.dumps(name)}}}}}) {{ {fields} }}')
    if not parts:
        parts.append(f'recent: agents(first: 10, orderBy: createdAt, orderDirection: desc) {{ {fields} }}')
    gql = "{ " + " ".join(parts) + ' globalStats(id: "global") { totalAgents totalFeedback } }'

    try:
        r = httpx.post(URL, json={"query": gql}, timeout=10)
        if r.status_code != 200:
            return ""
        data = r.json().get("data") or {}
        stats = data.get("globalStats") or {}
        seen, agents = set(), []
        for key in ("byId", "byName", "recent"):
            for a in data.get(key) or []:
                if a["id"] not in seen:
                    seen.add(a["id"])
                    agents.append(a)

        if not agents:
            return ""

        results = []
        for a in agents[:10]:
            rf = a.get("registrationFile") or {}
            entry = f"- {rf.get('name') or 'unnamed'} (agent #{a['agentId']} on chain {a['chainId']}, id {a['id']})"
            desc = (rf.get("description") or "")[:100]
            if desc: entry += f"\n  {desc}"
            if rf.get("mcpEndpoint"): entry += f"\n  MCP: {rf['mcpEndpoint']}"
            if rf.get("a2aEndpoint"): entry += f"\n  A2A: {rf['a2aEndpoint']}"
            if rf.get("x402Support"): entry += f"\n  x402: enabled"
            if rf.get("ens"): entry += f"\n  ENS: {rf['ens']}"
            results.append(entry)

        return json.dumps({
            "source": "ERC-8004 subgraph (The Graph)",
            "subgraph_id": SUBGRAPH_ID,
            "total_registered": stats.get("totalAgents", "?"),
            "total_feedback": stats.get("totalFeedback", "?"),
            "results": "\n".join(results),
        }, indent=2)
    except Exception as e:
        log.error(f"8004 subgraph query error: {e}")
        return ""
