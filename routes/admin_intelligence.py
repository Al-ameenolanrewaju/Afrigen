"""Parallel executive intelligence dashboard for Afrigen administrators.

This module is intentionally read-only. It reports only data already recorded by
Afrigen and labels payment totals as recorded amounts until reconciliation is
available in the payment schema.
"""
from datetime import datetime, timedelta, timezone
from collections import Counter

from flask import Blueprint, render_template, request
from sqlalchemy import func, case, and_

from models import (
    db, User, Generation, Payment, CreditLedger, WebsiteVisit, ProviderLog,
    ProviderHealth, Workflow, WorkflowRun, SocialPublishingJob, Referral,
)
from monitoring_models import MonitoringIncident, MonitoringSnapshot
from routes.main import admin_required

admin_intelligence = Blueprint(
    "admin_intelligence", __name__, url_prefix="/admin/intelligence"
)

PERIODS = {"7": 7, "30": 30, "90": 90}


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _period():
    raw = request.args.get("period", "30")
    days = PERIODS.get(raw, 30)
    end = _utcnow()
    start = end - timedelta(days=days)
    previous_start = start - timedelta(days=days)
    return days, start, end, previous_start


def _count(query):
    return int(query.scalar() or 0)


def _safe_pct(current, previous):
    if not previous:
        return None
    return round(((current - previous) / previous) * 100, 1)


