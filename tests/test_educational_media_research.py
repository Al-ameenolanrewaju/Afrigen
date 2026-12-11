"""Unit tests for the licence-aware educational media research service."""
import os
import tempfile
from unittest.mock import Mock

import pytest

from services.educational_media_research import (
    MediaResearchError,
    _normalise_result,
    download_educational_asset,
    search_educational_media,
    search_openverse,
    search_wikimedia,
)


def test_normalise_rejects_non_allowlisted_hosts():
    assert _normalise_result({"url": "https://example.com/file.jpg"}, "test") is None


def test_normalise_rejects_non_https():
    assert _normalise_result({"url": "http://upload.wikimedia.org/file.jpg"}, "test") is None


def test_search_wikimedia_maps_licence_metadata():
    session = Mock()
    session.get.return_value.json.return_value = {
        "query": {"pages": {"1": {
            "title": "File:Clipper diagram.jpg",
            "imageinfo": [{
                "url": "https://upload.wikimedia.org/wikipedia/commons/a/a1/clipper.jpg",
                "thumburl": "https://upload.wikimedia.org/wikipedia/commons/thumb/a/a1/clipper.jpg",
                "extmetadata": {
                    "Artist": {"value": "Example Creator"},
                    "LicenseShortName": {"value": "CC BY-SA 4.0"},
                    "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"},
                },
            }],
        }}}
    }
    results = search_wikimedia("clipper anatomy", session=session)
    assert len(results) == 1
    assert results[0]["license"] == "CC BY-SA 4.0"
    assert results[0]["creator"] == "Example Creator"
    assert results[0]["source"] == "wikimedia_commons"


def test_openverse_maps_result_and_rejects_unknown_host():
    session = Mock()
    session.get.return_value.json.return_value = {"results": [
        {"title": "Clipper parts", "url": "https://images.unsplash.com/photo.jpg",
         "thumbnail": "https://images.unsplash.com/thumb.jpg", "creator": "Maker",
         "license": "by", "license_url": "https://creativecommons.org/licenses/by/4.0/",
         "foreign_landing_url": "https://openverse.org/item/1"},
        {"title": "Bad", "url": "https://example.org/no.jpg"},
    ]}
    results = search_openverse("clipper", session=session)
    assert len(results) == 1
    assert results[0]["creator"] == "Maker"
    assert results[0]["license"] == "by"


def test_download_requires_licence_and_source_page():
    with pytest.raises(MediaResearchError):
        download_educational_asset({"download_url": "https://upload.wikimedia.org/a.jpg"}, "/tmp/a.jpg")


def test_download_rejects_non_media_response():
    session = Mock()
    response = Mock()
    response.headers = {"Content-Type": "text/html"}
    session.get.return_value = response
    response.raise_for_status.return_value = None
    with pytest.raises(MediaResearchError):
        download_educational_asset({
            "download_url": "https://upload.wikimedia.org/a.jpg",
            "license": "CC BY 4.0",
            "source_page": "https://commons.wikimedia.org/wiki/File:A",
        }, "/tmp/afrigen-media-test.jpg", session=session)


def test_search_aggregator_deduplicates(monkeypatch):
    import services.educational_media_research as research
    base = {
        "source": "test", "title": "clipper anatomy", "media_type": "image",
        "preview_url": None, "download_url": "https://upload.wikimedia.org/a.jpg",
        "creator": "Maker", "license": "CC BY 4.0", "license_url": "https://license.test",
        "attribution": "", "source_page": "https://commons.wikimedia.org/wiki/File:A",
    }
    monkeypatch.setattr(research, "search_wikimedia", lambda *a, **k: [dict(base)])
    monkeypatch.setattr(research, "search_openverse", lambda *a, **k: [dict(base)])
    monkeypatch.setattr(research, "search_pixabay", lambda *a, **k: [])
    results = search_educational_media("clipper anatomy", limit=5)
    assert len(results) == 1
    assert results[0]["relevance"] == 1.0


def test_search_rejects_blank_query():
    with pytest.raises(MediaResearchError):
        search_educational_media("   ")


def test_download_rejects_redirect_to_unapproved_host():
    session = Mock()
    response = Mock()
    response.status_code = 302
    response.headers = {"Location": "https://example.com/steal"}
    session.get.return_value = response
    with pytest.raises(MediaResearchError, match="redirected"):
        download_educational_asset({
            "download_url": "https://upload.wikimedia.org/a.jpg",
            "license": "CC BY 4.0",
            "source_page": "https://commons.wikimedia.org/wiki/File:A",
        }, "/tmp/afrigen-redirect-test.jpg", session=session)
    session.get.assert_called_once()


