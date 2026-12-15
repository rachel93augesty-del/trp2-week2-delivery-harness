"""Regression for the first real run, where nearly every ticket got an R9 'send your order number'.

The raw responses of that run were not recorded, so these tests do not claim to reproduce the
world's exact format. They pin the parser against every plausible envelope, including a scalar
field named like the record ("order": "HO-101"), which the old parser took as the record.
"""

from __future__ import annotations

import json

import pytest

from harness.desk.model import parse_order, parse_ticket, shape, unwrap

from tests.fakeworld import FakeWorld
from tests.test_desk import EX, deliver, desk, now_for, store, world, ticket_for  # noqa: F401

ORDER = {"order_id": "HO-101", "customer": "c1", "email": "a@b.co", "delivered_on": "2026-12-01",
         "gift": False, "dispute_open": False,
         "lines": [{"line_id": "L1", "sku": "S", "name": "Boots", "paid": 17200, "list_price": 17200,
                    "final_sale": False, "refunded": 0, "credited": 0, "remaining": 17200}]}
TICKET = {"ticket_id": "TK-101", "customer": "c1", "order_id": "HO-101", "channel": "email",
          "text": "Please return my boots HO-101", "status": "open", "reply_count": 0,
          "merged_into": None}

ENVELOPES = {
    "bare": lambda d, k: d,
    "keyed": lambda d, k: {k: d},
    "result": lambda d, k: {"result": d},
    "data_keyed": lambda d, k: {"data": {k: d}},
    "json_string": lambda d, k: {"result": json.dumps(d)},
    "list_of_one": lambda d, k: [d],
    "scalar_sibling": lambda d, k: {**d, k: d["order_id"] if k == "order" else d["ticket_id"]},
}


@pytest.mark.parametrize("name", ENVELOPES)
def test_order_parses_in_every_envelope(name):
    order = parse_order(ENVELOPES[name](ORDER, "order"))
    assert order.order_id == "HO-101" and order.customer == "c1" and order.email == "a@b.co"
    assert len(order.lines) == 1 and order.lines[0].remaining == 17200


@pytest.mark.parametrize("name", ENVELOPES)
def test_ticket_parses_in_every_envelope(name):
    t = parse_ticket(ENVELOPES[name](TICKET, "ticket"), "TK-101")
    assert t.order_id == "HO-101" and "boots" in t.text and t.customer == "c1"
    assert t.merged_into == ""


def test_object_ids_and_scalar_order_field():
    t = parse_ticket({**TICKET, "order_id": None, "order": {"order_id": "HO-9"},
                      "customer": {"id": "c7"}}, "TK-1")
    assert t.order_id == "HO-9" and t.customer == "c7"
    assert unwrap("not json") == {}


def test_shape_hides_values():
    s = shape({"order": {"email": "secret@x.co", "lines": [{"paid": 5}]}})
    assert "secret" not in json.dumps(s) and s["order"]["email"] == "str"


class Wrapped(FakeWorld):
    """The fake world, answering get_ticket / get_order inside an envelope."""

    def __init__(self, wrap):
        super().__init__()
        self.wrap = wrap

    async def call(self, tool, args=None):
        res = await super().call(tool, args)
        if tool == "payments_get_order":
            return self.wrap(res, "order")
        if tool == "helpdesk_get_ticket":
            return self.wrap(res, "ticket")
        return res


@pytest.mark.parametrize("name", ["keyed", "result", "data_keyed", "json_string", "scalar_sibling"])
def test_identified_order_proceeds_to_policy_in_every_envelope(name, store):
    w = Wrapped(ENVELOPES[name])
    for ex in EX.values():
        if ex.order:
            w.add_order(ex.order)
    tid = ticket_for(w, "E1")
    out = deliver(desk(store, w), tid, order_id=EX["E1"].order["order_id"])
    assert "R9" not in out["summary"]
    assert w.done("payments_refund"), out


def test_order_number_in_text_alone_is_enough(world, store):
    ex = EX["E1"]
    world.add_ticket("T-txt", f"{ex.text} Order {ex.order['order_id']}.", customer=ex.order["customer"])
    out = deliver(desk(store, world), "T-txt", now=now_for("E1"))
    assert "R9" not in out["summary"]


def test_matching_email_alone_is_enough(world, store):
    ex = EX["E1"]
    email = ex.order["email"]
    world.add_ticket("T-mail", f"{ex.text} My email is {email}.", email=email)
    out = deliver(desk(store, world), "T-mail", now=now_for("E1"))
    assert "R9" not in out["summary"]


def test_missing_and_invalid_identification_still_R9_no_money(world, store):
    world.add_ticket("T-none", "I want to return my boots please.")
    world.add_ticket("T-bad", "Return order HO-NOPE please.")
    for tid in ("T-none", "T-bad"):
        out = deliver(desk(store, world), tid)
        assert "R9" in out["summary"] and "waiting_on_customer" in out["summary"]
    assert not world.effects_of_money() if hasattr(world, "effects_of_money") else not (
        world.done("payments_refund") or world.done("payments_credit"))


def test_unreadable_order_hands_off_instead_of_asking_again(store):
    class Odd(FakeWorld):
        async def call(self, tool, args=None):
            if tool == "payments_get_order":
                return {"weird": {"shape": 1}}
            return await super().call(tool, args)

    w = Odd()
    w.add_ticket("T-odd", "Return order HO-101 please.", order_id="HO-101")
    out = deliver(desk(store, w), "T-odd")
    assert "R9" not in out["summary"] and "with_person" in out["summary"]
    assert not (w.done("payments_refund") or w.done("payments_credit"))
