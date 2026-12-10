"""Adapters connecting v2 campaign deliveries to existing provider integrations.

This bridge intentionally delegates credentials and OAuth handling to Afrigen's
existing connected-account registry; v2 does not store or decrypt provider tokens.
"""
from types import SimpleNamespace


def existing_social_publishers():
    from services.connected_accounts.provider_registry import get_adapter, get_all_providers

    available = set(get_all_providers())
    channels = {"facebook", "instagram", "linkedin", "x", "twitter", "tiktok", "youtube", "pinterest"}
    supported = channels.intersection(available)

    def make_handler(provider):
        def publish(tenant_id, content, idempotency_key, brand_snapshot):
            if not isinstance(content, dict):
                return {"ok": False, "error": "Campaign content must be an object."}
            caption = content.get("caption") or content.get("text") or content.get("body") or ""
            if not isinstance(caption, str) or not caption.strip():
                return {"ok": False, "error": "Campaign post requires caption or text."}
            media_url = content.get("media_url") or content.get("file_url")
            media_type = content.get("media_type") or content.get("content_type") or ""
            post = SimpleNamespace(
                idempotency_key=idempotency_key,
                user_id=tenant_id,
                title=content.get("title"),
                caption=caption.strip(),
                body=caption.strip(),
                content=caption.strip(),
                hashtags=content.get("hashtags") or "",
                call_to_action=content.get("call_to_action") or "",
                media_url=media_url,
                file_url=media_url,
                media_type=media_type,
                content_type=media_type,
                content_format=content.get("content_format") or ("video" if "video" in str(media_type).lower() else "image" if media_url else "text"),
            )
            adapter = get_adapter(provider)
            result = adapter.publish(user_id=tenant_id, content=post, preferences={
                "source": "marketing_v2",
                "idempotency_key": idempotency_key,
                "brand_snapshot": brand_snapshot,
            })
            if not isinstance(result, dict):
                return {"ok": False, "error": "Provider returned an invalid response."}
            return result
        return publish

    handlers = {provider: make_handler(provider) for provider in supported}
    if "x" not in handlers and "twitter" in handlers:
        handlers["x"] = handlers["twitter"]
    return handlers
