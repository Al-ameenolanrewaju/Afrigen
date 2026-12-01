"""Admin-only health and account status checks for media providers."""
import os
from typing import Any, Dict

import requests


def _fal_token() -> str:
    return (
        os.environ.get("FAL_KEY_ID")
        or os.environ.get("FAL_API_KEY")
        or os.environ.get("FAL_KEY")
        or ""
    )


def _huggingface_token() -> str:
    try:
        from services.hf_fallback import get_active_hf_token
        token = get_active_hf_token()
        if token:
            return token
    except Exception:
        pass
    return (
        os.environ.get("HF_TOKEN")
        or os.environ.get("HUGGINGFACE_API_KEY")
        or os.environ.get("HUGGINGFACE_TOKEN")
        or ""
    )


def _error_message(response: requests.Response) -> str:
    try:
        payload = response.json()
        return str(payload.get("error") or payload.get("message") or response.text[:240])
    except ValueError:
        return response.text[:240] or f"HTTP {response.status_code}"


def get_provider_status() -> Dict[str, Dict[str, Any]]:
    """Return safe, non-secret provider status data for the admin dashboard."""
    fal_token = _fal_token()
    fal = {
        "name": "FAL",
        "status": "not_configured" if not fal_token else "offline",
        "detail": "FAL key is not configured." if not fal_token else "Checking FAL API...",
        "credits": None,
        "credits_detail": "Set FAL_CREDITS_URL to display the current balance.",
        "dashboard_url": "https://fal.ai/dashboard/billing",
    }
    if fal_token:
        try:
            response = requests.get(
                "https://api.fal.ai/v1/models",
                headers={"Authorization": f"Key {fal_token}"},
                timeout=8,
            )
            if response.ok:
                fal["status"] = "healthy"
                fal["detail"] = "FAL API key accepted; model catalog reachable."
            else:
                fal["detail"] = _error_message(response)
        except requests.RequestException as exc:
            fal["detail"] = str(exc)[:240]

        # Always use FAL's official billing API. The legacy FAL_CREDITS_URL override
        # may point at an unrelated/obsolete endpoint and must not shadow this route.
        credits_url = "https://api.fal.ai/v1/account/billing?expand=credits"
        if credits_url:
            try:
                response = requests.get(
                    credits_url,
                    headers={"Authorization": f"Key {fal_token}"},
                    timeout=8,
                )
                if response.ok:
                    # Some configured balance URLs return an empty body, HTML, or
                    # a plain-text gateway response. Do not let that break the
                    # provider dashboard or misreport a healthy FAL API key.
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None

                    if isinstance(payload, dict):
                        credit_data = payload.get("credits")
                        if isinstance(credit_data, dict):
                            balance = credit_data.get("current_balance")
                            currency = credit_data.get("currency") or "USD"
                        else:
                            balance = next(
                                (payload.get(key) for key in ("credits", "balance", "remaining")
                                 if payload.get(key) is not None),
                                None,
                            )
                            currency = payload.get("currency") or "USD"
                        if isinstance(balance, (int, float, str)) and str(balance).strip():
                            fal["credits"] = f"{balance} {currency}"
                            fal["credits_detail"] = "Current FAL account credit balance."
                        else:
                            fal["credits_detail"] = (
                                "FAL API is healthy, but the configured credits endpoint "
                                "did not include a credits, balance, or remaining field."
                            )
                    else:
                        fal["credits_detail"] = (
                            "FAL API is healthy, but the configured credits endpoint "
                            f"returned a non-JSON response (HTTP {response.status_code}). "
                            "The official FAL billing endpoint did not return a readable balance."
                        )
                else:
                    fal["credits_detail"] = (
                        f"Credits endpoint returned HTTP {response.status_code}: "
                        f"{_error_message(response)}"
                    )
            except requests.RequestException as exc:
                fal["credits_detail"] = (
                    f"FAL API is healthy, but the credits endpoint could not be reached: {str(exc)[:180]}"
                )

    hf_token = _huggingface_token()
    hf_model = os.environ.get("HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell")

    accounts = []
    try:
        from services.hf_fallback import get_hf_accounts
        accounts = get_hf_accounts()
    except Exception:
        pass

    num_accounts = len(accounts)
    hf = {
        "name": "Hugging Face",
        "status": "not_configured" if not hf_token else "offline",
        "detail": "No HF token is configured." if not hf_token else "Checking model access...",
        "model": hf_model,
        "accounts_count": num_accounts,
        "accounts": [
            {
                "name": a.get("name"),
                "masked_token": a.get("masked_token"),
                "in_cooldown": a.get("in_cooldown"),
                "cooldown_remaining": a.get("cooldown_remaining"),
            }
            for a in accounts
        ] if accounts else [],
    }
    if hf_token:
        try:
            response = requests.get(
                f"https://huggingface.co/api/models/{hf_model}",
                headers={"Authorization": f"Bearer {hf_token}"},
                timeout=8,
            )
            if response.ok:
                hf["status"] = "healthy"
                hf["detail"] = (
                    f"{num_accounts} account(s) configured. Active account token accepted; model is reachable."
                    if num_accounts > 1
                    else "Token accepted; configured image model is reachable."
                )
            else:
                hf["detail"] = _error_message(response)
        except requests.RequestException as exc:
            hf["detail"] = str(exc)[:240]

    cf_accounts = []
    try:
        from services.cloudflare_fallback import get_cloudflare_accounts
        cf_accounts = get_cloudflare_accounts()
    except Exception:
        pass

    num_cf_accounts = len(cf_accounts)
    has_cf = num_cf_accounts > 0
    supabase_storage_ready = all(os.environ.get(name, "").strip() for name in (
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
    ))
    supabase_bucket = os.environ.get("SUPABASE_STORAGE_BUCKET", "generated-media").strip()

    if not has_cf:
        cf_status = "not_configured"
        cf_detail = "Workers AI credentials are not configured."
    elif not supabase_storage_ready:
        cf_status = "incomplete"
        cf_detail = f"{num_cf_accounts} Cloudflare account(s) configured, but Supabase Storage settings are incomplete."
    else:
        cf_status = "configured"
        cf_detail = (
            f"{num_cf_accounts} Cloudflare account(s) configured. Workers AI and Supabase Storage settings are ready."
            if num_cf_accounts > 1
            else "Workers AI and Supabase Storage settings are configured; live connectivity has not been tested."
        )

    cloudflare = {
        "name": "Cloudflare Workers AI",
        "status": cf_status,
        "detail": cf_detail,
        "model": os.environ.get("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell"),
        "accounts_count": num_cf_accounts,
        "accounts": [
            {
                "name": a.get("name"),
                "masked_account_id": a.get("masked_account_id"),
                "masked_token": a.get("masked_token"),
                "in_cooldown": a.get("in_cooldown"),
                "cooldown_remaining": a.get("cooldown_remaining"),
            }
            for a in cf_accounts
        ] if cf_accounts else [],
        "storage_status": f"configured ({supabase_bucket})" if supabase_storage_ready else "not_configured",
        "dashboard_url": "https://dash.cloudflare.com/",
    }

    return {"fal": fal, "huggingface": hf, "cloudflare": cloudflare}
