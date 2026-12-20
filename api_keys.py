"""Prepaid API key rail (SQLite-backed) + Stripe Checkout/webhook helpers.

Runs alongside x402 on all paid endpoints:
- Keys are prefixed 'ga_live_' and stored only as SHA-256 hashes.
- Balances are integer micro-USD (10_000 = $0.01, 50_000 = $0.05, 1_000_000 = $1.00).
- Debits run inside BEGIN IMMEDIATE transactions so concurrent requests
  cannot double-spend, and 5xx handler failures are refunded idempotently.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MICROUSD_PER_USD = 1_000_000
KEY_PREFIX = "ga_live_"

CREDIT_PACKS_USD: dict[int, int] = {
    5: 5_000_000,
    20: 20_000_000,
    50: 50_000_000,
}


class StripeNotConfiguredError(RuntimeError):
    """Raised when STRIPE_SECRET_KEY / STRIPE_WEBHOOK_SECRET is not set."""


class InvalidPackError(ValueError):
    """Raised when a caller asks for an unsupported credit pack amount."""


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_db_path() -> Path:
    explicit = os.environ.get("API_KEYS_DB_PATH", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = os.environ.get("DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir) / "api_keys.db"
    activity = Path(os.environ.get("ACTIVITY_DB_PATH", "/data/activity.db"))
    candidate = activity.parent / "api_keys.db"
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        if os.access(candidate.parent, os.W_OK):
            return candidate
    except OSError:
        pass
    return Path("/tmp/ga_api_keys.db")


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def format_usd(microusd: int) -> str:
    return f"{microusd / MICROUSD_PER_USD:.4f}"


def _connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(db_path: Path | str | None = None) -> Path:
    path = Path(db_path) if db_path is not None else default_db_path()
    conn = _connect(path)
    try:
        conn.execute("BEGIN")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_hash TEXT NOT NULL UNIQUE,
                key_prefix TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                balance_microusd INTEGER NOT NULL DEFAULT 0,
                total_spent_microusd INTEGER NOT NULL DEFAULT 0,
                total_calls INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_api_keys_prefix ON api_keys(key_prefix)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS key_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_id INTEGER NOT NULL,
                endpoint TEXT NOT NULL,
                cost_microusd INTEGER NOT NULL,
                status TEXT NOT NULL,
                http_status INTEGER,
                timestamp TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_key_usage_key_ts ON key_usage(key_id, id DESC)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stripe_sessions (
                session_id TEXT PRIMARY KEY,
                key_id INTEGER NOT NULL,
                amount_microusd INTEGER NOT NULL,
                email TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_key_claims (
                stripe_session_id TEXT PRIMARY KEY,
                plaintext_key TEXT,
                key_prefix TEXT NOT NULL,
                credits_microusd INTEGER NOT NULL,
                is_topup INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                claimed_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS credit_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_id INTEGER NOT NULL,
                amount_microusd INTEGER NOT NULL,
                source TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return path


def create_key(
    balance_microusd: int = 0,
    label: str = "",
    email: str = "",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    if balance_microusd < 0:
        raise ValueError("balance_microusd must be >= 0")
    init_db(db_path)
    raw = KEY_PREFIX + secrets.token_urlsafe(24)
    kh = hash_key(raw)
    prefix = raw[:14]
    now = _utc_iso()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            INSERT INTO api_keys (key_hash, key_prefix, label, email, balance_microusd, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (kh, prefix, (label or "")[:120], (email or "")[:160], int(balance_microusd), now, now),
        )
        key_id = cur.lastrowid
        if int(balance_microusd) > 0:
            conn.execute(
                "INSERT INTO credit_ledger (key_id, amount_microusd, source, created_at) VALUES (?, ?, 'admin', ?)",
                (key_id, int(balance_microusd), now),
            )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    return {
        "api_key": raw,
        "key_id": key_id,
        "key_prefix": prefix,
        "label": (label or "")[:120],
        "email": (email or "")[:160],
        "balance_microusd": int(balance_microusd),
        "balance_usd": round(balance_microusd / MICROUSD_PER_USD, 6),
        "created_at": now,
        "note": "Save this key now — it is stored as a SHA-256 hash and will not be shown again.",
    }


def topup_key(
    amount_microusd: int,
    *,
    key_id: int | None = None,
    raw_key: str | None = None,
    key_prefix: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    if amount_microusd <= 0:
        raise ValueError("amount_microusd must be > 0")
    init_db(db_path)
    now = _utc_iso()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = None
        if raw_key:
            row = conn.execute("SELECT * FROM api_keys WHERE key_hash = ?", (hash_key(raw_key),)).fetchone()
        elif key_id is not None:
            row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (int(key_id),)).fetchone()
        elif key_prefix:
            row = conn.execute(
                "SELECT * FROM api_keys WHERE key_prefix = ? AND revoked = 0 ORDER BY id DESC LIMIT 1",
                (key_prefix,),
            ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return None
        new_bal = int(row["balance_microusd"]) + int(amount_microusd)
        conn.execute(
            "UPDATE api_keys SET balance_microusd = ?, updated_at = ? WHERE id = ?",
            (new_bal, now, row["id"]),
        )
        conn.execute(
            "INSERT INTO credit_ledger (key_id, amount_microusd, source, created_at) VALUES (?, ?, 'admin', ?)",
            (row["id"], int(amount_microusd), now),
        )
        conn.execute("COMMIT")
        return {
            "key_id": row["id"],
            "key_prefix": row["key_prefix"],
            "label": row["label"],
            "added_microusd": int(amount_microusd),
            "added_usd": round(amount_microusd / MICROUSD_PER_USD, 6),
            "balance_microusd": new_bal,
            "balance_usd": round(new_bal / MICROUSD_PER_USD, 6),
            "updated_at": now,
        }
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def revoke_key(
    *,
    key_id: int | None = None,
    raw_key: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    init_db(db_path)
    now = _utc_iso()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if raw_key:
            cur = conn.execute(
                "UPDATE api_keys SET revoked = 1, updated_at = ? WHERE key_hash = ?",
                (now, hash_key(raw_key)),
            )
        elif key_id is not None:
            cur = conn.execute(
                "UPDATE api_keys SET revoked = 1, updated_at = ? WHERE id = ?",
                (now, int(key_id)),
            )
        else:
            conn.execute("ROLLBACK")
            return False
        changed = cur.rowcount > 0
        conn.execute("COMMIT")
        return changed
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def get_balance(raw_key: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    if not raw_key:
        return None
    init_db(db_path)
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ?",
            (hash_key(raw_key),),
        ).fetchone()
        if not row or row["revoked"]:
            return None
        recent = conn.execute(
            """
            SELECT endpoint, cost_microusd, status, http_status, timestamp
            FROM key_usage
            WHERE key_id = ?
            ORDER BY id DESC
            LIMIT 20
            """,
            (row["id"],),
        ).fetchall()
        bal = int(row["balance_microusd"])
        spent = int(row["total_spent_microusd"])
        return {
            "key_id": row["id"],
            "key_prefix": row["key_prefix"],
            "label": row["label"],
            "balance_microusd": bal,
            "balance_usd": round(bal / MICROUSD_PER_USD, 6),
            "total_spent_microusd": spent,
            "total_spent_usd": round(spent / MICROUSD_PER_USD, 6),
            "total_calls": int(row["total_calls"]),
            "created_at": row["created_at"],
            "recent_usage": [
                {
                    "endpoint": r["endpoint"],
                    "cost_microusd": int(r["cost_microusd"]),
                    "cost_usd": round(int(r["cost_microusd"]) / MICROUSD_PER_USD, 6),
                    "status": r["status"],
                    "http_status": r["http_status"],
                    "timestamp": r["timestamp"],
                }
                for r in recent
            ],
        }
    finally:
        conn.close()


def debit_atomic(
    raw_key: str,
    endpoint: str,
    cost_microusd: int,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically validate key and debit cost_microusd if balance is sufficient."""
    if not raw_key:
        return {"ok": False, "error": "invalid_api_key", "http_status": 401}
    init_db(db_path)
    cost = int(cost_microusd)
    now = _utc_iso()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ?",
            (hash_key(raw_key),),
        ).fetchone()
        if not row or row["revoked"]:
            conn.execute("ROLLBACK")
            return {
                "ok": False,
                "error": "invalid_api_key",
                "message": "API key is invalid or revoked.",
                "http_status": 401,
            }
        bal = int(row["balance_microusd"])
        if bal < cost:
            conn.execute("ROLLBACK")
            need_s = format_usd(cost)
            have_s = format_usd(bal)
            return {
                "ok": False,
                "error": "insufficient_credits",
                "message": f"Insufficient prepaid API key balance: need USD {need_s}, have USD {have_s}.",
                "http_status": 402,
                "key_prefix": row["key_prefix"],
                "balance_microusd": bal,
                "balance_usd": round(bal / MICROUSD_PER_USD, 6),
                "required_microusd": cost,
                "required_usd": round(cost / MICROUSD_PER_USD, 6),
            }
        new_bal = bal - cost
        conn.execute(
            """
            UPDATE api_keys
            SET balance_microusd = ?,
                total_spent_microusd = total_spent_microusd + ?,
                total_calls = total_calls + 1,
                updated_at = ?
            WHERE id = ?
            """,
            (new_bal, cost, now, row["id"]),
        )
        cur = conn.execute(
            """
            INSERT INTO key_usage (key_id, endpoint, cost_microusd, status, timestamp)
            VALUES (?, ?, ?, 'debited', ?)
            """,
            (row["id"], endpoint, cost, now),
        )
        usage_id = cur.lastrowid
        conn.execute("COMMIT")
        return {
            "ok": True,
            "key_id": row["id"],
            "key_prefix": row["key_prefix"],
            "usage_id": usage_id,
            "cost_microusd": cost,
            "balance_microusd": new_bal,
            "balance_usd": round(new_bal / MICROUSD_PER_USD, 6),
        }
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def finalize_usage(
    usage_id: int,
    http_status: int = 200,
    db_path: Path | str | None = None,
) -> None:
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE key_usage SET status = 'completed', http_status = ? WHERE id = ? AND status = 'debited'",
            (int(http_status), int(usage_id)),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
    finally:
        conn.close()


