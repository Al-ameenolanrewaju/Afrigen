"""Cloudflare Multi-Account Fallback Manager for Afrigen.

Provides seamless failover across multiple Cloudflare accounts (e.g. 3 accounts).
If Account 1 encounters a rate limit (429), auth error (401/403), service outage,
or inference failure, the request automatically falls back to Account 2, then Account 3.

Configuration options (env):
  Account 1:
    CLOUDFLARE_ACCOUNT_ID_1 (or CLOUDFLARE_ACCOUNT_ID)
    CLOUDFLARE_API_TOKEN_1 (or CLOUDFLARE_API_TOKEN)
  Account 2:
    CLOUDFLARE_ACCOUNT_ID_2
    CLOUDFLARE_API_TOKEN_2
  Account 3:
    CLOUDFLARE_ACCOUNT_ID_3
    CLOUDFLARE_API_TOKEN_3
  Additional:
    CLOUDFLARE_ACCOUNT_ID_4 .. _10
    CLOUDFLARE_API_TOKEN_4 .. _10
"""

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Lock for thread-safe state tracking
_state_lock = threading.Lock()

# Track cooldowns per account: account_id -> timestamp when cooldown ends
_account_cooldowns: Dict[str, float] = {}

# Default cooldown durations in seconds
DEFAULT_RATE_LIMIT_COOLDOWN = 180.0  # 3 minutes for 429
DEFAULT_AUTH_ERROR_COOLDOWN = 600.0  # 10 minutes for 401/403
DEFAULT_GENERAL_ERROR_COOLDOWN = 60.0  # 1 minute for 5xx/network errors


def _mask_value(val: Optional[str]) -> str:
    """Return a safely redacted representation of a credential for logging."""
    if not val:
        return "None"
    s = str(val).strip()
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}...{s[-4:]}"


