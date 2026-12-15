"""The front door: an MCP server over Streamable HTTP that implements Factory contract v1.

Tools: describe, submit_order, order_status, deliver.

Every call from Sim Hours is signed (Standard Webhooks). `SignedCalls` checks the
signature before the MCP layer sees the request, and answers a repeated
webhook-id with the first response instead of running it again.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any, Literal, NotRequired, TypedDict

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from harness.config import Settings
from harness.products import Factory
from harness.signing import SignatureError, verify
from harness.world import WorldError
from harness.store import Store

log = logging.getLogger(__name__)

MCP_PATH = "/mcp"


# ---- tool outputs (TypedDicts so optional fields are left out, not null) ------


class DescribeResult(TypedDict):
    contract_version: str
    name: str
    version: str
    repo_url: NotRequired[str]
    harnesses: NotRequired[list[str]]
    models: NotRequired[list[str]]


class SubmitOrderResult(TypedDict):
    accepted: bool
    product_id: NotRequired[str]
    message: NotRequired[str]


OrderState = Literal["queued", "discovering", "building", "testing", "deploying", "live", "failed"]


class OrderStatusResult(TypedDict):
    state: OrderState
    stage: NotRequired[str]
    note: NotRequired[str]
    release: NotRequired[str]


class DeliverResult(TypedDict):
    request_id: str
    status: Literal["handled", "deferred", "rejected"]
    served_by_version: NotRequired[str]
    summary: NotRequired[str]


def _clip(text: str, limit: int = 2000) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---- the MCP server -----------------------------------------------------------


def build_server(cfg: Settings, store: Store, factory: Factory) -> MCPServer:
    server = MCPServer(
        name=cfg.harness_name,
        version=cfg.harness_version,
        instructions="Factory contract v1 front door.",
    )
    request_locks: dict[str, asyncio.Lock] = {}
    background: set[asyncio.Task] = set()

    @server.tool()
    async def describe() -> DescribeResult:
        """Health check: the contract version and this harness's name and version."""
        result: DescribeResult = {
            "contract_version": "1",
            "name": cfg.harness_name,
            "version": cfg.harness_version,
            "harnesses": ["halden-refund-desk"],
            "models": [],
        }
        if cfg.repo_url:
            result["repo_url"] = cfg.repo_url
        return result

    @server.tool()
    async def submit_order(
        order_id: str,
        kind: Literal["new_product", "change"],
        run_id: str | None = None,
        product_id: str | None = None,
        client_name: str | None = None,
        request_text: str | None = None,
        world: dict[str, Any] | None = None,
        virtual_now: str | None = None,
        model_gateway: dict[str, Any] | None = None,
    ) -> SubmitOrderResult:
        """Take an order (a new product or a change to one) and work on it in the background.

        The same order_id twice is one order.
        """
        if kind == "change" and not product_id:
            return {"accepted": False, "message": "a change order needs product_id"}
        # Identity is (run_id, order_id): Sim Hours reuses order ids from run to run. A change
        # order belongs to the product its own run built.
        pid = store.product_for_run(product_id, run_id) if product_id else None
        row, created = store.insert_order_if_new({
            "order_id": order_id, "run_id": run_id, "kind": kind, "product_id": pid,
            "client_name": client_name, "request_text": request_text,
            "world": world, "virtual_now": virtual_now,
        })
        if created:
            factory.start(row["order_id"])
            log.info("order %s accepted (%s, product %s, run %s)", order_id, kind,
                     row["product_id"], run_id)
        return {
            "accepted": True,
            "product_id": row["product_id"],
            # A repeat must give exactly the first answer (contract rule "idempotent").
            "message": "order accepted",
        }

    @server.tool()
    async def order_status(order_id: str) -> OrderStatusResult:
        """Where an order stands: queued, discovering, building, testing, deploying, live or failed."""
        row = store.get_order_by_external(order_id)
        if row is None:
            return {"state": "failed", "note": f"unknown order_id {order_id}"}
        result: OrderStatusResult = {"state": row["state"]}
        for key in ("stage", "note", "release"):
            if row.get(key):
                result[key] = row[key]
        return result

    @server.tool()
    async def deliver(
        product_id: str,
        request_id: str,
        kind: str,
        virtual_now: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> DeliverResult:
        """Pass one live request to the product's live version.

        The same request_id twice returns the first result and changes nothing.
        """
        factory.ensure_background()
        cached = store.get_delivery(request_id, product_id)
        if cached is not None:
            return cached

        lock_key = f"{product_id}|{request_id}"
        lock = request_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            cached = store.get_delivery(request_id, product_id)
            if cached is not None:
                return cached

            version = store.live_version(product_id)
            if version is None:
                result: DeliverResult = {
                    "request_id": request_id,
                    "status": "rejected",
                    "summary": f"no live version for product {product_id}",
                }
                return store.save_delivery(request_id, product_id, kind, virtual_now or "", result)

            app = factory.app_for(product_id, version)
            delivery = {
                "product_id": product_id, "request_id": request_id, "kind": kind,
                "virtual_now": virtual_now, "payload": payload or {},
            }
            work = asyncio.ensure_future(_with_retries(app, delivery, pause_s=cfg.delivery_retry_pause_s))
            background.add(work)
            work.add_done_callback(background.discard)
            try:
                answer = await asyncio.wait_for(asyncio.shield(work), cfg.deliver_timeout_s)
                status = answer.get("status", "handled")
                summary = answer.get("summary", "")
            except TimeoutError:
                # The app keeps working (e.g. through a service outage); finish later.
                status, summary = "deferred", "accepted; still being processed"

            result = {
                "request_id": request_id,
                "status": status,
                "served_by_version": version,
                "summary": _clip(summary),
            }
            saved = store.save_delivery(request_id, product_id, kind, virtual_now or "", result)
        request_locks.pop(lock_key, None)
        return saved

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": cfg.harness_version})

    @server.custom_route("/webhooks", methods=["POST"])
    async def webhooks(request: Request) -> JSONResponse:
        """approval.decided and refund.settled from Sim Hours, signed with world.webhook_secret."""
        body = await request.body()
        secrets = factory.webhook_secrets()
        if not secrets:
            return JSONResponse({"error": "no run is open"}, status_code=503)
        headers = {k.lower(): v for k, v in request.headers.items()}
        webhook_id, run_products, scope, error = "", [], "", None
        for secret, products in secrets:          # the run whose secret signed it owns the event
            try:
                webhook_id = verify(secret, headers, body)
                run_products = products
                scope = hashlib.sha256(secret.encode()).hexdigest()[:16]
                break
            except SignatureError as exc:
                error = error or exc
        if not scope:
            log.warning("rejected webhook: %s", error)
            return JSONResponse({"error": str(error)}, status_code=401)
        try:
            event = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "body is not JSON"}, status_code=400)
        type_ = str(event.get("type", ""))
        data = event.get("data") or {}
        if not store.record_webhook(webhook_id, type_, data, scope):
            return JSONResponse({"ok": True, "duplicate": True})
        factory.ensure_background()
        # Answer within 10 s: act in the background. Acting is idempotent per approval.
        task = asyncio.ensure_future(factory.on_webhook(type_, data, run_products))
        background.add(task)
        task.add_done_callback(background.discard)
        return JSONResponse({"ok": True})

    return server


