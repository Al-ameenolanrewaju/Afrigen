from unittest.mock import patch

from services.video import generate_image


def test_free_image_generation_uses_cloudflare_and_never_fal():
    cloudflare_result = {
        "success": True,
        "image_url": "https://images.example.com/generated/test.png",
    }
    with patch("services.cloudflare_ai.generate_cloudflare_image", return_value=cloudflare_result) as cloudflare_generate, \
         patch("services.video.requests.post") as fal_image_request, \
         patch("services.video.fal_client.subscribe") as fal_model_request, \
         patch("services.video.fal_client.upload_file") as fal_upload:
        result = generate_image(
            "A portrait of a woman in traditional attire",
            provider="cloudflare",
            allow_fal=False,
        )

    assert result == cloudflare_result
    cloudflare_generate.assert_called_once()
    fal_image_request.assert_not_called()
    fal_model_request.assert_not_called()
    fal_upload.assert_not_called()


def test_free_image_generation_never_falls_back_to_fal_when_cloudflare_fails():
    failure = {"success": False, "error": "Cloudflare image generation unavailable"}
    with patch("services.cloudflare_ai.generate_cloudflare_image", return_value=failure), \
         patch("services.video.requests.post") as fal_image_request, \
         patch("services.video.fal_client.subscribe") as fal_model_request, \
         patch("services.video.fal_client.upload_file") as fal_upload:
        result = generate_image(
            "A portrait of a woman in traditional attire",
            provider="cloudflare",
            allow_fal=False,
        )

    assert result == failure
    fal_image_request.assert_not_called()
    fal_model_request.assert_not_called()
    fal_upload.assert_not_called()
