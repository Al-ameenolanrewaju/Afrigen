"""Routes for the Afrigen Hybrid Educational Video Editor."""
from __future__ import annotations

import json
import logging

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

from extensions import limiter
from models import EduProductionJob, EduProject, EduScene, UserContent, db
from services.edu_editor import (
    EduEditorError,
    RevisionConflictError,
    add_edu_scene,
    approve_project_for_production,
    attach_existing_or_stock_asset,
    build_scene_poster_svg,
    create_edu_project_from_script,
    delete_edu_scene,
    duplicate_edu_scene,
    generate_replacement_asset,
    list_reusable_user_media,
    regenerate_scene_voiceover,
    reorder_edu_scenes,
    restore_project_version,
    save_edu_project,
    serialize_edu_project,
    submit_approved_project_for_production,
    upload_scene_media,
)
from services.educational_media_research import (
    MediaResearchError,
    search_educational_media,
    search_educational_videos,
)
from services.entitlements import can_access_movie_studio, get_user_entitlements
from utils.validation import validate_clean_text

edu_editor_bp = Blueprint("edu_editor", __name__, url_prefix="/movie-studio/educational-editor")
logger = logging.getLogger(__name__)


def _customer_safe_generation_error(value):
    """Do not expose private provider billing/account diagnostics to customers."""
    message = str(value or "").strip()
    lowered = message.lower()
    private_provider_details = (
        "user is locked",
        "exhausted balance",
        "fal.ai/dashboard/billing",
        "top up your balance",
    )
    if any(term in lowered for term in private_provider_details):
        return "This video could not be completed. Please try again later."
    return message or None


def _require_project(project_id: int) -> EduProject:
    project = db.session.get(EduProject, project_id)
    if not project or project.user_id != current_user.id:
        abort(404)
    return project


def _require_scene(project: EduProject, scene_id: int) -> EduScene:
    scene = db.session.get(EduScene, scene_id)
    if not scene or scene.project_id != project.id:
        abort(404)
    return scene


@edu_editor_bp.route("/", methods=["GET"])
@login_required
def index():
    if not can_access_movie_studio(current_user):
        return render_template("main/movie_studio/locked.html", entitlements=get_user_entitlements(current_user))
    return redirect(url_for("movie_studio.script_studio"))


@edu_editor_bp.route("/from-script", methods=["POST"])
@login_required
def create_from_script():
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    payload = request.get_json(silent=True) or request.form or {}
    ok_script, clean_script = validate_clean_text(
        payload.get("script"), field_name="Script", required=True, max_length=50000
    )
    if not ok_script:
        return jsonify({"ok": False, "error": clean_script}), 400
    try:
        project = create_edu_project_from_script(
            user_id=current_user.id,
            raw_script=clean_script,
            prompt=str(payload.get("prompt") or "")[:4000],
            language_mode=str(payload.get("language_mode") or "en"),
            visual_mode=str(payload.get("visual_mode") or "hybrid"),
            voice_id=str(payload.get("voice_id") or "en-NG-AbeoNeural"),
            target_duration_minutes=int(payload.get("target_duration_minutes") or 3),
        )
        redirect_url = url_for("edu_editor.editor", project_id=project.id)
        if request.is_json or request.headers.get("Accept") == "application/json":
            return jsonify({"ok": True, "project_id": project.id, "redirect_url": redirect_url}), 201
        return redirect(redirect_url)
    except EduEditorError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>", methods=["GET"])
@login_required
def editor(project_id: int):
    if not can_access_movie_studio(current_user):
        return render_template("main/movie_studio/locked.html", entitlements=get_user_entitlements(current_user))
    project = _require_project(project_id)
    initial_state = serialize_edu_project(project)
    return render_template(
        "main/movie_studio/educational_editor.html",
        project=project,
        initial_state=initial_state,
        entitlements=get_user_entitlements(current_user),
    )


