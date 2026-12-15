"""Separate Sim Hours runs reuse order ids, ticket ids and request ids without sharing state."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest
from starlette.testclient import TestClient

from harness.config import Settings
from harness.desk.examples import EXAMPLES, order
from harness.frontdoor import create_app
from harness.store import Store
from tests.fakeworld import FakeWorld
from tests.test_frontdoor import SECRET, call, client, deliver_args, fake, order_args, wait_live  # noqa: F401
from tests.test_pipeline import CHANGE_TEXT, seed

NOW = "2026-12-14T10:00:00-05:00"
E1 = EXAMPLES[0].text


def submit(client, order_id="halden-order-1", run="run-A", kind="new_product", **extra):
    return call(client, "submit_order", order_args(order_id, kind=kind, run_id=run, **extra))


def deliver(client, product, request_id, ticket, order_id):
    return call(client, "deliver", {"product_id": product, "request_id": request_id,
                                    "kind": "ticket.created", "virtual_now": NOW,
                                    "payload": {"ticket_id": ticket, "order_id": order_id}})


def new_world(fake):
    """A fresh run gets a fresh world: its own orders and tickets, and its own idempotency keys."""
    fake._keys.clear()


def two_runs(client, fake):
    seed(fake)
    a = submit(client, run="run-A")
    wait_live(client, "halden-order-1")
    new_world(fake)
    seed(fake)
    b = submit(client, run="run-B")
    wait_live(client, "halden-order-1")
    return a["product_id"], b["product_id"]


# ---- orders ---------------------------------------------------------------------------------


def test_same_order_same_run_is_one_order_and_one_build(client, fake):
    seed(fake)
    first = submit(client)
    wait_live(client, "halden-order-1")
    again = submit(client)
    assert again == first and len(fake.releases) == 1
    assert len(client.app_state.store._db.execute("SELECT 1 FROM orders").fetchall()) == 1


def test_a_repeat_without_run_id_is_the_same_order(client, fake):
    seed(fake)
    first = submit(client)
    wait_live(client, "halden-order-1")
    bare = call(client, "submit_order", {**order_args("halden-order-1"), "run_id": None})
    assert bare["product_id"] == first["product_id"] and len(fake.releases) == 1


def test_same_order_id_in_a_new_run_is_a_second_independent_order(client, fake):
    a, b = two_runs(client, fake)
    assert a == "halden-order-1" and b != a and b.startswith("halden-order-1~")
    assert len(fake.releases) == 2
    # Sim Hours is told its own order_id in both builds, not our internal key
    assert [r["order_id"] for r in fake.releases] == ["halden-order-1", "halden-order-1"]
    store = client.app_state.store
    assert store.live_version(a) == "1.0.0" and store.live_version(b) == "1.0.0"
    assert store.latest_world(a) and store.latest_world(b)


def test_order_status_resolves_the_newest_run(client, fake):
    seed(fake)
    submit(client, run="run-A")
    wait_live(client, "halden-order-1")
    store = client.app_state.store
    submit(client, run="run-B")
    assert store.get_order_by_external("halden-order-1")["run_id"] == "run-B"
    assert wait_live(client, "halden-order-1")["state"] == "live"
    assert call(client, "order_status", {"order_id": "nope"})["state"] == "failed"


# ---- tickets and deliveries ----------------------------------------------------------------------


def test_same_ticket_id_in_two_runs_is_processed_separately(client, fake):
    a, b = two_runs(client, fake)
    fake.add_ticket("TK-101", E1, order_id="HT-1001", customer="cust-HT-1001")
    first = deliver(client, a, "req-1", "TK-101", "HT-1001")
    new_world(fake)
    fake.add_order(order("HT-2001", "2026-12-01", [{"line_id": "L1", "sku": "J", "name": "Rain Jacket",
                                                    "paid": 9000}]))
    fake.add_ticket("TK-101", "Order HT-2001. The rain jacket is unused, tags on. Refund please.",
                    order_id="HT-2001", customer="cust-HT-2001")
    second = deliver(client, b, "req-2", "TK-101", "HT-2001")
    assert first["status"] == second["status"] == "handled"
    assert second["served_by_version"] == "1.0.0"
    assert [(r["order_id"], r["amount"]) for r in fake.done("payments_refund")] == [
        ("HT-1001", 17200), ("HT-2001", 8200)]          # run B was decided on its own order


def test_same_request_id_in_two_runs_is_processed_separately(client, fake):
    a, b = two_runs(client, fake)
    fake.add_ticket("TK-1", E1, order_id="HT-1001", customer="cust-HT-1001")
    first = deliver(client, a, "req-same", "TK-1", "HT-1001")
    new_world(fake)
    fake.add_order(order("HT-3001", "2026-12-01", [{"line_id": "L1", "sku": "J", "name": "Rain Jacket",
                                                    "paid": 5000}]))
    fake.add_ticket("TK-1", "Order HT-3001. The rain jacket is unused, tags on. Refund please.",
                    order_id="HT-3001", customer="cust-HT-3001")
    second = deliver(client, b, "req-same", "TK-1", "HT-3001")
    assert second != first and "17200" not in json.dumps(second)
    assert [r["amount"] for r in fake.done("payments_refund")] == [17200, 4200]


def test_duplicates_within_one_run_repeat_no_side_effects(client, fake):
    seed(fake)
    p = submit(client)["product_id"]
    wait_live(client, "halden-order-1")
    fake.add_ticket("TK-1", E1, order_id="HT-1001", customer="cust-HT-1001")
    first = deliver(client, p, "req-1", "TK-1", "HT-1001")
    effects = len(fake.effects)
    assert deliver(client, p, "req-1", "TK-1", "HT-1001") == first          # same request
    deliver(client, p, "req-1b", "TK-1", "HT-1001")                         # same ticket, new request
    assert len(fake.effects) == effects
    assert [r["amount"] for r in fake.done("payments_refund")] == [17200]


# ---- change orders ---------------------------------------------------------------------------------


def test_a_change_order_updates_only_its_own_runs_product(client, fake):
    a, b = two_runs(client, fake)
    store = client.app_state.store
    # Sim Hours names run A's product id, but this change comes from run B, which built b.
    call(client, "submit_order", order_args("halden-change-1", kind="change", product_id=a,
                                            run_id="run-B", request_text=CHANGE_TEXT))
    assert wait_live(client, "halden-change-1")["release"] == "1.1.0"
    assert store.live_version(b) == "1.1.0" and store.live_version(a) == "1.0.0"
    assert fake.changes[-1]["order_id"] == "halden-change-1" and fake.changes[-1]["version"] == "1.1.0"
    versions = {(p, v) for p, v, _ in store.versions()}
    assert (a, "1.1.0") not in versions and (b, "1.1.0") in versions


def test_the_same_change_order_id_in_two_runs_is_two_changes(client, fake):
    a, b = two_runs(client, fake)
    store = client.app_state.store
    call(client, "submit_order", order_args("halden-change-1", kind="change", product_id=a,
                                            run_id="run-A", request_text=CHANGE_TEXT))
    wait_live(client, "halden-change-1")
    call(client, "submit_order", order_args("halden-change-1", kind="change", product_id=b,
                                            run_id="run-B", request_text=CHANGE_TEXT))
    time.sleep(0.3)
    assert store.live_version(a) == "1.1.0" and store.live_version(b) == "1.1.0"
    assert len(fake.changes) == 2


def test_after_a_change_in_run_b_run_a_still_follows_its_own_policy(client, fake):
    a, b = two_runs(client, fake)
    call(client, "submit_order", order_args("halden-change-1", kind="change", product_id=b,
                                            run_id="run-B", request_text=CHANGE_TEXT))
    wait_live(client, "halden-change-1")
    fake.add_ticket("TK-1", E1, order_id="HT-1001", customer="cust-HT-1001")
    out = deliver(client, a, "req-1", "TK-1", "HT-1001")
    assert out["served_by_version"] == "1.0.0" and out["status"] == "handled"   # $172, no approval


# ---- restart and history ---------------------------------------------------------------------------


def test_isolation_survives_a_restart(tmp_path):
    path = tmp_path / "h.db"
    cfg = Settings(frontdoor_signing_secret=SECRET, db_path=str(path), approval_poll_s=3600,
                   public_base_url="https://frontdoor.example", delivery_retry_pause_s=0.05,
                   _env_file=None)
    w = FakeWorld()

    def boot():
        return TestClient(create_app(cfg, Store(path), world_factory=lambda u, t: w),
                          base_url="https://frontdoor.example")

    with boot() as c:
        seed(w)
        a = submit(c, run="run-A")["product_id"]
        wait_live(c, "halden-order-1")
        w._keys.clear()
        b = submit(c, run="run-B")["product_id"]
        wait_live(c, "halden-order-1")
        w.add_ticket("TK-1", E1, order_id="HT-1001", customer="cust-HT-1001")
        first = deliver(c, a, "req-1", "TK-1", "HT-1001")
    with boot() as c:                               # new process, same database
        assert submit(c, run="run-A")["product_id"] == a      # still a duplicate within its run
        assert submit(c, run="run-B")["product_id"] == b
        assert len(w.releases) == 2
        assert deliver(c, a, "req-1", "TK-1", "HT-1001") == first
        w._keys.clear()
        other = deliver(c, b, "req-1", "TK-1", "HT-1001")      # same ids, other run: not replayed
        assert other["request_id"] == "req-1" and other["served_by_version"] == "1.0.0"
        rows = Store(path)._db.execute(
            "SELECT product_id FROM deliveries WHERE request_id LIKE '%|req-1'").fetchall()
        assert sorted(r[0] for r in rows) == sorted([a, b])      # one answer per run, not shared
        assert Store(path).live_version(a) == "1.0.0" and Store(path).live_version(b) == "1.0.0"


OLD_SCHEMA = """
CREATE TABLE orders (order_id TEXT PRIMARY KEY, run_id TEXT, kind TEXT NOT NULL,
  product_id TEXT NOT NULL, client_name TEXT, request_text TEXT, world_json TEXT, virtual_now TEXT,
  state TEXT NOT NULL, stage TEXT, note TEXT, release TEXT, created_at REAL NOT NULL,
  updated_at REAL NOT NULL);
