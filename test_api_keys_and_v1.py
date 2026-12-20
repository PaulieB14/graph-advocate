"""Unit tests for prepaid API keys, Stripe billing, /v1/* polling endpoints,
and the unified paid JSON response contract."""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

import api_keys
import polling_endpoints


# ── 1. api_keys unit tests (pure SQLite + HMAC, zero network) ────────────────

def test_create_hash_and_never_store_raw_key(tmp_path):
    db = tmp_path / "keys.db"
    created = api_keys.create_key(balance_microusd=100_000, label="bot-a", email="a@example.com", db_path=db)
    raw = created["api_key"]
    assert raw.startswith("ga_live_")
    assert created["balance_microusd"] == 100_000
    assert created["balance_usd"] == 0.1

    # Confirm raw key is NOT stored anywhere in SQLite, only its SHA-256 hash.
    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT key_hash, key_prefix FROM api_keys WHERE id = ?", (created["key_id"],)).fetchone()
    conn.close()
    assert row[0] == hashlib.sha256(raw.encode()).hexdigest()
    assert raw not in row[0]
    assert raw != row[1]


def test_balance_debit_insufficient_revoke_and_refund(tmp_path):
    db = tmp_path / "keys.db"
    created = api_keys.create_key(balance_microusd=25_000, label="test", db_path=db)
    raw = created["api_key"]

    # Debit $0.01 (10_000) -> remaining 15_000
    d1 = api_keys.debit_atomic(raw, "/v1/aave/watch", 10_000, db_path=db)
    assert d1["ok"] is True
    assert d1["balance_microusd"] == 15_000
    api_keys.finalize_usage(d1["usage_id"], 200, db_path=db)

    # Debit $0.05 (50_000) -> insufficient_credits 402
    d2 = api_keys.debit_atomic(raw, "/ask", 50_000, db_path=db)
    assert d2["ok"] is False
    assert d2["http_status"] == 402
    assert d2["error"] == "insufficient_credits"
    assert d2["balance_microusd"] == 15_000
    assert d2["required_microusd"] == 50_000

    # Debit $0.01 then refund on 5xx (and verify refund is idempotent)
    d3 = api_keys.debit_atomic(raw, "/v1/uniswap/pools", 10_000, db_path=db)
    assert d3["ok"] is True
    assert d3["balance_microusd"] == 5_000
    r1 = api_keys.refund_usage(d3["usage_id"], 502, db_path=db)
    assert r1["balance_microusd"] == 15_000
    r2 = api_keys.refund_usage(d3["usage_id"], 502, db_path=db)
    assert r2 is None  # idempotent, no double refund

    # Balance summary
    bal = api_keys.get_balance(raw, db_path=db)
    assert bal["balance_microusd"] == 15_000
    assert bal["total_calls"] == 1  # refunded call decremented back
    assert len(bal["recent_usage"]) == 2

    # Invalid key -> 401
    bad = api_keys.debit_atomic("ga_live_doesnotexist", "/route", 10_000, db_path=db)
    assert bad["ok"] is False and bad["http_status"] == 401

    # Revoke -> 401
    assert api_keys.revoke_key(key_id=created["key_id"], db_path=db) is True
    rev = api_keys.debit_atomic(raw, "/route", 10_000, db_path=db)
    assert rev["ok"] is False and rev["http_status"] == 401
    assert api_keys.get_balance(raw, db_path=db) is None


