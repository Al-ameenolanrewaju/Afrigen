"""Authenticated browser/device Web Push subscription endpoints."""
import re
from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user, login_required

from models import db, PushSubscription

push_notifications_bp = Blueprint("push_notifications", __name__)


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
    subscription = data.get("subscription") or {}
    keys = subscription.get("keys") or {}
    endpoint = subscription.get("endpoint")
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if (
        not isinstance(endpoint, str) or len(endpoint) > 2048
        or not endpoint.startswith("https://")
        or not isinstance(p256dh, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,200}", p256dh)
        or not isinstance(auth, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", auth)
    ):
        return jsonify({"ok": False, "error": "Invalid device subscription."}), 400

    try:
        expiration = subscription.get("expirationTime")
        expiration = int(expiration) if expiration is not None else None
    except (TypeError, ValueError):
        expiration = None

    record = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if record is None:
        record = PushSubscription(endpoint=endpoint, user_id=current_user.id, p256dh=p256dh, auth=auth)
        db.session.add(record)
    else:
        # A browser profile may be signed into a different Afrigen account later.
        record.user_id = current_user.id
        record.p256dh = p256dh
        record.auth = auth
    record.expiration_time = expiration
    db.session.commit()
    return jsonify({"ok": True, "registered": True})


@push_notifications_bp.post("/api/push/unsubscribe")
@login_required
def push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        return jsonify({"ok": False, "error": "Invalid device endpoint."}), 400
    PushSubscription.query.filter_by(user_id=current_user.id, endpoint=endpoint).delete(synchronize_session=False)
    db.session.commit()
    return jsonify({"ok": True})
