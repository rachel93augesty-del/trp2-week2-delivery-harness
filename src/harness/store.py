"""Durable state for the front door, in SQLite.

It holds what must survive a restart so nothing is done twice:
orders (one per order_id), the first answer to each deliver request_id,
and the first response to each signed call's webhook-id.

The database file holds run tokens and secrets from submit_order, so it lives
under data/, which git ignores.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY,
    run_id       TEXT,
    kind         TEXT NOT NULL,
    product_id   TEXT NOT NULL,
    client_name  TEXT,
    request_text TEXT,
    world_json   TEXT,
    virtual_now  TEXT,
    state        TEXT NOT NULL,
    stage        TEXT,
    note         TEXT,
    release      TEXT,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    product_id   TEXT PRIMARY KEY,
    live_version TEXT,
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    request_id        TEXT PRIMARY KEY,
    product_id        TEXT,
    kind              TEXT,
    virtual_now       TEXT,
    served_by_version TEXT,
    result_json       TEXT NOT NULL,
    created_at        REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    product_id  TEXT NOT NULL,
    version     TEXT NOT NULL,
    config_json TEXT NOT NULL,
    created_at  REAL NOT NULL,
    PRIMARY KEY (product_id, version)
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id     TEXT PRIMARY KEY,
    product_id    TEXT,
    state         TEXT NOT NULL,          -- done | pending_approval
    policy        TEXT,
    decision_json TEXT,
    result_json   TEXT,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id   TEXT PRIMARY KEY,
    ticket_id     TEXT NOT NULL,
    product_id    TEXT,
    state         TEXT NOT NULL,          -- pending | executing | done
    decision      TEXT,                   -- approved | rejected
    plan_json     TEXT NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS approval_decisions (
    approval_id TEXT PRIMARY KEY,
    decision    TEXT NOT NULL,
    data_json   TEXT NOT NULL,
    received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_events (
    webhook_id  TEXT PRIMARY KEY,
    type        TEXT,
    data_json   TEXT,
    received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS signed_responses (
    webhook_id   TEXT PRIMARY KEY,
    status       INTEGER NOT NULL,
    headers_json TEXT NOT NULL,
    body         BLOB NOT NULL,
    created_at   REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: str | Path):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    # ---- orders -------------------------------------------------------------

    def insert_order_if_new(self, order: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert the order unless its order_id exists. Returns (order row, created)."""
        now = time.time()
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order["order_id"],)
            ).fetchone()
            if row is not None:
                return dict(row), False
            self._db.execute(
                """INSERT INTO orders (order_id, run_id, kind, product_id, client_name,
                   request_text, world_json, virtual_now, state, stage, note, release,
                   created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', NULL, NULL, NULL, ?, ?)""",
                (
                    order["order_id"],
                    order.get("run_id"),
                    order["kind"],
                    order["product_id"],
                    order.get("client_name"),
                    order.get("request_text"),
                    json.dumps(order.get("world") or {}),
                    order.get("virtual_now"),
                    now,
                    now,
                ),
            )
            row = self._db.execute(
                "SELECT * FROM orders WHERE order_id = ?", (order["order_id"],)
            ).fetchone()
            return dict(row), True

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    def update_order(self, order_id: str, **fields: Any) -> None:
        allowed = {"state", "stage", "note", "release"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        cols = ", ".join(f"{k} = ?" for k in sets)
        with self._lock:
            self._db.execute(
                f"UPDATE orders SET {cols}, updated_at = ? WHERE order_id = ?",
                (*sets.values(), time.time(), order_id),
            )

    # ---- products -----------------------------------------------------------

    def set_live_version(self, product_id: str, version: str) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO products (product_id, live_version, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(product_id) DO UPDATE SET live_version = excluded.live_version,
                   updated_at = excluded.updated_at""",
                (product_id, version, time.time()),
            )

    def live_version(self, product_id: str) -> str | None:
        row = self._db.execute(
            "SELECT live_version FROM products WHERE product_id = ?", (product_id,)
        ).fetchone()
        return row["live_version"] if row else None

    # ---- deliveries ---------------------------------------------------------

    def get_delivery(self, request_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT result_json FROM deliveries WHERE request_id = ?", (request_id,)
        ).fetchone()
        return json.loads(row["result_json"]) if row else None

    def save_delivery(self, request_id: str, product_id: str, kind: str, virtual_now: str,
                      result: dict[str, Any]) -> dict[str, Any]:
        """Save the first result for a request_id. If one exists, return that instead."""
        with self._lock:
            row = self._db.execute(
                "SELECT result_json FROM deliveries WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is not None:
                return json.loads(row["result_json"])
            self._db.execute(
                """INSERT INTO deliveries (request_id, product_id, kind, virtual_now,
                   served_by_version, result_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (request_id, product_id, kind, virtual_now, result.get("served_by_version"),
                 json.dumps(result), time.time()),
            )
            return result

    # ---- signed call replay -------------------------------------------------

    def get_signed_response(self, webhook_id: str) -> tuple[int, list[list[str]], bytes] | None:
        row = self._db.execute(
            "SELECT status, headers_json, body FROM signed_responses WHERE webhook_id = ?",
            (webhook_id,),
        ).fetchone()
        if row is None:
            return None
        return row["status"], json.loads(row["headers_json"]), bytes(row["body"])

    def save_signed_response(self, webhook_id: str, status: int, headers: list[list[str]],
                             body: bytes) -> None:
        with self._lock:
            self._db.execute(
                """INSERT OR IGNORE INTO signed_responses (webhook_id, status, headers_json,
                   body, created_at) VALUES (?, ?, ?, ?, ?)""",
                (webhook_id, status, json.dumps(headers), body, time.time()),
            )

    # ---- released versions --------------------------------------------------

    def save_version(self, product_id: str, version: str, config: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                """INSERT OR REPLACE INTO versions (product_id, version, config_json, created_at)
                   VALUES (?, ?, ?, ?)""",
                (product_id, version, json.dumps(config), time.time()),
            )

    def versions(self) -> list[tuple[str, str, dict[str, Any]]]:
        rows = self._db.execute("SELECT product_id, version, config_json FROM versions").fetchall()
        return [(r["product_id"], r["version"], json.loads(r["config_json"])) for r in rows]

    def products(self) -> list[str]:
        return [r["product_id"] for r in self._db.execute("SELECT product_id FROM products")]

    def latest_world(self, product_id: str) -> dict[str, Any]:
        """The newest world block sent with an order for this product."""
        row = self._db.execute(
            """SELECT world_json FROM orders WHERE product_id = ? AND world_json != '{}'
               ORDER BY created_at DESC LIMIT 1""", (product_id,)).fetchone()
        return json.loads(row["world_json"]) if row else {}

    def any_world(self) -> dict[str, Any]:
        row = self._db.execute(
            "SELECT world_json FROM orders WHERE world_json != '{}' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        return json.loads(row["world_json"]) if row else {}

    # ---- tickets ------------------------------------------------------------

    def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["result"] = json.loads(out.pop("result_json") or "null")
        out["decision"] = json.loads(out.pop("decision_json") or "null")
        return out

    def save_ticket(self, ticket_id: str, product_id: str, state: str, policy: str,
                    decision: dict[str, Any] | None, result: dict[str, Any] | None) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO tickets (ticket_id, product_id, state, policy, decision_json,
                   result_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(ticket_id) DO UPDATE SET state = excluded.state,
                   policy = excluded.policy, decision_json = excluded.decision_json,
                   result_json = excluded.result_json, updated_at = excluded.updated_at""",
                (ticket_id, product_id, state, policy, json.dumps(decision), json.dumps(result),
                 time.time()),
            )

    # ---- approvals ----------------------------------------------------------

    def save_approval(self, approval_id: str, ticket_id: str, product_id: str,
                      plan: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                """INSERT OR IGNORE INTO approvals (approval_id, ticket_id, product_id, state,
                   decision, plan_json, updated_at) VALUES (?, ?, ?, 'pending', NULL, ?, ?)""",
                (approval_id, ticket_id, product_id, json.dumps(plan), time.time()),
            )

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM approvals WHERE approval_id = ?",
                               (approval_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["plan"] = json.loads(out.pop("plan_json"))
        return out

    def claim_approval(self, approval_id: str, decision: str) -> bool:
        """Move a pending approval to executing. True for exactly one caller."""
        with self._lock:
            cur = self._db.execute(
                """UPDATE approvals SET state = 'executing', decision = ?, updated_at = ?
                   WHERE approval_id = ? AND state = 'pending'""",
                (decision, time.time(), approval_id))
            return cur.rowcount == 1

    def finish_approval(self, approval_id: str, state: str = "done") -> None:
        with self._lock:
            self._db.execute("UPDATE approvals SET state = ?, updated_at = ? WHERE approval_id = ?",
                             (state, time.time(), approval_id))

    def pending_approvals(self) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT approval_id FROM approvals WHERE state IN ('pending', 'executing')").fetchall()
        return [self.get_approval(r["approval_id"]) for r in rows]

    def record_approval_decision(self, approval_id: str, decision: str,
                                 data: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                """INSERT OR IGNORE INTO approval_decisions (approval_id, decision, data_json,
                   received_at) VALUES (?, ?, ?, ?)""",
                (approval_id, decision, json.dumps(data), time.time()))

    def approval_decision(self, approval_id: str) -> str | None:
        row = self._db.execute("SELECT decision FROM approval_decisions WHERE approval_id = ?",
                               (approval_id,)).fetchone()
        return row["decision"] if row else None

    # ---- inbound webhooks ---------------------------------------------------

    def record_webhook(self, webhook_id: str, type_: str, data: dict[str, Any]) -> bool:
        """Record an inbound webhook. False if this webhook-id was seen before."""
        with self._lock:
            cur = self._db.execute(
                """INSERT OR IGNORE INTO webhook_events (webhook_id, type, data_json, received_at)
                   VALUES (?, ?, ?, ?)""", (webhook_id, type_, json.dumps(data), time.time()))
            return cur.rowcount == 1
