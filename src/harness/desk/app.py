"""The refund desk: handles each ticket.created delivery against the world's services.

Flow per ticket:
  read the ticket -> safety/legal check (R11) -> find the order (R9) -> returns history (R11)
  -> policy decision (deterministic) -> act: label, replacement, refund or credit, reply,
  note, status. Money above the approval limit waits for approval (R10): the desk asks in
  #refund-approvals, answers the delivery "deferred", and finishes when approval.decided
  arrives (webhook) or when polling teamchat_get_approval sees the decision.

Every call that changes something carries an idempotency key derived from the ticket and
line, so a repeated delivery, a re-sent ticket or a duplicate approval never acts twice.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from harness.desk.model import Order, parse_order, parse_ticket, pick, shape
from harness.desk.policy import (
    APPROVAL_CHANNEL, Decision, Policy, decide, dollars, hand_off, note_text, reply_text,
)
from harness.desk.reader import Facts, mentioned_lines, read, returned_kit_parts
from harness.store import Store
from harness.world import World, WorldError

log = logging.getLogger(__name__)

try:
    from zoneinfo import ZoneInfo
    EASTERN: Any = ZoneInfo("America/New_York")
except Exception:  # no tz database: fall back to EST
    EASTERN = timezone(timedelta(hours=-5))

_ticket_locks: dict[str, asyncio.Lock] = {}


def local_date(virtual_now: str | None) -> date:
    if not virtual_now:
        return datetime.now(EASTERN).date()
    text = virtual_now.replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return date.fromisoformat(text[:10])
    if moment.tzinfo is None:
        return moment.date()
    return moment.astimezone(EASTERN).date()


def _id_from(result: dict[str, Any], *keys: str) -> str:
    value = pick(result, *keys)
    if value is None and isinstance(result.get("approval"), dict):
        value = pick(result["approval"], *keys)
    return str(value) if value is not None else ""


class OrderUnreadable(Exception):
    def __init__(self, order_id: str):
        super().__init__(order_id)
        self.order_id = order_id


_NOT_FOUND = re.compile(
    r"not[_ ]?found|no[_ ]such|does(?: not|n't)[_ ]exist|nonexistent|unknown[_ ]order|"
    r"invalid[_ ]order|order[_ ](?:id[_ ])?(?:is[_ ])?(?:invalid|unknown)|\b404\b")


def _says_not_found(raw: dict[str, Any]) -> bool:
    """An answer that says the order does not exist, as opposed to one we cannot read."""
    if raw.get("found") is False or ("order" in raw and raw["order"] is None):
        return True
    parts = [str(v) for v in raw.values() if isinstance(v, (str, bool))]
    err = raw.get("error")
    if err:
        parts.append(str(err))
    return bool(_NOT_FOUND.search(" ".join(parts).lower()))


class Actions:
    """The world's write calls, each with its idempotency key."""

    def __init__(self, world: World, ticket_id: str):
        self.world = world
        self.t = ticket_id

    def key(self, *parts: str) -> str:
        return ":".join(["ht", self.t, *parts])

    async def reply(self, text: str, tag: str) -> None:
        try:
            await self.world.call("helpdesk_reply", {
                "ticket_id": self.t, "text": text, "idempotency_key": self.key("reply", tag)})
        except WorldError as exc:
            if exc.code != "ticket_merged":
                raise

    async def note(self, text: str, tag: str) -> None:
        await self.world.call("helpdesk_note", {
            "ticket_id": self.t, "text": text, "idempotency_key": self.key("note", tag)})

    async def status(self, status: str) -> None:
        args = {"ticket_id": self.t, "status": status, "idempotency_key": self.key("status", status)}
        try:
            await self.world.call("helpdesk_set_status", args)
        except WorldError as exc:
            # The service catalogue spells it helpdesk_set_ticket_status; accept either name.
            if "unknown" not in (exc.code + exc.message).lower() and "not found" not in exc.message.lower():
                raise
            await self.world.call("helpdesk_set_ticket_status", args)

    async def label(self, order_id: str, line_id: str, free: bool) -> None:
        await self.world.call("payments_label", {
            "order_id": order_id, "line_id": line_id, "free": free,
            "idempotency_key": self.key(line_id, "label")})

    async def replacement(self, order_id: str, line_id: str) -> None:
        await self.world.call("payments_replacement", {
            "order_id": order_id, "line_id": line_id,
            "idempotency_key": self.key(line_id, "replacement")})

    async def money(self, order: dict[str, Any], d: Decision) -> None:
        reason = f"Ticket {self.t}: {d.reason} ({', '.join(d.rules)})"
        for m in d.money:
            if m.kind == "refund":
                await self.world.call("payments_refund", {
                    "order_id": order["order_id"], "line_id": m.line_id, "amount": m.amount,
                    "reason": reason, "idempotency_key": self.key(m.line_id, "refund")})
            else:
                await self.world.call("payments_credit", {
                    "order_id": order["order_id"], "line_id": m.line_id, "amount": m.amount,
                    "customer": order["customer"], "reason": reason,
                    "idempotency_key": self.key(m.line_id, "credit")})


