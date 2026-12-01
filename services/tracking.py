"""Country GeoIP & Acquisition Source Attribution Tracking Service.

Rebuilt to avoid single-provider rate limits and proxy IP misdetection behind
Render/Cloudflare reverse proxies:
1. Extracts the true public client IP from CF-Connecting-IP, X-Forwarded-For, etc.
2. Uses CDN edge headers (CF-IPCountry, X-Vercel-IP-Country, etc.) first (0ms latency).
3. Falls back across multiple zero-cost GeoIP APIs with short timeouts and 24h LRU/TTL caching.
4. Captures and normalizes signup attribution (UTM, click IDs, referrals, external referrers).
"""

import ipaddress
import logging
import os
import re
import threading
import time
from typing import Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

# Complete common ISO 3166-1 alpha-2 -> Country Name map for instant CDN header resolution
ISO_COUNTRY_NAMES = {
    "NG": "Nigeria",
    "GH": "Ghana",
    "KE": "Kenya",
    "ZA": "South Africa",
    "EG": "Egypt",
    "ET": "Ethiopia",
    "TZ": "Tanzania",
    "UG": "Uganda",
    "RW": "Rwanda",
    "CM": "Cameroon",
    "SN": "Senegal",
    "CI": "Ivory Coast",
    "MA": "Morocco",
    "DZ": "Algeria",
    "TN": "Tunisia",
    "AO": "Angola",
    "ZM": "Zambia",
    "ZW": "Zimbabwe",
    "BW": "Botswana",
    "NA": "Namibia",
    "BJ": "Benin",
    "TG": "Togo",
    "US": "United States",
    "GB": "United Kingdom",
    "CA": "Canada",
    "DE": "Germany",
    "FR": "France",
    "NL": "Netherlands",
    "IE": "Ireland",
    "IT": "Italy",
    "ES": "Spain",
    "PT": "Portugal",
    "SE": "Sweden",
    "NO": "Norway",
    "CH": "Switzerland",
    "BE": "Belgium",
    "AT": "Austria",
    "PL": "Poland",
    "AU": "Australia",
    "NZ": "New Zealand",
    "IN": "India",
    "PK": "Pakistan",
    "BD": "Bangladesh",
    "PH": "Philippines",
    "ID": "Indonesia",
    "MY": "Malaysia",
    "SG": "Singapore",
    "AE": "United Arab Emirates",
    "SA": "Saudi Arabia",
    "QA": "Qatar",
    "BR": "Brazil",
    "MX": "Mexico",
    "AR": "Argentina",
    "CO": "Colombia",
    "JP": "Japan",
    "KR": "South Korea",
    "CN": "China",
    "TR": "Turkey",
    "IL": "Israel",
}

_GEO_CACHE = {}
_GEO_CACHE_LOCK = threading.Lock()
_GEO_CACHE_TTL_SECONDS = 86400  # 24 hours
_GEO_CACHE_MAX_SIZE = 4096

_SOCIAL_DOMAIN_ALIASES = (
    ("facebook.com", "facebook"),
    ("fb.com", "facebook"),
    ("instagram.com", "instagram"),
    ("twitter.com", "twitter"),
    ("x.com", "twitter"),
    ("t.co", "twitter"),
    ("youtube.com", "youtube"),
    ("youtu.be", "youtube"),
    ("tiktok.com", "tiktok"),
    ("linkedin.com", "linkedin"),
    ("lnkd.in", "linkedin"),
    ("t.me", "telegram"),
    ("telegram.org", "telegram"),
    ("whatsapp.com", "whatsapp"),
    ("wa.me", "whatsapp"),
    ("google.", "google"),
    ("bing.com", "bing"),
    ("duckduckgo.com", "duckduckgo"),
    ("yahoo.com", "yahoo"),
    ("reddit.com", "reddit"),
    ("threads.net", "threads"),
    ("pinterest.", "pinterest"),
)


def _is_public_ip(ip_str: str) -> bool:
    """Return True if ip_str is a valid public routable IPv4/IPv6 address."""
    if not ip_str:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str.strip())
        return not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        )
    except ValueError:
        return False


def get_client_ip(req) -> Optional[str]:
    """Extract the real client IP address safely behind proxies and CDNs."""
    if req is None:
        return None

    # 1. Single-value CDN headers are the most trustworthy client IP indicators
    for header in ("CF-Connecting-IP", "True-Client-IP", "X-Real-IP"):
        val = (req.headers.get(header) or "").strip()
        if val:
            candidate = val.split(",")[0].strip()
            if _is_public_ip(candidate):
                return candidate

    # 2. X-Forwarded-For chain: leftmost public IP is the original client
    xff = req.headers.get("X-Forwarded-For") or ""
    if xff:
        for part in xff.split(","):
            candidate = part.strip()
            if _is_public_ip(candidate):
                return candidate

    # 3. Direct remote_addr fallback
    remote = (getattr(req, "remote_addr", None) or "").strip()
    if remote:
        return remote
    return None


def resolve_country_code(code: Optional[str]) -> Optional[str]:
    """Convert an ISO 3166-1 alpha-2 code (e.g. 'NG') into its full country name."""
    if not code:
        return None
    cleaned = code.strip().upper()
    if len(cleaned) != 2 or cleaned in ("XX", "T1", "--"):
        return None
    if cleaned in ISO_COUNTRY_NAMES:
        return ISO_COUNTRY_NAMES[cleaned]
    return cleaned


