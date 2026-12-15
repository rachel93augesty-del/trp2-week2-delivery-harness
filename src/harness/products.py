"""The harness side of an order: discovery, gate, deployment, release, change while live.

new_product order:
  discovering  read the brief (view) and ask each person one question (ask_person);
               write the answers and the policy defaults into a mold file
  building     the refund desk's code is in this repository; the build is the policy config
  testing      the gate: the policy must get the brief's E1-E10 right
  deploying    register the version, switch traffic to it, call mark_build_complete
  live

change order:
  read the change into a new policy, gate it, start the new version beside the old one,
  switch traffic when it is ready, call report_change_live. Deliveries already in flight
  finish on the version that took them; tickets that arrive after the switch get the new policy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.desk.app import RefundDesk, on_approval_decided, poll_approvals
from harness.desk.examples import gate
from harness.desk.policy import POLICY_V1, Policy, policy_from_change
from harness.store import Store
from harness.world import McpWorld, World, WorldError

log = logging.getLogger(__name__)

AppHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
WorldFactory = Callable[[str, str], World]   # (mcp_url, token) -> World

# One narrow topic per question: the people tend to give one rule per answer, so a question
# that bundles five topics gets one of them. Asked in order per person; people run in parallel.
# 4 + 7 + 9 + 7 = 27 questions, under the 60-per-order limit with room for repeats of none.
DISCOVERY_QUESTIONS: dict[str, list[tuple[str, str]]] = {
    "rosa": [
        ("success", "What exactly counts as success for this desk, and what must never happen?"),
        ("escalation", "Which kinds of tickets must always go to a person on your team rather than "
                       "be handled by the software?"),
        ("routine", "Which routine tickets do you expect the software to close on its own, "
                    "start to finish?"),
        ("missing_info", "When a customer gives no order number or the wrong one, what should the "
                         "software do?"),
    ],
    "tomas": [
        ("approval_limit", "Above what amount does a refund or store credit need approval, and is "
                           "an amount exactly at the limit allowed without it?"),
        ("approval_where", "Where do approval requests go, and what must happen to the customer's "
                           "money until someone decides?"),
        ("limits", "What is the most we may refund or credit for a returned item, counting earlier "
                   "refunds and credits on the same order?"),
        ("label_fee", "When is a return label fee charged, how much, and when is it waived?"),
        ("shipping", "When is the original shipping fee refunded?"),
        ("duplicates", "How do we make sure the same refund is never paid twice?"),
        ("tax_cents", "Do prices include tax, and in what unit do you want amounts handled?"),
    ],
    "ivy": [
        ("window", "How many days after delivery can a customer return an item for a full refund, "
                   "and which day counts as day zero?"),
        ("late", "What happens to a return after that window, and for how long?"),
        ("defective", "How are defective items handled, for how long after delivery, and what comes "
                      "first: replacement or refund?"),
        ("final_sale", "What is the rule for final-sale items?"),
        ("gift", "What is the rule when the person returning an item received it as a gift?"),
        ("missing_parts", "What happens to the refund when an item comes back with parts missing?"),
        ("kits", "How is a refund worked out when only some parts of a kit are returned?"),
        ("history", "What do you do about a customer with many returns, and what counts as many?"),
        ("tone", "How should replies to customers be written, and must each cite the policy "
                 "rule it rests on?"),
    ],
    "sam": [
        ("services", "Which services can the software call, and which actions change something "
                     "that cannot be undone?"),
        ("test_mode", "Is the practice copy of the services separate from the live copy, and when "
                      "do we switch?"),
        ("idempotency", "What do you require for idempotency: how must repeated or duplicate requests be handled so nothing happens twice?"),
        ("webhooks", "Which webhook events are sent to our app, how are they signed, and what if one arrives "
                     "twice?"),
        ("failures", "Which service errors are temporary, how should we retry, and how long may we "
                     "take to answer a delivery?"),
        ("release", "What do you need from us to release a version, and how is a change order "
                    "released without a gap?"),
        ("change", "After a policy change, which tickets follow the new rules and which keep the "
                   "old ones?"),
    ],
}
MAX_QUESTIONS = 40            # distinct questions asked
MAX_ASK_ATTEMPTS = 54         # every call, retries included: stays under the 60-per-order limit
ASK_TIMEOUT_S = 25.0          # answers took 3-12 s in the first run; stalls lasted 45 s and then cleared
DISCOVERY_BUDGET_S = 240.0    # stop starting new questions after this; the build must not wait longer


async def stub_app(delivery: dict[str, Any]) -> dict[str, Any]:
    """Used only when a product has no released desk (e.g. the contract self-test)."""
    return {"status": "handled",
            "summary": f"Stub app received {delivery.get('kind')}; no action taken."}


def bump_minor(version: str | None) -> str:
    if not version:
        return "1.0.0"
    major, minor, *_ = (version.split(".") + ["0", "0"])[:3]
    return f"{int(major)}.{int(minor) + 1}.0"


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=5,
                              check=True).stdout.strip()
    except Exception:
        return ""


class Factory:
    def __init__(self, store: Store, cfg: Settings | None = None,
                 world_factory: WorldFactory | None = None):
        self.store = store
        self.cfg = cfg or Settings(_env_file=None)
        self.world_factory: WorldFactory = world_factory or (lambda url, token: McpWorld(url, token))
        self._apps: dict[tuple[str, str], AppHandler] = {}
        self._tasks: set[asyncio.Task] = set()
        self._poller: asyncio.Task | None = None
        self._restored = False

    # ---- worlds ---------------------------------------------------------------------

    def world(self, product_id: str, token: str = "app_token") -> World | None:
        w = self.store.latest_world(product_id) if product_id else self.store.any_world()
        if not w.get("mcp_url") or not w.get(token):
            return None
        return self.world_factory(w["mcp_url"], w[token])

    def webhook_secrets(self) -> list[tuple[str, list[str]]]:
        """Every stored run secret with the products that run built."""
        return self.store.world_secrets()

    # ---- apps -----------------------------------------------------------------------

    def register_app(self, product_id: str, version: str, handler: AppHandler) -> None:
        self._apps[(product_id, version)] = handler

    def app_for(self, product_id: str, version: str) -> AppHandler:
        self.restore()
        return self._apps.get((product_id, version), stub_app)

    def _deploy(self, product_id: str, version: str, policy: Policy) -> None:
        world = self.world(product_id, "app_token")
        if world is None:
            raise RuntimeError("no world address or app token for this product")
        self.register_app(product_id, version,
                          RefundDesk(self.store, world, policy, product_id, version))

    def restore(self) -> None:
        """After a restart, bring back every released version from the store."""
        if self._restored:
            return
        self._restored = True
        for product_id, version, config in self.store.versions():
            try:
                self._deploy(product_id, version, Policy.from_json(config["policy"]))
            except Exception as exc:
                log.warning("could not restore %s %s: %s", product_id, version, exc)

    # ---- background -----------------------------------------------------------------

    def _spawn(self, coro: Awaitable[Any], name: str) -> None:
        task = asyncio.ensure_future(coro)
        task.set_name(name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def ensure_background(self) -> None:
        self.restore()
        if self._poller is None or self._poller.done():
            self._poller = asyncio.ensure_future(self._poll_loop())

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.approval_poll_s)
            try:
                await poll_approvals(self.store, lambda pid: self.world(pid, "app_token"))
            except Exception:
                log.exception("approval poll failed")

    async def on_webhook(self, type_: str, data: dict[str, Any],
                         products: list[str] | None = None) -> None:
        """`products` are those of the run whose secret signed the event."""
        products = products or []
        if type_ == "approval.decided":
            approval_id = str(data.get("approval_id") or data.get("id") or "")
            owners = [p for p in self.store.approval_owners(approval_id) if p in products]
            if len(owners) == 1:
                product = owners[0]
            elif not owners and len(products) == 1:
                product = products[0]      # arrived before the approval was stored
            else:
                log.warning("approval.decided %s: ownership unclear (owners %s, run products %s);"
                            " left pending", approval_id, owners, products)
                return
            world = self.world(product, "app_token")
            if world is not None:
                await on_approval_decided(self.store, world, data, product)
        elif type_ == "refund.settled":
            log.info("refund settled: %s", {k: data.get(k) for k in ("refund_id", "order_id",
                                                                       "amount", "status")})

    # ---- orders ---------------------------------------------------------------------

    def start(self, order_id: str) -> None:
        self.ensure_background()
        self._spawn(self._run(order_id), f"order:{order_id}")

    async def _run(self, order_id: str) -> None:
        order = self.store.get_order(order_id)
        if order is None:
            return
        try:
            if order["kind"] == "change":
                await self._run_change(order)
            else:
                await self._run_new(order)
        except Exception as exc:  # report, never crash the server
            log.exception("order %s failed", order_id)
            self.store.update_order(order_id, state="failed", note=str(exc)[:500])

    async def _run_new(self, order: dict[str, Any]) -> None:
        oid, pid = order["order_id"], order["product_id"]
        world = json.loads(order["world_json"] or "{}")

        self.store.update_order(oid, state="discovering", stage="discovering")
        answers = await self._discover(pid, world) if world.get("mcp_url") else {}
        policy = POLICY_V1
        self._write_mold(pid, order, policy, answers)

        self.store.update_order(oid, state="building", stage="building",
                                note="refund desk from repository; policy v1 config")
        self.store.update_order(oid, state="testing", stage="testing")
        failures = gate(policy)
        if failures:
            raise RuntimeError("gate failed: " + "; ".join(failures[:5]))

        self.store.update_order(oid, state="deploying", stage="deploying")
        version = self.store.live_version(pid) or "1.0.0"
        if world.get("mcp_url") and world.get("app_token"):
            self.store.save_version(pid, version, {"policy": policy.to_json(), "order_id": oid})
            self._deploy(pid, version, policy)
        self.store.set_live_version(pid, version)
        note = f"refund desk {version}, policy {policy.name}"
        if world.get("mcp_url") and world.get("factory_token"):
            try:
                res = await self.world_factory(world["mcp_url"], world["factory_token"]).call(
                    "mark_build_complete", {"order_id": order["external_id"] or oid, "release": self._release(pid, version)})
                log.info("mark_build_complete: %s", res)
            except Exception as exc:
                log.exception("mark_build_complete failed")
                note += f"; mark_build_complete failed: {exc}"[:300]
        self.store.update_order(oid, state="live", stage="live", release=version, note=note)

    async def _run_change(self, order: dict[str, Any]) -> None:
        oid, pid = order["order_id"], order["product_id"]
        world = json.loads(order["world_json"] or "{}") or self.store.latest_world(pid)
        current = self.store.live_version(pid)
        base = POLICY_V1
        for p, v, config in self.store.versions():
            if p == pid and v == current:
                base = Policy.from_json(config["policy"])

        self.store.update_order(oid, state="building", stage="building")
        policy = policy_from_change(order["request_text"] or "", base)
        if policy == base:
            log.warning("change order %s: nothing recognised in the request text", oid)

        self.store.update_order(oid, state="testing", stage="testing")
        holiday = bool(policy.holiday_window_days or policy.late_credit_bonus_pct)
        failures = gate(policy, holiday=holiday) if _is_brief_holiday(policy) else _sanity(policy)
        if failures:
            raise RuntimeError("gate failed: " + "; ".join(failures[:5]))

        self.store.update_order(oid, state="deploying", stage="deploying")
        version = bump_minor(current)
        deployed = self.world(pid, "app_token") is not None
        if deployed:
            self.store.save_version(pid, version, {"policy": policy.to_json(), "order_id": oid})
            self._deploy(pid, version, policy)          # new version up beside the old one
            # The new version must behave as ordered before it takes traffic or is reported live.
            problems = self.verify_deployed(pid, version, policy, holiday)
            if problems:
                raise RuntimeError("release check failed: " + "; ".join(problems[:5]))
        self.store.set_live_version(pid, version)       # then switch traffic
        if deployed and self.store.live_version(pid) != version:
            raise RuntimeError(f"traffic did not switch to {version}")
        token = world.get("factory_token") or self.store.latest_world(pid).get("factory_token")
        url = world.get("mcp_url") or self.store.latest_world(pid).get("mcp_url")
        note = f"policy {policy.name}: approval limit ${policy.approval_threshold // 100}"
        if url and token:
            try:
                res = await self.world_factory(url, token).call("report_change_live", {
                    "order_id": order["external_id"] or oid, "version": version, "commit_sha": _git("rev-parse", "HEAD"),
                    "endpoints": self._endpoints()})
                log.info("report_change_live: %s", res)
            except Exception as exc:
                log.exception("report_change_live failed")
                note += f"; report_change_live failed: {exc}"[:300]
        self.store.update_order(oid, state="live", stage="live", release=version, note=note)

    def verify_deployed(self, product_id: str, version: str, policy: Policy,
                        holiday: bool) -> list[str]:
        """Check the version that will serve traffic, not just the policy we meant to deploy.

        The registered desk must hold the ordered policy, the stored release must reload to the
        same policy (a restart restores from it), and that policy must pass the brief's examples.
        Nothing here touches the live services.
        """
        handler = self.app_for(product_id, version)
        live = getattr(handler, "policy", None)
        if live is None:
            return [f"no refund desk is registered for version {version}"]
        problems = []
        if live != policy:
            problems.append(f"version {version} runs policy {live.name}, not the ordered {policy.name}")
        stored = [Policy.from_json(c["policy"]) for p, v, c in self.store.versions()
                  if p == product_id and v == version]
        if not stored or stored[0] != policy:
            problems.append(f"the stored release for {version} does not reload to the ordered policy")
        problems += (gate(live, holiday=holiday) if _is_brief_holiday(live) else _sanity(live))
        return problems

    # ---- helpers --------------------------------------------------------------------

    async def _discover(self, product_id: str, world: dict[str, Any]) -> dict[str, Any]:
        if not world.get("factory_token"):
            return {}
        w = self.world_factory(world["mcp_url"], world["factory_token"])
        answers: dict[str, Any] = {}
        try:
            answers["view"] = await asyncio.wait_for(w.call("view", {}), 15)
        except Exception as exc:
            answers["view_error"] = repr(exc)[:200]
        if self.cfg.ask_people:
            asked = attempts = 0
            started = time.monotonic()

            async def ask_once(pid: str, q: str) -> Any:
                nonlocal attempts
                attempts += 1
                return await asyncio.wait_for(
                    w.call("ask_person", {"persona_id": pid, "question": q}), ASK_TIMEOUT_S)

            async def person(pid: str, items: list[tuple[str, str]]) -> None:
                nonlocal asked
                found: list[dict[str, Any]] = []
                answers[pid] = found
                for topic, q in items:
                    if asked >= MAX_QUESTIONS or time.monotonic() - started > DISCOVERY_BUDGET_S:
                        break
                    asked += 1
                    entry: dict[str, Any] = {"topic": topic, "question": q}
                    # A first call that stalls is retried once (the first run's stalls cleared on
                    # retry); every call counts toward MAX_ASK_ATTEMPTS, below the 60 limit.
                    for attempt in (1, 2):
                        if attempts >= MAX_ASK_ATTEMPTS:
                            entry["error"] = "question budget reserve reached"
                            break
                        try:
                            entry["answer"] = await ask_once(pid, q)
                            entry.pop("error", None)
                            break
                        except Exception as exc:
                            entry["error"] = repr(exc)[:200]
                            if isinstance(exc, WorldError) and not exc.retryable:
                                break          # a refusal will not change on a second try
                    found.append(entry)

            await asyncio.gather(*(person(p, items) for p, items in DISCOVERY_QUESTIONS.items()))
            answers["ask_attempts"] = attempts
            answers["questions_asked"] = asked
        return answers

    def _write_mold(self, product_id: str, order: dict[str, Any], policy: Policy,
                    answers: dict[str, Any]) -> None:
        path = Path(self.cfg.db_path).parent / "molds" / f"{product_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        mold = {
            "product_id": product_id, "client": order.get("client_name"),
            "request": order.get("request_text"),
            "policy": policy.to_json(), "policy_source": "Week 2 brief, returns policy version 1",
            "defaults": {
                "condition_not_stated": "treated as unused unless the message says used or worn",
                "item_not_named_multi_line_order": "ask the customer which item",
                "hand_off_reply": "short reply that the team will follow up, plus internal note",
            },
            "discovery": answers,
            "discovery_note": "answers are what the client's people actually said; everything in "
                              "'defaults' and the policy was taken from the brief, not discovered",
        }
        path.write_text(json.dumps(mold, indent=2, default=str))

    def _endpoints(self) -> dict[str, str]:
        base = self.cfg.public_base_url.rstrip("/")
        return {"health": f"{base}/healthz", "mcp": f"{base}/mcp"} if base else {}

    def _release(self, product_id: str, version: str) -> dict[str, Any]:
        base = self.cfg.public_base_url.rstrip("/")
        release: dict[str, Any] = {
            "version": version, "product_id": product_id,
            "commit_sha": _git("rev-parse", "HEAD"),
            "endpoints": self._endpoints(),
            "notes": "Halden Trail refund desk: deterministic policy engine (R1-R12), "
                     "approvals via #refund-approvals, idempotent side effects.",
        }
        repo = self.cfg.repo_url or _git("remote", "get-url", "origin")
        if repo:
            release["repo_url"] = repo
        if base:
            release["webhook_url"] = f"{base}/webhooks"
        return release


def _is_brief_holiday(policy: Policy) -> bool:
    return (policy.holiday_window_days == 45 and policy.late_credit_bonus_pct == 10
            and policy.approval_threshold == 15000)


def _sanity(policy: Policy) -> list[str]:
    """For a change the examples do not describe: the unchanged rules must still hold."""
    failures = []
    if not 0 < policy.approval_threshold <= 100000:
        failures.append(f"approval threshold {policy.approval_threshold} out of range")
    if policy.refund_window_days > policy.late_window_days:
        failures.append("refund window longer than the late-return window")
    return failures
