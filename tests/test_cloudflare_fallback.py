"""Unit tests for Cloudflare Workers AI multi-account fallback manager."""

import base64
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from services.cloudflare_ai import generate_cloudflare_image
from services.cloudflare_fallback import (
    clear_cloudflare_cooldowns,
    get_all_cloudflare_accounts,
    get_cloudflare_accounts,
    get_prioritized_cloudflare_accounts,
    record_cloudflare_failure,
    record_cloudflare_success,
)
from services.provider_status import get_provider_status


def _dummy_png_base64():
    image = Image.new("RGB", (16, 16), "white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


@pytest.fixture(autouse=True)
def reset_cooldowns_and_env(monkeypatch):
    clear_cloudflare_cooldowns()
    # Clean standard Cloudflare env vars
    for k in list(range(1, 11)):
        monkeypatch.delenv(f"CLOUDFLARE_ACCOUNT_ID_{k}", raising=False)
        monkeypatch.delenv(f"CLOUDFLARE_API_TOKEN_{k}", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "secret-service-key")
    yield
    clear_cloudflare_cooldowns()


def test_get_all_cloudflare_accounts_detection(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_1", "acc-111111")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_1", "tok-111111")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_2", "acc-222222")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_2", "tok-222222")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_3", "acc-333333")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_3", "tok-333333")

    accounts = get_all_cloudflare_accounts()
    assert len(accounts) == 3
    assert accounts[0]["account_id"] == "acc-111111"
    assert accounts[0]["api_token"] == "tok-111111"
    assert accounts[0]["name"] == "Cloudflare Account 1"
    assert accounts[1]["account_id"] == "acc-222222"
    assert accounts[2]["account_id"] == "acc-333333"


def test_fallback_unnumbered_and_numbered(monkeypatch):
    # Account 1 given without index, Account 2 given with index
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acc-primary")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok-primary")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_2", "acc-secondary")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_2", "tok-secondary")

    accounts = get_all_cloudflare_accounts()
    assert len(accounts) == 2
    assert accounts[0]["account_id"] == "acc-primary"
    assert accounts[1]["account_id"] == "acc-secondary"


def test_fallback_account1_fails_account2_succeeds(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_1", "acc-one")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_1", "tok-one")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_2", "acc-two")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_2", "tok-two")

    # Account 1 returns 429 Too Many Requests, Account 2 returns 200 OK
    resp_429 = MagicMock()
    resp_429.ok = False
    resp_429.status_code = 429
    resp_429.text = "Rate limit exceeded"
    resp_429.json.return_value = {"errors": [{"message": "Rate limit exceeded"}]}

    resp_200 = MagicMock()
    resp_200.ok = True
    resp_200.status_code = 200
    resp_200.json.return_value = {"result": {"image": _dummy_png_base64()}}

    def mock_post(url, **kwargs):
        if "acc-one" in url:
            return resp_429
        elif "acc-two" in url:
            return resp_200
        raise ValueError(f"Unexpected URL: {url}")

    with patch("services.cloudflare_ai.requests.post", side_effect=mock_post) as post_mock, \
         patch("services.cloudflare_ai.upload_media_bytes_to_supabase", return_value="https://cdn.example.com/cf_image.png"):
        result = generate_cloudflare_image("A futuristic African city")

    assert result["success"] is True
    assert result["account_used"] == "Cloudflare Account 2"
    assert result["image_url"] == "https://cdn.example.com/cf_image.png"
    assert post_mock.call_count == 2

    # Account 1 should now be in cooldown
    annotated = get_cloudflare_accounts()
    assert annotated[0]["in_cooldown"] is True
    assert annotated[1]["in_cooldown"] is False


def test_fallback_account1_and_2_fail_account3_succeeds(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_1", "acc-one")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_1", "tok-one")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_2", "acc-two")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_2", "tok-two")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_3", "acc-three")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_3", "tok-three")

    resp_429 = MagicMock(ok=False, status_code=429, text="Rate limit")
    resp_429.json.return_value = {"errors": [{"message": "Rate limit"}]}

    resp_500 = MagicMock(ok=False, status_code=500, text="Internal error")
    resp_500.json.return_value = {"errors": [{"message": "Internal error"}]}

    resp_200 = MagicMock(ok=True, status_code=200)
    resp_200.json.return_value = {"result": {"image": _dummy_png_base64()}}

    def mock_post(url, **kwargs):
        if "acc-one" in url:
            return resp_429
        elif "acc-two" in url:
            return resp_500
        elif "acc-three" in url:
            return resp_200
        raise ValueError(f"Unexpected URL: {url}")

    with patch("services.cloudflare_ai.requests.post", side_effect=mock_post), \
         patch("services.cloudflare_ai.upload_media_bytes_to_supabase", return_value="https://cdn.example.com/third.png"):
        result = generate_cloudflare_image("Serengeti wildlife landscape")

    assert result["success"] is True
    assert result["account_used"] == "Cloudflare Account 3"
    assert result["image_url"] == "https://cdn.example.com/third.png"

    annotated = get_cloudflare_accounts()
    assert annotated[0]["in_cooldown"] is True
    assert annotated[1]["in_cooldown"] is True
    assert annotated[2]["in_cooldown"] is False


def test_all_cloudflare_accounts_fail(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_1", "acc-one")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_1", "tok-one")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_2", "acc-two")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_2", "tok-two")

    resp_429 = MagicMock(ok=False, status_code=429, text="Rate limit")
    resp_429.json.return_value = {"errors": [{"message": "Rate limit"}]}

    with patch("services.cloudflare_ai.requests.post", return_value=resp_429):
        result = generate_cloudflare_image("A test query")

    assert result["success"] is False
    assert "temporarily unavailable" in result["error"].lower()


def test_cooldown_prioritizes_healthy_accounts(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_1", "acc-one")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_1", "tok-one")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_2", "acc-two")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_2", "tok-two")

    # Manually trigger cooldown for Account 1
    record_cloudflare_failure("acc-one", status_code=429)

    prioritized = get_prioritized_cloudflare_accounts()
    # Account 2 (healthy) should now be first in line
    assert prioritized[0]["account_id"] == "acc-two"
    assert prioritized[1]["account_id"] == "acc-one"


def test_provider_status_reports_multiple_cloudflare_accounts(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_1", "acc-111111")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_1", "tok-111111")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_2", "acc-222222")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_2", "tok-222222")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID_3", "acc-333333")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN_3", "tok-333333")
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-key")

    status = get_provider_status()
    cf = status.get("cloudflare", {})
    assert cf.get("status") == "configured"
    assert cf.get("accounts_count") == 3
    assert "3 Cloudflare account(s) configured" in cf.get("detail", "")
    assert len(cf.get("accounts", [])) == 3