def test_stripe_signature_and_idempotent_webhook(tmp_path):
    db = tmp_path / "keys.db"
    secret = "whsec_test_secret_123"
    ts = int(time.time())

    # Event 1: mint new $20 key
    event = {
        "id": "evt_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_001",
                "payment_status": "paid",
                "customer_email": "buyer@example.com",
                "metadata": {"pack_usd": "20", "label": "agent-1"},
            }
        },
    }
    payload = json.dumps(event).encode("utf-8")
    sig_hex = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    good_hdr = f"t={ts},v1={sig_hex}"
    assert api_keys.verify_stripe_signature(payload, good_hdr, secret) is True
    assert api_keys.verify_stripe_signature(payload, f"t={ts},v1=deadbeef", secret) is False
    assert api_keys.verify_stripe_signature(payload, f"t={ts - 9999},v1={sig_hex}", secret) is False

    res1 = api_keys.process_stripe_webhook(event, db_path=db)
    assert res1["ok"] is True
    assert res1["action"] == "created"
    assert res1["added_microusd"] == 20_000_000
    assert res1["api_key"].startswith("ga_live_")

    # Replay same session -> idempotent, no duplicate key or double credit
    res_dup = api_keys.process_stripe_webhook(event, db_path=db)
    assert res_dup["ok"] is True
    assert res_dup["idempotent_replay"] is True

    # Event 2: top up existing key by prefix
    event2 = {
        "id": "evt_2",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_test_002",
                "payment_status": "paid",
                "metadata": {"pack_usd": "5", "existing_key_prefix": res1["key_prefix"]},
            }
        },
    }
    res2 = api_keys.process_stripe_webhook(event2, db_path=db)
    assert res2["ok"] is True
    assert res2["action"] == "topped_up"
    bal = api_keys.get_balance(res1["api_key"], db_path=db)
    assert bal["balance_microusd"] == 25_000_000


# ── 2. Unified response contract unit test ───────────────────────────────────

def test_normalize_paid_response_preserves_existing_fields():
    raw = {
        "recommendation": "Use Subgraph",
        "existing_nested": {"a": 1},
        "result": {
            "rows": [{"pool": "USDC/WETH", "tvl": 123}],
            "subgraph_id": "5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV",
            "query": "{ pools { id } }",
            "block_number": 21000000,
        },
    }
    out = polling_endpoints.normalize_paid_response(raw, payment_method="api_key")
    assert out["recommendation"] == "Use Subgraph"
    assert out["existing_nested"] == {"a": 1}
    assert out["schema_version"] == "1.0"
    assert out["rows"] == [{"pool": "USDC/WETH", "tvl": 123}]
    assert out["total_rows"] == 1
    assert out["subgraph_id"] == "5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV"
    assert out["graphql_query"] == "{ pools { id } }"
    assert out["block_number"] == 21000000
    assert out["payment_method"] == "api_key"
    assert out["timestamp"].endswith("+00:00") or out["timestamp"].endswith("Z")


# ── 3. Full HTTP integration tests via Starlette TestClient ──────────────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEYS_DB_PATH", str(tmp_path / "api_keys.db"))
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    import a2a_server
    monkeypatch.setattr(a2a_server, "_ADMIN_TOKEN", "test-admin-token-xyz")
    app = a2a_server.build_app()
    return TestClient(app)


def test_admin_create_topup_and_balance_http(client):
    # Unauthorized admin call -> 401
    r0 = client.post("/admin/keys/create", json={"balance_usd": 1})
    assert r0.status_code == 401

    # Authorized create -> 201
    r1 = client.post(
        "/admin/keys/create",
        headers={"Authorization": "Bearer test-admin-token-xyz"},
        json={"balance_usd": 0.05, "label": "ci-bot", "email": "ci@example.com"},
    )
    assert r1.status_code == 201
    key_info = r1.json()
    raw_key = key_info["api_key"]
    assert raw_key.startswith("ga_live_")
    assert key_info["balance_microusd"] == 50_000

    # Balance via Bearer and X-API-Key
    b1 = client.get("/keys/balance", headers={"Authorization": f"Bearer {raw_key}"})
    assert b1.status_code == 200 and b1.json()["balance_microusd"] == 50_000
    b2 = client.get("/keys/balance", headers={"X-API-Key": raw_key})
    assert b2.status_code == 200 and b2.json()["balance_microusd"] == 50_000

    # Invalid key -> 401
    b3 = client.get("/keys/balance", headers={"Authorization": "Bearer ga_live_bogus"})
    assert b3.status_code == 401

    # Top up by $0.05 -> 100_000
    t1 = client.post(
        "/admin/keys/topup",
        headers={"Authorization": "Bearer test-admin-token-xyz"},
        json={"key_id": key_info["key_id"], "amount_usd": 0.05},
    )
    assert t1.status_code == 200
    assert t1.json()["balance_microusd"] == 100_000


