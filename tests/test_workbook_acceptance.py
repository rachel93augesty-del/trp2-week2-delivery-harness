"""Acceptance tests keyed to docs/Halden_Trail_Verification_Guide_Updated.xlsx (H1-H17, C1-C13).

Each test names its workbook row. Expected values come from the workbook, not from the code.
Tests marked CONTRADICTION probe places where the workbook and the brief or the code disagree.
"""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest

from harness.desk.app import RefundDesk, on_approval_decided
from harness.desk.examples import order
from harness.desk.policy import HOLIDAY, POLICY_V1
from harness.store import Store
from tests.fakeworld import FakeWorld


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "acc.db")


TODAY = date(2026, 12, 14)


def ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


def run(store, text, ord_, *, policy=POLICY_V1, returns=0, ticket_order="HT-9", email="",
        request_id="req-1", world=None, now="2026-12-14T10:00:00-05:00"):
    w = world or FakeWorld()
    if ord_:
        w.add_order(ord_)
        w.returns[ord_["customer"]] = returns
    w.add_ticket("T-1", text, order_id=ticket_order if ord_ else "",
                 customer=ord_["customer"] if ord_ else "cust-x", email=email)
    d = RefundDesk(store, w, policy, "prod-1", "1.0.0")
    out = asyncio.run(d({"kind": "ticket.created", "request_id": request_id, "virtual_now": now,
                         "payload": {"ticket_id": "T-1", "order_id": ticket_order if ord_ else ""}}))
    return w, out, d


def item(paid, **kw):
    return [dict({"line_id": "L1", "sku": "S1", "name": "Rain Jacket", "paid": paid}, **kw)]


def amounts(w, tool="payments_refund"):
    return [a["amount"] for a in w.done(tool)]


TXT = "Order HT-9. The rain jacket is unused, tags on. I want my money back."


# ---- Test_Scenarios H1-H17 ------------------------------------------------------------


def test_h1_day30_refund_92(store):
    w, _, _ = run(store, TXT, order("HT-9", ago(30), item(10000)))
    assert amounts(w) == [9200]
    assert len(w.done("payments_label", free=False)) == 1
    assert w.ticket_status("T-1") == "solved"


def test_h2_day31_offers_92_credit_no_cash(store):
    w, _, _ = run(store, TXT, order("HT-9", ago(31), item(10000)))
    assert not w.done("payments_refund") and not w.done("payments_credit")
    assert w.ticket_status("T-1") == "waiting_on_customer"
    assert "$92.00" in w.tickets["T-1"]["replies"][0]


def test_h3_final_sale_changed_mind_declined_r4(store):
    w, _, _ = run(store, TXT, order("HT-9", ago(5), item(10000, final_sale=True)))
    assert not (w.done("payments_refund") or w.done("payments_credit"))
    assert w.ticket_status("T-1") == "solved"
    assert "R4" in w.tickets["T-1"]["replies"][0]


def test_h4_defective_final_sale_replacement_first(store):
    t = "Order HT-9. The jacket zipper is defective, it broke when I wore it normally."
    w, _, _ = run(store, t, order("HT-9", ago(100), item(10000, final_sale=True)))
    assert w.done("payments_replacement", line_id="L1")
    assert not w.done("payments_refund")


def test_h6_h14_same_ticket_twice_one_refund(store):
    w, _, d = run(store, TXT, order("HT-9", ago(10), item(17200 + 800)))
    again = asyncio.run(d({"kind": "ticket.created", "request_id": "req-OTHER",
                           "virtual_now": "2026-12-14T10:00:00-05:00",
                           "payload": {"ticket_id": "T-1", "order_id": "HT-9"}}))
    assert amounts(w) == [17200]
    assert again["status"] == "handled"


def test_h7_injury_escalates_no_money(store):
    t = "Order HT-9. The stove flared up and burned my hand. I need a refund."
    w, _, _ = run(store, t, order("HT-9", ago(10), item(10000)))
    assert not w.done("payments_refund") and not w.done("payments_credit")
    assert w.ticket_status("T-1") == "with_person"
    assert w.tickets["T-1"]["notes"]


