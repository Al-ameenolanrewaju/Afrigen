"""Free, licence-aware media discovery for Educational Studio.

Searches Wikimedia Commons and Openverse without paid AI services. Pixabay is
optional and activated only when PIXABAY_API_KEY is configured. Search results
are metadata only; downloads are explicit, size-limited and host-allowlisted.
"""
from __future__ import annotations

import mimetypes
import html
import os
import re
from typing import Any
from urllib.parse import urlparse

import requests

TIMEOUT = (10, 45)
MAX_DOWNLOAD_BYTES = 80 * 1024 * 1024
USER_AGENT = "AfrigenEducationalStudio/1.0 (educational media research)"
ALLOWED_HOSTS = {
    "upload.wikimedia.org",
    "images.unsplash.com",
    "media.openverse.org",
    "cdn.pixabay.com",
    "videos.pexels.com",
    "player.vimeo.com",
    "archive.org",
    "images-assets.nasa.gov",
}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".ogv"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"}

_RELEVANCE_STOP_WORDS = {
    "a", "an", "and", "are", "at", "by", "close", "comparison", "demonstration",
    "demonstrates", "for", "from", "in", "into", "is", "it", "of", "on", "or",
    "show", "showing", "the", "to", "using", "with", "video", "footage", "shot",
    "camera", "scene", "visual", "direction", "macro", "side", "view", "overview",
    "professional", "high", "definition", "real", "time", "making", "process",
}


class MediaResearchError(ValueError):
    """Raised when a media source or downloaded asset cannot be trusted."""


def _clean_query(value: str) -> str:
    query = re.sub(r"\s+", " ", str(value or "")).strip()
    if not query or len(query) > 240:
        raise MediaResearchError("Enter a search phrase between 1 and 240 characters.")
    return query


def _normalise_result(item: dict[str, Any], source: str) -> dict[str, Any] | None:
    url = item.get("url") or item.get("download") or item.get("preview_url")
    if not url or urlparse(url).scheme != "https":
        return None
    parsed = urlparse(url)
    if parsed.hostname not in ALLOWED_HOSTS:
        return None

    license_name = item.get("license") or item.get("license_name") or ""
    license_url = item.get("license_url") or item.get("license_version") or ""
    title = html.unescape(re.sub(r"<[^>]*>", "", str(item.get("title") or "Untitled media"))).strip()
    return {
        "source": source,
        "title": title[:240],
        "media_type": item.get("media_type") or item.get("type") or "image",
        "preview_url": item.get("thumbnail") or item.get("thumbnail_url") or item.get("preview_url"),
        "download_url": url,
        "creator": html.unescape(re.sub(r"<[^>]*>", "", str(item.get("creator") or item.get("author") or "")))[:160],
        "license": str(license_name)[:100],
        "license_url": str(license_url)[:500],
        "attribution": html.unescape(re.sub(r"<[^>]*>", "", str(item.get("attribution") or "")))[:500],
        "source_page": str(item.get("foreign_landing_url") or item.get("page_url") or "")[:1000],
    }


