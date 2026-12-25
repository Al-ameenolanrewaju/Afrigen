"""Server-side validation helpers for text inputs, HTML fields, emails, and file uploads."""
import os
import re
from urllib.parse import urlparse

from email_validator import EmailNotValidError, validate_email
from PIL import Image, UnidentifiedImageError
from werkzeug.utils import secure_filename

ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
ALLOWED_IMAGE_FORMATS = {"PNG", "JPEG", "WEBP"}
ALLOWED_IMAGE_MIMETYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
MAX_IMAGE_WIDTH = 8192
MAX_IMAGE_HEIGHT = 8192

# Patterns indicative of active script / XSS injection payloads.
_SCRIPT_PATTERNS = (
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"<\s*/\s*script\s*>", re.IGNORECASE),
    re.compile(r"<\s*(?:iframe|object|embed|applet|base|meta|link|form)\b", re.IGNORECASE),
    re.compile(r"<\s*svg\b[^>]*\bon[a-z]+\s*=", re.IGNORECASE),
    re.compile(r"\bon(?:load|error|click|mouseover|mouseout|focus|blur|submit|change|input|keydown|keyup|keypress|animationstart|toggle)\s*=", re.IGNORECASE),
    re.compile(r"(?:javascript|vbscript)\s*:", re.IGNORECASE),
    re.compile(r"data\s*:\s*text/html", re.IGNORECASE),
    re.compile(r"expression\s*\(", re.IGNORECASE),
)

_HTML_TAG_RE = re.compile(r"(?is)<[^>]+>")


def contains_script_payload(value) -> bool:
    """Return True if value contains script tags, event handlers, or script URI schemes."""
    if value is None:
        return False
    text = str(value).replace("\x00", "")
    return any(pat.search(text) for pat in _SCRIPT_PATTERNS)


def validate_clean_text(
    value,
    *,
    field_name="Input",
    required=False,
    min_length=0,
    max_length=2000,
    strip_tags=True,
    allow_meta_tags=False,
):
    """Validate and clean a user-supplied text field, rejecting scripts and overlong values.

    Returns (ok: bool, cleaned_or_error: str).
    """
    raw = "" if value is None else str(value).replace("\x00", "").strip()
    if allow_meta_tags:
        # Video topics may include literal Open Graph metadata examples.
        # Continue rejecting scripts, active embeds, event handlers, and script URLs.
        unsafe_patterns = _SCRIPT_PATTERNS[:2] + _SCRIPT_PATTERNS[3:]
        has_unsafe_payload = any(pattern.search(raw) for pattern in unsafe_patterns)
    else:
        has_unsafe_payload = contains_script_payload(raw)
    if has_unsafe_payload:
        return False, f"{field_name} contains disallowed script or HTML content."
    cleaned = _HTML_TAG_RE.sub("", raw).strip() if strip_tags else raw
    if required and not cleaned:
        return False, f"{field_name} is required."
    if cleaned and min_length and len(cleaned) < min_length:
        return False, f"{field_name} must be at least {min_length} characters."
    if max_length is not None and len(cleaned) > max_length:
        return False, f"{field_name} must be {max_length} characters or fewer."
    return True, cleaned


def validate_safe_html(value, *, field_name="Content", required=False, max_length=100000):
    """Validate rich-HTML fields (e.g. admin blog/newsletter) while blocking executable scripts."""
    raw = "" if value is None else str(value).replace("\x00", "").strip()
    if contains_script_payload(raw):
        return False, f"{field_name} cannot contain script tags, event handlers, or javascript: URLs."
    if required and not raw:
        return False, f"{field_name} is required."
    if len(raw) > max_length:
        return False, f"{field_name} must be {max_length} characters or fewer."
    return True, raw


def validate_email_input(value, *, required=True):
    """Validate and normalize an email address."""
    raw = (value or "").strip().lower()
    if not raw:
        return (False, "Email address is required.") if required else (True, "")
    if len(raw) > 254 or contains_script_payload(raw):
        return False, "Please enter a valid email address."
    try:
        parsed = validate_email(raw, check_deliverability=False)
        return True, parsed.normalized.lower()
    except EmailNotValidError:
        return False, "Please enter a valid email address."


def validate_relative_or_https_url(value, *, allow_empty=True):
    """Allow relative paths starting with '/' (not '//') or strict https:// URLs."""
    raw = (value or "").strip()
    if not raw:
        return (True, None) if allow_empty else (False, "URL is required.")
    if contains_script_payload(raw) or len(raw) > 500:
        return False, "Invalid link URL."
    if raw.startswith("/") and not raw.startswith("//"):
        return True, raw
    parsed = urlparse(raw)
    if parsed.scheme == "https" and parsed.netloc:
        return True, raw
    return False, "Link must be a relative path or an HTTPS URL."


def validate_image_upload(file_storage, *, max_bytes=10 * 1024 * 1024):
    """Strictly validate an uploaded image file by extension, MIME type, size, and decoded format.

    Returns (ok: bool, error_or_ext: str).
    """
    if not file_storage or not getattr(file_storage, "filename", None):
        return False, "No image file provided."

    safe_name = secure_filename(file_storage.filename)
    if not safe_name or "." not in safe_name:
        return False, "Invalid image format. Allowed: png, jpg, jpeg, webp."

    ext = safe_name.rsplit(".", 1)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        return False, "Invalid image format. Allowed: png, jpg, jpeg, webp."

    mimetype = (getattr(file_storage, "mimetype", None) or "").strip().lower()
    if mimetype and mimetype not in ALLOWED_IMAGE_MIMETYPES and mimetype != "application/octet-stream":
        return False, "Invalid image MIME type. Allowed: png, jpg, jpeg, webp."

    stream = file_storage.stream
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    if size <= 0:
        return False, "Uploaded image file is empty."
    if size > max_bytes:
        max_mb = max(1, max_bytes // (1024 * 1024))
        return False, f"Image is too large. Maximum size is {max_mb} MB."

    try:
        with Image.open(stream) as img:
            detected_format = (img.format or "").upper()
            width, height = img.size
            img.verify()
        stream.seek(0)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        stream.seek(0)
        return False, "Uploaded file is not a valid PNG, JPG, or WEBP image."

    if detected_format not in ALLOWED_IMAGE_FORMATS:
        return False, "Invalid image content. Allowed formats: png, jpg, jpeg, webp."
    if width <= 0 or height <= 0 or width > MAX_IMAGE_WIDTH or height > MAX_IMAGE_HEIGHT:
        return False, f"Image dimensions must not exceed {MAX_IMAGE_WIDTH}x{MAX_IMAGE_HEIGHT} pixels."

    return True, ext
