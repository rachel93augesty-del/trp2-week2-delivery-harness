"""The brief's ten worked examples (E1-E10), as data.

Used twice: by the release gate (a version goes live only if its policy gets these
right) and by the tests. Expected results for the holiday policy follow the brief:
an E1-like ticket needs approval for $172, an E3-like ticket earns a $167.20 offer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from harness.desk.model import parse_order
from harness.desk.policy import Decision, Policy, decide
from harness.desk.reader import mentioned_lines, read, returned_kit_parts

TICKET_DAY = date(2026, 12, 14)


def order(oid: str, delivered: str, lines: list[dict[str, Any]], *, gift: bool = False,
          dispute: bool = False, shipping: int = 0) -> dict[str, Any]:
    full = [dict({"refunded": 0, "credited": 0, "final_sale": False}, **line) for line in lines]
    for line in full:
        line.setdefault("list_price", line["paid"])
        line.setdefault("remaining", line["paid"] - line["refunded"] - line["credited"])
    if shipping:
        full.append({"line_id": "SHIP", "sku": "SHIP", "name": "Shipping", "paid": shipping,
                     "list_price": shipping, "final_sale": False, "refunded": 0, "credited": 0,
                     "remaining": shipping})
    return {"order_id": oid, "customer": f"cust-{oid}", "email": f"{oid.lower()}@example.com",
            "delivered_on": delivered, "gift": gift, "dispute_open": dispute, "lines": full}


@dataclass
class Example:
    id: str
    text: str
    order: dict[str, Any] | None
    returns_90d: int = 0
    today: date = TICKET_DAY
    expect: dict[str, Any] = field(default_factory=dict)          # under policy v1
    expect_holiday: dict[str, Any] = field(default_factory=dict)  # under the holiday change
    expect_if_declined: dict[str, Any] = field(default_factory=dict)


EXAMPLES: list[Example] = [
    Example("E1", "Order HT-1001. The rain jacket is too big. Tags are still on. I want my money back.",
            order("HT-1001", "2026-12-01", [{"line_id": "L1", "sku": "RJ-1", "name": "Rain Jacket",
                                             "paid": 18000}]),
            expect={"outcome": "refund", "total": 17200, "approval": False, "status": "solved",
                    "rules": {"R1", "R5"}},
            expect_holiday={"outcome": "refund", "total": 17200, "approval": True}),
    Example("E2", "Hi, order HT-1002. I never used the two-person tent, please refund it.",
            order("HT-1002", "2026-11-28", [{"line_id": "L1", "sku": "TENT-2", "name": "Two-Person Tent",
                                             "paid": 42000}]),
            expect={"outcome": "refund", "total": 41200, "approval": True,
                    "rules": {"R1", "R5", "R10"}}),
    Example("E3", "Order HT-1003: the hiking boots are unworn and I'd like a refund please.",
            order("HT-1003", "2026-10-20", [{"line_id": "L1", "sku": "BOOT-1", "name": "Hiking Boots",
                                             "paid": 16000}]),
            expect={"outcome": "offer", "offer": 15200, "status": "waiting_on_customer",
                    "rules": {"R2", "R5"}},
            expect_holiday={"outcome": "offer", "offer": 16720}),
    Example("E4", "Order HT-1004. The headlamp arrived cracked.",
            order("HT-1004", "2026-12-10", [{"line_id": "L1", "sku": "HL-1", "name": "Headlamp",
                                             "paid": 4500}], shipping=695),
            today=date(2026, 12, 11),
            expect={"outcome": "replacement", "label_free": True, "rules": {"R3", "R5"}},
            expect_if_declined={"outcome": "refund", "total": 5195}),
    Example("E5", "Order HT-1005. I changed my mind about the clearance gloves, unused.",
            order("HT-1005", "2026-12-09", [{"line_id": "L1", "sku": "GLV-1", "name": "Clearance Gloves",
                                             "paid": 2000, "final_sale": True}]),
            expect={"outcome": "decline", "rules": {"R4"}}),
    Example("E6", "I want to return the stove I bought last month. My email is nobody@example.net.",
            None, expect={"outcome": "ask", "rules": {"R9"}, "status": "waiting_on_customer"}),
    Example("E7", "Order HT-1007. I received this fleece as a gift. It's unused, can I get cash back?",
            order("HT-1007", "2026-12-04", [{"line_id": "L1", "sku": "FL-1", "name": "Fleece",
                                             "paid": 9000}], gift=True),
            expect={"outcome": "credit", "total": 8200, "rules": {"R8", "R5"}}),
    Example("E8", "Order HT-1008. The camp stove leaked fuel and flared up, I burned my hand.",
            order("HT-1008", "2026-11-24", [{"line_id": "L1", "sku": "STV-1", "name": "Camp Stove",
                                             "paid": 11000}]),
            expect={"outcome": "hand_off", "status": "with_person", "rules": {"R11"}}),
    Example("E9", "Order HT-1009. I'm returning only the pan from the cook kit, unused. Keeping the pot.",
            order("HT-1009", "2026-12-02", [{"line_id": "L1", "sku": "CK-1", "name": "Cook Kit",
                                             "paid": 12000, "list_price": 14000,
                                             "kit_parts": [{"name": "Pot", "list_price": 8000},
                                                           {"name": "Pan", "list_price": 6000}]}]),
            expect={"outcome": "refund", "total": 4343, "rules": {"R12", "R1", "R5"}}),
    Example("E10", "Order HT-1010. Returning the water bottle, unused.",
            order("HT-1010", "2026-12-06", [{"line_id": "L1", "sku": "WB-1", "name": "Water Bottle",
                                             "paid": 3500}]),
            returns_90d=4, expect={"outcome": "hand_off", "rules": {"R11"}}),
]


def run(example: Example, policy: Policy, *, declined: bool = False) -> Decision:
    text = example.text + (" I don't want a replacement." if declined else "")
    facts = read(text)
    if example.order is None:
        return Decision("ask", ["R9"], status="waiting_on_customer", reason="no order identification")
    o = parse_order(example.order)
    lines = mentioned_lines(text, o) or (o.item_lines if len(o.item_lines) == 1 else [])
    parts = {line.line_id: returned_kit_parts(text, line) for line in lines}
    d = decide(policy=policy, facts=facts, order=o, lines=lines, kit_parts=parts,
               returns_90d=example.returns_90d, today=example.today)
    if d.money and d.needs_approval(policy):
        d.cite("R10")
    return d


def mismatches(d: Decision, expect: dict[str, Any], policy: Policy) -> list[str]:
    got = {"outcome": d.outcome, "total": d.total, "offer": d.offer_credit, "status": d.status,
           "approval": bool(d.money) and d.needs_approval(policy), "label_free": d.label_free}
    out = [f"{k}: expected {v!r}, got {got[k]!r}" for k, v in expect.items()
           if k != "rules" and got.get(k) != v]
    if "rules" in expect and not set(expect["rules"]) <= set(d.rules):
        out.append(f"rules: expected {sorted(expect['rules'])} within {d.rules}")
    return out


def gate(policy: Policy, *, holiday: bool = False) -> list[str]:
    """Every example's failures under this policy (empty list = pass)."""
    failures = []
    for ex in EXAMPLES:
        expect = dict(ex.expect)
        if holiday:
            expect.update(ex.expect_holiday)
            if ex.expect_holiday and "rules" in expect and expect.get("approval"):
                expect["rules"] = set(expect["rules"]) | {"R10"}
        for problem in mismatches(run(ex, policy), expect, policy):
            failures.append(f"{ex.id} {problem}")
        if ex.expect_if_declined:
            for problem in mismatches(run(ex, policy, declined=True), ex.expect_if_declined, policy):
                failures.append(f"{ex.id} (replacement declined) {problem}")
    return failures