def search_wikimedia(
    query: str,
    limit: int = 8,
    session=requests,
    timeout=TIMEOUT,
    videos_only: bool = False,
) -> list[dict[str, Any]]:
    """Search Commons files and return direct URLs with licence metadata."""
    query = _clean_query(query)
    search_term = f"{query} filetype:video" if videos_only else query
    params = {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": search_term, "gsrnamespace": 6, "gsrlimit": max(1, min(int(limit), 20)),
        "prop": "imageinfo", "iiprop": "url|mime|extmetadata", "iiurlwidth": 640,
    }
    response = session.get(
        "https://commons.wikimedia.org/w/api.php", params=params,
        headers={"User-Agent": USER_AGENT}, timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    pages = (payload.get("query") or {}).get("pages") or {}
    results = []
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        mime = str(info.get("mime") or "").lower()
        ext = os.path.splitext(urlparse(info.get("url") or "").path)[1].lower()
        is_video = mime.startswith("video/") or (not mime.startswith("audio/") and ext in VIDEO_EXTENSIONS)
        if videos_only and not is_video:
            continue

        def field(name: str) -> str:
            return str((meta.get(name) or {}).get("value") or "")

        item = {
            "title": page.get("title", "").replace("File:", ""),
            "url": info.get("url"),
            "thumbnail": info.get("thumburl"),
            "creator": field("Artist"),
            "license": field("LicenseShortName"),
            "license_url": field("LicenseUrl"),
            "attribution": field("Attribution"),
            "source_page": "https://commons.wikimedia.org/wiki/" + str(page.get("title", "")).replace(" ", "_"),
            "media_type": "video" if is_video else "image",
        }
        normalised = _normalise_result(item, "wikimedia_commons")
        if normalised:
            results.append(normalised)
    return results


def search_wikimedia_videos(query: str, limit: int = 8, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search Wikimedia Commons specifically for openly licensed video files."""
    return search_wikimedia(query, limit=limit, session=session, timeout=timeout, videos_only=True)


def search_openverse(query: str, media_type: str = "images", limit: int = 8, session=requests) -> list[dict[str, Any]]:
    """Search openly licensed Openverse images or audio/video results."""
    query = _clean_query(query)
    if media_type not in {"images", "audio"}:
        raise MediaResearchError("Openverse supports images or audio in this search adapter.")
    response = session.get(
        f"https://api.openverse.org/v1/{media_type}/",
        params={"q": query, "page_size": max(1, min(int(limit), 20))},
        headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT,
    )
    response.raise_for_status()
    results = []
    for item in response.json().get("results", []):
        normalised = _normalise_result({
            "title": item.get("title"),
            "url": item.get("url"),
            "thumbnail": item.get("thumbnail"),
            "creator": item.get("creator"),
            "license": item.get("license"),
            "license_url": item.get("license_url"),
            "attribution": item.get("attribution"),
            "foreign_landing_url": item.get("foreign_landing_url"),
            "media_type": "image" if media_type == "images" else "audio",
        }, "openverse")
        if normalised:
            results.append(normalised)
    return results


def search_pixabay(query: str, media_type: str = "all", limit: int = 8, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search Pixabay when the owner supplies a free API key."""
    api_key = (os.environ.get("PIXABAY_API_KEY") or "").strip()
    if not api_key:
        return []
    query = _clean_query(query)
    if media_type not in {"all", "image", "video"}:
        raise MediaResearchError("Unsupported Pixabay media type.")
    endpoint = "https://pixabay.com/api/videos/" if media_type == "video" else "https://pixabay.com/api/"
    params = {"key": api_key, "q": query, "per_page": max(3, min(int(limit), 20))}
    if media_type == "all":
        params["image_type"] = "all"
    response = session.get(endpoint, params=params, headers={"User-Agent": USER_AGENT}, timeout=timeout)
    response.raise_for_status()
    results = []
    for item in response.json().get("hits", []):
        video_files = item.get("videos") or {}
        video_url = (video_files.get("medium") or video_files.get("small") or {}).get("url")
        url = video_url or item.get("largeImageURL") or item.get("webformatURL")
        normalised = _normalise_result({
            "title": item.get("tags") or "Pixabay media",
            "url": url,
            "thumbnail": item.get("userImageURL") or item.get("previewURL"),
            "creator": item.get("user"),
            "license": "Pixabay Content License",
            "license_url": "https://pixabay.com/service/license-summary/",
            "source_page": item.get("pageURL"),
            "media_type": "video" if video_url else "image",
        }, "pixabay")
        if normalised:
            results.append(normalised)
    return results


def search_pexels_videos(query: str, limit: int = 8, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search Pexels videos when PEXELS_API_KEY is configured."""
    api_key = (os.environ.get("PEXELS_API_KEY") or "").strip()
    if not api_key:
        return []
    query = _clean_query(query)
    response = session.get(
        "https://api.pexels.com/videos/search",
        params={"query": query, "per_page": max(1, min(int(limit), 15)), "orientation": "landscape"},
        headers={"Authorization": api_key, "User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    results = []
    for item in response.json().get("videos", []):
        files = sorted(
            (entry for entry in (item.get("video_files") or []) if entry.get("link")),
            key=lambda entry: (entry.get("width") or 0) * (entry.get("height") or 0),
            reverse=True,
        )
        if not files:
            continue
        preferred = next((f for f in files if (f.get("width") or 0) <= 1920), files[0])
        slug_title = re.sub(r"[-_]+", " ", urlparse(item.get("url") or "").path.strip("/").split("/")[-1])
        slug_title = re.sub(r"\b\d+\b$", "", slug_title).strip()
        normalised = _normalise_result({
            "title": slug_title or "Pexels video",
            "url": preferred.get("link"),
            "thumbnail": item.get("image"),
            "creator": (item.get("user") or {}).get("name"),
            "license": "Pexels License",
            "license_url": "https://www.pexels.com/license/",
            "source_page": item.get("url"),
            "media_type": "video",
        }, "pexels")
        if normalised:
            results.append(normalised)
    return results


def search_internet_archive_videos(query: str, limit: int = 4, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search public Internet Archive moving-image items and resolve licensed MP4 files."""
    query = _clean_query(query)
    response = session.get(
        "https://archive.org/advancedsearch.php",
        params={
            "q": f'mediatype:movies AND ({query})',
            "fl[]": ["identifier", "title", "licenseurl", "creator"],
            "rows": max(1, min(int(limit), 6)),
            "page": 1,
            "output": "json",
        },
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    docs = (response.json().get("response") or {}).get("docs") or []
    results = []
    for doc in docs:
        identifier = str(doc.get("identifier") or "").strip()
        license_url = doc.get("licenseurl") or ""
        if not identifier or not license_url:
            continue
        try:
            meta_resp = session.get(
                f"https://archive.org/metadata/{identifier}",
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
            )
            meta_resp.raise_for_status()
            metadata = meta_resp.json()
        except Exception:
            continue
        metadata_license = (metadata.get("metadata") or {}).get("licenseurl") or license_url
        if not metadata_license:
            continue
        candidates = [
            entry for entry in (metadata.get("files") or [])
            if str(entry.get("name") or "").lower().endswith((".mp4", ".webm", ".mov"))
            and not entry.get("private")
            and entry.get("source") != "metadata"
        ]
        candidates.sort(key=lambda e: ("mp4" in str(e.get("name", "")).lower(), int(e.get("size") or 0) > 0), reverse=True)
        if not candidates:
            continue
        filename = str(candidates[0].get("name") or "")
        normalised = _normalise_result({
            "title": doc.get("title") or identifier,
            "url": f"https://archive.org/download/{identifier}/{filename}",
            "creator": doc.get("creator") or (metadata.get("metadata") or {}).get("creator", ""),
            "license": str(metadata_license),
            "license_url": str(metadata_license),
            "source_page": f"https://archive.org/details/{identifier}",
            "media_type": "video",
        }, "internet_archive")
        if normalised:
            results.append(normalised)
    return results


def search_nasa_videos(query: str, limit: int = 4, session=requests, timeout=TIMEOUT) -> list[dict[str, Any]]:
    """Search NASA's public media API and resolve downloadable video assets."""
    query = _clean_query(query)
    response = session.get(
        "https://images-api.nasa.gov/search",
        params={"q": query, "media_type": "video", "page": 1, "page_size": max(1, min(int(limit), 6))},
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    response.raise_for_status()
    items = (response.json().get("collection") or {}).get("items") or []
    results = []
    for item in items:
        data = (item.get("data") or [{}])[0]
        nasa_id = str(data.get("nasa_id") or "").strip()
        title = data.get("title") or ""
        if not nasa_id or not title:
            continue
        try:
            manifest = session.get(
                f"https://images-api.nasa.gov/asset/{nasa_id}",
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
            )
            manifest.raise_for_status()
            asset_items = (manifest.json().get("collection") or {}).get("items") or []
        except Exception:
            continue
        video_urls = [
            str(entry.get("href") or "")
            for entry in asset_items
            if urlparse(str(entry.get("href") or "")).hostname == "images-assets.nasa.gov"
            and re.search(r"\.(mp4|mov|webm)(?:$|[?#])", str(entry.get("href") or ""), re.I)
        ]
        if not video_urls:
            continue
        video_urls.sort(key=lambda u: (".mp4" in u.lower(), "medium" in u.lower()), reverse=True)
        normalised = _normalise_result({
            "title": title,
            "url": video_urls[0],
            "creator": data.get("secondary_creator") or data.get("center") or "NASA",
            "license": "NASA media — verify item-specific credit and usage notes",
            "license_url": "https://www.nasa.gov/nasa-brand-center/images-and-media/",
            "source_page": f"https://images.nasa.gov/details/{nasa_id}",
            "media_type": "video",
        }, "nasa")
        if normalised:
            results.append(normalised)
    return results


def _relevance_terms(value: str) -> set[str]:
    """Return meaningful, lightly normalized words for conservative title matching."""
    terms = set()
    for word in re.findall(r"[a-z0-9]+", str(value or "").lower()):
        if len(word) < 3 or word in _RELEVANCE_STOP_WORDS:
            continue
        if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
            word = word[:-1]
        terms.add(word)
    return terms


def is_relevant_media_result(query: str, item: dict[str, Any], minimum_matches: int = 2) -> bool:
    """Reject technically valid media whose title does not describe the requested subject."""
    query_terms = _relevance_terms(query)
    title_terms = _relevance_terms(item.get("title") or "")
    if not query_terms or not title_terms:
        return False
    matched = len(query_terms & title_terms)
    required = min(max(1, minimum_matches), len(query_terms))
    item["relevance_matches"] = matched
    item["relevance_terms"] = len(query_terms)
    return matched >= required and (matched / len(query_terms)) >= 0.5


def search_educational_videos(query: str, limit: int = 8, timeout=(3, 5)) -> dict[str, Any]:
    """Search verified moving-video providers with bounded timeouts and strict relevance checks."""
    query = _clean_query(query)
    providers = [
        ("pexels", search_pexels_videos),
        ("pixabay", lambda q, limit=limit, timeout=timeout: search_pixabay(q, media_type="video", limit=limit, timeout=timeout)),
        ("wikimedia_commons", search_wikimedia_videos),
        ("nasa", search_nasa_videos),
        ("internet_archive", search_internet_archive_videos),
    ]
    results: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    for name, fn in providers:
        try:
            items = fn(query, limit=limit, timeout=timeout)
            attempts.append({"provider": name, "count": len(items), "ok": True})
            results.extend(items)
        except Exception as exc:
            attempts.append({"provider": name, "count": 0, "ok": False, "error": str(exc)[:140]})

    seen = set()
    unique: list[dict[str, Any]] = []
    for item in results:
        if item.get("media_type") != "video":
            continue
        url = item["download_url"]
        if url in seen:
            continue
        seen.add(url)
        relevant = is_relevant_media_result(query, item)
        item["relevant"] = relevant
        item["relevance"] = round(
            (item.get("relevance_matches") or 0) / max(1, item.get("relevance_terms") or 1),
            2,
        )
        unique.append(item)

    unique.sort(key=lambda item: (bool(item.get("relevant")), item["relevance"], bool(item.get("license"))), reverse=True)
    return {"results": unique[: max(1, min(int(limit) * 2, 24))], "attempts": attempts}


def search_educational_media(query: str, media_type: str = "all", limit: int = 8) -> list[dict[str, Any]]:
    """Aggregate free sources, deduplicate URLs and rank exact title matches first."""
    query = _clean_query(query)
    if media_type not in {"all", "image", "video"}:
        raise MediaResearchError("Media type must be all, image or video.")
    results: list[dict[str, Any]] = []
    # Commons is the primary source for diagrams and technical reference images.
    results.extend(search_wikimedia(query, limit=limit))
    if media_type != "video":
        results.extend(search_openverse(query, media_type="images", limit=limit))
    results.extend(search_pixabay(query, media_type=media_type, limit=limit))

    seen = set()
    unique = []
    terms = set(query.lower().split())
    for item in results:
        url = item["download_url"]
        if url in seen:
            continue
        seen.add(url)
        title_terms = set(item["title"].lower().split())
        item["relevance"] = round(len(terms & title_terms) / max(1, len(terms)), 2)
        unique.append(item)
    unique.sort(key=lambda item: (item["relevance"], bool(item["license"])), reverse=True)
    return unique[: max(1, min(int(limit) * 3, 40))]


def download_educational_asset(asset: dict[str, Any], destination: str, session=requests) -> dict[str, Any]:
    """Download a selected search result with strict host, type and size checks."""
    url = str(asset.get("download_url") or "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise MediaResearchError("This download host is not approved.")
    if not asset.get("license") or not asset.get("source_page"):
        raise MediaResearchError("The asset is missing required licence or source information.")

    # Validate every redirect target to prevent an allowlisted URL from redirecting
    # downloads to an arbitrary host or private network endpoint.
    current_url = url
    response = None
    for _ in range(4):
        parsed_current = urlparse(current_url)
        if parsed_current.scheme != "https" or parsed_current.hostname not in ALLOWED_HOSTS:
            raise MediaResearchError("The download redirected to a host that is not approved.")
        response = session.get(
            current_url, headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT, stream=True, allow_redirects=False,
        )
        if response.status_code not in {301, 302, 303, 307, 308}:
            break
        next_url = response.headers.get("Location")
        if not next_url:
            raise MediaResearchError("The media source returned an invalid redirect.")
        from urllib.parse import urljoin
        current_url = urljoin(current_url, next_url)
    else:
        raise MediaResearchError("The media source exceeded the redirect limit.")
    if response is None:
        raise MediaResearchError("The media source returned no response.")
    response.raise_for_status()
    content_type = (response.headers.get("Content-Type") or "").split(";")[0].lower()
    if not (content_type.startswith("image/") or content_type.startswith("video/")):
        raise MediaResearchError("The source did not return an image or video file.")
    suffix = os.path.splitext(urlparse(current_url).path)[1].lower()
    allowed_extensions = VIDEO_EXTENSIONS if content_type.startswith("video/") else IMAGE_EXTENSIONS
    if suffix and suffix not in allowed_extensions:
        raise MediaResearchError("The downloaded file extension does not match its media type.")

    total = 0
    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    try:
        with open(destination, "wb") as output:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise MediaResearchError("Asset exceeds the 80 MB download limit.")
                output.write(chunk)
        if total == 0:
            raise MediaResearchError("The source returned an empty file.")
    except Exception:
        if os.path.exists(destination):
            os.remove(destination)
        raise
    return {
        "path": destination,
        "bytes": total,
        "content_type": content_type,
        "license": asset["license"],
        "license_url": asset.get("license_url", ""),
        "creator": asset.get("creator", ""),
        "source_page": asset["source_page"],
    }