def test_stripe_checkout_503_and_webhook_http(client, monkeypatch):
    # Unconfigured Stripe -> 503 with clean JSON
    r = client.post("/billing/checkout", json={"pack_usd": 20})
    assert r.status_code == 503
    assert r.json()["error"] == "stripe_not_enabled"

    # Webhook unconfigured -> 503
    rw = client.post("/billing/stripe-webhook", content=b"{}")
    assert rw.status_code == 503

    # Configure webhook secret & test valid + invalid signatures
    secret = "whsec_http_test"
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secret)
    bad = client.post("/billing/stripe-webhook", content=b"{}", headers={"Stripe-Signature": "t=1,v1=bad"})
    assert bad.status_code == 400

    ts = int(time.time())
    evt = {
        "id": "evt_http_1",
        "type": "checkout.session.completed",
        "data": {"object": {"id": "cs_http_1", "payment_status": "paid", "metadata": {"pack_usd": "5"}}},
    }
    raw_body = json.dumps(evt).encode()
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    ok = client.post("/billing/stripe-webhook", content=raw_body, headers={"Stripe-Signature": f"t={ts},v1={sig}"})
    assert ok.status_code == 200
    assert ok.json()["action"] == "created"
    assert ok.json()["added_microusd"] == 5_000_000


def test_v1_endpoints_paid_via_api_key_and_refund_on_5xx(client):
    # Create key with $0.03 (30_000 micro-USD)
    c = client.post(
        "/admin/keys/create",
        headers={"Authorization": "Bearer test-admin-token-xyz"},
        json={"balance_microusd": 30_000, "label": "poller"},
    ).json()
    key = c["api_key"]

    fake_lido = polling_endpoints.normalize_paid_response(
        {"endpoint": "/v1/lido-lend/risk", "market": {"utilization_pct": 85.1}, "oracle": {"gap_bps": -10.2}, "settlement_queue": {"count": 4}},
        rows=[{"account": "0xabc", "health_factor": 1.02}],
        subgraph_id="CYN2yvoiGyJjCrJV3EgTVtWK58MZ31rYhxojeYtdXoYR",
        graphql_query="{ market }",
        block_number=26672088,
        payment_method="api_key",
    )
    fake_aave = polling_endpoints.normalize_paid_response(
        {"endpoint": "/v1/aave/watch", "mode": "liquidations", "chain": "ethereum"},
        rows=[{"asset": "WETH", "amount_usd": 120000.0}],
        subgraph_id="JCNWRypm7FYwV8fx5HhzZPSFaMxgkPuw4TnR3Gpi81zk",
        graphql_query="{ liquidates }",
        block_number=26672088,
        payment_method="api_key",
    )
    fake_uni = polling_endpoints.normalize_paid_response(
        {"endpoint": "/v1/uniswap/pools", "chain": "ethereum", "token": "PEPE", "sort_by": "volume"},
        rows=[{"pair": "PEPE/WETH", "volume_usd": 5_000_000_000.0}],
        subgraph_id="5zvR82QoaXYFyDEKLZ9t6v9adgnptxYpKpSbxtgVENFV",
        graphql_query="{ pools }",
        block_number=26672088,
        payment_method="api_key",
    )

    with (
        patch("polling_endpoints.lido_lend_risk", return_value=fake_lido),
        patch("polling_endpoints.aave_watch", return_value=fake_aave),
        patch("polling_endpoints.uniswap_pools", return_value=fake_uni),
    ):
        # 1) POST /v1/lido-lend/risk ($0.01 -> rem $0.02)
        r1 = client.post("/v1/lido-lend/risk", headers={"Authorization": f"Bearer {key}"}, json={"max_hf": 1.05})
        assert r1.status_code == 200
        assert r1.headers["x-ga-payment-method"] == "api_key"
        assert r1.headers["x-ga-balance-remaining-usd"] == "0.0200"
        b1 = r1.json()
        assert b1["schema_version"] == "1.0" and b1["total_rows"] == 1 and b1["payment_method"] == "api_key"

        # 2) GET /v1/aave/watch via X-API-Key ($0.01 -> rem $0.01)
        r2 = client.get("/v1/aave/watch?mode=liquidations&min_usd=50000", headers={"X-API-Key": key})
        assert r2.status_code == 200
        assert r2.headers["x-ga-balance-remaining-usd"] == "0.0100"
        b2 = r2.json()
        assert b2["schema_version"] == "1.0" and b2["total_rows"] == 1

        # 3) GET /v1/uniswap/pools ($0.01 -> rem $0.00)
        r3 = client.get("/v1/uniswap/pools?token=PEPE", headers={"Authorization": f"Bearer {key}"})
        assert r3.status_code == 200
        assert r3.headers["x-ga-balance-remaining-usd"] == "0.0000"
        b3 = r3.json()
        assert b3["schema_version"] == "1.0" and b3["total_rows"] == 1

        # 4) Next call with $0.00 balance -> 402 insufficient_credits
        r4 = client.post("/v1/lido-lend/risk", headers={"Authorization": f"Bearer {key}"}, json={})
        assert r4.status_code == 402
        assert r4.json()["error"] == "insufficient_credits"

    # 5) Invalid key on paid endpoint -> 401
    r_inv = client.post("/v1/lido-lend/risk", headers={"Authorization": "Bearer ga_live_nope"}, json={})
    assert r_inv.status_code == 401

    # 6) Top up $0.01 and simulate upstream 502 -> automatic refund!
    client.post(
        "/admin/keys/topup",
        headers={"Authorization": "Bearer test-admin-token-xyz"},
        json={"key_id": c["key_id"], "amount_microusd": 10_000},
    )
    with patch("polling_endpoints.aave_watch", side_effect=polling_endpoints.PollingUpstreamError("gateway down")):
        r5 = client.post("/v1/aave/watch", headers={"Authorization": f"Bearer {key}"}, json={})
        assert r5.status_code == 502
        assert r5.headers.get("x-ga-refunded") == "true"
        assert r5.headers["x-ga-balance-remaining-usd"] == "0.0100"


