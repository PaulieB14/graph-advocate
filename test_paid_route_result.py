"""End-to-end (mocked) paid POST /route: payment middleware bypassed, model + gateway mocked.
Verifies the buyer gets formatted rows in `result` (and the verified-query fallback)."""
import json
import os
import unittest
from unittest import mock

os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import live_preview as lp

POOLS = {"_meta": {"block": {"number": 26395665, "timestamp": 4102444800}}, "pools": [
    {"id": "0x88e6", "feeTier": "500", "volumeUSD": "609167447506.1830892627042412837456",
     "totalValueLockedUSD": "363095785.5150252058840355529469255",
     "token0": {"symbol": "USDC"}, "token1": {"symbol": "WETH"}},
    {"id": "0x11b8", "feeTier": "500", "volumeUSD": "136191979960.2224419516580473504387",
     "totalValueLockedUSD": "74372424.21175646766366485807997811",
     "token0": {"symbol": "WETH"}, "token1": {"symbol": "USDT"}}]}

_DAY = (int(__import__("time").time()) // 86400 - 1) * 86400
DAY_POOLS = {"_meta": {"block": {"number": 26565163, "timestamp": 4102444800}}, "poolDayDatas": [
    {"date": _DAY, "volumeUSD": "325008645.1878672648", "pool": {
        "id": "0x8ad5", "feeTier": "3000", "volumeUSD": "90843844704.4112", "totalValueLockedUSD": "258992742.85",
        "token0": {"symbol": "USDC"}, "token1": {"symbol": "WETH"}}},
    {"date": _DAY, "volumeUSD": "215406780.7356844145", "pool": {
        "id": "0x4585", "feeTier": "500", "volumeUSD": "100696018308.5447", "totalValueLockedUSD": "57382422.89",
        "token0": {"symbol": "WBTC"}, "token1": {"symbol": "WETH"}}}]}

REC = {"recommendation": "subgraph-registry", "reason": "Uniswap V3 Ethereum, ranked by volumeUSD.", "confidence": "high",
       "query_ready": {"tool": "execute_query_by_subgraph_id", "args": {
           "subgraph_id": lp.UNI_V3_ETH,
           "gql": "{ pools(first: 10, orderBy: volumeUSD, orderDirection: desc) { id feeTier volumeUSD totalValueLockedUSD token0 { symbol } token1 { symbol } } }"}}}


class _Resp:
    def __init__(self, p): self._p = p
    def raise_for_status(self): pass
    def json(self): return self._p


class _Client:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def post(self, *a, **k): return _Resp({"data": POOLS})


class TestPaidRouteResult(unittest.TestCase):
    def setUp(self):
        import route_fast
        route_fast._cache.clear()
        route_fast._inflight.clear()
        with lp._cache_lock:
            lp._cache.clear()

    def _client(self, rec):
        import x402.http.middleware.fastapi as mw
        import a2a_server
        from starlette.testclient import TestClient
        with mock.patch.object(mw, "PaymentMiddlewareASGI", lambda app, **kw: app):
            app = a2a_server.build_app()
        return a2a_server, TestClient(app)

    def test_paid_reply_has_formatted_result_rows(self):
        import httpx
        a2a, c = self._client(REC)
        with mock.patch.dict(os.environ, {"GRAPH_API_KEY": "test"}), \
             mock.patch.object(a2a, "ask_graph_advocate", return_value=(dict(REC), None)), \
             mock.patch.object(lp, "_fetch", return_value=POOLS), \
             mock.patch.object(httpx, "AsyncClient", _Client):
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by all-time volume"})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:300])
        d = r.json()
        res = d["result"]
        self.assertEqual(res["rows_shown"], 2)
        self.assertEqual(res["rows"][0]["volumeUSD"], "$609.17B")
        self.assertEqual(res["rows"][0]["token0_symbol"], "USDC")
        self.assertEqual(res["source"]["subgraph_id"], lp.UNI_V3_ETH)
        self.assertEqual(res["indexed_block"], 26395665)
        self.assertIn("pools(first: 10", res["query"])
        self.assertEqual(d["executed"]["data"]["pools"][0]["volumeUSD"], "609167447506.1830892627042412837456")
        self.assertEqual(d["executed"]["data_display"]["pools"][1]["totalValueLockedUSD"], "$74.37M")
        self.assertIn("recommendation", d)

    def test_fallback_to_verified_query_when_model_gives_none(self):
        a2a, c = self._client({})
        bare = {"recommendation": "subgraph-registry", "reason": "x", "confidence": "high"}
        with mock.patch.object(a2a, "ask_graph_advocate", return_value=(dict(bare), None)), \
             mock.patch.object(lp, "_fetch", return_value=POOLS) as f:
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by all-time volume"})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:300])
        res = r.json()["result"]
        self.assertEqual(res["rows"][0]["volume_usd_lifetime"], "$609.17B")
        self.assertIn("first: 25", f.call_args[0][1])
        self.assertNotIn("pay $", json.dumps(res))

    def test_execute_false_skips_result(self):
        a2a, c = self._client({})
        with mock.patch.object(a2a, "ask_graph_advocate", return_value=({"recommendation": "x", "confidence": "high"}, None)):
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by volume", "execute": False})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertNotIn("result", r.json())

    # --- latency guard (route_fast) -------------------------------------------------
    def _slow_ask(self, rec, delay=0.6):
        import time

        def _f(*a, **k):
            time.sleep(delay)
            return (dict(rec), None)
        return _f

    def test_slow_model_serves_live_rows_fast_path(self):
        import route_fast
        a2a, c = self._client({})
        with mock.patch.object(route_fast, "LLM_SOFT_TIMEOUT_S", 0.1), \
             mock.patch.object(a2a, "ask_graph_advocate", side_effect=self._slow_ask(REC)), \
             mock.patch.object(lp, "_fetch", return_value=POOLS):
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by volume"})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:300])
        d = r.json()
        self.assertTrue(d["fast_path"])
        self.assertIn("These rows are already live, verified data", d["reason"])
        self.assertIn("new paid call at the same price", d["reason"])
        self.assertIn(f"within {int(__import__('route_fast').CACHE_TTL_S)}s", d["reason"])
        self.assertNotIn("Re-send", d["reason"])
        self.assertEqual(d["full_answer_cached_for_s"], int(__import__("route_fast").CACHE_TTL_S))
        self.assertEqual(d["result"]["rows"][0]["volume_usd_lifetime"], "$609.17B")
        self.assertEqual(d["query_ready"]["args"]["subgraph_id"], lp.UNI_V3_ETH)

    def test_slow_model_without_fast_path_is_503_unsettled_then_retry_is_cached(self):
        import route_fast
        a2a, c = self._client({})
        q = "which subgraph indexes obscure frobnicator protocol events"
        rec = {"recommendation": "subgraph-registry", "reason": "x", "confidence": "high"}
        with mock.patch.object(route_fast, "LLM_SOFT_TIMEOUT_S", 0.1), \
             mock.patch.object(route_fast, "LLM_GRACE_S", 0.1), \
             mock.patch.object(a2a, "ask_graph_advocate", side_effect=self._slow_ask(rec)) as ask, c:
            # `with c` keeps ONE event loop alive, like the real server, so the
            # background model task survives between the two requests.
            r = c.post("/route", json={"request": q})
            if r.status_code == 404:
                self.skipTest("x402 route not mounted without CDP credentials")
            self.assertEqual(r.status_code, 503)  # >= 400: x402 middleware does not settle
            self.assertEqual(r.headers.get("retry-after"), "20")
            self.assertEqual(r.json()["error"], "routing_in_progress")
            import time
            time.sleep(0.9)
            r2 = c.post("/route", json={"request": "  " + q.upper() + " "})
        self.assertEqual(r2.status_code, 200, r2.text[:300])
        self.assertEqual(r2.json()["recommendation"], "subgraph-registry")
        self.assertEqual(ask.call_count, 1)  # retry did not re-run the model

    # --- parallel live rows + 24h volume ----------------------------------------------
    def test_slow_model_fast_path_returns_before_soft_timeout_with_24h_rows(self):
        import time
        import route_fast
        a2a, c = self._client({})
        with mock.patch.object(route_fast, "LLM_SOFT_TIMEOUT_S", 6.0), \
             mock.patch.object(route_fast, "FASTPATH_WAIT_S", 0.2), \
             mock.patch.object(a2a, "ask_graph_advocate", side_effect=self._slow_ask(REC, delay=3.0)), \
             mock.patch.object(lp, "_fetch", return_value=DAY_POOLS), c:
            # `with c` keeps one event loop alive (like the server) so the still-running
            # model task is not joined by the test client's teardown.
            t0 = time.monotonic()
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by volume"})
            took = time.monotonic() - t0
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:300])
        self.assertLess(took, 2.0)  # did not wait out the soft timeout (or the 3s model)
        d = r.json()
        self.assertTrue(d["fast_path"])
        self.assertIn("These rows are already live, verified data", d["reason"])
        self.assertIn("new paid call at the same price", d["reason"])
        self.assertIn(f"within {int(__import__('route_fast').CACHE_TTL_S)}s", d["reason"])
        self.assertNotIn("Re-send", d["reason"])
        self.assertEqual(d["full_answer_cached_for_s"], int(__import__("route_fast").CACHE_TTL_S))
        row = d["result"]["rows"][0]
        self.assertEqual(row["volume_usd_24h"], "$325.01M")
        self.assertEqual(row["volume_usd_lifetime"], "$90.84B")
        self.assertIn("24h volume", d["result"]["scope"])

    def test_model_in_time_is_used_and_24h_ranking_still_served(self):
        import route_fast
        a2a, c = self._client({})
        with mock.patch.object(route_fast, "FASTPATH_WAIT_S", 2.0), \
             mock.patch.object(a2a, "ask_graph_advocate", side_effect=self._slow_ask(REC, delay=0.3)), \
             mock.patch.object(lp, "_fetch", return_value=DAY_POOLS):
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by volume", "execute": True})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:300])
        d = r.json()
        self.assertNotIn("fast_path", d)  # the model's full answer won the race
        self.assertEqual(d["recommendation"], "subgraph-registry")
        self.assertEqual(d["result"]["rows"][0]["volume_usd_24h"], "$325.01M")

    def test_model_in_time_all_time_wording_keeps_model_result(self):
        import route_fast
        import httpx
        a2a, c = self._client({})
        with mock.patch.object(route_fast, "FASTPATH_WAIT_S", 2.0), \
             mock.patch.dict(os.environ, {"GRAPH_API_KEY": "test"}), \
             mock.patch.object(a2a, "ask_graph_advocate", return_value=(dict(REC), None)), \
             mock.patch.object(lp, "_fetch", return_value=POOLS), \
             mock.patch.object(httpx, "AsyncClient", _Client):
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by all-time volume"})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        d = r.json()
        self.assertNotIn("fast_path", d)
        self.assertEqual(d["result"]["rows"][0]["volumeUSD"], "$609.17B")  # model's own query, unchanged

    def test_no_live_rows_still_waits_for_model_and_503_is_unsettled(self):
        """Parallel fetch must not change the non-live topics: same soft timeout, same unsettled 503."""
        import route_fast
        a2a, c = self._client({})
        rec = {"recommendation": "subgraph-registry", "reason": "x", "confidence": "high"}
        with mock.patch.object(route_fast, "LLM_SOFT_TIMEOUT_S", 0.1), \
             mock.patch.object(route_fast, "LLM_GRACE_S", 0.1), \
             mock.patch.object(a2a, "ask_graph_advocate", side_effect=self._slow_ask(rec)), c:
            r = c.post("/route", json={"request": "which subgraph indexes obscure frobnicator events"})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 503)

    def test_live_fetch_crash_is_swallowed(self):
        import route_fast
        a2a, c = self._client({})
        with mock.patch.object(route_fast, "LLM_SOFT_TIMEOUT_S", 0.2), \
             mock.patch.object(a2a, "ask_graph_advocate", return_value=({"recommendation": "x", "confidence": "high"}, None)), \
             mock.patch.object(lp, "build_paid", side_effect=RuntimeError("boom")):
            r = c.post("/route", json={"request": "top Uniswap V3 pools on Ethereum by all-time volume"})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200, r.text[:300])

    def test_fast_model_unchanged(self):
        a2a, c = self._client({})
        with mock.patch.object(a2a, "ask_graph_advocate", return_value=({"recommendation": "x", "confidence": "high"}, None)):
            r = c.post("/route", json={"request": "anything at all", "execute": False})
        if r.status_code == 404:
            self.skipTest("x402 route not mounted without CDP credentials")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("fast_path", r.json())


