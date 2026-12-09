"""Implemented action adapters for workflow automation v2."""
from types import SimpleNamespace


def _path(data, path):
    value = data
    for part in str(path).split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def generate_text_handler(tenant_id, config, context, idempotency_key):
    from services.provider_manager import provider_manager
    prompt = config.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("generate_text requires a prompt.")
    messages = [
        {"role": "system", "content": "You are a precise marketing assistant. Follow the supplied brand and campaign context. Return only the requested content."},
        {"role": "user", "content": prompt.strip() + "\n\nContext:\n" + str(context or {})},
    ]
    result = provider_manager.generate_text("Marketing automation", messages)
    if not isinstance(result, str) or not result.strip():
        raise ValueError("Text generation returned empty content.")
    return {"text": result.strip(), "idempotency_key": idempotency_key}


def publish_social_handler(tenant_id, config, context, idempotency_key):
    from services.connected_accounts.provider_registry import get_adapter
    provider = config.get("provider")
    if not isinstance(provider, str) or provider not in {
        "facebook", "instagram", "linkedin", "twitter", "x", "tiktok", "youtube", "pinterest"
    }:
        raise ValueError("publish_social requires a supported provider.")
    content_path = config.get("content_path")
    content = _path(context, content_path) if content_path else config.get("content")
    if isinstance(content, str):
        content = {"caption": content}
    if not isinstance(content, dict):
        raise ValueError("publish_social requires an object or text content.")
    caption = content.get("caption") or content.get("text") or content.get("body") or ""
    if not isinstance(caption, str) or not caption.strip():
        raise ValueError("Social content must include caption or text.")
    post = SimpleNamespace(
        idempotency_key=idempotency_key,
        user_id=tenant_id,
        title=content.get("title"),
        caption=caption.strip(),
        body=caption.strip(),
        content=caption.strip(),
        hashtags=content.get("hashtags") or "",
        call_to_action=content.get("call_to_action") or "",
        media_url=content.get("media_url"),
        file_url=content.get("media_url"),
        media_type=content.get("media_type") or "",
        content_type=content.get("media_type") or "",
        content_format=content.get("content_format") or "text",
    )
    result = get_adapter(provider).publish(
        user_id=tenant_id,
        content=post,
        preferences={"source": "marketing_v2_workflow", "idempotency_key": idempotency_key},
    )
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ValueError((result or {}).get("error", "Social provider rejected publication."))
    return result


def existing_workflow_handlers():
    return {
        "generate_text": generate_text_handler,
        "publish_social": publish_social_handler,
    }