@edu_editor_bp.route("/<int:project_id>/state", methods=["GET"])
@login_required
@limiter.exempt
def get_state(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    return jsonify({"ok": True, **serialize_edu_project(project)})


@edu_editor_bp.route("/<int:project_id>/save", methods=["POST"])
@login_required
@limiter.exempt
def save_project(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    payload = request.get_json(silent=True) or {}
    save_type = "manual" if payload.get("save_type") == "manual" else "autosave"
    client_revision = payload.get("client_revision")
    try:
        state = save_edu_project(
            project,
            current_user.id,
            payload,
            save_type=save_type,
            client_revision=client_revision,
        )
        return jsonify({"ok": True, **state})
    except RevisionConflictError as conflict:
        return jsonify({
            "ok": False,
            "stale_revision": True,
            "error": "A newer saved version exists on the server.",
            "current_state": conflict.current_state,
        }), 409
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Failed saving EduProject %s", project_id)
        return jsonify({"ok": False, "error": "Could not save project changes."}), 500


@edu_editor_bp.route("/<int:project_id>/scenes", methods=["POST"])
@login_required
def add_scene(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    payload = request.get_json(silent=True) or {}
    try:
        state = add_edu_scene(project, current_user.id, payload)
        return jsonify({"ok": True, **state}), 201
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/scenes/reorder", methods=["POST"])
@login_required
def reorder_scenes(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    payload = request.get_json(silent=True) or {}
    scene_ids = payload.get("scene_ids") or []
    if not isinstance(scene_ids, list):
        return jsonify({"ok": False, "error": "scene_ids list is required."}), 400
    try:
        state = reorder_edu_scenes(project, current_user.id, scene_ids)
        return jsonify({"ok": True, **state})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>/duplicate", methods=["POST"])
@login_required
def duplicate_scene(project_id: int, scene_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    scene = _require_scene(project, scene_id)
    try:
        state = duplicate_edu_scene(project, scene, current_user.id)
        return jsonify({"ok": True, **state}), 201
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>", methods=["DELETE"])
@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>/delete", methods=["POST"])
@login_required
def remove_scene(project_id: int, scene_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    scene = _require_scene(project, scene_id)
    try:
        state = delete_edu_scene(project, scene, current_user.id)
        return jsonify({"ok": True, **state})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>/poster.svg", methods=["GET"])
@login_required
def scene_poster_svg(project_id: int, scene_id: int):
    if not can_access_movie_studio(current_user):
        abort(403)
    project = _require_project(project_id)
    scene = _require_scene(project, scene_id)
    svg = build_scene_poster_svg(project, scene)
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": "no-cache"})


@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>/voiceover", methods=["POST"])
@login_required
def regenerate_voiceover(project_id: int, scene_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    scene = _require_scene(project, scene_id)
    payload = request.get_json(silent=True) or {}
    try:
        res = regenerate_scene_voiceover(
            project,
            scene,
            current_user.id,
            lang=str(payload.get("lang") or "en"),
            voice_id=payload.get("voice_id"),
            sync_duration=bool(payload.get("sync_duration", True)),
            sync_subtitles=bool(payload.get("sync_subtitles", True)),
        )
        return jsonify({"ok": True, **res})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Voiceover regeneration failed for scene %s", scene_id)
        return jsonify({"ok": False, "error": "Voiceover synthesis failed. Please try again."}), 502


@edu_editor_bp.route("/<int:project_id>/media", methods=["GET"])
@login_required
def media_library(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    data = list_reusable_user_media(project, current_user.id)
    q = (request.args.get("q") or "").strip()
    media_type = request.args.get("type", "all")
    stock_results = []
    stock_error = None
    if q:
        ok_q, clean_q = validate_clean_text(q, field_name="Search query", required=True, max_length=240)
        if not ok_q:
            return jsonify({"ok": False, "error": clean_q}), 400
        try:
            if media_type == "video":
                stock_results = search_educational_videos(clean_q, limit=8).get("results") or []
            else:
                stock_results = search_educational_media(
                    clean_q, media_type=media_type if media_type in {"all", "image", "video"} else "all", limit=8
                )
        except MediaResearchError as exc:
            stock_error = str(exc)
        except Exception:
            logger.exception("Educational editor stock search failed")
            stock_error = "Online stock search is temporarily unavailable."

    return jsonify({
        "ok": True,
        **data,
        "stock_results": stock_results,
        "stock_error": stock_error,
    })


@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>/media/select", methods=["POST"])
@login_required
def select_media(project_id: int, scene_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    scene = _require_scene(project, scene_id)
    payload = request.get_json(silent=True) or {}
    try:
        state = attach_existing_or_stock_asset(project, scene, current_user.id, payload)
        return jsonify({"ok": True, **state})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>/media/upload", methods=["POST"])
@login_required
def upload_media(project_id: int, scene_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    scene = _require_scene(project, scene_id)
    file_storage = request.files.get("file")
    target = request.form.get("target", "main")
    try:
        res = upload_scene_media(project, scene, current_user.id, file_storage, target=target)
        return jsonify({"ok": True, **res})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Media upload failed for project %s scene %s", project_id, scene_id)
        return jsonify({"ok": False, "error": "Media upload failed. Please try again."}), 500


@edu_editor_bp.route("/<int:project_id>/media/music", methods=["POST"])
@login_required
def upload_music(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    file_storage = request.files.get("file")
    try:
        res = upload_scene_media(project, None, current_user.id, file_storage, target="music")
        return jsonify({"ok": True, **res})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/scenes/<int:scene_id>/media/generate", methods=["POST"])
@login_required
def generate_media(project_id: int, scene_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    scene = _require_scene(project, scene_id)
    payload = request.get_json(silent=True) or {}
    try:
        res = generate_replacement_asset(
            project,
            scene,
            current_user.id,
            kind=str(payload.get("kind") or "demo"),
            prompt=str(payload.get("prompt") or scene.visual_direction or scene.title),
            duration=str(payload.get("duration") or "5"),
            confirm_credit_cost=bool(payload.get("confirm_credit_cost", False)),
            idempotency_key=str(payload.get("idempotency_key") or ""),
            image_url=payload.get("image_url"),
        )
        return jsonify({"ok": True, **res})
    except EduEditorError as exc:
        db.session.rollback()
        status_code = 402 if "credits" in str(exc).lower() else 400
        return jsonify({"ok": False, "error": str(exc)}), status_code


@edu_editor_bp.route("/<int:project_id>/versions", methods=["GET"])
@login_required
def versions_list(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    state = serialize_edu_project(project)
    return jsonify({"ok": True, "versions": state["versions"], "current_version_number": project.current_version_number})


@edu_editor_bp.route("/<int:project_id>/versions/<int:version_id>/restore", methods=["POST"])
@login_required
def restore_version(project_id: int, version_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    try:
        state = restore_project_version(project, version_id, current_user.id)
        return jsonify({"ok": True, **state})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/approve", methods=["POST"])
@login_required
def approve_project(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    try:
        state = approve_project_for_production(project, current_user.id)
        return jsonify({"ok": True, **state})
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@edu_editor_bp.route("/<int:project_id>/produce", methods=["POST"])
@login_required
def produce_project(project_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    payload = request.get_json(silent=True) or {}
    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    if not idempotency_key:
        return jsonify({"ok": False, "error": "Missing idempotency_key for production submission."}), 400
    try:
        ok, info = submit_approved_project_for_production(
            current_app._get_current_object(),
            project,
            current_user.id,
            idempotency_key=idempotency_key,
            sync=bool(payload.get("sync", False) and current_app.config.get("TESTING")),
            approved_credit_cost=payload.get("approved_credit_cost"),
        )
        if not ok:
            status_code = int(info.pop("status_code", 400))
            return jsonify({"ok": False, **info}), status_code
        return jsonify({"ok": True, **info}), (200 if info.get("duplicate") else 202)
    except EduEditorError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 409 if "approved" in str(exc).lower() else 400


@edu_editor_bp.route("/<int:project_id>/jobs/<int:job_id>/status", methods=["GET"])
@login_required
@limiter.exempt
def job_status(project_id: int, job_id: int):
    if not can_access_movie_studio(current_user):
        return jsonify({"ok": False, "error": "Director tier required."}), 403
    project = _require_project(project_id)
    job = db.session.get(EduProductionJob, job_id)
    if not job or job.project_id != project.id or job.user_id != current_user.id:
        return jsonify({"ok": False, "error": "Production job not found."}), 404
    uc = db.session.get(UserContent, job.user_content_id) if job.user_content_id else None
    meta = {}
    if uc:
        try:
            meta = json.loads(uc.content_metadata or "{}")
        except (TypeError, ValueError):
            meta = {}
    outputs = {}
    try:
        outputs = json.loads(job.outputs_json or "{}") if job.outputs_json else (meta.get("outputs") or {})
    except (TypeError, ValueError):
        outputs = meta.get("outputs") or {}
    return jsonify({
        "ok": True,
        "edu_job_id": job.id,
        "user_content_id": job.user_content_id,
        "status": uc.status if uc else job.status,
        "progress": meta.get("progress", 100 if job.status == "ready" else 0),
        "stage": meta.get("stage", ""),
        "outputs": outputs,
        "actual_duration_seconds": meta.get("actual_duration_seconds") or {},
        "error": _customer_safe_generation_error(job.error_message or meta.get("error")),
    })
