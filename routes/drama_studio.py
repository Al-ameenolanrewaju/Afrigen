"""Director-only AI Drama Studio series and episode workspace."""
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from models import db, DramaSeries, DramaEpisode, DramaEpisodeCharacter, MovieShot
from routes.main import admin_required
from services.entitlements import can_access_movie_studio, is_admin
from utils.validation import validate_clean_text
from services.drama_studio import (
    create_series, create_episode, add_series_character,
    add_character_to_episode, assign_character_to_shot, monthly_usage_summary,
    generate_series_character_portrait, requeue_failed_episode,
)

drama_studio_bp = Blueprint("drama_studio", __name__, url_prefix="/drama-studio")

from services.drama_worker import admin_drama_cost_report


def _series_for_user(series_id):
    series = db.session.get(DramaSeries, series_id)
    if not series or (series.user_id != current_user.id and not is_admin(current_user)):
        abort(404)
    return series


@drama_studio_bp.route("/")
@login_required
def index():
    if not can_access_movie_studio(current_user):
        flash("AI Drama Studio is exclusive to the Director plan.", "warning")
        return redirect(url_for("main.upgrade"))
    series = DramaSeries.query.filter_by(user_id=current_user.id).order_by(DramaSeries.updated_at.desc()).all()
    usage = monthly_usage_summary(current_user.id)
    return render_template("main/drama_studio/index.html", series=series, usage=usage)


@drama_studio_bp.route("/series", methods=["POST"])
@login_required
def create_series_view():
    if not can_access_movie_studio(current_user):
        abort(403)
    checks = [
        validate_clean_text(request.form.get("title"), field_name="Title", required=True, max_length=255),
        validate_clean_text(request.form.get("genre", "Drama"), field_name="Genre", max_length=100),
        validate_clean_text(request.form.get("synopsis"), field_name="Synopsis", max_length=3000),
        validate_clean_text(request.form.get("visual_style", "cinematic"), field_name="Visual style", max_length=100),
    ]
    for valid, res in checks:
        if not valid:
            flash(res, "danger")
            return redirect(url_for("drama_studio.index"))
    ok, message, series = create_series(
        current_user,
        checks[0][1],
        genre=checks[1][1] or "Drama",
        synopsis=checks[2][1],
        visual_style=checks[3][1] or "cinematic",
        dialogue_language=request.form.get("dialogue_language", "nigerian_pidgin"),
        aspect_ratio=request.form.get("aspect_ratio", "9:16"),
        episode_duration_seconds=request.form.get("episode_duration_seconds", 60),
    )
    flash(message, "success" if ok else "danger")
    return redirect(url_for("drama_studio.series_workspace", series_id=series.id) if ok else url_for("drama_studio.index"))