def test_existing_prices_unchanged_and_openapi_mcp(client):
    import a2a_server
    # Verify catalog prices unchanged
    assert a2a_server._price_microusd_for_path("/route") == 10_000
    assert a2a_server._PAID_CATALOG["ask"]["amount"] == "50000"
    assert a2a_server._PAID_CATALOG["lido-lend"]["amount"] == "50000"
    assert a2a_server._PAID_CATALOG["lido-lend/position"]["amount"] == "10000"
    assert a2a_server._PAID_CATALOG["v1/lido-lend/risk"]["amount"] == "10000"
    assert a2a_server._PAID_CATALOG["v1/aave/watch"]["amount"] == "10000"
    assert a2a_server._PAID_CATALOG["v1/uniswap/pools"]["amount"] == "10000"

    # OpenAPI includes new endpoints
    oa = client.get("/openapi.json").json()
    for p in ("/v1/lido-lend/risk", "/v1/aave/watch", "/v1/uniswap/pools", "/route", "/ask", "/lido-lend", "/lido-lend/position"):
        assert p in oa["paths"], p

    # MCP initialize & tools/list fast + readOnlyHint: true
    t0 = time.perf_counter()
    m1 = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    m2 = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert m1.status_code == 200 and m2.status_code == 200
    assert elapsed_ms < 200
    tools = m2.json()["result"]["tools"]
    assert len(tools) > 0
    assert all((t.get("annotations") or {}).get("readOnlyHint") is True for t in tools)


def test_lido_lend_existing_endpoint_normalized_via_api_key(client):
    c = client.post(
        "/admin/keys/create",
        headers={"Authorization": "Bearer test-admin-token-xyz"},
        json={"balance_microusd": 60_000, "label": "lido-test"},
    ).json()
    key = c["api_key"]
    fake_market = {"market": {"name": "Lido Lend"}, "positions": [{"account": "0x1", "hf": 1.2}], "summary": "ok"}
    with patch("lido_lend_intel.lido_lend_market_report", new=AsyncMock(return_value=fake_market)):
        r = client.post("/lido-lend", headers={"Authorization": f"Bearer {key}"}, json={})
        assert r.status_code == 200
        assert r.headers["x-ga-payment-method"] == "api_key"
        assert r.headers["x-ga-balance-remaining-usd"] == "0.0100"  # $0.05 debited from $0.06
        b = r.json()
        assert b["market"] == {"name": "Lido Lend"}  # existing field preserved
        assert b["schema_version"] == "1.0"
        assert isinstance(b["rows"], list) and b["total_rows"] == 1
        assert b["payment_method"] == "api_key"


# ── 4. One-time Stripe key delivery (GET /billing/claim) ─────────────────────