def refund_usage(
    usage_id: int,
    http_status: int = 500,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Idempotently refund a debited call (e.g. when the upstream handler returns 5xx)."""
    now = _utc_iso()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        u = conn.execute("SELECT * FROM key_usage WHERE id = ?", (int(usage_id),)).fetchone()
        if not u or u["status"] != "debited":
            conn.execute("ROLLBACK")
            return None
        cost = int(u["cost_microusd"])
        key_id = int(u["key_id"])
        conn.execute(
            """
            UPDATE api_keys
            SET balance_microusd = balance_microusd + ?,
                total_spent_microusd = MAX(0, total_spent_microusd - ?),
                total_calls = MAX(0, total_calls - 1),
                updated_at = ?
            WHERE id = ?
            """,
            (cost, cost, now, key_id),
        )
        conn.execute(
            "UPDATE key_usage SET status = 'refunded', http_status = ? WHERE id = ?",
            (int(http_status), int(usage_id)),
        )
        row = conn.execute("SELECT balance_microusd FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        conn.execute("COMMIT")
        new_bal = int(row["balance_microusd"]) if row else 0
        return {
            "refunded": True,
            "usage_id": int(usage_id),
            "refunded_microusd": cost,
            "balance_microusd": new_bal,
            "balance_usd": round(new_bal / MICROUSD_PER_USD, 6),
        }
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def extract_api_key_from_headers(headers: dict[str, str]) -> str | None:
    """Extract a prepaid API key from X-API-Key or Authorization: Bearer ga_...

    Only treats Authorization: Bearer as a GA API key when the token starts
    with ga_ so non-GA bearer tokens are ignored cleanly. Any non-empty
    X-API-Key header is returned (so an invalid X-API-Key gets a 401).
    """
    x_key = (headers.get("x-api-key") or "").strip()
    if x_key:
        return x_key
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok.startswith("ga_"):
            return tok
    return None


# ── Stripe Checkout + Webhook (lightweight httpx + HMAC-SHA256) ──────────────

async def create_stripe_checkout_session(
    pack_usd: int,
    *,
    email: str = "",
    existing_key_prefix: str = "",
    label: str = "",
    public_url: str = "https://graphadvocate.com",
) -> dict[str, Any]:
    secret = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if not secret:
        raise StripeNotConfiguredError("STRIPE_SECRET_KEY is not configured")
    try:
        pack = int(pack_usd)
    except (TypeError, ValueError):
        raise InvalidPackError("pack_usd must be one of 5, 20, 50")
    if pack not in CREDIT_PACKS_USD:
        raise InvalidPackError("Unsupported credit pack; choose one of " + str(sorted(CREDIT_PACKS_USD)))

    microusd = CREDIT_PACKS_USD[pack]
    success_url = os.environ.get(
        "STRIPE_SUCCESS_URL",
        f"{public_url.rstrip('/')}/?checkout=success&session_id={{CHECKOUT_SESSION_ID}}",
    )
    cancel_url = os.environ.get("STRIPE_CANCEL_URL", f"{public_url.rstrip('/')}/?checkout=cancelled")
    form: dict[str, str] = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "line_items[0][price_data][currency]": "usd",
        "line_items[0][price_data][unit_amount]": str(pack * 100),
        "line_items[0][price_data][product_data][name]": f"Graph Advocate API Credits (USD {pack})",
        "line_items[0][price_data][product_data][description]": (
            f"Prepaid API key credits for graphadvocate.com ({pack * 100} $0.01 calls)."
        ),
        "line_items[0][quantity]": "1",
        # Use standard Stripe processing (not Stripe Managed Payments / merchant-of-record).
        "managed_payments[enabled]": "false",
        "metadata[pack_usd]": str(pack),
        "metadata[microusd]": str(microusd),
    }
    if email:
        form["customer_email"] = email.strip()[:160]
    if existing_key_prefix:
        form["metadata[existing_key_prefix]"] = existing_key_prefix.strip()[:32]
    if label:
        form["metadata[label]"] = label.strip()[:120]

    import httpx
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.post(
            "https://api.stripe.com/v1/checkout/sessions",
            data=form,
            headers={"Authorization": f"Bearer {secret}"},
        )
        r.raise_for_status()
        data = r.json()
    return {
        "checkout_url": data.get("url"),
        "session_id": data.get("id"),
        "pack_usd": pack,
        "credits_microusd": microusd,
    }


def verify_stripe_signature(
    payload: bytes,
    sig_header: str,
    webhook_secret: str,
    tolerance_s: int = 300,
    now_ts: float | None = None,
) -> bool:
    if not sig_header or not webhook_secret:
        return False
    ts_val: int | None = None
    v1_sigs: list[str] = []
    for part in sig_header.split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k == "t":
            try:
                ts_val = int(v)
            except ValueError:
                return False
        elif k == "v1":
            v1_sigs.append(v)
    if ts_val is None or not v1_sigs:
        return False
    now = time.time() if now_ts is None else now_ts
    if abs(now - ts_val) > tolerance_s:
        return False
    signed = f"{ts_val}.".encode("utf-8") + payload
    expected = hmac.new(webhook_secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in v1_sigs)


def process_stripe_webhook(
    event: dict[str, Any],
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Handle a verified Stripe webhook event idempotently by session ID."""
    etype = event.get("type")
    if etype != "checkout.session.completed":
        return {"ok": True, "ignored": True, "event_type": etype}
    obj = (event.get("data") or {}).get("object") or {}
    session_id = str(obj.get("id") or "").strip()
    if not session_id:
        return {"ok": False, "error": "missing_session_id"}
    payment_status = str(obj.get("payment_status") or "paid").lower()
    if payment_status not in ("paid", "no_payment_required"):
        return {"ok": True, "ignored": True, "reason": f"payment_status={payment_status}"}

    meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    microusd = 0
    if meta.get("microusd"):
        try:
            microusd = int(meta["microusd"])
        except (TypeError, ValueError):
            microusd = 0
    if microusd <= 0 and meta.get("pack_usd"):
        try:
            microusd = CREDIT_PACKS_USD.get(int(meta["pack_usd"]), int(float(meta["pack_usd"]) * MICROUSD_PER_USD))
        except (TypeError, ValueError):
            microusd = 0
    if microusd <= 0 and obj.get("amount_total"):
        try:
            # Stripe amount_total is in cents; 1 cent = 10,000 micro-USD.
            microusd = int(obj["amount_total"]) * 10_000
        except (TypeError, ValueError):
            microusd = 0
    if microusd <= 0:
        return {"ok": False, "error": "invalid_amount"}

    email = str(
        (obj.get("customer_details") or {}).get("email")
        or obj.get("customer_email")
        or ""
    ).strip()[:160]
    existing_prefix = str(meta.get("existing_key_prefix") or "").strip()
    label = str(meta.get("label") or email or f"stripe:{session_id[:16]}").strip()[:120]

    init_db(db_path)
    now = _utc_iso()
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        prev = conn.execute(
            "SELECT session_id, key_id, amount_microusd FROM stripe_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if prev:
            conn.execute("ROLLBACK")
            return {
                "ok": True,
                "idempotent_replay": True,
                "session_id": session_id,
                "key_id": prev["key_id"],
                "amount_microusd": int(prev["amount_microusd"]),
            }

        target = None
        if existing_prefix:
            target = conn.execute(
                "SELECT * FROM api_keys WHERE key_prefix = ? AND revoked = 0 ORDER BY id DESC LIMIT 1",
                (existing_prefix,),
            ).fetchone()

        minted_raw: str | None = None
        if target:
            key_id = int(target["id"])
            key_prefix = str(target["key_prefix"])
            new_bal = int(target["balance_microusd"]) + microusd
            conn.execute(
                "UPDATE api_keys SET balance_microusd = ?, updated_at = ? WHERE id = ?",
                (new_bal, now, key_id),
            )
            action = "topped_up"
        else:
            minted_raw = KEY_PREFIX + secrets.token_urlsafe(24)
            key_prefix = minted_raw[:14]
            cur = conn.execute(
                """
                INSERT INTO api_keys (key_hash, key_prefix, label, email, balance_microusd, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (hash_key(minted_raw), key_prefix, label, email, microusd, now, now),
            )
            key_id = int(cur.lastrowid)
            new_bal = microusd
            action = "created"

        conn.execute(
            """
            INSERT INTO stripe_sessions (session_id, key_id, amount_microusd, email, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, key_id, microusd, email, now),
        )
        # One-time delivery record: the buyer claims the plaintext key on the
        # success page via GET /billing/claim. Top-ups never store plaintext.
        claim_created = int(time.time())
        conn.execute(
            """
            INSERT OR IGNORE INTO pending_key_claims
                (stripe_session_id, plaintext_key, key_prefix, credits_microusd, is_topup, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                None if target else minted_raw,
                key_prefix,
                microusd,
                1 if target else 0,
                claim_created,
                claim_created + CLAIM_TTL_S,
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    res: dict[str, Any] = {
        "ok": True,
        "action": action,
        "session_id": session_id,
        "key_id": key_id,
        "key_prefix": key_prefix,
        "added_microusd": microusd,
        "balance_microusd": new_bal,
        "balance_usd": round(new_bal / MICROUSD_PER_USD, 6),
    }
    if minted_raw:
        res["api_key"] = minted_raw
    return res


# ── One-time Stripe API key delivery ─────────────────────────────────────────

CLAIM_TTL_S = 86400  # plaintext is claimable for 24h, then wiped


def claim_stripe_session(
    session_id: str,
    db_path: Path | str | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Deliver a purchased key exactly once, then wipe the stored plaintext.

    Returns {"status": "pending" | "claimed" | "already_claimed" | "expired", ...}.
    Plaintext is only ever returned for status == "claimed".
    """
    init_db(db_path)
    now = int(time.time() if now_ts is None else now_ts)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE pending_key_claims SET plaintext_key = NULL "
            "WHERE expires_at < ? AND plaintext_key IS NOT NULL",
            (now,),
        )
        row = conn.execute(
            "SELECT * FROM pending_key_claims WHERE stripe_session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            conn.execute("COMMIT")
            return {"status": "pending"}
        prefix = str(row["key_prefix"])
        credits = int(row["credits_microusd"])
        is_topup = bool(row["is_topup"])
        if row["claimed_at"] is not None:
            conn.execute("COMMIT")
            return {
                "status": "already_claimed",
                "key_prefix": prefix,
                "credits_microusd": credits,
                "credits_usd": round(credits / MICROUSD_PER_USD, 6),
                "is_topup": is_topup,
            }
        if int(row["expires_at"]) < now:
            conn.execute(
                "UPDATE pending_key_claims SET plaintext_key = NULL WHERE stripe_session_id = ?",
                (session_id,),
            )
            conn.execute("COMMIT")
            return {"status": "expired", "key_prefix": prefix, "is_topup": is_topup}
        plaintext = row["plaintext_key"]
        conn.execute(
            "UPDATE pending_key_claims SET claimed_at = ?, plaintext_key = NULL WHERE stripe_session_id = ?",
            (now, session_id),
        )
        conn.execute("COMMIT")
        out: dict[str, Any] = {
            "status": "claimed",
            "key_prefix": prefix,
            "credits_microusd": credits,
            "credits_usd": round(credits / MICROUSD_PER_USD, 6),
            "is_topup": is_topup,
        }
        if not is_topup and plaintext:
            out["api_key"] = plaintext
        return out
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


# ── Dashboard aggregation (read-only, public-safe) ───────────────────────────

def _stripe_mode() -> str:
    key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if key.startswith(("sk_live_", "rk_live_")):
        return "live"
    if key.startswith(("sk_test_", "rk_test_")):
        return "test"
    return "off"


def _empty_dashboard_summary() -> dict[str, Any]:
    return {
        "stripe_enabled": bool(
            os.environ.get("STRIPE_SECRET_KEY", "").strip()
            and os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
        ),
        "stripe_mode": _stripe_mode(),
        "stripe_revenue_usd": 0.0,
        "stripe_topup_count": 0,
        "admin_grants_usd": 0.0,
        "total_credits_spent_usd": 0.0,
        "outstanding_balance_usd": 0.0,
        "active_keys": 0,
        "total_keys": 0,
        "prepaid_paid_calls": 0,
        "recent_topups": [],
        "recent_debits": [],
    }


def get_dashboard_summary(db_path: Path | str | None = None) -> dict[str, Any]:
    """Read-only prepaid/Stripe stats for the public dashboard.

    Only aggregate numbers and public-safe row fields (key_prefix, amount_usd,
    source, endpoint, created_at) are returned: never key hashes, raw keys,
    emails, labels, or Stripe session IDs.
    """
    out = _empty_dashboard_summary()
    path = Path(db_path) if db_path is not None else default_db_path()
    if not path.exists():
        return out
    try:
        init_db(path)
        conn = _connect(path)
    except Exception as exc:
        log.warning(f"prepaid dashboard summary unavailable: {type(exc).__name__}")
        return out
    try:
        def usd(m):
            return round(int(m or 0) / MICROUSD_PER_USD, 4)

        row = conn.execute(
            "SELECT COALESCE(SUM(amount_microusd), 0) AS s, COUNT(*) AS n FROM stripe_sessions"
        ).fetchone()
        stripe_micro = int(row["s"])
        out["stripe_revenue_usd"] = usd(stripe_micro)
        out["stripe_topup_count"] = int(row["n"])

        # Credits ever issued = current balances + net spend (refunds restore
        # balance and reduce total_spent), so admin grants = issued - Stripe.
        issued = int(conn.execute(
            "SELECT COALESCE(SUM(balance_microusd + total_spent_microusd), 0) FROM api_keys"
        ).fetchone()[0])
        out["admin_grants_usd"] = usd(max(0, issued - stripe_micro))

        spent = conn.execute(
            "SELECT COALESCE(SUM(cost_microusd), 0) AS s, COUNT(*) AS n FROM key_usage "
            "WHERE status != 'refunded'"
        ).fetchone()
        out["total_credits_spent_usd"] = usd(spent["s"])
        out["prepaid_paid_calls"] = int(spent["n"])

        keys = conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN revoked = 0 THEN 1 ELSE 0 END), 0) AS active, "
            "COALESCE(SUM(CASE WHEN revoked = 0 THEN balance_microusd ELSE 0 END), 0) AS outstanding "
            "FROM api_keys"
        ).fetchone()
        out["total_keys"] = int(keys["total"])
        out["active_keys"] = int(keys["active"])
        out["outstanding_balance_usd"] = usd(keys["outstanding"])

        topups: list[dict[str, Any]] = []
        for r in conn.execute(
            "SELECT k.key_prefix AS key_prefix, s.amount_microusd AS amt, s.created_at AS ts "
            "FROM stripe_sessions s LEFT JOIN api_keys k ON k.id = s.key_id "
            "ORDER BY s.created_at DESC LIMIT 10"
        ).fetchall():
            topups.append({"key_prefix": r["key_prefix"] or "", "amount_usd": usd(r["amt"]),
                           "source": "stripe", "created_at": r["ts"]})
        for r in conn.execute(
            "SELECT k.key_prefix AS key_prefix, l.amount_microusd AS amt, l.created_at AS ts "
            "FROM credit_ledger l LEFT JOIN api_keys k ON k.id = l.key_id "
            "WHERE l.source = 'admin' ORDER BY l.id DESC LIMIT 10"
        ).fetchall():
            topups.append({"key_prefix": r["key_prefix"] or "", "amount_usd": usd(r["amt"]),
                           "source": "admin", "created_at": r["ts"]})
        topups.sort(key=lambda t: str(t["created_at"] or ""), reverse=True)
        out["recent_topups"] = topups[:10]

        out["recent_debits"] = [
            {"key_prefix": r["key_prefix"] or "", "endpoint": r["endpoint"],
             "amount_usd": usd(r["cost_microusd"]), "created_at": r["timestamp"]}
            for r in conn.execute(
                "SELECT k.key_prefix AS key_prefix, u.endpoint, u.cost_microusd, u.timestamp "
                "FROM key_usage u LEFT JOIN api_keys k ON k.id = u.key_id "
                "WHERE u.status != 'refunded' ORDER BY u.id DESC LIMIT 10"
            ).fetchall()
        ]
    except Exception as exc:
        log.warning(f"prepaid dashboard summary failed: {type(exc).__name__}")
    finally:
        conn.close()
    return out
