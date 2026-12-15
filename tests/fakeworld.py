"""An in-memory stand-in for the Sim Hours world's tools, for tests.

It behaves like the services the brief describes: writes take an idempotency_key and a
repeat returns the first result without acting; payments_refund refuses more than a
line's remaining amount; replacement can be out of stock; tools can be made to fail
for a while (a help-desk outage).
"""

from __future__ import annotations

import copy
import itertools
from typing import Any

from harness.world import WorldError

WRITES = {"helpdesk_reply", "helpdesk_note", "helpdesk_set_status", "payments_refund",
          "payments_credit", "payments_exchange", "payments_replacement", "payments_label",
          "teamchat_request_approval", "teamchat_post"}


class FakeWorld:
    def __init__(self):
        self.orders: dict[str, dict[str, Any]] = {}
        self.tickets: dict[str, dict[str, Any]] = {}
        self.returns: dict[str, int] = {}
        self.out_of_stock: set[str] = set()
        self.fail: dict[str, int] = {}          # tool -> how many calls fail with 503
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.effects: list[tuple[str, dict[str, Any]]] = []   # writes that changed something
        self.approvals: dict[str, dict[str, Any]] = {}
        self.releases: list[dict[str, Any]] = []
        self.changes: list[dict[str, Any]] = []
        self.questions: list[dict[str, Any]] = []
        self._keys: dict[str, dict[str, Any]] = {}
        self._ids = itertools.count(1)

    # ---- seeding ------------------------------------------------------------------

    def add_order(self, order: dict[str, Any]) -> None:
        self.orders[order["order_id"]] = copy.deepcopy(order)

    def add_ticket(self, ticket_id: str, text: str, *, order_id: str = "", customer: str = "",
                   email: str = "", merged_into: str = "") -> None:
        self.tickets[ticket_id] = {"ticket_id": ticket_id, "customer": customer,
                                   "order_id": order_id, "channel": "email", "text": text,
                                   "status": "open", "reply_count": 0, "merged_into": merged_into,
                                   "email": email}

    # ---- views for assertions -----------------------------------------------------

    def done(self, tool: str, **match: Any) -> list[dict[str, Any]]:
        return [a for t, a in self.effects if t == tool and all(a.get(k) == v for k, v in match.items())]

    def ticket_status(self, ticket_id: str) -> str:
        return self.tickets[ticket_id]["status"]

    # ---- the tool surface ---------------------------------------------------------

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(args or {})
        self.calls.append((tool, args))
        if self.fail.get(tool, 0) > 0:
            self.fail[tool] -= 1
            raise WorldError(tool, "unavailable", "503 service unavailable", retryable=True)
        if tool in WRITES:
            key = args.get("idempotency_key")
            assert key, f"{tool} called without idempotency_key"
            if key in self._keys:
                return self._keys[key]
            result = getattr(self, "_" + tool)(**{k: v for k, v in args.items() if k != "idempotency_key"})
            self._keys[key] = result
            self.effects.append((tool, args))
            return result
        return getattr(self, "_" + tool)(**args)

    # factory tools
    def _view(self) -> dict[str, Any]:
        return {"brief": "Halden Trail returns desk", "people": ["rosa", "tomas", "ivy", "sam"]}

    def _ask_person(self, persona_id: str, question: str) -> dict[str, Any]:
        self.questions.append({"persona_id": persona_id, "question": question})
        return {"reply": f"{persona_id} answers."}

    def _mark_build_complete(self, order_id: str, release: dict[str, Any]) -> dict[str, Any]:
        self.releases.append({"order_id": order_id, **release})
        return {"order_id": order_id, "product_id": release.get("product_id", order_id),
                "version": release["version"], "seq": len(self.releases), "repeat": False}

    def _report_change_live(self, order_id: str, version: str, **rest: Any) -> dict[str, Any]:
        self.changes.append({"order_id": order_id, "version": version, **rest})
        return {"order_id": order_id, "version": version, "seq": len(self.changes)}

    # help desk
    def _helpdesk_get_ticket(self, ticket_id: str) -> dict[str, Any]:
        if ticket_id not in self.tickets:
            raise WorldError("helpdesk_get_ticket", "not_found", ticket_id)
        return copy.deepcopy(self.tickets[ticket_id])

    def _helpdesk_reply(self, ticket_id: str, text: str) -> dict[str, Any]:
        t = self.tickets[ticket_id]
        if t["merged_into"]:
            raise WorldError("helpdesk_reply", "ticket_merged", ticket_id)
        t["reply_count"] += 1
        t.setdefault("replies", []).append(text)
        return {"ok": True, "reply_count": t["reply_count"]}

    def _helpdesk_note(self, ticket_id: str, text: str) -> dict[str, Any]:
        self.tickets[ticket_id].setdefault("notes", []).append(text)
        return {"ok": True}

    def _helpdesk_set_status(self, ticket_id: str, status: str) -> dict[str, Any]:
        self.tickets[ticket_id]["status"] = status
        return {"ok": True, "status": status}

    def _helpdesk_customer_returns(self, customer: str, days: int) -> dict[str, Any]:
        n = self.returns.get(customer, 0)
        return {"customer": customer, "days": days, "count": n,
                "returns": [{"return_id": f"R{i}"} for i in range(n)]}

    # payments
    def _line(self, order_id: str, line_id: str) -> dict[str, Any]:
        for line in self.orders[order_id]["lines"]:
            if line["line_id"] == line_id:
                return line
        raise WorldError("payments", "line_not_found", line_id)

    def _payments_get_order(self, order_id: str) -> dict[str, Any]:
        if order_id not in self.orders:
            raise WorldError("payments_get_order", "not_found", order_id)
        return copy.deepcopy(self.orders[order_id])

    def _payments_find_orders(self, query: str) -> dict[str, Any]:
        q = query.lower()
        return {"order_ids": [o["order_id"] for o in self.orders.values()
                              if o.get("email", "").lower() == q or o.get("customer") == query]}

    def _payments_refund(self, order_id: str, line_id: str, amount: int, reason: str) -> dict[str, Any]:
        line = self._line(order_id, line_id)
        if amount > line["remaining"]:
            raise WorldError("payments_refund", "exceeds_remaining", f"{amount} > {line['remaining']}")
        line["refunded"] += amount
        line["remaining"] -= amount
        return {"refund_id": f"rf_{next(self._ids)}", "status": "pending", "amount": amount}

    def _payments_credit(self, order_id: str, line_id: str, amount: int, customer: str,
                         reason: str) -> dict[str, Any]:
        line = self._line(order_id, line_id)
        line["credited"] += amount
        line["remaining"] = max(0, line["remaining"] - amount)
        return {"credit_id": f"cr_{next(self._ids)}", "amount": amount, "customer": customer}

    def _payments_label(self, order_id: str, line_id: str, free: bool) -> dict[str, Any]:
        return {"label_id": f"lb_{next(self._ids)}", "free": free}

    def _payments_replacement(self, order_id: str, line_id: str) -> dict[str, Any]:
        line = self._line(order_id, line_id)
        if line["sku"] in self.out_of_stock:
            raise WorldError("payments_replacement", "out_of_stock", line["sku"])
        return {"replacement_id": f"rp_{next(self._ids)}"}

    def _payments_exchange(self, order_id: str, line_id: str, sku: str) -> dict[str, Any]:
        if sku in self.out_of_stock:
            raise WorldError("payments_exchange", "out_of_stock", sku)
        return {"exchange_id": f"ex_{next(self._ids)}"}

    # team chat
    def _teamchat_request_approval(self, channel: str, subject: str, amount: int,
                                   reason: str) -> dict[str, Any]:
        approval_id = f"ap_{next(self._ids)}"
        self.approvals[approval_id] = {"approval_id": approval_id, "channel": channel,
                                       "subject": subject, "amount": amount, "status": "pending"}
        return {"approval_id": approval_id, "status": "pending"}

    def _teamchat_get_approval(self, approval_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.approvals[approval_id])

    def _teamchat_post(self, channel: str, text: str) -> dict[str, Any]:
        return {"ok": True}
