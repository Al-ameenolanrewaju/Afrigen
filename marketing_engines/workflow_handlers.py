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
        "generate_image": generate_image_handler,
        "generate_video": generate_video_handler,
        "generate_voice": generate_voice_handler,
        "ai_assistant": ai_assistant_handler,
        "prompt_refinement": prompt_refinement_handler,
        "publish_social": publish_social_handler,
    }


def _assert_monthly_video_budget_available(tenant_id, current_idempotency_key=None):
    from datetime import datetime, timezone
    from sqlalchemy import func, or_, select
    from models import db
    from marketing_engines.v2_models import V2SocialAutomationSettings, V2WorkflowRun
    from marketing_engines.v2_execution_models import V2WorkflowStep

    settings = V2SocialAutomationSettings.query.filter_by(tenant_id=tenant_id).with_for_update().first()
    if settings is None:
        return
    budget = settings.monthly_video_budget
    month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    usage_query = (
        select(func.count(V2WorkflowStep.id))
        .join(V2WorkflowRun, V2WorkflowRun.id == V2WorkflowStep.run_id)
        .where(
            V2WorkflowRun.tenant_id == tenant_id,
            V2WorkflowStep.step_type == "generate_video",
            or_(
                (V2WorkflowStep.status == "succeeded") & (V2WorkflowStep.finished_at >= month_start),
                (V2WorkflowStep.status == "running") & (V2WorkflowStep.started_at >= month_start),
            ),
        )
    )
    if current_idempotency_key:
        usage_query = usage_query.where(V2WorkflowStep.idempotency_key != current_idempotency_key)
    used = db.session.execute(usage_query).scalar_one()
    if used >= budget:
        raise ValueError(
            f"Monthly social automation video budget reached ({used}/{budget}). "
            "Increase the budget or wait until the next month."
        )


def _assert_media_generation_enabled(tenant_id, media_type):
    from marketing_engines.v2_models import V2SocialAutomationSettings

    settings = V2SocialAutomationSettings.query.filter_by(tenant_id=tenant_id).first()
    if settings is None:
        return
    media = settings.media_generation or {}
    if media.get(media_type, True) is False:
        raise ValueError(f"{media_type.title()} generation is disabled in social automation settings.")


def _required_prompt(config):
    prompt = config.get("prompt") or config.get("text")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
        raise ValueError("This workflow action requires a prompt of 1 to 8000 characters.")
    return prompt.strip()


def generate_image_handler(tenant_id, config, context, idempotency_key):
    _assert_media_generation_enabled(tenant_id, "image")
    from models import db, User
    import services.video as video_service
    from services.credits import image_gate, charge_image, is_paid_plan

    owner = db.session.get(User, tenant_id, with_for_update=True)
    if owner is None:
        raise ValueError("Image generation requires a valid account.")
    allowed, error = image_gate(owner)
    if not allowed:
        raise ValueError(error)
    paid = is_paid_plan(owner.plan)
    provider = "fal" if paid else "cloudflare"
    result = video_service.generate_image(
        _required_prompt(config),
        style=config.get("style", "african"),
        aspect_ratio=config.get("aspect_ratio", "1:1"),
        provider=provider,
        allow_fal=paid,
        watermark=not paid,
    )
    if not isinstance(result, dict) or result.get("success") is not True or not result.get("image_url"):
        raise ValueError((result or {}).get("error", "Image generation failed."))
    charge_image(owner, reason=f"Workflow image generation {idempotency_key}")
    return {
        "asset_type": "image", "url": result["image_url"],
        "provider": provider, "watermarked": not paid,
        "idempotency_key": idempotency_key,
    }


def generate_video_handler(tenant_id, config, context, idempotency_key):
    _assert_media_generation_enabled(tenant_id, "video")
    _assert_monthly_video_budget_available(tenant_id, idempotency_key)
    from models import db, User
    import services.video as video_service
    from services.credits import video_gate, charge_video

    owner = db.session.get(User, tenant_id, with_for_update=True)
    if owner is None:
        raise ValueError("Video generation requires a valid account.")
    style = config.get("style", "cinematic")
    allowed, error, cost = video_gate(owner, style, duration="5")
    if not allowed:
        raise ValueError(error)
    result = video_service.generate_video(
        _required_prompt(config),
        style=style,
        duration="5",
        allow_fal=(owner.plan in ("pro", "creator", "studio", "director")
                   or (owner.free_video_allowance or 0) > 0),
    )
    if not isinstance(result, dict) or result.get("success") is not True or not result.get("video_url"):
        raise ValueError((result or {}).get("error", "Video generation failed."))
    charge_video(owner, cost, reason=f"Workflow video generation {idempotency_key}")
    return {
        "asset_type": "video", "url": result["video_url"],
        "provider": "fal", "duration_seconds": 5,
        "credits_charged": cost, "idempotency_key": idempotency_key,
    }


def generate_voice_handler(tenant_id, config, context, idempotency_key):
    import services.audio as audio_service
    audio_url = audio_service.generate_voiceover(_required_prompt(config))
    if not audio_url:
        raise ValueError("Voice generation failed.")
    return {
        "asset_type": "audio", "url": audio_url,
        "provider": "edge_tts", "idempotency_key": idempotency_key,
    }


def ai_assistant_handler(tenant_id, config, context, idempotency_key):
    import content_engine.utils as content_engine_utils
    result = content_engine_utils.generate_with_llm(
        system="You are a helpful assistant for Afrigen marketing workflows.",
        user=_required_prompt(config) + "\n\nContext:\n" + str(context or {}),
        max_tokens=300,
    )
    if not isinstance(result, str) or not result.strip():
        raise ValueError("AI assistant returned empty content.")
    return {"text": result.strip(), "idempotency_key": idempotency_key}


def prompt_refinement_handler(tenant_id, config, context, idempotency_key):
    import services.claude as claude_service
    result = claude_service.refine_prompt(_required_prompt(config))
    if not isinstance(result, str) or not result.strip():
        raise ValueError("Prompt refinement returned empty content.")
    return {"text": result.strip(), "idempotency_key": idempotency_key}