@drama_studio_bp.route("/series/<int:series_id>")
@login_required
def series_workspace(series_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    series = _series_for_user(series_id)
    usage = monthly_usage_summary(current_user.id)
    return render_template("main/drama_studio/series.html", series=series, usage=usage)


@drama_studio_bp.route("/series/<int:series_id>/episodes", methods=["POST"])
@login_required
def create_episode_view(series_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    _series_for_user(series_id)
    ok_title, clean_title = validate_clean_text(request.form.get("title"), field_name="Episode title", max_length=255)
    ok_logline, clean_logline = validate_clean_text(request.form.get("logline"), field_name="Logline", max_length=2000)
    if not ok_title or not ok_logline:
        flash(clean_title if not ok_title else clean_logline, "danger")
        return redirect(url_for("drama_studio.series_workspace", series_id=series_id))
    ok, message, episode, job = create_episode(
        current_user, series_id,
        title=clean_title or None,
        logline=clean_logline or None,
    )
    if not ok:
        flash(message, "danger")
        return redirect(url_for("drama_studio.series_workspace", series_id=series_id))
    flash(message + " Open the episode workspace to continue screenplay and shot production.", "success")
    return redirect(url_for("movie_studio.project_workspace", project_id=episode.movie_project_id))


@drama_studio_bp.route("/series/<int:series_id>/characters", methods=["POST"])
@login_required
def add_character_view(series_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    _series_for_user(series_id)
    field_specs = [
        ("name", "Character name", True, 120),
        ("role", "Role", False, 100),
        ("description", "Description", False, 2000),
        ("personality", "Personality", False, 1000),
        ("physical_appearance", "Physical appearance", False, 2000),
        ("signature_clothing", "Signature clothing", False, 1000),
        ("notes", "Notes", False, 2000),
    ]
    cleaned = {}
    for key, label, req, max_len in field_specs:
        default_val = "Supporting" if key == "role" else None
        valid, val = validate_clean_text(request.form.get(key, default_val), field_name=label, required=req, max_length=max_len)
        if not valid:
            flash(val, "danger")
            return redirect(url_for("drama_studio.series_workspace", series_id=series_id))
        cleaned[key] = val
    ok, message, _character = add_series_character(
        current_user, series_id,
        name=cleaned["name"],
        role=cleaned["role"] or "Supporting",
        description=cleaned["description"],
        personality=cleaned["personality"],
        physical_appearance=cleaned["physical_appearance"],
        signature_clothing=cleaned["signature_clothing"],
        voice_id=request.form.get("voice_id"),
        notes=cleaned["notes"],
    )
    flash(message, "success" if ok else "danger")
    return redirect(url_for("drama_studio.series_workspace", series_id=series_id))




@drama_studio_bp.route("/series/<int:series_id>/characters/<int:character_id>/portrait", methods=["POST"])
@login_required
def generate_character_portrait_view(series_id, character_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    _series_for_user(series_id)
    ok, result = generate_series_character_portrait(current_user, series_id, character_id)
    message = "Canonical portrait generated and synced to episode cast copies." if ok else str(result)
    flash(message, "success" if ok else "danger")
    return redirect(url_for("drama_studio.series_workspace", series_id=series_id))


@drama_studio_bp.route("/episodes/<int:episode_id>/characters/<int:character_id>", methods=["POST"])
@login_required
def add_episode_character_view(episode_id, character_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    episode = db.session.get(DramaEpisode, episode_id)
    if not episode or (episode.user_id != current_user.id and not is_admin(current_user)):
        abort(404)
    ok, message, _link = add_character_to_episode(current_user, episode_id, character_id)
    flash(message, "success" if ok else "danger")
    return redirect(url_for("movie_studio.project_workspace", project_id=episode.movie_project_id))


@drama_studio_bp.route("/episodes/<int:episode_id>/shots/<int:shot_id>/characters/<int:episode_character_id>", methods=["POST"])
@login_required
def assign_shot_character_view(episode_id, shot_id, episode_character_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    ok, message = assign_character_to_shot(current_user, episode_id, shot_id, episode_character_id)
    return jsonify({"success": ok, "message": message}), (200 if ok else 400)


@drama_studio_bp.route("/episodes/<int:episode_id>/shots/<int:shot_id>/cast", methods=["POST"])
@login_required
def assign_shot_cast_form_view(episode_id, shot_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    episode = db.session.get(DramaEpisode, episode_id)
    if not episode or (episode.user_id != current_user.id and not is_admin(current_user)):
        abort(404)
    episode_character_id = request.form.get("episode_character_id", type=int)
    ok, message = assign_character_to_shot(
        current_user, episode_id, shot_id, episode_character_id
    )
    flash(message, "success" if ok else "danger")
    return redirect(url_for("movie_studio.project_workspace", project_id=episode.movie_project_id) + "#shots")


@drama_studio_bp.route("/episodes/<int:episode_id>/retry", methods=["POST"])
@login_required
def retry_episode_production_view(episode_id):
    if not can_access_movie_studio(current_user):
        abort(403)
    ok, message = requeue_failed_episode(current_user, episode_id)
    flash(message, "success" if ok else "warning")
    episode = db.session.get(DramaEpisode, episode_id)
    if not episode or (episode.user_id != current_user.id and not is_admin(current_user)):
        abort(404)
    return redirect(url_for("movie_studio.project_workspace", project_id=episode.movie_project_id))


@drama_studio_bp.route("/admin/usage", methods=["GET"])
@admin_required
def admin_drama_usage_view():
    if not is_admin(current_user):
        abort(403)
    return jsonify(admin_drama_cost_report())
