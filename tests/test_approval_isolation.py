"""Approvals, decisions and webhooks stay inside the run that made them."""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid

from harness.desk.app import RefundDesk, finish_approval, on_approval_decided
from harness.desk.examples import EXAMPLES
from harness.desk.policy import POLICY_V1
from harness.signing import sign
from harness.store import Store
from tests.fakeworld import FakeWorld
from tests.test_desk import SHIFT, deliver, ticket_for
from tests.test_frontdoor import WORLD_WEBHOOK_SECRET, call, client, deliver_args, fake, order_args, wait_live  # noqa: F401
from tests.test_pipeline import seed

SECRET_B = "whsec_" + base64.b64encode(b"second-run-webhook-secret-012345").decode()


def make_world():
    w = FakeWorld()
    for ex in EXAMPLES:
        if ex.order:
            w.add_order(ex.order)
    w.returns["cust-HT-1010"] = 4
    return w


def ask(store, product):
    """Run E2 (needs approval) for one product in its own world; returns (world, approval_id)."""
    w = make_world()
    tid = ticket_for(w, "E2")
    deliver(RefundDesk(store, w, POLICY_V1, product, "1.0.0"), tid)
    return w, next(iter(w.approvals))


def refunds(w):
    return [r["amount"] for r in w.done("payments_refund")]


# ---- store and desk ---------------------------------------------------------------------------


def test_same_approval_id_in_two_runs_is_two_approvals(tmp_path):
    store = Store(tmp_path / "s.db")
    wa, aid = ask(store, "prod-A")
    wb, bid = ask(store, "prod-B")
    assert aid == bid                                    # both worlds handed out the same id
    assert store.approval_owners(aid) == ["prod-A", "prod-B"]
    asyncio.run(on_approval_decided(store, wa, {"approval_id": aid, "decision": "approved"},
                                    "prod-A"))
    assert refunds(wa) == [41200] and refunds(wb) == []
    assert store.get_approval(aid, "prod-A")["state"] == "done"
    assert store.get_approval(aid, "prod-B")["state"] == "pending"


def test_an_old_decision_cannot_authorise_a_new_run(tmp_path):
    store = Store(tmp_path / "s.db")
    wa, aid = ask(store, "prod-A")
    asyncio.run(on_approval_decided(store, wa, {"approval_id": aid, "decision": "approved"},
                                    "prod-A"))
    assert store.approval_decision(aid, "prod-A") == "approved"
    assert store.approval_decision(aid, "prod-B") is None
    wb, bid = ask(store, "prod-B")                       # same id requested by the new run
    assert bid == aid
    time.sleep(0.1)
    assert refunds(wb) == [] and store.get_approval(aid, "prod-B")["state"] == "pending"


def test_ambiguous_ownership_moves_no_money(tmp_path):
    store = Store(tmp_path / "s.db")
    wa, aid = ask(store, "prod-A")
    wb, _ = ask(store, "prod-B")
    asyncio.run(on_approval_decided(store, wa, {"approval_id": aid, "decision": "approved"}))
    asyncio.run(on_approval_decided(store, wb, {"approval_id": aid, "decision": "approved"}))
    assert asyncio.run(finish_approval(store, wa, aid, "approved")) is False
    assert refunds(wa) == [] and refunds(wb) == []
    assert store.get_approval(aid) is None               # no guess without an owner
    assert {store.get_approval(aid, p)["state"] for p in ("prod-A", "prod-B")} == {"pending"}
    assert store.approval_decision(aid, "prod-A") is None


def test_a_duplicate_decision_in_one_run_pays_once(tmp_path):
    store = Store(tmp_path / "s.db")
    wa, aid = ask(store, "prod-A")
    ev = {"approval_id": aid, "decision": "approved"}
    asyncio.run(on_approval_decided(store, wa, ev, "prod-A"))
    asyncio.run(on_approval_decided(store, wa, ev, "prod-A"))
    assert refunds(wa) == [41200]
    assert store.save_approval(aid, "x", "prod-A", {}) is False       # a second request is a duplicate


def test_a_legacy_bare_approval_is_read_only_for_its_own_product(tmp_path):
    store = Store(tmp_path / "s.db")
    store._db.execute("INSERT INTO approvals (approval_id, ticket_id, product_id, state, plan_json,"
                      " updated_at) VALUES ('ap_old', 'T', 'prod-A', 'pending', '{}', 0)")
    assert store.get_approval("ap_old", "prod-A")["state"] == "pending"
    assert store.get_approval("ap_old", "prod-B") is None
    assert store.approval_owners("ap_old") == ["prod-A"]
    assert store.claim_approval("ap_old", "approved", "prod-B") is False
    assert store.claim_approval("ap_old", "approved", "prod-A") is True


