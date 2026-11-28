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


def test_cloudflare_image_generation_uses_flux_and_persists_to_r2(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "api-token")
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
    response = MagicMock()
    response.ok = True
    response.json.return_value = {"result": _png_base64()}
    with patch("services.cloudflare_ai.requests.post", return_value=response) as post, \
         patch("services.cloudflare_ai.upload_image_bytes_to_r2", return_value="https://images.example.com/generated/test.png") as upload:
        result = generate_cloudflare_image("A cinematic Lagos skyline", "16:9")

    assert result["success"] is True
    assert result["provider"] == "cloudflare_workers_ai"
    assert result["image_url"] == "https://images.example.com/generated/test.png"
    args, kwargs = post.call_args
    assert args[0].endswith("/ai/run/@cf/black-forest-labs/flux-1-schnell")
    assert kwargs["headers"]["Authorization"] == "Bearer api-token"
    assert kwargs["json"]["width"] == 1344
    assert kwargs["json"]["height"] == 768
    upload.assert_called_once()


def test_cloudflare_image_generation_fails_cleanly_without_r2_configuration(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "api-token")
    for name in (
        "CLOUDFLARE_R2_ACCESS_KEY_ID",
        "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
        "CLOUDFLARE_R2_BUCKET",
        "CLOUDFLARE_R2_PUBLIC_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    response = MagicMock()
    response.ok = True
    response.json.return_value = {"result": _png_base64()}
    with patch("services.cloudflare_ai.requests.post", return_value=response):
        result = generate_cloudflare_image("A test image")

    assert result["success"] is False
    assert "Cloudflare image generation or storage" in result["error"]
