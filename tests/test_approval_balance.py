"""An approved refund or credit is paid only if the order still has the balance (R6)."""

from __future__ import annotations

import asyncio

from harness.desk.app import RefundDesk, finish_approval, on_approval_decided
from harness.desk.policy import POLICY_V1
from harness.store import Store
from tests.test_approval_isolation import make_world, refunds
from tests.test_desk import deliver, ticket_for

PRODUCT = "prod-A"


def asked(tmp_path, *, gift=False):
    store = Store(tmp_path / "s.db")
    w = make_world()
    if gift:
        w.orders["HT-1002"]["gift"] = True
    tid = ticket_for(w, "E2")
    deliver(RefundDesk(store, w, POLICY_V1, PRODUCT, "1.0.0"), tid)
    return store, w, tid, next(iter(w.approvals))


def decide(store, w, aid):
    return asyncio.run(on_approval_decided(store, w, {"approval_id": aid, "decision": "approved"},
                                           PRODUCT))


def test_a_balance_unchanged_pays_once(tmp_path):
    store, w, _, aid = asked(tmp_path)
    decide(store, w, aid)
    assert refunds(w) == [41200]
    assert store.get_approval(aid, PRODUCT)["state"] == "done"


def test_b_balance_reduced_pays_nothing_and_hands_to_a_person(tmp_path):
    store, w, tid, aid = asked(tmp_path)
    w.orders["HT-1002"]["lines"][0]["remaining"] = 30000
    decide(store, w, aid)
    assert refunds(w) == [] and not w.done("payments_credit")
    assert w.ticket_status(tid) == "with_person"
    assert any("balance" in n for n in w.tickets[tid]["notes"])
    assert len(w.approvals) == 1                       # no new approval requested
    ap = store.get_approval(aid, PRODUCT)
    assert ap["state"] == "done" and ap["plan"]["decision"]["money"][0]["amount"] == 41200


def test_c_duplicate_approval_repeats_nothing(tmp_path):
    store, w, tid, aid = asked(tmp_path)
    w.orders["HT-1002"]["lines"][0]["remaining"] = 30000
    decide(store, w, aid)
    notes, effects = list(w.tickets[tid]["notes"]), len(w.effects)
    decide(store, w, aid)
    assert w.tickets[tid]["notes"] == notes and len(w.effects) == effects
    # and the paying case
    (tmp_path / "x").mkdir()
    store2, w2, _, aid2 = asked(tmp_path / "x")
    decide(store2, w2, aid2)
    decide(store2, w2, aid2)
    assert refunds(w2) == [41200]


def test_d_order_service_down_moves_no_money_and_retries(tmp_path):
    store, w, tid, aid = asked(tmp_path)
    w.fail["payments_get_order"] = 1
    decide(store, w, aid)
    assert refunds(w) == [] and w.ticket_status(tid) != "with_person"
    assert store.get_approval(aid, PRODUCT)["state"] == "pending"      # left for the retry
    assert not any("identif" in r.lower() for r in w.tickets[tid].get("replies", []))
    assert asyncio.run(finish_approval(store, w, aid, "approved", PRODUCT)) is True
    assert refunds(w) == [41200]


def test_e_credit_with_reduced_balance_issues_nothing(tmp_path):
    store, w, tid, aid = asked(tmp_path, gift=True)
    assert w.approvals[aid]                                # a credit awaiting approval
    w.orders["HT-1002"]["lines"][0]["remaining"] = 30000
    decide(store, w, aid)
    assert not w.done("payments_credit") and refunds(w) == []
    assert w.ticket_status(tid) == "with_person"