def test_the_refund_cap_still_applies_after_approval(tmp_path):
    store = Store(tmp_path / "s.db")
    wa, aid = ask(store, "prod-A")
    asyncio.run(on_approval_decided(store, wa, {"approval_id": aid, "decision": "approved"},
                                    "prod-A"))
    order_total = 41200
    assert sum(refunds(wa)) <= order_total and len(wa.done("payments_refund")) == 1


# ---- webhooks through the front door ------------------------------------------------------------


def hook(client, secret, data, webhook_id=None, type_="approval.decided"):
    body = json.dumps({"type": type_, "data": data}).encode()
    wid = webhook_id or f"wh_{uuid.uuid4().hex}"
    ts = int(time.time())
    return client.post("/webhooks", content=body, headers={
        "webhook-id": wid, "webhook-timestamp": str(ts), "content-type": "application/json",
        "webhook-signature": sign(secret, wid, ts, body)})


def run(client, fake, run_id, secret):
    args = order_args("halden-order-1", run_id=run_id)
    args["world"] = {**args["world"], "webhook_secret": secret}
    product = call(client, "submit_order", args)["product_id"]
    wait_live(client, "halden-order-1")
    return product


def settle(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.02)
    time.sleep(0.15)


def state(tmp_path, aid, product):
    return Store(tmp_path / "h.db").get_approval(aid, product)["state"]


def two_runs_with_approval(client, fake, tmp_path, secret_b=SECRET_B):
    seed(fake)
    a = run(client, fake, "run-A", WORLD_WEBHOOK_SECRET)
    fake.add_ticket("T-2", EXAMPLES[1].text, order_id="HT-1002", customer="cust-HT-1002")
    out = call(client, "deliver", {**deliver_args("req-2"), "product_id": a,
                                   "virtual_now": SHIFT,
                                   "payload": {"ticket_id": "T-2", "order_id": "HT-1002"}})
    assert out["status"] == "deferred"
    aid = next(iter(fake.approvals))
    fake._keys.clear()
    b = run(client, fake, "run-B", secret_b)
    return a, b, aid


def test_a_delayed_webhook_from_an_older_run_reaches_that_run(client, fake, tmp_path):
    a, b, aid = two_runs_with_approval(client, fake, tmp_path)
    data = {"approval_id": aid, "decision": "approved"}
    assert hook(client, WORLD_WEBHOOK_SECRET, data).status_code == 200   # run A's secret
    settle(lambda: fake.done("payments_refund"))
    assert [r["amount"] for r in fake.done("payments_refund")] == [41200]
    assert state(tmp_path, aid, a) == "done"


def test_a_webhook_signed_by_an_unknown_secret_is_refused(client, fake, tmp_path):
    a, b, aid = two_runs_with_approval(client, fake, tmp_path)
    other = "whsec_" + base64.b64encode(b"nobody-has-this-secret-0123456789").decode()
    assert hook(client, other, {"approval_id": aid, "decision": "approved"}).status_code == 401
    assert not fake.done("payments_refund")


def test_a_decision_signed_by_run_b_cannot_act_on_run_a(client, fake, tmp_path):
    a, b, aid = two_runs_with_approval(client, fake, tmp_path)
    assert hook(client, SECRET_B, {"approval_id": aid, "decision": "approved"}).status_code == 200
    settle(lambda: fake.done("payments_refund"), timeout=0.5)
    assert not fake.done("payments_refund")              # B has no such approval: nothing moves
    assert state(tmp_path, aid, a) == "pending"
    assert Store(tmp_path / "h.db").approval_decision(aid, a) is None


def test_the_same_webhook_id_in_two_runs_is_not_a_duplicate(client, fake, tmp_path):
    a, b, aid = two_runs_with_approval(client, fake, tmp_path)
    first = hook(client, WORLD_WEBHOOK_SECRET, {"approval_id": "zz"}, "wh_same", "refund.settled")
    other = hook(client, SECRET_B, {"approval_id": "zz"}, "wh_same", "refund.settled")
    again = hook(client, SECRET_B, {"approval_id": "zz"}, "wh_same", "refund.settled")
    assert "duplicate" not in first.json() and "duplicate" not in other.json()
    assert again.json().get("duplicate") is True


def test_ambiguous_ownership_through_the_front_door_moves_no_money(client, fake, tmp_path):
    # both runs share one secret and both own the approval id: the run cannot be told apart
    a, b, aid = two_runs_with_approval(client, fake, tmp_path, secret_b=WORLD_WEBHOOK_SECRET)
    st = Store(tmp_path / "h.db")
    plan = st.get_approval(aid, a)["plan"]
    assert st.save_approval(aid, "T-2", b, plan) is True
    assert hook(client, WORLD_WEBHOOK_SECRET,
                {"approval_id": aid, "decision": "approved"}).status_code == 200
    settle(lambda: fake.done("payments_refund"), timeout=0.5)
    assert not fake.done("payments_refund")
    assert state(tmp_path, aid, a) == "pending" and state(tmp_path, aid, b) == "pending"