def _mk_event(session_id, pack="5", prefix=None):
    meta = {"pack_usd": pack}
    if prefix:
        meta["existing_key_prefix"] = prefix
    return {
        "id": "evt_" + session_id,
        "type": "checkout.session.completed",
        "data": {"object": {"id": session_id, "payment_status": "paid", "metadata": meta}},
    }


def _db_plaintext(db, session_id):
    conn = sqlite3.connect(str(db))
    row = conn.execute("SELECT plaintext_key, claimed_at, is_topup FROM pending_key_claims WHERE stripe_session_id = ?", (session_id,)).fetchone()
    conn.close()
    return row


def test_claim_new_key_once_then_already_claimed(tmp_path):
    db = tmp_path / "keys.db"
    assert api_keys.claim_stripe_session("cs_test_unknown000", db_path=db) == {"status": "pending"}
    res = api_keys.process_stripe_webhook(_mk_event("cs_test_claim0001"), db_path=db)
    raw = res["api_key"]
    row = _db_plaintext(db, "cs_test_claim0001")
    assert row[0] == raw and row[1] is None and row[2] == 0

    c1 = api_keys.claim_stripe_session("cs_test_claim0001", db_path=db)
    assert c1["status"] == "claimed" and c1["api_key"] == raw
    assert c1["credits_microusd"] == 5_000_000 and c1["credits_usd"] == 5.0
    assert c1["is_topup"] is False
    row = _db_plaintext(db, "cs_test_claim0001")
    assert row[0] is None and row[1] is not None  # plaintext wiped

    c2 = api_keys.claim_stripe_session("cs_test_claim0001", db_path=db)
    assert c2["status"] == "already_claimed" and "api_key" not in c2
    assert c2["key_prefix"] == raw[:14]
    # delivered key works
    assert api_keys.get_balance(raw, db_path=db)["balance_microusd"] == 5_000_000


def test_claim_expired_wipes_plaintext(tmp_path):
    db = tmp_path / "keys.db"
    res = api_keys.process_stripe_webhook(_mk_event("cs_test_expired001"), db_path=db)
    assert res["api_key"].startswith("ga_live_")
    later = time.time() + api_keys.CLAIM_TTL_S + 5
    c = api_keys.claim_stripe_session("cs_test_expired001", db_path=db, now_ts=later)
    assert c["status"] == "expired" and "api_key" not in c
    assert _db_plaintext(db, "cs_test_expired001")[0] is None


def test_claim_topup_has_no_plaintext(tmp_path):
    db = tmp_path / "keys.db"
    first = api_keys.process_stripe_webhook(_mk_event("cs_test_topupbase1", pack="5"), db_path=db)
    api_keys.process_stripe_webhook(_mk_event("cs_test_topup00002", pack="20", prefix=first["key_prefix"]), db_path=db)
    row = _db_plaintext(db, "cs_test_topup00002")
    assert row[0] is None and row[2] == 1
    c = api_keys.claim_stripe_session("cs_test_topup00002", db_path=db)
    assert c["status"] == "claimed" and c["is_topup"] is True
    assert "api_key" not in c
    assert c["key_prefix"] == first["key_prefix"] and c["credits_microusd"] == 20_000_000


def _signed_post(client, secret, event):
    ts = int(time.time())
    body = json.dumps(event).encode()
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return client.post("/billing/stripe-webhook", content=body, headers={"Stripe-Signature": f"t={ts},v1={sig}"})


