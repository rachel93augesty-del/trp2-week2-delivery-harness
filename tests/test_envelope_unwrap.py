"""The real Sim Hours answer {ok, data:{status, replayed, response, tool}, error, grade}."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from harness.desk.app import RefundDesk, poll_approvals
from harness.desk.model import parse_order, parse_ticket
from harness.desk.policy import POLICY_V1
from harness.store import Store
from harness.world import WorldError, parse_result
from tests.test_approval_isolation import make_world, refunds
from tests.test_desk import deliver, ticket_for


def envelope(tool, response, **over):
    env = {"ok": True, "data": {"status": "ok", "replayed": False, "response": response, "tool": tool},
           "error": None, "grade": None}
    env.update(over)
    return env


def result(env, *, as_text=False):
    import json
    if as_text:
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(env))], is_error=False)
    return SimpleNamespace(content=[], is_error=False, structured_content=env)


class EnvelopeWorld:
    """A fake world that answers the way Sim Hours really does."""

    def __init__(self, fake):
        self.fake = fake

    async def call(self, tool, args=None):
        res = await self.fake.call(tool, args)
        return parse_result(tool, result(envelope(tool, res)))


ORDER = {"order_id": "HT-1", "customer": "c1", "email": "a@b.c", "delivered_on": "2026-11-28",
         "lines": [{"line_id": "L1", "name": "Tent", "paid": 42000, "remaining": 42000}]}


# ---- the world boundary -----------------------------------------------------------------------


def test_order_envelope_is_unwrapped_and_parsed():
    out = parse_result("payments_get_order", result(envelope("payments_get_order", ORDER)))
    assert out == ORDER and parse_order(out).lines[0].remaining == 42000


def test_ticket_envelope_as_text_content():
    t = {"ticket_id": "T-1", "customer": "c1", "text": "refund my tent", "status": "open"}
    out = parse_result("helpdesk_get_ticket", result(envelope("helpdesk_get_ticket", t), as_text=True))
    assert parse_ticket(out, "T-1").text == "refund my tent"


def test_returns_find_and_approval_answers_are_unwrapped():
    for tool, resp in (("helpdesk_customer_returns", {"count": 4, "returns": []}),
                       ("payments_find_orders", {"order_ids": ["HT-1"]}),
                       ("teamchat_request_approval", {"approval_id": "ap_1", "status": "pending"}),
                       ("teamchat_get_approval", {"approval_id": "ap_1", "status": "approved"})):
        assert parse_result(tool, result(envelope(tool, resp))) == resp


def test_parser_fallback_peels_response_key():
    assert parse_order({"data": {"response": ORDER}}).lines[0].line_id == "L1"
    assert parse_order(envelope("payments_get_order", ORDER)).lines[0].line_id == "L1"


@pytest.mark.parametrize("env", [
    envelope("payments_refund", None, ok=False, error={"code": "exceeds_remaining", "message": "too much"}),
    envelope("payments_refund", {"fine": 1}, error={"code": "exceeds_remaining", "message": "x"}),
    envelope("payments_refund", None, ok=False, error="exceeds_remaining: too much"),
])
def test_failed_envelopes_raise_world_error(env):
    with pytest.raises(WorldError) as exc:
        parse_result("payments_refund", result(env))
    assert exc.value.code == "exceeds_remaining" and not exc.value.retryable


def test_failed_envelope_with_temporary_code_is_retryable():
    env = envelope("payments_get_order", None, ok=False, error={"code": "unavailable", "message": "503"})
    with pytest.raises(WorldError) as exc:
        parse_result("payments_get_order", result(env))
    assert exc.value.retryable


@pytest.mark.parametrize("plain", [
    ORDER, {"result": ORDER}, {"data": ORDER}, {"ok": True}, {"approval_id": "ap_1"},
    {"ok": True, "message": "posted"},
])
def test_existing_formats_are_unchanged(plain):
    assert parse_result("t", result(plain)) == plain
    import json
    assert parse_result("t", SimpleNamespace(content=[SimpleNamespace(text=json.dumps(plain))],
                                             is_error=False)) == plain
    assert parse_order(plain).lines == parse_order(ORDER).lines or "lines" not in plain


# ---- the desk through the real envelope -------------------------------------------------------


def test_desk_works_through_the_envelope_end_to_end(tmp_path):
    store, fake = Store(tmp_path / "s.db"), make_world()
    w = EnvelopeWorld(fake)
    tid = ticket_for(fake, "E2")
    out = deliver(RefundDesk(store, w, POLICY_V1, "prod-A", "1.0.0"), tid)
    assert out["status"] == "deferred"                      # read order, asked for approval
    assert not any("order number" in r.lower() for r in fake.tickets[tid].get("replies", []))
    aid = next(iter(fake.approvals))
    fake.approvals[aid]["status"] = "approved"
    asyncio.run(poll_approvals(store, lambda pid: w))       # teamchat_get_approval via envelope
    assert refunds(fake) == [41200]


def test_returns_history_is_read_through_the_envelope(tmp_path):
    store, fake = Store(tmp_path / "s.db"), make_world()
    tid = ticket_for(fake, "E2")
    fake.returns["cust-HT-1002"] = 5
    deliver(RefundDesk(store, EnvelopeWorld(fake), POLICY_V1, "prod-A", "1.0.0"), tid)
    assert refunds(fake) == [] and fake.ticket_status(tid) == "with_person"      # R11 hand-off
