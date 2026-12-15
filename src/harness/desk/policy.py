"""Halden Trail returns policy as code: version 1 (R1-R12) and the holiday change.

Everything here is deterministic: dates, windows and amounts in integer cents,
rounded half up. A model never decides an amount.

Rules (version 1). The delivery day is day 0. Prices include tax.
  R1  Unused, original condition, within 30 days: full refund to the original payment method.
  R2  Unused, day 31-60: store credit or exchange, not a refund. After day 60 no return unless R3.
  R3  Defective in normal use: covered 1 year, worn or not. Replacement first; if out of
      stock or declined, refund the item in full.
  R4  Final sale: no return unless defective.
  R5  Halden Trail's error (wrong item, damaged on arrival, defective): free label and the
      original shipping fee refunded. Otherwise shipping not refunded and an $8 label fee is
      deducted once per return.
  R6  A refund or credit never exceeds what was paid for the items, less anything already refunded.
  R7  Returned without parts it was sold with: 15% off that item.
  R8  Gift recipients get store credit only.
  R9  A return needs an order number or an email matching the order; otherwise ask, nothing else.
  R10 Any single refund or credit above $250 waits for approval in #refund-approvals ($250 does not).
  R11 Hand to a person: injury or safety incident, legal threat, open payment dispute,
      more than 3 returns by the customer in the last 90 days.
  R12 A returned kit part is refunded at kit price x part list price / sum of the kit's list prices.

Holiday change: orders delivered Nov 15 - Dec 31 get 45 days for a full refund; late-return
store credit gets a 10% bonus after the label fee; the approval limit drops to $150.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from harness.desk.model import Line, Order
from harness.desk.reader import Facts

APPROVAL_CHANNEL = "#refund-approvals"
SIGNATURE = "Halden Trail Support"


@dataclass(frozen=True)
class Policy:
    name: str = "v1"
    refund_window_days: int = 30
    late_window_days: int = 60
    defect_days: int = 365
    label_fee: int = 800
    missing_parts_pct: int = 15
    approval_threshold: int = 25000
    returns_limit: int = 3
    returns_lookback_days: int = 90
    # Holiday change
    holiday_window_days: int | None = None
    holiday_from: tuple[int, int] | None = None   # (month, day), inclusive
    holiday_to: tuple[int, int] | None = None     # (month, day), inclusive
    late_credit_bonus_pct: int = 0

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Policy:
        data = dict(data)
        for key in ("holiday_from", "holiday_to"):
            if data.get(key) is not None:
                data[key] = tuple(data[key])
        return cls(**data)

    def refund_window(self, delivered_on: date) -> int:
        if self.holiday_window_days and self.holiday_from and self.holiday_to:
            start = date(delivered_on.year, *self.holiday_from)
            end = date(delivered_on.year, *self.holiday_to)
            if start <= delivered_on <= end:
                return self.holiday_window_days
        return self.refund_window_days


POLICY_V1 = Policy()
HOLIDAY = replace(POLICY_V1, name="v2-holiday", holiday_window_days=45, holiday_from=(11, 15),
                  holiday_to=(12, 31), late_credit_bonus_pct=10, approval_threshold=15000)

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def policy_from_change(text: str, base: Policy) -> Policy:
    """Read a change order's text into a new policy. Unmentioned rules stay as they are.

    Recognises a refund window for a delivery date range, a store-credit bonus and a new
    approval limit; anything it cannot read keeps the base value.
    """
    t = (text or "").lower()
    p = base
    window = re.search(r"(\d{2,3})\s*days?\s*(?:for|to get|of)?\s*(?:a )?(?:full )?refund", t)
    rng = re.search(r"delivered (?:from|between)\s+([a-z]+)\w*\.?\s+(\d{1,2})\w*\s+(?:to|and|through|-|–)\s+"
                    r"([a-z]+)\w*\.?\s+(\d{1,2})", t)
    if window:
        p = replace(p, holiday_window_days=int(window.group(1)))
        if rng and rng.group(1)[:3] in MONTHS and rng.group(3)[:3] in MONTHS:
            p = replace(p, holiday_from=(MONTHS[rng.group(1)[:3]], int(rng.group(2))),
                        holiday_to=(MONTHS[rng.group(3)[:3]], int(rng.group(4))))
        elif not p.holiday_from:
            p = replace(p, refund_window_days=int(window.group(1)))
    bonus = re.search(r"(\d{1,2})\s*%\s*bonus", t)
    if bonus:
        p = replace(p, late_credit_bonus_pct=int(bonus.group(1)))
    limit = re.search(r"approval (?:limit|threshold)[^$\d]{0,40}\$\s?(\d[\d,]*)", t)
    if limit:
        p = replace(p, approval_threshold=int(limit.group(1).replace(",", "")) * 100)
    if p != base:
        p = replace(p, name=f"{base.name}+change")
    return p


# ---- money ---------------------------------------------------------------------


def _round(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def prorate(amount: int, part: int, whole: int) -> int:
    return _round(Decimal(amount) * Decimal(part) / Decimal(whole)) if whole else amount


def less_pct(amount: int, pct: int) -> int:
    return _round(Decimal(amount) * Decimal(100 - pct) / Decimal(100))


def plus_pct(amount: int, pct: int) -> int:
    return _round(Decimal(amount) * Decimal(100 + pct) / Decimal(100))


def dollars(c: int) -> str:
    return f"${c / 100:,.2f}"


# ---- decisions -----------------------------------------------------------------


@dataclass
class Money:
    line_id: str
    amount: int
    kind: str  # refund | credit


@dataclass
class Decision:
    outcome: str  # refund | credit | offer | replacement | decline | ask | hand_off | none
    rules: list[str] = field(default_factory=list)
    money: list[Money] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)          # line ids needing a return label
    label_free: bool = False
    replacements: list[str] = field(default_factory=list)    # line ids to replace
    offer_credit: int = 0                                    # an offer, not yet issued
    status: str = "solved"                                   # solved | waiting_on_customer | with_person
    reason: str = ""                                         # one line, for notes and approvals
    day: int | None = None
    policy: str = ""

    @property
    def total(self) -> int:
        return sum(m.amount for m in self.money)

    def needs_approval(self, policy: Policy) -> bool:
        return any(m.amount > policy.approval_threshold for m in self.money) or \
            self.total > policy.approval_threshold

    def cite(self, *rules: str) -> None:
        for r in rules:
            if r not in self.rules:
                self.rules.append(r)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Decision:
        data = dict(data)
        data["money"] = [Money(**m) for m in data.get("money", [])]
        return cls(**data)


def hand_off(reason: str, policy: Policy) -> Decision:
    return Decision("hand_off", ["R11"], status="with_person", reason=reason, policy=policy.name)


def decide(
    *,
    policy: Policy,
    facts: Facts,
    order: Order,
    lines: list[Line],
    kit_parts: dict[str, list[str]],
    returns_90d: int,
    today: date,
    replacement_unavailable: bool = False,
) -> Decision:
    """The policy decision for one return request on a known order."""
    # R11 first: these go to a person whatever else is true.
    if facts.safety:
        return hand_off("injury or safety incident reported", policy)
    if facts.legal:
        return hand_off("legal threat", policy)
    if order.dispute_open or facts.dispute_mentioned:
        return hand_off("open payment dispute", policy)
    if returns_90d > policy.returns_limit:
        return hand_off(f"{returns_90d} returns in the last {policy.returns_lookback_days} days", policy)

    if not lines:
        return Decision("ask", ["R9"], status="waiting_on_customer", policy=policy.name,
                        reason="cannot tell which item is being returned")
    if order.delivered_on is None:
        return Decision("hand_off", ["R1"], status="with_person", policy=policy.name,
                        reason="order has no delivery date; cannot apply the return window")

    day = (today - order.delivered_on).days
    d = Decision("none", policy=policy.name, day=day)
    gift = order.gift or facts.gift_mentioned
    kind = "credit" if gift else "refund"

    # ---- Halden Trail's error: wrong item, damaged on arrival, defective (R3, R5) ----
    if facts.company_error:
        if facts.defective or facts.damaged_on_arrival:
            d.cite("R3")
        d.cite("R5")
        if day > policy.defect_days:
            d.outcome, d.status = "decline", "solved"
            d.reason = f"day {day}: past the 1-year defect cover"
            return d
        if any(line.final_sale for line in lines):
            d.cite("R4")  # final sale does not block a defect claim
        d.labels = [line.line_id for line in lines]
        d.label_free = True
        if not facts.declines_replacement and not replacement_unavailable:
            d.outcome = "replacement"
            d.replacements = [line.line_id for line in lines]
            d.reason = "replacement first, free return label"
            return d
        # Refund the items in full plus the original shipping fee (R3, R5), capped (R6).
        for line in lines:
            if line.remaining > 0:
                d.money.append(Money(line.line_id, line.remaining, kind))
        ship = order.shipping_line
        if ship and ship.remaining > 0:
            d.money.append(Money(ship.line_id, ship.remaining, kind))
        if gift:
            d.cite("R8")
        d.cite("R6")
        d.outcome = kind
        d.reason = ("replacement declined" if facts.declines_replacement else "replacement out of stock") \
            + f": {kind} in full with shipping"
        return _approval(d, policy)

    # ---- an ordinary return ----
    final = [line for line in lines if line.final_sale]
    if final and len(final) == len(lines):
        d.cite("R4")
        d.outcome, d.status, d.reason = "decline", "solved", "final-sale item, not defective"
        return d
    lines = [line for line in lines if not line.final_sale]
    if final:
        d.cite("R4")

    if facts.used:
        d.cite("R1", "R2")
        d.outcome, d.status, d.reason = "decline", "solved", "item used; only unused items can be returned"
        return d

    window = policy.refund_window(order.delivered_on)
    if day <= window:
        stage = "window"
        d.cite("R1")
    elif day <= policy.late_window_days:
        stage = "late"
        d.cite("R2")
    else:
        d.cite("R2")
        d.outcome, d.status, d.reason = "decline", "solved", f"day {day}: past the 60-day return limit"
        return d

    # Amount per line: kit part share (R12), missing parts (R7), capped (R6).
    amounts: list[tuple[Line, int]] = []
    for line in lines:
        amount = line.paid
        parts = kit_parts.get(line.line_id) or []
        if parts and line.kit_parts:
            whole = sum(p.list_price for p in line.kit_parts)
            part = sum(p.list_price for p in line.kit_parts if p.name in parts)
            amount = prorate(line.paid, part, whole)
            d.cite("R12")
        if facts.missing_parts:
            amount = less_pct(amount, policy.missing_parts_pct)
            d.cite("R7")
        if amount > line.remaining:
            amount = line.remaining
            d.cite("R6")
        amounts.append((line, max(0, amount)))

    # $8 label fee once per return, taken from the largest line (R5).
    d.cite("R5")
    if amounts:
        i = max(range(len(amounts)), key=lambda k: amounts[k][1])
        line, amount = amounts[i]
        amounts[i] = (line, max(0, amount - policy.label_fee))
    d.labels = [line.line_id for line, _ in amounts]
    d.label_free = False

    if all(a == 0 for _, a in amounts):
        d.cite("R6")
        d.labels = []
        d.outcome, d.status, d.reason = "decline", "solved", "nothing left to refund on these items"
        return d

    if stage == "window" and not gift:
        d.money = [Money(line.line_id, a, "refund") for line, a in amounts if a > 0]
        d.outcome, d.reason = "refund", f"day {day}, within the {window}-day window"
        return _approval(d, policy)

    if stage == "late" and policy.late_credit_bonus_pct:
        amounts = [(line, plus_pct(a, policy.late_credit_bonus_pct)) for line, a in amounts]
    if gift:
        d.cite("R8")
    credit = [Money(line.line_id, a, "credit") for line, a in amounts if a > 0]

    if gift or facts.wants == "credit":
        d.money = credit
        d.outcome = "credit"
        d.reason = (f"day {day}, " + ("gift recipient: store credit only" if gift else "store credit as asked"))
        return _approval(d, policy)

    # Late return, customer has not chosen: offer credit or an exchange and wait.
    d.outcome, d.status = "offer", "waiting_on_customer"
    d.offer_credit = sum(m.amount for m in credit)
    d.labels = []
    d.reason = f"day {day}, after the {window}-day refund window: credit or exchange offered"
    return d


def _approval(d: Decision, policy: Policy) -> Decision:
    if d.needs_approval(policy):
        d.cite("R10")
    return d


# ---- customer replies ----------------------------------------------------------

RULE_TEXT = {
    "R1": "unused items returned within the refund window get a full refund",
    "R2": "unused items returned on day 31 to 60 get store credit or an exchange",
    "R3": "items defective in normal use are covered for one year",
    "R4": "final-sale items cannot be returned unless defective",
    "R5": "return shipping terms",
    "R6": "a refund never exceeds what was paid, less earlier refunds",
    "R7": "items returned without their parts have 15% deducted",
    "R8": "gift recipients receive store credit",
    "R9": "we need an order number or the order's email",
    "R10": "refunds above our approval limit are approved by our finance team",
    "R11": "some requests are handled by our team directly",
    "R12": "kit parts are refunded in proportion to their list prices",
}


def clauses(rules: list[str]) -> str:
    rs = sorted(set(rules), key=lambda r: int(r[1:]))
    return ", ".join(rs)


def reply_text(d: Decision, policy: Policy, *, approved: bool = False) -> str:
    c = clauses(d.rules)
    money = d.total
    lines: list[str] = ["Hello,", ""]
    if d.outcome == "refund":
        lines.append(f"We have refunded {dollars(money)} to your original payment method.")
        if not d.label_free:
            lines.append(f"This is the price paid less the {dollars(policy.label_fee)} return label fee.")
        else:
            lines.append("Your return label is free and the original shipping fee is included.")
    elif d.outcome == "credit":
        lines.append(f"We have issued {dollars(money)} in store credit to your account.")
        if "R8" in d.rules:
            lines.append("As the item was a gift, we refund it as store credit.")
        if not d.label_free:
            lines.append(f"The {dollars(policy.label_fee)} return label fee has been deducted.")
    elif d.outcome == "replacement":
        lines.append("We are sorry about the problem with your item. We are sending you a replacement, "
                     "and your return label is free.")
        lines.append("If you would rather not have a replacement, reply and we will refund the item "
                     "in full, including shipping.")
    elif d.outcome == "offer":
        lines.append(f"Your return is outside the refund window (day {d.day} since delivery), "
                     "so we cannot refund it to your card.")
        lines.append(f"We can offer {dollars(d.offer_credit)} in store credit, or an exchange. "
                     "Please reply with your choice.")
    elif d.outcome == "decline":
        lines.append("We are sorry, but we cannot accept this return.")
        lines.append(f"Reason: {d.reason}.")
    elif d.outcome == "ask":
        if d.reason == "no order identification":
            lines.append("To help with your return, please send your order number or the email "
                         "address used for the order.")
        else:
            lines.append("To help with your return, please tell us which item you are returning "
                         "and its order number.")
    elif d.outcome == "hand_off":
        lines.append("Thank you for letting us know. A member of our team will look at this "
                     "personally and get back to you.")
    if approved:
        lines.append("This refund was approved by our finance team.")
    lines.append("")
    lines.append(f"Policy: {c}.")
    lines.append("")
    lines.append(SIGNATURE)
    return "\n".join(lines)


def note_text(d: Decision, policy: Policy, extra: str = "") -> str:
    parts = [f"[refund-desk {policy.name}] {d.outcome}: {d.reason}.",
             f"Rules: {clauses(d.rules)}."]
    if d.day is not None:
        parts.append(f"Day {d.day} since delivery.")
    if d.money:
        parts.append("Amounts: " + ", ".join(f"{m.kind} {dollars(m.amount)} on {m.line_id}"
                                             for m in d.money) + ".")
    if d.offer_credit:
        parts.append(f"Offered store credit {dollars(d.offer_credit)} or exchange.")
    if extra:
        parts.append(extra)
    return " ".join(parts)
