"""Base RPC failover: 429 / 5xx / timeout retry onto public fallbacks.

Offline — every HTTP call is mocked. Run: python test_base_rpc.py
"""
from __future__ import annotations

import asyncio
import os
import unittest
from unittest import mock

import httpx

import base_rpc


PRIMARY = "https://base-rpc.publicnode.com"
FALLBACK = "https://base.gateway.tenderly.co"
OFFICIAL = "https://mainnet.base.org"
CUSTOM = "https://base.example-provider.test/v1/secret-key-do-not-log"


def _ok(url: str, result="0x10") -> httpx.Response:
    req = httpx.Request("POST", url)
    return httpx.Response(200, request=req, json={"jsonrpc": "2.0", "id": 1, "result": result})


def _status(url: str, code: int, body: str = "", headers: dict | None = None) -> httpx.Response:
    req = httpx.Request("POST", url)
    return httpx.Response(code, request=req, text=body, headers=headers or {})


def _rpc_error(url: str, error: dict) -> httpx.Response:
    req = httpx.Request("POST", url)
    return httpx.Response(200, request=req, json={"jsonrpc": "2.0", "id": 1, "error": error})


class BaseRpcFailoverTests(unittest.TestCase):
    def setUp(self):
        base_rpc.reset_for_tests()
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("BASE_RPC_URL", None)

    def tearDown(self):
        self._env.stop()
        base_rpc.reset_for_tests()

    def test_default_urls_prefer_log_capable_public_rpcs(self):
        urls = base_rpc.rpc_urls("eth_getLogs")
        self.assertEqual(urls[0], PRIMARY)
        self.assertIn(FALLBACK, urls)
        self.assertIn(OFFICIAL, urls)
        self.assertNotIn("https://base.drpc.org", urls)
        self.assertNotIn("https://1rpc.io/base", urls)

    def test_configured_base_rpc_url_stays_primary(self):
        os.environ["BASE_RPC_URL"] = CUSTOM
        urls = base_rpc.rpc_urls("eth_blockNumber")
        self.assertEqual(urls[0], CUSTOM.rstrip("/"))
        self.assertEqual(base_rpc.primary_url(), CUSTOM.rstrip("/"))
        self.assertIn(PRIMARY, urls)

    def test_success_on_primary_does_not_call_fallbacks(self):
        seen = []

        def fake_post(url, json, headers, timeout):
            seen.append(url)
            return _ok(url, "0xabc")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            self.assertEqual(base_rpc.call("eth_blockNumber", []), "0xabc")
        self.assertEqual(seen, [PRIMARY])

    def test_http_429_fails_over_to_next_provider(self):
        seen = []

        def fake_post(url, json, headers, timeout):
            seen.append(url)
            if url == PRIMARY:
                return _status(url, 429, '{"error":{"code":-32011,"message":"request limit reached"}}')
            return _ok(url, "0x2a")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            self.assertEqual(base_rpc.call("eth_getBalance", ["0x0", "latest"]), "0x2a")
        self.assertEqual(seen[0], PRIMARY)
        self.assertEqual(seen[1], FALLBACK)

    def test_jsonrpc_rate_limit_body_fails_over(self):
        seen = []

        def fake_post(url, json, headers, timeout):
            seen.append(url)
            if url == PRIMARY:
                return _rpc_error(url, {"code": -32011, "message": "request limit reached"})
            return _ok(url, "0x3")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            self.assertEqual(base_rpc.call("eth_blockNumber", []), "0x3")
        self.assertGreaterEqual(len(seen), 2)

    def test_429_cools_down_primary_so_next_call_skips_it(self):
        seen = []

        def fake_post(url, json, headers, timeout):
            seen.append(url)
            if url == PRIMARY:
                return _status(url, 429, "Too Many Requests", headers={"Retry-After": "30"})
            return _ok(url, "0x4")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            self.assertEqual(base_rpc.call("eth_blockNumber", []), "0x4")
            seen.clear()
            self.assertEqual(base_rpc.call("eth_blockNumber", []), "0x4")
        self.assertEqual(seen, [FALLBACK])

    def test_5xx_and_timeout_fail_over(self):
        seen = []

        def fake_post(url, json, headers, timeout):
            seen.append(url)
            if url == PRIMARY:
                return _status(url, 503, "unavailable")
            if url == FALLBACK:
                raise httpx.ConnectTimeout("timed out")
            return _ok(url, "0x5")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            self.assertEqual(base_rpc.call("eth_call", [{}, "latest"]), "0x5")
        self.assertEqual(seen[:3], [PRIMARY, FALLBACK, OFFICIAL])

    def test_413_tries_next_provider_then_succeeds(self):
        def fake_post(url, json, headers, timeout):
            if url == PRIMARY:
                return _status(url, 413, "Payload Too Large")
            return _ok(url, [])

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            self.assertEqual(base_rpc.call("eth_getLogs", [{}]), [])

    def test_413_on_every_provider_is_reraised_for_bisect(self):
        def fake_post(url, json, headers, timeout):
            return _status(url, 413, "Payload Too Large")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            with self.assertRaises(httpx.HTTPStatusError) as ctx:
                base_rpc.call("eth_getLogs", [{}])
        self.assertEqual(ctx.exception.response.status_code, 413)

    def test_all_providers_429_raises_rate_limit(self):
        def fake_post(url, json, headers, timeout):
            return _status(url, 429, "Too Many Requests")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            with self.assertRaises(httpx.HTTPStatusError) as ctx:
                base_rpc.call("eth_blockNumber", [])
        self.assertEqual(ctx.exception.response.status_code, 429)

    def test_fatal_jsonrpc_error_does_not_fan_out(self):
        seen = []

        def fake_post(url, json, headers, timeout):
            seen.append(url)
            return _rpc_error(url, {"code": -32602, "message": "invalid params"})

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            with self.assertRaises(base_rpc.BaseRpcError):
                base_rpc.call("eth_call", [{}, "latest"])
        self.assertEqual(seen, [PRIMARY])

    def test_logs_hostname_only_never_rpc_secret(self):
        os.environ["BASE_RPC_URL"] = CUSTOM

        def fake_post(url, json, headers, timeout):
            if "secret-key" in url:
                return _status(url, 429, "Too Many Requests")
            return _ok(url, "0x6")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            with self.assertLogs("base-rpc", level="WARNING") as captured:
                self.assertEqual(base_rpc.call("eth_blockNumber", []), "0x6")
        joined = "\n".join(captured.output)
        self.assertIn("base.example-provider.test", joined)
        self.assertNotIn("secret-key-do-not-log", joined)
        self.assertNotIn(CUSTOM, joined)

    def test_async_429_failover(self):
        seen = []

        async def fake_post(self_client, url, json, headers, timeout):
            seen.append(url)
            if url == PRIMARY:
                return _status(url, 429, "Too Many Requests")
            return _ok(url, "0x7")

        async def run():
            with mock.patch.object(httpx.AsyncClient, "post", fake_post):
                return await base_rpc.acall("eth_blockNumber", [])

        self.assertEqual(asyncio.run(run()), "0x7")
        self.assertEqual(seen[0], PRIMARY)
        self.assertEqual(seen[1], FALLBACK)

    def test_get_logs_range_error_skips_capped_extras(self):
        seen = []

        def fake_post(url, json, headers, timeout):
            seen.append(url)
            return _status(url, 429, "Too Many Requests")

        with mock.patch.object(base_rpc.httpx, "post", side_effect=fake_post):
            with self.assertRaises(httpx.HTTPStatusError):
                base_rpc.call("eth_getLogs", [{}], timeout=2.0)
        self.assertTrue(seen)
        self.assertNotIn("https://base.drpc.org", seen)
        self.assertNotIn("https://1rpc.io/base", seen)


class ServerScanHelpersStillClassifyFailoverErrors(unittest.TestCase):
    def test_range_and_rate_helpers_understand_http_errors(self):
        import a2a_server
        req = httpx.Request("POST", PRIMARY)
        range_exc = httpx.HTTPStatusError(
            "413", request=req, response=httpx.Response(413, request=req)
        )
        rate_exc = httpx.HTTPStatusError(
            "429", request=req, response=httpx.Response(429, request=req)
        )
        self.assertTrue(a2a_server._is_range_error(range_exc))
        self.assertFalse(a2a_server._is_range_error(rate_exc))
        self.assertTrue(a2a_server._is_provider_rate_limited(rate_exc))
        self.assertTrue(a2a_server._is_provider_rate_limited(
            base_rpc.BaseRpcError("request limit reached", kind="rate")
        ))
        self.assertTrue(a2a_server._is_range_error(
            base_rpc.BaseRpcError("payload too large", kind="range")
        ))


if __name__ == "__main__":
    unittest.main()
