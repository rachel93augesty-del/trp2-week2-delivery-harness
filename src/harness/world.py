"""Client for the Sim Hours world's MCP server (world.mcp_url).

The factory token reaches the brief, the people, the practice copy of the services
and mark_build_complete / report_change_live. The app token reaches the live copy
of the services during the shift. Tokens come from submit_order and are never logged.

Each call opens a short MCP session (initialize, tools/call). That costs a round
trip but survives restarts, dropped connections and concurrent callers with no
shared session state. Calls are retried on transport errors and 5xx answers;
every call that changes something carries an idempotency_key, so a retry is safe.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Any, Protocol

log = logging.getLogger(__name__)

RETRYABLE_CODES = {
    "unavailable", "service_unavailable", "temporarily_unavailable", "timeout",
    "rate_limited", "internal_error", "upstream_error", "503", "502", "504", "500",
}


class WorldError(Exception):
    def __init__(self, tool: str, code: str, message: str, retryable: bool = False):
        super().__init__(f"{tool}: {code}: {message}")
        self.tool = tool
        self.code = code
        self.message = message
        self.retryable = retryable


class World(Protocol):
    async def call(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]: ...


def _parse_error(tool: str, text: str) -> WorldError:
    code, message = "error", text
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else {}
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("status") or code)
            message = str(err.get("message") or text)
    except (ValueError, TypeError):
        lowered = text.lower()
        for candidate in sorted(RETRYABLE_CODES, key=len, reverse=True):
            if candidate in lowered:
                code = candidate
                break
        else:
            # Business errors usually lead with a snake_case code, e.g. "out_of_stock: ...".
            head = text.strip().split()[0].rstrip(":,.") if text.strip() else ""
            if head and head.replace("_", "").isalnum() and "_" in head:
                code = head
    return WorldError(tool, code, message, retryable=code.lower() in RETRYABLE_CODES)


def unwrap_envelope(tool: str, value: dict[str, Any]) -> dict[str, Any]:
    """Sim Hours wraps answers as {ok, data: {status, replayed, response, tool}, error, grade}.

    Return the nested response; raise WorldError when ok is false or error is set. Any other
    shape is returned unchanged.
    """
    if not isinstance(value.get("ok"), bool) or not ({"data", "error"} & value.keys()):
        return value
    err = value.get("error")
    if value["ok"] is False or err:
        if isinstance(err, str):
            raise _parse_error(tool, err)
        raise _parse_error(tool, json.dumps({"error": err if isinstance(err, dict) else {}}))
    data = value.get("data")
    if isinstance(data, dict) and "response" in data:
        inner = data["response"]
        return inner if isinstance(inner, dict) else {"result": inner}
    return data if isinstance(data, dict) else value


def parse_result(tool: str, result: Any) -> dict[str, Any]:
    """Turn a CallToolResult into a dict, or raise WorldError."""
    texts = [c.text for c in (getattr(result, "content", None) or []) if hasattr(c, "text")]
    if getattr(result, "is_error", None) or getattr(result, "isError", None):
        raise _parse_error(tool, "\n".join(texts) or "tool error")
    structured = getattr(result, "structured_content", None) or getattr(
        result, "structuredContent", None)
    if isinstance(structured, dict):
        return unwrap_envelope(tool, structured)
    for text in texts:
        try:
            value = json.loads(text)
            return unwrap_envelope(tool, value) if isinstance(value, dict) else {"result": value}
        except ValueError:
            continue
    return {"text": "\n".join(texts)}


class McpWorld:
    """Calls the world's tools with one token."""

    def __init__(self, mcp_url: str, token: str, *, attempts: int = 6,
                 base_delay: float = 0.5, max_delay: float = 8.0, call_timeout: float = 30.0):
        self.mcp_url = mcp_url
        self._token = token
        self.attempts = attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.call_timeout = call_timeout

    def __repr__(self) -> str:  # never print the token
        return f"McpWorld({self.mcp_url!r}, token=***)"

    async def _call_once(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        import httpx2
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        http = create_mcp_http_client(
            headers={"Authorization": f"Bearer {self._token}"},
            timeout=httpx2.Timeout(self.call_timeout, read=self.call_timeout),
        )
        async with http:
            async with streamable_http_client(self.mcp_url, http_client=http,
                                              terminate_on_close=False) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, args)
        return parse_result(tool, result)

    async def call(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        delay = self.base_delay
        attempts = 1 if tool == "ask_person" else self.attempts   # each ask costs question budget
        for attempt in range(1, attempts + 1):
            try:
                return await asyncio.wait_for(self._call_once(tool, args), self.call_timeout + 5)
            except WorldError as exc:
                if not exc.retryable or attempt == attempts:
                    raise
                log.warning("%s failed (%s), retry %d", tool, exc.code, attempt)
            except Exception as exc:  # transport errors, timeouts, 5xx
                if attempt == attempts:
                    raise WorldError(tool, "transport", repr(exc)[:300], retryable=True) from exc
                log.warning("%s transport error (%s), retry %d", tool, type(exc).__name__, attempt)
            await asyncio.sleep(min(delay, self.max_delay) * (0.8 + 0.4 * random.random()))
            delay *= 2
        raise AssertionError("unreachable")
