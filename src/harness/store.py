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
    order_id     TEXT PRIMARY KEY,   -- internal key; equals external_id unless a later run reused it
    external_id  TEXT,               -- the order_id Sim Hours sent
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
        self._migrate()

    def _migrate(self) -> None:
        """Bring a database made by an earlier version up to date, keeping every row."""
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(orders)")}
        if "external_id" not in columns:
            self._db.execute("ALTER TABLE orders ADD COLUMN external_id TEXT")
        self._db.execute("UPDATE orders SET external_id = order_id WHERE external_id IS NULL")

    # ---- orders -------------------------------------------------------------

    def insert_order_if_new(self, order: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert the order unless this run already sent it. Returns (order row, created).

        An order is identified by (run_id, order_id): Sim Hours reuses order ids from run to run.
        A repeat inside one run (or without a run_id) is the same order. The same order_id from
        another run is a new order with its own internal key and, for a new product, its own
        product_id, so its tickets, deliveries and versions stay apart from the earlier run's.
        """
        now = time.time()
        ext, run = order["order_id"], order.get("run_id")
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM orders WHERE external_id = ? ORDER BY created_at", (ext,)).fetchall()
            same = [r for r in rows if run is None or r["run_id"] is None or r["run_id"] == run]
            if same:
                return dict(same[-1]), False
            key = ext
            if rows:
                key = f"{ext}~{str(run)[-8:]}"
                n = 1
                while self._db.execute("SELECT 1 FROM orders WHERE order_id = ?", (key,)).fetchone():
                    n += 1
                    key = f"{ext}~{str(run)[-8:]}-{n}"
            product_id = order.get("product_id") or key
            self._db.execute(
                """INSERT INTO orders (order_id, external_id, run_id, kind, product_id, client_name,
                   request_text, world_json, virtual_now, state, stage, note, release,
                   created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', NULL, NULL, NULL, ?, ?)""",
                (key, ext, run, order["kind"], product_id, order.get("client_name"),
                 order.get("request_text"), json.dumps(order.get("world") or {}),
                 order.get("virtual_now"), now, now),
            )
            row = self._db.execute("SELECT * FROM orders WHERE order_id = ?", (key,)).fetchone()
            return dict(row), True

    def get_order_by_external(self, external_id: str) -> dict[str, Any] | None:
        """The newest order Sim Hours knows by this order_id (runs do not overlap)."""
        row = self._db.execute(
            "SELECT * FROM orders WHERE external_id = ? ORDER BY created_at DESC LIMIT 1",
            (external_id,)).fetchone()
        return dict(row) if row else None

    def product_for_run(self, product_id: str, run_id: str | None) -> str:
        """The product a change order in this run means.

        Sim Hours names the product the order refers to. If that product belongs to another run
        and this run has built its own, the change is for this run's product.
        """
        if not run_id:
            return product_id
        mine = self._db.execute(
            "SELECT product_id FROM orders WHERE run_id = ? AND kind = 'new_product' "
            "ORDER BY created_at DESC", (run_id,)).fetchall()
        if not mine or any(r["product_id"] == product_id for r in mine):
            return product_id
        owner = self._db.execute(
            "SELECT run_id FROM orders WHERE product_id = ? AND kind = 'new_product'",
            (product_id,)).fetchone()
        if owner is None or owner["run_id"] in (None, run_id):
            return product_id
        return mine[0]["product_id"]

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

    def get_delivery(self, request_id: str, product_id: str | None = None) -> dict[str, Any] | None:
        """The first answer to this request on this product.

        Rows are keyed "<product_id>|<request_id>". A row from before runs were separated has the
        bare request_id; it still answers, but only for the product it was made for.
        """
        if product_id is None:
            row = self._db.execute("SELECT result_json FROM deliveries WHERE request_id = ?",
                                   (request_id,)).fetchone()
        else:
            row = self._db.execute(
                """SELECT result_json FROM deliveries WHERE request_id = ?
                   OR (request_id = ? AND product_id = ?)""",
                (f"{product_id}|{request_id}", request_id, product_id)).fetchone()
        return json.loads(row["result_json"]) if row else None

    def save_delivery(self, request_id: str, product_id: str, kind: str, virtual_now: str,
                      result: dict[str, Any]) -> dict[str, Any]:
        """Save the first result for a request on a product. If one exists, return that instead."""
        with self._lock:
            first = self.get_delivery(request_id, product_id)
            if first is not None:
                return first
            self._db.execute(
                """INSERT INTO deliveries (request_id, product_id, kind, virtual_now,
                   served_by_version, result_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (f"{product_id}|{request_id}", product_id, kind, virtual_now,
                 result.get("served_by_version"), json.dumps(result), time.time()),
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

    def get_ticket(self, ticket_id: str, product_id: str | None = None) -> dict[str, Any] | None:
        """This product's record of a ticket. Rows are keyed "<product_id>|<ticket_id>"; an older
        row with the bare ticket_id answers only for the product it was made for."""
        if product_id is None:
            row = self._db.execute("SELECT * FROM tickets WHERE ticket_id = ?",
                                   (ticket_id,)).fetchone()
        else:
            scoped = f"{product_id}|{ticket_id}"
            row = self._db.execute(
                """SELECT * FROM tickets WHERE ticket_id = ? OR (ticket_id = ? AND product_id = ?)
                   ORDER BY ticket_id = ? DESC LIMIT 1""",
                (scoped, ticket_id, product_id, scoped)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["ticket_id"] = ticket_id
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
                (f"{product_id}|{ticket_id}", product_id, state, policy, json.dumps(decision),
                 json.dumps(result), time.time()),
            )

    # ---- approvals ----------------------------------------------------------

    # Approvals and their decisions are keyed "product_id|approval_id", so two runs that are
    # handed the same approval id never share a row. A legacy row (bare id) is read only for the
    # product it was stored for.

    def _approval_key(self, approval_id: str, product_id: str | None) -> str | None:
        """The stored key of this product's approval, or None. Never guesses a product."""
        if not product_id:
            return None
        scoped = f"{product_id}|{approval_id}"
        for key in (scoped, approval_id):
            row = self._db.execute("SELECT product_id FROM approvals WHERE approval_id = ?",
                                   (key,)).fetchone()
            if row is not None and (key == scoped or row["product_id"] == product_id):
                return key
        return None

    def approval_owners(self, approval_id: str) -> list[str]:
        """Products that own an approval with this id (usually zero or one)."""
        rows = self._db.execute(
            "SELECT approval_id, product_id FROM approvals WHERE approval_id = ? "
            "OR approval_id LIKE ?", (approval_id, "%|" + approval_id)).fetchall()
        owners = {r["product_id"] or "" for r in rows
                  if r["approval_id"].split("|", 1)[-1] == approval_id}
        return sorted(owners)

    def save_approval(self, approval_id: str, ticket_id: str, product_id: str,
                      plan: dict[str, Any]) -> bool:
        """True if stored now, False if this product already had it (a duplicate)."""
        with self._lock:
            if self._approval_key(approval_id, product_id):
                return False
            self._db.execute(
                """INSERT INTO approvals (approval_id, ticket_id, product_id, state,
                   decision, plan_json, updated_at) VALUES (?, ?, ?, 'pending', NULL, ?, ?)""",
                (f"{product_id}|{approval_id}", ticket_id, product_id, json.dumps(plan),
                 time.time()),
            )
            return True

    def get_approval(self, approval_id: str, product_id: str | None = None
                     ) -> dict[str, Any] | None:
        """The approval of this product. Without a product only a sole owner is returned."""
        if product_id is None:
            owners = self.approval_owners(approval_id)
            if len(owners) != 1:
                return None
            product_id = owners[0]
        key = self._approval_key(approval_id, product_id)
        if key is None:
            return None
        row = self._db.execute("SELECT * FROM approvals WHERE approval_id = ?", (key,)).fetchone()
        out = dict(row)
        out["plan"] = json.loads(out.pop("plan_json"))
        out["approval_id"] = approval_id
        return out

    def claim_approval(self, approval_id: str, decision: str, product_id: str | None) -> bool:
        """Move a pending approval to executing. True for exactly one caller."""
        with self._lock:
            key = self._approval_key(approval_id, product_id)
            if key is None:
                return False
            cur = self._db.execute(
                """UPDATE approvals SET state = 'executing', decision = ?, updated_at = ?
                   WHERE approval_id = ? AND state = 'pending'""",
                (decision, time.time(), key))
            return cur.rowcount == 1

    def finish_approval(self, approval_id: str, state: str = "done",
                        product_id: str | None = None) -> None:
        with self._lock:
            key = self._approval_key(approval_id, product_id)
            if key is not None:
                self._db.execute(
                    "UPDATE approvals SET state = ?, updated_at = ? WHERE approval_id = ?",
                    (state, time.time(), key))

    def pending_approvals(self) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT approval_id, product_id FROM approvals "
            "WHERE state IN ('pending', 'executing')").fetchall()
        out = []
        for r in rows:
            if r["product_id"]:
                out.append(self.get_approval(r["approval_id"].split("|", 1)[-1], r["product_id"]))
        return [a for a in out if a]

    def record_approval_decision(self, approval_id: str, decision: str, data: dict[str, Any],
                                 product_id: str | None = None) -> bool:
        """Store a decision for one product's approval. Refused without a product."""
        if not product_id:
            return False
        with self._lock:
            self._db.execute(
                """INSERT OR IGNORE INTO approval_decisions (approval_id, decision, data_json,
                   received_at) VALUES (?, ?, ?, ?)""",
                (f"{product_id}|{approval_id}", decision, json.dumps(data), time.time()))
        return True

    def approval_decision(self, approval_id: str, product_id: str | None = None) -> str | None:
        if not product_id:
            return None
        row = self._db.execute("SELECT decision FROM approval_decisions WHERE approval_id = ?",
                               (f"{product_id}|{approval_id}",)).fetchone()
        return row["decision"] if row else None

    # ---- run secrets ----------------------------------------------------------

    def world_secrets(self) -> list[tuple[str, list[str]]]:
        """Each distinct webhook secret with the products whose orders carried it (newest first)."""
        rows = self._db.execute(
            "SELECT product_id, world_json FROM orders WHERE world_json != '{}' "
            "ORDER BY created_at DESC").fetchall()
        found: dict[str, list[str]] = {}
        for r in rows:
            try:
                secret = json.loads(r["world_json"]).get("webhook_secret")
            except ValueError:
                continue
            if secret and r["product_id"]:
                owners = found.setdefault(secret, [])
                if r["product_id"] not in owners:
                    owners.append(r["product_id"])
        return list(found.items())

    # ---- inbound webhooks ---------------------------------------------------

    def record_webhook(self, webhook_id: str, type_: str, data: dict[str, Any],
                       scope: str = "") -> bool:
        """Record an inbound webhook for one verified run. False if that run saw it before."""
        with self._lock:
            cur = self._db.execute(
                """INSERT OR IGNORE INTO webhook_events (webhook_id, type, data_json, received_at)
                   VALUES (?, ?, ?, ?)""",
                (f"{scope}|{webhook_id}" if scope else webhook_id, type_, json.dumps(data),
                 time.time()))
            return cur.rowcount == 1
