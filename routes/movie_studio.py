"""Afrigen 2.0 Movie Studio Routes.

Full AI filmmaking workspace restricted strictly to Director Tier (Tier 3) and Admin.
"""
import json
import logging
import os
import tempfile
import time
import uuid

import requests

from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, abort, current_app
from flask_login import login_required, current_user
from extensions import csrf, limiter
from models import (
    db, MovieProject, MovieCharacter, MovieScene, MovieShot,
    StoryboardFrame, MovieAudioTrack, MovieTimeline, MovieRenderJob, UserContent, User
)
from services.entitlements import can_access_movie_studio, get_user_entitlements
from routes.main import admin_required, is_admin_user
from utils.validation import validate_clean_text
from services.movie_studio import (
    generate_screenplay_treatment, generate_character_portrait_asset,
    create_scene_shots_and_storyboards, generate_shot_video_clip,
    start_movie_render_job, generate_scene_pidgin_dialogue, sync_shot_dialogue
)

movie_studio_bp = Blueprint('movie_studio', __name__, url_prefix='/movie-studio')
logger = logging.getLogger(__name__)


def _movie_media_response(url, asset_type, asset_id):
    from services.ai_products import customer_error
    from services.media_proxy import MediaProxyError, proxy_media

    content_type = {
        'character': 'image/jpeg',
        'shot-image': 'image/jpeg',
        'shot-video': 'video/mp4',
        'project-cover': 'image/jpeg',
        'project-video': 'video/mp4',
        'job': 'video/mp4',
        'audio': 'audio/mpeg',
    }[asset_type]
    try:
        return proxy_media(url, f'afrigen-movie-{asset_type}-{asset_id}', content_type)
    except MediaProxyError:
        logger.exception('Movie Studio media proxy failed')
        product = 'video' if content_type.startswith('video/') else 'image'
        return customer_error(product), 502, {'Content-Type': 'text/plain; charset=utf-8'}


@movie_studio_bp.route('/')
@login_required
def index():
    """Movie Studio Home. Unlocked for Director tier; locked upgrade pitch for lower tiers."""
    entitlements = get_user_entitlements(current_user)
    if not can_access_movie_studio(current_user):
        return render_template('main/movie_studio/locked.html', entitlements=entitlements)

    projects = (
        MovieProject.query
        .filter_by(user_id=current_user.id)
        .order_by(MovieProject.updated_at.desc())
        .all()
    )
    recent_jobs = (
        MovieRenderJob.query
        .filter_by(user_id=current_user.id)
        .order_by(MovieRenderJob.created_at.desc())
        .limit(5)
        .all()
    )

    return render_template(
        'main/movie_studio/index.html',
        projects=projects,
        recent_jobs=recent_jobs,
        entitlements=entitlements
    )


@movie_studio_bp.route('/projects/create', methods=['POST'])
@login_required
def create_project():
    if not can_access_movie_studio(current_user):
        flash("Movie Studio is exclusively available on the Director plan.", "warning")
        return redirect(url_for('main.upgrade'))

    ok_title, title = validate_clean_text(request.form.get('title') or "Untitled Masterpiece", field_name="Title", required=True, max_length=200)
    ok_genre, genre = validate_clean_text(request.form.get('genre', 'Afrofuturism'), field_name="Genre", max_length=100)
    ok_tone, cinematic_tone = validate_clean_text(request.form.get('cinematic_tone', 'Moody & Cinematic'), field_name="Cinematic tone", max_length=100)
    ok_logline, logline = validate_clean_text(request.form.get('logline'), field_name="Logline", max_length=2000)
    for valid, err in ((ok_title, title), (ok_genre, genre), (ok_tone, cinematic_tone), (ok_logline, logline)):
        if not valid:
            flash(err, "danger")
            return redirect(url_for('movie_studio.index'))
    aspect_ratio = request.form.get('aspect_ratio', '16:9')
    if aspect_ratio not in {'16:9', '9:16', '1:1'}:
        aspect_ratio = '16:9'
    try:
        requested_duration = int(request.form.get('target_duration', 60))
    except (TypeError, ValueError):
        requested_duration = 60
    target_duration = requested_duration if requested_duration in {60, 180, 300} else 60

    project = MovieProject(
        user_id=current_user.id,
        title=title,
        genre=genre,
        cinematic_tone=cinematic_tone,
        aspect_ratio=aspect_ratio,
        target_duration=target_duration,
        logline=logline,
        status="draft"
    )
    db.session.add(project)
    db.session.commit()

    # Generate the initial treatment and report its actual outcome.
    treatment_ok, treatment_message = generate_screenplay_treatment(project)
    if treatment_ok:
        flash(f"Movie project '{title}' created and screenplay generated successfully!", "success")
    else:
        db.session.refresh(project)
        flash(
            f"Movie project '{title}' was created, but screenplay generation failed: "
            f"{treatment_message or 'Please retry from the project workspace.'}",
            "warning",
        )
    return redirect(url_for('movie_studio.project_workspace', project_id=project.id))


