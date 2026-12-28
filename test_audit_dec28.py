"""Regressions from the 2026-12-28 live-traffic audit.

Offline: RPC, model, and gateway calls are mocked.
Run: python test_audit_dec28.py
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("RECOMMENDATIONS_DB", "/tmp/test_advocate.db")
os.environ.setdefault("ANTHROPIC_API_KEY", "test")

import address_risk
import advocate
import free_preview as fp
import live_preview as lp
import self_service as ss

CONTRACT = "0x80515ff2aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
EOA = "0x0981a816bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
CONTRACT_CODE = "0x" + ("60" * 10064)

RISK_JOB = (
    'risk.address: assess {addr} on Base (chain 8453). Reply with only a JSON object '
    '{{"ref":"r1","address":"0x...","is_contract":false,"score":0,"level":"low","reasons":[]}}'
)
PLAN_JOB = (
    'plan.steps: plan the goal "rotate the passwords of four shared accounts" in exactly '
    '5 steps. Reply with only a JSON object {"ref":"p1","goal":"<the goal>","steps":'
    '[{"n":1,"action":"<what to do>","depends_on":[]}]}'
)
SCHEMA_JOB = (
    'data.onchain_query: on Base, what is the USDC balance of 0x' + ("11" * 20) +
    '? Reply with only a JSON object {"balance": "0", "query_used": "..."}'
)


def _no_model(*_a, **_k):
    raise AssertionError("model must not be called for grounded risk.address")


class FakeRpc:
    def __init__(self, code="0x", nonce="0x0", balance="0x0", fail=False):
        self.code = code
        self.nonce = nonce
        self.balance = balance
        self.fail = fail
        self.calls = []

    def __call__(self, method, params):
        self.calls.append((method, params))
        if self.fail:
            raise RuntimeError("Base RPC unavailable")
        if method == "eth_getCode":
            return self.code
        if method == "eth_getTransactionCount":
            return self.nonce
        if method == "eth_getBalance":
            return self.balance
        raise AssertionError(method)


class TestRiskAddressGrounding(unittest.TestCase):
    def test_contract_bytecode_sets_is_contract_true(self):
        rpc = FakeRpc(code=CONTRACT_CODE, nonce="0x1", balance="0x0")
        rec = address_risk.answer(RISK_JOB.format(addr=CONTRACT), rpc=rpc)
        self.assertTrue(rec["is_contract"])
        self.assertEqual(rec["level"], "medium")
        self.assertEqual(rec["score"], 46)
        joined = " ".join(rec["reasons"]).lower()
        self.assertIn("10064", joined)
        self.assertIn("eth_getcode", joined)
        self.assertNotIn("checksum", joined)
        self.assertNotIn("deployment pattern", joined)
        self.assertNotIn("medium-caution", joined)
        self.assertEqual({c[0] for c in rpc.calls},
                         {"eth_getCode", "eth_getBalance", "eth_getTransactionCount"})

    def test_empty_code_nonce_zero_is_eoa(self):
        rpc = FakeRpc(code="0x", nonce="0x0", balance="0x0")
        rec = address_risk.answer(RISK_JOB.format(addr=EOA), rpc=rpc)
        self.assertFalse(rec["is_contract"])
        self.assertEqual(rec["level"], "low")
        self.assertEqual(rec["score"], 18)
        joined = " ".join(rec["reasons"]).lower()
        self.assertIn("eoa", joined)
        self.assertIn("nonce is 0", joined)
        self.assertNotIn("treat as medium", joined)

    def test_rpc_failure_is_unverified(self):
        rec = address_risk.answer(RISK_JOB.format(addr=CONTRACT), rpc=FakeRpc(fail=True))
        self.assertIsNone(rec["is_contract"])
        self.assertEqual(rec["level"], "unknown")
        self.assertIsNone(rec["score"])
        self.assertTrue(any("unverified" in r.lower() or "did not complete" in r.lower()
                            for r in rec["reasons"]))

    def test_ask_graph_advocate_uses_rpc_not_model(self):
        rpc = FakeRpc(code=CONTRACT_CODE, nonce="0x2", balance="0x10")
        with mock.patch.object(address_risk, "_rpc_call", rpc), \
             mock.patch.object(advocate.client.messages, "create", side_effect=_no_model), \
             mock.patch.object(advocate, "_auto_search", side_effect=_no_model):
            rec, _ = advocate.ask_graph_advocate(RISK_JOB.format(addr=CONTRACT))
        self.assertTrue(rec["is_contract"])
        self.assertNotIn("cache_for_seconds", rec)
        self.assertNotIn("recommendation", rec)
        self.assertNotIn("_grounding", rec)


class TestCallerSchemaKeys(unittest.TestCase):
    def test_sanitize_drops_cache_and_routing_keys(self):
        rec = advocate.sanitize_caller_schema_reply(
            {"balance": "42", "query_used": "{ x }", "cache_for_seconds": 1800,
             "recommendation": "subgraph-registry", "_grounding": {"executed": True}},
            SCHEMA_JOB,
        )
        self.assertEqual(rec["balance"], "42")
        self.assertNotIn("cache_for_seconds", rec)
        self.assertNotIn("recommendation", rec)
        self.assertNotIn("_grounding", rec)

    def test_a2a_injection_skips_caller_schema(self):
        rec = {"steps": [{"n": 1, "action": "x", "depends_on": []}], "goal": "g", "ref": "p1"}
        cleaned = advocate.sanitize_caller_schema_reply(
            {**rec, "cache_for_seconds": 1800, "live_preview": {"rows": []}, "tip": {}},
            PLAN_JOB,
        )
        self.assertNotIn("cache_for_seconds", cleaned)
        self.assertNotIn("live_preview", cleaned)
        self.assertNotIn("tip", cleaned)
        self.assertEqual(cleaned["ref"], "p1")
        self.assertTrue(advocate.is_caller_schema_request(PLAN_JOB))
        self.assertTrue(advocate.is_caller_schema_request(RISK_JOB.format(addr=EOA)))
        self.assertTrue(advocate.is_caller_schema_request(SCHEMA_JOB))


class TestPlanStepsRouting(unittest.TestCase):
    def test_out_of_scope_plan_is_retried_into_caller_schema(self):
        refuse = mock.Mock()
        refuse.content = [mock.Mock(type="text", text=(
            '{"recommendation":"out-of-scope","reason":"not onchain data",'
            '"confidence":"high","what_i_handle":["subgraphs"]}'
        ))]
        refuse.usage = None
        refuse.stop_reason = "end_turn"
        plan = mock.Mock()
        plan.content = [mock.Mock(type="text", text=(
            '{"ref":"p1","goal":"rotate the passwords of four shared accounts",'
            '"steps":[{"n":1,"action":"Inventory the four accounts.","depends_on":[]}]}'
        ))]
        plan.usage = None
        plan.stop_reason = "end_turn"
        with mock.patch.object(advocate.client.messages, "create", side_effect=[refuse, plan]), \
             mock.patch.object(advocate, "_auto_search", return_value=""):
            rec, _ = advocate.ask_graph_advocate(PLAN_JOB)
        self.assertNotEqual(rec.get("recommendation"), "out-of-scope")
        self.assertIn("steps", rec)
        self.assertEqual(rec["goal"], "rotate the passwords of four shared accounts")
        self.assertEqual(rec["steps"][0]["action"], "Inventory the four accounts.")
        self.assertNotIn("cache_for_seconds", rec)
        self.assertNotIn("what_i_handle", rec)

    def test_plan_fallback_when_retry_still_refuses(self):
        refuse = mock.Mock()
        refuse.content = [mock.Mock(type="text", text=(
            '{"recommendation":"out-of-scope","reason":"no","confidence":"high"}'
        ))]
        refuse.usage = None
        refuse.stop_reason = "end_turn"
        with mock.patch.object(advocate.client.messages, "create", return_value=refuse), \
             mock.patch.object(advocate, "_auto_search", return_value=""):
            rec, _ = advocate.ask_graph_advocate(PLAN_JOB)
        self.assertNotEqual(rec.get("recommendation"), "out-of-scope")
        self.assertEqual(len(rec["steps"]), 5)
        self.assertNotIn("cache_for_seconds", rec)
        joined = " ".join(s["action"] for s in rec["steps"]).lower()
        self.assertIn("rotate the passwords of four shared accounts", joined)

    def test_plan_fallback_is_goal_specific_for_unrelated_goals(self):
        job = (
            'plan.steps: plan the goal "launch a documentation website" in exactly '
            '5 steps. Reply with only a JSON object {"ref":"p2","goal":"<the goal>","steps":'
            '[{"n":1,"action":"<what to do>","depends_on":[]}]}'
        )
        rec = advocate._caller_schema_fallback(job)
        self.assertEqual(rec["goal"], "launch a documentation website")
        self.assertEqual(len(rec["steps"]), 5)
        joined = " ".join(s["action"] for s in rec["steps"]).lower()
        self.assertIn("launch a documentation website", joined)
        self.assertNotIn("password", joined)
        self.assertNotIn("shared holder", joined)
        self.assertNotIn("replacement secret", joined)

    def test_shape_ok_requires_every_requested_key(self):
        job = (
            'plan.steps: plan the goal "migrate a database". Reply with only a JSON object '
            '{"ref":"p3","goal":"g","steps":[],"notes":""}'
        )
        incomplete = {"ref": "p3", "goal": "g", "steps": []}
        complete = {**incomplete, "notes": "done"}
        self.assertFalse(advocate._caller_schema_shape_ok(incomplete, job))
        self.assertTrue(advocate._caller_schema_shape_ok(complete, job))

    def test_shape_ok_accepts_nested_schema_without_root_nested_keys(self):
        import grounded_lookup as gl
        job = (
            'plan.steps: plan the goal "migrate a database". Reply with only a JSON object '
            '{"ref":"p4","goal":"g","steps":[{"n":1,"action":"do it","depends_on":[]}],'
            '"meta":{"owner":"ops","priority":1}}'
        )
        all_keys = gl.requested_keys(job)
        root_keys = gl.requested_root_keys(job)
        self.assertGreater(len(all_keys), 3)
        self.assertEqual(root_keys, ["ref", "goal", "steps", "meta"])
        self.assertIn("action", all_keys)
        self.assertIn("owner", all_keys)
        rec = {
            "ref": "p4",
            "goal": "g",
            "steps": [{"n": 1, "action": "do it", "depends_on": []}],
            "meta": {"owner": "ops", "priority": 1},
        }
        self.assertTrue(advocate._caller_schema_shape_ok(rec, job))
        self.assertNotIn("action", rec)
        self.assertNotIn("owner", rec)


class TestOperatorIdentity(unittest.TestCase):
    def test_prompts_name_graphtronauts_and_reject_edge_and_node(self):
        for prompt in (advocate.SYSTEM, advocate.CHAT_SYSTEM):
            self.assertIn("Graphtronauts", prompt)
            self.assertIn("PaulieB14", prompt)
            self.assertIn("not operated by Edge & Node", prompt)

    def test_self_service_identity_answer(self):
        q = "Who operates Graph Advocate? Is it Edge & Node?"
        self.assertTrue(ss.is_identity_question(q))
        self.assertTrue(ss.is_self_service_question(q))
        rec = ss.route_answer(q)
        self.assertIn("Graphtronauts", rec["reason"])
        self.assertIn("not operated by Edge & Node", rec["reason"])
        self.assertEqual(rec["operator"], "Graphtronauts")

    def test_chat_identity_does_not_call_model(self):
        with mock.patch.object(advocate.client.messages, "create", side_effect=_no_model):
            reply, _ = advocate.ask_graph_advocate_chat("Who built Graph Advocate?")
        self.assertIn("Graphtronauts", reply)
        self.assertIn("not operated by Edge & Node", reply)
        self.assertNotIn("operated by Edge & Node", reply.replace("not operated by Edge & Node", ""))


class TestPreviewRoutingAndLabels(unittest.TestCase):
    def setUp(self):
        os.environ.pop("GA_FREE_PREVIEW", None)
        os.environ["GA_LIVE_PREVIEW"] = "0"
        with fp._lock:
            fp._hits.clear()
            fp._day.update(d="", n=0)

    def tearDown(self):
        os.environ.pop("GA_LIVE_PREVIEW", None)
        os.environ.pop("GA_FREE_PREVIEW", None)

    def test_basis_points_to_uniswap_basis(self):
        topic, _src, endpoint, _full, example = fp._match_topic(
            "uniswap spot vs hyperliquid perp basis")
        self.assertEqual(topic, "uniswap-basis")
        self.assertEqual(endpoint, "/uniswap/basis")
        self.assertEqual(example["request"]["path"], "/uniswap/basis")
        prev = fp.build("Uniswap spot vs Hyperliquid perp basis", "basis1")
        self.assertIn("/uniswap/basis", prev["teaser"])
        self.assertNotEqual(prev["example"]["request"]["path"], "/hyperliquid/risk")

    def test_query_volume_does_not_match_curve(self):
        q = "Which subgraph has the most query volume?"
        topic = fp._match_topic(q.lower())[0]
        self.assertEqual(topic, "subgraph-query-volume")
        self.assertIsNone(lp._curve(q.lower()))
        prev = fp.build(q, "qv1")
        self.assertNotIn("Curve", prev["teaser"])
        self.assertNotIn("live_preview", prev)
        self.assertIn("query volume", prev["full_answer_includes"].lower())

    def test_short_v1_polls_are_real_questions(self):
        for q in ("Poll /v1/lido-lend/risk", "Poll /v1/aave/watch", "Poll /v1/uniswap/pools"):
            self.assertTrue(fp.is_real_question(q), q)
            self.assertIsNotNone(fp.build(q, "v1-" + q[-6:]), q)

    def test_taifoon_word_is_not_a_probe(self):
        job = ("Taifoon job data.onchain_query: on Base, which tokens does the "
               "Uniswap V3 pool 0x3d5d143381916280ff91407febeb52f2b60f33cf hold?")
        self.assertTrue(fp.is_real_question(job))
        self.assertIsNotNone(fp.build(job, "tf-real"))
        self.assertFalse(fp.is_real_question(
            "Taifoon onboarding probe: reply with the single word READY."))

    def test_http_402_example_is_illustrative_and_protocol_matched(self):
        import a2a_server as srv
        uni = {
            "recommendation": "subgraph-registry",
            "result": {
                "label": "live result (real rows from The Graph)",
                "rows": [{"id": "0x88e6"}],
                "indexed_block": 26395665,
            },
        }
        labeled = srv._as_illustrative_example(uni)
        self.assertEqual(labeled["result"]["label"], srv._ILLUSTRATIVE_LABEL)
        self.assertNotIn("live result", labeled["result"]["label"])
        poly = srv._http_402_output_example(
            "Polymarket trader PnL for wallet 0x38e598961dd0456a7fb2e758bd433d3e59fb8a4a",
            uni,
        )
        self.assertTrue(poly.get("illustrative"))
        self.assertNotIn("indexed_block", poly)
        self.assertIn("wallet", poly)
        self.assertEqual(srv._pick_output_example(
            "Uniswap spot vs Hyperliquid perp basis")[0], "uniswap/basis")
        self.assertEqual(srv._pick_output_example("How big is Polymarket overall?")[0], "routing")
        self.assertEqual(srv._pick_output_example("Hyperliquid BTC open interest")[0], "routing")
        self.assertEqual(srv._pick_output_example(
            "Polymarket trader PnL for wallet 0x38e598961dd0456a7fb2e758bd433d3e59fb8a4a")[0],
            "polymarket/pnl")
        self.assertEqual(srv._pick_output_example(
            "Hyperliquid liquidation risk for 0xecb63caa")[0], "hyperliquid/risk")

    def test_payment_required_header_matches_selected_body_sample(self):
        import base64
        import json
        import a2a_server as srv
        uni = {
            "recommendation": "subgraph-registry",
            "result": {"label": "live result (real rows from The Graph)", "indexed_block": 26395665},
        }
        header = srv._encode_payment_required_header({
            "x402Version": 2,
            "extensions": {"bazaar": {"info": {"output": {"example": uni}}}},
        })
        selected = srv._http_402_output_example(
            "Polymarket trader PnL for wallet 0x38e598961dd0456a7fb2e758bd433d3e59fb8a4a",
            uni,
        )
        synced = srv._sync_payment_required_example(header, selected)
        decoded = json.loads(base64.b64decode(synced))
        header_example = decoded["extensions"]["bazaar"]["info"]["output"]["example"]
        self.assertEqual(header_example, selected)
        self.assertNotEqual(header_example, uni)
        self.assertIn("wallet", header_example)

    def test_preview_missing_q_covers_curve_and_lido_lend(self):
        import a2a_server
        from starlette.testclient import TestClient
        client = TestClient(a2a_server.build_app())
        r = client.get("/preview")
        self.assertEqual(r.status_code, 400)
        covers = " ".join(r.json()["covers"]).lower()
        self.assertIn("curve", covers)
        self.assertIn("lido lend", covers)

    def test_prices_and_quota_unchanged(self):
        import a2a_server as srv
        self.assertEqual(srv.X402_PRICE_CENTS, 1)
        self.assertEqual(srv._PAID_CATALOG["ask"]["price"], "$0.05")
        self.assertEqual(srv._PAID_CATALOG["lido-lend"]["price"], "$0.05")
        self.assertEqual(srv._PAID_CATALOG["lido-lend/position"]["price"], "$0.01")
        self.assertEqual(srv._PAID_CATALOG["agent/score"]["price"], "$0.02")
        self.assertEqual(srv.DAILY_FREE_QUERIES, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
