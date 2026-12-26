"""Ownership and safety tests for per-user phone notification preferences."""
from app import app
from models import db, NotificationPreference, User


def setup_function():
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.create_all()


def _authenticated_client():
    with app.app_context():
        user = User(username="preference_owner", email="preference-owner@example.test", password="pw")
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    return client, user_id


def test_preferences_default_enabled_and_security_is_always_enabled():
    client, _ = _authenticated_client()
    response = client.get("/api/push/preferences")
    assert response.status_code == 200
    preferences = response.get_json()["preferences"]
    assert preferences["account_security"] is True
    assert all(value is True for key, value in preferences.items() if key != "account_security")


def test_user_can_update_only_their_own_configurable_preferences():
    client, user_id = _authenticated_client()
    response = client.put("/api/push/preferences", json={
        "preferences": {"youtube_studio": False, "social_media": False}
    })
    assert response.status_code == 200
    assert response.get_json()["preferences"]["youtube_studio"] is False
    assert response.get_json()["preferences"]["social_media"] is False
    with app.app_context():
        saved = NotificationPreference.query.filter_by(user_id=user_id).one()
        assert saved.youtube_studio is False
        assert saved.social_media is False
        assert saved.account_security is True


def test_security_preference_cannot_be_disabled_or_overridden():
    client, _ = _authenticated_client()
    response = client.put("/api/push/preferences", json={
        "preferences": {"account_security": False}
    })
    assert response.status_code == 400
    assert client.get("/api/push/preferences").get_json()["preferences"]["account_security"] is True


def test_preferences_reject_unknown_fields_and_non_boolean_values():
    client, _ = _authenticated_client()
    unknown = client.put("/api/push/preferences", json={
        "preferences": {"admin_broadcasts": False}
    })
    invalid = client.put("/api/push/preferences", json={
        "preferences": {"social_media": "false"}
    })
    assert unknown.status_code == 400
    assert invalid.status_code == 400


def test_preferences_require_authentication():
    client = app.test_client()
    assert client.get("/api/push/preferences").status_code in (302, 401)
    assert client.put("/api/push/preferences", json={"preferences": {}}).status_code in (302, 401)
