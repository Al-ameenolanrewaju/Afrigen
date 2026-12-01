"""Tests for rebuilt Country GeoIP and Acquisition Source Tracking."""
from unittest.mock import MagicMock, patch
from flask import Request

from app import app
from models import Subscriber, User, WebsiteVisit, db
from services.tracking import (
    _GEO_CACHE,
    get_client_ip,
    get_country_from_ip,
    get_country_from_request,
    resolve_signup_source,
)


def setup_function():
    _GEO_CACHE.clear()
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_get_client_ip_prefers_cdn_headers_and_skips_private_hops():
    with app.test_request_context(
        "/",
        headers={
            "X-Forwarded-For": "10.0.0.1, 197.210.70.12, 172.16.0.5",
            "CF-Connecting-IP": "105.112.40.8",
        },
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    ) as ctx:
        from flask import request
        assert get_client_ip(request) == "105.112.40.8"

    with app.test_request_context(
        "/",
        headers={"X-Forwarded-For": "127.0.0.1, 192.168.1.5, 41.58.100.2"},
        environ_base={"REMOTE_ADDR": "10.0.0.1"},
    ):
        from flask import request
        assert get_client_ip(request) == "41.58.100.2"


def test_get_country_from_request_uses_cdn_header_first():
    with app.test_request_context("/", headers={"CF-IPCountry": "NG"}):
        from flask import request
        assert get_country_from_request(request, allow_network=False) == "Nigeria"

    with app.test_request_context("/", headers={"X-Vercel-IP-Country": "GH"}):
        from flask import request
        assert get_country_from_request(request, allow_network=False) == "Ghana"


def test_get_country_from_ip_cascades_across_providers_and_caches():
    fail_resp = MagicMock(status_code=429)
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"status": "success", "country": "Kenya"}

    with patch("services.tracking.requests.get", side_effect=[fail_resp, ok_resp]) as mock_get:
        country = get_country_from_ip("197.232.1.5", allow_network=True)
        assert country == "Kenya"
        assert mock_get.call_count == 2

        # Second call hits cache without hitting network
        cached_country = get_country_from_ip("197.232.1.5", allow_network=True)
        assert cached_country == "Kenya"
        assert mock_get.call_count == 2


def test_session_preserves_attribution_and_country_across_navigation_to_register():
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    # Land on home page from YouTube Shorts link with Cloudflare country header
    resp = client.get(
        "/?utm_source=youtube_shorts",
        headers={"CF-IPCountry": "NG", "Referer": "https://www.youtube.com/"},
    )
    assert resp.status_code == 200

    # Visit pricing page internally (should keep youtube_shorts attribution, not lose it)
    client.get("/upgrade")

    with patch("routes.auth._email_domain_accepts_mail", return_value=True), \
         patch("routes.auth.send_welcome_email"):
        reg_resp = client.post(
            "/auth/register",
            data={
                "username": "nigeriancreator",
                "email": "creator@gmail.com",
                "password": "password123",
            },
            headers={"CF-IPCountry": "NG", "Referer": "https://afrigen.com.ng/auth/register"},
            follow_redirects=False,
        )
        assert reg_resp.status_code == 302

    with app.app_context():
        user = User.query.filter_by(email="creator@gmail.com").first()
        assert user is not None
        assert user.country == "Nigeria"
        assert user.signup_source == "youtube_shorts"

        sub = Subscriber.query.filter_by(email="creator@gmail.com").first()
        assert sub is not None
        assert sub.newsletter is True

        visit = WebsiteVisit.query.first()
        assert visit is not None
        assert visit.country == "Nigeria"
        assert visit.source == "youtube_shorts"


def test_admin_displays_country_and_source_breakdown(monkeypatch):
    from routes import main as main_routes

    monkeypatch.setattr(main_routes, "is_admin_user", lambda user: True)
    with app.app_context():
        admin = User(
            username="admin_track",
            email="admintrack@afrigen.com",
            password="hash",
            country="Nigeria",
            signup_source="direct",
        )
        creator = User(
            username="ghana_creator",
            email="ghana@afrigen.com",
            password="hash",
            country="Ghana",
            signup_source="tiktok",
        )
        db.session.add_all([admin, creator])
        db.session.commit()
        admin_id = admin.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)
        sess["_fresh"] = True

    resp = client.get("/admin")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Creator Countries" in html
    assert "Nigeria" in html
    assert "Ghana" in html
    assert "Signup Sources" in html
    assert "Tiktok" in html or "tiktok" in html
