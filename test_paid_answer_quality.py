"""Paid-answer quality: self-service /route, truncation/fallback cache,
/ask warehouse coverage, and /onchain-x402/address missing-settlement note.

Offline. Gateway, model, and x402-watch are mocked. No paid calls.
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import date
from unittest import mock

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("RECOMMENDATIONS_DB", "/tmp/test_advocate.db")

BUYER_ROUTE = "What data services do you offer and how do I integrate via x402?"
BUYER_ASK = "How many settlement rows are in the warehouse and what is the date range?"
X402_RECIPIENTS = {
    "_meta": {"block": {"number": 1, "timestamp": 4102444800}},
    "x402AddressSummaries": [
        {"address": "0xaaa", "role": "RECIPIENT", "totalPayments": "99",
         "totalVolumeDecimal": "1.23", "lastPaymentTimestamp": "1780500000"},
    ],
}


class TestSelfServiceDetection(unittest.TestCase):
    def test_buyer_question_is_self_service(self):
        import self_service as ss
        self.assertTrue(ss.is_self_service_question(BUYER_ROUTE))
        self.assertTrue(ss.is_self_service_question("How do I integrate via x402?"))
        self.assertTrue(ss.is_self_service_question("What does Graph Advocate charge for /route?"))

    def test_clear_self_service_variants_are_true(self):
        import self_service as ss
        for q in (
            "what do you charge",
            "how do I pay for Graph Advocate with x402",
            "list your paid endpoints",
            "What services do you provide?",
            "How much does /route cost?",
            "Do you support prepaid API keys?",
            "what is the price of /ask",
            "how do prepaid keys work",
            "can I pay with an API key",
            "How much does /lido-lend cost?",
            "How do I call /ask?",
            "How much is /lido-lend/position?",
            "How much does `/ask` cost?",
            "price of \"/route\"",
        ):
            self.assertTrue(ss.is_self_service_question(q), q)

    def test_data_questions_are_not_self_service(self):
        import self_service as ss
        for q in (
            "top x402 services by payments on Base",
            "top x402 recipients",
            "top x402 recipients on Base",
            "How much x402 volume today?",
            "top Uniswap V3 pools on Ethereum by volume",
            "Best subgraph for Uniswap V3 on Arbitrum?",
            "Can you show me the top x402 recipients on Base?",
            "Can you give me daily x402 volume on Base?",
            "Can you tell me the price of WETH on Uniswap V3?",
            "How do I use The Graph to query Aave V3 borrow rates?",
            "Could you find the endpoint for a Uniswap V4 subgraph?",
            "Which subgraph do you recommend for token prices on Arbitrum?",
            "Please show me Aave V3 markets on Ethereum",
            "Could you list the top Uniswap V3 pools by volume?",
            "What services does Aave provide?",
            "How much does it cost to borrow WETH on Aave?",
            "Which protocols support API keys?",
            "What is the price of ETH?",
            "Lido Lend borrow rate",
            "What is the bid/ask price for ETH on Hyperliquid?",
            "Show me bid/ask spread cost on Uniswap WETH pools",
            "average price/route for swaps on 1inch",
            "Compare the pricing of WETH on https://app.uniswap.org/routes",
            "How much volume did /onchain-x402/address settle last week?",
            "How much USDC did wallets send to /route in October?",
            "What services do you provide data for on Solana?",
            "What do you provide for Solana DEX trades?",
            "can I pay with an API key on Alchemy?",
            "bid/ask spread on Hyperliquid ETH",
            "What is the price/route for a 1inch swap?",
            "How much did /ask return for top recipients last week?",
            "What services do you provide on Base?",
            "can I pay with an API key for Infura?",
        ):
            self.assertFalse(ss.is_self_service_question(q), q)

    def test_answer_lists_catalog_prices_and_prepaid(self):
        import a2a_server as srv
        import self_service as ss
        rec = ss.route_answer(BUYER_ROUTE)
        self.assertEqual(rec["recommendation"], "introduction")
        self.assertTrue(rec["_self_service"])
        paths = {e["path"] for e in rec["paid_endpoints"]}
        self.assertIn("/route", paths)
        self.assertIn("/ask", paths)
        self.assertIn("/onchain-x402/address", paths)
        by_path = {e["path"]: e for e in rec["paid_endpoints"]}
        self.assertEqual(by_path["/ask"]["price"], srv._PAID_CATALOG["ask"]["price"])
        self.assertEqual(by_path["/route"]["price"], f"${srv.X402_PRICE_CENTS / 100:.2f}")
        self.assertIn("PAYMENT-SIGNATURE", rec["reason"])
        self.assertIn("ga_live_", rec["reason"])
        self.assertIn("/billing/checkout", rec["reason"])
        self.assertNotIn("Keyword-based fallback", rec["reason"])
        self.assertNotIn("uniswap-v3", rec["reason"].lower())
        # Never invent a path that is not in the catalog.
        catalog_paths = {e.get("path") for e in srv._PAID_CATALOG.values()}
        self.assertTrue(paths <= catalog_paths)


class TestLivePreviewDoesNotHijackSelfService(unittest.TestCase):
    def setUp(self):
        import live_preview as lp
        with lp._cache_lock:
            lp._cache.clear()

    def test_buyer_question_does_not_fetch_recipient_rows(self):
        import live_preview as lp
        with mock.patch.object(lp, "_fetch", return_value=X402_RECIPIENTS) as f:
            self.assertIsNone(lp.build_paid(BUYER_ROUTE))
            self.assertIsNone(lp._x402(BUYER_ROUTE.lower()))
        self.assertEqual(f.call_count, 0)

    def test_ranking_questions_still_use_recipient_query(self):
        import live_preview as lp
        spec = lp._x402("top x402 recipients")
        self.assertIsNotNone(spec)
        self.assertIn("x402AddressSummaries", spec["query"])
        spec2 = lp._x402("top x402 services by payments on base")
        self.assertIsNotNone(spec2)
        self.assertIn("role: RECIPIENT", spec2["query"])
        spec3 = lp._x402("can you show me the top x402 recipients on base?")
        self.assertIsNotNone(spec3)
        self.assertIn("x402AddressSummaries", spec3["query"])
        # Daily volume is x402 data, not a recipient ranking, and not self-service.
        spec4 = lp._x402("can you give me daily x402 volume on base?")
        self.assertIsNotNone(spec4)
        self.assertIn("x402DailyStats_collection", spec4["query"])

    def test_polite_data_questions_are_not_self_service_previews(self):
        import free_preview as fp
        import live_preview as lp
        os.environ.pop("GA_FREE_PREVIEW", None)
        os.environ.pop("GA_LIVE_PREVIEW", None)
        questions = (
            "Can you show me the top x402 recipients on Base?",
            "Can you give me daily x402 volume on Base?",
            "Can you tell me the price of WETH on Uniswap V3?",
            "How do I use The Graph to query Aave V3 borrow rates?",
            "Could you find the endpoint for a Uniswap V4 subgraph?",
            "Which subgraph do you recommend for token prices on Arbitrum?",
        )
        with fp._lock:
            fp._hits.clear()
        for i, q in enumerate(questions):
            with mock.patch.object(lp, "_fetch", return_value=X402_RECIPIENTS):
                prev = fp.build(q, f"polite-{i}")
            self.assertIsNotNone(prev, q)
            self.assertNotIn("paid_endpoints", prev, q)
            self.assertNotIn("not an x402 recipient ranking", (prev.get("teaser") or "").lower(), q)

    def test_free_preview_for_buyer_question_is_not_a_ranking(self):
        import free_preview as fp
        import live_preview as lp
        os.environ.pop("GA_FREE_PREVIEW", None)
        os.environ.pop("GA_LIVE_PREVIEW", None)
        with fp._lock:
            fp._hits.clear()
        with mock.patch.object(lp, "_fetch", return_value=X402_RECIPIENTS) as f:
            prev = fp.build(BUYER_ROUTE, "ss-preview")
        self.assertIsNotNone(prev)
        self.assertNotIn("live_preview", prev)
        self.assertEqual(f.call_count, 0)
        blob = json.dumps(prev).lower()
        self.assertIn("paid_endpoints", prev)
        self.assertIn("/ask", blob)
        self.assertNotIn("top x402 recipients", blob)
        self.assertIn("not an x402 recipient ranking", prev["teaser"].lower())


class TestPaidRouteSelfService(unittest.TestCase):
    def setUp(self):
        import route_fast
        import live_preview as lp
        route_fast._cache.clear()
        route_fast._inflight.clear()
        with lp._cache_lock:
            lp._cache.clear()

    def _client(self):
        import x402.http.middleware.fastapi as mw
        import a2a_server
        from starlette.testclient import TestClient
        with mock.patch.object(mw, "PaymentMiddlewareASGI", lambda app, **kw: app):
            app = a2a_server.build_app()
        return a2a_server, TestClient(app)

    def test_paid_route_answers_buyer_question_from_catalog(self):
        import live_preview as lp
        a2a, c = self._client()
        with mock.patch.object(lp, "_fetch", return_value=X402_RECIPIENTS) as f:
            r = c.post("/route", json={"request": BUYER_ROUTE})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:400])
        d = r.json()
        self.assertEqual(d["recommendation"], "introduction")
        self.assertTrue(d.get("_self_service"))
        self.assertNotIn("fast_path", d)
        self.assertNotIn("result", d)
        self.assertIn("/ask", d["reason"])
        self.assertIn("$0.05", d["reason"])
        self.assertIn("x402", d["reason"].lower())
        self.assertIn("ga_live_", d["reason"])
        self.assertNotEqual(d.get("recommendation"), "subgraph-registry")
        self.assertFalse(d.get("_fallback"))
        self.assertEqual(f.call_count, 0)

    def test_paid_route_polite_data_questions_are_not_introductions(self):
        a2a, c = self._client()
        rec = {"recommendation": "subgraph-registry", "reason": "data path", "confidence": "high"}
        questions = (
            "Can you show me the top x402 recipients on Base?",
            "Can you give me daily x402 volume on Base?",
            "Can you tell me the price of WETH on Uniswap V3?",
            "How do I use The Graph to query Aave V3 borrow rates?",
            "Could you find the endpoint for a Uniswap V4 subgraph?",
            "Which subgraph do you recommend for token prices on Arbitrum?",
        )
        with mock.patch.object(a2a, "ask_graph_advocate", return_value=(dict(rec), None)):
            for q in questions:
                r = c.post("/route", json={"request": q, "execute": False})
                if r.status_code == 404:
                    self.skipTest("x402 route not mounted without CDP credentials")
                self.assertEqual(r.status_code, 200, r.text[:300])
                d = r.json()
                self.assertFalse(d.get("_self_service"), q)
                self.assertNotEqual(d.get("recommendation"), "introduction", q)

    def test_paid_route_ranking_question_still_gets_rows(self):
        import live_preview as lp
        a2a, c = self._client()
        rec = {"recommendation": "x402-analytics", "reason": "rank", "confidence": "high"}
        with mock.patch.object(a2a, "ask_graph_advocate", return_value=(dict(rec), None)), \
             mock.patch.object(lp, "_fetch", return_value=X402_RECIPIENTS):
            r = c.post("/route", json={"request": "top x402 recipients"})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:400])
        d = r.json()
        self.assertIn("result", d)
        self.assertEqual(d["result"]["rows"][0]["recipient"], "0xaaa")


class TestTruncationAndFallbackCache(unittest.TestCase):
    def test_truncated_json_keeps_recommendation_but_drops_cut_query(self):
        from advocate import _extract_json
        raw = '{"recommendation":"x402-analytics","reason":"top recipients","confidence":"high","query_ready":{"tool":"execute_query_by_subgraph_id","args":{"subgraph_id":"Cb56","query":"{ x402AddressSummaries'
        rec = _extract_json(raw)
        self.assertNotIn("parse_error", rec)
        self.assertEqual(rec["recommendation"], "x402-analytics")
        self.assertTrue(rec.get("_truncated_repair"))
        self.assertNotIn("query_ready", rec)

    def test_truncated_curl_and_subgraph_id_are_not_served_as_complete(self):
        from advocate import _extract_json
        raw = ('{"recommendation":"subgraph-registry","reason":"uni","confidence":"high",'
               '"query_ready":{"tool":"execute_query_by_subgraph_id","args":'
               '{"subgraph_id":"5zvR82QoaXYFyDEKLZ9","query":"{ pools { id } }"}},'
               '"curl_example":"curl -X POST https://gateway.thegraph.com')
        rec = _extract_json(raw)
        self.assertTrue(rec.get("_truncated_repair"))
        self.assertNotIn("query_ready", rec)  # subgraph id was cut short
        self.assertNotIn("curl_example", rec)

    def test_truncated_repair_is_not_cached(self):
        import route_fast
        route_fast._cache.clear()
        repaired = {"recommendation": "token-api", "reason": "balances",
                    "confidence": "high", "_truncated_repair": True}
        route_fast._store("k-trunc", repaired)
        self.assertIsNone(route_fast.cached("k-trunc"))

    def test_max_tokens_retry_asks_for_compact_json(self):
        import advocate

        class _Block:
            type = "text"
            def __init__(self, text):
                self.text = text

        class _Resp:
            def __init__(self, text, stop):
                self.content = [_Block(text)]
                self.usage = None
                self.stop_reason = stop

        calls = []

        def fake_create(**kw):
            calls.append(kw)
            if len(calls) == 1:
                return _Resp("not json at all, truncated mid thought", "max_tokens")
            return _Resp('{"recommendation":"token-api","reason":"balances","confidence":"high"}', "end_turn")

        with mock.patch.object(advocate.client.messages, "create", side_effect=fake_create), \
             mock.patch.object(advocate, "_auto_search", return_value=""), \
             mock.patch.object(advocate, "_validate_and_fix_query", side_effect=lambda r: r), \
             mock.patch.object(advocate, "_inject_missing_fields", side_effect=lambda r, q: r):
            rec, _ = advocate.ask_graph_advocate("USDC holders on Ethereum", priority=True)
        self.assertEqual(rec["recommendation"], "token-api")
        self.assertFalse(rec.get("_fallback"))
        self.assertEqual(len(calls), 2)
        # Retry keeps the same Sonnet budget; it does not jump to Opus/8k.
        self.assertEqual(calls[0]["max_tokens"], 2500)
        self.assertEqual(calls[1]["max_tokens"], 2500)

    def test_keyword_fallback_is_not_cached_for_paid_retry(self):
        import route_fast
        route_fast._cache.clear()
        route_fast._inflight.clear()
        fallback = {"recommendation": "subgraph-registry", "reason": "Keyword-based fallback routing",
                    "confidence": "medium", "_fallback": True}
        good = {"recommendation": "introduction", "reason": "catalog", "confidence": "high"}
        n = {"i": 0}

        def compute():
            n["i"] += 1
            return dict(fallback if n["i"] == 1 else good)

        async def run():
            rec1, src1 = await route_fast.get_rec("k-fallback", compute)
            rec2, src2 = await route_fast.get_rec("k-fallback", compute)
            return rec1, src1, rec2, src2

        rec1, src1, rec2, src2 = __import__("asyncio").run(run())
        self.assertTrue(rec1.get("_fallback"))
        self.assertEqual(src1, "fresh")
        self.assertEqual(src2, "fresh")  # fallback was not cached, so retry recomputed
        self.assertEqual(rec2["recommendation"], "introduction")
        self.assertEqual(n["i"], 2)
        hit = route_fast.cached("k-fallback")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["recommendation"], "introduction")
        self.assertFalse(hit.get("_fallback"))


class TestAskCoverage(unittest.TestCase):
    def setUp(self):
        import warehouse_coverage as wc
        wc.reset_for_tests()

    def test_stale_month_coverage_does_not_claim_an_exact_age(self):
        import warehouse_coverage as wc
        payload = {
            "question": BUYER_ASK,
            "answer": "There are 132,187,043 settlement rows, from May 9, 2025 to June 3, 2026.",
            "sql_trace": [{"sql": "SELECT COUNT(*) FROM settlements", "ms": 10, "rows": 1}],
        }
        out = wc.attach_to_payload(payload, BUYER_ASK, now=date(2026, 12, 24))
        cov = out["warehouse_coverage"]
        self.assertEqual(cov["start"], "2025-05")
        self.assertEqual(cov["end"], "2026-06")
        self.assertEqual(cov["precision"], "month")
        self.assertTrue(cov["stale"])
        self.assertTrue(out["data_stale"])
        self.assertNotIn("age_days", cov)
        self.assertIn("Warehouse coverage: 2025-05 to 2026-06", out["answer"])
        self.assertIn("STALE", out["answer"])
        self.assertIn("June 2026", out["answer"])
        self.assertNotRegex(out["answer"], r"\b\d+ days old\b")
        self.assertIn("132,187,043", out["answer"])

    def test_caller_answer_cannot_narrow_or_unstale_coverage(self):
        import warehouse_coverage as wc
        week = {
            "answer": "Warehouse payments from 2025-07-01 to 2025-07-07: 12345 rows.",
            "sql_trace": [{"sql": "SELECT COUNT(*) FROM settlements WHERE day BETWEEN '2025-07-01' AND '2025-07-07'"}],
        }
        wc.attach_to_payload(week, "warehouse rows from 2025-07-01 to 2025-07-07", now=date(2026, 12, 24))
        mention = {"answer": "As of 2026-12-24 the warehouse still answers questions.", "sql_trace": []}
        wc.attach_to_payload(mention, "is the warehouse current on 2026-12-24?", now=date(2026, 12, 24))
        later = wc.attach_to_payload({"answer": "Top recipient is 0xabc."},
                                     "top recipients last 30 days", now=date(2026, 12, 24))
        cov = later["warehouse_coverage"]
        self.assertEqual(cov["start"], "2025-05")
        self.assertEqual(cov["end"], "2026-06")
        self.assertTrue(cov["stale"])
        self.assertTrue(later["data_stale"])
        self.assertNotEqual(cov.get("row_count"), 12345)

    def test_fresh_day_coverage_from_trustworthy_source_is_not_stale(self):
        import warehouse_coverage as wc
        wc.reset_for_tests(start="2026-12-01", end="2026-12-23", precision="day",
                           source="x402-watch-ask-page")
        payload = {
            "answer": "Volume rose.",
            "sql_trace": [{"sql": "SELECT day, SUM(amount) FROM daily_stats GROUP BY day", "ms": 8, "rows": 23}],
        }
        out = wc.attach_to_payload(payload, "When did volume inflect?", now=date(2026, 12, 24))
        self.assertFalse(out["warehouse_coverage"]["stale"])
        self.assertFalse(out["data_stale"])
        self.assertIn("Warehouse coverage: 2026-12-01 to 2026-12-23", out["answer"])
        self.assertNotIn("STALE", out["answer"])

    def test_every_success_payload_gets_coverage_fields(self):
        import warehouse_coverage as wc
        out = wc.attach_to_payload({"answer": "Top recipient is 0xabc."},
                                   "top recipients last 30 days", now=date(2026, 12, 24))
        self.assertIn("warehouse_coverage", out)
        self.assertIn("data_stale", out)
        # No SQL ran, so the reader-visible banner stays off the answer text.
        self.assertEqual(out["answer"], "Top recipient is 0xabc.")
        self.assertNotIn("Warehouse coverage", out["answer"])

    def test_warehouse_question_with_sql_keeps_coverage_banner(self):
        import warehouse_coverage as wc
        from polling_endpoints import normalize_paid_response
        payload = {
            "question": BUYER_ASK,
            "answer": "There are 132,187,043 settlement rows.",
            "sql_trace": [{"sql": "SELECT COUNT(*) FROM settlements", "ms": 10, "rows": 1}],
        }
        out = wc.attach_to_payload(payload, BUYER_ASK, now=date(2026, 12, 31))
        self.assertTrue(out["answer"].startswith("Warehouse coverage:"))
        self.assertIn("STALE", out["answer"])
        self.assertIn("132,187,043", out["answer"])
        self.assertIn("warehouse_coverage", out)
        self.assertTrue(out["data_stale"])
        rows = normalize_paid_response(out)["rows"]
        self.assertEqual(rows[0]["answer"], out["answer"])
        self.assertTrue(rows[0]["answer"].startswith("Warehouse coverage:"))

    def test_non_warehouse_question_with_empty_sql_trace_has_no_banner(self):
        import warehouse_coverage as wc
        from polling_endpoints import normalize_paid_response
        puzzle = "A warehouse holds 29 boxes with 22 jars..."
        payload = {
            "question": puzzle,
            "answer": "509",
            "sql_trace": [],
        }
        out = wc.attach_to_payload(payload, puzzle, now=date(2026, 12, 31))
        self.assertEqual(out["answer"], "509")
        self.assertNotIn("Warehouse coverage", out["answer"])
        self.assertNotIn("STALE", out["answer"])
        # Structured fields stay on the JSON even when the banner is omitted.
        self.assertIn("warehouse_coverage", out)
        self.assertIn("data_stale", out)
        self.assertTrue(out["data_stale"])
        self.assertEqual(out["warehouse_coverage"]["start"], "2025-05")
        self.assertEqual(out["warehouse_coverage"]["end"], "2026-06")
        rows = normalize_paid_response(out)["rows"]
        self.assertEqual(rows[0]["answer"], "509")
        self.assertNotIn("Warehouse coverage", rows[0]["answer"])

    def test_ask_descriptions_mention_coverage_before_pay(self):
        import warehouse_coverage as wc
        wc.reset_for_tests()
        for text in (wc.ask_catalog_desc(date(2026, 12, 24)),
                     wc.ask_route_description(date(2026, 12, 24)),
                     wc.ask_skill_description(date(2026, 12, 24))):
            self.assertIn("2025-05", text)
            self.assertIn("2026-06", text)
            self.assertTrue("stale" in text.lower() or "STALE" in text)
        self.assertLessEqual(len(wc.ask_route_description(date(2026, 12, 24))), 500)

    def test_paid_ask_handler_attaches_coverage(self):
        import warehouse_coverage as wc
        wc.reset_for_tests()
        import x402.http.middleware.fastapi as mw
        import a2a_server
        from starlette.testclient import TestClient

        class _Resp:
            def raise_for_status(self): pass
            def json(self):
                return {
                    "answer": "There are 132,187,043 settlement rows, from May 9, 2025 to June 3, 2026.",
                    "trace": [{"sql": "SELECT COUNT(*) FROM settlements", "ms": 10, "rows": 1}],
                    "model": "claude-sonnet-4-6",
                    "total_ms": 12,
                }

        class _Client:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def post(self, *a, **k): return _Resp()

        with mock.patch.object(mw, "PaymentMiddlewareASGI", lambda app, **kw: app):
            app = a2a_server.build_app()
        c = TestClient(app)
        with mock.patch("httpx.AsyncClient", _Client):
            r = c.post("/ask", json={"question": BUYER_ASK})
        if r.status_code == 404:
            self.skipTest("x402 /ask not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:400])
        d = r.json()
        self.assertIn("warehouse_coverage", d)
        self.assertIn("data_stale", d)
        self.assertIn("Warehouse coverage:", d["answer"])
        self.assertIn("132,187,043", d["answer"])
        self.assertEqual(d["warehouse_coverage"]["start"], "2025-05")
        self.assertEqual(d["warehouse_coverage"]["end"], "2026-06")
        # Existing fields stay.
        self.assertIn("sql_trace", d)
        self.assertIn("model", d)
        self.assertEqual(d["question"], BUYER_ASK)

    def test_paid_ask_handler_skips_banner_when_sql_trace_empty(self):
        import warehouse_coverage as wc
        wc.reset_for_tests()
        import x402.http.middleware.fastapi as mw
        import a2a_server
        from starlette.testclient import TestClient

        puzzle = "A warehouse holds 29 boxes with 22 jars..."

        class _Resp:
            def raise_for_status(self): pass
            def json(self):
                return {
                    "answer": "509",
                    "trace": [],
                    "model": "claude-sonnet-4-6",
                    "total_ms": 12,
                }

        class _Client:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def post(self, *a, **k): return _Resp()

        with mock.patch.object(mw, "PaymentMiddlewareASGI", lambda app, **kw: app):
            app = a2a_server.build_app()
        c = TestClient(app)
        with mock.patch("httpx.AsyncClient", _Client):
            r = c.post("/ask", json={"question": puzzle})
        if r.status_code == 404:
            self.skipTest("x402 /ask not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:400])
        d = r.json()
        self.assertEqual(d["answer"], "509")
        self.assertNotIn("Warehouse coverage", d["answer"])
        self.assertNotIn("STALE", d["answer"])
        self.assertEqual(d.get("sql_trace"), [])
        self.assertIn("warehouse_coverage", d)
        self.assertIn("data_stale", d)
        rows = d.get("rows") or []
        if rows and isinstance(rows[0], dict) and "answer" in rows[0]:
            self.assertEqual(rows[0]["answer"], "509")
            self.assertNotIn("Warehouse coverage", rows[0]["answer"])


class TestAskSubgraphFallbackFreshness(unittest.TestCase):
    def test_subgraph_fallback_is_not_labelled_as_warehouse(self):
        import warehouse_coverage as wc
        payload = {
            "question": "top x402 recipients",
            "answer": "Top 10 x402 recipients by payment count",
            "note": "x402-watch upstream returned no answer; served from the subgraph.",
            "source": "x402-omnigraph subgraph (Cb56epg3…) via The Graph gateway",
        }
        out = wc.attach_subgraph_fallback(payload, {"block": {"number": 39000000, "timestamp": 1766505600}})
        self.assertNotIn("warehouse_coverage", out)
        self.assertNotIn("data_stale", out)
        self.assertNotIn("Warehouse coverage", out["answer"])
        self.assertNotIn("STALE", out["answer"])
        self.assertIn("live x402-omnigraph subgraph", out["answer"])
        self.assertIn("not the settlements warehouse", out["answer"])
        self.assertEqual(out["subgraph_freshness"]["indexed_block"], 39000000)
        self.assertFalse(out["subgraph_freshness"]["warehouse"])

    def test_paid_ask_fallback_handler_uses_subgraph_freshness(self):
        import warehouse_coverage as wc
        wc.reset_for_tests()
        import x402.http.middleware.fastapi as mw
        import a2a_server
        from starlette.testclient import TestClient

        class _EmptyAsk:
            def raise_for_status(self): pass
            def json(self):
                return {"answer": "", "trace": [], "model": "x", "total_ms": 1}

        class _Subgraph:
            def raise_for_status(self): pass
            def json(self):
                return {"data": {
                    "_meta": {"block": {"number": 39000000, "timestamp": 1766505600}},
                    "x402AddressSummaries": [
                        {"address": "0xaaa", "totalPayments": "9", "totalVolumeDecimal": "1.0"}
                    ],
                }}

        class _Client:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def post(self, url, *a, **k):
                if "x402-watch" in str(url):
                    return _EmptyAsk()
                return _Subgraph()

        with mock.patch.object(mw, "PaymentMiddlewareASGI", lambda app, **kw: app):
            app = a2a_server.build_app()
        c = TestClient(app)
        with mock.patch.dict(os.environ, {"GRAPH_API_KEY": "test"}), \
             mock.patch("httpx.AsyncClient", _Client):
            r = c.post("/ask", json={"question": "top x402 recipients"})
        if r.status_code == 404:
            self.skipTest("x402 /ask not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:400])
        d = r.json()
        self.assertIn("served from the subgraph", d.get("note", ""))
        self.assertNotIn("warehouse_coverage", d)
        self.assertNotIn("data_stale", d)
        self.assertNotIn("Warehouse coverage", d.get("answer", ""))
        self.assertIn("subgraph_freshness", d)
        self.assertEqual(d["subgraph_freshness"]["indexed_block"], 39000000)


class TestAsk402WarehousePreview(unittest.TestCase):
    def setUp(self):
        import warehouse_coverage as wc
        import free_preview as fp
        wc.reset_for_tests()
        os.environ.pop("GA_FREE_PREVIEW", None)
        os.environ.pop("GA_LIVE_PREVIEW", None)
        with fp._lock:
            fp._hits.clear()

    def test_ask_warehouse_preview_names_ask_and_coverage_without_paid_answer(self):
        import free_preview as fp
        prev = fp.build(BUYER_ASK, "ask-wh", pay_url="https://graphadvocate.com/ask", price="$0.05")
        self.assertIsNotNone(prev)
        self.assertIn("/ask", prev["teaser"])
        self.assertIn("x402 Base settlements warehouse", prev["teaser"])
        self.assertIn("Warehouse coverage:", prev["teaser"])
        self.assertIn("SQL trace", prev["full_answer_includes"])
        self.assertIn("warehouse_coverage", prev)
        self.assertEqual(prev["warehouse_coverage"]["start"], "2025-05")
        self.assertEqual(prev["warehouse_coverage"]["end"], "2026-06")
        blob = json.dumps(prev)
        self.assertNotIn("132,187,043", blob)
        self.assertNotIn("15,500+", prev["teaser"])
        self.assertNotIn("best-matching subgraph", prev["full_answer_includes"])

    def test_unrelated_ask_question_may_still_point_to_route(self):
        import free_preview as fp
        prev = fp.build("write a poem about the moon tonight please", "ask-unrel",
                        pay_url="https://graphadvocate.com/ask", price="$0.05")
        self.assertIsNotNone(prev)
        self.assertIn("/route", prev["teaser"])
        self.assertNotIn("x402 Base settlements warehouse", prev["teaser"])

    def test_route_x402_ranking_preview_still_uses_live_rows(self):
        import free_preview as fp
        import live_preview as lp
        with mock.patch.object(lp, "_fetch", return_value=X402_RECIPIENTS):
            prev = fp.build("top x402 recipients on Base", "route-rank",
                            pay_url="https://graphadvocate.com/route", price="$0.01")
        self.assertIn("live_preview", prev)
        self.assertEqual(prev["preview_kind"], "live_rows")

    def test_route_self_service_preview_unchanged(self):
        import free_preview as fp
        prev = fp.build(BUYER_ROUTE, "route-ss", pay_url="https://graphadvocate.com/route", price="$0.01")
        self.assertIn("paid_endpoints", prev)
        self.assertIn("not an x402 recipient ranking", prev["teaser"].lower())

    def test_actual_ask_402_carries_warehouse_preview(self):
        import a2a_server
        from starlette.testclient import TestClient
        client = TestClient(a2a_server.build_app())
        # GET /ask is the unpaid 402 challenge this environment can serve.
        # POST /ask hits the same free_preview builder, but the local
        # facilitator does not advertise exact on eip155:8453.
        r = client.get("/ask", params={"question": BUYER_ASK})
        self.assertEqual(r.status_code, 402, r.text[:300])
        d = r.json()
        prev = d.get("free_preview") or {}
        self.assertIn("warehouse_coverage", d)
        self.assertIn("/ask", prev.get("teaser", ""))
        self.assertIn("x402 Base settlements warehouse", prev.get("teaser", ""))
        self.assertIn("SQL trace", prev.get("full_answer_includes", ""))
        self.assertIn("Warehouse coverage:", prev.get("teaser", ""))
        self.assertNotIn("132,187,043", json.dumps(prev))
        self.assertNotIn("15,500+", prev.get("teaser", ""))
        self.assertEqual(prev.get("warehouse_coverage", {}).get("end"), d["warehouse_coverage"]["end"])
        # Existing 402 fields stay.
        self.assertIn("accepts", d)
        try:
            posted = client.post("/ask", json={"question": BUYER_ASK})
        except Exception as exc:
            if "exact" in str(exc) and "eip155:8453" in str(exc):
                return
            raise
        if posted.status_code == 402:
            pprev = posted.json().get("free_preview") or {}
            self.assertIn("x402 Base settlements warehouse", pprev.get("teaser", ""))


class TestOnchainCoverageNote(unittest.TestCase):
    def test_coverage_extends_lower_bound_without_naming_a_cause(self):
        from onchain_coverage import COVERAGE
        self.assertIn("lower bound", COVERAGE)
        self.assertIn("Some settlements can be missing", COVERAGE)
        self.assertIn("including payments to Graph Advocate", COVERAGE)
        self.assertNotIn("relayer", COVERAGE.lower())
        # Existing lower-bound sentence is extended, not replaced.
        self.assertIn("facilitator path only", COVERAGE)

    def test_handler_source_uses_extended_coverage(self):
        import inspect
        import a2a_server
        src = inspect.getsource(a2a_server)
        self.assertIn("onchain_coverage", src)
        self.assertIn("COVERAGE", src)


if __name__ == "__main__":
    unittest.main()