if __name__ == "__main__":
    unittest.main()



class TestFallbackRecCopy(unittest.TestCase):
    def test_reason_is_accurate_and_exposes_cache_ttl(self):
        import route_fast
        live = {"scope": "Top Uniswap V3 pools on Ethereum by 24h volume (USD), last complete UTC day 2026-12-04",
                "source": {"subgraph_id": "5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV",
                           "name": "Uniswap V3 Ethereum", "network": "ethereum"},
                "query": "{ pools { id } }"}
        rec = route_fast.fallback_rec(live, "top Uniswap V3 pools on Ethereum by volume")
        self.assertTrue(rec["fast_path"])
        self.assertEqual(rec["full_answer_cached_for_s"], 600)
        self.assertEqual(rec["full_answer_cached_for_s"], int(route_fast.CACHE_TTL_S))
        reason = rec["reason"]
        self.assertTrue(reason.startswith(live["scope"]))
        self.assertIn("These rows are already live, verified data", reason)
        self.assertIn("still computing in the background", reason)
        self.assertIn("new paid call at the same price", reason)
        self.assertIn("within 600s the finished answer is served instantly from cache", reason)
        self.assertNotIn("Re-send", reason)
        self.assertNotIn("in a minute", reason)
        # existing fields stay in place
        self.assertIn("recommendation", rec)
        self.assertEqual(rec["confidence"], "medium")
        self.assertEqual(rec["alternatives"], [])
        self.assertEqual(rec["query_ready"]["args"]["subgraph_id"], live["source"]["subgraph_id"])


class PaidRowsFormatLeafFields(unittest.TestCase):
    """Found on the real $0.01 settlement: feeTier came back raw '500' and txCount as a bare 12498203."""

    def test_feetier_and_txcount_are_readable_in_rows_and_data_display(self):
        import numfmt
        data = {"pools": [{"id": "0x88e6", "feeTier": "500", "txCount": "12498203",
                           "volumeUSD": "609167447506.18", "feesUSD": "304590000.5",
                           "token0": {"symbol": "USDC"}, "token1": {"symbol": "WETH"}}]}
        _k, rows = numfmt.table_rows(data)
        self.assertEqual(rows[0]["feeTier"], "0.05%")
        self.assertEqual(rows[0]["txCount"], "12,498,203")
        self.assertEqual(rows[0]["volumeUSD"], "$609.17B")
        disp = numfmt.humanize_data(data)
        self.assertEqual(disp["pools"][0]["feeTier"], "0.05%")
        self.assertEqual(data["pools"][0]["feeTier"], "500")  # raw input untouched
        self.assertEqual(numfmt.table_rows({"pools": [{"id": "1", "tick": "500"}]})[1][0]["tick"], "500")