@movie_studio_bp.route('/projects/<int:project_id>')
@login_required
def project_workspace(project_id):
    if not can_access_movie_studio(current_user):
        return render_template('main/movie_studio/locked.html', entitlements=get_user_entitlements(current_user))

    project = db.session.get(MovieProject, project_id)
    if not project or project.user_id != current_user.id:
        flash("Movie project not found or unauthorized.", "danger")
        return redirect(url_for('movie_studio.index'))

    from models import DramaEpisode
    drama_episode = DramaEpisode.query.filter_by(movie_project_id=project.id).first()
    return render_template(
        'main/movie_studio/project.html',
        project=project,
        drama_episode=drama_episode,
        entitlements=get_user_entitlements(current_user)
    )


@movie_studio_bp.route('/projects/<int:project_id>/treatment', methods=['POST'])
@login_required
def regenerate_treatment(project_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    project = db.session.get(MovieProject, project_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404

    ok, msg = generate_screenplay_treatment(project)
    return jsonify({"success": ok, "message": msg})


@movie_studio_bp.route('/projects/<int:project_id>/characters/<int:char_id>/portrait', methods=['POST'])
@login_required
def generate_character_portrait(project_id, char_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    project = db.session.get(MovieProject, project_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404

    character = db.session.get(MovieCharacter, char_id)
    if not character or character.project_id != project.id:
        return jsonify({"success": False, "error": "Character not found"}), 404

    ok, url_or_err = generate_character_portrait_asset(char_id)
    return jsonify({
        "success": ok,
        "image_url": url_for(
            'movie_studio.movie_media',
            asset_type='character',
            asset_id=char_id,
        ) if ok else None,
        "error": None if ok else url_or_err,
    })


@movie_studio_bp.route('/projects/<int:project_id>/characters/<int:char_id>/update', methods=['POST'])
@login_required
def update_character(project_id, char_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    project = db.session.get(MovieProject, project_id)
    character = db.session.get(MovieCharacter, char_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404
    if not character or character.project_id != project.id:
        return jsonify({"success": False, "error": "Character not found"}), 404

    ok_app, phys_app = validate_clean_text(request.form.get("physical_appearance"), field_name="Physical appearance", max_length=3000)
    ok_cloth, clothing = validate_clean_text(request.form.get("clothing"), field_name="Clothing", max_length=1500)
    if not ok_app or not ok_cloth:
        return jsonify({"success": False, "error": phys_app if not ok_app else clothing}), 400
    character.physical_appearance = phys_app
    character.clothing = clothing
    voice = (request.form.get("voice_attributes") or "").strip()
    allowed_voices = {"en-NG-AbeoNeural", "en-NG-EzinneNeural"}
    character.voice_attributes = voice if voice in allowed_voices else None
    db.session.commit()
    return jsonify({"success": True, "message": "Character continuity settings saved."})


@movie_studio_bp.route('/projects/<int:project_id>/scenes/<int:scene_id>/storyboard', methods=['POST'])
@login_required
def generate_storyboards(project_id, scene_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    project = db.session.get(MovieProject, project_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404

    from models import MovieScene
    scene = db.session.get(MovieScene, scene_id)
    if not scene or scene.project_id != project.id:
        return jsonify({"success": False, "error": "Scene not found"}), 404

    ok, msg = create_scene_shots_and_storyboards(scene_id)
    return jsonify({"success": ok, "message": msg})


@movie_studio_bp.route('/projects/<int:project_id>/scenes/<int:scene_id>/dialogue', methods=['POST'])
@login_required
def generate_scene_dialogue(project_id, scene_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403
    project = db.session.get(MovieProject, project_id)
    scene = db.session.get(MovieScene, scene_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404
    if not scene or scene.project_id != project.id:
        return jsonify({"success": False, "error": "Scene not found"}), 404
    ok, message, tracks = generate_scene_pidgin_dialogue(scene_id)
    if not ok:
        return jsonify({"success": False, "message": message, "tracks": []}), 400

    synced_count = 0
    pending_count = 0
    for item in tracks:
        shot = db.session.get(MovieShot, item["shot_id"])
        if shot and shot.status == "completed" and shot.video_url:
            synced, sync_result = sync_shot_dialogue(shot.id)
            if synced:
                synced_count += 1
            else:
                pending_count += 1
                logger.warning("Dialogue saved but auto lip-sync is pending for shot %s: %s", shot.id, sync_result)
        else:
            pending_count += 1

    return jsonify({
        "success": True,
        "message": f"{message} {synced_count} completed shot(s) lip-synced automatically.",
        "tracks": tracks,
        "synced_count": synced_count,
        "pending_count": pending_count,
    })


@movie_studio_bp.route('/projects/<int:project_id>/shots/<int:shot_id>/lip-sync', methods=['POST'])
@login_required
def lip_sync_shot(project_id, shot_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403
    project = db.session.get(MovieProject, project_id)
    shot = db.session.get(MovieShot, shot_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404
    if not shot or shot.project_id != project.id:
        return jsonify({"success": False, "error": "Shot not found"}), 404
    ok, url_or_error = sync_shot_dialogue(shot_id)
    return jsonify({
        "success": ok,
        "video_url": url_for('movie_studio.movie_media', asset_type='shot-video', asset_id=shot_id) if ok else None,
        "error": None if ok else url_or_error,
    })


@movie_studio_bp.route('/projects/<int:project_id>/shots/<int:shot_id>/generate', methods=['POST'])
@login_required
def generate_shot(project_id, shot_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    project = db.session.get(MovieProject, project_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404

    from models import MovieShot
    shot = db.session.get(MovieShot, shot_id)
    if not shot or shot.project_id != project.id:
        return jsonify({"success": False, "error": "Shot not found"}), 404

    ok, url_or_err = generate_shot_video_clip(shot_id)
    return jsonify({
        "success": ok,
        "video_url": url_for(
            'movie_studio.movie_media',
            asset_type='shot-video',
            asset_id=shot_id,
        ) if ok else None,
        "error": None if ok else url_or_err,
    })


@movie_studio_bp.route('/projects/<int:project_id>/render', methods=['POST'])
@login_required
def trigger_render(project_id):
    if not can_access_movie_studio(current_user):
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    project = db.session.get(MovieProject, project_id)
    if not project or project.user_id != current_user.id:
        return jsonify({"success": False, "error": "Not found"}), 404

    ok, job_id_or_err = start_movie_render_job(project.id, current_user.id)
    return jsonify({"success": ok, "job_id": job_id_or_err if ok else None, "error": None if ok else job_id_or_err})


@movie_studio_bp.route('/render-jobs/<int:job_id>/status')
@login_required
def render_job_status(job_id):
    job = db.session.get(MovieRenderJob, job_id)
    if not job or job.user_id != current_user.id:
        return jsonify({"success": False, "error": "Job not found"}), 404

    return jsonify({
        "success": True,
        "status": job.status,
        "progress": job.progress,
        "output_video_url": url_for(
            'movie_studio.movie_media',
            asset_type='job',
            asset_id=job.id,
        ) if job.output_video_url else None,
        "error_message": (
            "Afrigen Movie Engine couldn't complete this render. Please try again."
            if job.error_message else None
        )
    })


@movie_studio_bp.route('/media/<asset_type>/<int:asset_id>')
@login_required
def movie_media(asset_type, asset_id):
    if not can_access_movie_studio(current_user):
        abort(404)

    url = None
    if asset_type == 'character':
        asset = db.session.get(MovieCharacter, asset_id)
        if asset and asset.project.user_id == current_user.id:
            url = asset.reference_image_url
    elif asset_type in ('shot-image', 'shot-video'):
        asset = db.session.get(MovieShot, asset_id)
        if asset and asset.project.user_id == current_user.id:
            url = asset.reference_image_url if asset_type == 'shot-image' else asset.video_url
    elif asset_type in ('project-cover', 'project-video'):
        asset = db.session.get(MovieProject, asset_id)
        if asset and asset.user_id == current_user.id:
            url = asset.cover_image_url if asset_type == 'project-cover' else asset.final_video_url
    elif asset_type == 'job':
        asset = db.session.get(MovieRenderJob, asset_id)
        if asset and asset.user_id == current_user.id:
            url = asset.output_video_url
    elif asset_type == 'audio':
        asset = db.session.get(MovieAudioTrack, asset_id)
        if asset and asset.project.user_id == current_user.id:
            url = asset.audio_url

    if not url:
        abort(404)
    return _movie_media_response(url, asset_type, asset_id)


# ---------- Instructional / Script-to-Video Studio (1080p Broadcast Mastering) ----------

@movie_studio_bp.route('/script-studio', methods=['GET'])
@login_required
def script_studio():
    if not can_access_movie_studio(current_user):
        return render_template('main/movie_studio/locked.html', entitlements=get_user_entitlements(current_user))

    raw_jobs = (
        UserContent.query.filter_by(user_id=current_user.id, source="script_studio")
        .order_by(UserContent.created_at.desc())
        .limit(15)
        .all()
    )
    jobs = []
    for row in raw_jobs:
        try:
            meta = json.loads(row.content_metadata or "{}")
        except (TypeError, ValueError):
            meta = {}
        jobs.append({"record": row, "meta": meta})

    return render_template('main/movie_studio/script_studio.html', jobs=jobs, is_admin=is_admin_user(current_user))


@movie_studio_bp.route('/script-studio/parse', methods=['POST'])
@login_required
@limiter.exempt
def script_studio_parse():
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    from services.instructional_video import parse_production_script

    payload = request.get_json(silent=True) or {}
    raw_script = payload.get("script") or request.form.get("script") or ""
    language_mode = str(payload.get("language_mode") or request.form.get("language_mode") or "both").strip().lower()
    language_mode = {"pidgin": "pcm", "nigerian_pidgin": "pcm", "english": "en"}.get(language_mode, language_mode)
    if language_mode not in {"both", "en", "pcm"}:
        language_mode = "both"
    ok_script, clean_script = validate_clean_text(raw_script, field_name="Script", required=True, max_length=50000)
    if not ok_script:
        return jsonify({"ok": False, "error": clean_script}), 400
    try:
        parsed = parse_production_script(clean_script, user=current_user, language_mode=language_mode)
    except ValueError as exc:
        current_app.logger.warning("Script Studio lesson planning failed validation: %s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 422
    except Exception:
        current_app.logger.exception("Script Studio lesson planning failed")
        return jsonify({"ok": False, "error": "Afrigen could not prepare the scene preview. Please try again shortly."}), 502
    from services.visual_intelligence import build_visual_intelligence_plan
    visual_plan = build_visual_intelligence_plan(parsed)
    return jsonify({"ok": True, "parsed": parsed, "visual_plan": visual_plan})


@movie_studio_bp.route('/script-studio/render', methods=['POST'])
@login_required
@limiter.exempt
def script_studio_render():
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    from services.instructional_video import start_instructional_production_job

    ok_script, raw_script = validate_clean_text(request.form.get("script"), field_name="Script", required=True, max_length=50000)
    language_mode = request.form.get("language_mode", "both")
    visual_mode = request.form.get("visual_mode", "storyboard")
    voice_id = request.form.get("voice_id", "en-NG-AbeoNeural")
    language_mode = {"pidgin": "pcm", "nigerian_pidgin": "pcm", "english": "en"}.get(language_mode, language_mode)
    if language_mode not in {"both", "en", "pcm"}:
        language_mode = "both"
    if visual_mode not in {"storyboard", "ai_video"}:
        visual_mode = "storyboard"
    if voice_id not in {"en-NG-AbeoNeural", "en-NG-EzinneNeural"}:
        voice_id = "en-NG-AbeoNeural"

    if not ok_script:
        if request.headers.get("Accept") == "application/json":
            return jsonify({"ok": False, "error": raw_script}), 400
        flash(raw_script, "warning")
        return redirect(url_for("movie_studio.script_studio"))

    ok, info = start_instructional_production_job(
        app_obj=current_app._get_current_object(),
        user_id=current_user.id,
        raw_script=raw_script,
        language_mode=language_mode,
        visual_mode=visual_mode,
        voice_id=voice_id,
        user=current_user,
        sync=bool(current_app.config.get("TESTING")),
    )
    if request.headers.get("Accept") == "application/json":
        return jsonify({"ok": ok, **info}), (200 if ok else 400)

    if ok:
        language_label = {"both": "English and Nigerian Pidgin", "en": "English", "pcm": "Nigerian Pidgin"}.get(language_mode, "selected-language")
        flash(f"1080p Broadcast production queued! Your {language_label} narration master(s) are rendering below.", "success")
    else:
        flash(info.get("error", "Could not start script render."), "danger")
    return redirect(url_for("movie_studio.script_studio"))



@movie_studio_bp.route('/script-studio/admin/jobs/<int:job_id>/retry', methods=['POST'])
@admin_required
def retry_script_studio_job(job_id):
    """Rebuild a failed Script Studio job from its original prompt as a new record."""
    from services.instructional_video import start_instructional_production_job

    row = (UserContent.query.filter_by(
        id=job_id, source="script_studio"
    ).with_for_update().first())
    if not row:
        return jsonify({"ok": False, "error": "Script Studio job not found."}), 404
    if row.status != "failed":
        return jsonify({"ok": False, "error": "Only failed Script Studio jobs can be retried."}), 409
    if not (row.body or "").strip():
        return jsonify({"ok": False, "error": "The original lesson prompt is missing; this job cannot be retried safely."}), 409

    try:
        parent_meta = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        parent_meta = {}
    if parent_meta.get("retry_child_id"):
        return jsonify({
            "ok": False,
            "error": "A retry has already been created for this job.",
            "retry_job_id": parent_meta["retry_child_id"],
        }), 409
    if parent_meta.get("retry_in_progress"):
        return jsonify({"ok": False, "error": "A retry is already being prepared for this job."}), 409

    language_mode = parent_meta.get("language_mode", "both")
    if language_mode not in {"both", "en", "pcm"}:
        language_mode = "both"
    visual_mode = parent_meta.get("visual_mode", "storyboard")
    if visual_mode not in {"storyboard", "ai_video"}:
        visual_mode = "storyboard"
    voice_id = parent_meta.get("voice_id", "en-NG-AbeoNeural")
    if voice_id not in {"en-NG-AbeoNeural", "en-NG-EzinneNeural"}:
        voice_id = "en-NG-AbeoNeural"
    owner = db.session.get(User, row.user_id)
    if not owner:
        return jsonify({"ok": False, "error": "The original job owner could not be found."}), 409

    # A retry is a new job, so only safe, durable assets and still-unused,
    # unexpired approvals may be carried forward. Paid approvals are rebound to
    # the child job before it is committed to the queue; consumed/provider
    # request state is never copied.
    from services.instructional_video import parse_production_script, _saved_asset_satisfies_scene
    from services.visual_intelligence import build_visual_intelligence_plan, validate_paid_scene_approval
    from services.video import KLING_T2V_MODEL, estimate_fal_video_cost

    parsed_retry = parse_production_script(row.body, user=owner, language_mode=language_mode)
    retry_plan = build_visual_intelligence_plan(parsed_retry)
    retry_scenes = retry_plan.get("scenes") or []
    parent_assets = parent_meta.get("scene_assets") or {}
    parent_approvals = parent_meta.get("paid_scene_approvals") or {}
    retry_assets = {}
    transferable_approvals = {}
    missing_approval_scenes = []

    for scene_plan in retry_scenes:
        scene_number = int(scene_plan.get("scene_number") or 0)
        scene_key = str(scene_number)
        asset = parent_assets.get(scene_key) or {}
        if _saved_asset_satisfies_scene(scene_plan, asset):
            retry_assets[scene_key] = dict(asset)
            continue
        if not scene_plan.get("requires_motion"):
            continue

        approval = parent_approvals.get(scene_key)
        estimated_cost = estimate_fal_video_cost(KLING_T2V_MODEL, "5")
        if validate_paid_scene_approval(
            approval,
            job_id=row.id,
            user_id=row.user_id,
            scene_number=scene_number,
            provider_model=KLING_T2V_MODEL,
            duration_seconds=5,
            estimated_cost_usd=estimated_cost,
        ) and approval.get("billing_status") == "not_reserved":
            transferable_approvals[scene_key] = dict(approval)
        else:
            missing_approval_scenes.append(scene_number)

    if missing_approval_scenes:
        scene_labels = ", ".join(str(number) for number in missing_approval_scenes)
        return jsonify({
            "ok": False,
            "error": (
                f"Approve the practical footage for scene(s) {scene_labels} before retrying. "
                "No retry job was created and no credits were charged."
            ),
            "missing_approval_scenes": missing_approval_scenes,
            "requires_admin_approval": True,
        }), 409

    def _retry_metadata_for_child(child_job_id):
        child_approvals = {}
        for scene_key, source_approval in transferable_approvals.items():
            cloned = dict(source_approval)
            cloned.update({
                "approval_id": uuid.uuid4().hex,
                "job_id": int(child_job_id),
                "user_id": int(row.user_id),
                "consumed": False,
                "billing_status": "not_reserved",
            })
            for transient_key in (
                "credit_cost", "provider_cost_estimate_usd", "provider_status",
                "provider_request_id", "provider_error", "provider_accepted_at",
                "reserved_at", "completed_at", "refund_status", "refunded_at",
                "recovery_required",
            ):
                cloned.pop(transient_key, None)
            child_approvals[scene_key] = cloned
        return {
            "scene_assets": retry_assets,
            "paid_scene_approvals": child_approvals,
            "retry_parent_id": int(row.id),
        }

    # Persist a retry lease before creating the child record to prevent duplicate
    # clicks/admin requests from creating multiple videos.
    parent_meta["retry_in_progress"] = True
    row.content_metadata = json.dumps(parent_meta)
    db.session.commit()

    try:
        ok, result = start_instructional_production_job(
            app_obj=current_app._get_current_object(),
            user_id=row.user_id,
            raw_script=row.body,
            language_mode=language_mode,
            visual_mode=visual_mode,
            voice_id=voice_id,
            user=owner,
            sync=False,
            initial_metadata=_retry_metadata_for_child,
        )
        if not ok or not result.get("job_id"):
            raise ValueError(result.get("error") or "Afrigen could not create the retry job.")

        # The retry is a fresh record with a newly parsed plan. No old scene assets,
        # paid approvals, provider request IDs, or output URLs are copied across.
        parent = db.session.get(UserContent, job_id)
        meta = json.loads(parent.content_metadata or "{}")
        meta.pop("retry_in_progress", None)
        meta["retry_child_id"] = int(result["job_id"])
        parent.content_metadata = json.dumps(meta)
        db.session.commit()
        return jsonify({
            "ok": True,
            "original_job_id": job_id,
            "job_id": int(result["job_id"]),
            "status": "queued",
            "message": "A fresh retry job was queued using the original prompt and current scene planner.",
        }), 202
    except Exception as exc:
        db.session.rollback()
        parent = db.session.get(UserContent, job_id)
        if parent:
            try:
                meta = json.loads(parent.content_metadata or "{}")
            except (TypeError, ValueError):
                meta = {}
            meta.pop("retry_in_progress", None)
            parent.content_metadata = json.dumps(meta)
            db.session.commit()
        logger.exception("Script Studio retry failed for original job %s", job_id)
        return jsonify({"ok": False, "error": str(exc)}), 422


@movie_studio_bp.route('/script-studio/admin/jobs/<int:job_id>/approve-scene', methods=['POST'])
@admin_required
def approve_script_studio_paid_scene(job_id):
    """Create a short-lived, tightly scoped approval; this route never generates."""
    from services.video import KLING_T2V_MODEL, estimate_fal_video_cost

    row = (UserContent.query.filter_by(
        id=job_id, source="script_studio"
    ).with_for_update().first())
    if not row:
        return jsonify({"ok": False, "error": "Script Studio job not found."}), 404

    payload = request.get_json(silent=True) or {}
    try:
        scene_number = int(payload.get("scene_number"))
        max_cost_usd = float(payload.get("max_provider_cost_usd"))
        ttl_minutes = int(payload.get("expires_in_minutes", 30))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "A valid scene number and spend cap are required."}), 400

    if scene_number < 1 or not 0.225 <= max_cost_usd <= 0.30:
        return jsonify({"ok": False, "error": "Spend cap must cover the fixed 5-second estimate and cannot exceed $0.30."}), 400
    if ttl_minutes < 1 or ttl_minutes > 60:
        return jsonify({"ok": False, "error": "Approval expiry must be between 1 and 60 minutes."}), 400

    try:
        metadata = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}
    plan = metadata.get("visual_plan") or {}
    scene = next(
        (item for item in (plan.get("scenes") or [])
         if int(item.get("scene_number") or 0) == scene_number),
        None,
    )
    if not scene or not scene.get("requires_motion"):
        return jsonify({"ok": False, "error": "That scene is not marked as requiring practical moving footage."}), 409

    saved = (metadata.get("scene_assets") or {}).get(str(scene_number)) or {}
    if saved.get("url") and saved.get("kind") == "video":
        return jsonify({"ok": False, "error": "This scene already has saved video footage."}), 409

    estimated_cost = estimate_fal_video_cost(KLING_T2V_MODEL, "5")
    if max_cost_usd < estimated_cost:
        return jsonify({"ok": False, "error": "Spend cap is below the current 5-second estimate."}), 400

    approvals = metadata.setdefault("paid_scene_approvals", {})
    existing = approvals.get(str(scene_number))
    try:
        existing_is_active = (
            isinstance(existing, dict)
            and existing.get("status") == "approved"
            and existing.get("consumed") is False
            and float(existing.get("expires_at") or 0) > time.time()
        )
    except (TypeError, ValueError, OverflowError):
        existing_is_active = False
    if existing_is_active:
        return jsonify({"ok": False, "error": "An active approval already exists for this scene."}), 409

    approval = {
        "status": "approved",
        "approval_id": uuid.uuid4().hex,
        "approved_by": int(current_user.id),
        "job_id": int(row.id),
        "user_id": int(row.user_id),
        "scene_number": scene_number,
        "provider_model": str(KLING_T2V_MODEL),
        "duration_seconds": 5,
        "estimated_provider_cost_usd": estimated_cost,
        "max_provider_cost_usd": max_cost_usd,
        "expires_at": time.time() + ttl_minutes * 60,
        "consumed": False,
        "billing_status": "not_reserved",
        "created_at": time.time(),
    }
    approvals[str(scene_number)] = approval
    row.content_metadata = json.dumps(metadata)
    row.updated_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    db.session.commit()

    return jsonify({
        "ok": True,
        "message": "Approval recorded. No generation or credit charge has occurred.",
        "approval": {
            "approval_id": approval["approval_id"],
            "job_id": row.id,
            "scene_number": scene_number,
            "duration_seconds": 5,
            "estimated_provider_cost_usd": estimated_cost,
            "max_provider_cost_usd": max_cost_usd,
            "expires_at": approval["expires_at"],
        },
    }), 201


@movie_studio_bp.route('/script-studio/admin/jobs/<int:job_id>/scenes/<int:scene_number>/recover', methods=['POST'])
@admin_required
def recover_script_studio_practical_scene(job_id, scene_number):
    """Recover an already-accepted practical-scene request; never submit or refund."""
    from services.instructional_video import _recover_approved_practical_scene_asset

    if scene_number < 1:
        return jsonify({"ok": False, "error": "Scene number must be positive."}), 400

    # This is a read-only preflight. Do not hold a database row lock while
    # polling/downloading from the provider; the recovery helper locks only
    # when it persists the reconciled result.
    row = UserContent.query.filter_by(
        id=job_id, source="script_studio"
    ).first()
    if not row:
        return jsonify({"ok": False, "error": "Script Studio job not found."}), 404

    try:
        metadata = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}

    plan = metadata.get("visual_plan") or {}
    scene = next(
        (item for item in (plan.get("scenes") or [])
         if int(item.get("scene_number") or 0) == scene_number),
        None,
    )
    if not scene or not scene.get("requires_motion"):
        return jsonify({"ok": False, "error": "This scene is not marked as requiring practical moving footage."}), 409

    saved = (metadata.get("scene_assets") or {}).get(str(scene_number)) or {}
    if saved.get("kind") == "video" and str(saved.get("url") or "").startswith("https://"):
        return jsonify({"ok": True, "status": "recovered", "already_saved": True, "asset": saved}), 200

    approval = (metadata.get("paid_scene_approvals") or {}).get(str(scene_number)) or {}
    if approval.get("billing_status") != "charged":
        return jsonify({"ok": False, "error": "No charged admin-approved generation exists for this scene."}), 409
    if approval.get("provider_status") not in {"accepted", "unknown"}:
        return jsonify({"ok": False, "error": "Only accepted or ambiguous provider requests can be reconciled here."}), 409
    if not approval.get("provider_request_id") or not approval.get("provider_model"):
        return jsonify({"ok": False, "error": "The accepted request is missing its durable provider reference."}), 409

    temp_dir = tempfile.mkdtemp(prefix=f"afrigen_admin_recovery_{job_id}_{scene_number}_")
    try:
        result = _recover_approved_practical_scene_asset(job_id, scene_number, temp_dir)
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "Admin practical-scene recovery failed for job %s scene %s",
            job_id, scene_number,
        )
        return jsonify({
            "ok": False,
            "status": "recovery_required",
            "error": "Recovery stopped safely. No new generation was submitted and no refund was issued.",
        }), 502
    finally:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)

    if result.get("ok"):
        return jsonify({
            "ok": True,
            "status": "recovered",
            "scene_number": scene_number,
            "asset": result.get("asset"),
            "already_saved": bool(result.get("already_saved")),
            "message": "Existing footage was recovered and saved. No new generation or credit charge occurred.",
        }), 200
    if result.get("pending"):
        return jsonify({
            "ok": True,
            "status": "pending",
            "scene_number": scene_number,
            "message": "The original request is still processing. Retry recovery later; no new generation or refund occurred.",
        }), 202
    return jsonify({
        "ok": False,
        "status": "recovery_required",
        "scene_number": scene_number,
        "error": result.get("error") or "The existing request could not be recovered.",
    }), 409


@movie_studio_bp.route('/script-studio/jobs/<int:job_id>', methods=['GET'])
@login_required
def script_studio_job_status(job_id):
    row = db.session.get(UserContent, job_id)
    if not row or row.user_id != current_user.id or row.source != "script_studio":
        return jsonify({"ok": False, "error": "Not found"}), 404
    try:
        meta = json.loads(row.content_metadata or "{}")
    except (TypeError, ValueError):
        meta = {}
    return jsonify({
        "ok": True,
        "id": row.id,
        "status": row.status,
        "title": row.title,
        "progress": meta.get("progress", 0),
        "stage": meta.get("stage", ""),
        "outputs": meta.get("outputs", {}),
        "spec": meta.get("spec", ""),
        "error": meta.get("error"),
    })



@movie_studio_bp.route('/admin/recover-script-studio-69', methods=['POST'])
@admin_required
def recover_script_studio_69():
    """Recover the three original paid Kling results for interrupted job 69.

    This endpoint only retrieves existing Fal request results. It never submits
    a generation request. Once every scene is durably stored, the normal queue
    resumes voiceover and mastering using those saved assets.
    """
    from models import UserContent
    from services.instructional_video import _persist_scene_asset, parse_production_script

    job = db.session.get(UserContent, 69)
    if not job or job.source != "script_studio":
        return jsonify({"success": False, "message": "Recovery job not found."}), 404

    try:
        metadata = json.loads(job.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}

    parsed = parse_production_script(job.body or "")
    scenes = parsed.get("scenes") or []
    if len(scenes) != 3:
        return jsonify({"success": False, "message": "The saved job does not contain the expected three scenes."}), 409
    if metadata.get("visual_mode") != "ai_video":
        return jsonify({"success": False, "message": "This recovery is only for the original AI-video job."}), 409
    if job.status == "ready" and job.file_url:
        return jsonify({"success": True, "message": "This job is already complete."})

    request_ids = {
        1: "01a23342-5260-7b12-a8b5-92ac215dd453",
        2: "01a23345-edec-7b02-9c96-f5adcd55c5a7",
        3: "01a23349-c06e-7b71-a172-76ac7e7d8621",
    }
    model = "fal-ai/kling-video/v1/standard/text-to-video"
    saved_assets = metadata.get("scene_assets") or {}
    recovered = []

    try:
        import fal_client
        for scene_number, request_id in request_ids.items():
            existing = saved_assets.get(str(scene_number)) or {}
            if existing.get("url") and existing.get("kind") == "video":
                recovered.append(scene_number)
                continue

            status = fal_client.status(model, request_id, logs=False)
            state = str(getattr(status, "status", status)).upper()
            if "COMPLETED" not in state:
                return jsonify({
                    "success": False,
                    "message": f"Original scene {scene_number} is not complete at Fal (status: {state[:40]}). No new generation was submitted.",
                    "recovered_scenes": recovered,
                }), 409

            result = fal_client.result(model, request_id)
            video = result.get("video") if isinstance(result, dict) else None
            video_url = video.get("url") if isinstance(video, dict) else None
            if not video_url or not str(video_url).startswith("https://"):
                return jsonify({
                    "success": False,
                    "message": f"Fal did not return a valid video URL for original scene {scene_number}.",
                    "recovered_scenes": recovered,
                }), 502

            response = requests.get(video_url, timeout=(20, 240), stream=True)
            response.raise_for_status()
            fd, local_path = tempfile.mkstemp(prefix=f"afrigen_recovery_scene_{scene_number}_", suffix=".mp4")
            os.close(fd)
            try:
                total = 0
                with open(local_path, "wb") as target:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > 250 * 1024 * 1024:
                            raise RuntimeError("Original scene video exceeded the 250 MB recovery limit.")
                        target.write(chunk)
                if total < 1024:
                    raise RuntimeError("Fal returned an empty or invalid scene video.")
                durable_url = _persist_scene_asset(local_path, scene_number, True)
                if not durable_url:
                    raise RuntimeError("Could not persist recovered scene to durable storage.")
            finally:
                try:
                    os.remove(local_path)
                except OSError:
                    pass

            saved_assets[str(scene_number)] = {
                "url": durable_url,
                "kind": "video",
                "recovered_from_request_id": request_id,
            }
            metadata["scene_assets"] = saved_assets
            metadata["recovery_required"] = True
            metadata["safe_to_retry"] = False
            job.content_metadata = json.dumps(metadata)
            job.updated_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).replace(tzinfo=None)
            db.session.commit()
            recovered.append(scene_number)

        # All three original videos are now durable. The existing queue runner
        # will restore them and skip paid visual generation before mastering.
        metadata.update({
            "progress": 30,
            "stage": "Original scenes recovered — queued for voiceover and mastering",
            "scene_assets": saved_assets,
            "recovery_required": False,
            "safe_to_retry": True,
            "error": None,
        })
        job.content_metadata = json.dumps(metadata)
        job.status = "queued"
        job.updated_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).replace(tzinfo=None)
        db.session.commit()
        return jsonify({
            "success": True,
            "message": "All three original scene videos were recovered and queued for voiceover and mastering. No new video generation was submitted.",
            "recovered_scenes": recovered,
            "status": "queued",
        })
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Original Kling scene recovery failed for Script Studio job 69")
        return jsonify({
            "success": False,
            "message": "Recovery stopped safely. No new video generation was submitted. Check server logs for the retrieval or storage error.",
            "recovered_scenes": recovered,
        }), 500



@movie_studio_bp.route('/admin/recover-script-studio-71', methods=['POST'])
@admin_required
def recover_script_studio_71():
    """Recover the three already-completed FAL clips for job 71; never generate."""
    from models import UserContent
    from services.instructional_video import _persist_scene_asset, parse_production_script

    job = db.session.get(UserContent, 71)
    if not job or job.source != "script_studio":
        return jsonify({"success": False, "message": "Recovery job not found."}), 404

    try:
        metadata = json.loads(job.content_metadata or "{}")
    except (TypeError, ValueError):
        metadata = {}

    scenes = (parse_production_script(job.body or "").get("scenes") or [])
    if len(scenes) != 3 or metadata.get("visual_mode") != "ai_video":
        return jsonify({"success": False, "message": "Job 71 does not match the expected three-scene AI-video job."}), 409
    if job.status == "ready" and job.file_url:
        return jsonify({"success": True, "message": "Job 71 is already complete."})

    source_urls = {
        1: "https://v3b.fal.media/files/b/0ab4d4f4/hq_iYWNZ_dMTKQGvYOFbZ_output.mp4",
        2: "https://v3b.fal.media/files/b/0ab4d4f6/6DPCVx9fLwIrtvEE3ROy1_output.mp4",
        3: "https://v3b.fal.media/files/b/0ab4d504/i_kJ3wiGzjZhY-Qsv6eUf_output.mp4",
    }
    request_ids = {
        1: "01a237bb-ae1d-7ee2-bde2-00eb5af62425",
        2: "01a237bb-c305-7f53-abcd-a53427ca2bbd",
        3: "01a237bb-d7ef-7fc1-8e79-57f14f7df56e",
    }
    saved_assets = metadata.get("scene_assets") or {}
    recovered = []

    try:
        for scene_number, video_url in source_urls.items():
            existing = saved_assets.get(str(scene_number)) or {}
            if existing.get("url") and existing.get("kind") == "video":
                recovered.append(scene_number)
                continue

            response = requests.get(video_url, timeout=(20, 240), stream=True)
            response.raise_for_status()
            fd, local_path = tempfile.mkstemp(prefix=f"afrigen_job71_scene_{scene_number}_", suffix=".mp4")
            os.close(fd)
            try:
                total = 0
                with open(local_path, "wb") as target:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > 250 * 1024 * 1024:
                            raise RuntimeError(f"Scene {scene_number} exceeds the 250 MB recovery limit.")
                        target.write(chunk)
                if total < 1024:
                    raise RuntimeError(f"Scene {scene_number} download was empty or invalid.")
                durable_url = _persist_scene_asset(local_path, scene_number, True)
                if not durable_url:
                    raise RuntimeError(f"Could not persist recovered scene {scene_number}.")
            finally:
                try:
                    os.remove(local_path)
                except OSError:
                    pass

            saved_assets[str(scene_number)] = {
                "url": durable_url,
                "kind": "video",
                "recovered_from_request_id": request_ids[scene_number],
            }
            metadata["scene_assets"] = saved_assets
            metadata["recovery_required"] = True
            metadata["safe_to_retry"] = False
            job.content_metadata = json.dumps(metadata)
            job.updated_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).replace(tzinfo=None)
            db.session.commit()
            recovered.append(scene_number)

        metadata.update({
            "progress": 30,
            "stage": "Original FAL scenes recovered — queued for voiceover and mastering",
            "scene_assets": saved_assets,
            "recovery_required": False,
            "safe_to_retry": True,
            "error": None,
        })
        job.content_metadata = json.dumps(metadata)
        job.status = "queued"
        job.updated_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).replace(tzinfo=None)
        db.session.commit()
        return jsonify({
            "success": True,
            "message": "All three original FAL scene videos were recovered and queued for voiceover and mastering. No new generation was submitted.",
            "recovered_scenes": recovered,
            "status": "queued",
        })
    except Exception:
        db.session.rollback()
        current_app.logger.exception("FAL scene recovery failed for Script Studio job 71")
        return jsonify({
            "success": False,
            "message": "Recovery stopped safely. No new video generation was submitted. Check server logs for the retrieval or storage error.",
            "recovered_scenes": recovered,
        }), 500
