"""Afrigen 2.0 Movie Studio Routes.

Full AI filmmaking workspace restricted strictly to Director Tier (Tier 3) and Admin.
"""
import json
import logging
import os
import tempfile
import shutil
import subprocess

import requests

from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, abort, current_app
from flask_login import login_required, current_user
from extensions import csrf, limiter
from models import (
    db, MovieProject, MovieCharacter, MovieScene, MovieShot,
    StoryboardFrame, MovieAudioTrack, MovieTimeline, MovieRenderJob, UserContent
)
from services.entitlements import can_access_movie_studio, get_user_entitlements
from services.credits import deduct_credits_atomic
from routes.main import admin_required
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

    return render_template('main/movie_studio/script_studio.html', jobs=jobs)


@movie_studio_bp.route('/script-studio/generate', methods=['POST'])
@login_required
@limiter.exempt
def script_studio_generate():
    """Accept one learner prompt and handle lesson planning + queueing server-side."""
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403

    payload = request.get_json(silent=True) or {}
    ok_prompt, prompt = validate_clean_text(
        payload.get("prompt"), field_name="Prompt", required=True, max_length=4000
    )
    if not ok_prompt:
        return jsonify({"ok": False, "error": prompt}), 400

    language_mode = payload.get("language_mode", "both")
    visual_mode = "footage_first"
    voice_id = payload.get("voice_id", "en-NG-AbeoNeural")
    try:
        target_duration_minutes = int(payload.get("target_duration_minutes", 3))
    except (TypeError, ValueError):
        target_duration_minutes = 3
    if target_duration_minutes not in {1, 2, 3, 5, 10}:
        return jsonify({"ok": False, "error": "Choose a video duration of 1, 2, 3, 5 or 10 minutes."}), 400
    if language_mode not in {"both", "en", "pcm"}:
        language_mode = "both"
    if voice_id not in {"en-NG-AbeoNeural", "en-NG-EzinneNeural"}:
        voice_id = "en-NG-AbeoNeural"

    try:
        from services.educational_prompt import generate_educational_script, EducationalPromptError
        from services.instructional_video import start_instructional_production_job

        lesson = generate_educational_script(
            prompt, language_mode=language_mode,
            target_duration_minutes=target_duration_minutes,
        )
        # Educational Studio pricing: 10 credits for minute one, then 5 per
        # additional selected minute. Charge once when the job is accepted.
        credit_cost = 10 + ((target_duration_minutes - 1) * 5)
        charged, charge_error = deduct_credits_atomic(
            current_user.id, credit_cost,
            reason=f"Educational Studio video ({target_duration_minutes} min)",
        )
        if not charged:
            db.session.rollback()
            return jsonify({
                "ok": False,
                "error": f"This video needs {credit_cost} credits. Please top up your balance and try again.",
                "credit_cost": credit_cost,
            }), 402
        db.session.commit()
        ok, info = start_instructional_production_job(
            app_obj=current_app._get_current_object(),
            user_id=current_user.id,
            raw_script=lesson["script"],
            language_mode=language_mode,
            visual_mode=visual_mode,
            voice_id=voice_id,
            target_duration_minutes=target_duration_minutes,
            credit_cost=credit_cost,
            sync=False,
        )
        if not ok:
            from models import User, CreditLedger
            payer = db.session.get(User, current_user.id)
            if payer:
                payer.credits = (payer.credits or 0) + credit_cost
                db.session.add(CreditLedger(user_id=payer.id, delta=credit_cost, reason="Educational Studio queue-start refund"))
                db.session.commit()
            return jsonify({"ok": False, "error": info.get("error", "Could not queue this lesson. Your credits were refunded.")}), 400
        return jsonify({
            "ok": True,
            "job_id": info.get("job_id"),
            "credit_cost": credit_cost,
            "status": "queued",
            "message": "Your lesson is being prepared and rendered.",
        }), 202
    except EducationalPromptError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except requests.RequestException:
        logger.exception("Educational prompt planning request failed")
        return jsonify({"ok": False, "error": "The lesson planner is temporarily unavailable. Please try again."}), 503
    except Exception:
        logger.exception("Could not start prompt-only Educational Studio production")
        return jsonify({"ok": False, "error": "We couldn't start this video. Please try again."}), 500


