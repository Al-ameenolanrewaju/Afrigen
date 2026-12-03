import io
import hmac
import hashlib
import logging
import re
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app import app
from config import ProductionConfig
from models import User, db
from utils.logging_redaction import SensitiveDataFilter, redact_sensitive_data
from utils.validation import contains_script_payload, validate_image_upload


def setup_function():
    with app.app_context():
        db.drop_all()
        db.create_all()


def _login(client, user):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True


def _csrf_token(client):
    resp = client.get("/login")
    match = re.search(rb'name="csrf_token" value="([^"]+)"', resp.data)
    if match:
        return match.group(1).decode()
    resp = client.get("/contact")
    match = re.search(rb'name="csrf_token" value="([^"]+)"', resp.data)
    return match.group(1).decode()


def _create_user(username="user1", email="user1@example.com", plan="free"):
    user = User(username=username, email=email, password="hashed-password", plan=plan, credits=50)
    db.session.add(user)
    db.session.commit()
    return user


def test_admin_and_telegram_diagnostic_routes_require_admin_server_side():
    with app.app_context():
        regular = _create_user("regular", "regular@example.com", plan="director")
        admin = _create_user("superadmin", "oadedamola07@gmail.com", plan="director")
        regular_id = regular.id
        admin_id = admin.id

    client = app.test_client()

    # Unauthenticated requests must be rejected
    assert client.post("/telegram/setup-webhook").status_code in (302, 400, 401, 403)
    assert client.get("/telegram/setup-webhook").status_code in (302, 401, 403, 405)
    assert client.get("/telegram/webhook-info").status_code in (302, 401, 403)
    assert client.get("/drama-studio/admin/usage").status_code in (302, 401, 403)
    assert client.get("/admin/intelligence/").status_code in (302, 401, 403)

    # Regular authenticated user (even on Director tier) must be rejected
    _login(client, db.session.get(User, regular_id) if False else type("U", (), {"id": regular_id})())
    assert client.get("/telegram/webhook-info").status_code in (302, 403)
    assert client.post("/telegram/setup-webhook", headers={"X-CSRFToken": _csrf_token(client)}).status_code in (302, 403)
    assert client.get("/drama-studio/admin/usage").status_code in (302, 403)
    assert client.get("/admin/intelligence/").status_code in (302, 403)

    # State-changing admin routes must not accept GET
    _login(client, type("U", (), {"id": admin_id})())
    for route in (
        f"/admin/grant-free-video/{regular_id}",
        f"/admin/upgrade/{regular_id}",
        f"/admin/downgrade/{regular_id}",
        f"/admin/ban/{regular_id}",
        f"/admin/delete/{regular_id}",
    ):
        assert client.get(route).status_code == 405

    # Admin can access telegram diagnostics and drama admin usage
    with patch("routes.telegram.telegram_bot.get_webhook_info", return_value={"ok": True}):
        info_resp = client.get("/telegram/webhook-info")
        assert info_resp.status_code == 200
        assert info_resp.get_json()["ok"] is True

    usage_resp = client.get("/drama-studio/admin/usage")
    assert usage_resp.status_code == 200


def test_admin_cannot_ban_or_delete_self_or_other_admin():
    with app.app_context():
        admin1 = _create_user("admin1", "oadedamola07@gmail.com", plan="pro")
        admin2 = _create_user("admin2", "adedamola07@gmail.com", plan="pro")
        admin1_id, admin2_id = admin1.id, admin2.id

    client = app.test_client()
    _login(client, type("U", (), {"id": admin1_id})())
    token = _csrf_token(client)

    client.post(f"/admin/ban/{admin1_id}", data={"csrf_token": token})
    client.post(f"/admin/delete/{admin2_id}", data={"csrf_token": token})

    with app.app_context():
        assert db.session.get(User, admin1_id).plan != "banned"
        assert db.session.get(User, admin2_id) is not None


def test_api_endpoints_verify_auth_on_server():
    client = app.test_client()
    for method, path in (
        ("GET", "/api/brands"),
        ("POST", "/api/brands"),
        ("GET", "/api/notifications"),
        ("GET", "/api/automations"),
        ("POST", "/api/copilot"),
        ("GET", "/api/publishing/accounts"),
        ("POST", "/api/publishing/publish"),
        ("GET", "/api/campaigns/"),
        ("POST", "/api/campaigns/"),
    ):
        resp = client.open(path, method=method, json={"name": "test"})
        assert resp.status_code in (302, 400, 401, 403)


def test_script_payloads_blocked_in_text_fields():
    assert contains_script_payload("<script>alert(1)</script>")
    assert contains_script_payload('<img src=x onerror="alert(1)">')
    assert contains_script_payload("javascript:alert(document.cookie)")

    with app.app_context():
        user = _create_user("creator", "creator@example.com", plan="creator")
        user_id = user.id

    client = app.test_client()
    _login(client, type("U", (), {"id": user_id})())
    token = _csrf_token(client)

    # API JSON endpoints
    assert client.post(
        "/refine-prompt",
        json={"prompt": "<script>alert(1)</script>", "style": "cinematic"},
    ).status_code == 400
    assert client.post(
        "/api/brands",
        json={"name": "<script>alert(1)</script>"},
        headers={"X-CSRFToken": token},
    ).status_code == 400
    assert client.post(
        "/api/campaigns/",
        json={"business_goal": "<img src=x onerror=alert(1)>"},
        headers={"X-CSRFToken": token},
    ).status_code == 400
    assert client.post(
        "/api/copilot",
        json={"message": "<script>evil()</script>"},
        headers={"X-CSRFToken": token},
    ).status_code == 400

    # Form endpoints
    contact_resp = client.post(
        "/contact",
        data={
            "csrf_token": token,
            "name": "<script>alert(1)</script>",
            "email": "user@example.com",
            "message": "Hello",
        },
        follow_redirects=True,
    )
    assert b"disallowed script" in contact_resp.data


