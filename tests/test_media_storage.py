from unittest.mock import MagicMock, patch

import pytest

from services.media_storage import upload_media_bytes_to_supabase


def test_upload_media_bytes_to_supabase_returns_public_url(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "server-only-secret")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "generated-media")
    response = MagicMock()
    response.raise_for_status.return_value = None

    with patch("services.media_storage.requests.post", return_value=response) as post, \
         patch("services.media_storage.uuid.uuid4") as uuid4:
        uuid4.return_value.hex = "abc123"
        url = upload_media_bytes_to_supabase(b"image-bytes", "image/png", "png")

    assert url == "https://project.supabase.co/storage/v1/object/public/generated-media/generated/abc123.png"
    args, kwargs = post.call_args
    assert args[0] == "https://project.supabase.co/storage/v1/object/generated-media/generated/abc123.png"
    assert kwargs["headers"]["Authorization"] == "Bearer server-only-secret"
    assert kwargs["headers"]["apikey"] == "server-only-secret"
    assert kwargs["headers"]["Content-Type"] == "image/png"
    assert kwargs["data"] == b"image-bytes"
    response.raise_for_status.assert_called_once()


def test_upload_media_bytes_to_supabase_requires_server_credentials(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_SECRET_KEY", raising=False)

    with pytest.raises(RuntimeError, match="SUPABASE_URL"):
        upload_media_bytes_to_supabase(b"image-bytes")