@movie_studio_bp.route('/script-studio/parse', methods=['POST'])
@login_required
@limiter.exempt
def script_studio_parse():
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    from services.instructional_video import parse_production_script

    payload = request.get_json(silent=True) or {}
    raw_script = payload.get("script") or request.form.get("script") or ""
    ok_script, clean_script = validate_clean_text(raw_script, field_name="Script", required=True, max_length=50000)
    if not ok_script:
        return jsonify({"ok": False, "error": clean_script}), 400
    parsed = parse_production_script(clean_script)
    return jsonify({"ok": True, "parsed": parsed})


@movie_studio_bp.route('/script-studio/render', methods=['POST'])
@login_required
@limiter.exempt
def script_studio_render():
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    from services.instructional_video import start_instructional_production_job

    ok_script, raw_script = validate_clean_text(request.form.get("script"), field_name="Script", required=True, max_length=50000)
    language_mode = request.form.get("language_mode", "both")
    visual_mode = "footage_first"
    voice_id = request.form.get("voice_id", "en-NG-AbeoNeural")
    if language_mode not in {"both", "en", "pidgin", "english", "nigerian_pidgin"}:
        language_mode = "both"
    if visual_mode not in {"footage_first", "storyboard"}:
        visual_mode = "footage_first"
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
        sync=bool(current_app.config.get("TESTING")),
    )
    if request.headers.get("Accept") == "application/json":
        return jsonify({"ok": ok, **info}), (200 if ok else 400)

    if ok:
        flash("1080p Broadcast production queued! Your EN / Pidgin masters are rendering below.", "success")
    else:
        flash(info.get("error", "Could not start script render."), "danger")
    return redirect(url_for("movie_studio.script_studio"))


@movie_studio_bp.route('/script-studio/jobs/<int:job_id>', methods=['GET'])
@login_required
@limiter.exempt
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


@movie_studio_bp.route('/script-studio/jobs/<int:job_id>/delete', methods=['POST'])
@login_required
def script_studio_delete_job(job_id):
    """Remove an owned completed or failed Educational Studio job from history."""
    row = db.session.get(UserContent, job_id)
    if not row or row.user_id != current_user.id or row.source != "script_studio":
        return jsonify({"ok": False, "error": "Video not found."}), 404
    if row.status not in {"ready", "failed"}:
        return jsonify({"ok": False, "error": "Only completed or failed videos can be deleted."}), 409
    try:
        db.session.delete(row)
        db.session.commit()
        return jsonify({"ok": True})
    except Exception:
        db.session.rollback()
        logger.exception("Could not delete Educational Studio job %s", job_id)
        return jsonify({"ok": False, "error": "Could not delete this video. Please try again."}), 500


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


