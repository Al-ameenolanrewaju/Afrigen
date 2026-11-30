from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services import live_social_metrics as metrics


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")


def test_youtube_metrics_reads_real_statistics_and_leaves_unsupported_fields_empty():
    post = SimpleNamespace(remote_post_id="video123")
    response = FakeResponse({
        "items": [{"statistics": {
            "viewCount": "1200",
            "likeCount": "75",
            "commentCount": "9",
        }}]
    })
    with patch.object(metrics.requests, "get", return_value=response) as get:
        result = metrics._youtube_metrics(post, "token")

    assert result["impressions"] == 1200
    assert result["reactions"] == 75
    assert result["comments"] == 9
    assert result["shares"] is None
    assert result["clicks"] is None
    assert get.call_args.kwargs["params"]["id"] == "video123"


def test_youtube_metrics_rejects_missing_video_instead_of_writing_zeros():
    with patch.object(metrics.requests, "get", return_value=FakeResponse({"items": []})):
        with pytest.raises(RuntimeError, match="did not return this video"):
            metrics._youtube_metrics(SimpleNamespace(remote_post_id="missing"), "token")


def test_facebook_graph_errors_show_meta_reason_without_access_token():
    response = FakeResponse({
        "error": {
            "message": "Unsupported get request. Object does not exist or permissions are missing.",
            "type": "GraphMethodException",
            "code": 100,
        }
    }, status_code=400)
    with patch.object(metrics.requests, "get", return_value=response):
        with pytest.raises(RuntimeError, match="code 100") as exc:
            metrics._facebook_get_json(
                "https://graph.facebook.com/v27.0/post123",
                {"access_token": "secret-page-token"},
            )

    assert "Unsupported get request" in str(exc.value)
    assert "secret-page-token" not in str(exc.value)
    assert "access_token" not in str(exc.value)


def test_facebook_metrics_uses_current_media_view_metric_and_reads_interactions():
    post = SimpleNamespace(id=7, remote_post_id="pagepost123")
    post_response = FakeResponse({
        "shares": {"count": 4},
        "comments": {"summary": {"total_count": 6}},
        "reactions": {"summary": {"total_count": 31}},
    })
    insights_response = FakeResponse({
        "data": [{"name": "post_media_view", "values": [{"value": 880}]}],
    })
    with patch.object(metrics.requests, "get", side_effect=[post_response, insights_response]) as get:
        result = metrics._facebook_metrics(post, "page-token")

    assert result["impressions"] == 880
    assert result["reactions"] == 31
    assert result["comments"] == 6
    assert result["shares"] == 4
    assert result["clicks"] is None
    assert get.call_count == 2
    assert "graph.facebook.com" in get.call_args_list[0].args[0]
    assert "pagepost123" in get.call_args_list[0].args[0]
    assert get.call_args_list[1].args[0].endswith("/pagepost123/insights")
    assert get.call_args_list[1].kwargs["params"]["metric"] == "post_media_view"
    assert get.call_args_list[1].kwargs["params"]["period"] == "lifetime"


def test_facebook_metrics_keeps_interactions_when_insights_metric_is_unavailable():
    import requests

    post_response = FakeResponse({
        "shares": {"count": 4},
        "comments": {"summary": {"total_count": 6}},
        "reactions": {"summary": {"total_count": 31}},
    })
    with patch.object(metrics.requests, "get", side_effect=[
        post_response, requests.HTTPError("Insights metric unavailable")
    ]):
        result = metrics._facebook_metrics(
            SimpleNamespace(id=8, remote_post_id="post123"), "page-token"
        )

    assert result["impressions"] is None
    assert result["reactions"] == 31
    assert result["comments"] == 6
    assert result["shares"] == 4


def test_facebook_metrics_keeps_missing_metrics_unavailable():
    post_response = FakeResponse({"id": "post123"})
    insights_response = FakeResponse({"data": []})
    with patch.object(metrics.requests, "get", side_effect=[post_response, insights_response]):
        result = metrics._facebook_metrics(
            SimpleNamespace(id=9, remote_post_id="post123"), "page-token"
        )

    assert result["impressions"] is None
    assert result["reactions"] is None
    assert result["comments"] is None
    assert result["shares"] is None


def test_facebook_sync_is_disabled_without_calling_graph_api():
    post = SimpleNamespace(
        id=13, user_id=1, platform="facebook", status="published",
        remote_post_id="page-post-id",
    )
    with patch.object(metrics.requests, "get") as get:
        result = metrics.sync_one_post(post)

    assert result["ok"] is False
    assert result["error"] == "Facebook analytics is disabled in Afrigen."
    get.assert_not_called()


def test_tiktok_sync_is_not_misrepresented_as_public_analytics():
    result = metrics.sync_one_post(SimpleNamespace(
        id=12, user_id=1, platform="tiktok", status="published",
        remote_post_id="tiktok-video-id",
    ))

    assert result["ok"] is False
    assert "video.list" in result["error"]


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"impressions": 100, "reactions": 10, "comments": 5, "shares": 5}, 20.0),
        ({"impressions": 100, "reactions": 10, "comments": 5, "shares": None}, None),
        ({"impressions": 0, "reactions": 10, "comments": 5, "shares": 5}, None),
        ({"impressions": None, "reactions": 10, "comments": 5, "shares": 5}, None),
    ],
)
def test_engagement_rate_requires_complete_verified_metrics(payload, expected):
    assert metrics._engagement_rate(payload) == expected



def test_founder_facebook_api_credentials_are_used_without_connected_account(monkeypatch):
    monkeypatch.setenv("FOUNDER_SOCIAL_USER_ID", "42")
    monkeypatch.setenv("FACEBOOK_PAGE_ID", "page-123")
    monkeypatch.setenv("FACEBOOK_PAGE_ACCESS_TOKEN", "page-token")

    assert metrics._founder_facebook_api_token(42) == "page-token"


def test_founder_facebook_api_credentials_do_not_apply_to_other_users(monkeypatch):
    monkeypatch.setenv("FOUNDER_SOCIAL_USER_ID", "42")
    monkeypatch.setenv("FACEBOOK_PAGE_ID", "page-123")
    monkeypatch.setenv("FACEBOOK_PAGE_ACCESS_TOKEN", "page-token")

    assert metrics._founder_facebook_api_token(7) is None


def test_founder_facebook_api_credentials_require_both_page_values(monkeypatch):
    monkeypatch.setenv("FOUNDER_SOCIAL_USER_ID", "42")
    monkeypatch.setenv("FACEBOOK_PAGE_ID", "")
    monkeypatch.setenv("FACEBOOK_PAGE_ACCESS_TOKEN", "page-token")

    assert metrics._founder_facebook_api_token(42) is None
