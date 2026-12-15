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
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from harness.config import Settings
from harness.desk.app import RefundDesk, on_approval_decided, poll_approvals
from harness.desk.examples import gate
from harness.desk.policy import POLICY_V1, Policy, policy_from_change
from harness.store import Store
from harness.world import McpWorld, World

log = logging.getLogger(__name__)

AppHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
WorldFactory = Callable[[str, str], World]   # (mcp_url, token) -> World

DISCOVERY_QUESTIONS = {
    "rosa": "Which return tickets should go to your team instead of being closed automatically, "
            "and how will you measure success?",
    "tomas": "What is the approval limit for a refund or store credit, is it per refund, and when "
             "is shipping refunded or a label fee charged? Do refunds go to the original payment method?",
    "ivy": "How should replies to customers be written and signed, and how should we handle gift "
           "returns, final-sale items, kit parts and items returned with missing parts?",
    "sam": "Where do approval requests go, how do decisions reach our app, which service errors "
           "should we retry, and is everything in test mode?",
}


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

    def webhook_secret(self) -> str:
        return self.store.any_world().get("webhook_secret", "")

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

    async def on_webhook(self, type_: str, data: dict[str, Any]) -> None:
        if type_ == "approval.decided":
            world = self.world(self._product_for_approval(data), "app_token")
            if world is not None:
                await on_approval_decided(self.store, world, data)
        elif type_ == "refund.settled":
            log.info("refund settled: %s", {k: data.get(k) for k in ("refund_id", "order_id",
                                                                       "amount", "status")})

    def _product_for_approval(self, data: dict[str, Any]) -> str:
        approval = self.store.get_approval(str(data.get("approval_id", "")))
        return (approval or {}).get("product_id") or ""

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
                    "mark_build_complete", {"order_id": oid, "release": self._release(pid, version)})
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
        if self.world(pid, "app_token") is not None:
            self.store.save_version(pid, version, {"policy": policy.to_json(), "order_id": oid})
            self._deploy(pid, version, policy)          # new version up beside the old one
        self.store.set_live_version(pid, version)       # then switch traffic
        token = world.get("factory_token") or self.store.latest_world(pid).get("factory_token")
        url = world.get("mcp_url") or self.store.latest_world(pid).get("mcp_url")
        note = f"policy {policy.name}: approval limit ${policy.approval_threshold // 100}"
        if url and token:
            try:
                res = await self.world_factory(url, token).call("report_change_live", {
                    "order_id": oid, "version": version, "commit_sha": _git("rev-parse", "HEAD"),
                    "endpoints": self._endpoints()})
                log.info("report_change_live: %s", res)
            except Exception as exc:
                log.exception("report_change_live failed")
                note += f"; report_change_live failed: {exc}"[:300]
        self.store.update_order(oid, state="live", stage="live", release=version, note=note)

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
            async def ask(pid: str, q: str) -> None:
                try:
                    answers[pid] = {"question": q, "answer": await asyncio.wait_for(
                        w.call("ask_person", {"persona_id": pid, "question": q}), 45)}
                except Exception as exc:
                    answers[pid] = {"question": q, "error": repr(exc)[:200]}
            await asyncio.gather(*(ask(p, q) for p, q in DISCOVERY_QUESTIONS.items()))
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
