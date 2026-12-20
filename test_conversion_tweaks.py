"""Unit tests for the four conversion tweaks (offline; gateway and RPC mocked)."""
from __future__ import annotations

import os
import time
import unittest
from unittest import mock

os.environ.setdefault("RECOMMENDATIONS_DB", "/tmp/test_advocate.db")
os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import free_preview as fp
import grounded_lookup as gl
import hosted_mcp
import live_preview as lp
import outreach

NOW = int(time.time()) - 60
META = {"_meta": {"block": {"number": 1, "timestamp": NOW}}}
PEPE = "0x6982508145454ce325ddbe47a25d4ec3d2311933"


def clear_cache():
    lp._cache.clear()


class TestTokenFilteredUniswap(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def test_symbol_detection(self):
        self.assertEqual(lp._uni_token_symbol("deepest uniswap venue and volume trend for pepe on ethereum"), "PEPE")
        self.assertEqual(lp._uni_token_symbol("top pepe pools"), "PEPE")
        self.assertIsNone(lp._uni_token_symbol("top uniswap v3 pools on ethereum by volume"))
        self.assertIsNone(lp._uni_token_symbol("top pools by volume"))

    def test_pepe_pools_filtered_by_token_id(self):
        def fetch(sid, query, *a):
            if "tokens(" in query:
                return {"tokens": [{"id": PEPE, "symbol": "PEPE"}]}
            self.assertIn(PEPE, query)
            pool = {"id": "0x11950d141ecb863f01007add7d1a342041227b58", "feeTier": "3000",
                    "volumeUSD": "5759645981", "totalValueLockedUSD": "27866998",
                    "token0": {"symbol": "PEPE"}, "token1": {"symbol": "WETH"}}
            return {**META, "a": [pool], "b": []}
        with mock.patch.object(lp, "_fetch", side_effect=fetch):
            out = lp.build("uniswap", "deepest uniswap venue and volume trend for pepe on ethereum")
        self.assertIsNotNone(out)
        self.assertIn("PEPE", out["scope"])
        self.assertEqual(out["rows"][0]["pool"], "PEPE/WETH")

    def test_generic_question_stays_generic(self):
        spec = None
        with mock.patch.object(lp, "_fetch", return_value=None):
            spec = lp._uniswap("top uniswap v3 pools on ethereum by volume", 3)
        self.assertIsNotNone(spec)
        self.assertNotIn("containing", spec["scope"])


class TestPolymarketTraders(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def test_top_traders_uses_pnl_subgraph(self):
        data = {**META, "accounts": [
            {"id": "0xe907", "realizedPnl": "13664086.91", "tradesQuantity": "12717417",
             "scaledCollateralVolume": "571710000", "lastTradedTimestamp": str(NOW)}]}
        with mock.patch.object(lp, "_fetch", return_value=data) as f:
            out = lp.build("polymarket", "top polymarket traders right now with skill scores")
        self.assertEqual(f.call_args[0][0], lp.POLYMARKET_PNL)
        self.assertEqual(out["rows"][0]["trader"], "0xe907")
        self.assertIn("realized PnL", out["scope"])

    def test_protocol_totals_unchanged(self):
        spec = lp._polymarket("how big is polymarket overall stats", 3)
        self.assertEqual(spec["subgraph_id"], lp.POLYMARKET_MAIN)


class TestCurveAndX402(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def test_topics_registered(self):
        self.assertIn("curve", lp.topics())
        self.assertIn("x402", lp.topics())
        self.assertEqual(fp._match_topic("what are the top curve pools by volume?")[0], "curve")
        self.assertEqual(fp._match_topic("top x402 recipients by payments")[0], "x402")

    def test_curve_drops_misscaled_pools(self):
        data = {**META, "pools": [
            {"id": "0xcnc", "name": "Curve.fi Factory Crypto Pool: CNC/ETH",
             "cumulativeVolumeUSD": "649778409979", "cumulativeFeesUSD": "553178"},
            {"id": "0xfxn", "name": "Curve.fi Factory Crypto Pool: FXN/ETH",
             "cumulativeVolumeUSD": "114644541492", "cumulativeFeesUSD": "265547359570"},
            {"id": "0x3pool", "name": "Curve.fi DAI/USDC/USDT",
             "cumulativeVolumeUSD": "153760875551", "cumulativeFeesUSD": "38059925"},
        ]}
        with mock.patch.object(lp, "_fetch", return_value=data) as f:
            out = lp.build("curve", "what are the top curve pools by volume?")
        self.assertEqual(f.call_args[0][0], lp.CURVE_ETH)
        self.assertEqual([r["pool"] for r in out["rows"]], ["DAI/USDC/USDT"])
        self.assertIn("pools(", out["query"])

    def test_x402_recipients_and_daily(self):
        rec = lp._x402("top x402 recipients by payments", 3)
        self.assertIn("role: RECIPIENT", rec["query"])
        daily = lp._x402("x402 stats: daily payments and volume", 3)
        self.assertIn("x402DailyStats_collection", daily["query"])
        self.assertIsNone(lp._x402("x402 payments to 0x66fa4d79ca84016b42352be33c908dd812952ec8", 3))
        data = {**META, "x402AddressSummaries": [
            {"address": "0x66fa", "role": "RECIPIENT", "totalPayments": "31551468",
             "totalVolumeDecimal": "415844.57", "lastPaymentTimestamp": str(NOW)}]}
        with mock.patch.object(lp, "_fetch", return_value=data):
            out = lp.build("x402", "top x402 recipients by payments")
        self.assertEqual(out["rows"][0]["recipient"], "0x66fa")


class TestLidoOracleAndQueue(unittest.TestCase):
    def setUp(self):
        clear_cache()

    def test_oracle_gap_rows(self):
        oracle = hex(int(1.252508602 * 10**36))[2:].rjust(64, "0")
        cl_words = [0, int(0.998917 * 10**18), 0, NOW, 0]
        cl = "".join(hex(w)[2:].rjust(64, "0") for w in cl_words)
        with mock.patch.object(lp, "_rpc_calls", return_value=["0x" + oracle, "0x" + cl]):
            out = lp.build("lido-lend", "lido lend oracle gap between steth market price and the oracle")
        self.assertIsNotNone(out)
        self.assertEqual(out["rows"][2]["value"], "-10.83 bps")
        self.assertEqual(out["source"]["kind"], "rpc")
        self.assertTrue(out["query"].startswith("eth_call"))

    def test_settlement_queue_rows(self):
        count = "0x" + hex(10)[2:].rjust(64, "0")
        root = "0x" + "a90f96b5fcd5bdc0aae788c0485786b0e546d950".rjust(64, "0") + "0" * 64
        settlements = {"settlements": [{"timestamp": str(NOW), "borrower": {"id": "0x83dd"},
                                        "debtCanceled": "2.0", "collateralSeized": "1.6",
                                        "transactionHash": "0xabc"}]}
        with mock.patch.object(lp, "_rpc_calls", return_value=[count, root]), \
                mock.patch.object(lp, "_fetch", return_value=settlements):
            out = lp.build("lido-lend", "lido lend settlement queue")
        self.assertEqual(out["rows"][0]["value"], 10)
        self.assertEqual(out["rows"][0]["queue_root"], "0xa90f96b5fcd5bdc0aae788c0485786b0e546d950")
        self.assertEqual(out["rows"][1]["borrower"], "0x83dd")

    def test_rpc_failure_falls_back_silently(self):
        with mock.patch.object(lp, "_rpc_calls", return_value=None):
            self.assertIsNone(lp.build("lido-lend", "lido lend oracle gap"))


class TestGraphqlAndCopy(unittest.TestCase):
    def test_graphql_included_when_asked(self):
        live = {"query": "{ pools { id } }", "row_count": 3, "source": {"name": "Curve"}}
        with mock.patch.object(lp, "build", return_value=live):
            out = fp.build("Give me the GraphQL query for top curve pools", "t-gql")
        self.assertEqual(out["graphql_query"]["query"], "{ pools { id } }")
        self.assertTrue(out["graphql_query"]["live"])
        self.assertEqual(out["preview_kind"], "live_rows")

    def test_graphql_example_when_no_live_rows(self):
        with mock.patch.object(lp, "build", return_value=None):
            out = fp.build("What GraphQL query lists the top ENS domains?", "t-gql2")
        self.assertIn("graphql_query", out)
        self.assertFalse(out["graphql_query"]["live"])

    def test_not_added_when_not_asked(self):
        with mock.patch.object(lp, "build", return_value=None):
            out = fp.build("top curve pools by volume", "t-gql3")
        self.assertNotIn("graphql_query", out)
        self.assertEqual(out["preview_kind"], "source_recommendation")

    def test_copy_no_longer_claims_every_request_has_live_rows(self):
        import pathlib
        root = pathlib.Path(__file__).parent
        for f in ("pay_snippets.py", "a2a_server.py"):
            text = (root / f).read_text()
            self.assertNotIn("every unpaid request gets the live top-3 rows", text)
            self.assertNotIn("every unpaid call returns a free live top-3 preview", text)
        import pay_snippets
        self.assertIn("source recommendation", pay_snippets.FREE_RULE)


class TestGroundedRefChain(unittest.TestCase):
    REQ = ('data.onchain_query: on Base (chain 8453), which tokens does the Uniswap V3 pool '
           '0xfbb6eed8e7aa03b138556eedaf5d271a5e1e43ef hold? Reply with only a JSON object '
           '{"ref":"pabc123","token0": "0x...", "token1": "0x...", "fee_tier": 0, "chain_id": 0}')

    def gw(self, sid, query):
        return {"pool": {"id": "0xfbb6", "feeTier": "500",
                         "token0": {"id": "0xusdc", "symbol": "USDC"},
                         "token1": {"id": "0xcbbtc", "symbol": "cbBTC"}}}

    def test_echoes_ref_and_chain_id(self):
        out = gl.answer(self.REQ, gql=self.gw)
        self.assertEqual(out["ref"], "pabc123")
        self.assertEqual(out["chain_id"], 8453)
        self.assertEqual(out["fee_tier"], 500)

    def test_absent_keys_not_added(self):
        req = self.REQ.replace('"ref":"pabc123",', "").replace(', "chain_id": 0', "")
        out = gl.answer(req, gql=self.gw)
        self.assertNotIn("ref", out)
        self.assertNotIn("chain_id", out)

    def test_undetermined_still_echoes(self):
        out = gl.answer(self.REQ, gql=lambda s, q: {"pool": None})
        self.assertEqual(out["status"], "could_not_determine")
        self.assertEqual(out["ref"], "pabc123")
        self.assertEqual(out["chain_id"], 8453)

    def test_fill_generic_path(self):
        out = gl.fill_caller_meta({"ref": None, "chain_id": None, "balance": "1"}, self.REQ)
        self.assertEqual(out, {"ref": "pabc123", "chain_id": 8453, "balance": "1"})


class TestHostedMcp(unittest.TestCase):
    def test_annotations_in_source(self):
        import pathlib
        text = (pathlib.Path(__file__).parent / "a2a_server.py").read_text()
        self.assertEqual(text.count('"annotations": {"readOnlyHint": True},'), 3)
        self.assertIn('method == "tools/call"', text)

    def test_recommend_and_compare(self):
        res, err = hosted_mcp.call("recommend_npm_package", {"protocol": "aave"})
        self.assertIsNone(err)
        self.assertEqual(res["structuredContent"]["package"], "graph-aave-mcp")
        res, err = hosted_mcp.call("compare_graph_services", {"use_case": "Aave liquidations"})
        self.assertIsNone(err)
        ranked = res["structuredContent"]["ranked"]
        self.assertEqual(ranked[0]["rank"], 1)
        self.assertIn("graph-aave-mcp", [r["service"] for r in ranked[:3]])

    def test_route_returns_preview_and_payment(self):
        preview = {"preview_kind": "live_rows", "live_preview": {"rows": [1]}}
        with mock.patch("free_preview.build", return_value=preview):
            res, err = hosted_mcp.call("route_data_request", {"request": "top curve pools"})
        self.assertIsNone(err)
        sc = res["structuredContent"]
        self.assertEqual(sc["free_preview"], preview)
        self.assertIn("POST https://graphadvocate.com/route", sc["paid_execution"]["endpoint"])
        self.assertIn("$0.01", sc["paid_execution"]["price"])

    def test_bad_args_and_unknown_tool(self):
        res, err = hosted_mcp.call("route_data_request", {})
        self.assertEqual(err["code"], -32602)
        res, err = hosted_mcp.call("nope", {})
        self.assertEqual(err["code"], -32602)


class TestOutreachRelevance(unittest.TestCase):
    def rel(self, name, desc):
        return outreach.is_relevant_target({"name": name, "description": desc})

    def test_keeps_relevant(self):
        self.assertTrue(self.rel("Scry Wallet Intelligence", "x402 Solana wallet intelligence API with on-chain forensics"))
        self.assertTrue(self.rel("PolyEdge", "Polymarket quantitative intelligence and DeFi yields"))
        self.assertTrue(self.rel("Subgraph helper", "Find the right subgraph and run GraphQL"))

    def test_skips_unrelated(self):
        self.assertFalse(self.rel("LC StudioS FOCUS Gateway", "Approved facts about LC StudioS, a video production company: services and starting prices"))
        self.assertFalse(self.rel("Pairdock CRM Duplicate Checker", "Free CSV duplicate detection for companies, market data prices"))
        self.assertFalse(self.rel("QuoteCompare", "Compare insurance quotes and prices across providers"))
        self.assertFalse(self.rel("JWT Service", "composes bcrypt + python-jose, crypto, jwt"))
        self.assertFalse(self.rel("Hotel deals", "Independent hotels and villas, live availability"))

    def test_registry_search_uses_filter(self):
        rows = [
            {"name": "Video", "description": "video production studio prices", "url": "https://v.example"},
            {"name": "DeFi data", "description": "DeFi yields and on-chain data via subgraphs", "url": "https://d.example"},
        ]
        with mock.patch.object(outreach, "_get", return_value=(200, {"agents": rows}, None)):
            kept = outreach.search_a2a_registry()
        self.assertEqual([k["name"] for k in kept], ["DeFi data"])


if __name__ == "__main__":
    unittest.main()
