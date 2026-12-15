"""Order -> discovery -> gate -> release -> deliveries -> webhooks -> change order."""

from __future__ import annotations

import pytest
import json
import time
import uuid

from harness.desk.examples import EXAMPLES
from harness.signing import sign
from tests.fakeworld import FakeWorld
from tests.test_frontdoor import (SECRET, WORLD_WEBHOOK_SECRET, call, client, deliver_args, fake, order_args,  # noqa: F401
                                  wait_live)

WEBHOOK_SECRET = WORLD_WEBHOOK_SECRET   # order_args() world.webhook_secret
CHANGE_TEXT = ("Our holiday returns policy starts now. Orders delivered from November 15 to "
               "December 31 get 45 days for a full refund; other orders keep 30. Store credit for "
               "late returns gets a 10% bonus on the credit amount, after the label fee. And finance "
               "wants to see more of the refunds: the approval limit drops to $150.")


def seed(fake: FakeWorld):
    for ex in EXAMPLES:
        if ex.order:
            fake.add_order(ex.order)


def signed_webhook(client, type_, data, *, webhook_id=None, secret=WEBHOOK_SECRET):
    body = json.dumps({"type": type_, "timestamp": "2026-12-14T15:00:00Z", "data": data}).encode()
    wid = webhook_id or f"wh_{uuid.uuid4().hex}"
    ts = int(time.time())
    return client.post("/webhooks", content=body, headers={
        "webhook-id": wid, "webhook-timestamp": str(ts),
        "webhook-signature": sign(secret, wid, ts, body), "content-type": "application/json"})


def start(client, fake):
    seed(fake)
    call(client, "submit_order", order_args())
    return wait_live(client, "ord-1")


def test_new_order_discovers_and_marks_build_complete(client, fake):
    status = start(client, fake)
    assert status["state"] == "live" and status["release"] == "1.0.0"
    assert {q["persona_id"] for q in fake.questions} == {"rosa", "tomas", "ivy", "sam"}
    [release] = fake.releases
    assert release["order_id"] == "ord-1" and release["version"] == "1.0.0"
    assert release["webhook_url"].endswith("/webhooks")
    assert release["endpoints"]["health"].endswith("/healthz")


def test_deliveries_reach_the_refund_desk(client, fake):
    start(client, fake)
    fake.add_ticket("T-1", EXAMPLES[0].text, order_id="HT-1001", customer="cust-HT-1001")
    out = call(client, "deliver", {**deliver_args("req-1"), "virtual_now": "2026-12-14T10:00:00-05:00",
                                   "payload": {"ticket_id": "T-1", "order_id": "HT-1001"}})
    assert out["status"] == "handled" and out["served_by_version"] == "1.0.0"
    assert [r["amount"] for r in fake.done("payments_refund")] == [17200]
    assert "R1" in out["summary"] and "R5" in out["summary"]


def test_signed_approval_webhook_completes_refund_once(client, fake):
    start(client, fake)
    fake.add_ticket("T-2", EXAMPLES[1].text, order_id="HT-1002", customer="cust-HT-1002")
    out = call(client, "deliver", {**deliver_args("req-2"), "virtual_now": "2026-12-14T10:00:00-05:00",
                                   "payload": {"ticket_id": "T-2", "order_id": "HT-1002"}})
    assert out["status"] == "deferred"
    approval_id = next(iter(fake.approvals))
    data = {"approval_id": approval_id, "subject": "T-2", "amount": 41200, "decision": "approved",
            "by": "tomas"}
    assert signed_webhook(client, "approval.decided", data).status_code == 200
    assert signed_webhook(client, "approval.decided", data).status_code == 200   # a second event
    for _ in range(100):
        if fake.done("payments_refund"):
            break
        time.sleep(0.02)
    time.sleep(0.2)
    assert [r["amount"] for r in fake.done("payments_refund")] == [41200]


def test_retried_webhook_id_is_acknowledged_not_repeated(client, fake):
    start(client, fake)
    first = signed_webhook(client, "refund.settled", {"refund_id": "rf_1"}, webhook_id="wh_same")
    again = signed_webhook(client, "refund.settled", {"refund_id": "rf_1"}, webhook_id="wh_same")
    assert first.status_code == 200 and again.json().get("duplicate") is True


def test_webhook_with_wrong_signature_is_refused(client, fake):
    start(client, fake)
    other = "whsec_" + "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo="
    assert signed_webhook(client, "approval.decided", {"approval_id": "x"}, secret=other).status_code == 401


def test_change_order_switches_policy_and_reports_live(client, fake):
    start(client, fake)
    out = call(client, "submit_order", order_args("chg-1", kind="change", product_id="ord-1",
                                                  request_text=CHANGE_TEXT))
    assert out["accepted"]
    status = wait_live(client, "chg-1")
    assert status["release"] == "1.1.0"
    [change] = fake.changes
    assert change["order_id"] == "chg-1" and change["version"] == "1.1.0"

    # A ticket delivered after the switch follows the new policy: E1 now needs approval.
    fake.add_ticket("T-3", EXAMPLES[0].text, order_id="HT-1001", customer="cust-HT-1001")
    after = call(client, "deliver", {**deliver_args("req-3"), "virtual_now": "2026-12-14T11:00:00-05:00",
                                     "payload": {"ticket_id": "T-3", "order_id": "HT-1001"}})
    assert after["served_by_version"] == "1.1.0" and after["status"] == "deferred"
    assert fake.done("teamchat_request_approval")[-1]["amount"] == 17200


def test_ticket_before_change_keeps_old_answer_when_resent(client, fake):
    start(client, fake)
    fake.add_ticket("T-4", EXAMPLES[0].text, order_id="HT-1001", customer="cust-HT-1001")
    args = {**deliver_args("req-4"), "virtual_now": "2026-12-14T10:00:00-05:00",
            "payload": {"ticket_id": "T-4", "order_id": "HT-1001"}}
    before = call(client, "deliver", args)
    call(client, "submit_order", order_args("chg-2", kind="change", product_id="ord-1",
                                            request_text=CHANGE_TEXT))
    wait_live(client, "chg-2")
    assert call(client, "deliver", args) == before
    assert len(fake.done("payments_refund")) == 1


def test_discovery_is_focused_within_budget_and_not_repeated(client, fake):
    start(client, fake)
    qs = [(q["persona_id"], q["question"]) for q in fake.questions]
    assert 12 <= len(qs) <= 40 and len(qs) == len(set(qs))      # budget is 60 per order
    per = {p: sum(1 for x, _ in qs if x == p) for p in ("rosa", "tomas", "ivy", "sam")}
    assert all(n >= 4 for n in per.values())
    text = " ".join(q for _, q in qs).lower()
    for topic in ("approval", "label", "final-sale", "gift", "kit", "idempot", "webhook", "retry"):
        assert topic in text


def test_ask_person_is_never_retried():
    import asyncio
    from harness.world import McpWorld
    w = McpWorld("https://x.invalid/mcp", "tok", base_delay=0)
    calls = []

    async def boom(tool, args):
        calls.append(tool)
        raise OSError("down")
    w._call_once = boom
    with pytest.raises(Exception):
        asyncio.run(w.call("ask_person", {"persona_id": "rosa", "question": "q"}))
    assert calls == ["ask_person"]
    calls.clear()
    with pytest.raises(Exception):
        asyncio.run(w.call("helpdesk_get_ticket", {"ticket_id": "T"}))
    assert len(calls) == w.attempts