@movie_studio_bp.route('/script-studio/footage-diagnostics', methods=['GET', 'POST'])
@login_required
@admin_required
def script_studio_footage_diagnostics():
    """Admin-only, bounded, credit-free verification of moving footage."""
    if request.method == 'GET':
        return render_template('main/movie_studio/footage_diagnostics.html')

    query = (request.form.get('query') or '').strip()
    if not query or len(query) > 180:
        return jsonify({"ok": False, "error": "Enter a search phrase between 1 and 180 characters."}), 400

    from services.educational_media_research import (
        MediaResearchError, search_wikimedia, search_pixabay,
        download_educational_asset, is_relevant_media_result,
    )

    report = {
        "query": query, "checks": [], "video_results": 0,
        "licensed_results": 0, "download": None, "ffprobe": None,
        "ffmpeg": None, "credits_used": 0,
    }
    temp_dir = tempfile.mkdtemp(prefix="afrigen-footage-diagnostic-")
    try:
        # Keep this diagnostic deliberately narrow: one provider, short network
        # deadlines and a small result set. The production aggregator is untouched.
        try:
            results = search_wikimedia(query, limit=2, media_type="video", timeout=(2, 4))
        except Exception as exc:
            results = []
            report["checks"].append({
                "name": "Video-only search", "ok": False,
                "detail": f"Video search unavailable: {str(exc)[:160]}",
            })
        videos = [item for item in results if item.get("media_type") == "video"]
        relevant_videos = [item for item in videos if is_relevant_media_result(query, item)]
        pixabay_error = None
        if not relevant_videos:
            try:
                fallback = search_pixabay(query, media_type="video", limit=3, timeout=(2, 4))
                relevant_videos.extend(
                    item for item in fallback
                    if item.get("media_type") == "video" and is_relevant_media_result(query, item)
                )
            except Exception as exc:
                pixabay_error = str(exc)[:140]
        report["video_results"] = len(videos)
        report["relevant_video_results"] = len(relevant_videos)
        report["licensed_results"] = sum(
            bool(item.get("license") and item.get("source_page")) for item in videos
        )
        if not any(item.get("name") == "Video-only search" for item in report["checks"]):
            report["checks"].append({
                "name": "Video-only search", "ok": bool(videos),
                "detail": f"{len(videos)} video result(s) returned from Wikimedia Commons.",
            })
        report["checks"].append({
            "name": "Subject relevance",
            "ok": bool(relevant_videos),
            "detail": (
                f"{len(relevant_videos)} result(s) match the requested subject."
                if relevant_videos else
                ("No relevant video title found. " + (f"Fallback search: {pixabay_error}" if pixabay_error else "Unrelated results were rejected."))
            ),
        })
        report["checks"].append({
            "name": "Attribution metadata",
            "ok": bool(videos) and report["licensed_results"] > 0,
            "detail": f"{report['licensed_results']} result(s) include licence and source-page metadata.",
        })

        downloaded_path = os.path.join(temp_dir, "sample_video")
        downloaded = None
        download_error = "No licensed video candidates were found."
        for candidate in relevant_videos[:2]:
            if not candidate.get("license") or not candidate.get("source_page"):
                continue
            try:
                downloaded = download_educational_asset(
                    candidate, downloaded_path, timeout=(2, 5), max_bytes=10 * 1024 * 1024,
                )
                if not str(downloaded.get("content_type") or "").startswith("video/"):
                    raise MediaResearchError("The downloaded sample was not a video.")
                report["download"] = {
                    "ok": True, "title": candidate.get("title"),
                    "bytes": downloaded.get("bytes"),
                    "content_type": downloaded.get("content_type"),
                    "license": downloaded.get("license"),
                    "source_page": downloaded.get("source_page"),
                }
                break
            except Exception as exc:
                download_error = str(exc)[:180]
                downloaded = None
                if os.path.exists(downloaded_path):
                    os.remove(downloaded_path)

        report["checks"].append({
            "name": "Bounded sample download and file-type validation",
            "ok": bool(downloaded),
            "detail": f"Downloaded {downloaded.get('bytes')} bytes." if downloaded else download_error,
        })

        ffprobe = shutil.which("ffprobe")
        ffmpeg = shutil.which("ffmpeg")
        if downloaded and ffprobe:
            try:
                probe = subprocess.run(
                    [ffprobe, "-v", "error", "-show_entries", "format=duration,format_name",
                     "-of", "json", downloaded_path],
                    capture_output=True, text=True, timeout=3, check=True,
                )
                fmt = (json.loads(probe.stdout or "{}").get("format") or {})
                duration = float(fmt.get("duration") or 0)
                report["ffprobe"] = {
                    "ok": duration > 0, "duration_seconds": round(duration, 2),
                    "format": fmt.get("format_name", ""),
                }
            except Exception as exc:
                report["ffprobe"] = {"ok": False, "error": str(exc)[:160]}
        report["checks"].append({
            "name": "FFprobe video validation",
            "ok": bool((report.get("ffprobe") or {}).get("ok")),
            "detail": (
                f"Readable video; {report['ffprobe']['duration_seconds']} seconds."
                if (report.get("ffprobe") or {}).get("ok")
                else "FFprobe unavailable or the sample could not be inspected within 3 seconds."
            ),
        })

        if downloaded and ffmpeg and (report.get("ffprobe") or {}).get("ok"):
            normalized_path = os.path.join(temp_dir, "normalized.mp4")
            try:
                converted = subprocess.run(
                    [ffmpeg, "-y", "-v", "error", "-threads", "1", "-i", downloaded_path,
                     "-t", "3", "-vf",
                     "scale=640:360:force_original_aspect_ratio=decrease,"
                     "pad=640:360:(ow-iw)/2:(oh-ih)/2",
                     "-an", "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast",
                     "-pix_fmt", "yuv420p", "-movflags", "+faststart", normalized_path],
                    capture_output=True, text=True, timeout=8,
                )
                normalized_bytes = os.path.getsize(normalized_path) if os.path.exists(normalized_path) else 0
                report["ffmpeg"] = {
                    "ok": converted.returncode == 0 and normalized_bytes > 0,
                    "output_bytes": normalized_bytes,
                    "error": (converted.stderr or "")[-300:] if converted.returncode else "",
                }
            except Exception as exc:
                report["ffmpeg"] = {"ok": False, "error": str(exc)[:160]}
        report["checks"].append({
            "name": "FFmpeg normalization",
            "ok": bool((report.get("ffmpeg") or {}).get("ok")),
            "detail": (
                f"3-second sample normalized ({report['ffmpeg']['output_bytes']} bytes)."
                if (report.get("ffmpeg") or {}).get("ok")
                else "FFmpeg unavailable or the short normalization test failed."
            ),
        })
        report["passed"] = bool(report["checks"]) and all(item["ok"] for item in report["checks"])
        return jsonify(report)
    except Exception:
        logger.exception("Educational Studio footage diagnostics failed")
        return jsonify({
            "ok": False, "error": "Diagnostics failed safely. Check application logs.",
            "checks": report["checks"], "credits_used": 0,
        }), 200
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@movie_studio_bp.route('/script-studio/media-search', methods=['GET'])
@login_required
def script_studio_media_search():
    """Find openly licensed reference media for a single instructional scene."""
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403

    from services.educational_media_research import (
        MediaResearchError, search_educational_media,
    )
    ok_query, query = validate_clean_text(
        request.args.get("q", ""), field_name="Search phrase",
        required=True, max_length=240,
    )
    if not ok_query:
        return jsonify({"ok": False, "error": query}), 400
    media_type = request.args.get("type", "all")
    if media_type not in {"all", "image", "video"}:
        media_type = "all"
    try:
        results = search_educational_media(query, media_type=media_type, limit=6)
        # Return only fields needed by the scene inspector. No remote asset is
        # downloaded or trusted until the user explicitly chooses it.
        return jsonify({
            "ok": True,
            "query": query,
            "results": [{
                "source": item["source"],
                "title": item["title"],
                "media_type": item["media_type"],
                "preview_url": item.get("preview_url"),
                "download_url": item["download_url"],
                "creator": item.get("creator", ""),
                "license": item.get("license", ""),
                "license_url": item.get("license_url", ""),
                "source_page": item.get("source_page", ""),
                "relevance": item.get("relevance", 0),
            } for item in results],
        })
    except MediaResearchError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        logger.exception("Educational media search failed")
        return jsonify({
            "ok": False,
            "error": "Media search is temporarily unavailable. Please try again.",
        }), 502
