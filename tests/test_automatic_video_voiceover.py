import pytest

from app import app
from models import Generation, User, db


def setup_function():
    with app.app_context():
        db.drop_all()
        db.create_all()


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


@pytest.mark.parametrize("plan", ["free", "spark", "creator", "pro", "studio", "director"])
def test_video_generation_always_enables_voiceover(monkeypatch, plan):
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", False)
    with app.app_context():
        user = User(
            username=f"voiceover_{plan}",
            email=f"voiceover-{plan}@example.test",
            password="pw",
            plan=plan,
            credits=100,
            free_video_allowance=1,
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    client = app.test_client()
    _login(client, user_id)

    monkeypatch.setattr("routes.main.refine_prompt", lambda *args, **kwargs: "Refined video prompt")
    monkeypatch.setattr("routes.main._build_t2v_request", lambda *args, **kwargs: ("test-model", {}))
    monkeypatch.setattr("routes.main.video_gate", lambda *args, **kwargs: (True, None, 5))
    monkeypatch.setattr(
        "routes.main.generate_video_async",
        lambda **kwargs: {"success": True, "request_id": f"fal-{plan}"},
    )
    monkeypatch.setattr("routes.main.charge_video", lambda *args, **kwargs: None)
    monkeypatch.setattr("routes.main.estimate_fal_video_cost", lambda *args, **kwargs: 0)

    response = client.post(
        "/generate",
        data={"prompt": "A cinematic sunrise over Lagos", "add_voiceover": ""},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 200
    assert response.json["success"] is True
    with app.app_context():
        generation = Generation.query.filter_by(fal_request_id=f"fal-{plan}").one()
        assert generation.wants_voiceover is True


def test_video_creation_ui_has_no_voiceover_checkbox():
    from pathlib import Path

    template = Path("templates/main/create.html").read_text(encoding="utf-8")
    assert 'id="v_add_voiceover_box"' not in template
    assert 'name="add_voiceover" id="form_video_add_voiceover" value="1"' in template
