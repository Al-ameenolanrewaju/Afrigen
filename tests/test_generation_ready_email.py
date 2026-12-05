from datetime import datetime, timezone
from unittest.mock import patch

from services.email import send_generation_ready_email


def test_generation_ready_email_includes_personalised_result_and_product_sections():
    with patch("services.email.resend.Emails.send") as send:
        sent = send_generation_ready_email(
            user_email="creator@example.test",
            username="Amina",
            original_prompt="<script>alert('x')</script> cinematic skyline",
            result_url="https://afrigen.com.ng/v/secure-token",
            media_type="video",
            preview_url="https://afrigen.com.ng/v/secure-token/media/image",
            generation_id=42,
            created_at=datetime(2026, 12, 5, 10, 30, tzinfo=timezone.utc),
            plan="creator",
        )

    assert sent is True
    payload = send.call_args.args[0]
    assert payload["to"] == "creator@example.test"
    assert payload["subject"] == "Your Afrigen video is ready"
    body = payload["html"]
    assert "Amina" in body
    assert "https://afrigen.com.ng/v/secure-token" in body
    assert "https://afrigen.com.ng/v/secure-token/media/image" in body
    assert "Generation ID" in body
    assert "AI Image Generation" in body
    assert "Image to Video" in body
    assert "contact@afrigen.com.ng" in body
    assert "&lt;script&gt;" in body
    assert "<script>alert('x')</script>" not in body
    assert "fal.ai" not in body.lower()
    assert "hugging face" not in body.lower()


def test_image_generation_email_uses_image_language_and_subject():
    with patch("services.email.resend.Emails.send") as send:
        sent = send_generation_ready_email(
            user_email="creator@example.test",
            username="Amina",
            original_prompt="A vibrant African textile pattern",
            result_url="https://afrigen.com.ng/v/image-token",
            media_type="image",
            preview_url="https://afrigen.com.ng/v/image-token/media/image",
            generation_id=43,
        )

    assert sent is True
    payload = send.call_args.args[0]
    assert payload["subject"] == "Your Afrigen image is ready"
    assert "View your image" in payload["html"]
    assert "Your AI image" in payload["html"]
