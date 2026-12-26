"""Security tests for browser push subscription payload validation."""
import base64

import pytest

from routes.push_notifications import _validate_subscription, _valid_push_endpoint


def _b64(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _valid_subscription(endpoint="https://fcm.googleapis.com/fcm/send/example"):
    return {
        "endpoint": endpoint,
        "expirationTime": 1893456000000,
        "keys": {
            "p256dh": _b64(b"\x04" + (b"k" * 64)),
            "auth": _b64(b"a" * 16),
        },
    }


def test_accepts_valid_google_push_subscription():
    result = _validate_subscription(_valid_subscription())
    assert result is not None
    assert result["endpoint"].startswith("https://fcm.googleapis.com/")
    assert result["expiration_time"] == 1893456000000


@pytest.mark.parametrize("endpoint", [
    "http://fcm.googleapis.com/fcm/send/example",
    "https://attacker.example/fcm/send/example",
    "https://fcm.googleapis.com.attacker.example/fcm/send/example",
    "https://user:password@fcm.googleapis.com/fcm/send/example",
    "https://fcm.googleapis.com:8443/fcm/send/example",
    "javascript:alert(1)",
])
def test_rejects_untrusted_or_malformed_endpoints(endpoint):
    assert _valid_push_endpoint(endpoint) is False
    assert _validate_subscription(_valid_subscription(endpoint)) is None


def test_accepts_supported_apple_and_mozilla_push_hosts():
    assert _valid_push_endpoint("https://web.push.apple.com/device/token")
    assert _valid_push_endpoint("https://updates.push.services.mozilla.com/wpush/v2/token")


def test_rejects_invalid_ecdh_or_auth_key_lengths():
    subscription = _valid_subscription()
    subscription["keys"]["p256dh"] = _b64(b"k" * 64)
    assert _validate_subscription(subscription) is None

    subscription = _valid_subscription()
    subscription["keys"]["auth"] = _b64(b"a" * 15)
    assert _validate_subscription(subscription) is None


def test_rejects_non_object_subscription_and_keys():
    assert _validate_subscription(None) is None
    assert _validate_subscription({"endpoint": "https://fcm.googleapis.com/x", "keys": []}) is None


def test_invalid_expiration_is_ignored_not_trusted():
    subscription = _valid_subscription()
    subscription["expirationTime"] = float("nan")
    result = _validate_subscription(subscription)
    assert result is not None
    assert result["expiration_time"] is None