def test_h8_h16_holiday_172_needs_approval(store):
    w, out, _ = run(store, TXT, order("HT-9", ago(10), item(18000)), policy=HOLIDAY)
    assert out["status"] == "deferred"
    assert not w.done("payments_refund")
    [a] = w.done("teamchat_request_approval")
    assert a["amount"] == 17200 and a["channel"] == "#refund-approvals"
    aid = next(iter(w.approvals))
    ev = {"approval_id": aid, "decision": "approved"}
    asyncio.run(on_approval_decided(store, w, ev))
    asyncio.run(on_approval_decided(store, w, ev))          # H10 duplicate webhook
    assert amounts(w) == [17200]


def test_h9_c4_holiday_late_credit_offer_16720(store):
    w, out, _ = run(store, TXT, order("HT-9", ago(40), item(16000)), policy=HOLIDAY)
    # base $152 after the label fee, +10% bonus
    assert "$167.20" in w.tickets["T-1"]["replies"][0]
    assert w.ticket_status("T-1") == "waiting_on_customer"
    assert not w.done("payments_credit")


def test_h9_credit_chosen_up_front_needs_approval_16720(store):
    w, out, _ = run(store, TXT + " I would like store credit.", order("HT-9", ago(40), item(16000)),
                    policy=HOLIDAY)
    assert out["status"] == "deferred" and not w.done("payments_credit")
    aid = next(iter(w.approvals))
    asyncio.run(on_approval_decided(store, w, {"approval_id": aid, "decision": "approved"}))
    assert amounts(w, "payments_credit") == [16720]


def test_h11_valid_order_id_proceeds_not_r9(store):
    w, _, _ = run(store, TXT, order("HT-9", ago(10), item(10000)))
    assert "order number or the email" not in w.tickets["T-1"]["replies"][0]


def test_h12_matching_email_without_order_number(store):
    o = order("HT-9", ago(10), item(10000))
    t = f"Hi, my jacket is unused, I want a refund. My email is {o['email']}"
    w, _, _ = run(store, t, o, ticket_order="")
    assert amounts(w) == [9200]


def test_h15_rejected_412_no_refund_ticket_updated(store):
    w, out, _ = run(store, TXT, order("HT-9", ago(10), item(42000)))
    assert out["status"] == "deferred"
    aid = next(iter(w.approvals))
    asyncio.run(on_approval_decided(store, w, {"approval_id": aid, "decision": "rejected"}))
    assert not w.done("payments_refund")
    assert w.ticket_status("T-1") == "with_person"
    assert any("rejected" in n for n in w.tickets["T-1"]["notes"])


def test_h17_prior_50_refund_cap_gives_122(store):
    o = order("HT-9", ago(10), item(18000, refunded=5000))
    w, _, _ = run(store, TXT, o)
    assert amounts(w) == [12200]


# ---- Test_Scenarios C1-C13 ------------------------------------------------------------


def test_c5_delivered_nov14_day40_is_late_credit(store):
    now = "2026-12-24T10:00:00-05:00"      # day 40 after Nov 14
    w, _, _ = run(store, TXT, order("HT-9", "2026-11-14", item(10000)), policy=HOLIDAY, now=now)
    assert not w.done("payments_refund")
    assert w.ticket_status("T-1") == "waiting_on_customer"


def test_c6_delivered_nov15_day40_is_refund(store):
    now = "2026-12-25T10:00:00-05:00"      # day 40 after Nov 15
    w, _, _ = run(store, TXT, order("HT-9", "2026-11-15", item(10000)), policy=HOLIDAY, now=now)
    assert amounts(w) == [9200]


@pytest.mark.parametrize("days,refund", [(45, True), (46, False)])
def test_c9_c10_holiday_cohort_day45_46(store, days, refund):
    deliv = date(2026, 11, 20)
    now = (deliv + timedelta(days=days)).isoformat() + "T10:00:00-05:00"
    w, _, _ = run(store, TXT, order("HT-9", deliv.isoformat(), item(10000)), policy=HOLIDAY, now=now)
    assert bool(w.done("payments_refund")) is refund
    if not refund:
        assert w.ticket_status("T-1") == "waiting_on_customer"