def _dashboard_data(days, start, end, previous_start):
    # All periods are half-open [start, end) and use naive UTC, matching the
    # application's existing timestamp conventions.
    prev_end = start
    total_users = _count(db.session.query(func.count(User.id)))
    signups = _count(db.session.query(func.count(User.id)).filter(
        User.signup_at >= start, User.signup_at < end
    ))
    previous_signups = _count(db.session.query(func.count(User.id)).filter(
        User.signup_at >= previous_start, User.signup_at < prev_end
    ))
    active_incidents = _count(db.session.query(func.count(MonitoringIncident.id)).filter(
        MonitoringIncident.status.in_(("open", "investigating", "identified", "resolving"))
    ))

    gen_q = db.session.query(
        func.count(Generation.id),
        func.sum(case((Generation.status == "completed", 1), else_=0)),
        func.sum(case((Generation.status == "failed", 1), else_=0)),
        func.sum(case((Generation.status.in_(("pending", "processing")), 1), else_=0)),
    ).filter(Generation.created_at >= start, Generation.created_at < end)
    gen_total, gen_completed, gen_failed, gen_pending = gen_q.one()
    prev_gen = _count(db.session.query(func.count(Generation.id)).filter(
        Generation.created_at >= previous_start, Generation.created_at < prev_end
    ))
    gen_total = int(gen_total or 0)
    gen_completed, gen_failed, gen_pending = int(gen_completed or 0), int(gen_failed or 0), int(gen_pending or 0)
    success_rate = round(gen_completed / gen_total * 100, 1) if gen_total else None

    # Payment.amount is stored in minor units. The Payment model has no status
    # column, so these are explicitly recorded payment rows, not verified revenue.
    payment_count, payment_minor = db.session.query(
        func.count(Payment.id), func.coalesce(func.sum(Payment.amount), 0)
    ).filter(Payment.created_at >= start, Payment.created_at < end).one()
    prev_payment_count, prev_payment_minor = db.session.query(
        func.count(Payment.id), func.coalesce(func.sum(Payment.amount), 0)
    ).filter(Payment.created_at >= previous_start, Payment.created_at < prev_end).one()

    visit_count = _count(db.session.query(func.count(WebsiteVisit.id)).filter(
        WebsiteVisit.created_at >= start, WebsiteVisit.created_at < end
    ))
    cost_usd, cost_calls = db.session.query(
        func.coalesce(func.sum(ProviderLog.estimated_cost), 0), func.count(ProviderLog.id)
    ).filter(ProviderLog.timestamp >= start, ProviderLog.timestamp < end).one()
    generation_cost_usd = db.session.query(
        func.coalesce(func.sum(Generation.fal_cost_usd), 0)
    ).filter(
        Generation.created_at >= start, Generation.created_at < end,
        Generation.fal_cost_usd > 0,
    ).scalar() or 0

    workflow_runs = _count(db.session.query(func.count(WorkflowRun.id)).filter(
        WorkflowRun.started_at >= start, WorkflowRun.started_at < end
    ))
    publishing_jobs = _count(db.session.query(func.count(SocialPublishingJob.id)).filter(
        SocialPublishingJob.created_at >= start, SocialPublishingJob.created_at < end
    ))
    referral_signups = _count(db.session.query(func.count(Referral.id)).filter(
        Referral.created_at >= start, Referral.created_at < end
    ))

    daily_labels, daily_signups, daily_generations = [], [], []
    for offset in range(days - 1, -1, -1):
        day_start = (end - timedelta(days=offset + 1)).replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        daily_labels.append(day_start.strftime("%b %d"))
        daily_signups.append(_count(db.session.query(func.count(User.id)).filter(
            User.signup_at >= day_start, User.signup_at < day_end
        )))
        daily_generations.append(_count(db.session.query(func.count(Generation.id)).filter(
            Generation.created_at >= day_start, Generation.created_at < day_end
        )))

    countries = db.session.query(
        User.country, func.count(User.id).label("total")
    ).filter(
        User.signup_at >= start, User.signup_at < end,
        User.country.isnot(None), User.country != "", User.country != "Unknown"
    ).group_by(User.country).order_by(func.count(User.id).desc()).limit(8).all()

    sources = db.session.query(
        User.signup_source, func.count(User.id).label("total")
    ).filter(
        User.signup_at >= start, User.signup_at < end
    ).group_by(User.signup_source).order_by(func.count(User.id).desc()).limit(8).all()

    generation_types = db.session.query(
        Generation.generation_type, func.count(Generation.id)
    ).filter(
        Generation.created_at >= start, Generation.created_at < end
    ).group_by(Generation.generation_type).all()

    incidents = MonitoringIncident.query.filter(
        MonitoringIncident.status.in_(("open", "investigating", "identified", "resolving"))
    ).order_by(
        case((MonitoringIncident.severity == "critical", 0),
             (MonitoringIncident.severity == "warning", 1), else_=2),
        MonitoringIncident.last_seen_at.desc()
    ).limit(6).all()
    snapshots = MonitoringSnapshot.query.order_by(
        MonitoringSnapshot.observed_at.desc()
    ).limit(80).all()
    latest = {}
    for snap in snapshots:
        latest.setdefault(snap.monitor_key, snap)

    provider_health = ProviderHealth.query.order_by(ProviderHealth.updated_at.desc()).limit(8).all()
    recent_generations = Generation.query.order_by(Generation.created_at.desc()).limit(8).all()
    recent_signups = User.query.order_by(User.signup_at.desc()).limit(8).all()

    return {
        "total_users": total_users, "signups": signups,
        "signup_change": _safe_pct(signups, previous_signups),
        "previous_signups": previous_signups,
        "generations": gen_total, "previous_generations": prev_gen,
        "generation_change": _safe_pct(gen_total, prev_gen),
        "completed": gen_completed, "failed": gen_failed, "pending": gen_pending,
        "success_rate": success_rate, "recorded_payment_count": int(payment_count or 0),
        "recorded_payment_ngn": round(float(payment_minor or 0) / 100, 2),
        "previous_recorded_payment_ngn": round(float(prev_payment_minor or 0) / 100, 2),
        "previous_payment_count": int(prev_payment_count or 0),
        "visits": visit_count, "provider_estimated_cost_usd": round(float(cost_usd or 0), 4),
        "provider_cost_calls": int(cost_calls or 0),
        "generation_cost_usd_recorded": round(float(generation_cost_usd or 0), 4),
        "workflow_runs": workflow_runs, "publishing_jobs": publishing_jobs,
        "referral_signups": referral_signups, "active_incidents": active_incidents,
        "labels": daily_labels, "daily_signups": daily_signups,
        "daily_generations": daily_generations,
        "countries": [{"name": row[0], "count": int(row[1])} for row in countries],
        "sources": [{"name": row[0] or "Unknown", "count": int(row[1])} for row in sources],
        "generation_types": [{"name": row[0] or "Unknown", "count": int(row[1])} for row in generation_types],
        "incidents": incidents, "monitor_snapshots": list(latest.values()),
        "provider_health": provider_health, "recent_generations": recent_generations,
        "recent_signups": recent_signups,
    }


