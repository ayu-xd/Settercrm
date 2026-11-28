"""Small durable SQLite inbox/outbox ledger for local single-worker deployments.

For multiple app instances, replace this store with the existing Postgres
connection or a managed queue before enabling production webhooks.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any


class WebhookInbox:
    def __init__(self, path: str | Path | None = None):
        configured = path or os.getenv("IG_INBOX_DB", "instagram-inbox.sqlite3")
        self.path = Path(configured)
        if not self.path.is_absolute():
            self.path = Path(__file__).resolve().parents[1] / self.path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS inbound_events (
                message_id TEXT PRIMARY KEY,
                sender_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0,
                received_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                error_code TEXT,
                available_at REAL NOT NULL DEFAULT 0,
                lease_until REAL
            )""")
            # Upgrade existing local inbox databases without deleting events.
            columns = {row[1] for row in db.execute("PRAGMA table_info(inbound_events)")}
            if "available_at" not in columns:
                db.execute("ALTER TABLE inbound_events ADD COLUMN available_at REAL NOT NULL DEFAULT 0")
            if "lease_until" not in columns:
                db.execute("ALTER TABLE inbound_events ADD COLUMN lease_until REAL")
            db.execute("CREATE INDEX IF NOT EXISTS idx_inbound_events_status ON inbound_events(status, received_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS setter_conversations (
                id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS app_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS instagram_threads (
                sender_id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                updated_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS outbound_events (
                idempotency_key TEXT PRIMARY KEY,
                recipient_id TEXT NOT NULL,
                body TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'prepared',
                provider_message_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                error_code TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS model_usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trace_id TEXT,
                model TEXT NOT NULL,
                status TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_input_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_attempted_input_tokens INTEGER NOT NULL DEFAULT 0,
                key_attempts INTEGER NOT NULL DEFAULT 1,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                error_type TEXT,
                created_at REAL NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_model_usage_created ON model_usage_events(created_at)")

    def _connect(self, timeout: float = 15):
        db = sqlite3.connect(self.path, timeout=timeout)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(f"PRAGMA busy_timeout={max(100, int(timeout * 1000))}")
        return db

    def enqueue(self, event: dict[str, Any]) -> bool:
        now = time.time()
        with self._connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO inbound_events(message_id,sender_id,account_id,payload,received_at,updated_at) VALUES(?,?,?,?,?,?)",
                (event["message_id"], event["sender_id"], event.get("account_id", ""), json.dumps(event, ensure_ascii=False), now, now),
            )
            return cursor.rowcount == 1

    def counts(self) -> dict[str, int]:
        with self._connect() as db:
            rows = db.execute("SELECT status, COUNT(*) AS n FROM inbound_events GROUP BY status").fetchall()
        return {str(row["status"]): int(row["n"]) for row in rows}

    def expire_stale_processing(self) -> int:
        """Retire expired worker leases so abandoned jobs do not look actively in flight."""
        now = time.time()
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE inbound_events SET status='failed', updated_at=?, error_code='expired_lease', lease_until=NULL "
                "WHERE status='processing' AND ((lease_until IS NOT NULL AND lease_until<=?) "
                "OR (lease_until IS NULL AND updated_at<=?))",
                (now, now, now - 300),
            )
            return max(0, int(cursor.rowcount or 0))

    def active_work_counts(self) -> dict[str, int]:
        """Count queued events and processing events whose leases are still live."""
        now = time.time()
        with self._connect() as db:
            queued = db.execute("SELECT COUNT(*) FROM inbound_events WHERE status='queued'").fetchone()[0]
            processing = db.execute(
                "SELECT COUNT(*) FROM inbound_events WHERE status='processing' AND "
                "(lease_until IS NULL OR lease_until>?)", (now,),
            ).fetchone()[0]
        return {"queued": int(queued), "processing": int(processing)}

    def record_model_usage(self, event: dict[str, Any]) -> None:
        """Store token counts and metadata only; never store prompts, replies, or keys."""
        with self._connect(timeout=0.5) as db:
            db.execute(
                "INSERT INTO model_usage_events(trace_id,model,status,prompt_tokens,completion_tokens,cached_tokens,"
                "estimated_input_tokens,estimated_attempted_input_tokens,key_attempts,latency_ms,error_type,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(event.get("trace_id") or "")[:32] or None,
                    str(event.get("model") or "unknown")[:120],
                    str(event.get("status") or "unknown")[:32],
                    max(0, int(event.get("prompt_tokens") or 0)),
                    max(0, int(event.get("completion_tokens") or 0)),
                    max(0, int(event.get("cached_tokens") or 0)),
                    max(0, int(event.get("estimated_input_tokens") or 0)),
                    max(0, int(event.get("estimated_attempted_input_tokens") or 0)),
                    max(0, int(event.get("key_attempts") or 0)),
                    max(0, int(event.get("latency_ms") or 0)),
                    str(event.get("error_type") or "")[:80] or None,
                    float(event.get("created_at") or time.time()),
                ),
            )

    def model_usage_summary(self, *, recent_limit: int = 50) -> dict[str, Any]:
        now = time.time()
        local_now = datetime.now().astimezone()
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._connect() as db:
            totals = db.execute(
                "SELECT COUNT(*) AS requests, SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, SUM(cached_tokens) AS cached_tokens, "
                "SUM(estimated_attempted_input_tokens) AS estimated_attempted_input_tokens "
                "FROM model_usage_events"
            ).fetchone()
            today = db.execute(
                "SELECT COUNT(*) AS requests, SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, SUM(cached_tokens) AS cached_tokens, "
                "SUM(estimated_attempted_input_tokens) AS estimated_attempted_input_tokens "
                "FROM model_usage_events WHERE created_at>=?", (day_start,),
            ).fetchone()
            models = db.execute(
                "SELECT model, COUNT(*) AS requests, SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, SUM(cached_tokens) AS cached_tokens "
                "FROM model_usage_events GROUP BY model ORDER BY requests DESC"
            ).fetchall()
            recent = db.execute(
                "SELECT trace_id,model,status,prompt_tokens,completion_tokens,cached_tokens,"
                "estimated_input_tokens,estimated_attempted_input_tokens,key_attempts,latency_ms,error_type,created_at "
                "FROM model_usage_events ORDER BY id DESC LIMIT ?", (max(1, min(int(recent_limit), 200)),),
            ).fetchall()

        def clean(row):
            return {key: (int(row[key] or 0) if key != "model" else row[key]) for key in row.keys()}

        return {
            "total": clean(totals),
            "today": clean(today),
            "by_model": [clean(row) for row in models],
            "recent": [{**dict(row), "created_at": float(row["created_at"])} for row in recent],
        }

    def load_conversations(self) -> dict[str, dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT id,payload FROM setter_conversations").fetchall()
        output = {}
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict):
                output[str(row["id"])] = payload
        return output

    def save_conversation(self, conversation_id: str, payload: dict[str, Any]) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO setter_conversations(id,payload,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
                (conversation_id, json.dumps(payload, ensure_ascii=False), time.time()),
            )

    def delete_conversation(self, conversation_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM setter_conversations WHERE id=?", (conversation_id,))

    def clear_conversations(self) -> int:
        """Erase stored chat text while retaining event IDs and usage totals for dedupe/metrics."""
        with self._connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            cursor = db.execute("DELETE FROM setter_conversations")
            db.execute("UPDATE inbound_events SET payload='{}', sender_id='cleared', account_id=''")
            db.execute("UPDATE outbound_events SET body='{}', recipient_id='cleared'")
            db.execute("DELETE FROM instagram_threads")
            deleted = max(0, int(cursor.rowcount or 0))
        # Truncate old WAL frames too, so cleared message payloads do not linger there.
        checkpoint = self._connect()
        try:
            checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        finally:
            checkpoint.close()
        return deleted

    def metadata(self, key: str) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT value FROM app_metadata WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_metadata(self, key: str, value: str) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO app_metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value),
            )

    def inbound_status(self, message_id: str) -> dict[str, str | None]:
        with self._connect() as db:
            row = db.execute(
                "SELECT status,error_code FROM inbound_events WHERE message_id=?", (message_id,)
            ).fetchone()
        return {"status": str(row["status"]), "error_code": row["error_code"]} if row else {
            "status": "missing", "error_code": None,
        }

    def claim_next(self) -> dict[str, Any] | None:
        """Lease the next due event; reclaim processing jobs after a crashed/reloaded worker."""
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM inbound_events WHERE "
                "((status='queued' AND available_at<=?) OR "
                "(status='processing' AND lease_until IS NOT NULL AND lease_until<=?)) "
                "AND NOT EXISTS (SELECT 1 FROM inbound_events older WHERE "
                "older.sender_id=inbound_events.sender_id AND older.account_id=inbound_events.account_id "
                "AND older.status IN ('queued','processing') AND "
                "(older.received_at<inbound_events.received_at OR "
                "(older.received_at=inbound_events.received_at AND older.message_id<inbound_events.message_id))) "
                "ORDER BY received_at LIMIT 1",
                (now, now),
            ).fetchone()
            if row is None:
                db.commit()
                return None
            db.execute(
                "UPDATE inbound_events SET status='processing', attempts=attempts+1, updated_at=?, "
                "lease_until=?, error_code=NULL WHERE message_id=?",
                (now, now + 300, row["message_id"]),
            )
            db.commit()
        return {**dict(row), "attempts": int(row["attempts"]) + 1, "status": "processing", "payload": json.loads(row["payload"])}

    def claim_sender_batch(self, sender_id: str, account_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """Lease queued messages from one sender in arrival order for one reply."""
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM inbound_events WHERE status='queued' AND sender_id=? AND account_id=? "
                "AND available_at<=? ORDER BY received_at, message_id LIMIT ?",
                (sender_id, account_id, now, max(1, min(int(limit), 100))),
            ).fetchall()
            if not rows:
                db.commit()
                return []
            ids = [row["message_id"] for row in rows]
            placeholders = ",".join("?" for _ in ids)
            db.execute(
                f"UPDATE inbound_events SET status='processing', attempts=attempts+1, updated_at=?, "
                f"lease_until=?, error_code=NULL WHERE message_id IN ({placeholders})",
                [now, now + 300, *ids],
            )
            db.commit()
        return [
            {**dict(row), "attempts": int(row["attempts"]) + 1, "status": "processing", "payload": json.loads(row["payload"])}
            for row in rows
        ]

    def finish_inbound(self, message_id: str, *, status: str, error_code: str | None = None) -> None:
        if status not in {"processed", "queued", "human_review", "failed"}:
            raise ValueError("Invalid inbound event status.")
        with self._connect() as db:
            db.execute(
                "UPDATE inbound_events SET status=?, updated_at=?, error_code=?, lease_until=NULL WHERE message_id=?",
                (status, time.time(), (error_code or "")[:80] or None, message_id),
            )

    def schedule_retry(self, message_id: str, *, available_at: float, error_code: str) -> None:
        """Persist a delayed retry so the worker stays free during provider cooldowns."""
        with self._connect() as db:
            db.execute(
                "UPDATE inbound_events SET status='queued', available_at=?, updated_at=?, "
                "error_code=?, lease_until=NULL WHERE message_id=?",
                (available_at, time.time(), (error_code or "retry")[:80], message_id),
            )

    def thread_for_sender(self, sender_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT conversation_id FROM instagram_threads WHERE sender_id=?", (sender_id,)).fetchone()
        return str(row["conversation_id"]) if row else None

    def bind_thread(self, sender_id: str, account_id: str, conversation_id: str) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO instagram_threads(sender_id,account_id,conversation_id,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(sender_id) DO UPDATE SET account_id=excluded.account_id, conversation_id=excluded.conversation_id, updated_at=excluded.updated_at",
                (sender_id, account_id, conversation_id, time.time()),
            )

    def prepare_outbound(self, key: str, recipient_id: str, body: dict[str, Any]) -> bool:
        now = time.time()
        with self._connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO outbound_events(idempotency_key,recipient_id,body,created_at,updated_at) VALUES(?,?,?,?,?)",
                (key, recipient_id, json.dumps(body, ensure_ascii=False), now, now),
            )
            return cursor.rowcount == 1

    def finish_outbound(self, key: str, *, status: str, provider_message_id: str | None = None, error_code: str | None = None) -> None:
        if status not in {"sent", "failed", "unknown"}:
            raise ValueError("Invalid outbound event status.")
        with self._connect() as db:
            db.execute(
                "UPDATE outbound_events SET status=?, provider_message_id=?, updated_at=?, error_code=? WHERE idempotency_key=?",
                (status, provider_message_id, time.time(), (error_code or "")[:80] or None, key),
            )

    def outbound_status(self, key: str) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT status FROM outbound_events WHERE idempotency_key=?", (key,)).fetchone()
        return str(row["status"]) if row else None

    def sent_asset_kinds(self, recipient_id: str) -> set[str]:
        """Return asset kinds already confirmed sent to this recipient."""
        if not recipient_id:
            return set()
        with self._connect() as db:
            rows = db.execute(
                "SELECT body FROM outbound_events WHERE recipient_id=? AND status='sent'",
                (recipient_id,),
            ).fetchall()
        kinds = set()
        for row in rows:
            try:
                kind = str(json.loads(row["body"]).get("kind") or "").strip().lower()
            except (ValueError, TypeError, AttributeError):
                continue
            if kind:
                kinds.add(kind)
        return kinds

