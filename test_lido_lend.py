"""Lido Lend: routing, free preview, paid endpoints, live-read math. Offline (all I/O mocked).
Run: python test_lido_lend.py"""
from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest import mock

os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import lido_lend_intel as L

WAD = 10**18


def _w(*vals):
    return "0x" + "".join(L._w(v) for v in vals)


# ── synthetic chain state ───────────────────────────────────────────────────
MARKET = {"tsa": 1000 * WAD, "tss": 1000 * WAD * 10**6, "tba": 400 * WAD, "tbs": 400 * WAD * 10**6,
          "last_update": 1_800_000_000, "fee": WAD // 10}
BLOCK_TS = MARKET["last_update"] + 600
PRICE = 125 * 10**34           # 1.25 WETH per wstETH at 1e36 scale
RATE = 209_000_000             # ~0.66% APR per second, WAD
BORROWERS = {
    "0x" + "a" * 40: (0, 80 * WAD * 10**6, 76 * WAD),    # shares ~80 WETH debt, 76 wstETH
    "0x" + "b" * 40: (0, 37 * WAD * 10**6, 41 * WAD),
}


def _fake_call(to: str, data: str) -> str | None:
    sel = data[2:10]
    if sel == L._SEL["market"]:
        m = MARKET
        return _w(m["tsa"], m["tss"], m["tba"], m["tbs"], m["last_update"], m["fee"])
    if sel == L._SEL["price"]:
        return _w(PRICE)
    if sel == L._SEL["latestRoundData"]:
        return _w(1, 998 * 10**15, 0, BLOCK_TS - 100, 1)
    if sel == L._SEL["rateAtTarget"]:
        return _w(400_000_000)
    if sel in (L._SEL["isFrozen"], L._SEL["isPaused"], L._SEL["hasBadDebt"]):
        return _w(0)
    if sel == L._SEL["supplyCap"]:
        return _w(5000 * WAD)
    if sel == L._SEL["maxDeposit"]:
        return _w(3980 * WAD)
    if sel == L._SEL["settlementBorrowersCount"]:
        return _w(len(BORROWERS))
    if sel == L._SEL["nextSettlementBorrower"]:
        return _w(int("a" * 40, 16), 0, 10, 10)
    if sel in (L._SEL["totalAssets"], L._SEL["totalSupply"]):
        return _w(20 * WAD)
    if sel == L._SEL["isSettlementEnabled"]:
        return _w(1)
    if sel == L._SEL["borrowRateView"]:
        return _w(RATE)
    if sel == L._SEL["balanceOf"]:
        return _w(0)
    if sel == L._SEL["position"]:
        who = "0x" + data[-40:]
        s, b, c = BORROWERS.get(who, (0, 0, 0))
        return _w(s, b, c)
    if sel == L._SEL["positionOf"]:
        who = "0x" + data[-40:]
        _, b, c = BORROWERS.get(who, (0, 0, 0))
        return _w(c, 0, 0, 0, 0, 0, 0, 0, 1 if who.startswith("0xaaa") else 0, 0, 0)
    return None


async def _fake_batch(client, calls, block, required, prefer=None):
    return [_fake_call(to, data) for to, data in calls]


async def _fake_block(client):
    return 26_557_294, BLOCK_TS, "https://rpc.test"


def _fake_gql_factory(positions_known=True):
    async def _gql(client, query):
        if "positions(where" in query:   # position endpoint
            return {"_meta": {"block": {"number": 1, "timestamp": BLOCK_TS}},
                    "market": {"totalSupplyShares": str(MARKET["tss"])},
                    "positions": [], "supplies": [], "withdraws": [], "borrows": [
                        {"timestamp": str(BLOCK_TS - 50), "amount": "13.0", "transactionHash": "0x01"}],
                    "repays": [], "supplyCollaterals": [], "withdrawCollaterals": [], "asBorrower": [],
                    "asLender": [], "liquidations": [], "collateralActivationEvents": []} if positions_known else {
                    "_meta": {}, "market": {"totalSupplyShares": "1"}}
        return {
            "_meta": {"block": {"number": 26557290, "timestamp": BLOCK_TS - 30}, "hasIndexingErrors": False},
            "market": {"totalSupplyShares": str(MARKET["tss"]), "activeSupplierCount": 4,
                       "cumulativeSettledDebt": str(2 * WAD), "cumulativeBadDebt": "0",
                       "cumulativeSettledCollateral": "0", "cumulativeInterest": "0"},
            "positions": [{"account": {"id": a}} for a in BORROWERS],
            "settlements": [], "liquidations": [],
            "marketDailySnapshots": [
                {"date": 1796342400, "totalSupply": "1020", "totalBorrow": "396", "utilization": "0.389",
                 "borrowAPY": "0.0066", "supplyAPY": "0.0023", "dailySupplied": str(70 * 10**15),
                 "dailyBorrowed": str(373 * WAD), "dailyWithdrawn": "0", "dailyRepaid": "0",
                 "dailyCollateralDeposited": "0", "dailyCollateralWithdrawn": "0", "dailyInterest": "0",
                 "dailySettledDebt": "0", "dailyLiquidatedRepaid": "0", "activeBorrowerCount": 3, "eventCount": 9}],
            "vaults": [], "guardianSignals_collection": [],
        }
    return _gql


def _patched(positions_known=True):
    return mock.patch.multiple(L, _gql=_fake_gql_factory(positions_known), _eth_batch=_fake_batch,
                               _rpc_block=_fake_block)


class TestDetection(unittest.TestCase):
    def test_positive(self):
        for q in ("Lido Lend borrower health", "lido-lend utilization", "LidoLend settlements",
                  "which Lido borrowers are close to liquidation?", "lido lending rates for wstETH collateral"):
            self.assertTrue(L.is_lido_lend_question(q), q)

    def test_negative(self):
        for q in ("stETH staking APR on Lido", "Aave wstETH borrow rate", "Lido holders by stETH balance",
                  "Morpho lido wsteth vault collateral", "top uniswap pools", "lido DAO votes"):
            self.assertFalse(L.is_lido_lend_question(q), q)


class TestRouteRec(unittest.TestCase):
    def test_health_question(self):
        rec = L.route_rec("Lido Lend borrower health")
        self.assertEqual(rec["recommendation"], "subgraph-registry")
        self.assertEqual(rec["query_ready"]["tool"], "execute_query_by_subgraph_id")
        self.assertEqual(rec["query_ready"]["args"]["subgraph_id"], L.SUBGRAPH_ID)
        self.assertIn("healthFactor", rec["query_ready"]["args"]["query"])
        self.assertIn("/lido-lend", json.dumps(rec["alternatives"]))
        self.assertIn(L.SUBGRAPH_ID, rec["endpoint"])

    def test_address_and_settlement_variants(self):
        rec = L.route_rec("Lido Lend position of 0x83DDF9B39DA1607DB2C52FBA53D1852E38D18157")
        q = rec["query_ready"]["args"]["query"]
        self.assertIn('account: "0x83ddf9b39da1607db2c52fba53d1852e38d18157"', q)
        self.assertIn("/lido-lend/position", rec["alternatives"][0]["service"])
        self.assertIn("settlements(", L.route_rec("recent lido lend settlements")["query_ready"]["args"]["query"])
        self.assertIn("marketDailySnapshots", L.route_rec("lido lend daily history")["query_ready"]["args"]["query"])

    def test_not_lido_lend(self):
        self.assertIsNone(L.route_rec("Aave V3 liquidations on Ethereum"))


class TestAdvocateRouting(unittest.TestCase):
    def test_deterministic_no_model_call(self):
        import advocate
        with mock.patch.object(advocate.client.messages, "create",
                               side_effect=AssertionError("model must not be called")), \
             mock.patch.object(advocate, "_execute_recommendation", return_value=None), \
             mock.patch.object(advocate, "_auto_search", side_effect=AssertionError("no search")):
            rec, msgs = advocate.ask_graph_advocate("Lido Lend borrower health")
        self.assertEqual(rec["query_ready"]["args"]["subgraph_id"], L.SUBGRAPH_ID)
        self.assertIn("feedback", rec)
        self.assertEqual(msgs[-1]["role"], "assistant")

    def test_fallback_router(self):
        import advocate
        rec = advocate._fallback_route("lido lend liquidation risk")
        self.assertEqual(rec["query_ready"]["args"]["subgraph_id"], L.SUBGRAPH_ID)

    def test_prompt_mentions_rule(self):
        import advocate
        self.assertIn("LIDO LEND ROUTING RULE", advocate.SYSTEM_PROMPT if hasattr(advocate, "SYSTEM_PROMPT")
                      else json.dumps(advocate.SYSTEM_BLOCKS))


class TestFreePreview(unittest.TestCase):
    def setUp(self):
        import free_preview as fp
        self.fp = fp
        with fp._lock:
            fp._hits.clear()
            fp._day.update(d="", n=0)

    def test_topics(self):
        m = lambda q: self.fp._match_topic(q.lower())[0]
        self.assertEqual(m("Lido Lend borrower health"), "lido-lend")
        self.assertEqual(m("lido lending liquidation risk"), "lido-lend")
        self.assertEqual(m("what is the stETH staking APR on Lido"), "lido")
        self.assertEqual(m("compound lending markets"), "lending")
        self.assertEqual(m("Aave wstETH borrow rates"), "aave")

    def test_static_preview_points_at_lido_lend(self):
        with mock.patch.dict(os.environ, {"GA_LIVE_PREVIEW": "0"}):
            b = self.fp.build("Lido Lend borrower health", "t-ll")
        self.assertIn("CYN2yvoi", b["teaser"])
        self.assertIn("/lido-lend", b["teaser"])
        self.assertEqual(b["example"]["request"]["path"], "/lido-lend/position")

    def test_staking_preview_points_at_official_subgraph(self):
        with mock.patch.dict(os.environ, {"GA_LIVE_PREVIEW": "0"}):
            b = self.fp.build("what is the stETH staking APR on Lido", "t-lido")
        self.assertIn("Sxx812Xg", b["teaser"])

    def test_live_spec(self):
        import live_preview as lp
        spec = lp._SPECS["lido-lend"]("lido lend borrower health", 3)
        self.assertEqual(spec["subgraph_id"], L.SUBGRAPH_ID)
        self.assertIn("healthFactor", spec["query"])
        self.assertIsNone(lp._SPECS["lido-lend"]("lido lend 0x83ddf9b39da1607db2c52fba53d1852e38d18157", 3))
        rows = spec["rows"]({"markets": [{"totalSupply": "1020.2", "totalBorrow": "396.9", "utilization": "0.389",
                                          "borrowAPY": "0.0066", "activeBorrowerCount": 3,
                                          "controller": {"paused": False, "frozen": False}}],
                             "positions": [{"account": {"id": "0xa"}, "borrow": "80", "collateralBD": "75.6",
                                            "healthFactor": "1.1596", "ltv": "0.845"}]})
        self.assertEqual(rows[0]["utilization_pct"], 38.9)
        self.assertEqual(rows[1]["health_factor"], 1.1596)


class TestMath(unittest.TestCase):
    def test_share_conversions_round_like_morpho(self):
        self.assertEqual(L.to_assets_down(10**6, 0, 0), 1)  # virtual asset 1, virtual shares 1e6
        self.assertEqual(L.to_assets_up(1, 1, 0), 1)
        self.assertEqual(L.to_assets_down(1, 1, 0), 0)

    def test_accrue(self):
        out = L.accrue(MARKET, RATE, BLOCK_TS)
        interest = out["tba"] - MARKET["tba"]
        self.assertGreater(interest, 0)
        self.assertEqual(out["tsa"] - MARKET["tsa"], interest)
        self.assertGreater(out["tss"], MARKET["tss"])  # fee shares minted
        self.assertEqual(L.accrue(MARKET, RATE, MARKET["last_update"])["tba"], MARKET["tba"])

    def test_health(self):
        h = L.position_health(80 * WAD * 10**6, 76 * WAD, MARKET, PRICE, 0.998)
        # debt ~80, collateral value 95, max borrow 93.1 → HF ~1.1638
        self.assertAlmostEqual(h["health_factor"], 1.1638, places=3)
        self.assertAlmostEqual(h["ltv"], 80 / 95, places=4)
        self.assertAlmostEqual(h["liquidation_price_drop_pct"], (1 - 1 / 1.16375) * 100, places=1)
        self.assertAlmostEqual(h["health_factor_at_market_price"], 1.1638 * 0.998, places=3)
        self.assertIsNone(L.position_health(0, WAD, MARKET, PRICE)["health_factor"])
        self.assertEqual(L._risk_band(0.99), "liquidatable")
        self.assertEqual(L._risk_band(1.04), "high")


class TestReport(unittest.TestCase):
    def setUp(self):
        L._cache.clear()

    def test_market_report(self):
        with _patched():
            r = asyncio.run(L.lido_lend_market_report())
        self.assertFalse(r["cached"])
        rows = r["borrowers"]["riskiest_first"]
        self.assertEqual(len(rows), 2)
        self.assertLessEqual(rows[0]["health_factor"], rows[1]["health_factor"])
        self.assertTrue(rows[0]["next_to_settle"])
        self.assertAlmostEqual(r["market"]["oracle"]["price_weth_per_wsteth"], 1.25)
        self.assertAlmostEqual(r["market"]["oracle_vs_market"]["gap_bps"], -20.0, places=1)
        self.assertEqual(r["market"]["supply_cap_weth"], 5000.0)
        self.assertFalse(r["controller"]["paused"])
        self.assertEqual(r["controller"]["settlement_queue"]["root"], "0x" + "a" * 40)
        self.assertGreater(r["market"]["interest_accrued_since_last_update_weth"], 0)
        day = r["history_30d"]["daily"][0]
        self.assertEqual(day["borrowed_weth"], 373.0)      # normalized from wei
        self.assertEqual(day["supplied_weth"], 0.07)
        self.assertEqual(r["source"]["subgraph_id"], L.SUBGRAPH_ID)
        with _patched():
            self.assertTrue(asyncio.run(L.lido_lend_market_report())["cached"])

    def test_position(self):
        with _patched():
            p = asyncio.run(L.lido_lend_position("0x" + "A" * 40))
        self.assertEqual(p["address"], "0x" + "a" * 40)
        self.assertTrue(p["settlement"]["is_next_to_settle"])
        self.assertTrue(p["settlement"]["in_settlement_queue"])
        self.assertGreater(p["health"]["health_factor"], 1)
        self.assertEqual(p["recent_events"][0]["type"], "borrow")

    def test_position_errors(self):
        with self.assertRaises(L.LidoLendIntelError):
            asyncio.run(L.lido_lend_position("nope"))
        with _patched(positions_known=False), self.assertRaises(L.LidoLendIntelError):
            asyncio.run(L.lido_lend_position("0x" + "c" * 40))

    def test_upstream_outage_raises(self):
        async def dead(client):
            raise L.LidoLendUpstreamError("Ethereum RPC unavailable")
        with mock.patch.multiple(L, _gql=_fake_gql_factory(), _rpc_block=dead), \
             self.assertRaises(L.LidoLendUpstreamError):
            asyncio.run(L.lido_lend_market_report())


class TestRpcFallback(unittest.TestCase):
    def test_batch_falls_through_to_next_rpc(self):
        import httpx
        seen = []

        def handler(req: httpx.Request):
            seen.append(str(req.url))
            if "publicnode.com" in str(req.url) and "ethereum-rpc" not in str(req.url):
                return httpx.Response(503)
            body = json.loads(req.content)
            return httpx.Response(200, json=[{"jsonrpc": "2.0", "id": c["id"], "result": _w(7)} for c in body])

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
                return await L._eth_batch(c, [(L.CORE, "0x00"), (L.CORE, "0x01")], 1, required={0})
        out = asyncio.run(run())
        self.assertEqual(L._uint(out[0]), 7)
        self.assertEqual(len(seen), 2)

    def test_required_revert_tries_next_then_raises(self):
        import httpx

        def handler(req):
            body = json.loads(req.content)
            return httpx.Response(200, json=[{"jsonrpc": "2.0", "id": c["id"], "error": {"code": 3}} for c in body])

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
                return await L._eth_batch(c, [(L.CORE, "0x00")], 1, required={0})
        with self.assertRaises(L.LidoLendUpstreamError):
            asyncio.run(run())


class TestServerWiring(unittest.TestCase):
    def test_catalog_prices_unchanged_and_new(self):
        import a2a_server as srv
        self.assertEqual(srv._PAID_CATALOG["lido-lend"]["price"], "$0.05")
        self.assertEqual(srv._PAID_CATALOG["lido-lend"]["amount"], "50000")
        self.assertEqual(srv._PAID_CATALOG["lido-lend/position"]["price"], "$0.01")
        self.assertEqual(srv._PAID_CATALOG["lido-lend/position"]["amount"], "10000")
        self.assertEqual(srv._PAID_CATALOG["ask"]["price"], "$0.05")
        self.assertEqual(srv.X402_PRICE_CENTS, 1)
        self.assertIn("lido", srv._bazaar_service_metadata("/lido-lend")["tags"])
        self.assertIn("lido", srv._bazaar_service_metadata("/lido-lend/position")["tags"])
        self.assertEqual(srv._pick_output_example("Lido Lend borrower health")[0], "lido-lend")
        self.assertEqual(srv._pick_output_example(
            "lido lend health of 0x83ddf9b39da1607db2c52fba53d1852e38d18157")[0], "lido-lend/position")

    def _client(self):
        import x402.http.middleware.fastapi as mw
        import a2a_server
        from starlette.testclient import TestClient
        with mock.patch.object(mw, "PaymentMiddlewareASGI", lambda app, **kw: app):
            app = a2a_server.build_app()
        return TestClient(app)

    def test_discovery_lists_both(self):
        c = self._client()
        wk = c.get("/.well-known/x402").json()["resources"]
        self.assertTrue(any(u.endswith("/lido-lend") for u in wk))
        self.assertTrue(any(u.endswith("/lido-lend/position") for u in wk))
        paths = c.get("/openapi.json").json()["paths"]
        self.assertEqual(paths["/lido-lend"]["post"]["x-payment-info"]["price"]["amount"], "0.05")
        self.assertEqual(paths["/lido-lend/position"]["post"]["x-payment-info"]["price"]["amount"], "0.01")

    def test_handlers_never_2xx_on_failure(self):
        c = self._client()
        r = c.post("/lido-lend/position", json={})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(c.post("/lido-lend/position", json={"address": "bad"}).status_code, 400)

        async def outage(*a, **k):
            raise L.LidoLendUpstreamError("rpc down")
        with mock.patch.object(L, "lido_lend_market_report", outage):
            r = c.post("/lido-lend", json={})
        self.assertEqual(r.status_code, 502)
        self.assertIn("not charged", r.json()["message"])
        with mock.patch.object(L, "lido_lend_position", outage):
            self.assertEqual(c.post("/lido-lend/position",
                                    json={"address": "0x" + "a" * 40}).status_code, 502)

        async def boom(*a, **k):
            raise ValueError("x")
        with mock.patch.object(L, "lido_lend_market_report", boom):
            self.assertEqual(c.post("/lido-lend", json={}).status_code, 502)

        async def ok(*a, **k):
            return {"protocol": "Lido Lend"}
        with mock.patch.object(L, "lido_lend_market_report", ok):
            r = c.post("/lido-lend", json={})
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
