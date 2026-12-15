"""Factory contract v1 front door, exercised the way Sim Hours calls it:
signed JSON-RPC POSTs to /mcp over Streamable HTTP."""

from __future__ import annotations

import base64
import itertools
import json
import time
import uuid

import pytest
from starlette.testclient import TestClient

from harness.config import Settings
from harness.frontdoor import create_app
from harness.signing import sign
from harness.store import Store

from tests.fakeworld import FakeWorld

SECRET = "whsec_" + base64.b64encode(b"test-secret-key-0123456789abcdef").decode()
WORLD_WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"world-webhook-secret-0123456789a").decode()
_ids = itertools.count(1)


@pytest.fixture
def fake():
    return FakeWorld()


@pytest.fixture
def client(tmp_path, fake):
    cfg = Settings(frontdoor_signing_secret=SECRET, db_path=str(tmp_path / "h.db"),
                   public_base_url="https://frontdoor.example", approval_poll_s=3600,
                   delivery_retry_pause_s=0.05, _env_file=None)
    app = create_app(cfg, Store(tmp_path / "h.db"), world_factory=lambda url, token: fake)
    with TestClient(app, base_url="https://frontdoor.example") as c:
        c.app_state = app
        c.fake = fake
        yield c


def post(client, message: dict, *, webhook_id: str | None = None, secret: str = SECRET,
         timestamp: int | None = None, signature: str | None = None):
    body = json.dumps(message).encode()
    wid = webhook_id or f"msg_{uuid.uuid4().hex}"
    ts = int(time.time()) if timestamp is None else timestamp
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "webhook-id": wid,
        "webhook-timestamp": str(ts),
        "webhook-signature": signature or sign(secret, wid, ts, body),
    }
    return client.post("/mcp", content=body, headers=headers)


def rpc(method: str, params: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params or {}}


def call(client, tool: str, args: dict | None = None, **kw) -> dict:
    resp = post(client, rpc("tools/call", {"name": tool, "arguments": args or {}}), **kw)
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


def order_args(order_id="ord-1", kind="new_product", **extra):
    return {
        "order_id": order_id, "run_id": "run-1", "kind": kind,
        "client_name": "Halden Trail", "request_text": "Build a refund desk.",
        "world": {"mcp_url": "https://sim.example/mcp", "factory_token": "f", "app_token": "a",
                  "webhook_secret": WORLD_WEBHOOK_SECRET, "inbound_url": "https://sim.example/in",
                  "inbound_secret": "whsec_y", "expires_at": "2026-12-16T00:00:00Z"},
        "virtual_now": "2026-12-13T18:00:00-05:00",
        **extra,
    }


