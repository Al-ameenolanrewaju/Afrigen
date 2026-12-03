"""Log redaction utilities to strip emails, passwords, tokens, and API secrets."""
import logging
import os
import re

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_BEARER_RE = re.compile(r"(?i)\b(Bearer|OAuth|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_TELEGRAM_BOT_RE = re.compile(r"\bbot\d{6,}:[A-Za-z0-9_-]{20,}\b")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|secret_key|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|auth[_-]?token|token|authorization|cookie|set-cookie|"
    r"client_secret|service_role_key|smtp_password)"
    r"(\s*[:=]\s*)(['\"]?)([^\s,'\";&}]+)\3"
)
_QUERY_TOKEN_RE = re.compile(
    r"(?i)([?&](?:token|access_token|refresh_token|api_key|key|secret|password|auth)=)([^&\s]+)"
)
_KNOWN_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gsk_[A-Za-z0-9_-]{12,}|re_[A-Za-z0-9_-]{12,}|"
    r"hf_[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{20,}|"
    r"pk_live_[A-Za-z0-9]{12,}|sk_live_[A-Za-z0-9]{12,}|pk_test_[A-Za-z0-9]{12,}|"
    r"sk_test_[A-Za-z0-9]{12,})\b"
)


def redact_sensitive_data(value, additional_secrets=()):
    """Strip emails, passwords, tokens, and API keys from any log string."""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)

    redacted = value
    env_secrets = {
        secret for secret in additional_secrets
        if isinstance(secret, str) and len(secret) >= 6
    }
    env_secrets.update(
        secret for key, secret in os.environ.items()
        if key.endswith(("_API_KEY", "_TOKEN", "_SECRET", "_KEY", "_PASSWORD", "_PASS"))
        and isinstance(secret, str) and len(secret) >= 6
    )
    for secret in sorted(env_secrets, key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")

    redacted = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", redacted)
    redacted = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_RE.sub(r"\1 [REDACTED]", redacted)
    redacted = _JWT_RE.sub("[REDACTED_JWT]", redacted)
    redacted = _TELEGRAM_BOT_RE.sub("bot[REDACTED]", redacted)
    redacted = _KNOWN_PREFIX_RE.sub("[REDACTED_TOKEN]", redacted)
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", redacted)
    return redacted


class SensitiveDataFilter(logging.Filter):
    """Logging filter that strips emails, passwords, tokens, and secrets."""

    def filter(self, record):
        if isinstance(record.msg, str):
            try:
                formatted = record.getMessage()
                record.msg = redact_sensitive_data(formatted)
                record.args = None
            except Exception:
                record.msg = redact_sensitive_data(record.msg)
                record.args = None
        else:
            record.msg = redact_sensitive_data(str(record.msg))
            record.args = None
        return True


def install_log_redaction(app=None):
    """Attach SensitiveDataFilter to root logger, its handlers, and app.logger."""
    flt = SensitiveDataFilter()
    root_logger = logging.getLogger()
    if not any(isinstance(f, SensitiveDataFilter) for f in root_logger.filters):
        root_logger.addFilter(flt)
    for handler in root_logger.handlers:
        if not any(isinstance(f, SensitiveDataFilter) for f in handler.filters):
            handler.addFilter(flt)
    if app is not None:
        if not any(isinstance(f, SensitiveDataFilter) for f in app.logger.filters):
            app.logger.addFilter(flt)
        for handler in app.logger.handlers:
            if not any(isinstance(f, SensitiveDataFilter) for f in handler.filters):
                handler.addFilter(flt)