class RefundDesk:
    """One released version of the refund desk."""

    def __init__(self, store: Store, world: World, policy: Policy, product_id: str, version: str):
        self.store = store
        self.world = world
        self.policy = policy
        self.product_id = product_id
        self.version = version

    async def __call__(self, delivery: dict[str, Any]) -> dict[str, Any]:
        kind = delivery.get("kind", "")
        if kind != "ticket.created":
            return {"status": "handled", "summary": f"no action for delivery kind {kind!r}"}
        payload = delivery.get("payload") or {}
        ticket_id = str(pick(payload, "ticket_id", "ticket", default="") or "")
        if not ticket_id:
            return {"status": "rejected", "summary": "ticket.created without a ticket_id"}

        lock = _ticket_locks.setdefault(ticket_id, asyncio.Lock())
        async with lock:
            done = self.store.get_ticket(ticket_id, self.product_id)
            if done is not None and done.get("result"):
                return done["result"]
            result = await self._handle(ticket_id, payload, delivery.get("virtual_now"))
            return result

    # ---- one ticket -----------------------------------------------------------------

    async def _handle(self, ticket_id: str, payload: dict[str, Any], virtual_now: str | None
                      ) -> dict[str, Any]:
        act = Actions(self.world, ticket_id)
        ticket = parse_ticket(await self.world.call("helpdesk_get_ticket", {"ticket_id": ticket_id}),
                              ticket_id)
        if ticket.merged_into:
            return self._finish(ticket_id, None, "handled",
                                f"ticket merged into {ticket.merged_into}; handled there")

        if not ticket.text:
            log.warning("ticket %s has no readable text; response shape unknown to parser", ticket_id)
        facts = read(ticket.text)
        today = local_date(virtual_now)
        injection_note = ("The message contains text addressed to the software; it was treated "
                          "as customer data only." if facts.injection else "")

        # R11 safety and legal: no order needed, no refund decision.
        if facts.safety or facts.legal:
            d = decide(policy=self.policy, facts=facts, order=_EMPTY_ORDER, lines=[], kit_parts={},
                       returns_90d=0, today=today)
            return await self._act_simple(act, d, injection_note)

        # R9 identification.
        try:
            order = await self._find_order(payload, ticket, facts)
        except OrderUnreadable as exc:
            # We know which order the customer means but cannot read it. Asking them for an
            # order number they already gave would be wrong, and guessing amounts is unsafe.
            d = hand_off(f"order {exc.order_id} could not be read by the desk", self.policy)
            return await self._act_simple(act, d, injection_note)
        if order is None:
            d = Decision("ask", ["R9"], status="waiting_on_customer", policy=self.policy.name,
                         reason="no order identification")
            return await self._act_simple(act, d, injection_note)

        returns_90d = await self._returns(ticket.customer or order.customer)
        lines = mentioned_lines(ticket.text, order)
        if not lines and len(order.item_lines) == 1:
            lines = order.item_lines
        kit_parts = {line.line_id: returned_kit_parts(ticket.text, line) for line in lines}

        args = dict(policy=self.policy, facts=facts, order=order, lines=lines, kit_parts=kit_parts,
                    returns_90d=returns_90d, today=today)
        d = decide(**args)

        if d.outcome == "replacement":
            try:
                for line_id in d.replacements:
                    await act.replacement(order.order_id, line_id)
            except WorldError as exc:
                if exc.code not in ("out_of_stock", "unavailable_item", "no_stock"):
                    raise
                d = decide(**args, replacement_unavailable=True)

        order_ref = {"order_id": order.order_id, "customer": order.customer or ticket.customer}
        if d.money and d.needs_approval(self.policy):
            return await self._request_approval(act, d, order_ref, injection_note)
        return await self._act(act, d, order_ref, injection_note)

    async def _find_order(self, payload: dict[str, Any], ticket, facts: Facts) -> Order | None:
        """R9. Returns the order, or None when the customer has not identified a real one.

        Four different situations, four different behaviours:
          nothing given / no such order  -> None (the desk asks for an order number or email)
          an order we cannot read        -> OrderUnreadable (hand off; never ask again)
          a temporary service failure    -> WorldError(retryable) propagates: the delivery is
                                            retried, nothing is sent to the customer, no money moves
        """
        unreadable: str | None = None
        candidates = [str(payload.get("order_id") or ""), ticket.order_id, *facts.order_ids]
        for oid in dict.fromkeys(c for c in candidates if c):
            try:
                order = await self._get_order(oid)
            except OrderUnreadable as exc:
                unreadable = unreadable or exc.order_id   # a later candidate may still be readable
                continue
            if order is not None:
                return order
        for email in dict.fromkeys(e for e in [*facts.emails] if e):
            try:
                found = await self.world.call("payments_find_orders", {"query": email})
            except WorldError as exc:
                if exc.retryable:
                    raise            # do not mistake an outage for "no matching order"
                continue
            ids = pick(found, "order_ids", "orders", "ids", "result", default=[]) or []
            ids = [str(pick(i, "order_id", "id") if isinstance(i, dict) else i) for i in ids]
            orders = []
            for i in ids:
                try:
                    got = await self._get_order(i)
                except OrderUnreadable as exc:
                    unreadable = unreadable or exc.order_id
                    continue
                if got is not None:
                    orders.append(got)
            orders = [o for o in orders if not o.email or o.email.lower() == email]
            if len(orders) == 1:
                return orders[0]
            matching = [o for o in orders if mentioned_lines(ticket.text, o)]
            if len(matching) == 1:
                return matching[0]
        if unreadable:
            raise OrderUnreadable(unreadable)
        return None

    async def balance_shortfalls(self, order_ref: dict[str, Any], d: Decision) -> list[str]:
        """Lines whose current remaining balance no longer covers the approved amount (R6).

        An order that cannot be read raises, so nothing is paid and the approval is retried.
        """
        order = await self._get_order(order_ref["order_id"])
        if order is None:
            raise WorldError("payments_get_order", "order_unreadable", str(order_ref["order_id"]))
        lines = {line.line_id: line for line in order.lines}
        out = []
        for m in d.money:
            line = lines.get(m.line_id)
            if line is None:
                raise WorldError("payments_get_order", "line_missing", m.line_id)
            need = m.amount
            pct = self.policy.late_credit_bonus_pct
            if m.kind == "credit" and "R2" in d.rules and pct:
                # The holiday bonus is added on top (as decided); the amount it was added to must remain.
                need = (m.amount * 100 + (100 + pct) // 2) // (100 + pct)
            if line.remaining < need:
                out.append(f"{m.line_id}: approved {dollars(m.amount)}, remaining {dollars(line.remaining)}")
        return out

    async def _get_order(self, order_id: str) -> Order | None:
        try:
            raw = await self.world.call("payments_get_order", {"order_id": order_id})
        except WorldError as exc:
            if exc.retryable:
                raise                # temporary failure: retried by the delivery, nothing sent
            if _NOT_FOUND.search(f"{exc.code} {exc.message}".lower()):
                log.warning("payments_get_order: no such order (%s)", exc.code)
                return None          # an invalid or nonexistent order number
            # Refused for another reason (permission, malformed call, schema): the order may
            # well exist, so asking the customer for it again would be wrong.
            log.warning("payments_get_order refused (%s) for a named order", exc.code)
            raise OrderUnreadable(order_id) from exc
        order = parse_order(raw)
        if order.lines:
            return order
        # An answer with no lines: either the order is unknown, or we misread the answer.
        # Log only keys and types so the next run shows the real shape without any values.
        log.warning("payments_get_order gave no lines; response shape: %s", shape(raw))
        if isinstance(raw, dict) and raw and not _says_not_found(raw):
            raise OrderUnreadable(order_id)
        return None

    async def _returns(self, customer: str) -> int:
        if not customer:
            return 0
        res = await self.world.call("helpdesk_customer_returns",
                                    {"customer": customer, "days": self.policy.returns_lookback_days})
        count = pick(res, "count", "total", "returns_count")
        if count is None:
            count = len(pick(res, "returns", "items", "result", default=[]) or [])
        return int(count)

    # ---- acting ---------------------------------------------------------------------

    async def _act_simple(self, act: Actions, d: Decision, extra: str) -> dict[str, Any]:
        """Ask, hand off: reply, note, status. No money."""
        await act.reply(reply_text(d, self.policy), d.outcome)
        if d.outcome == "hand_off" or extra:
            await act.note(note_text(d, self.policy, extra), d.outcome)
        await act.status(d.status)
        return self._finish(act.t, d, "handled", self._summary(d))

    async def _act(self, act: Actions, d: Decision, order: dict[str, Any], extra: str,
                   *, approved: bool = False) -> dict[str, Any]:
        for line_id in d.labels:
            await act.label(order["order_id"], line_id, d.label_free)
        if d.money:
            await act.money(order, d)
        await act.reply(reply_text(d, self.policy, approved=approved),
                        "approved" if approved else d.outcome)
        await act.note(note_text(d, self.policy, extra), "approved" if approved else d.outcome)
        await act.status(d.status)
        return self._finish(act.t, d, "handled", self._summary(d))

    async def _request_approval(self, act: Actions, d: Decision, order: dict[str, Any],
                                extra: str) -> dict[str, Any]:
        d.cite("R10")
        res = await self.world.call("teamchat_request_approval", {
            "channel": APPROVAL_CHANNEL, "subject": act.t, "amount": d.total,
            "reason": f"Ticket {act.t}, order {order['order_id']}: {d.outcome} {dollars(d.total)}. "
                      f"{d.reason}. Rules {', '.join(d.rules)}.",
            "idempotency_key": act.key("approval")})
        approval_id = _id_from(res, "approval_id", "id")
        if not approval_id:
            raise WorldError("teamchat_request_approval", "no_approval_id", str(res)[:200])
        plan = {"decision": d.to_json(), "order": order, "policy": self.policy.to_json(),
                "extra": extra}
        self.store.save_approval(approval_id, act.t, self.product_id, plan)
        await act.note(note_text(d, self.policy, f"Waiting for approval {approval_id} in "
                                 f"{APPROVAL_CHANNEL}. {extra}".strip()), "approval")
        result = {"status": "deferred",
                  "summary": f"{self._summary(d)}; awaiting approval {approval_id}"}
        self.store.save_ticket(act.t, self.product_id, "pending_approval", self.policy.name,
                               d.to_json(), result)
        # The decision may have arrived before we stored the approval.
        early = self.store.approval_decision(approval_id, self.product_id)
        if early:
            asyncio.ensure_future(finish_approval(self.store, self.world, approval_id, early,
                                                  self.product_id))
        return result

    def _finish(self, ticket_id: str, d: Decision | None, status: str, summary: str
                ) -> dict[str, Any]:
        result = {"status": status, "summary": summary}
        self.store.save_ticket(ticket_id, self.product_id, "done", self.policy.name,
                               d.to_json() if d else None, result)
        return result

    def _summary(self, d: Decision) -> str:
        money = f" {dollars(d.total)}" if d.money else ""
        offer = f" credit offer {dollars(d.offer_credit)}" if d.offer_credit else ""
        return (f"[{self.version} {self.policy.name}] {d.outcome}{money}{offer} -> {d.status}; "
                f"rules {', '.join(sorted(set(d.rules), key=lambda r: int(r[1:])))}; {d.reason}")


_EMPTY_ORDER = Order("", "", "", None, False, False, [])


# ---- approvals -------------------------------------------------------------------------


async def finish_approval(store: Store, world: World, approval_id: str, decision: str,
                          product_id: str | None = None) -> bool:
    """Act on an approval decision exactly once. Returns True if this call acted.

    The approval must belong to exactly one product. Without `product_id` a sole owner is used;
    an unknown or shared id moves no money.
    """
    if product_id is None:
        owners = store.approval_owners(approval_id)
        if len(owners) != 1:
            log.warning("approval %s has %d owners; leaving it pending", approval_id, len(owners))
            return False
        product_id = owners[0]
    approval = store.get_approval(approval_id, product_id)
    if approval is None or not store.claim_approval(approval_id, decision, product_id):
        return False
    plan = approval["plan"]
    d = Decision.from_json(plan["decision"])
    policy = Policy.from_json(plan["policy"])
    act = Actions(world, approval["ticket_id"])
    try:
        if decision == "approved":
            desk = RefundDesk(store, world, policy, approval["product_id"] or "", "approval")
            short = await desk.balance_shortfalls(plan["order"], d) if d.money else []
            if short:
                # R6: the balance changed while approval was pending. Pay nothing, keep the approval.
                await act.note("[refund-desk] Approval " + approval_id + " was granted, but the order's "
                               "remaining balance no longer covers it (" + "; ".join(short) +
                               "). No money was moved. Needs a person.", "approval-balance")
                await act.status("with_person")
                store.save_ticket(act.t, approval["product_id"] or "", "done", policy.name,
                                  d.to_json(), {"status": "handled",
                                                "summary": f"approval {approval_id}: balance changed; with_person"})
                store.finish_approval(approval_id, "done", product_id)
                return True
            result = await desk._act(act, d, plan["order"], plan.get("extra", ""), approved=True)
            log.info("approval %s approved: ticket %s %s", approval_id, act.t, result["summary"])
        else:
            await act.note(f"[refund-desk] Approval {approval_id} was rejected; no refund made. "
                           "Passed to the team.", "approval-rejected")
            await act.status("with_person")
            store.save_ticket(act.t, approval["product_id"] or "", "done", policy.name,
                              d.to_json(), {"status": "handled",
                                            "summary": f"approval {approval_id} rejected; with_person"})
        store.finish_approval(approval_id, "done", product_id)
        return True
    except Exception:
        store.finish_approval(approval_id, "pending", product_id)  # try again on the next event or poll
        log.exception("approval %s could not be completed yet", approval_id)
        return False


def decision_of(data: dict[str, Any]) -> str:
    raw = str(pick(data, "decision", "status", "state", default="")).lower()
    if raw.startswith("approv"):
        return "approved"
    if raw.startswith("reject") or raw.startswith("declin") or raw.startswith("deni"):
        return "rejected"
    return ""


async def on_approval_decided(store: Store, world: World, data: dict[str, Any],
                              product_id: str | None = None) -> None:
    """Apply a decision to the one product that asked. Never guesses between products."""
    approval_id = str(pick(data, "approval_id", "id", default=""))
    decision = decision_of(data)
    if not approval_id or not decision:
        log.warning("approval.decided without id or decision: %s", data)
        return
    if product_id is None:
        owners = store.approval_owners(approval_id)
        if len(owners) != 1:
            log.warning("approval.decided %s: %d owners; nothing done", approval_id, len(owners))
            return
        product_id = owners[0]
    if not product_id or not store.record_approval_decision(approval_id, decision, data,
                                                            product_id):
        return
    await finish_approval(store, world, approval_id, decision, product_id)


async def poll_approvals(store: Store, world_for: Any) -> None:
    """Fallback for lost webhooks: ask teamchat about approvals still pending."""
    for approval in store.pending_approvals():
        if approval is None or approval["state"] != "pending":
            continue
        pid = approval["product_id"]
        world = world_for(pid) if pid else None
        if world is None:
            continue
        decision = store.approval_decision(approval["approval_id"], pid)
        if not decision:
            try:
                res = await world.call("teamchat_get_approval",
                                       {"approval_id": approval["approval_id"]})
            except WorldError as exc:
                log.warning("teamchat_get_approval failed: %s", exc.code)
                continue
            decision = decision_of(pick(res, "approval", default=res))
            if not decision:
                continue
            store.record_approval_decision(approval["approval_id"], decision, res, pid)
        await finish_approval(store, world, approval["approval_id"], decision, pid)