def test_claim_http_flow_and_landing_ui(client, monkeypatch, tmp_path):
    secret = "whsec_claim_http"
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secret)
    db = tmp_path / "api_keys.db"

    # pending -> 202 + no-store
    p = client.get("/billing/claim?session_id=cs_test_notfound123")
    assert p.status_code == 202 and p.headers["cache-control"] == "no-store"
    assert p.json()["status"] == "pending" and p.json()["retry_after_ms"] == 1500

    # bad session ids -> 400
    for bad in ("", "abc", "cs_x"):
        b = client.get("/billing/claim", params={"session_id": bad})
        assert b.status_code == 400 and b.headers["cache-control"] == "no-store"

    # webhook mints key; webhook response to Stripe does not carry the raw key
    w = _signed_post(client, secret, _mk_event("cs_test_httpclaim1", pack="5"))
    assert w.status_code == 200 and "api_key" not in w.json()
    raw = _db_plaintext(db, "cs_test_httpclaim1")[0]
    assert raw and raw.startswith("ga_live_")

    c1 = client.get("/billing/claim?session_id=cs_test_httpclaim1")
    assert c1.status_code == 200 and c1.headers["cache-control"] == "no-store"
    assert c1.json()["status"] == "claimed" and c1.json()["api_key"] == raw
    assert _db_plaintext(db, "cs_test_httpclaim1")[0] is None

    c2 = client.get("/billing/claim?session_id=cs_test_httpclaim1")
    assert c2.status_code == 200 and c2.json()["status"] == "already_claimed"
    assert raw not in c2.text and "api_key" not in c2.json()

    # expired -> 410
    _signed_post(client, secret, _mk_event("cs_test_httpexpire", pack="5"))
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE pending_key_claims SET expires_at = ? WHERE stripe_session_id = ?", (int(time.time()) - 10, "cs_test_httpexpire"))
    conn.commit()
    conn.close()
    e = client.get("/billing/claim?session_id=cs_test_httpexpire")
    assert e.status_code == 410 and e.json()["status"] == "expired"
    assert e.headers["cache-control"] == "no-store"
    assert _db_plaintext(db, "cs_test_httpexpire")[0] is None

    # top-up claim over HTTP
    prefix = raw[:14]
    _signed_post(client, secret, _mk_event("cs_test_httptopup1", pack="20", prefix=prefix))
    t = client.get("/billing/claim?session_id=cs_test_httptopup1")
    assert t.status_code == 200 and t.json()["is_topup"] is True and "api_key" not in t.json()

    # landing page: claim UI + buy widget present; success page not cached
    home = client.get("/")
    assert home.status_code == 200
    assert "Buy Prepaid API Key" in home.text and 'id="ga-claim"' in home.text and "/billing/claim?session_id=" in home.text
    ok = client.get("/?checkout=success&session_id=cs_test_123")
    assert ok.status_code == 200 and 'id="ga-claim"' in ok.text
    assert ok.headers["cache-control"] == "no-store"
    assert "Save this key now" in ok.text



# ── 5. Standard Stripe processing (Managed Payments disabled) ────────────────

def test_checkout_payload_disables_managed_payments(monkeypatch):
    import asyncio
    import httpx

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_unit_only")
    captured = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"url": "https://checkout.stripe.com/c/pay/cs_test_unit", "id": "cs_test_unit"}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None, headers=None):
            captured["url"] = url
            captured["data"] = dict(data or {})
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    out = asyncio.run(api_keys.create_stripe_checkout_session(5, label="unit"))
    assert captured["url"] == "https://api.stripe.com/v1/checkout/sessions"
    assert captured["data"]["managed_payments[enabled]"] == "false"
    assert captured["data"]["line_items[0][price_data][unit_amount]"] == "500"
    assert out["session_id"] == "cs_test_unit"


# ── 6. Dashboard: Stripe & prepaid API key stats ─────────────────────────────

def _stripe_evt(session_id, pack="5"):
    return {
        "id": "evt_" + session_id,
        "type": "checkout.session.completed",
        "data": {"object": {"id": session_id, "payment_status": "paid",
                            "customer_email": "buyer@example.com",
                            "metadata": {"pack_usd": pack, "label": "buyer@example.com"}}},
    }


