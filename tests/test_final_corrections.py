"""Final pre-release corrections: R9 error classes, policy-version lifecycle (C1, C2, C7, C8, C13),
discovery timing, and the $8 label fee."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from harness import products
from harness.desk.app import RefundDesk
from harness.desk.examples import EXAMPLES, order
from harness.desk.policy import POLICY_V1
from harness.products import Factory
from harness.store import Store
from harness.world import WorldError
from tests.fakeworld import FakeWorld
from tests.test_frontdoor import call, client, deliver_args, fake, order_args, wait_live  # noqa: F401
from tests.test_pipeline import CHANGE_TEXT, signed_webhook, start
from tests.test_workbook_acceptance import TXT, ago, amounts, item, store  # noqa: F401

NOW = "2026-12-14T10:00:00-05:00"


class Scripted(FakeWorld):
    """A fake world whose chosen tools answer with a canned reply or error."""

    def __init__(self):
        super().__init__()
        self.script: dict[str, object] = {}

    async def call(self, tool, args=None):
        if tool in self.script:
            self.calls.append((tool, dict(args or {})))
            out = self.script[tool]
            if isinstance(out, Exception):
                raise out
            return out
        return await super().call(tool, args)


def make(store, w, text, ord_=None, *, ticket_order="HT-9", email=""):
    if ord_:
        w.add_order(ord_)
    w.add_ticket("T-1", text, order_id=ticket_order, customer="cust-x", email=email)
    return RefundDesk(store, w, POLICY_V1, "prod-1", "1.0.0")


def go(d, request_id="req-1", order_id="HT-9"):
    return asyncio.run(d({"kind": "ticket.created", "request_id": request_id, "virtual_now": NOW,
                          "payload": {"ticket_id": "T-1", "order_id": order_id}}))


def no_money(w):
    return not (w.done("payments_refund") or w.done("payments_credit") or w.done("payments_label"))


# ---- TASK 1: R9 error classification ----------------------------------------------------


def test_missing_identification_asks_and_does_nothing_else(store):
    w = Scripted()
    d = make(store, w, "I want to return my jacket.", ticket_order="")
    go(d, order_id="")
    assert w.ticket_status("T-1") == "waiting_on_customer" and no_money(w)
    assert "order number or the email" in w.tickets["T-1"]["replies"][0]


@pytest.mark.parametrize("error", [
    WorldError("payments_get_order", "order_not_found", "no such order"),
    WorldError("payments_get_order", "not_found", "HT-9"),
    WorldError("payments_get_order", "error", "Order does not exist"),
])
def test_nonexistent_order_asks_again(store, error):
    w = Scripted()
    d = make(store, w, TXT)
    w.script["payments_get_order"] = error
    go(d)
    assert w.ticket_status("T-1") == "waiting_on_customer" and no_money(w)
    assert "order number or the email" in w.tickets["T-1"]["replies"][0]


@pytest.mark.parametrize("reply", [{"error": "no such order"}, {"found": False}, {"order": None}])
def test_nonexistent_order_reported_in_the_answer_asks_again(store, reply):
    w = Scripted()
    d = make(store, w, TXT)
    w.script["payments_get_order"] = reply
    go(d)
    assert w.ticket_status("T-1") == "waiting_on_customer" and no_money(w)


@pytest.mark.parametrize("reply", [
    {"error": "something odd happened"}, {"weird": 1, "shape": "unknown to us"}, {"status": "ok"},
])
def test_valid_order_with_unreadable_answer_hands_off_not_r9(store, reply):
    w = Scripted()
    d = make(store, w, TXT)
    w.script["payments_get_order"] = reply
    go(d)
    assert w.ticket_status("T-1") == "with_person" and no_money(w)
    assert "order number or the email" not in w.tickets["T-1"]["replies"][0]


@pytest.mark.parametrize("code", ["permission_denied", "invalid_argument", "schema_error"])
def test_refusal_for_another_reason_hands_off_not_r9(store, code):
    """A refused call (our fault or a permission problem) does not mean the order is absent."""
    w = Scripted()
    d = make(store, w, TXT)
    w.script["payments_get_order"] = WorldError("payments_get_order", code, "refused")
    go(d)
    assert w.ticket_status("T-1") == "with_person" and no_money(w)


def test_temporary_failure_sends_nothing_then_completes_once(store):
    w = Scripted()
    d = make(store, w, TXT, order("HT-9", ago(10), item(10000)))
    w.script["payments_get_order"] = WorldError("payments_get_order", "unavailable", "503",
                                                retryable=True)
    with pytest.raises(WorldError) as exc:
        go(d)
    assert exc.value.retryable
    assert no_money(w) and not w.tickets["T-1"].get("replies")
    assert w.ticket_status("T-1") == "open"                 # nothing was said or decided
    assert store.get_ticket("T-1") is None                  # not recorded as done

    del w.script["payments_get_order"]                      # the service recovers; delivery retried
    go(d)
    go(d, "req-again")
    assert amounts(w) == [9200] and w.ticket_status("T-1") == "solved"


def test_temporary_failure_on_email_lookup_is_not_mistaken_for_no_order(store):
    w = Scripted()
    o = order("HT-9", ago(10), item(10000))
    d = make(store, w, f"Unused jacket, refund please. {o['email']}", o, ticket_order="")
    w.script["payments_find_orders"] = WorldError("payments_find_orders", "unavailable", "503",
                                                  retryable=True)
    with pytest.raises(WorldError):
        go(d, order_id="")
    assert not w.tickets["T-1"].get("replies") and no_money(w)


def test_invalid_number_but_matching_email_still_identifies(store):
    w = Scripted()
    o = order("HT-9", ago(10), item(10000))
    t = f"Order HT-0000, jacket unused, refund please. My email is {o['email']}"
    d = make(store, w, t, o, ticket_order="HT-0000")
    go(d, order_id="HT-0000")
    assert amounts(w) == [9200] and w.ticket_status("T-1") == "solved"


def test_unreadable_first_candidate_does_not_hide_a_readable_one(store):
    w = Scripted()
    o = order("HT-9", ago(10), item(10000))
    real = w._payments_get_order

    async def call(tool, args=None, _super=w.call):
        if tool == "payments_get_order" and args["order_id"] == "HT-5":
            return {"weird": True}
        return await _super(tool, args)

    w.call = call  # type: ignore[method-assign]
    d = make(store, w, "Orders HT-5 and HT-9: the jacket on HT-9 is unused, refund please.", o,
             ticket_order="HT-5")
    go(d)
    assert amounts(w) == [9200] and real


def test_a_financial_safeguard_still_holds_after_classification(store):
    """Over the limit still waits for approval; unreadable orders never reach money."""
    w = Scripted()
    d = make(store, w, TXT, order("HT-9", ago(10), item(42000)))
    out = go(d)
    assert out["status"] == "deferred" and not w.done("payments_refund")


# ---- TASK 2: policy versions (C1, C2, C7, C8, C13) -------------------------------------


def _ticket(fake, tid, oid="HT-1001", text=None):
    fake.add_ticket(tid, text or EXAMPLES[0].text, order_id=oid, customer=f"cust-{oid}")


def _deliver(client, rid, tid, oid="HT-1001"):
    return call(client, "deliver", {**deliver_args(rid), "virtual_now": NOW,
                                    "payload": {"ticket_id": tid, "order_id": oid}})


def _change(client, cid="chg-1"):
    call(client, "submit_order", order_args(cid, kind="change", product_id="ord-1",
                                            request_text=CHANGE_TEXT))
    return wait_live(client, cid)


def test_c1_before_the_change_the_old_policy_decides(client, fake):
    start(client, fake)
    _ticket(fake, "T-1")
    out = _deliver(client, "req-c1", "T-1")
    assert out["served_by_version"] == "1.0.0" and out["status"] == "handled"
    assert [r["amount"] for r in fake.done("payments_refund")] == [17200]   # $172, no approval
    assert not fake.done("teamchat_request_approval")


def test_c2_after_the_change_the_new_policy_decides(client, fake):
    start(client, fake)
    assert _change(client)["release"] == "1.1.0"
    _ticket(fake, "T-2")
    out = _deliver(client, "req-c2", "T-2")
    assert out["served_by_version"] == "1.1.0" and out["status"] == "deferred"
    assert not fake.done("payments_refund")
    assert fake.done("teamchat_request_approval")[-1]["amount"] == 17200    # now above $150
    # a late return earns the 10% bonus: $152 -> $167.20
    _ticket(fake, "T-3", "HT-1003", EXAMPLES[2].text)
    late = _deliver(client, "req-c2b", "T-3", "HT-1003")
    assert late["served_by_version"] == "1.1.0"
    assert "$167.20" in fake.tickets["T-3"]["replies"][0]


def test_c7_redelivery_after_the_switch_returns_the_original_answer(client, fake):
    start(client, fake)
    _ticket(fake, "T-4")                                     # E1: refunded $172 under v1
    _ticket(fake, "T-5", "HT-1002", EXAMPLES[1].text)        # E2: $412 waits for approval under v1
    first_refund = _deliver(client, "req-4", "T-4")
    first_wait = _deliver(client, "req-5", "T-5", "HT-1002")
    effects = len(fake.effects)
    assert _change(client)["release"] == "1.1.0"
    assert _deliver(client, "req-4", "T-4") == first_refund
    assert _deliver(client, "req-5", "T-5", "HT-1002") == first_wait
    assert len(fake.effects) == effects                      # no new money, reply or request
    assert len(fake.done("teamchat_request_approval")) == 1
    assert len(fake.tickets["T-4"]["replies"]) == 1


def test_c7_an_approval_made_before_the_switch_finishes_under_the_old_policy(client, fake):
    start(client, fake)
    _ticket(fake, "T-5", "HT-1002", EXAMPLES[1].text)
    _deliver(client, "req-5", "T-5", "HT-1002")
    approval_id = next(iter(fake.approvals))
    _change(client)
    data = {"approval_id": approval_id, "subject": "T-5", "amount": 41200, "decision": "approved"}
    assert signed_webhook(client, "approval.decided", data).status_code == 200
    for _ in range(100):
        if fake.done("payments_refund"):
            break
        time.sleep(0.02)
    time.sleep(0.2)
    assert [r["amount"] for r in fake.done("payments_refund")] == [41200]   # $412 less $8, once


def test_c8_no_delivery_is_lost_or_split_while_the_version_switches(client, fake):
    start(client, fake)
    n = 12
    for i in range(n):
        fake.add_order(order(f"N-{i}", "2026-12-01", [{"line_id": "L1", "sku": "J", "name": "Rain Jacket",
                                                       "paid": 18000}]))
        fake.add_ticket(f"TN-{i}", f"Order N-{i}. The rain jacket is unused, tags on. Refund please.",
                        order_id=f"N-{i}", customer=f"cust-N-{i}")

    def send(i):
        return _deliver(client, f"req-n{i}", f"TN-{i}", f"N-{i}")

    call(client, "submit_order", order_args("chg-8", kind="change", product_id="ord-1",
                                            request_text=CHANGE_TEXT))
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(send, range(n)))
    assert wait_live(client, "chg-8")["state"] == "live"

    for i, out in enumerate(results):
        assert out["status"] in ("handled", "deferred"), out          # none dropped or rejected
        refunds = [r for r in fake.done("payments_refund") if r["order_id"] == f"N-{i}"]
        asks = [a for a in fake.done("teamchat_request_approval") if a["subject"] == f"TN-{i}"]
        if out["served_by_version"] == "1.0.0":                        # one version per request
            assert out["status"] == "handled" and len(refunds) == 1 and not asks
        else:
            assert out["served_by_version"] == "1.1.0"
            assert out["status"] == "deferred" and not refunds and len(asks) == 1
    # a repeat of every request gives the first answer and changes nothing
    effects = len(fake.effects)
    assert [_deliver(client, f"req-n{i}", f"TN-{i}", f"N-{i}") for i in range(n)] == results
    assert len(fake.effects) == effects


def test_c13_new_policy_is_verified_before_the_change_is_reported_live(client, fake, monkeypatch):
    events = []
    real_verify = Factory.verify_deployed
    real_report = fake._report_change_live

    def verify(self, *a, **k):
        problems = real_verify(self, *a, **k)
        events.append(("verified", problems))
        return problems

    def report(*a, **k):
        events.append(("reported", None))
        return real_report(*a, **k)

    monkeypatch.setattr(Factory, "verify_deployed", verify)
    monkeypatch.setattr(fake, "_report_change_live", report)
    start(client, fake)
    assert _change(client)["state"] == "live"
    assert events == [("verified", []), ("reported", None)]


def test_c13_a_version_that_still_runs_the_old_policy_is_not_reported_live(client, fake, monkeypatch):
    start(client, fake)
    real_deploy = Factory._deploy
    monkeypatch.setattr(Factory, "_deploy", lambda self, pid, version, policy:
                        real_deploy(self, pid, version, POLICY_V1))      # "1.1.0" with v1 rules
    status = _change(client, "chg-bad")
    assert status["state"] == "failed" and "release check failed" in status["note"]
    assert fake.changes == []                                            # never reported live
    _ticket(fake, "T-9")
    out = _deliver(client, "req-9", "T-9")
    assert out["served_by_version"] == "1.0.0"                           # traffic stayed on 1.0.0
    assert out["status"] == "handled"


# ---- TASK 3: discovery timing ---------------------------------------------------------------


class Asker:
    def __init__(self, *, stall_first_for=(), delay=0.0, always=None):
        self.seen: dict[tuple[str, str], int] = {}
        self.stall_first_for = set(stall_first_for)
        self.delay = delay
        self.always = always
        self.calls = 0

    async def call(self, tool, args=None):
        if tool == "view":
            return {}
        self.calls += 1
        key = (args["persona_id"], args["question"])
        self.seen[key] = self.seen.get(key, 0) + 1
        if self.always:
            raise self.always
        if args["persona_id"] in self.stall_first_for and self.seen[key] == 1:
            await asyncio.sleep(5)
        if self.delay:
            await asyncio.sleep(self.delay)
        return {"reply": "ok"}


def discover(store, asker):
    f = Factory(store, world_factory=lambda url, token: asker)
    t = time.monotonic()
    out = asyncio.run(f._discover("p", {"factory_token": "t", "mcp_url": "u"}))
    return out, time.monotonic() - t


def test_discovery_asks_all_27_once_each_in_good_conditions(store):
    asker = Asker()
    out, _ = discover(store, asker)
    assert asker.calls == 27 == out["ask_attempts"] == out["questions_asked"]
    assert all(n == 1 for n in asker.seen.values())
    assert all("answer" in e for pid in ("rosa", "tomas", "ivy", "sam") for e in out[pid])


def test_discovery_retries_a_stalled_first_call_once(store, monkeypatch):
    monkeypatch.setattr(products, "ASK_TIMEOUT_S", 0.05)
    asker = Asker(stall_first_for={"rosa", "sam"})
    out, took = discover(store, asker)
    assert all("answer" in e for pid in ("rosa", "tomas", "ivy", "sam") for e in out[pid])
    assert out["ask_attempts"] == 27 + 4 + 7 and took < 3
    assert all(n <= 2 for n in asker.seen.values())


def test_discovery_never_exceeds_the_attempt_cap_even_when_everything_fails(store, monkeypatch):
    monkeypatch.setattr(products, "ASK_TIMEOUT_S", 0.05)
    asker = Asker(always=TimeoutError())
    out, _ = discover(store, asker)
    assert out["ask_attempts"] <= products.MAX_ASK_ATTEMPTS < 60
    assert out["questions_asked"] <= products.MAX_QUESTIONS


def test_discovery_does_not_retry_a_refusal(store):
    asker = Asker(always=WorldError("ask_person", "budget_exhausted", "no more questions"))
    out, _ = discover(store, asker)
    assert out["ask_attempts"] == 27


def test_discovery_stops_starting_questions_after_its_time_budget(store, monkeypatch):
    monkeypatch.setattr(products, "DISCOVERY_BUDGET_S", 0.25)
    asker = Asker(delay=0.1)
    out, took = discover(store, asker)
    assert 0 < out["questions_asked"] < 27 and took < 2


def test_discovery_worst_case_time_is_bounded(store):
    """Worst case: the budget (240 s) plus one question's two attempts (2 x 25 s)."""
    assert products.DISCOVERY_BUDGET_S + 2 * products.ASK_TIMEOUT_S <= 300


# ---- TASK 4: the $8 label fee -----------------------------------------------------------------


def test_label_fee_is_deducted_once_and_the_label_call_carries_no_amount(store):
    w = Scripted()
    two = [{"line_id": "L1", "sku": "A", "name": "Rain Jacket", "paid": 10000},
           {"line_id": "L2", "sku": "B", "name": "Wool Hat", "paid": 3000}]
    d = make(store, w, "Order HT-9. The rain jacket and the wool hat are unused, refund both please.",
             order("HT-9", ago(10), two))
    go(d)
    assert sum(amounts(w)) == 13000 - 800                  # one $8 fee in total, not one per line
    for _, args in [c for c in w.calls if c[0] == "payments_label"]:
        assert set(args) == {"order_id", "line_id", "free", "idempotency_key"}   # no amount to charge


def test_label_fee_not_taken_when_halden_trail_is_at_fault(store):
    w = Scripted()
    d = make(store, w, "Order HT-9. The jacket arrived cracked. I don't want a replacement, refund.",
             order("HT-9", ago(10), item(10000)))
    go(d)
    assert amounts(w) == [10000] and w.done("payments_label", free=True)