def _get_cached_country(ip: str) -> Optional[str]:
    now = time.monotonic()
    with _GEO_CACHE_LOCK:
        entry = _GEO_CACHE.get(ip)
        if not entry:
            return None
        country, cached_at = entry
        if now - cached_at > _GEO_CACHE_TTL_SECONDS:
            _GEO_CACHE.pop(ip, None)
            return None
        return country


def _set_cached_country(ip: str, country: str):
    if not ip or not country:
        return
    now = time.monotonic()
    with _GEO_CACHE_LOCK:
        if len(_GEO_CACHE) >= _GEO_CACHE_MAX_SIZE:
            # Evict oldest ~10%
            oldest_keys = sorted(_GEO_CACHE.keys(), key=lambda k: _GEO_CACHE[k][1])[:400]
            for key in oldest_keys:
                _GEO_CACHE.pop(key, None)
        _GEO_CACHE[ip] = (country, now)


def get_country_from_ip(ip: Optional[str], allow_network: bool = True) -> str:
    """Resolve a public IP address to a country name using resilient multi-provider GeoIP."""
    if not ip or not _is_public_ip(ip):
        return "Unknown"

    cached = _get_cached_country(ip)
    if cached:
        return cached

    if not allow_network:
        return "Unknown"

    providers = [
        ("ipwho.is", f"https://ipwho.is/{ip}", lambda d: d.get("country") if d.get("success", True) else None),
        ("ip-api", f"http://ip-api.com/json/{ip}?fields=status,country", lambda d: d.get("country") if d.get("status") == "success" else None),
        ("country.is", f"https://api.country.is/{ip}", lambda d: resolve_country_code(d.get("country"))),
        ("ipapi.co", f"https://ipapi.co/{ip}/json/", lambda d: d.get("country_name")),
    ]

    for name, url, extractor in providers:
        try:
            resp = requests.get(
                url,
                timeout=1.8,
                headers={"User-Agent": "Afrigen-GeoTracker/2.0", "Accept": "application/json"},
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            if isinstance(data, dict):
                country = extractor(data)
                if country and isinstance(country, str) and country.strip().lower() not in ("", "unknown", "none"):
                    clean_country = country.strip()[:100]
                    _set_cached_country(ip, clean_country)
                    return clean_country
        except Exception as exc:
            logger.debug("GeoIP provider %s failed for %s: %s", name, ip, exc)
            continue

    return "Unknown"


def get_country_from_request(req, allow_network: bool = True) -> str:
    """Resolve country accurately from CDN headers first, then GeoIP lookup on client IP."""
    if req is None:
        return "Unknown"

    # 1. Edge CDN / Proxy country headers (zero network call, instant, accurate)
    for header in ("CF-IPCountry", "X-Vercel-IP-Country", "CloudFront-Viewer-Country", "X-Country-Code"):
        code = req.headers.get(header)
        resolved = resolve_country_code(code)
        if resolved:
            return resolved

    # 2. Extract real public client IP & resolve via GeoIP cascade
    client_ip = get_client_ip(req)
    return get_country_from_ip(client_ip, allow_network=allow_network)


def _slugify_source(raw: str, max_len: int = 120) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", (raw or "").strip()).strip("-").lower()
    return cleaned[:max_len]


def _classify_referrer_host(host: str) -> str:
    host_l = (host or "").strip().lower()
    if not host_l:
        return "direct"
    for suffix, label in _SOCIAL_DOMAIN_ALIASES:
        if suffix in host_l:
            return label
    return host_l[:120]


def resolve_visit_source(req) -> str:
    """Resolve WebsiteVisit source consistently with existing UTM/referrer tracking."""
    if req is None:
        return "direct"

    for param in ("utm_source", "source", "src", "via"):
        val = req.args.get(param)
        if val:
            slug = _slugify_source(val)
            if slug:
                return slug

    if req.args.get("fbclid"):
        return "facebook"
    if req.args.get("gclid"):
        return "google"
    if req.args.get("ttclid"):
        return "tiktok"
    if req.args.get("igshid"):
        return "instagram"

    referrer_host = urlparse(req.referrer or "").hostname
    current_host = urlparse(getattr(req, "host_url", "") or "").hostname
    if referrer_host and referrer_host.lower() != (current_host or "").lower():
        return referrer_host.lower()[:120]
    if req.args.get("ref"):
        return "referral"
    return "direct"


def resolve_signup_source(req, sess=None, default: str = "direct") -> str:
    """Determine normalized acquisition source for a new User registration."""
    if sess is not None:
        saved = (sess.get("signup_source") or "").strip()
        if saved and saved.lower() != "direct":
            return saved[:100]

    if req is not None:
        for param in ("utm_source", "source", "src", "via"):
            val = req.args.get(param)
            if val:
                slug = _slugify_source(val, max_len=100)
                if slug:
                    return slug

        if req.args.get("fbclid"):
            return "facebook"
        if req.args.get("gclid"):
            return "google"
        if req.args.get("ttclid"):
            return "tiktok"
        if req.args.get("igshid"):
            return "instagram"

        if req.args.get("ref") or (sess is not None and sess.get("ref_code")):
            return "referral"

        referrer_host = urlparse(req.referrer or "").hostname
        current_host = urlparse(getattr(req, "host_url", "") or "").hostname
        if referrer_host and referrer_host.lower() != (current_host or "").lower():
            return _classify_referrer_host(referrer_host)[:100]

    return default