def get_all_cloudflare_accounts() -> List[Dict[str, Any]]:
    """Retrieve all configured Cloudflare accounts in priority order (1, 2, 3...).

    Checks numbered variables first (CLOUDFLARE_ACCOUNT_ID_1/CLOUDFLARE_API_TOKEN_1),
    falling back to standard unnumbered variables for Account 1.
    Returns a deduplicated list of account dicts.
    """
    accounts: List[Dict[str, Any]] = []
    seen_ids = set()

    # 1. Check numbered pairs: Account 1, 2, 3... up to 10
    for i in range(1, 11):
        acc_id = (os.environ.get(f"CLOUDFLARE_ACCOUNT_ID_{i}") or "").strip()
        tok = (os.environ.get(f"CLOUDFLARE_API_TOKEN_{i}") or "").strip()

        # If index 1 has no numbered env, check standard unnumbered fallback
        if i == 1 and (not acc_id or not tok):
            acc_id = acc_id or (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
            tok = tok or (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()

        if acc_id and tok:
            if acc_id not in seen_ids:
                seen_ids.add(acc_id)
                accounts.append({
                    "account_index": len(accounts) + 1,
                    "name": f"Cloudflare Account {len(accounts) + 1}",
                    "account_id": acc_id,
                    "api_token": tok,
                    "masked_account_id": _mask_value(acc_id),
                    "masked_token": _mask_value(tok),
                })

    # 2. Safety check: if unnumbered was set and somehow missed
    primary_id = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    primary_tok = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if primary_id and primary_tok and primary_id not in seen_ids:
        accounts.insert(0, {
            "account_index": 1,
            "name": "Cloudflare Account 1",
            "account_id": primary_id,
            "api_token": primary_tok,
            "masked_account_id": _mask_value(primary_id),
            "masked_token": _mask_value(primary_tok),
        })
        # Re-index
        for idx, acc in enumerate(accounts, start=1):
            acc["account_index"] = idx
            acc["name"] = f"Cloudflare Account {idx}"

    return accounts


def get_cloudflare_accounts() -> List[Dict[str, Any]]:
    """Return structured account metadata annotated with live cooldown statuses."""
    raw_accounts = get_all_cloudflare_accounts()
    now = time.time()
    annotated = []

    with _state_lock:
        for acc in raw_accounts:
            cooldown_until = _account_cooldowns.get(acc["account_id"], 0.0)
            in_cooldown = cooldown_until > now
            remaining_cooldown = max(0.0, cooldown_until - now) if in_cooldown else 0.0

            item = dict(acc)
            item["in_cooldown"] = in_cooldown
            item["cooldown_remaining"] = round(remaining_cooldown, 1)
            item["status"] = "in_cooldown" if in_cooldown else "ready"
            annotated.append(item)

    return annotated


def record_cloudflare_failure(account_id: str, status_code: Optional[int] = None, error: Optional[str] = None):
    """Mark a Cloudflare account into cooldown based on the error received."""
    if not account_id:
        return

    err_str = str(error or "").lower()
    if status_code == 429 or "rate limit" in err_str or "too many requests" in err_str:
        duration = DEFAULT_RATE_LIMIT_COOLDOWN
        reason = "Rate Limit (429)"
    elif status_code in (401, 403) or "unauthorized" in err_str or "invalid token" in err_str or "forbidden" in err_str:
        duration = DEFAULT_AUTH_ERROR_COOLDOWN
        reason = f"Auth/Permission Error ({status_code or '401/403'})"
    else:
        duration = DEFAULT_GENERAL_ERROR_COOLDOWN
        reason = f"General Error ({status_code or 'Failure'})"

    with _state_lock:
        _account_cooldowns[account_id] = time.time() + duration

    logger.warning(
        "Cloudflare account %s entered cooldown for %ds due to %s: %s",
        _mask_value(account_id),
        int(duration),
        reason,
        err_str[:120],
    )


def record_cloudflare_success(account_id: str):
    """Clear any cooldown when an account succeeds."""
    if not account_id:
        return
    with _state_lock:
        _account_cooldowns.pop(account_id, None)


def clear_cloudflare_cooldowns():
    """Reset all account cooldowns (useful for unit tests and admin resets)."""
    with _state_lock:
        _account_cooldowns.clear()


def get_prioritized_cloudflare_accounts() -> List[Dict[str, Any]]:
    """Return all configured Cloudflare accounts sorted so healthy accounts come first."""
    accounts = get_cloudflare_accounts()
    if not accounts:
        return []

    # Sort key: (in_cooldown, cooldown_remaining, account_index)
    return sorted(
        accounts,
        key=lambda a: (1 if a["in_cooldown"] else 0, a["cooldown_remaining"], a["account_index"]),
    )


def execute_cloudflare_with_fallback(
    worker_fn: Callable[[str, str, Dict[str, Any]], Any],
    operation_name: str = "Cloudflare Workers AI generation",
) -> Any:
    """Execute worker_fn across configured Cloudflare accounts with automatic fallback.

    The worker_fn receives (account_id, api_token, account_metadata_dict).
    If an account fails with rate limits (429), auth issues, or inference failure,
    it records a cooldown and immediately falls back to the next available account.
    """
    accounts = get_prioritized_cloudflare_accounts()
    if not accounts:
        raise RuntimeError("No Cloudflare Workers AI accounts are configured.")

    last_error: Optional[Exception] = None

    for acc in accounts:
        acc_name = acc["name"]
        masked_id = acc["masked_account_id"]
        masked_tok = acc["masked_token"]
        acc_id = acc["account_id"]
        token = acc["api_token"]

        if acc["in_cooldown"]:
            logger.info(
                "Attempting %s via %s (%s) [Account is in cooldown, remaining: %0.1fs]",
                operation_name,
                acc_name,
                masked_id,
                acc["cooldown_remaining"],
            )
        else:
            logger.info(
                "Attempting %s via %s (%s / %s)",
                operation_name,
                acc_name,
                masked_id,
                masked_tok,
            )

        try:
            result = worker_fn(acc_id, token, acc)
            record_cloudflare_success(acc_id)
            logger.info(
                "%s succeeded using %s (%s)",
                operation_name,
                acc_name,
                masked_id,
            )
            return result
        except Exception as exc:
            last_error = exc
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            record_cloudflare_failure(acc_id, status_code=status_code, error=str(exc))
            logger.warning(
                "%s failed on %s (%s): %s. Attempting fallback to next account...",
                operation_name,
                acc_name,
                masked_id,
                str(exc)[:200],
            )

    logger.error("All %d Cloudflare Workers AI accounts failed for %s.", len(accounts), operation_name)
    if last_error:
        raise last_error
    raise RuntimeError(f"All {len(accounts)} Cloudflare accounts failed.")