@admin_intelligence.route("/", methods=["GET"])
@admin_required
def overview():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template(
        "admin_intelligence/overview.html",
        intelligence=data, period=str(days), period_days=days,
        period_start=start, period_end=end,
    )


@admin_intelligence.route("/users")
@admin_required
def users():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="User Intelligence", active="users", intelligence=data, period=str(days))


@admin_intelligence.route("/finance")
@admin_required
def finance():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="Financial Intelligence", active="finance", intelligence=data, period=str(days))


@admin_intelligence.route("/ai")
@admin_required
def ai():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="AI Platform Intelligence", active="ai", intelligence=data, period=str(days))


@admin_intelligence.route("/operations")
@admin_required
def operations():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="Infrastructure & Operations", active="operations", intelligence=data, period=str(days))


@admin_intelligence.route("/growth")
@admin_required
def growth():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="Marketing & Growth", active="growth", intelligence=data, period=str(days))


@admin_intelligence.route("/security")
@admin_required
def security():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="Security & Administration", active="security", intelligence=data, period=str(days))


@admin_intelligence.route("/automation")
@admin_required
def automation():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="Automation & Customer Experience", active="automation", intelligence=data, period=str(days))


@admin_intelligence.route("/reports")
@admin_required
def reports():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="Reports & Founder Intelligence", active="reports", intelligence=data, period=str(days))


@admin_intelligence.route("/settings")
@admin_required
def settings():
    days, start, end, previous_start = _period()
    data = _dashboard_data(days, start, end, previous_start)
    return render_template("admin_intelligence/department.html",
        department="Administration & Settings", active="settings", intelligence=data, period=str(days))