def test_image_upload_validation_limits_types_and_sizes():
    from werkzeug.datastructures import FileStorage

    # Disguised HTML with .png extension
    fake_png = FileStorage(
        stream=io.BytesIO(b"<html><script>alert(1)</script></html>"),
        filename="evil.png",
        content_type="image/png",
    )
    ok, err = validate_image_upload(fake_png)
    assert not ok

    # Disallowed extension
    svg = FileStorage(
        stream=io.BytesIO(b"<svg></svg>"),
        filename="icon.svg",
        content_type="image/svg+xml",
    )
    ok, err = validate_image_upload(svg)
    assert not ok

    # Valid PNG within size limit
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(10, 20, 30)).save(buf, format="PNG")
    buf.seek(0)
    valid_png = FileStorage(stream=buf, filename="photo.png", content_type="image/png")
    ok, ext = validate_image_upload(valid_png, max_bytes=1024 * 1024)
    assert ok and ext == "png"

    # Oversized PNG rejected
    buf.seek(0)
    oversized = FileStorage(stream=buf, filename="photo.png", content_type="image/png")
    ok, err = validate_image_upload(oversized, max_bytes=10)
    assert not ok and "too large" in err.lower()


def test_webhook_signatures_reject_missing_secret_and_bad_signatures():
    client = app.test_client()

    # Paystack webhook must fail when PAYSTACK_SECRET_KEY is empty (even if signature matches empty HMAC)
    body = b'{"event":"charge.success","data":{}}'
    empty_sig = hmac.new(b"", body, hashlib.sha512).hexdigest()
    with patch.dict("os.environ", {"PAYSTACK_SECRET_KEY": ""}):
        resp = client.post(
            "/payment/webhook",
            data=body,
            headers={"x-paystack-signature": empty_sig, "Content-Type": "application/json"},
        )
        assert resp.status_code == 400

    # Fal webhook must reject missing/bad token
    assert client.post("/fal/webhook", json={"request_id": "abc"}).status_code == 403
    assert client.post("/fal/webhook?client_request_id=abc&token=wrong", json={"request_id": "abc"}).status_code == 403

    # Telegram webhook must reject missing secret when not in TESTING mode
    old_testing = app.config.get("TESTING")
    app.config["TESTING"] = False
    try:
        with patch.dict("os.environ", {"TELEGRAM_WEBHOOK_SECRET": ""}):
            resp = client.post("/telegram/webhook", json={"update_id": 1})
            assert resp.status_code == 403
    finally:
        app.config["TESTING"] = old_testing


def test_production_config_cors_security_headers_and_log_redaction():
    assert ProductionConfig.DEBUG is False
    assert ProductionConfig.PROPAGATE_EXCEPTIONS is False
    assert ProductionConfig.SESSION_COOKIE_SECURE is True
    assert ProductionConfig.REMEMBER_COOKIE_SECURE is True

    # Log redaction strips emails, tokens, and passwords
    sample = "Failed for alice@example.com password=mysecretpass Bearer eyJhbGciOiJIUzI1NiJ9.payload123.sig456789 ?token=secret123"
    cleaned = redact_sensitive_data(sample)
    assert "alice@example.com" not in cleaned
    assert "mysecretpass" not in cleaned
    assert "payload123" not in cleaned
    assert "secret123" not in cleaned

    record = logging.LogRecord("test", logging.INFO, "", 0, "User %s token=%s", ("bob@example.com", "abc123456"), None)
    assert SensitiveDataFilter().filter(record) is True
    assert "bob@example.com" not in record.msg
    assert "abc123456" not in record.msg

    # Security headers and CORS allowlist
    client = app.test_client()
    resp = client.get("/api/v1/status", headers={"Origin": "https://evil.example.com"})
    assert resp.status_code == 200
    assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Permitted-Cross-Domain-Policies") == "none"
    assert resp.headers.get("Cross-Origin-Resource-Policy") == "same-origin"
    assert "Access-Control-Allow-Origin" not in resp.headers

    preflight_bad = client.open("/api/v1/status", method="OPTIONS", headers={"Origin": "https://evil.example.com"})
    assert preflight_bad.status_code == 403

    preflight_good = client.open("/api/v1/status", method="OPTIONS", headers={"Origin": "https://afrigen.com.ng"})
    assert preflight_good.status_code == 200
    assert preflight_good.headers.get("Access-Control-Allow-Origin") == "https://afrigen.com.ng"


def test_supabase_rls_covers_every_database_table():
    tables = set()
    for fn in ("models.py", "monitoring_models.py"):
        content = Path(fn).read_text(encoding="utf-8")
        tables.update(re.findall(r'__tablename__\s*=\s*[\'"]([a-zA-Z0-9_]+)[\'"]', content))

    rls_sql = Path("supabase_rls_policies.sql").read_text(encoding="utf-8")
    migration_py = Path("migrations/versions/a1b2c3d4e5f7_enable_supabase_rls.py").read_text(encoding="utf-8")

    for table in sorted(tables):
        assert f"'{table}'" in rls_sql, f"{table} missing from supabase_rls_policies.sql"
        assert f'"{table}"' in migration_py, f"{table} missing from RLS migration"
