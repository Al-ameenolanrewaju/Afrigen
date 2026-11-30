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