@admin_intelligence.route("/educational-studio")
@admin_required
def educational_studio():
    """Read-only, platform-wide monitor for legacy and normalized Educational Studio jobs."""
    import json
    import re
    from datetime import datetime
    from models import (
        UserContent, User, EduProject, EduProductionJob, EduMediaGenerationJob,
    )

    status_filter = (request.args.get("status") or "").strip().lower()
    allowed_statuses = {
        "ready", "completed", "failed", "processing", "pending", "queued",
        "running", "submitted", "pending_recovery", "generating",
    }

    def _json_object(value):
        try:
            parsed = json.loads(value or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _base_row(*, record_id, user_id, user, title, prompt, status,
                  created_at, updated_at, record_type, metadata=None,
                  outputs=None, file_url=None, error="", target_minutes=None,
                  language_mode="—", visual_mode="—", stage="", progress=None,
                  credit_cost=0, credit_charged=False, credit_refunded=False,
                  durations=None):
        return {
            "id": record_id,
            "user_id": user_id,
            "username": getattr(user, "username", None) or "Unknown user",
            "email": getattr(user, "email", None) or "",
            "title": title or "Educational Studio generation",
            "prompt": prompt or "",
            "status": (status or "unknown").lower(),
            "created_at": created_at,
            "updated_at": updated_at,
            "record_type": record_type,
            "language_mode": language_mode or "—",
            "visual_mode": visual_mode or "—",
            "target_minutes": target_minutes,
            "stage": stage or "",
            "progress": progress,
            "credit_cost": int(credit_cost or 0),
            "credit_charged": bool(credit_charged),
            "credit_refunded": bool(credit_refunded),
            "outputs": outputs if isinstance(outputs, dict) else {},
            "durations": durations if isinstance(durations, dict) else {},
            "file_url": file_url,
            "error": error or "",
            "metadata": metadata if isinstance(metadata, dict) else {},
        }

    rows = []

    # Consolidate final production attempts into one admin-facing row per weekly lesson.
    # Individual attempts remain visible in the summary's audit history.
    production_jobs = EduProductionJob.query.order_by(EduProductionJob.created_at.desc()).all()
    linked_content_ids = {
        job.user_content_id for job in production_jobs if job.user_content_id is not None
    }
    weekly_groups = {}

    for job in production_jobs:
        project = db.session.get(EduProject, job.project_id)
        user = db.session.get(User, job.user_id)
        content = db.session.get(UserContent, job.user_content_id) if job.user_content_id else None
        title = getattr(project, "title", None) or getattr(content, "title", None) or f"Educational production #{job.id}"
        match = re.search(r"\bweek\s*(\d+)\b", title, re.IGNORECASE)
        group_id = f"week-{match.group(1)}" if match else f"project-{job.project_id or job.id}"
        group_key = (job.user_id, group_id)

        content_meta = _json_object(getattr(content, "content_metadata", None))
        raw_outputs = _json_object(job.outputs_json)
        outputs = {}
        for key, value in raw_outputs.items():
            if isinstance(value, str) and value.strip():
                outputs[str(key)] = value
            elif isinstance(value, dict):
                url = value.get("url") or value.get("video_url") or value.get("storage_url")
                if url:
                    outputs[str(key)] = url
        if not outputs and content:
            outputs = content_meta.get("outputs") if isinstance(content_meta.get("outputs"), dict) else {}
        if not outputs and content and content.file_url:
            outputs = {"en": content.file_url}

        snapshot = _json_object(job.approved_snapshot_json)
        prompt = getattr(project, "prompt", None) or snapshot.get("prompt") or getattr(content, "body", None) or getattr(content, "summary", None)
        attempt = {
            "production_job_id": job.id,
            "project_id": job.project_id,
            "status": (job.status or "unknown").lower(),
            "error": (job.error_message or content_meta.get("error") or "") if (job.status or "").lower() == "failed" else "",
            "outputs": outputs,
            "durations": content_meta.get("actual_durations") or {},
            "credit_cost": int(job.credit_cost or 0),
            "credit_charged": bool(job.credit_charged),
            "credit_refunded": bool(job.credit_refunded),
            "created_at": job.created_at,
            "updated_at": job.updated_at,
        }
        group = weekly_groups.setdefault(group_key, {
            "user": user, "title": title, "project": project, "prompt": prompt,
            "attempts": [], "created_at": job.created_at, "updated_at": job.updated_at,
        })
        group["attempts"].append(attempt)
        if job.created_at and (not group["created_at"] or job.created_at < group["created_at"]):
            group["created_at"] = job.created_at
        if job.updated_at and (not group["updated_at"] or job.updated_at > group["updated_at"]):
            group["updated_at"] = job.updated_at
        if not group["project"] and project:
            group["project"] = project
        if not group["prompt"] and prompt:
            group["prompt"] = prompt

    for group_key, group in weekly_groups.items():
        attempts = group["attempts"]
        successful = [item for item in attempts if item["status"] in {"ready", "completed"} and item["outputs"]]
        winner = max(
            successful or attempts,
            key=lambda item: (
                bool(item["outputs"]),
                item["status"] in {"ready", "completed"},
                item["updated_at"] or item["created_at"] or datetime.min,
            ),
        )
        effective_status = "ready" if successful else winner["status"]
        project = group["project"]
        rows.append(_base_row(
            record_id=f"production-{winner['production_job_id']}",
            user_id=group_key[0],
            user=group["user"],
            title=group["title"],
            prompt=group["prompt"],
            status=effective_status,
            created_at=group["created_at"],
            updated_at=group["updated_at"],
            record_type="Final video production · weekly lesson summary",
            metadata={
                "weekly_summary": True,
                "attempt_count": len(attempts),
                "attempt_history": [
                    {
                        "production_job_id": item["production_job_id"],
                        "project_id": item["project_id"],
                        "status": item["status"],
                        "error": item["error"],
                    }
                    for item in sorted(attempts, key=lambda item: item["production_job_id"])
                ],
                "selected_production_id": winner["production_job_id"] if successful else None,
            },
            outputs=winner["outputs"] if successful else {},
            target_minutes=getattr(project, "target_duration_minutes", None),
            language_mode=getattr(project, "language_mode", "—"),
            visual_mode=getattr(project, "visual_mode", "—"),
            stage=f"{len(successful)} successful output(s) · {len(attempts)} attempt(s)",
            progress=100 if successful else None,
            credit_cost=sum(item["credit_cost"] for item in attempts if item["credit_charged"] and not item["credit_refunded"]),
            credit_charged=any(item["credit_charged"] and not item["credit_refunded"] for item in attempts),
            credit_refunded=all(item["credit_refunded"] for item in attempts),
            durations=winner["durations"] if successful else {},
            error=winner["error"] if not successful else "",
        ))

    # Scene-level provider jobs are included as their own operational records.
    media_jobs = EduMediaGenerationJob.query.order_by(EduMediaGenerationJob.created_at.desc()).all()
    for job in media_jobs:
        project = db.session.get(EduProject, job.project_id) if job.project_id else None
        user = db.session.get(User, job.user_id)
        output_url = job.storage_url or job.provider_video_url
        outputs = {f"Scene {job.scene_number}": output_url} if output_url else {}
        rows.append(_base_row(
            record_id=f"media-{job.id}",
            user_id=job.user_id,
            user=user,
            title=getattr(project, "title", None) or f"Educational scene {job.scene_number}",
            prompt=job.prompt or getattr(project, "prompt", None),
            status=job.status,
            created_at=job.created_at,
            updated_at=job.updated_at,
            record_type=f"Scene media · {job.media_category or 'media'}",
            metadata={
                "media_job_id": job.id,
                "project_id": job.project_id,
                "scene_id": job.scene_id,
                "scene_number": job.scene_number,
                "generation_mode": job.generation_mode,
                "provider": job.provider,
                "model_id": job.model_id,
                "provider_job_id": job.provider_job_id,
                "attempt_count": job.attempt_count,
                "duration_seconds": job.duration_seconds,
                "estimated_cost_usd": job.estimated_cost_usd,
            },
            outputs=outputs,
            error=job.error_message or "" if job.status == "failed" else "",
            target_minutes=getattr(project, "target_duration_minutes", None),
            language_mode=getattr(project, "language_mode", "—"),
            visual_mode=getattr(project, "visual_mode", "—"),
            stage=job.status,
            progress=100 if job.status in {"completed", "ready"} else None,
            credit_cost=job.credit_cost,
            credit_charged=job.credit_charged,
            credit_refunded=job.credit_refunded,
            durations={f"Scene {job.scene_number}": job.duration_seconds} if job.duration_seconds else {},
        ))

    # Legacy records remain visible. Avoid showing a linked UserContent twice
    # when it is already represented by its normalized production job.
    legacy_query = UserContent.query.filter(
        UserContent.source.in_(("script_studio", "educational_studio"))
    )
    for item in legacy_query.order_by(UserContent.created_at.desc()).all():
        if item.id in linked_content_ids:
            continue
        meta = _json_object(item.content_metadata)
        user = db.session.get(User, item.user_id)
        rows.append(_base_row(
            record_id=f"content-{item.id}",
            user_id=item.user_id,
            user=user,
            title=item.title or "Educational Studio generation",
            prompt=item.body or item.summary or "",
            status=item.status,
            created_at=item.created_at,
            updated_at=item.updated_at,
            record_type="Legacy saved generation",
            metadata=meta,
            outputs=meta.get("outputs") if isinstance(meta.get("outputs"), dict) else {},
            file_url=item.file_url,
            error=(meta.get("error") or meta.get("error_message") or "") if item.status == "failed" else "",
            target_minutes=meta.get("target_duration_minutes"),
            language_mode=meta.get("language_mode") or "—",
            visual_mode=meta.get("visual_mode") or "—",
            stage=meta.get("stage") or meta.get("progress_message") or "",
            progress=meta.get("progress"),
            credit_cost=meta.get("credit_cost") or meta.get("credit_cost_charged") or 0,
            credit_charged=meta.get("credit_charged", False),
            credit_refunded=meta.get("credit_refunded", False),
            durations=meta.get("actual_durations") or meta.get("actual_duration_seconds") or {},
        ))

    def _created_sort_key(row):
        value = row["created_at"]
        if value and value.tzinfo:
            value = value.replace(tzinfo=None)
        return value or datetime.min

    rows.sort(key=_created_sort_key, reverse=True)
    total = len(rows)
    ready = sum(row["status"] in {"ready", "completed"} for row in rows)
    failed = sum(row["status"] == "failed" for row in rows)
    active = sum(row["status"] in {
        "pending", "queued", "processing", "running", "submitted",
        "pending_recovery", "generating",
    } for row in rows)
    charged_credits = sum(
        row["credit_cost"] for row in rows
        if row["credit_charged"] and not row["credit_refunded"]
    )

    if status_filter in allowed_statuses:
        rows = [row for row in rows if row["status"] == status_filter]
    jobs = rows[:500]

    return render_template(
        "admin_intelligence/educational_studio.html",
        jobs=jobs, total=total, ready=ready, failed=failed, active=active,
        charged_credits=charged_credits, status_filter=status_filter,
    )
