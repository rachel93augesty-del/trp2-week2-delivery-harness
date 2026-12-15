import base64

import pytest

from harness.signing import SignatureError, sign, verify

SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()


def headers(msg_id, ts, sig):
    return {"webhook-id": msg_id, "webhook-timestamp": str(ts), "webhook-signature": sig}


def test_round_trip():
    sig = sign(SECRET, "msg_1", 1_700_000_000, b'{"a":1}')
    assert verify(SECRET, headers("msg_1", 1_700_000_000, sig), b'{"a":1}', now=1_700_000_100) == "msg_1"


def test_any_of_several_signatures_matches():
    good = sign(SECRET, "msg_1", 1_700_000_000, b"x")
    assert verify(SECRET, headers("msg_1", 1_700_000_000, f"v1,AAAA {good}"), b"x",
                  now=1_700_000_000) == "msg_1"


def test_body_tampering_fails():
    sig = sign(SECRET, "msg_1", 1_700_000_000, b"x")
    with pytest.raises(SignatureError):
        verify(SECRET, headers("msg_1", 1_700_000_000, sig), b"y", now=1_700_000_000)


def test_timestamp_window_is_five_minutes_both_ways():
    sig = sign(SECRET, "m", 1_700_000_000, b"x")
    verify(SECRET, headers("m", 1_700_000_000, sig), b"x", now=1_700_000_300)
    with pytest.raises(SignatureError):
        verify(SECRET, headers("m", 1_700_000_000, sig), b"x", now=1_700_000_301)
    with pytest.raises(SignatureError):
        verify(SECRET, headers("m", 1_700_000_000, sig), b"x", now=1_699_999_699)


def test_known_standard_webhooks_vector():
    # Test vector from the Standard Webhooks reference libraries.
    secret = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
    body = b'{"test": 2432232314}'
    expected = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
    assert sign(secret, "msg_p5jXN8AQM9LWM0D4loKWxJek", 1614265330, body) == expected