CREATE TABLE products (product_id TEXT PRIMARY KEY, live_version TEXT, updated_at REAL NOT NULL);
CREATE TABLE deliveries (request_id TEXT PRIMARY KEY, product_id TEXT, kind TEXT, virtual_now TEXT,
  served_by_version TEXT, result_json TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE versions (product_id TEXT NOT NULL, version TEXT NOT NULL, config_json TEXT NOT NULL,
  created_at REAL NOT NULL, PRIMARY KEY (product_id, version));
CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY, product_id TEXT, state TEXT NOT NULL, policy TEXT,
  decision_json TEXT, result_json TEXT, updated_at REAL NOT NULL);
"""


@pytest.fixture
def legacy_db(tmp_path):
    """A database as the first run left it: no external_id column, bare request and ticket ids."""
    path = tmp_path / "legacy.db"
    db = sqlite3.connect(path)
    db.executescript(OLD_SCHEMA)
    now = time.time()
    db.execute("INSERT INTO orders VALUES ('halden-order-1','run-1','new_product','halden-order-1',"
               "'Halden','Build',?,?,'live','live',NULL,'1.0.0',?,?)",
               (json.dumps({"mcp_url": "u", "app_token": "t"}), "2026-12-13", now, now))
    db.execute("INSERT INTO orders VALUES ('halden-change-1','run-1','change','halden-order-1',"
               "'Halden','Change','{}',NULL,'live','live',NULL,'1.1.0',?,?)", (now + 1, now + 1))
    db.execute("INSERT INTO products VALUES ('halden-order-1','1.1.0',?)", (now,))
    db.execute("INSERT INTO deliveries VALUES ('req-9','halden-order-1','ticket.created',NULL,'1.0.0',"
               "?,?)", (json.dumps({"request_id": "req-9", "status": "handled"}), now))
    db.execute("INSERT INTO tickets VALUES ('TK-101','halden-order-1','done','v1',NULL,?,?)",
               (json.dumps({"status": "handled", "summary": "run one"}), now))
    db.execute("INSERT INTO versions VALUES ('halden-order-1','1.0.0','{}',?)", (now,))
    db.commit()
    db.close()
    return path


def test_historical_records_stay_readable_after_migration(legacy_db):
    store = Store(legacy_db)
    Store(legacy_db)                                         # migrating twice changes nothing
    assert store.get_order("halden-order-1")["external_id"] == "halden-order-1"
    assert store.get_order_by_external("halden-change-1")["kind"] == "change"
    assert store.live_version("halden-order-1") == "1.1.0"
    assert store.get_delivery("req-9", "halden-order-1")["status"] == "handled"
    assert store.get_ticket("TK-101", "halden-order-1")["result"]["summary"] == "run one"
    assert store.latest_world("halden-order-1")["app_token"] == "t"
    db = sqlite3.connect(legacy_db)
    assert [r[0] for r in db.execute("SELECT count(*) FROM orders")] == [2]


def test_a_new_run_does_not_see_the_old_runs_cached_answers(legacy_db):
    store = Store(legacy_db)
    row, created = store.insert_order_if_new({"order_id": "halden-order-1", "run_id": "run-2",
                                              "kind": "new_product", "product_id": None})
    assert created and row["product_id"] != "halden-order-1" and row["run_id"] == "run-2"
    p = row["product_id"]
    assert store.get_delivery("req-9", p) is None            # run 1's request answer is not run 2's
    assert store.get_ticket("TK-101", p) is None
    assert store.get_delivery("req-9", "halden-order-1") is not None   # and run 1 keeps its own
    store.save_ticket("TK-101", p, "done", "v1", None, {"summary": "run two"})
    assert store.get_ticket("TK-101", p)["result"]["summary"] == "run two"
    assert store.get_ticket("TK-101", "halden-order-1")["result"]["summary"] == "run one"
    # the first run's order is a duplicate only for its own run
    again, created = store.insert_order_if_new({"order_id": "halden-order-1", "run_id": "run-1",
                                                "kind": "new_product", "product_id": None})
    assert not created and again["run_id"] == "run-1"


def test_a_change_in_the_old_run_still_targets_the_old_product(legacy_db):
    store = Store(legacy_db)
    store.insert_order_if_new({"order_id": "halden-order-1", "run_id": "run-2",
                               "kind": "new_product", "product_id": None})
    assert store.product_for_run("halden-order-1", "run-1") == "halden-order-1"
    assert store.product_for_run("halden-order-1", "run-2").startswith("halden-order-1~")
    assert store.product_for_run("halden-order-1", None) == "halden-order-1"