def test_download_follows_only_approved_redirects():
    session = Mock()
    redirect = Mock(status_code=302, headers={"Location": "https://upload.wikimedia.org/b.jpg"})
    final = Mock(status_code=200, headers={"Content-Type": "image/jpeg"})
    final.iter_content.return_value = [b"image-bytes"]
    session.get.side_effect = [redirect, final]
    with tempfile.TemporaryDirectory() as folder:
        target = os.path.join(folder, "asset.jpg")
        result = download_educational_asset({
            "download_url": "https://upload.wikimedia.org/a.jpg",
            "license": "CC BY 4.0",
            "source_page": "https://commons.wikimedia.org/wiki/File:A",
        }, target, session=session)
        assert result["bytes"] == len(b"image-bytes")
        assert os.path.exists(target)
    assert session.get.call_count == 2


def test_normalise_strips_html_from_creator_and_title():
    result = _normalise_result({
        "url": "https://upload.wikimedia.org/file.jpg",
        "title": "<b>Clipper</b>",
        "creator": "<i>Artist</i>",
    }, "test")
    assert result["title"] == "Clipper"
    assert result["creator"] == "Artist"


def test_relevance_filter_rejects_unrelated_video_titles():
    from services.educational_media_research import is_relevant_media_result

    assert is_relevant_media_result(
        "solar panel voltage",
        {"title": "Solar panel voltage demonstration on rooftop"},
    ) is True
    assert is_relevant_media_result(
        "solar panel voltage",
        {"title": "Cooking soup in kitchen"},
    ) is False


def test_search_educational_videos_isolates_provider_failures(monkeypatch):
    import services.educational_media_research as research

    sample_video = {
        "source": "pexels",
        "title": "Water cycle rain evaporation clouds",
        "media_type": "video",
        "preview_url": None,
        "download_url": "https://videos.pexels.com/video-files/123/water.mp4",
        "creator": "Creator",
        "license": "Pexels License",
        "license_url": "https://www.pexels.com/license/",
        "attribution": "",
        "source_page": "https://www.pexels.com/video/123/",
    }
    monkeypatch.setattr(research, "search_pexels_videos", lambda *a, **k: [dict(sample_video)])
    monkeypatch.setattr(research, "search_pixabay", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("timeout")))
    monkeypatch.setattr(research, "search_wikimedia_videos", lambda *a, **k: [])
    monkeypatch.setattr(research, "search_nasa_videos", lambda *a, **k: [])
    monkeypatch.setattr(research, "search_internet_archive_videos", lambda *a, **k: [])

    out = research.search_educational_videos("water cycle evaporation", limit=5)
    assert len(out["results"]) == 1
    assert out["results"][0]["source"] == "pexels"
    assert out["results"][0]["relevant"] is True
    assert any(a["provider"] == "pixabay" and a["ok"] is False for a in out["attempts"])

def test_pixabay_is_searched_before_other_free_sources(monkeypatch):
    from services import educational_media_research as research

    calls = []
    monkeypatch.setattr(research, "search_pixabay", lambda *a, **k: calls.append("pixabay") or [])
    monkeypatch.setattr(research, "search_wikimedia", lambda *a, **k: calls.append("wikimedia") or [])
    monkeypatch.setattr(research, "search_openverse", lambda *a, **k: calls.append("openverse") or [])

    research.search_educational_media("barber taper fade", media_type="image", limit=5)

    assert calls == ["pixabay", "wikimedia", "openverse"]


def test_pixabay_video_provider_runs_before_pexels(monkeypatch):
    from services import educational_media_research as research

    calls = []
    monkeypatch.setattr(research, "search_pixabay", lambda *a, **k: calls.append("pixabay") or [])
    monkeypatch.setattr(research, "search_pexels_videos", lambda *a, **k: calls.append("pexels") or [])
    monkeypatch.setattr(research, "search_wikimedia_videos", lambda *a, **k: calls.append("wikimedia") or [])
    monkeypatch.setattr(research, "search_nasa_videos", lambda *a, **k: calls.append("nasa") or [])
    monkeypatch.setattr(research, "search_internet_archive_videos", lambda *a, **k: calls.append("archive") or [])

    research.search_educational_videos("barber taper fade", limit=5)

    assert calls[:2] == ["pixabay", "pexels"]