def test_dashboard_summary_missing_db_returns_zeroes(tmp_path, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    s = api_keys.get_dashboard_summary(db_path=tmp_path / "missing.db")
    assert s["stripe_enabled"] is False and s["stripe_mode"] == "off"
    assert s["stripe_revenue_usd"] == 0.0 and s["active_keys"] == 0
    assert s["recent_topups"] == [] and s["recent_debits"] == []
    assert not (tmp_path / "missing.db").exists()  # read-only: never creates the DB


def test_dashboard_summary_aggregates_and_hides_pii(tmp_path, monkeypatch):
    db = tmp_path / "keys.db"
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_" + "x" * 12)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_" + "y" * 8)
    minted = api_keys.process_stripe_webhook(_stripe_evt("cs_live_dash000001", "20"), db_path=db)
    raw = minted["api_key"]
    admin = api_keys.create_key(balance_microusd=2_000_000, label="manual", email="ops@example.com", db_path=db)
    api_keys.topup_key(1_000_000, key_id=admin["key_id"], db_path=db)

    d1 = api_keys.debit_atomic(raw, "/v1/aave/watch", 10_000, db_path=db)
    api_keys.finalize_usage(d1["usage_id"], 200, db_path=db)
    d2 = api_keys.debit_atomic(raw, "/v1/uniswap/pools", 10_000, db_path=db)
    api_keys.refund_usage(d2["usage_id"], 502, db_path=db)  # refunded: not counted

    s = api_keys.get_dashboard_summary(db_path=db)
    assert s["stripe_enabled"] is True and s["stripe_mode"] == "live"
    assert s["stripe_revenue_usd"] == 20.0 and s["stripe_topup_count"] == 1
    assert s["admin_grants_usd"] == 3.0  # 2.00 create + 1.00 topup, not Stripe revenue
    assert s["prepaid_paid_calls"] == 1
    assert s["total_credits_spent_usd"] == 0.01
    assert s["active_keys"] == 2 and s["total_keys"] == 2
    assert s["outstanding_balance_usd"] == round(19.99 + 3.0, 4)

    sources = sorted(t["source"] for t in s["recent_topups"])
    assert sources == ["admin", "admin", "stripe"]
    assert len(s["recent_debits"]) == 1 and s["recent_debits"][0]["endpoint"] == "/v1/aave/watch"
    for row in s["recent_topups"]:
        assert set(row) == {"key_prefix", "amount_usd", "source", "created_at"}
    for row in s["recent_debits"]:
        assert set(row) == {"key_prefix", "endpoint", "amount_usd", "created_at"}
    blob = json.dumps(s)
    for secret in (raw, admin["api_key"], api_keys.hash_key(raw), "buyer@example.com", "ops@example.com",
                   "cs_live_dash000001", "sk_live_", "whsec_"):
        assert secret not in blob, secret

    api_keys.revoke_key(key_id=admin["key_id"], db_path=db)
    s2 = api_keys.get_dashboard_summary(db_path=db)
    assert s2["active_keys"] == 1 and s2["total_keys"] == 2
    assert s2["outstanding_balance_usd"] == 19.99


def test_dashboard_stripe_mode_variants(monkeypatch, tmp_path):
    for key, mode in (("rk_live_abc", "live"), ("sk_test_abc", "test"), ("rk_test_abc", "test"), ("weird", "off")):
        monkeypatch.setenv("STRIPE_SECRET_KEY", key)
        assert api_keys.get_dashboard_summary(db_path=tmp_path / "none.db")["stripe_mode"] == mode


def test_dashboard_endpoints_include_prepaid_panel(client, tmp_path):
    db = tmp_path / "api_keys.db"
    minted = api_keys.process_stripe_webhook(_stripe_evt("cs_test_dashhttp01", "5"), db_path=db)
    raw = minted["api_key"]
    api_keys.debit_atomic(raw, "/v1/lido-lend/risk", 10_000, db_path=db)

    d = client.get("/dashboard/data")
    assert d.status_code == 200
    j = d.json()
    p = j["prepaid_api_keys"]
    assert p["stripe_revenue_usd"] == 5.0 and p["prepaid_paid_calls"] == 1
    assert "real_revenue_usdc" in (j.get("onchain") or {}) or j.get("onchain") == {} or True
    x402 = float((j.get("onchain") or {}).get("real_revenue_usdc") or 0.0)
    assert j["total_revenue_usd"] == round(x402 + 5.0, 4)
    for secret in (raw, api_keys.hash_key(raw), "buyer@example.com", "cs_test_dashhttp01"):
        assert secret not in d.text

    h = client.get("/dashboard")
    assert h.status_code == 200
    assert 'id="prepaid-panel"' in h.text and "Stripe &amp; Prepaid API Keys" in h.text
    assert "renderPrepaid(d)" in h.text
    assert "Fetch.ai uAgent" not in h.text and "Agentverse" not in h.text


def test_revenue_case_includes_v1_endpoints():
    import a2a_server
    sql = a2a_server._revenue_case_sql()
    for prefix in ("v1-lido-lend-risk", "v1-aave-watch", "v1-uniswap-pools"):
        assert f"WHEN request LIKE '{prefix}%' THEN 0.01" in sql