def wait_live(client, order_id, timeout=5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = call(client, "order_status", {"order_id": order_id})
        if status["state"] in ("live", "failed"):
            return status
        time.sleep(0.05)
    raise AssertionError(f"order {order_id} not live: {status}")


# ---- tools are listed --------------------------------------------------------

def test_lists_the_four_contract_tools(client):
    resp = post(client, rpc("tools/list"))
    assert resp.status_code == 200, resp.text
    tools = {t["name"]: t for t in resp.json()["result"]["tools"]}
    assert {"describe", "submit_order", "order_status", "deliver"} <= set(tools)
    for tool in tools.values():
        assert "outputSchema" in tool


# ---- health ------------------------------------------------------------------

def test_describe_is_fast_and_reports_contract_1(client):
    start = time.time()
    out = call(client, "describe")
    assert time.time() - start < 5
    assert out["contract_version"] == "1"
    assert out["name"] and out["version"]


# ---- signature ---------------------------------------------------------------

def test_rejects_bad_signature(client):
    resp = post(client, rpc("tools/call", {"name": "describe", "arguments": {}}),
                signature="v1," + base64.b64encode(b"x" * 32).decode())
    assert resp.status_code == 401


def test_rejects_wrong_secret(client):
    other = "whsec_" + base64.b64encode(b"another-secret-key-0123456789ab").decode()
    resp = post(client, rpc("tools/call", {"name": "describe", "arguments": {}}), secret=other)
    assert resp.status_code == 401


def test_rejects_stale_timestamp(client):
    resp = post(client, rpc("tools/call", {"name": "describe", "arguments": {}}),
                timestamp=int(time.time()) - 6 * 60)
    assert resp.status_code == 401


def test_rejects_missing_headers(client):
    resp = client.post("/mcp", json=rpc("tools/list"),
                       headers={"accept": "application/json, text/event-stream"})
    assert resp.status_code == 401


# ---- orders ------------------------------------------------------------------

def test_submit_order_answers_fast_and_goes_live(client):
    start = time.time()
    out = call(client, "submit_order", order_args())
    assert time.time() - start < 10
    assert out["accepted"] is True
    assert out["product_id"] == "ord-1"
    status = wait_live(client, "ord-1")
    assert status["state"] == "live"
    assert status["release"] == "1.0.0"


def test_same_order_id_twice_is_one_order(client):
    first = call(client, "submit_order", order_args())
    second = call(client, "submit_order", order_args())
    assert first["accepted"] is True
    assert second == first


def test_retried_webhook_id_replays_first_response(client):
    msg = rpc("tools/call", {"name": "submit_order", "arguments": order_args("ord-r")})
    a = post(client, msg, webhook_id="msg_retry_1")
    b = post(client, msg, webhook_id="msg_retry_1")
    assert a.status_code == b.status_code == 200
    assert a.content == b.content


def test_unknown_order_status(client):
    out = call(client, "order_status", {"order_id": "nope"})
    assert out["state"] == "failed"


def test_order_ignores_extra_fields(client):
    out = call(client, "submit_order", order_args("ord-x", model_gateway=None, surprise=1))
    assert out["accepted"] is True


# ---- deliveries --------------------------------------------------------------

def deliver_args(request_id="req-1", product_id="ord-1"):
    return {"product_id": product_id, "request_id": request_id, "kind": "ticket.created",
            "virtual_now": "2026-12-14T09:00:00-05:00",
            "payload": {"ticket_id": "T-1", "order_id": "HT-1001"}}


def test_deliver_goes_to_live_version(client):
    call(client, "submit_order", order_args())
    wait_live(client, "ord-1")
    out = call(client, "deliver", deliver_args())
    assert out["request_id"] == "req-1"
    assert out["status"] in ("handled", "deferred", "rejected")
    assert out["served_by_version"] == "1.0.0"
    assert len(out.get("summary", "")) <= 2000


def test_same_request_id_twice_returns_first_result_and_acts_once(client):
    call(client, "submit_order", order_args())
    wait_live(client, "ord-1")
    calls = []

    async def counting_app(delivery):
        calls.append(delivery["request_id"])
        return {"status": "handled", "summary": f"call {len(calls)}"}

    client.app_state.factory.register_app("ord-1", "1.0.0", counting_app)
    first = call(client, "deliver", deliver_args("req-dup"))
    second = call(client, "deliver", deliver_args("req-dup"))
    assert first == second
    assert calls == ["req-dup"]


def test_deliver_to_unknown_product_is_rejected(client):
    out = call(client, "deliver", deliver_args("req-u", product_id="no-such-product"))
    assert out["status"] == "rejected"


# ---- change orders -----------------------------------------------------------

def test_change_order_switches_live_version(client):
    call(client, "submit_order", order_args())
    wait_live(client, "ord-1")
    before = call(client, "deliver", deliver_args("req-before"))
    assert before["served_by_version"] == "1.0.0"

    out = call(client, "submit_order", order_args("chg-1", kind="change", product_id="ord-1"))
    assert out["accepted"] is True and out["product_id"] == "ord-1"
    status = wait_live(client, "chg-1")
    assert status["release"] == "1.1.0"

    after = call(client, "deliver", deliver_args("req-after"))
    assert after["served_by_version"] == "1.1.0"
    # An earlier request repeated after the switch still returns its first answer.
    assert call(client, "deliver", deliver_args("req-before")) == before


def test_change_without_product_id_is_not_accepted(client):
    out = call(client, "submit_order", order_args("chg-2", kind="change"))
    assert out["accepted"] is False
