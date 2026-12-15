"""Standard Webhooks signing, as Factory contract v1 uses it.

Every call Sim Hours makes to the front door, and every webhook it sends to the app,
carries three headers:

    webhook-id:        a unique id for this message (a retry keeps the same id)
    webhook-timestamp: unix seconds when it was signed
    webhook-signature: "v1,<base64 HMAC-SHA256 of '<id>.<timestamp>.<raw body>'>"
                       (may hold several space-separated signatures)

The key is the base64 part of the "whsec_..." secret.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

TOLERANCE_SECONDS = 5 * 60


class SignatureError(Exception):
    """The request is not correctly signed; the caller should answer 401."""


def _key(secret: str) -> bytes:
    raw = secret.removeprefix("whsec_")
    try:
        return base64.b64decode(raw)
    except Exception as exc:  # malformed secret is a configuration error
        raise ValueError("signing secret is not valid base64 after 'whsec_'") from exc


def sign(secret: str, msg_id: str, timestamp: int | str, body: bytes) -> str:
    """Return the webhook-signature header value for a message."""
    to_sign = f"{msg_id}.{timestamp}.".encode() + body
    digest = hmac.new(_key(secret), to_sign, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def verify(
    secret: str,
    headers: dict[str, str],
    body: bytes,
    now: float | None = None,
) -> str:
    """Check the signature headers against the raw body.

    Returns the webhook-id on success. Raises SignatureError otherwise.
    `headers` must use lower-case names.
    """
    msg_id = headers.get("webhook-id")
    timestamp = headers.get("webhook-timestamp")
    signature = headers.get("webhook-signature")
    if not msg_id or not timestamp or not signature:
        raise SignatureError("missing webhook-id, webhook-timestamp or webhook-signature")

    try:
        ts = int(timestamp)
    except ValueError as exc:
        raise SignatureError("webhook-timestamp is not an integer") from exc

    now = time.time() if now is None else now
    if abs(now - ts) > TOLERANCE_SECONDS:
        raise SignatureError("webhook-timestamp is more than 5 minutes off")

    try:
        expected = sign(secret, msg_id, ts, body).split(",", 1)[1]
    except ValueError as exc:  # unusable secret: refuse the call rather than crash
        raise SignatureError(str(exc)) from exc
    for candidate in signature.split():
        version, _, value = candidate.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return msg_id
    raise SignatureError("no matching v1 signature")