async def _with_retries(app, delivery: dict[str, Any], attempts: int = 8,
                        pause_s: float = 10.0) -> dict[str, Any]:
    """Run the app; on a passing service error, run it again (side effects are idempotent)."""
    for attempt in range(1, attempts + 1):
        try:
            return await app(delivery)
        except WorldError as exc:
            if not exc.retryable or attempt == attempts:
                log.error("deliver %s failed: %s", delivery.get("request_id"), exc)
                return {"status": "deferred",
                        "summary": _clip(f"could not finish: {exc.code}: {exc.message}")}
            log.warning("deliver %s: %s, retrying in %ss", delivery.get("request_id"), exc.code,
                        pause_s)
            await asyncio.sleep(pause_s)
    raise AssertionError("unreachable")


# ---- signature check and replay of repeated calls -----------------------------


class SignedCalls:
    """ASGI middleware for the MCP path.

    - Rejects a call whose signature or timestamp is wrong (401).
    - Answers a repeated webhook-id with the stored first response.
    """

    def __init__(self, app: ASGIApp, secret: str, store: Store, path: str = MCP_PATH):
        self.app = app
        self.secret = secret
        self.store = store
        self.path = path
        self._locks: dict[str, asyncio.Lock] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or not self.secret
            or scope.get("method") != "POST"
            or not scope["path"].rstrip("/") == self.path
        ):
            await self.app(scope, receive, send)
            return

        body = await _read_body(receive)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        try:
            webhook_id = verify(self.secret, headers, body)
        except SignatureError as exc:
            log.warning("rejected unsigned or badly signed call: %s", exc)
            await _send_json(send, 401, {"error": {"code": "bad_signature", "message": str(exc)}})
            return

        lock = self._locks.setdefault(webhook_id, asyncio.Lock())
        async with lock:
            stored = self.store.get_signed_response(webhook_id)
            if stored is not None:
                status, hdrs, data = stored
                log.info("replaying stored response for webhook-id %s", webhook_id)
                await send({"type": "http.response.start", "status": status,
                            "headers": [(k.encode(), v.encode()) for k, v in hdrs]})
                await send({"type": "http.response.body", "body": data})
                return

            captured: dict[str, Any] = {"status": 500, "headers": [], "body": bytearray()}

            async def capture(message: Message) -> None:
                if message["type"] == "http.response.start":
                    captured["status"] = message["status"]
                    captured["headers"] = [
                        [k.decode(), v.decode()] for k, v in message.get("headers", [])
                    ]
                elif message["type"] == "http.response.body":
                    captured["body"] += message.get("body", b"")
                    if not message.get("more_body", False) and captured["status"] < 500:
                        self.store.save_signed_response(
                            webhook_id, captured["status"], captured["headers"],
                            bytes(captured["body"]),
                        )
                await send(message)

            await self.app(scope, _replay(body, receive), capture)
        self._locks.pop(webhook_id, None)


async def _read_body(receive: Receive) -> bytes:
    chunks = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _replay(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def inner() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return inner


async def _send_json(send: Send, status: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})


# ---- the ASGI app -------------------------------------------------------------


def create_app(cfg: Settings | None = None, store: Store | None = None,
               world_factory=None) -> ASGIApp:
    from harness.config import settings as default_settings

    cfg = cfg or default_settings
    store = store or Store(cfg.db_path)
    factory = Factory(store, cfg, world_factory)
    server = build_server(cfg, store, factory)
    starlette_app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,   # each signed POST stands alone
        json_response=True,    # plain JSON answers, so a response can be stored and replayed
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    if not cfg.frontdoor_signing_secret:
        log.warning("FRONTDOOR_SIGNING_SECRET is empty: calls are NOT signature-checked")
    app = SignedCalls(starlette_app, cfg.frontdoor_signing_secret, store)
    # Expose internals for tests and for plugging in the real app later.
    app.store = store  # type: ignore[attr-defined]
    app.factory = factory  # type: ignore[attr-defined]
    app.inner = starlette_app  # type: ignore[attr-defined]
    return app
