import base64
from io import BytesIO
from unittest.mock import MagicMock, patch

from PIL import Image

from services.cloudflare_ai import generate_cloudflare_image


def _png_base64():
    image = Image.new("RGB", (16, 16), "white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def test_cloudflare_image_generation_uses_flux_and_persists_to_supabase(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "api-token")
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
    response = MagicMock()
    response.ok = True
    response.json.return_value = {"result": {"image": _png_base64()}}
    with (
        patch("services.cloudflare_ai.requests.post", return_value=response) as post,
        patch(
            "services.cloudflare_ai.upload_media_bytes_to_supabase",
            return_value="https://project.supabase.co/storage/v1/object/public/generated-media/generated/test.png",
        ) as upload,
    ):
        result = generate_cloudflare_image("A cinematic Lagos skyline", "16:9")

    assert result["success"] is True
    assert result["provider"] == "cloudflare_workers_ai"
    assert result["image_url"] == "https://project.supabase.co/storage/v1/object/public/generated-media/generated/test.png"
    args, kwargs = post.call_args
    assert args[0].endswith("/ai/run/@cf/black-forest-labs/flux-1-schnell")
    assert kwargs["headers"]["Authorization"] == "Bearer api-token"
    assert kwargs["json"] == {"prompt": "A cinematic Lagos skyline", "steps": 4}
    assert "width" not in kwargs["json"]
    assert "height" not in kwargs["json"]
    upload.assert_called_once()


def test_cloudflare_image_generation_fails_cleanly_without_supabase_storage(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "api-token")
    for name in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY"):
        monkeypatch.delenv(name, raising=False)
    response = MagicMock()
    response.ok = True
    response.json.return_value = {"result": {"image": _png_base64()}}
    with (
        patch("services.cloudflare_ai.requests.post", return_value=response),
        patch(
            "services.cloudflare_ai.upload_media_bytes_to_supabase",
            side_effect=RuntimeError("Supabase not configured"),
        ),
    ):
        result = generate_cloudflare_image("A test image")

    assert result["success"] is False
    assert "Cloudflare image generation or storage" in result["error"]
