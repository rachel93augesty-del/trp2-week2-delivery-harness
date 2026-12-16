"""Orders and tickets as the desk sees them, read tolerantly from the world's answers.

Field names follow the service descriptions (payments_get_order: customer, email,
delivered_on, gift, dispute_open, lines with line_id, sku, name, paid, list_price,
final_sale, kit parts, refunded, credited, remaining; amounts in cents). Where the
exact key is not documented, several likely spellings are accepted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

SHIP = "SHIP"


def pick(d: dict[str, Any] | None, *keys: str, default: Any = None) -> Any:
    if not isinstance(d, dict):
        return default
    for key in keys:
        if key in d and d[key] is not None:
            return d[key]
    return default


_ENVELOPE_KEYS = ("result", "data", "response", "structuredContent", "structured_content", "content")


def unwrap(data: Any, *record_keys: str) -> dict[str, Any]:
    """Peel response envelopes off a tool answer and return the record itself.

    An envelope is a dict key whose value is itself a dict (or a JSON string holding one):
    {"order": {...}}, {"result": {...}}, {"data": {"order": {...}}}. A scalar under the same
    name ("order": "HO-101") is a field of the record, never the record, so it is left alone.
    """
    import json
    for _ in range(4):
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                return {}
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        if not isinstance(data, dict):
            return {}
        inner = None
        for key in (*record_keys, *_ENVELOPE_KEYS):
            v = data.get(key)
            if isinstance(v, dict) or (isinstance(v, str) and v.strip().startswith("{")):
                inner = v
                break
        if inner is None:
            return data
        data = inner
    return data if isinstance(data, dict) else {}


def shape(data: Any, depth: int = 2) -> Any:
    """Keys and value types only, no values: safe to log when a response is not understood."""
    if isinstance(data, dict) and depth:
        return {k: shape(v, depth - 1) for k, v in list(data.items())[:30]}
    if isinstance(data, list):
        return [shape(data[0], depth - 1)] if data and depth else "list"
    return type(data).__name__


def ident(value: Any, *keys: str) -> str:
    """An id given as a string, a number, or a small object ({"id": ...})."""
    if isinstance(value, dict):
        value = pick(value, *keys, "id")
    if isinstance(value, bool) or value is None:
        return ""
    return str(value).strip()


def cents(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value)
    if isinstance(value, dict):  # {"amount": 1234} or {"cents": 1234}
        return cents(pick(value, "cents", "amount", "value"))
    return int(round(float(str(value).replace("$", "").replace(",", ""))))


def as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1", "y"}
    return bool(value)


def as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value)
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


@dataclass
class KitPart:
    name: str
    list_price: int
    sku: str = ""


@dataclass
class Line:
    line_id: str
    sku: str
    name: str
    paid: int
    list_price: int
    final_sale: bool
    refunded: int
    credited: int
    remaining: int
    kit_parts: list[KitPart] = field(default_factory=list)

    @property
    def is_shipping(self) -> bool:
        return self.line_id.upper() == SHIP


@dataclass
class Order:
    order_id: str
    customer: str
    email: str
    delivered_on: date | None
    gift: bool
    dispute_open: bool
    lines: list[Line]

    @property
    def item_lines(self) -> list[Line]:
        return [line for line in self.lines if not line.is_shipping]

    @property
    def shipping_line(self) -> Line | None:
        return next((line for line in self.lines if line.is_shipping), None)


def parse_order(data: dict[str, Any]) -> Order:
    data = unwrap(data, "order")
    lines = []
    for raw in pick(data, "lines", "items", "line_items", default=[]) or []:
        paid = cents(pick(raw, "paid", "price_paid", "amount_paid", "price"))
        refunded = cents(pick(raw, "refunded", "amount_refunded", default=0))
        credited = cents(pick(raw, "credited", "amount_credited", default=0))
        remaining = pick(raw, "remaining", "remaining_paid", "refundable")
        parts = []
        for p in pick(raw, "kit_parts", "kit", "parts", "components", default=[]) or []:
            if isinstance(p, dict):
                parts.append(KitPart(
                    name=str(pick(p, "name", "part", "sku", default="")),
                    list_price=cents(pick(p, "list_price", "price", "list")),
                    sku=str(pick(p, "sku", default="")),
                ))
        lines.append(Line(
            line_id=str(pick(raw, "line_id", "id", "line", default="")),
            sku=str(pick(raw, "sku", default="")),
            name=str(pick(raw, "name", "title", "description", default="")),
            paid=paid,
            list_price=cents(pick(raw, "list_price", "list", default=paid)),
            final_sale=as_bool(pick(raw, "final_sale", "is_final_sale", default=False)),
            refunded=refunded,
            credited=credited,
            remaining=cents(remaining) if remaining is not None else max(0, paid - refunded - credited),
            kit_parts=parts,
        ))
    # Some shops give the shipping fee as a field rather than a line.
    if not any(line.is_shipping for line in lines):
        fee = pick(data, "shipping_fee", "shipping")
        if fee:
            lines.append(Line(SHIP, SHIP, "Shipping", cents(fee), cents(fee), False, 0, 0, cents(fee)))
    return Order(
        order_id=ident(pick(data, "order_id", "id", default=""), "order_id"),
        customer=ident(pick(data, "customer", "customer_id", default=""), "customer_id"),
        email=str(pick(data, "email", "customer_email", default="")),
        delivered_on=as_date(pick(data, "delivered_on", "delivery_date", "delivered_at")),
        gift=as_bool(pick(data, "gift", "is_gift", default=False)),
        dispute_open=as_bool(pick(data, "dispute_open", "open_dispute", "dispute", default=False)),
        lines=lines,
    )


@dataclass
class Ticket:
    ticket_id: str
    customer: str
    order_id: str
    channel: str
    text: str
    status: str
    merged_into: str
    email: str
    created_at: str


def _merged(value: Any) -> str:
    if isinstance(value, dict):
        value = pick(value, "ticket_id", "id")
    if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
        return str(value)
    return ""


def parse_ticket(data: dict[str, Any], ticket_id: str) -> Ticket:
    data = unwrap(data, "ticket")
    subject = str(pick(data, "subject", default=""))
    body = str(pick(data, "text", "body", "message", "description", default=""))
    return Ticket(
        ticket_id=str(pick(data, "ticket_id", "id", default=ticket_id)),
        customer=ident(pick(data, "customer", "customer_id", default=""), "customer_id"),
        order_id=ident(pick(data, "order_id", "order", "order_ref", default=""), "order_id"),
        channel=str(pick(data, "channel", default="")),
        text=(subject + "\n" + body).strip() if subject and subject not in body else body,
        status=str(pick(data, "status", default="")),
        merged_into=_merged(pick(data, "merged_into", "merged_to", "merged")),
        email=str(pick(data, "email", "from", "customer_email", "requester_email", default="")),
        created_at=str(pick(data, "created_at", "opened_at", default="")),
    )
