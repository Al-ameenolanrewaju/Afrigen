import pytest

from app import app
from models import User, FacelessYoutubeRenderJob, FoundingUsersOffer, db


@pytest.fixture
def logged_in_client():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        user = User(
            username="faceless_studio_test",
            email="faceless-studio-test@example.test",
            password="test-password",
            plan="creator",
            credits=100,
            youtube_studio_access=True,
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    yield client
    with app.app_context():
        FacelessYoutubeRenderJob.query.filter_by(user_id=user_id).delete()
        User.query.filter_by(email="faceless-studio-test@example.test").delete()
        db.session.commit()


def test_faceless_studio_page_requires_login():
    response = app.test_client().get("/faceless-youtube/")
    assert response.status_code in (302, 401)


def test_faceless_studio_rejects_user_without_entitlement():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        user = User(
            username="faceless_studio_unentitled",
            email="faceless-studio-unentitled@example.test",
            password="test-password",
            plan="creator",
            credits=100,
            youtube_studio_access=False,
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    try:
        assert client.get("/faceless-youtube/").status_code == 403
        assert client.post("/faceless-youtube/script", data={"topic": "Test"}).status_code == 403
        assert client.post("/faceless-youtube/render", data={"script": "Test"}).status_code == 403
    finally:
        with app.app_context():
            User.query.filter_by(email="faceless-studio-unentitled@example.test").delete()
            db.session.commit()


def test_founding_offer_allocates_exactly_100_slots_and_stops_when_exhausted():
    from routes.auth import _allocate_founding_youtube_access

    with app.app_context():
        db.create_all()
        offer = FoundingUsersOffer.query.filter_by(id=1).first()
        if offer is None:
            offer = FoundingUsersOffer(id=1, active=True, remaining_slots=100)
            db.session.add(offer)
        else:
            offer.active = True
            offer.remaining_slots = 100
        users = [
            User(
                username=f"founding_slot_{index}",
                email=f"founding-slot-{index}@example.test",
                password="test-password",
                plan="free",
                credits=5,
                youtube_studio_access=False,
            )
            for index in range(101)
        ]
        db.session.add_all(users)
        db.session.flush()

        for user in users:
            _allocate_founding_youtube_access(user)

        assert sum(user.youtube_studio_access for user in users) == 100
        assert offer.remaining_slots == 0
        db.session.rollback()


def test_founding_offer_pause_preserves_remaining_slots():
    from routes.auth import _allocate_founding_youtube_access

    with app.app_context():
        db.create_all()
        offer = FoundingUsersOffer.query.filter_by(id=1).first()
        if offer is None:
            offer = FoundingUsersOffer(id=1, active=False, remaining_slots=37)
            db.session.add(offer)
        else:
            offer.active = False
            offer.remaining_slots = 37
        paused_user = User(
            username="founding_paused_user",
            email="founding-paused@example.test",
            password="test-password",
            plan="free",
            credits=5,
            youtube_studio_access=False,
        )
        db.session.add(paused_user)
        db.session.flush()
        _allocate_founding_youtube_access(paused_user)
        assert paused_user.youtube_studio_access is False
        assert offer.remaining_slots == 37

        offer.active = True
        resumed_user = User(
            username="founding_resumed_user",
            email="founding-resumed@example.test",
            password="test-password",
            plan="free",
            credits=5,
            youtube_studio_access=False,
        )
        db.session.add(resumed_user)
        db.session.flush()
        _allocate_founding_youtube_access(resumed_user)
        assert resumed_user.youtube_studio_access is True
        assert offer.remaining_slots == 36
        db.session.rollback()


def test_admin_activation_grants_existing_accounts_without_changing_credits_or_plan():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        user = User(
            username="founding_existing_user",
            email="founding-existing@example.test",
            password="test-password",
            plan="free",
            credits=23,
            youtube_studio_access=False,
        )
        admin = User(
            username="founding_admin",
            email="oadedamola07@gmail.com",
            password="test-password",
            plan="free",
            credits=11,
        )
        db.session.add_all([user, admin])
        db.session.commit()
        user_id, admin_id = user.id, admin.id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True
    response = client.post("/admin/founding-users-offer", data={"action": "activate"})
    assert response.status_code == 302
    with app.app_context():
        user = db.session.get(User, user_id)
        offer = FoundingUsersOffer.query.filter_by(id=1).one()
        assert user.youtube_studio_access is True
        assert user.credits == 23
        assert user.plan == "free"
        assert offer.active is True
        assert offer.remaining_slots == 100
        db.session.rollback()


def test_render_short_only_queues_job_for_github_worker(logged_in_client):
    response = logged_in_client.post(
        "/faceless-youtube/render",
        data={
            "script": "A reviewed script about a test topic.",
            "topic": "Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic Full-length topic ",
            "tone": "documentary",
            "video_format": "short",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "queued" in response.get_data(as_text=True).lower()
    with app.app_context():
        job = FacelessYoutubeRenderJob.query.one()
        assert job.status == "pending"
        assert job.script == "A reviewed script about a test topic."
        assert job.topic == ("Full-length topic " * 100).strip()
        assert job.output_video_url is None



def test_render_accepts_long_form_video_and_persists_format(monkeypatch, logged_in_client):
    from routes.faceless_youtube import limiter
    limiter.reset()
    monkeypatch.setattr("os.getenv", lambda key, default=None: default)
    response = logged_in_client.post(
        "/faceless-youtube/render",
        data={
            "script": "A complete long-form story script. " * 80,
            "topic": "The rise of the Mali Empire",
            "tone": "documentary",
            "video_format": "long",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "long-form video" in response.get_data(as_text=True).lower()
    with app.app_context():
        job = FacelessYoutubeRenderJob.query.one()
        assert job.status == "pending"
        assert job.video_format == "long"
        assert job.output_video_url is None


def test_render_job_status_is_private_to_owner(logged_in_client):
    with app.app_context():
        user = User.query.filter_by(email="faceless-studio-test@example.test").one()
        job = FacelessYoutubeRenderJob(
            user_id=user.id,
            topic="Private test",
            tone="documentary",
            script="Private script",
            status="completed",
            progress=100,
            output_video_url="https://media.example.test/short.mp4",
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id
    response = logged_in_client.get(f"/faceless-youtube/jobs/{job_id}")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "completed"
    assert payload["video_url"] == "https://media.example.test/short.mp4"


def test_script_generation_is_rate_limited_per_authenticated_user(monkeypatch, logged_in_client):
    calls = {"count": 0}

    def fake_generate_text(*args, **kwargs):
        calls["count"] += 1
        return "A reviewed script."

    monkeypatch.setattr(
        "routes.faceless_youtube.provider_manager.generate_text",
        fake_generate_text,
    )
    responses = [
        logged_in_client.post(
            "/faceless-youtube/script",
            data={"topic": "A test topic", "video_format": "short", "tone": "documentary"},
        )
        for _ in range(11)
    ]
    assert all(response.status_code == 200 for response in responses[:10])
    assert responses[-1].status_code == 429
    assert calls["count"] == 10


def test_faceless_studio_template_has_mobile_single_column_and_customer_friendly_copy():
    from pathlib import Path
    template = Path("templates/main/faceless_youtube/index.html").read_text(encoding="utf-8")
    assert "@media(max-width:760px)" in template
    assert ".fy-layout{grid-template-columns:1fr}" in template
    assert "width:100%" in template
    assert "playsinline" in template
    assert "Create engaging videos" in template
    assert "GitHub Actions" not in template
    assert "FFmpeg" not in template
    assert "Cloudflare" not in template
    assert "FAL" not in template



def _create_worker_job():
    with app.app_context():
        user = User.query.filter_by(email="faceless-studio-test@example.test").one()
        job = FacelessYoutubeRenderJob(
            user_id=user.id,
            topic="Worker integration test",
            tone="documentary",
            script="A short script for worker integration testing.",
            status="pending",
            progress=0,
            attempt_count=0,
        )
        db.session.add(job)
        db.session.commit()
        return job.id


def test_worker_claims_only_one_due_job(logged_in_client):
    from run_faceless_youtube_job import claim_one_job
    first_id = _create_worker_job()
    second_id = _create_worker_job()
    with app.app_context():
        claimed_id = claim_one_job()
        assert claimed_id == first_id
        first = db.session.get(FacelessYoutubeRenderJob, first_id)
        second = db.session.get(FacelessYoutubeRenderJob, second_id)
        assert first.status == "processing"
        assert first.attempt_count == 1
        assert first.progress == 5
        assert second.status == "pending"


def test_worker_successfully_persists_render_result(logged_in_client, monkeypatch, tmp_path):
    import run_faceless_youtube_job as worker
    job_id = _create_worker_job()
    audio = tmp_path / "voice.mp3"
    image_a = tmp_path / "scene-a.jpg"
    image_b = tmp_path / "scene-b.jpg"
    image_c = tmp_path / "scene-c.jpg"
    video = tmp_path / "final.mp4"
    for path in (audio, image_a, image_b, image_c, video):
        path.write_bytes(b"test-media-content" * 100)

    monkeypatch.setattr(
        worker.provider_manager,
        "generate_text",
        lambda *args, **kwargs: (
            '{"title":"Integration Test Short","description":"Test",'
            '"narration":"Test narration for the rendered short.",'
            '"scenes":["scene one","scene two","scene three","scene four",'
            '"scene five","scene six","scene seven","scene eight"]}'
        ),
    )
    monkeypatch.setattr(worker, "generate_short_voiceover", lambda text: str(audio))
    monkeypatch.setattr(
        worker, "generate_short_scenes",
        lambda prompts, aspect_ratio="9:16": [str(image_a), str(image_b), str(image_c), str(image_a), str(image_b), str(image_c), str(image_a), str(image_b)],
    )
    monkeypatch.setattr(worker, "render_short_video", lambda scenes, voice, **kwargs: str(video))
    monkeypatch.setattr(
        worker, "upload_media_bytes_to_supabase",
        lambda stream, **kwargs: "https://storage.example.test/integration.mp4",
    )

    with app.app_context():
        assert worker.render_job(job_id) is True
    with app.app_context():
        job = db.session.get(FacelessYoutubeRenderJob, job_id)
        assert job.status == "completed"
        assert job.progress == 100
        assert job.title == "Integration Test Short"
        assert job.output_video_url == "https://storage.example.test/integration.mp4"
        assert job.error_message is None
    assert not audio.exists()
    assert not video.exists()



def test_long_form_worker_uses_widescreen_scenes_and_long_voiceover(
    logged_in_client, monkeypatch, tmp_path
):
    import run_faceless_youtube_job as worker
    job_id = _create_worker_job()
    audio = tmp_path / "long-voice.mp3"
    images = [tmp_path / f"wide-{index}.jpg" for index in range(10)]
    video = tmp_path / "long-final.mp4"
    for path in [audio, *images, video]:
        path.write_bytes(b"test-media-content" * 100)
    scenes = [f"long scene {index}" for index in range(10)]
    monkeypatch.setattr(
        worker.provider_manager,
        "generate_text",
        lambda *args, **kwargs: __import__("json").dumps({
            "title": "Long-form integration test",
            "description": "Test",
            "narration": "A long-form narration. " * 100,
            "scenes": scenes,
        }),
    )
    monkeypatch.setattr(worker, "generate_long_voiceover", lambda text: str(audio))
    observed = {}
    monkeypatch.setattr(
        worker, "generate_short_scenes",
        lambda prompts, aspect_ratio="9:16": (
            observed.update({"aspect_ratio": aspect_ratio, "count": len(prompts)}) or
            [str(path) for path in images]
        ),
    )
    monkeypatch.setattr(
        worker, "render_short_video",
        lambda paths, voice, **kwargs: (
            observed.update({"video_format": kwargs.get("video_format")}) or str(video)
        ),
    )
    monkeypatch.setattr(
        worker, "upload_media_bytes_to_supabase",
        lambda stream, **kwargs: "https://storage.example.test/long-form.mp4",
    )
    with app.app_context():
        job = db.session.get(FacelessYoutubeRenderJob, job_id)
        job.video_format = "long"
        db.session.commit()
        assert worker.render_job(job_id) is True
        job = db.session.get(FacelessYoutubeRenderJob, job_id)
        assert job.video_format == "long"
        assert job.status == "completed"
        assert job.output_video_url == "https://storage.example.test/long-form.mp4"
    assert observed["aspect_ratio"] == "16:9"
    assert observed["count"] == 10
    assert observed["video_format"] == "long"

def test_worker_retries_transient_failure_then_marks_exhausted_job_failed(
    logged_in_client, monkeypatch
):
    import run_faceless_youtube_job as worker
    job_id = _create_worker_job()
    with app.app_context():
        job = db.session.get(FacelessYoutubeRenderJob, job_id)
        job.attempt_count = worker.MAX_ATTEMPTS
        db.session.commit()
    monkeypatch.setattr(
        worker.provider_manager,
        "generate_text",
        lambda *args, **kwargs: "not valid JSON",
    )

    with app.app_context():
        assert worker.render_job(job_id) is False
    with app.app_context():
        job = db.session.get(FacelessYoutubeRenderJob, job_id)
        assert job.status == "failed"
        assert job.next_retry_at is None
        assert "Expecting value" in job.error_message or "production plan" in job.error_message



def test_faceless_youtube_publish_requires_entitlement():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        user = User(
            username="faceless_publish_unentitled",
            email="faceless-publish-unentitled@example.test",
            password="test-password",
            plan="free",
            credits=5,
            youtube_studio_access=False,
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    try:
        response = client.post("/faceless-youtube/youtube/publish/999", data={
            "title": "Test", "privacy_status": "private"
        })
        assert response.status_code == 403
    finally:
        with app.app_context():
            User.query.filter_by(email="faceless-publish-unentitled@example.test").delete()
            db.session.commit()



def test_youtube_oauth_return_destination_is_opt_in(monkeypatch):
    from flask import Flask, session
    from services.connected_accounts.adapters.youtube import YoutubeAdapter

    app_context = Flask(__name__)
    app_context.secret_key = "test-secret"
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    adapter = YoutubeAdapter()

    with app_context.test_request_context("/connected-accounts/youtube"):
        session["youtube_return_to"] = "/faceless-youtube/"
        result = adapter.connect(1)
        assert result["ok"] is True
        assert "youtube_return_to" not in session

    with app_context.test_request_context("/faceless-youtube/youtube/connect"):
        result = adapter.connect(1, return_to="/faceless-youtube/")
        assert result["ok"] is True
        assert session["youtube_return_to"] == "/faceless-youtube/"


def test_youtube_publish_uses_bounded_resumable_chunks(monkeypatch):
    from types import SimpleNamespace
    from services.connected_accounts.adapters.youtube import YoutubeAdapter
    from models import ConnectedAccount

    # This test isolates resumable-upload chunking; URL safety is covered separately.
    monkeypatch.setattr(YoutubeAdapter, "_is_public_https_media_url", staticmethod(lambda value: True))

    class FakeVideoResponse:
        headers = {"Content-Type": "video/mp4"}
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def raise_for_status(self): pass
        def iter_content(self, chunk_size):
            yield b"a" * (1024 * 1024)
            yield b"b" * (1024 * 1024)

    class FakeUploadInit:
        status_code = 200
        headers = {"Location": "https://upload.example.test/session"}
        text = ""

    class FakeUploadComplete:
        status_code = 201
        text = ""
        def json(self): return {"id": "youtube-video-123"}

    class FakeAccount:
        encrypted_access_token = "encrypted-access"
        encrypted_refresh_token = None
        token_expiry = None

    # Flask-SQLAlchemy's Model.query descriptor requires the real application
    # context even when it is being monkeypatched.
    with app.app_context():
        monkeypatch.setattr(
            ConnectedAccount,
            "query",
            SimpleNamespace(filter_by=lambda **kwargs: SimpleNamespace(first=lambda: FakeAccount())),
        )
        monkeypatch.setattr("services.connected_accounts.adapters.youtube.decrypt_token", lambda token: "access-token")
        monkeypatch.setattr("services.connected_accounts.adapters.youtube.requests.get", lambda *args, **kwargs: FakeVideoResponse())
        monkeypatch.setattr("services.connected_accounts.adapters.youtube.requests.post", lambda *args, **kwargs: FakeUploadInit())
        put_calls = []
        def fake_put(url, **kwargs):
            put_calls.append(kwargs)
            return FakeUploadComplete()
        monkeypatch.setattr("services.connected_accounts.adapters.youtube.requests.put", fake_put)

        with app.test_request_context("/"):
            result = YoutubeAdapter().publish(
                7,
                SimpleNamespace(file_url="https://media.example.test/video.mp4", title="Test", description="Test"),
                {"privacy_status": "private"},
            )
    assert result == {"ok": True, "post_id": "youtube-video-123", "url": "https://youtu.be/youtube-video-123"}
    assert len(put_calls) == 1
    assert put_calls[0]["headers"]["Content-Range"] == f"bytes 0-{2 * 1024 * 1024 - 1}/{2 * 1024 * 1024}"


def test_uncertain_youtube_publish_is_blocked_from_retry(logged_in_client):
    with app.app_context():
        user = User.query.filter_by(email="faceless-studio-test@example.test").one()
        job = FacelessYoutubeRenderJob(
            user_id=user.id,
            topic="Uncertain upload",
            tone="documentary",
            script="Test script",
            status="completed",
            progress=100,
            output_video_url="https://media.example.test/uncertain.mp4",
            youtube_publish_status="publishing",
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id

    response = logged_in_client.post(
        f"/faceless-youtube/youtube/publish/{job_id}",
        data={"title": "Uncertain upload", "privacy_status": "private"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "blocked another attempt" in response.get_data(as_text=True).lower()
    with app.app_context():
        job = db.session.get(FacelessYoutubeRenderJob, job_id)
        assert job.youtube_publish_status == "publishing"
        assert job.youtube_video_url is None


def test_youtube_media_url_rejects_private_and_non_https_destinations():
    from services.connected_accounts.adapters.youtube import YoutubeAdapter

    assert YoutubeAdapter._is_public_https_media_url("http://example.com/video.mp4") is False
    assert YoutubeAdapter._is_public_https_media_url("https://127.0.0.1/video.mp4") is False
    assert YoutubeAdapter._is_public_https_media_url("https://169.254.169.254/latest/meta-data") is False
    assert YoutubeAdapter._is_public_https_media_url("https://localhost/video.mp4") is False


def test_founding_offer_allocates_slots_atomically_under_postgres_concurrency():
    from concurrent.futures import ThreadPoolExecutor
    from routes.auth import _allocate_founding_youtube_access

    with app.app_context():
        if db.engine.dialect.name != "postgresql":
            pytest.skip("Concurrent row-update guarantee is exercised in PostgreSQL CI.")
        db.create_all()
        offer = FoundingUsersOffer.query.filter_by(id=1).one_or_none()
        if offer is None:
            offer = FoundingUsersOffer(id=1, active=True, remaining_slots=7)
            db.session.add(offer)
        else:
            offer.active = True
            offer.remaining_slots = 7
        users = [
            User(
                username=f"founding_concurrent_{index}",
                email=f"founding-concurrent-{index}@example.test",
                password="test-password",
                plan="free",
                credits=5,
                youtube_studio_access=False,
            )
            for index in range(14)
        ]
        db.session.add_all(users)
        db.session.commit()
        user_ids = [user.id for user in users]

    def allocate(user_id):
        with app.app_context():
            user = db.session.get(User, user_id)
            _allocate_founding_youtube_access(user)
            db.session.commit()
            return bool(user.youtube_studio_access)

    try:
        with ThreadPoolExecutor(max_workers=14) as pool:
            results = list(pool.map(allocate, user_ids))
        assert sum(results) == 7
        with app.app_context():
            assert db.session.get(FoundingUsersOffer, 1).remaining_slots == 0
    finally:
        with app.app_context():
            User.query.filter(User.id.in_(user_ids)).delete(synchronize_session=False)
            db.session.commit()


def test_render_accepts_open_graph_meta_examples(monkeypatch, logged_in_client):
    from routes.faceless_youtube import limiter
    limiter.reset()
    script = '''Hook: Your link preview is broken?
<meta property="og:title" content="My Portfolio" />
<meta property="og:description" content="Full-stack developer" />
<meta property="og:image" content="https://example.com/preview.jpg" />
Explain that these tags belong in the page head.'''
    monkeypatch.setattr("os.getenv", lambda key, default=None: default)
    response = logged_in_client.post(
        "/faceless-youtube/render",
        data={"script": script, "topic": "Open Graph metadata", "video_format": "short", "tone": "documentary"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"queued" in response.data.lower()
    assert b"disallowed script or html content" not in response.data.lower()


def test_script_generation_accepts_open_graph_meta_examples(monkeypatch, logged_in_client):
    from routes.faceless_youtube import limiter
    limiter.reset()
    topic = '''Explain Open Graph metadata with these examples:
<meta property="og:title" content="My Portfolio" />
<meta property="og:description" content="Full-stack developer" />
<meta property="og:image" content="https://example.com/preview.jpg" />'''
    captured = {}

    def fake_generate_text(model, messages, **kwargs):
        captured["messages"] = messages
        return "A script explaining Open Graph metadata."

    monkeypatch.setattr(
        "routes.faceless_youtube.provider_manager.generate_text",
        fake_generate_text,
    )
    response = logged_in_client.post(
        "/faceless-youtube/script",
        data={"topic": topic, "video_format": "short", "tone": "documentary"},
    )
    assert response.status_code == 200
    assert captured["messages"]
    prompt = "\\n".join(message.get("content", "") for message in captured["messages"])
    assert '<meta property="og:title"' in prompt


def test_script_generation_preserves_topics_longer_than_500_characters(monkeypatch, logged_in_client):
    from routes.faceless_youtube import limiter
    limiter.reset()
    topic = ("Detailed video topic and creative brief. " * 40).strip()
    captured = {}

    def fake_generate_text(model, messages, **kwargs):
        captured["messages"] = messages
        return "A complete script based on the full brief."

    monkeypatch.setattr(
        "routes.faceless_youtube.provider_manager.generate_text",
        fake_generate_text,
    )
    response = logged_in_client.post(
        "/faceless-youtube/script",
        data={"topic": topic, "video_format": "long", "tone": "documentary"},
    )
    assert response.status_code == 200
    assert captured["messages"]
    assert any(topic in str(message.get("content", "")) for message in captured["messages"])
