"""Responsive UI structure & CSS integrity tests for Hybrid Educational Video Editor."""
from bs4 import BeautifulSoup

from app import app
from models import User, db
from services.edu_editor import create_edu_project_from_script


SAMPLE = """Course: Biology
Lesson: Cell Structure
SCENE 1 — Cell Membrane
Visual Direction: Cross-section diagram of a cell membrane.
On-Screen Callout: Selective Permeability
[Voiceover - English (EN)]: "The cell membrane regulates what enters and leaves the cell."
"""


def setup_function():
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_hybrid_editor_renders_desktop_tablet_mobile_controls():
    with app.app_context():
        director = User(username="ui_dir", email="uidir@afrigen.com", password="x", plan="director", credits=50)
        db.session.add(director)
        db.session.commit()
        proj = create_edu_project_from_script(director.id, SAMPLE, language_mode="both")
        uid, pid = director.id, proj.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(uid)
        sess["_fresh"] = True

    resp = client.get(f"/movie-studio/educational-editor/{pid}")
    assert resp.status_code == 200
    soup = BeautifulSoup(resp.data, "html.parser")

    # Core Hybrid Editor panels & controls
    for selector in (
        "#eeProjectTitle",
        "#eeSaveIndicator",
        "#eeSaveManualBtn",
        "#eeVersionsBtn",
        "#eeApproveBtn",
        "#eeProduceBtn",
        "#eeStoryboardList",
        "#eeAddSceneBtn",
        "#eeModeSceneBtn",
        "#eeModeFullBtn",
        "#eePlayPauseBtn",
        "#eeFullscreenPreviewBtn",
        "#eePreviewStage",
        "#eePreviewSubtitle",
        "#eeSceneVoEn",
        "#eeSceneVoPcm",
        "#eeRegenVoEnBtn",
        "#eeRegenVoPcmBtn",
        "#eeSubtitleCuesList",
        "#eeTimelineCanvas",
        "#eeTrackVideo",
        "#eeTrackOverlays",
        "#eeTrackNarration",
        "#eeTrackMusic",
        "#eeTrackSubtitles",
        "#eeTrackTransitions",
        "#eeMediaModal",
        ".ee-mobile-nav",
        "#eeInitialState",
    ):
        assert soup.select_one(selector) is not None, f"Missing selector: {selector}"

    css_resp = client.get("/static/css/edu-editor.css")
    assert css_resp.status_code == 200
    css_text = css_resp.get_data(as_text=True)
    assert "overflow-x: clip" in css_text
    assert "@media (max-width: 1199px)" in css_text
    assert "@media (max-width: 767.98px)" in css_text
    assert "scroll-snap-type: x mandatory" in css_text
