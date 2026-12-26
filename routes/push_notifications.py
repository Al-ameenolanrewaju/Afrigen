"""Authenticated browser/device Web Push subscription endpoints."""
import base64
import binascii
import math
import re
from urllib.parse import urlsplit

from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from models import db, PushSubscription

push_notifications_bp = Blueprint("push_notifications", __name__)

_ALLOWED_PUSH_HOSTS = {
    "fcm.googleapis.com",
    "web.push.apple.com",
    "updates.push.services.mozilla.com",
    "push.services.mozilla.com",
}
_BASE64URL = re.compile(r"^[A-Za-z0-9_-]+$")


def _decode_base64url(value):
    if not isinstance(value, str) or not _BASE64URL.fullmatch(value):
        return None
    try:
        padded = value + ("=" * ((4 - len(value) % 4) % 4))
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, binascii.Error):
        return None


def _valid_push_endpoint(endpoint):
    if not isinstance(endpoint, str) or not 1 <= len(endpoint) <= 2048:
        return False
    try:
        parsed = urlsplit(endpoint)
        host = (parsed.hostname or "").lower().rstrip(".")
        return (
            parsed.scheme == "https"
            and bool(host)
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
            and (host in _ALLOWED_PUSH_HOSTS or host.endswith(".notify.windows.com"))
            and bool(parsed.path)
        )
    except ValueError:
        return False


def _validate_subscription(subscription):
    if not isinstance(subscription, dict):
        return None
    keys = subscription.get("keys")
    if not isinstance(keys, dict):
        return None
    endpoint = subscription.get("endpoint")
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    public_key_bytes = _decode_base64url(p256dh)
    auth_bytes = _decode_base64url(auth)
    if (
        not _valid_push_endpoint(endpoint)
        or public_key_bytes is None
        or len(public_key_bytes) != 65
        or public_key_bytes[0] != 4
        or auth_bytes is None
        or len(auth_bytes) != 16
    ):
        return None

    expiration = subscription.get("expirationTime")
    if expiration is not None:
        if isinstance(expiration, bool) or not isinstance(expiration, (int, float)) or not math.isfinite(expiration):
            expiration = None
        else:
            expiration = int(expiration)
            if expiration < 0 or expiration > 4102444800000:
                expiration = None
    return {
        "endpoint": endpoint,
        "p256dh": p256dh,
        "auth": auth,
        "expiration_time": expiration,
    }


def _vapid_public_key():
    return (current_app.config.get("VAPID_PUBLIC_KEY") or __import__("os").environ.get("VAPID_PUBLIC_KEY") or "").strip()


@push_notifications_bp.get("/api/push/vapid-public-key")
@login_required
def push_vapid_public_key():
    key = _vapid_public_key()
    if not key:
        return jsonify({"ok": False, "enabled": False, "error": "Phone notifications are not configured yet."}), 503
    return jsonify({"ok": True, "enabled": True, "publicKey": key})


@push_notifications_bp.post("/api/push/subscribe")
@login_required
def push_subscribe():
    data = request.get_json(silent=True) or {}
    validated = _validate_subscription(data.get("subscription"))
    if validated is None:
        return jsonify({"ok": False, "error": "Invalid device subscription."}), 400

    record = PushSubscription.query.filter_by(endpoint=validated["endpoint"]).first()
    if record is None:
        record = PushSubscription(
            endpoint=validated["endpoint"],
            user_id=current_user.id,
            p256dh=validated["p256dh"],
            auth=validated["auth"],
        )
        db.session.add(record)
    else:
        # A browser profile may be signed into a different Afrigen account later.
        # Reassignment ensures this endpoint can only belong to its current account.
        record.user_id = current_user.id
        record.p256dh = validated["p256dh"]
        record.auth = validated["auth"]
    record.expiration_time = validated["expiration_time"]
    db.session.commit()
    return jsonify({"ok": True, "registered": True})


@push_notifications_bp.post("/api/push/unsubscribe")
@login_required
def push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    if not _valid_push_endpoint(endpoint):
        return jsonify({"ok": False, "error": "Invalid device endpoint."}), 400
    PushSubscription.query.filter_by(user_id=current_user.id, endpoint=endpoint).delete(synchronize_session=False)
    db.session.commit()
    return jsonify({"ok": True})