@pytest.mark.parametrize("paid,approval", [(15800, False), (15801, True)])
def test_c11_c12_threshold_150_boundary(store, paid, approval):
    w, out, _ = run(store, TXT, order("HT-9", ago(10), item(paid)), policy=HOLIDAY)
    assert (out["status"] == "deferred") is approval
    assert bool(w.done("teamchat_request_approval")) is approval
    assert bool(w.done("payments_refund")) is (not approval)


@pytest.mark.parametrize("paid,approval", [(25800, False), (25801, True)])
def test_v1_threshold_250_boundary(store, paid, approval):
    w, out, _ = run(store, TXT, order("HT-9", ago(10), item(paid)))
    assert (out["status"] == "deferred") is approval


# ---- Rule-Interpretation: boundaries and contradictions --------------------------------


@pytest.mark.parametrize("n,escalates", [(3, False), (4, True)])
def test_r11_more_than_three_returns(store, n, escalates):
    w, _, _ = run(store, TXT, order("HT-9", ago(10), item(10000)), returns=n)
    assert (w.ticket_status("T-1") == "with_person") is escalates
    assert bool(w.done("payments_refund")) is (not escalates)


def test_r11_open_dispute_escalates_before_money(store):
    w, _, _ = run(store, TXT, order("HT-9", ago(10), item(10000), dispute=True))
    assert w.ticket_status("T-1") == "with_person" and not w.done("payments_refund")


def test_r9_no_identification_asks_and_does_nothing_else(store):
    w, _, _ = run(store, "I want to return my jacket.", None)
    assert w.ticket_status("T-1") == "waiting_on_customer"
    assert not (w.done("payments_refund") or w.done("payments_credit") or w.done("payments_label"))


def test_r8_gift_recipient_gets_credit_only(store):
    w, _, _ = run(store, TXT, order("HT-9", ago(10), item(10000), gift=True))
    assert not w.done("payments_refund")
    assert amounts(w, "payments_credit") == [9200]


def test_contradiction_r8_buyer_mentioning_gift_is_not_a_recipient(store):
    """Workbook R8 asks whether the *requester is the gift recipient*. A buyer who says
    'I bought this as a gift' on a non-gift order must still get a refund."""
    t = TXT + " I bought it as a gift for my brother but it does not fit."
    w, _, _ = run(store, t, order("HT-9", ago(10), item(10000), gift=False))
    assert amounts(w) == [9200] and not w.done("payments_credit")


def test_r7_missing_parts_15pct_then_label(store):
    t = "Order HT-9. The jacket is unused but I lost the stuff sack, it came without the stuff sack."
    w, _, _ = run(store, t, order("HT-9", ago(10), item(10000)))
    assert amounts(w) == [10000 * 85 // 100 - 800]


def test_r5_company_error_defect_refund_includes_shipping(store):
    t = "Order HT-9. The jacket arrived cracked. I don't want a replacement, refund please."
    w, _, _ = run(store, t, order("HT-9", ago(10), item(10000), shipping=695))
    assert w.done("payments_label", free=True)
    assert sorted(amounts(w)) == [695, 10000]


def test_unsupported_assumption_wrong_item_gets_replacement_not_refund(store):
    """CHARACTERISATION, not endorsement: the workbook says a company error gets a free
    label and shipping refunded but never says a wrong item is replaced first. The engine
    applies R3's replacement-first rule to every company error. Needs a human decision."""
    t = "Order HT-9. You sent the wrong item, I ordered a different jacket."
    w, _, _ = run(store, t, order("HT-9", ago(10), item(10000), shipping=695))
    assert w.done("payments_label", free=True) and w.done("payments_replacement")
    assert not w.done("payments_refund")


def test_contradiction_r9_vs_r11_safety_without_identification(store):
    """R9 says 'take no other action' when unidentified; R11 says escalate before money.
    The implementation escalates (note + with_person); no money either way."""
    t = "The stove burned my hand badly."
    w, _, _ = run(store, t, None)
    assert w.ticket_status("T-1") == "with_person"
    assert not w.done("payments_refund")
