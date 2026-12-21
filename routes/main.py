import json
from flask import (
    Blueprint, render_template, request, flash, redirect, url_for,
    jsonify, abort, session, current_app
)
from flask_login import login_required, current_user
from extensions import csrf, limiter
from models import db, Generation, User, SavedPrompt, Referral, Payment, CreditLedger, TelegramUser, Notification
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from services.claude import (
    refine_prompt,
    refine_image_prompt,
    extract_on_screen_text,
    is_clarification_response,
)
from services.video import (
    generate_video,
    generate_video_async,
    generate_video_from_image_async,
    merge_audio_into_video,
    add_text_overlay,
    text_to_video_cost,
    estimate_fal_video_cost,
    estimate_fal_image_to_video_cost,
    _build_t2v_request,
    generate_image as generate_ai_image   # aliased to avoid conflict with route name
)
from services.credits import (
    video_gate, image_gate, charge_video, charge_image,
    image_to_video_gate, refund_video,
    IMAGE_COST, is_paid_plan
)
from services.audio import generate_voiceover, generate_video_script
import os
import requests
import secrets
import threading
import time
import hashlib
import hmac
import ipaddress
import socket
import uuid
import re
import tempfile
from datetime import date, datetime, timezone
from functools import wraps
import logging

logger = logging.getLogger(__name__)
from werkzeug.utils import secure_filename
from zoneinfo import ZoneInfo
from utils.logging_redaction import redact_sensitive_data
from utils.validation import (
    ALLOWED_IMAGE_EXTENSIONS,
    contains_script_payload,
    validate_clean_text,
    validate_email_input,
    validate_image_upload,
    validate_relative_or_https_url,
    validate_safe_html,
)

ADMIN_TIMEZONE = ZoneInfo(os.environ.get("APP_TIMEZONE", "Africa/Lagos"))

def _admin_resend_datetime(value):
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _admin_provider_error(value):
    if not value:
        return "None"
    message = str(value).lower()
    if "quota" in message or "rate limit" in message or "429" in message:
        return "Quota exceeded"
    if "401" in message or "403" in message or "unauthorized" in message:
        return "Provider authentication failed"
    return "Provider request failed"



def _fal_webhook_token(client_request_id):
    secret = (current_app.config.get('SECRET_KEY') or '').encode('utf-8')
    if not secret:
        raise RuntimeError('SECRET_KEY must be configured for Fal webhook signing.')
    return hmac.new(secret, client_request_id.encode('utf-8'), hashlib.sha256).hexdigest()


def _is_safe_media_url(value):
    from urllib.parse import urlparse

    parsed = urlparse(value or '')
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        return False
    hostname = parsed.hostname.rstrip('.').lower()
    if hostname in {'localhost', 'metadata.google.internal'}:
        return False
    try:
        address = ipaddress.ip_address(hostname)
        return not (address.is_private or address.is_loopback or address.is_link_local or address.is_reserved)
    except ValueError:
        pass
    try:
        addresses = {
            info[4][0]
            for info in socket.getaddrinfo(hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        }
        return all(
            not (ipaddress.ip_address(address).is_private
                 or ipaddress.ip_address(address).is_loopback
                 or ipaddress.ip_address(address).is_link_local
                 or ipaddress.ip_address(address).is_reserved)
            for address in addresses
        )
    except (OSError, ValueError):
        return False


def generate_referral_code():
    return secrets.token_urlsafe(8)


main = Blueprint("main", __name__)

_PUBLIC_STATS_CACHE = None
_PUBLIC_STATS_CACHE_AT = 0.0
_PUBLIC_STATS_CACHE_LOCK = threading.Lock()
_PUBLIC_STATS_CACHE_TTL = 60

PRO_MONTHLY_KOBO = 1_000_000   # ₦10,000
PRO_ANNUAL_KOBO = 11_000_000   # ₦110,000

CREATOR_MONTHLY_KOBO = 1_000_000   # ₦10,000
CREATOR_ANNUAL_KOBO = 10_000_000   # ₦100,000
STUDIO_MONTHLY_KOBO = 1_500_000    # ₦15,000
STUDIO_ANNUAL_KOBO = 15_000_000    # ₦150,000
DIRECTOR_MONTHLY_KOBO = 2_500_000  # ₦25,000
DIRECTOR_ANNUAL_KOBO = 25_000_000  # ₦250,000

def image_to_video_cost(duration="5"):
    """Credits for animating an image into video. Scales with
    duration since the underlying Kling models bill per-second."""
    duration = str(duration or "5")
    if duration not in {"5", "10"}:
        duration = "5"
    from services.pricing import get_pricing
    base_cost = get_pricing("image_to_video_cost")
    return int(base_cost if duration == "5" else base_cost * 1.87)

# ---------- Admin authorization ----------
def _normalize_admin_list(raw_value):
    if not raw_value:
        return set()
    return {
        value.strip().lower()
        for value in str(raw_value).split(',')
        if value and value.strip()
    }


ADMIN_EMAILS = _normalize_admin_list(
    os.environ.get(
        "ADMIN_EMAILS",
        "oadedamola07@gmail.com,adedamola07@gmail.com",
    )
)
ADMIN_USERNAMES = _normalize_admin_list(os.environ.get("ADMIN_USERNAMES", ""))
ADMIN_IDS = {
    int(value.strip())
    for value in str(os.environ.get("ADMIN_IDS", "")).split(',')
    if value and value.strip()
}


def is_admin_user(user):
    if user is None or not getattr(user, "is_authenticated", False):
        return False

    email = (getattr(user, "email", "") or "").strip().lower()
    username = (getattr(user, "username", "") or "").strip().lower()
    user_id = getattr(user, "id", None)

    return (
        email in ADMIN_EMAILS
        or username in ADMIN_USERNAMES
        or (user_id is not None and user_id in ADMIN_IDS)
    )


def admin_required(func):
    @wraps(func)
    @login_required
    def decorated_view(*args, **kwargs):
        if not is_admin_user(current_user):
            if request.is_json or request.path.startswith('/api/') or request.accept_mimetypes.best == 'application/json':
                return jsonify({'ok': False, 'error': 'Admin access required.'}), 403
            flash('Access denied!', 'danger')
            return redirect(url_for('main.dashboard'))
        return func(*args, **kwargs)
    return decorated_view


# ---------- File validation for image uploads ----------
ALLOWED_EXTENSIONS = ALLOWED_IMAGE_EXTENSIONS


def allowed_file(filename):
    if not filename:
        return False
    if not isinstance(filename, str):
        return False
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _safe_upload_filename(filename, prefix="upload"):
    if not filename:
        filename = f"{prefix}.png"
    safe_name = secure_filename(filename)
    if not safe_name or safe_name == ".":
        safe_name = f"{prefix}.png"
    name, ext = os.path.splitext(safe_name)
    if not ext:
        ext = ".png"
    return f"{prefix}_{uuid.uuid4().hex}{ext.lower()}"


def _usable_refinement(original_prompt, refined_prompt):
    """Keep the user's complete prompt when an AI refiner returns a fragment."""
    original_prompt = (original_prompt or '').strip()
    refined_prompt = (refined_prompt or '').strip()
    if is_clarification_response(refined_prompt):
        return original_prompt
    original_words = {
        word.lower() for word in re.findall(r"[a-zA-Z0-9]+", original_prompt)
        if len(word) > 3
    }
    refined_words = {
        word.lower() for word in re.findall(r"[a-zA-Z0-9]+", refined_prompt)
    }
    if len(refined_prompt) < 20 or (original_words and not original_words & refined_words):
        return original_prompt
    return refined_prompt


# ---------- Routes ----------

@main.route("/")
def index():
    global _PUBLIC_STATS_CACHE, _PUBLIC_STATS_CACHE_AT
    now = time.monotonic()
    if (_PUBLIC_STATS_CACHE is None
            or now - _PUBLIC_STATS_CACHE_AT >= _PUBLIC_STATS_CACHE_TTL):
        with _PUBLIC_STATS_CACHE_LOCK:
            now = time.monotonic()
            if (_PUBLIC_STATS_CACHE is None
                    or now - _PUBLIC_STATS_CACHE_AT >= _PUBLIC_STATS_CACHE_TTL):
                _PUBLIC_STATS_CACHE = (
                    User.query.count(),
                    Generation.query.filter_by(status='completed').count(),
                )
                _PUBLIC_STATS_CACHE_AT = now

    total_users, total_generations = _PUBLIC_STATS_CACHE
    from services.pricing import get_subscription_pricing
    prices = get_subscription_pricing()
    subscription_prices = {key: value // 100 for key, value in prices.items()}
    return render_template("main/index.html",
        total_users=total_users,
        total_generations=total_generations,
        subscription_prices=subscription_prices,
    )


@main.route("/dashboard")
@login_required
def dashboard():
    total_generations = Generation.query.filter_by(user_id=current_user.id).count()
    completed_generations = Generation.query.filter_by(
        user_id=current_user.id, status='completed'
    ).count()

    recent_generations = Generation.query.filter_by(
        user_id=current_user.id
    ).order_by(Generation.created_at.desc()).limit(4).all()

    recent_movie_projects = []
    try:
        from models import MovieProject
        recent_movie_projects = MovieProject.query.filter_by(
            user_id=current_user.id
        ).order_by(MovieProject.updated_at.desc()).limit(3).all()
    except Exception:
        db.session.rollback()

    from services.entitlements import can_access_movie_studio
    is_director = can_access_movie_studio(current_user)

    try:
        telegram_linked = TelegramUser.query.filter_by(user_id=current_user.id).first() is not None
    except Exception:
        db.session.rollback()
        telegram_linked = False
    telegram_bot_username = os.environ.get('TELEGRAM_BOT_USERNAME', 'AfrigenBot').lstrip('@')

    return render_template(
        "main/dashboard.html",
        total_generations=total_generations,
        completed_generations=completed_generations,
        recent_generations=recent_generations,
        recent_movie_projects=recent_movie_projects,
        is_director=is_director,
        telegram_linked=telegram_linked,
        telegram_bot_username=telegram_bot_username,
    )


@main.route('/connected-accounts/<provider>/status')
@login_required
def connected_account_status(provider):
    from models import ConnectedAccount
    account = ConnectedAccount.query.filter_by(
        user_id=current_user.id, provider=provider, status="connected"
    ).first()
    return jsonify({
        "ok": True,
        "connected": account is not None,
        "account_name": account.account_name if account else None,
    })


@main.route('/generate', methods=['POST'])
@login_required
def generate():
    request_id = uuid.uuid4().hex
    ok_prompt, prompt = validate_clean_text(
        request.form.get('prompt'),
        field_name='Prompt',
        required=True,
        max_length=4000,
    )
    style = (request.form.get('style', 'cinematic') or 'cinematic').strip().lower()
    if style not in {'cinematic', 'realistic', 'anime', 'african', 'social', 'movie'}:
        style = 'cinematic'
    action = request.form.get('action', 'generate')
    aspect_ratio = request.form.get('aspect_ratio', '16:9')
    if aspect_ratio not in {'16:9', '9:16', '1:1'}:
        aspect_ratio = '16:9'
    duration = request.form.get('duration', '5')

    if duration not in ('5', '10', '15', '20'):
        duration = '5'

    extended = (duration in ('10', '15', '20'))

    if not ok_prompt:
        if request.is_json or request.headers.get('Accept') == 'application/json':
            return jsonify({"success": False, "error": prompt}), 400
        flash(prompt if 'script' in prompt.lower() or 'characters' in prompt.lower() else 'Please enter a video idea!', 'danger')
        return redirect(url_for('main.dashboard'))

    effective_style = 'cinematic' if not is_paid_plan(current_user.plan) else style
    model_name, _ = _build_t2v_request(prompt, effective_style, aspect_ratio, extended, duration=duration)

    try:
        refined = _usable_refinement(prompt, refine_prompt(
            prompt,
            effective_style,
            model_name=model_name,
            duration=duration,
            user=current_user,
        ))
    except Exception as e:
        print("REFINE ERROR; sending original prompt to Fal:", str(e))
        refined = prompt

    if action == 'refine_only':
        return jsonify({"success": True, "type": "refine_only", "refined": refined, "original": prompt})

    try:
        # Lock user row to make credit check and deduction perfectly atomic.
        # This blocks concurrent /generate requests for this user, preventing
        # them from bypassing limits by firing parallel API calls.
        locked_user = db.session.get(User, current_user.id, with_for_update=True)

        ok, error, video_cost = video_gate(
            locked_user, effective_style, extended=extended, duration=duration
        )
        if not ok:
            db.session.rollback()
            return jsonify({"success": False, "error": error})

        style = effective_style

        webhook_url = url_for(
            'main.fal_webhook',
            _external=True,
            client_request_id=request_id,
            token=_fal_webhook_token(request_id),
        )
        # Use the gate's charge amount: 0 for an admin-granted free video,
        # otherwise the normal paid-plan credit cost. This value is also stored
        # on the generation so a failed free generation restores the allowance.
        print(f"GENERATION request_id={request_id} status=refined original_prompt={prompt!r} refined_prompt={refined!r}")
        result = generate_video_async(
            prompt=refined, style=style, aspect_ratio=aspect_ratio, webhook_url=webhook_url,
            extended=extended, duration=duration, request_id=request_id,
            original_prompt=prompt,
            allow_fal=(is_paid_plan(locked_user.plan) or (locked_user.free_video_allowance or 0) > 0),
        )

        if not result["success"]:
            raise Exception(result["error"])

        print(f"GENERATION request_id={request_id} status=submitted fal_request_id={result['request_id']}")

        # Always generate narration for standard videos, independent of plan or form data.
        wants_voiceover = True
        generation = Generation(
            user_id=current_user.id,
            original_prompt=prompt,
            refined_prompt=refined,
            video_url=None,
            wants_voiceover=wants_voiceover,
            status="processing",
            credit_cost=video_cost,
            fal_request_id=result["request_id"],
            fal_cost_usd=estimate_fal_video_cost(model_name, duration)
        )
        db.session.add(generation)

        charge_video(locked_user, video_cost)

        db.session.commit()

        return jsonify({
            "success": True,
            "type": "processing",
            "message": "Your video is being generated! You'll receive an email when it's ready.",
            "generation_id": generation.id
        })

    except Exception as e:
        db.session.rollback()
        error_detail = str(e) or "Unknown video generation error"
        print("VIDEO GENERATION ERROR:", error_detail)
        # Provider submission failed before a generation was accepted.
        # Record zero cost and no provider request so admin tools never imply
        # that credits were charged or offer a refund for this failed attempt.
        generation = Generation(
            user_id=current_user.id,
            original_prompt=prompt,
            refined_prompt=refined,
            video_url=None,
            status="failed",
            credit_cost=0,
            fal_request_id=None,
            refund_applied=False,
        )
        db.session.add(generation)
        db.session.commit()
        flash("Video generation failed. Please try again later.", "danger")
        return jsonify({"success": False, "error": "Video generation failed. Please try again later."})

@main.route('/connected-accounts')
@login_required
def connected_accounts():
    from models import ConnectedAccount
    import json
    from utils.encryption import decrypt_token
    accounts = ConnectedAccount.query.filter_by(user_id=current_user.id).all()
    for acc in accounts:
        acc_meta = {}
        if acc.metadata_json:
            try:
                try:
                    decrypted = decrypt_token(acc.metadata_json)
                    acc_meta = json.loads(decrypted)
                except Exception:
                    acc_meta = json.loads(acc.metadata_json)
            except Exception:
                pass
        acc.parsed_meta = acc_meta
        pic = acc_meta.get("picture_url")
        if not pic and isinstance(acc_meta.get("picture"), dict):
            pic = acc_meta.get("picture", {}).get("data", {}).get("url")
        elif not pic and isinstance(acc_meta.get("picture"), str):
            pic = acc_meta.get("picture")
        acc.avatar_url = pic
        acc.account_type = "Facebook Page" if acc.provider == "facebook" else ("LinkedIn Identity" if acc.provider == "linkedin" else acc.provider.capitalize())

    connected_map = {acc.provider: acc for acc in accounts if acc.status == 'connected'}
    
    # Official providers
    supported_providers = [
        {"id": "facebook", "name": "Facebook Page", "icon": "bi-facebook"},
        {"id": "linkedin", "name": "LinkedIn", "icon": "bi-linkedin"},
        {"id": "telegram", "name": "Telegram", "icon": "bi-telegram"},
        {"id": "tiktok", "name": "TikTok", "icon": "bi-tiktok"},
        {"id": "pinterest", "name": "Pinterest", "icon": "bi-pinterest", "available": False},
        {"id": "youtube", "name": "YouTube", "icon": "bi-youtube"},
        {"id": "medium", "name": "Medium", "icon": "bi-medium"},
        {"id": "devto", "name": "Dev.to", "icon": "bi-code-square"},
    ]
    discontinued_accounts = []
    coming_soon = []
    
    return render_template("main/connected_accounts.html", 
                           supported_providers=supported_providers, 
                           coming_soon=coming_soon, 
                           connected_map=connected_map,
                           discontinued_accounts=discontinued_accounts)

@main.route('/connected-accounts/<provider>/connect', methods=['GET', 'POST'])
@login_required
def connect_provider(provider):
    from services.connected_accounts.provider_registry import get_adapter
    
    try:
        adapter = get_adapter(provider)
        auth_methods = adapter.get_auth_methods()
        
        # Any non-OAuth provider can be handled through a form-based credential collection flow.
        if auth_methods and "oauth" not in auth_methods:
            return jsonify({"ok": True, "type": "form", "methods": auth_methods})
            
        # OAuth Flow
        if "oauth" in auth_methods:
            result = adapter.connect(current_user.id)
            if result.get("ok") and result.get("type") == "redirect":
                return jsonify({
                    "ok": True,
                    "type": "redirect",
                    "url": result.get("url"),
                    "bot_username": result.get("bot_username"),
                    "start_url": result.get("start_url"),
                })
            else:
                return jsonify({"ok": False, "error": result.get("error")})
    except Exception as e:
        logger.exception("Error initiating provider connection for %s", provider)
        return jsonify({"ok": False, "error": "Could not initiate connection."})
        
    return jsonify({"ok": False, "error": "Unknown authentication method"})

@main.route('/connected-accounts/<provider>/callback', methods=['GET'])
@login_required
def provider_callback(provider):
    from services.connected_accounts.provider_registry import get_adapter
    from models import ConnectedAccount
    from utils.encryption import encrypt_token
    from datetime import datetime, timezone
    
    try:
        adapter = get_adapter(provider)
        result = adapter.handle_callback(request.args, current_user.id)
        
        if result.get("ok"):
            account = ConnectedAccount.query.filter_by(user_id=current_user.id, provider=provider).first()
            if not account:
                account = ConnectedAccount(user_id=current_user.id, provider=provider)
                db.session.add(account)
                
            account.status = "connected"
            account.account_name = result.get("account_name", f"{provider.capitalize()} User")
            if result.get("account_identifier"):
                account.account_identifier = str(result.get("account_identifier"))
            if result.get("identifier"):
                account.account_identifier = str(result.get("identifier"))
            
            # Store tokens encrypted
            if result.get("access_token"):
                account.encrypted_access_token = encrypt_token(result.get("access_token"))
            if result.get("refresh_token"):
                account.encrypted_refresh_token = encrypt_token(result.get("refresh_token"))

            if result.get("token_expiry"):
                account.token_expiry = result.get("token_expiry")
            elif result.get("expires_in"):
                from datetime import timedelta
                account.token_expiry = datetime.now(timezone.utc) + timedelta(seconds=int(result["expires_in"]))
                
            if result.get("metadata"):
                import json
                account.metadata_json = encrypt_token(json.dumps(result.get("metadata")))

            account.connected_at = datetime.now(timezone.utc)
            db.session.commit()
            
            # Run test connection
            test_res = adapter.test_connection(current_user.id)
            if not test_res.get("ok"):
                flash(f"Connected, but verification reported: {test_res.get('error')}", "warning")
            else:
                flash(f"Successfully connected {account.account_name} ({provider.capitalize()})!", "success")
        else:
            flash(f"Failed to connect {provider.capitalize()}: {result.get('error')}", "danger")
    except Exception as e:
        logger.exception("Error handling callback for %s", provider)
        flash(f"Error handling callback for {provider.capitalize()}.", "danger")
        
    return redirect(url_for('main.connected_accounts'))

@main.route('/connected-accounts/<provider>/connect/token', methods=['POST'])
@login_required
def connect_provider_token(provider):
    from services.connected_accounts.provider_registry import get_adapter
    from models import ConnectedAccount
    from utils.encryption import encrypt_token
    from datetime import datetime, timezone
    
    try:
        adapter = get_adapter(provider)
        
        # Build kwargs from form
        kwargs = {}
        for k, v in request.form.items():
            if k == 'csrf_token':
                continue
            if contains_script_payload(v):
                flash("Submitted credentials contain disallowed characters.", "danger")
                return redirect(url_for('main.connected_accounts'))
            kwargs[k] = (v or '').strip()[:1000]
        result = adapter.connect(current_user.id, **kwargs)
        
        if result.get("ok"):
            account = ConnectedAccount.query.filter_by(user_id=current_user.id, provider=provider).first()
            if not account:
                account = ConnectedAccount(user_id=current_user.id, provider=provider)
                db.session.add(account)
                
            account.status = "connected"
            account.account_name = result.get("account_name", f"{provider.capitalize()} User")
            if result.get("account_identifier"):
                account.account_identifier = str(result.get("account_identifier"))
            if result.get("identifier"):
                account.account_identifier = str(result.get("identifier"))
            
            import json

            primary_token = result.get("token") or result.get("access_token") or result.get("refresh_token")
            if primary_token:
                account.encrypted_access_token = encrypt_token(primary_token)

            if result.get("refresh_token"):
                account.encrypted_refresh_token = encrypt_token(result.get("refresh_token"))

            if result.get("metadata"):
                account.metadata_json = encrypt_token(json.dumps(result.get("metadata")))
                
            account.connected_at = datetime.now(timezone.utc)
            db.session.commit()
            
            # Run test connection
            test_res = adapter.test_connection(current_user.id)
            if not test_res.get("ok"):
                flash(f"Connected, but verification reported: {test_res.get('error')}", "warning")
            else:
                flash(f"Successfully connected {provider.capitalize()}!", "success")
        else:
            flash(f"Failed to connect {provider.capitalize()}: {result.get('error')}", "danger")
    except Exception as e:
        logger.exception("Error connecting %s", provider)
        flash(f"Error connecting {provider.capitalize()}.", "danger")
        
    return redirect(url_for('main.connected_accounts'))

@main.route('/connected-accounts/<provider>/test', methods=['POST'])
@csrf.exempt
@login_required
def test_provider_connection_route(provider):
    from services.connected_accounts.provider_registry import get_adapter
    try:
        adapter = get_adapter(provider)
        res = adapter.test_connection(current_user.id)
        if res.get("ok"):
            return jsonify({"ok": True, "message": f"{provider.capitalize()} connection verified successfully!", "details": res})
        else:
            return jsonify({"ok": False, "error": res.get("error", "Connection test failed")}), 400
    except Exception as e:
        logger.exception("Error testing provider connection for %s", provider)
        return jsonify({"ok": False, "error": "Connection test failed."}), 500

@main.route('/connected-accounts/<provider>/disconnect', methods=['POST'])
@login_required
def disconnect_provider(provider):
    from services.connected_accounts.provider_registry import get_adapter
    from models import ConnectedAccount
    
    try:
        adapter = get_adapter(provider)
        adapter.disconnect(current_user.id)
        
        account = ConnectedAccount.query.filter_by(user_id=current_user.id, provider=provider).first()
        if account:
            account.status = "disconnected"
            account.encrypted_access_token = None
            account.encrypted_refresh_token = None
            account.metadata_json = None
            db.session.commit()
            flash(f"Successfully disconnected {provider.capitalize()}.", "success")
    except Exception as e:
        logger.exception("Error disconnecting %s", provider)
        flash(f"Error disconnecting {provider.capitalize()}.", "danger")
        
    return redirect(url_for('main.connected_accounts'))

@main.route('/refine-prompt', methods=['POST'])
@csrf.exempt
@limiter.limit("20 per minute")
def refine_prompt_free():
    data = request.get_json(silent=True) or {}
    ok_prompt, prompt = validate_clean_text(data.get('prompt'), field_name='Prompt', required=True, max_length=2000)
    style = (data.get('style', 'cinematic') or 'cinematic').strip().lower()
    if style not in {'cinematic', 'realistic', 'anime', 'african', 'social', 'movie'}:
        style = 'cinematic'
    if not ok_prompt:
        return jsonify({"error": prompt}), 400
    try:
        user = current_user if current_user.is_authenticated else None
        refined = refine_prompt(prompt, style, user=user)
        return jsonify({"refined_prompt": refined, "refined": refined})
    except Exception as e:
        logger.exception("Afrigen Intelligence prompt refinement failed")
        from services.ai_products import customer_error
        return jsonify({"error": customer_error('text')}), 500


@main.route('/refine-image-prompt', methods=['POST'])
@csrf.exempt
@limiter.limit("20 per minute")
def refine_image_prompt_free():
    data = request.get_json(silent=True) or {}
    ok_prompt, prompt = validate_clean_text(data.get('prompt'), field_name='Prompt', required=True, max_length=2000)
    style = (data.get('style', 'realistic') or 'realistic').strip().lower()
    if style not in {'realistic', 'anime', 'cinematic', 'african', 'social'}:
        style = 'realistic'
    if not ok_prompt:
        return jsonify({"error": prompt}), 400
    try:
        user = current_user if current_user.is_authenticated else None
        refined = refine_image_prompt(prompt, style, user=user)
        return jsonify({"refined": refined})
    except Exception as e:
        logger.exception("Afrigen Image Engine prompt refinement failed")
        from services.ai_products import customer_error
        return jsonify({"error": customer_error('text')}), 500


@main.route('/generate-from-image', methods=['POST'])
@login_required
def generate_from_image():
    duration = request.form.get('duration', '5')
    if duration not in ('5', '10'):
        duration = '5'
    video_cost = image_to_video_cost(duration)

    locked_user = db.session.get(User, current_user.id, with_for_update=True)
    ok, error = image_to_video_gate(locked_user)
    if ok and (locked_user.credits or 0) < video_cost:
        ok = False
        error = f"You need at least {video_cost} credits for image-to-video!"
    if not ok:
        return jsonify({"success": False, "error": error}), 403

    ok_prompt, prompt = validate_clean_text(
        request.form.get('prompt'),
        field_name='Prompt',
        required=True,
        max_length=4000,
    )
    image_file = request.files.get('image')
    if not ok_prompt:
        return jsonify({"success": False, "error": prompt}), 400
    if not image_file:
        return jsonify({"success": False, "error": "Please provide both an image and a prompt."}), 400

    # Honour the form's aspect-ratio dropdown instead of forcing 16:9.
    aspect_ratio = request.form.get('aspect_ratio', '16:9')
    if aspect_ratio not in ('16:9', '9:16', '1:1'):
        aspect_ratio = '16:9'

    # Validate file extension, MIME type, size, and decoded image format
    ok_upload, ext_or_err = validate_image_upload(
        image_file,
        max_bytes=current_app.config.get('MAX_CONTENT_LENGTH', 10 * 1024 * 1024),
    )
    if not ok_upload:
        status_code = 413 if 'too large' in ext_or_err.lower() else 400
        return jsonify({"success": False, "error": ext_or_err}), status_code

    try:
        ext = ext_or_err
        filepath = None
        with tempfile.NamedTemporaryFile(suffix=f'.{ext}', delete=False) as temp_file:
            filepath = temp_file.name
        image_file.save(filepath)
        import fal_client
        image_url = fal_client.upload_file(filepath)
        if not image_url:
            raise RuntimeError('Fal did not return a hosted reference image URL.')

        refined = _usable_refinement(
            prompt,
            refine_prompt(
                prompt,
                "cinematic",
                model_name="fal-ai/kling-video/v3/pro/image-to-video",
                duration=duration,
                user=current_user,
            ),
        )
        request_id = uuid.uuid4().hex

        webhook_url = url_for(
            'main.fal_webhook',
            _external=True,
            client_request_id=request_id,
            token=_fal_webhook_token(request_id),
        )
        result = generate_video_from_image_async(
            image_url,
            refined,
            webhook_url=webhook_url,
            duration=duration,
            aspect_ratio=aspect_ratio,
            allow_fal=is_paid_plan(locked_user.plan),
        )
        if not result["success"]:
            raise RuntimeError(result["error"])

        generation = Generation(
            user_id=current_user.id,
            original_prompt=prompt,
            refined_prompt=refined,
            video_url=None,
            image_url=image_url,
            generation_type="image",
            status="processing",
            credit_cost=video_cost,
            fal_cost_usd=estimate_fal_image_to_video_cost(duration),
            fal_request_id=result["request_id"],
        )
        db.session.add(generation)

        from services.credits import record_credit_change
        locked_user.credits = max(0, (locked_user.credits or 0) - video_cost)
        record_credit_change(
            locked_user,
            -video_cost,
            'Image-to-video generation',
        )

        db.session.commit()

        return jsonify(
            {"success": True, "type": "processing", "message": "Your image is being animated.",
             "generation_id": generation.id, "refined": refined, "original": prompt,
             "style": "cinematic", "share_url": share_url_for(generation.id)})

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception("Image-to-video submission failed for user_id=%s", current_user.id)
        return jsonify({"success": False, "error": "Image-to-video failed. Please try again."}), 500
    finally:
        # Clean up temp file
        if 'filepath' in locals() and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                current_app.logger.warning("Could not remove temporary image upload %s", filepath)


@main.route('/generate-image', methods=['POST'])
@login_required
def generate_image():
    ok_prompt, prompt = validate_clean_text(
        request.form.get('prompt'),
        field_name='Prompt',
        required=True,
        max_length=4000,
    )
    style = (request.form.get('style', 'realistic') or 'realistic').strip().lower()
    if style not in {'realistic', 'anime', 'cinematic', 'african', 'social'}:
        style = 'realistic'
    aspect_ratio = request.form.get('aspect_ratio', '1:1')
    if aspect_ratio not in ('1:1', '16:9', '9:16'):
        aspect_ratio = '1:1'

    if not ok_prompt:
        flash(prompt if 'script' in prompt.lower() else 'Please enter an image idea!', 'danger')
        return redirect(url_for('main.dashboard'))

    # Lock the row through generation so concurrent requests cannot pass the
    # balance/free-image check against the same starting state.
    locked_user = db.session.get(User, current_user.id, with_for_update=True)
    # Plan / credit gate (shared with the Telegram bot via services.credits).
    ok, error = image_gate(locked_user)
    if not ok:
        flash(error, 'danger')
        return redirect(url_for('main.dashboard'))

    try:
        refined = _usable_refinement(
            prompt,
            refine_image_prompt(prompt, style, user=locked_user),
        )
        is_paid = is_paid_plan(locked_user.plan)
        provider = "fal" if is_paid else "cloudflare"
        result = generate_ai_image(
            refined, style, aspect_ratio, provider=provider,
            allow_fal=is_paid,
            watermark=(not is_paid),
        )

        if not result["success"]:
            raise Exception(result["error"])

        image = result.get("image_url")
        if not is_paid and image:
            from services.video import add_watermark_to_image
            try:
                watermarked = add_watermark_to_image(image)
                if watermarked and watermarked.startswith("http"):
                    image = watermarked
            except Exception as w_err:
                print("IMAGE WATERMARK POST-PROCESSING ERROR:", w_err)

        generation = Generation(
            user_id=current_user.id,
            original_prompt=prompt,
            refined_prompt=refined,
            image_url=image,
            generation_type="image",
            status="completed" if image else "failed"
        )
        db.session.add(generation)

        if image:
            charge_image(locked_user)
            from services.generation_notifications import notify_generation_ready
            notify_generation_ready(generation)

        db.session.commit()

        if image:
            try:
                email_sent = _send_generation_ready_email(locked_user, generation, "image")
                logger.info(
                    "EMAIL generation_id=%s type=image_ready status=%s",
                    generation.id, "sent" if email_sent else "failed_or_disabled",
                )
            except Exception:
                logger.exception("Image generation completion email failed for generation_id=%s", generation.id)

        # Keep the result URL short. Prompts and share metadata are read from
        # the owned Generation row by /result/image; putting them in the query
        # string can exceed the web server's request-line limit for long prompts.
        return redirect(url_for(
            'main.image_result',
            generation_id=generation.id,
        ))

    except Exception as e:
        db.session.rollback()
        print("IMAGE GENERATION ERROR:", str(e))
        flash("Image generation failed. Please try again.", 'danger')
        return redirect(url_for('main.dashboard'))


@main.route('/generate-voice', methods=['POST'])
@login_required
def generate_voice():
    """Synthesize standalone Nigerian voiceover narration via Edge-TTS and Fal storage."""
    raw_prompt = request.form.get('prompt') or (request.json.get('prompt') if request.is_json else '')
    ok_prompt, prompt = validate_clean_text(raw_prompt, field_name='Voiceover prompt', required=True, max_length=5000)
    voice = request.form.get('voice') or (request.json.get('voice') if request.is_json else 'en-NG-AbeoNeural')
    if voice not in {'en-NG-AbeoNeural', 'en-NG-EzinneNeural'}:
        voice = 'en-NG-AbeoNeural'

    if not ok_prompt:
        if request.is_json:
            return jsonify({"success": False, "error": prompt}), 400
        flash(prompt if 'script' in prompt.lower() else 'Please enter a voiceover script or prompt!', 'danger')
        return redirect(url_for('main.create'))

    locked_user = db.session.get(User, current_user.id, with_for_update=True)
    if not is_paid_plan(locked_user.plan) and (getattr(locked_user, 'free_video_allowance', 0) or 0) <= 0:
        msg = "Voiceover synthesis is a Pro feature. Please upgrade to create voiceovers!"
        if request.is_json:
            return jsonify({"success": False, "error": msg}), 403
        flash(msg, 'warning')
        return redirect(url_for('main.upgrade'))

    try:
        from services.audio import generate_voiceover, generate_video_script
        from services.credits import deduct_credits_atomic
        
        if len(prompt.split()) < 10:
            script = generate_video_script(prompt) or prompt
        else:
            script = prompt

        audio_url = generate_voiceover(script)
        if not audio_url:
            raise Exception("Voice synthesis engine returned no audio file.")

        if is_paid_plan(locked_user.plan):
            deduct_credits_atomic(locked_user.id, 1, reason="Standalone voiceover synthesis")

        generation = Generation(
            user_id=current_user.id,
            original_prompt=prompt,
            refined_prompt=script,
            audio_url=audio_url,
            generation_type="voice",
            status="completed",
            credit_cost=1
        )
        db.session.add(generation)
        db.session.commit()

        if request.is_json:
            return jsonify({
                "success": True,
                "audio_url": url_for(
                    'main.generation_media',
                    generation_id=generation.id,
                    media_type='audio',
                ),
                "script": script,
                "generation_id": generation.id,
            })

        flash("Voiceover synthesized successfully!", "success")
        return redirect(url_for('main.history'))

    except Exception as e:
        db.session.rollback()
        logger.error("Voice generation error: %s", e)
        from services.ai_products import customer_error
        if request.is_json:
            return jsonify({"success": False, "error": customer_error('voice')}), 500
        flash(customer_error('voice'), "danger")
        return redirect(url_for('main.create'))


@main.route('/generation/<int:generation_id>/retry', methods=['POST'])
@login_required
def retry_generation(generation_id):
    generation = Generation.query.filter_by(
        id=generation_id, user_id=current_user.id
    ).first_or_404()

    if generation.generation_type == 'image':
        return generate_image_from_retry(generation)
    return generate_video_from_retry(generation)


def generate_image_from_retry(generation):
    from services.credits import image_gate
    ok, error = image_gate(current_user)
    if not ok:
        flash(error, 'danger')
        return redirect(url_for('main.history'))
    try:
        style = 'realistic'
        is_paid = is_paid_plan(current_user.plan)
        provider = "fal" if is_paid else "cloudflare"
        result = generate_ai_image(
            generation.refined_prompt, style, '1:1', provider=provider,
            allow_fal=is_paid,
            watermark=(not is_paid),
        )
        image_url = result.get('image_url') if result.get('success') else None
        if not is_paid and image_url:
            from services.video import add_watermark_to_image
            try:
                watermarked = add_watermark_to_image(image_url)
                if watermarked and watermarked.startswith("http"):
                    image_url = watermarked
            except Exception as w_err:
                print("IMAGE WATERMARK RETRY ERROR:", w_err)
        generation.image_url = image_url
        generation.video_url = None
        generation.status = 'completed' if image_url else 'failed'
        if image_url:
            charge_image(current_user)
            from services.generation_notifications import notify_generation_ready
            notify_generation_ready(generation)
        db.session.commit()
        if image_url:
            try:
                email_sent = _send_generation_ready_email(current_user, generation, "image")
                logger.info(
                    "EMAIL generation_id=%s type=image_retry_ready status=%s",
                    generation.id, "sent" if email_sent else "failed_or_disabled",
                )
            except Exception:
                logger.exception("Retried image completion email failed for generation_id=%s", generation.id)
    except Exception as exc:
        db.session.rollback()
        print('IMAGE RETRY ERROR:', str(exc))
        generation.status = 'failed'
        generation.image_url = None
        generation.video_url = None
        db.session.commit()
    return redirect(url_for('main.history'))


def generate_video_from_retry(generation):
    request_id = uuid.uuid4().hex
    style = 'cinematic'
    duration = '5'
    extended = False
    ok, error, _ = video_gate(current_user, style, extended=extended, duration=duration)
    if not ok:
        flash(error, 'danger')
        return redirect(url_for('main.history'))
    try:
        model_name, _ = _build_t2v_request(generation.original_prompt, style, '16:9', extended, duration=duration)
        refined = refine_prompt(
            generation.original_prompt,
            style,
            model_name=model_name,
            duration=duration,
            user=current_user,
        )
        result = generate_video_async(
            refined, style, '16:9',
            webhook_url=url_for(
                'main.fal_webhook',
                _external=True,
                client_request_id=request_id,
                token=_fal_webhook_token(request_id),
            ),
            extended=extended, duration=duration, request_id=request_id,
            original_prompt=generation.original_prompt,
            allow_fal=(is_paid_plan(current_user.plan) or (current_user.free_video_allowance or 0) > 0),
        )
        status = 'processing' if result.get('success') else 'failed'
        generation.refined_prompt = refined
        generation.video_url = None
        generation.image_url = None
        generation.status = status
        generation.credit_cost = text_to_video_cost(style, extended=extended, duration=duration)
        generation.fal_request_id = result.get('request_id')
        if current_user.plan == 'free' and status == 'processing':
            current_user.monthly_videos_used += 1
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        print('VIDEO RETRY ERROR:', str(exc))
        generation.status = 'failed'
        generation.video_url = None
        generation.fal_request_id = None
        db.session.commit()
    return redirect(url_for('main.history'))


@main.app_template_global('share_url_for')
def share_url_for(gen_id):
    """Build the public, signed share URL for a generation (used in templates)."""
    from services.share import make_share_token
    return url_for('main.public_share', token=make_share_token(gen_id), _external=True)


@main.app_template_global('generation_media_url')
def generation_media_url(gen_id, media_type):
    return url_for(
        'main.generation_media',
        generation_id=gen_id,
        media_type=media_type,
    )


def _send_generation_ready_email(user, generation, media_type):
    """Send one completion email using the existing signed public share page."""
    if not user or not getattr(user, "email_notifications", True):
        return False

    from services.share import make_share_token
    from services.email import send_generation_ready_email, send_video_ready_email

    token = make_share_token(generation.id)
    result_url = url_for("main.public_share", token=token, _external=True)
    preview_url = None
    if generation.image_url:
        preview_url = url_for(
            "main.public_share_media",
            token=token,
            media_type="image",
            _external=True,
        )

    if media_type == "video":
        return send_video_ready_email(
            user.email,
            user.username,
            generation.original_prompt,
            result_url,
            preview_url=preview_url,
            generation_id=generation.id,
            created_at=generation.created_at,
            plan=user.plan,
        )

    return send_generation_ready_email(
        user_email=user.email,
        username=user.username,
        original_prompt=generation.original_prompt,
        result_url=result_url,
        media_type="image",
        preview_url=preview_url,
        generation_id=generation.id,
        created_at=generation.created_at,
        plan=user.plan,
    )


@main.route('/v/<token>')
def public_share(token):
    """Public, no-login page for a single completed generation: shows the clip/
    image with a 'make your own free' signup CTA, so every shared link converts
    instead of dead-ending on a raw media file. Token is signed (services.share)
    so generation IDs can't be enumerated."""
    from services.share import load_share_token
    gen_id = load_share_token(token)
    if gen_id is None:
        abort(404)
    gen = Generation.query.get(gen_id)
    if not gen or gen.status != 'completed' or not (gen.video_url or gen.image_url):
        abort(404)
    return render_template('main/share.html', gen=gen, share_token=token)


@main.route('/result/video')
@login_required
def video_result():
    generation_id = request.args.get('generation_id', type=int)
    generation = Generation.query.filter_by(
        id=generation_id,
        user_id=current_user.id,
    ).first() if generation_id else None
    return render_template('main/result.html',
        video_url=(
            generation_media_url(generation.id, 'video')
            if generation and generation.video_url else ''
        ),
        original=generation.original_prompt if generation else request.args.get('original', ''),
        refined=generation.refined_prompt if generation else request.args.get('refined', ''),
        style=request.args.get('style', ''),
        audio_url=(
            generation_media_url(generation.id, 'audio')
            if generation and generation.audio_url else None
        ),
        share_url=share_url_for(generation.id) if generation and generation.video_url else '',
    )

@main.route('/result/image')
@login_required
def image_result():
    generation_id = request.args.get('generation_id', type=int)
    generation = Generation.query.filter_by(
        id=generation_id,
        user_id=current_user.id,
    ).first() if generation_id else None
    image_url = (
        generation_media_url(generation.id, 'image')
        if generation and generation.image_url
        else ''
    )
    return render_template('main/image_result.html',
        image_url=image_url,
        original=generation.original_prompt if generation else request.args.get('original', ''),
        refined=generation.refined_prompt if generation else request.args.get('refined', ''),
        share_url=(
            share_url_for(generation.id)
            if generation and generation.image_url else ''
        ),
    )

@main.route('/history')
@login_required
def history():
    generations = Generation.query.filter_by(
        user_id=current_user.id
    ).order_by(Generation.created_at.desc()).all()
    return render_template('main/history.html', generations=generations)


@main.route('/admin/studio-generation-monitor')
@admin_required
def studio_generation_monitor():
    """Platform-wide monitor for legacy and normalized Educational Studio jobs."""
    from types import SimpleNamespace
    from sqlalchemy import or_
    from models import (
        UserContent, EduProject, EduProductionJob, EduMediaGenerationJob, User,
    )
    from services.instructional_video import parse_production_script

    status_filter = (request.args.get("status") or "").strip().lower()
    search = (request.args.get("q") or "").strip()[:120]
    page = max(1, request.args.get("page", 1, type=int))
    allowed_statuses = {"queued", "processing", "ready", "failed", "pending",
                        "running", "submitted", "completed", "pending_recovery",
                        "generating", "draft", "storyboard_ready", "approved", "rendering"}

    rows = []
    legacy_query = UserContent.query.filter(
        UserContent.source.in_(("script_studio", "educational_studio")),
        UserContent.content_type == "video",
    )
    for record in legacy_query.all():
        meta = {}
        try:
            meta = json.loads(record.content_metadata or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            pass
        # A completed recovery can retain a historical failure message. Only
        # show legacy errors while the record itself is failed.
        if (record.status or "").lower() != "failed":
            meta.pop("error", None)
            meta.pop("error_message", None)
        meta["record_label"] = f"Legacy job #{record.id}"
        parsed = parse_production_script(record.body or "")
        legacy_outputs = meta.get("outputs") if isinstance(meta.get("outputs"), dict) else {}
        if not legacy_outputs and record.file_url:
            legacy_outputs = {"en": record.file_url}
        rows.append({
            "record": record, "meta": meta, "parsed": parsed,
            "scenes": [], "outputs": legacy_outputs,
            "actual_durations": meta.get("actual_durations") if isinstance(meta.get("actual_durations"), dict) else {},
            "total_narration_words": 0, "username": record.user.username if record.user else "Unknown user",
            "email": record.user.email if record.user else "", "record_type": "Legacy saved generation",
            "deletable": record.source == "script_studio",
        })
        rows[-1]["scenes"] = _studio_monitor_scenes(parsed, meta)
        rows[-1]["total_narration_words"] = _studio_monitor_word_count(parsed)

    production_jobs = EduProductionJob.query.all()
    linked_content_ids = {j.user_content_id for j in production_jobs if j.user_content_id is not None}
    for job in production_jobs:
        project = db.session.get(EduProject, job.project_id)
        owner = db.session.get(User, job.user_id)
        content = db.session.get(UserContent, job.user_content_id) if job.user_content_id else None
        try:
            meta = json.loads(content.content_metadata or "{}") if content else {}
            if not isinstance(meta, dict):
                meta = {}
        except (TypeError, ValueError):
            meta = {}
        try:
            outputs_data = json.loads(job.outputs_json or "{}")
            if not isinstance(outputs_data, dict):
                outputs_data = {}
        except (TypeError, ValueError):
            outputs_data = {}
        outputs = {}
        for key, value in outputs_data.items():
            if isinstance(value, str) and value:
                outputs[key] = value
            elif isinstance(value, dict):
                url = value.get("url") or value.get("video_url") or value.get("storage_url")
                if url:
                    outputs[key] = url
        if not outputs and content and content.file_url:
            outputs = {"en": content.file_url}
        snapshot = {}
        try:
            snapshot = json.loads(job.approved_snapshot_json or "{}")
            if not isinstance(snapshot, dict):
                snapshot = {}
        except (TypeError, ValueError):
            pass
        rec = SimpleNamespace(
            id=-int(job.id), user_id=job.user_id,
            title=(project.title if project else None) or (content.title if content else None) or f"Educational production #{job.id}",
            summary=getattr(project, "course", "") if project else "",
            status=job.status, created_at=job.created_at, updated_at=job.updated_at,
            provider_used="normalized_educational_studio",
            file_url=(content.file_url if content else None), body=(getattr(project, "prompt", None) if project else None) or snapshot.get("prompt") or "",
        )
        merged_meta = {**meta, "progress": 100 if job.status in {"ready", "completed"} else meta.get("progress", 0),
                       "stage": job.status, "record_label": f"Production #{job.id}",
                       "production_job_id": int(job.id), "credit_cost": job.credit_cost,
                       "credit_charged": job.credit_charged, "credit_refunded": job.credit_refunded,
                       "target_duration_minutes": getattr(project, "target_duration_minutes", 3) if project else 3,
                       "visual_mode": getattr(project, "visual_mode", "hybrid") if project else "hybrid",
                       "language_mode": getattr(project, "language_mode", "en") if project else "en",
                       "outputs": outputs,
                       "error": (job.error_message or meta.get("error")) if job.status == "failed" else None}
        if content and content.id in linked_content_ids:
            # Linked legacy row is represented by this normalized production record.
            rows = [r for r in rows if getattr(r["record"], "id", None) != content.id]
        rows.append({
            "record": rec, "meta": merged_meta, "parsed": {"scenes": [], "opening_vo": "", "conclusion_vo": ""},
            "scenes": [], "outputs": outputs, "actual_durations": meta.get("actual_durations", {}),
            "total_narration_words": 0, "username": getattr(owner, "username", None) or "Unknown user",
            "email": getattr(owner, "email", None) or "", "record_type": "Final video production",
            "deletable": False,
        })

    for job in EduMediaGenerationJob.query.all():
        owner = db.session.get(User, job.user_id)
        project = db.session.get(EduProject, job.project_id) if job.project_id else None
        media_url = job.storage_url or job.provider_video_url
        outputs = {f"Scene {job.scene_number}": media_url} if media_url else {}
        rec = SimpleNamespace(
            id=-1000000-int(job.id), user_id=job.user_id,
            title=f"{getattr(project, 'title', 'Educational Studio')} · Scene {job.scene_number}",
            summary=getattr(project, "course", "") if project else "",
            status=job.status, created_at=job.created_at, updated_at=job.updated_at,
            provider_used=job.provider or "media provider", file_url=media_url,
            body=job.prompt or (getattr(project, "prompt", "") if project else ""),
        )
        meta = {"stage": job.status, "record_label": f"Scene media #{job.id}",
                "progress": 100 if job.status in {"completed", "ready"} else 0,
                "credit_cost": job.credit_cost, "credit_charged": job.credit_charged,
                "credit_refunded": job.credit_refunded,
                "error": job.error_message if job.status == "failed" else None,
                "target_duration_minutes": getattr(project, "target_duration_minutes", 3) if project else 3,
                "visual_mode": getattr(project, "visual_mode", "hybrid") if project else "hybrid",
                "language_mode": getattr(project, "language_mode", "en") if project else "en",
                "outputs": outputs, "media_category": job.media_category, "generation_mode": job.generation_mode}
        rows.append({
            "record": rec, "meta": meta, "parsed": {"scenes": [], "opening_vo": "", "conclusion_vo": ""},
            "scenes": [], "outputs": outputs, "actual_durations": {},
            "total_narration_words": 0, "username": getattr(owner, "username", None) or "Unknown user",
            "email": getattr(owner, "email", None) or "", "record_type": "Scene media generation",
            "deletable": False,
        })

    def _sort_value(row):
        value = row["record"].created_at
        if value and value.tzinfo:
            value = value.replace(tzinfo=None)
        return value or datetime.min
    rows.sort(key=_sort_value, reverse=True)

    if status_filter in allowed_statuses:
        rows = [r for r in rows if (r["record"].status or "").lower() == status_filter]
    if search:
        needle = search.casefold()
        rows = [r for r in rows if needle in " ".join([
            r["username"], r["email"], r["record"].title or "",
            r["record"].summary or "", r["record"].body or "",
        ]).casefold()]

    total = len(rows)
    completed = sum((r["record"].status or "").lower() in {"ready", "completed"} for r in rows)
    failed = sum((r["record"].status or "").lower() == "failed" for r in rows)
    active = sum((r["record"].status or "").lower() in {"queued", "processing", "pending", "running", "submitted", "pending_recovery", "generating"} for r in rows)

    class MonitorPagination:
        per_page = 20
        def __init__(self, items, page_number):
            self.total = len(items)
            self.pages = max(1, (self.total + self.per_page - 1) // self.per_page)
            self.page = min(max(1, page_number), self.pages)
            self.items = items[(self.page - 1) * self.per_page:self.page * self.per_page]
            self.has_prev = self.page > 1
            self.has_next = self.page < self.pages
            self.prev_num = max(1, self.page - 1)
            self.next_num = min(self.pages, self.page + 1)
        def iter_pages(self, left_edge=1, right_edge=1, left_current=2, right_current=2):
            return range(1, self.pages + 1)

    pagination = MonitorPagination(rows, page)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for row in pagination.items:
        created = row["record"].created_at
        if created and created.tzinfo:
            created = created.replace(tzinfo=None)
        row["elapsed_seconds"] = max(0, int((now - created).total_seconds())) if created else None

    return render_template(
        "main/studio_generation_monitor.html", jobs=pagination.items,
        pagination=pagination, total=total, completed=completed,
        failed=failed, active=active, status_filter=status_filter, search=search,
    )


def _studio_monitor_scenes(parsed, meta):
    scene_assets = meta.get("scene_assets") if isinstance(meta.get("scene_assets"), dict) else {}
    result = []
    for idx, scene in enumerate(parsed.get("scenes") or [], start=1):
        number = int(scene.get("scene_number") or idx)
        asset = scene_assets.get(str(number)) if isinstance(scene_assets.get(str(number)), dict) else {}
        result.append({
            "scene_number": number, "title": scene.get("title") or f"Scene {number}",
            "visual_direction": scene.get("visual_direction") or "", "callout": scene.get("callout") or "",
            "vo_en": scene.get("vo_en") or "", "vo_pcm": scene.get("vo_pcm") or "",
            "asset_url": asset.get("url"), "asset_kind": asset.get("kind"),
            "asset_source": asset.get("source") or ("attribution" if asset.get("attribution") else ""),
            "demo": asset.get("demo") or {}, "attribution": asset.get("attribution") or {},
        })
    return result


def _studio_monitor_word_count(parsed):
    total = len((parsed.get("opening_vo") or "").split()) + len((parsed.get("conclusion_vo") or "").split())
    return total + sum(len((scene.get("vo_en") or "").split()) for scene in parsed.get("scenes") or [])


@main.route('/admin/studio-generation-monitor/<int:job_id>/delete', methods=['POST'])
@admin_required
def admin_delete_educational_studio_job(job_id):
    """Allow an admin to delete any Educational Studio job (including queued/processing)."""
    from models import UserContent
    from services.instructional_video import _refund_script_studio_job

    status_filter = (request.form.get("status") or "").strip().lower()
    search = (request.form.get("q") or "").strip()[:120]
    page = max(1, request.form.get("page", 1, type=int))

    row = db.session.get(UserContent, job_id)
    if not row or row.source != "script_studio" or row.content_type != "video":
        if request.is_json or request.headers.get("Accept") == "application/json":
            return jsonify({"ok": False, "error": "Educational Studio job not found."}), 404
        flash("Educational Studio job not found.", "warning")
        return redirect(url_for("main.studio_generation_monitor", status=status_filter, q=search, page=page))

    try:
        meta = json.loads(row.content_metadata or "{}")
        if not isinstance(meta, dict):
            meta = {}
    except (TypeError, ValueError):
        meta = {}

    refunded = False
    try:
        if row.status != "ready":
            refunded = _refund_script_studio_job(
                row, meta, reason="Admin deleted queued/unfinished Educational Studio job"
            )
        title = row.title or f"Job #{row.id}"
        db.session.delete(row)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Admin delete failed for Educational Studio job %s", job_id)
        if request.is_json or request.headers.get("Accept") == "application/json":
            return jsonify({"ok": False, "error": "Could not delete this job."}), 500
        flash("Could not delete this job. Please try again.", "danger")
        return redirect(url_for("main.studio_generation_monitor", status=status_filter, q=search, page=page))

    msg = f"Deleted Educational Studio job #{job_id} ({title})."
    if refunded:
        msg += " Credits were refunded to the user."
    if request.is_json or request.headers.get("Accept") == "application/json":
        return jsonify({"ok": True, "deleted_id": job_id, "refunded": refunded, "message": msg})
    flash(msg, "success")
    return redirect(url_for("main.studio_generation_monitor", status=status_filter, q=search, page=page))


@main.route('/admin/command-centre')
@admin_required
def admin_command_centre():
    from flask import current_app, flash, render_template, request
    from monitoring_models import (
        MonitoringDailyReport,
        MonitoringIncident,
        MonitoringIncidentEvent,
        MonitoringSnapshot,
        ensure_monitoring_tables,
    )
    from sqlalchemy import case

    ensure_monitoring_tables(db.engine)

    page = max(1, request.args.get("page", 1, type=int))
    try:
        incidents = (
            MonitoringIncident.query
            .order_by(
                case(
                    (MonitoringIncident.severity == "critical", 0),
                    (MonitoringIncident.severity == "warning", 1),
                    else_=2,
                ),
                MonitoringIncident.last_seen_at.desc(),
            )
            .paginate(page=page, per_page=25, error_out=False)
        )
        snapshots = (
            MonitoringSnapshot.query
            .order_by(MonitoringSnapshot.observed_at.desc())
            .limit(100)
            .all()
        )
        latest_by_monitor = {}
        for snapshot in snapshots:
            latest_by_monitor.setdefault(snapshot.monitor_key, snapshot)
        incident_ids = [incident.id for incident in incidents.items]
        incident_events = {}
        if incident_ids:
            events = (
                MonitoringIncidentEvent.query
                .filter(MonitoringIncidentEvent.incident_id.in_(incident_ids))
                .order_by(MonitoringIncidentEvent.created_at.desc())
                .limit(250)
                .all()
            )
            for event in events:
                items = incident_events.setdefault(event.incident_id, [])
                if len(items) < 5:
                    items.append(event)
        daily_report = MonitoringDailyReport.query.order_by(
            MonitoringDailyReport.report_date.desc()
        ).first()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning("Could not query monitoring tables: %s", exc)

        class EmptyPagination:
            items = []
            pages = 1
            page = 1
            has_prev = False
            has_next = False
            prev_num = 1
            next_num = 1
            total = 0

        incidents = EmptyPagination()
        snapshots = []
        latest_by_monitor = {}
        incident_events = {}
        daily_report = None

    return render_template(
        "main/command_centre.html",
        monitor_snapshots=sorted(latest_by_monitor.values(), key=lambda item: item.monitor_key),
        monitoring_incidents=incidents,
        incident_events=incident_events,
        recent_monitoring_snapshots=snapshots[:25],
        daily_report=daily_report,
    )


@main.route('/admin/command-centre/refresh', methods=['POST'])
@admin_required
def refresh_command_centre():
    from flask import flash, redirect, url_for
    from services.monitoring import run_monitoring_cycle

    results = run_monitoring_cycle()
    flash("Monitoring refresh completed: {} checks recorded.".format(len(results)), "success")
    return redirect(url_for("main.admin_command_centre"))


@main.route('/admin/command-centre/incidents/<int:incident_id>', methods=['POST'])
@admin_required
def update_command_centre_incident(incident_id):
    from flask import abort, flash, redirect, request, url_for
    from monitoring_models import MonitoringIncident
    from services.monitoring import update_monitoring_incident

    incident = db.session.get(MonitoringIncident, incident_id)
    if incident is None:
        abort(404)
    try:
        update_monitoring_incident(
            incident,
            status=request.form.get("status", "open"),
            assigned_to=request.form.get("assigned_to"),
            note=request.form.get("administrator_note"),
            actor_user_id=current_user.id,
        )
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("main.admin_command_centre"))
    flash("Incident updated.", "success")
    return redirect(url_for("main.admin_command_centre"))


@main.route('/admin/command-centre/daily-report', methods=['POST'])
@admin_required
def generate_command_centre_daily_report():
    from flask import flash, redirect, url_for
    from services.monitoring import generate_daily_intelligence_report

    report = generate_daily_intelligence_report()
    flash("Daily intelligence report for {} generated.".format(report.report_date), "success")
    return redirect(url_for("main.admin_command_centre"))


@main.route('/admin/provider-status')
@admin_required
def admin_provider_status():
    from flask import render_template
    from services.provider_status import get_provider_status
    return render_template("main/admin_providers.html", providers=get_provider_status())


@main.route('/admin')
@admin_required
@limiter.exempt
def admin():
    from sqlalchemy import func, or_, and_, case
    from sqlalchemy.orm import joinedload
    from datetime import datetime, timedelta
    import json

    user_search = request.args.get('user_search', '').strip()
    generation_search = request.args.get('generation_search', '').strip()
    users_page_number = request.args.get('users_page', 1, type=int)
    generations_page_number = request.args.get('generations_page', 1, type=int)

    users_query = User.query
    if user_search:
        escaped_user = user_search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        users_query = users_query.filter(
            User.email.ilike(f'%{escaped_user}%', escape='\\')
        )
    users = users_query.order_by(User.created_at.desc()).paginate(
        page=max(users_page_number, 1),
        per_page=50,
        error_out=False,
    )

    generations_query = Generation.query.options(joinedload(Generation.user))
    if generation_search:
        escaped_gen = generation_search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        generation_pattern = f'%{escaped_gen}%'
        generations_query = generations_query.filter(
            or_(
                Generation.status.ilike(generation_pattern, escape='\\'),
                Generation.generation_type.ilike(generation_pattern, escape='\\'),
            )
        )
    generations = generations_query.order_by(
        Generation.created_at.desc()
    ).paginate(
        page=max(generations_page_number, 1),
        per_page=50,
        error_out=False,
    )
    stuck_generations = Generation.query.options(joinedload(Generation.user)).filter(
        or_(
            Generation.status == 'failed',
            and_(
                Generation.status == 'processing',
                Generation.created_at < datetime.now(timezone.utc) - timedelta(minutes=15),
            ),
        )
    ).order_by(Generation.created_at.desc()).limit(100).all()

    total_users = User.query.count()
    total_generations = Generation.query.count()
    # Show every customer tier. The legacy "pro" value is an alias for Creator.
    normalized_plan = func.lower(func.coalesce(User.plan, 'free'))
    creator_users = User.query.filter(normalized_plan.in_(['creator', 'pro'])).count()
    studio_users = User.query.filter(normalized_plan == 'studio').count()
    director_users = User.query.filter(normalized_plan == 'director').count()
    free_users = User.query.filter(normalized_plan.in_(['free', 'spark'])).count()
    banned_users = User.query.filter(normalized_plan == 'banned').count()

    # Generation stats
    completed_generations = Generation.query.filter_by(status='completed').count()
    failed_generations = Generation.query.filter_by(status='failed').count()
    video_generations = Generation.query.filter(
        Generation.status == 'completed',
        Generation.image_url == None
    ).count()
    image_generations = Generation.query.filter(
        Generation.generation_type == 'image',
        Generation.status == 'completed'
    ).count()
    success_rate = round((completed_generations / total_generations * 100) if total_generations > 0 else 0)

    # Fetch each 7-day series with one aggregate query instead of seven counts.
    signup_days = []
    signup_columns = []
    for i in range(6, -1, -1):
        day = date.today() - timedelta(days=i)
        local_start = datetime.combine(day, datetime.min.time(), ADMIN_TIMEZONE)
        local_end = local_start + timedelta(days=1)
        signup_days.append(day)
        signup_columns.append(func.coalesce(func.sum(case((and_(
            User.created_at >= local_start.astimezone(timezone.utc),
            User.created_at < local_end.astimezone(timezone.utc),
        ), 1), else_=0)), 0).label(f'day_{len(signup_days)}'))
    signup_counts = db.session.query(*signup_columns).one()
    signups_7days = [
        {"day": day.strftime('%a'), "count": getattr(signup_counts, f'day_{index}')}
        for index, day in enumerate(signup_days, start=1)
    ]

    generation_columns = [
        func.coalesce(func.sum(case((func.date(Generation.created_at) == day, 1), else_=0)), 0)
        .label(f'day_{index}')
        for index, day in enumerate(signup_days, start=1)
    ]
    generation_counts = db.session.query(*generation_columns).one()
    generations_7days = [
        {"day": day.strftime('%a'), "count": getattr(generation_counts, f'day_{index}')}
        for index, day in enumerate(signup_days, start=1)
    ]

    # Top 5 most active users
    top_users = db.session.query(
        User, func.count(Generation.id).label('gen_count')
    ).join(Generation).group_by(User.id).order_by(
        func.count(Generation.id).desc()
    ).limit(5).all()

    # Country breakdown
    top_countries = db.session.query(
        User.country,
        func.count(User.id).label('user_count'),
    ).filter(
        User.country.isnot(None),
        User.country != 'Unknown',
        User.country != '',
    ).group_by(
        User.country
    ).order_by(
        func.count(User.id).desc()
    ).limit(8).all()

    # Source breakdown
    source_breakdown = dict(
        db.session.query(
            User.signup_source,
            func.count(User.id).label('user_count'),
        ).filter(
            User.signup_source.isnot(None),
        ).group_by(
            User.signup_source
        ).order_by(
            func.count(User.id).desc()
        ).all()
    )

    from models import WebsiteVisit
    visit_now = datetime.now(timezone.utc)
    website_visits_total = website_visits_7days = website_visits_30days = 0
    visit_source_breakdown = {}
    visit_country_breakdown = {}
    try:
        visit_counts = db.session.query(
            func.count(WebsiteVisit.id).label('total'),
            func.coalesce(func.sum(case((WebsiteVisit.created_at >= visit_now - timedelta(days=7), 1), else_=0)), 0).label('last_7_days'),
            func.coalesce(func.sum(case((WebsiteVisit.created_at >= visit_now - timedelta(days=30), 1), else_=0)), 0).label('last_30_days'),
        ).one()
        website_visits_total = visit_counts.total
        website_visits_7days = visit_counts.last_7_days
        website_visits_30days = visit_counts.last_30_days
        visit_source_breakdown = dict(
            db.session.query(WebsiteVisit.source, func.count(WebsiteVisit.id))
            .filter(WebsiteVisit.created_at >= visit_now - timedelta(days=30))
            .group_by(WebsiteVisit.source)
            .order_by(func.count(WebsiteVisit.id).desc())
            .all()
        )
        visit_country_breakdown = dict(
            db.session.query(WebsiteVisit.country, func.count(WebsiteVisit.id))
            .filter(
                WebsiteVisit.created_at >= visit_now - timedelta(days=30),
                WebsiteVisit.country.isnot(None),
                WebsiteVisit.country != 'Unknown',
                WebsiteVisit.country != '',
            )
            .group_by(WebsiteVisit.country)
            .order_by(func.count(WebsiteVisit.id).desc())
            .limit(8)
            .all()
        )
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Website visit analytics are unavailable')

    from models import Referral
    referral_codes_total = Referral.query.count()
    referral_codes_used = Referral.query.filter_by(is_used=True).count()
    referral_conversion_rate = round((referral_codes_used / referral_codes_total * 100) if referral_codes_total else 0, 1)
    top_referrers = db.session.query(
        User, func.count(Referral.id).label('referral_count')
    ).join(Referral, Referral.referrer_id == User.id).filter(
        Referral.is_used.is_(True)
    ).group_by(User.id).order_by(func.count(Referral.id).desc()).limit(5).all()
    referral_columns = []
    for index, day in enumerate(signup_days, start=1):
        local_start = datetime.combine(day, datetime.min.time(), ADMIN_TIMEZONE)
        local_end = local_start + timedelta(days=1)
        referral_columns.append(func.coalesce(func.sum(case((and_(
            Referral.is_used.is_(True),
            User.created_at >= local_start.astimezone(timezone.utc),
            User.created_at < local_end.astimezone(timezone.utc),
        ), 1), else_=0)), 0).label(f'day_{index}'))
    referral_counts = db.session.query(*referral_columns).select_from(Referral).join(
        User, Referral.referred_id == User.id
    ).one()
    referral_signups_7days = [
        {"day": day.strftime('%a'), "count": getattr(referral_counts, f'day_{index}')}
        for index, day in enumerate(signup_days, start=1)
    ]

    # Automation metrics and reporting
    from models import Campaign, CampaignAsset, Workflow, WorkflowRun

    total_automation_workflows = Workflow.query.count()
    total_automation_runs = WorkflowRun.query.count()
    automation_success_count = WorkflowRun.query.filter_by(status='completed').count()
    automation_failed_count = WorkflowRun.query.filter_by(status='failed').count()
    automation_success_rate = round((automation_success_count / total_automation_runs * 100) if total_automation_runs else 0)
    total_campaign_assets = CampaignAsset.query.count()
    campaigns_with_assets = db.session.query(CampaignAsset.campaign_id).distinct().count()

    top_automation_users = db.session.query(
        User, func.count(Workflow.id).label('workflow_count')
    ).join(Workflow, Workflow.user_id == User.id).group_by(User.id).order_by(
        func.count(Workflow.id).desc()
    ).limit(5).all()

    top_automated_campaigns = db.session.query(
        Campaign, func.count(CampaignAsset.id).label('asset_count')
    ).join(CampaignAsset).group_by(Campaign.id).order_by(func.count(CampaignAsset.id).desc()).limit(5).all()

    from models import ProviderHealth, Payment, ProviderLog, DistributionRun, BlogPost, ConnectedAccount
    
    # Provider Health
    provider_health = ProviderHealth.query.all()
    
    # Payments
    recent_payments = Payment.query.options(joinedload(Payment.user)).order_by(Payment.created_at.desc()).limit(10).all()
    total_revenue = db.session.query(
        func.coalesce(func.sum(Payment.amount), 0)
    ).scalar()

    local_now = datetime.now(ADMIN_TIMEZONE)
    month_start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_start_utc = month_start.astimezone(timezone.utc)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    next_month_utc = next_month.astimezone(timezone.utc)
    monthly_revenue = db.session.query(func.coalesce(func.sum(Payment.amount), 0)).filter(
        Payment.created_at >= month_start_utc,
        Payment.created_at < next_month_utc,
    ).scalar() or 0
    monthly_fal_spend = db.session.query(func.coalesce(func.sum(Generation.fal_cost_usd), 0)).filter(
        Generation.created_at >= month_start_utc,
        Generation.created_at < next_month_utc,
    ).scalar() or 0
    monthly_provider_request_count = ProviderLog.query.filter(
        ProviderLog.timestamp >= month_start_utc,
        ProviderLog.timestamp < next_month_utc,
    ).count()
    monthly_provider_cost = db.session.query(func.coalesce(func.sum(ProviderLog.estimated_cost), 0)).filter(
        ProviderLog.timestamp >= month_start_utc,
        ProviderLog.timestamp < next_month_utc,
    ).scalar() or 0
    
    # Distribution Runs
    recent_distributions = DistributionRun.query.options(joinedload(DistributionRun.blog_post)).order_by(DistributionRun.started_at.desc()).limit(10).all()
    
    # Content Hub (Blogs)
    recent_blogs = BlogPost.query.order_by(BlogPost.created_at.desc()).limit(10).all()
    
    # Connected Accounts
    total_connected_accounts = ConnectedAccount.query.count()
    recent_connected_accounts = ConnectedAccount.query.options(joinedload(ConnectedAccount.user)).order_by(ConnectedAccount.connected_at.desc()).limit(10).all()

    from models import Brand, PublishingLog, CampaignAnalytics, PublishingPreference, UserContent
    total_brands = Brand.query.count()
    recent_publishing_logs = PublishingLog.query.options(joinedload(PublishingLog.user)).order_by(PublishingLog.published_at.desc()).limit(20).all()
    top_campaigns = []
    for analytics in (
        CampaignAnalytics.query
        .options(joinedload(CampaignAnalytics.campaign))
        .order_by(CampaignAnalytics.updated_at.desc())
        .limit(200)
        .all()
    ):
        try:
            metrics = json.loads(analytics.metrics or '{}')
        except (TypeError, ValueError):
            metrics = {}
        engagement = sum(int(metrics.get(key, 0) or 0) for key in ('likes', 'shares', 'clicks'))
        top_campaigns.append((analytics.campaign, engagement, metrics))
    top_campaigns.sort(key=lambda item: item[1], reverse=True)
    top_campaigns = top_campaigns[:5]
    auto_publish_by_provider = db.session.query(
        PublishingPreference.provider,
        func.count(PublishingPreference.id),
    ).filter(PublishingPreference.auto_publish.is_(True)).group_by(PublishingPreference.provider).order_by(
        func.count(PublishingPreference.id).desc()
    ).all()

    return render_template(
        'main/admin.html',
        users=users,
        generations=generations,
        stuck_generations=stuck_generations,
        total_users=total_users,
        total_generations=total_generations,
        creator_users=creator_users,
        studio_users=studio_users,
        director_users=director_users,
        free_users=free_users,
        banned_users=banned_users,
        completed_generations=completed_generations,
        failed_generations=failed_generations,
        video_generations=video_generations,
        image_generations=image_generations,
        success_rate=success_rate,
        signups_7days=signups_7days,
        admin_resend_datetime=_admin_resend_datetime,
        admin_provider_error=_admin_provider_error,
        generations_7days=generations_7days,
        top_users=top_users,
        top_countries=top_countries,
        source_breakdown=source_breakdown,
        website_visits_total=website_visits_total,
        website_visits_7days=website_visits_7days,
        website_visits_30days=website_visits_30days,
        visit_source_breakdown=visit_source_breakdown,
        visit_country_breakdown=visit_country_breakdown,
        referral_codes_total=referral_codes_total,
        referral_codes_used=referral_codes_used,
        referral_conversion_rate=referral_conversion_rate,
        top_referrers=top_referrers,
        referral_signups_7days=referral_signups_7days,
        total_automation_workflows=total_automation_workflows,
        total_automation_runs=total_automation_runs,
        automation_success_rate=automation_success_rate,
        total_campaign_assets=total_campaign_assets,
        campaigns_with_assets=campaigns_with_assets,
        top_automation_users=top_automation_users,
        top_automated_campaigns=top_automated_campaigns,
        provider_health=provider_health,
        recent_payments=recent_payments,
        total_revenue=total_revenue,
        monthly_revenue=monthly_revenue,
        monthly_fal_spend=monthly_fal_spend,
        monthly_provider_request_count=monthly_provider_request_count,
        monthly_provider_cost=monthly_provider_cost,
        recent_distributions=recent_distributions,
        recent_blogs=recent_blogs,
        total_connected_accounts=total_connected_accounts,
        recent_connected_accounts=recent_connected_accounts
        ,total_brands=total_brands
        ,recent_publishing_logs=recent_publishing_logs
        ,top_campaigns=top_campaigns
        ,auto_publish_by_provider=auto_publish_by_provider
        ,recent_user_content=UserContent.query.options(joinedload(UserContent.user)).order_by(UserContent.created_at.desc()).limit(10).all()
        ,recent_admin_notifications=Notification.query.options(joinedload(Notification.user)).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(30).all()
    )


@main.route('/admin/generation/<int:generation_id>/force-refund', methods=['POST'])
@admin_required
@limiter.exempt
def admin_force_refund(generation_id):
    generation = db.session.get(Generation, generation_id)
    if not generation:
        abort(404)
    if (
        generation.generation_type == 'image'
        or not generation.fal_request_id
        or (generation.credit_cost or 0) <= 0
    ):
        flash(
            f'Generation #{generation.id} has no recorded provider charge; no refund is due.',
            'info',
        )
        return redirect(url_for('main.admin', _anchor='generation-queue'))
    if not generation.refund_applied:
        user = db.session.get(User, generation.user_id)
        if not user:
            flash(f'Generation #{generation.id} owner was not found; no refund was issued.', 'danger')
            return redirect(url_for('main.admin', _anchor='generation-queue'))
        refund_video(user, generation.credit_cost)
        generation.refund_applied = True
        generation.status = 'failed'
        db.session.commit()
        flash(f'Generation #{generation.id} refunded.', 'success')
    else:
        flash(f'Generation #{generation.id} was already refunded.', 'info')
    return redirect(url_for('main.admin', _anchor='generation-queue'))


@main.route('/admin/generation/<int:generation_id>/force-retry', methods=['POST'])
@admin_required
@limiter.exempt
def admin_force_retry(generation_id):
    generation = db.session.get(Generation, generation_id)
    if not generation:
        abort(404)
    owner = db.session.get(User, generation.user_id)
    if not owner or generation.generation_type == 'image':
        flash('Only failed video generations can be retried from this queue.', 'warning')
        return redirect(url_for('main.admin', _anchor='generation-queue'))
    ok, error, _ = video_gate(owner, 'cinematic', duration='5')
    if not ok:
        flash(error, 'danger')
        return redirect(url_for('main.admin', _anchor='generation-queue'))
    request_id = uuid.uuid4().hex
    try:
        model_name, _ = _build_t2v_request(generation.original_prompt, 'cinematic', '16:9', False, duration='5')
        result = generate_video_async(
            generation.original_prompt, 'cinematic', '16:9',
            webhook_url=url_for(
                'main.fal_webhook',
                _external=True,
                client_request_id=request_id,
                token=_fal_webhook_token(request_id),
            ),
            duration='5', request_id=request_id,
            original_prompt=generation.original_prompt,
            allow_fal=(is_paid_plan(owner.plan) or (owner.free_video_allowance or 0) > 0),
        )
        if not result.get('success'):
            raise RuntimeError(result.get('error', 'Retry submission failed'))
        generation.status = 'processing'
        generation.fal_request_id = result['request_id']
        generation.credit_cost = text_to_video_cost('cinematic', duration='5')
        generation.fal_cost_usd = estimate_fal_video_cost(model_name, '5')
        generation.refund_applied = False
        charge_video(owner, generation.credit_cost)
        db.session.commit()
        flash(f'Generation #{generation.id} retry submitted.', 'success')
    except Exception as exc:
        db.session.rollback()
        logger.exception("Admin force retry failed for generation %s", generation_id)
        flash('Retry failed. Check server logs for details.', 'danger')
    return redirect(url_for('main.admin', _anchor='generation-queue'))


@main.route('/admin/grant-free-video/<int:user_id>', methods=['POST'])
@admin_required
@csrf.exempt
@limiter.exempt
def grant_free_video(user_id):
    user = db.session.get(User, user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin'))
    count = request.values.get('count', 1, type=int)
    if count <= 0:
        count = 1
    user.free_video_allowance = (getattr(user, 'free_video_allowance', 0) or 0) + count
    db.session.add(CreditLedger(user_id=user.id, delta=0, reason=f'Admin gifted {count} free video generation(s)'))
    db.session.commit()
    flash(f'Granted {count} free video generation(s) to {user.username}! (Total allowance: {user.free_video_allowance})', 'success')
    return redirect(request.referrer or url_for('main.admin'))


@main.route('/admin/users/<int:user_id>/plan', methods=['POST'])
@admin_required
@limiter.exempt
def admin_set_user_plan(user_id):
    user = db.session.get(User, user_id)
    if not user:
        flash('User not found.', 'danger')
        return redirect(url_for('main.admin'))

    requested_plan = (request.form.get('plan') or '').strip().lower()
    plan_credits = {'free': 10, 'spark': 10, 'creator': 100, 'pro': 100, 'studio': 300, 'director': 1000}
    if requested_plan not in plan_credits:
        flash('Choose a valid subscription tier.', 'danger')
        return redirect(url_for('main.admin'))

    # Store the canonical tier name; "pro" remains supported as a legacy Creator alias.
    canonical_plan = 'free' if requested_plan == 'spark' else requested_plan
    previous_plan = (user.plan or 'free').lower()
    previous_credits = user.credits or 0
    new_credits = plan_credits[canonical_plan]
    user.plan = canonical_plan
    user.credits = new_credits

    from models import CreditLedger
    delta = new_credits - previous_credits
    if delta:
        db.session.add(CreditLedger(
            user_id=user.id,
            delta=delta,
            reason=f'Admin plan change: {previous_plan} -> {canonical_plan}'
        ))
    db.session.commit()
    flash(f"{user.username}'s plan changed to {canonical_plan.title()} with {new_credits} credits.", 'success')
    return redirect(url_for('main.admin'))


@main.route('/admin/upgrade/<int:user_id>', methods=['POST'])
@admin_required
@limiter.exempt
def upgrade_user(user_id):
    user = db.session.get(User, user_id)
    if user:
        user.plan = 'pro'
        previous_credits = user.credits or 0
        user.credits = 100
        from models import CreditLedger
        if previous_credits != 100:
            db.session.add(CreditLedger(user_id=user.id, delta=100 - previous_credits, reason='Admin upgrade credit adjustment'))
        db.session.commit()
        try:
            from services.email import send_pro_upgrade_email
            send_pro_upgrade_email(user.email, user.username)
        except Exception as e:
            print(f"Email error: {e}")
        flash(f'{user.username} upgraded to Pro!', 'success')
    return redirect(url_for('main.admin'))


@main.route('/admin/credits', methods=['GET', 'POST'])
@admin_required
@limiter.exempt
def admin_credits():
    from models import CreditLedger
    lookup_user = None
    ledger_entries = []
    lookup_id = request.values.get('user_id', type=int)
    if lookup_id:
        lookup_user = db.session.get(User, lookup_id)
        if lookup_user:
            ledger_entries = CreditLedger.query.filter_by(user_id=lookup_user.id).order_by(
                CreditLedger.created_at.desc()
            ).all()

    if request.method == 'POST':
        user_id = request.form.get('user_id', type=int)
        delta = request.form.get('delta', type=int)
        reason = (request.form.get('reason') or '').strip()
        user = db.session.get(User, user_id) if user_id else None
        if not user or not delta or not reason:
            flash('User, non-zero credit adjustment, and reason are required.', 'danger')
        elif user.plan == 'free' and delta < 0:
            flash('Free users do not have spendable credits to adjust.', 'warning')
        elif (user.credits or 0) + delta < 0:
            flash('Adjustment cannot make the credit balance negative.', 'danger')
        else:
            user.credits = (user.credits or 0) + delta
            db.session.add(CreditLedger(user_id=user.id, delta=delta, reason=reason))
            db.session.commit()
            flash(f'Adjusted {user.username} by {delta} credits.', 'success')
        return redirect(url_for('main.admin_credits', user_id=user_id))

    return render_template('main/admin_credits.html', lookup_user=lookup_user, ledger_entries=ledger_entries)


@main.route('/admin/pricing', methods=['GET', 'POST'])
@admin_required
def admin_pricing():
    from models import PricingConfig
    from services.pricing import DEFAULT_PRICING
    from services.video import estimate_fal_image_to_video_cost, estimate_fal_video_cost
    if request.method == 'POST':
        import math
        if request.form.get('pricing_type') == 'international_subscriptions':
            from services.pricing import DEFAULT_USD_SUBSCRIPTION_PRICING
            submitted_usd = {}
            for key in DEFAULT_USD_SUBSCRIPTION_PRICING:
                raw_value = (request.form.get(key) or '').strip()
                try:
                    dollars = float(raw_value)
                except (TypeError, ValueError):
                    dollars = None
                if dollars is None or not math.isfinite(dollars) or round(dollars * 100) != dollars * 100 or dollars < 0:
                    flash(f'{key.replace("_usd_cents", "").replace("_", " ").title()} must be a non-negative USD amount with at most two decimal places.', 'danger')
                    return redirect(url_for('main.admin_pricing'))
                cents = int(round(dollars * 100))
                if cents and cents < 200:
                    flash('Paystack USD checkout has a $2.00 minimum transaction amount.', 'danger')
                    return redirect(url_for('main.admin_pricing'))
                submitted_usd[key] = cents

            enabled = request.form.get('paystack_usd_enabled') == 'on'
            if enabled and not all(submitted_usd.values()):
                flash('Configure all six USD prices before enabling USD checkout.', 'danger')
                return redirect(url_for('main.admin_pricing'))
            for tier in ('creator', 'studio', 'director'):
                monthly = submitted_usd[f'{tier}_monthly_usd_cents']
                annual = submitted_usd[f'{tier}_annual_usd_cents']
                if monthly and annual and (annual <= monthly or annual >= monthly * 12):
                    flash(f'{tier.title()} annual USD price must be higher than one month and lower than twelve monthly payments.', 'danger')
                    return redirect(url_for('main.admin_pricing'))
            configured = [value for value in submitted_usd.values() if value]
            if len(configured) != len(set(configured)):
                flash('Configured USD subscription prices must be unique to avoid ambiguous payment verification.', 'danger')
                return redirect(url_for('main.admin_pricing'))

            for key, value in submitted_usd.items():
                row = PricingConfig.query.filter_by(key=key).first()
                if row is None:
                    db.session.add(PricingConfig(key=key, value=value))
                else:
                    row.value = value
            enabled_row = PricingConfig.query.filter_by(key='paystack_usd_enabled').first()
            if enabled_row is None:
                db.session.add(PricingConfig(key='paystack_usd_enabled', value=1 if enabled else 0))
            else:
                enabled_row.value = 1 if enabled else 0
            db.session.commit()
            flash('USD subscription pricing saved. USD checkout is ' + ('enabled.' if enabled else 'disabled.'), 'success')
            return redirect(url_for('main.admin_pricing'))

        if request.form.get('pricing_type') == 'subscriptions':
            from services.pricing import DEFAULT_SUBSCRIPTION_PRICING
            submitted_subscriptions = {}
            for key in DEFAULT_SUBSCRIPTION_PRICING:
                raw_value = (request.form.get(key) or '').strip()
                try:
                    naira = float(raw_value)
                except (TypeError, ValueError):
                    naira = None
                if naira is None or not math.isfinite(naira) or not naira.is_integer() or not 1000 <= naira <= 10_000_000:
                    flash(f'{key.replace("_", " ").replace("kobo", "").title()} must be a whole Naira amount between ₦1,000 and ₦10,000,000.', 'danger')
                    return redirect(url_for('main.admin_pricing'))
                submitted_subscriptions[key] = int(naira) * 100
            for tier in ('creator', 'studio', 'director'):
                monthly = submitted_subscriptions[f'{tier}_monthly_kobo']
                annual = submitted_subscriptions[f'{tier}_annual_kobo']
                if annual <= monthly or annual >= monthly * 12:
                    flash(f'{tier.title()} annual pricing must be higher than one month and lower than twelve monthly payments.', 'danger')
                    return redirect(url_for('main.admin_pricing'))
            if len(set(submitted_subscriptions.values())) != len(submitted_subscriptions):
                flash('Each subscription price must be unique to avoid ambiguous payment verification.', 'danger')
                return redirect(url_for('main.admin_pricing'))
            legacy_creator_annual = 11_000_000
            if legacy_creator_annual in submitted_subscriptions.values() and submitted_subscriptions['creator_annual_kobo'] != legacy_creator_annual:
                flash('₦110,000 is reserved for completing older Creator annual checkouts; choose a different price for other plans.', 'danger')
                return redirect(url_for('main.admin_pricing'))
            for key, value in submitted_subscriptions.items():
                row = PricingConfig.query.filter_by(key=key).first()
                if row is None:
                    db.session.add(PricingConfig(key=key, value=value))
                else:
                    row.value = value
            db.session.commit()
            flash('Subscription prices updated. Public pricing and new Paystack checkouts now use these prices.', 'success')
            return redirect(url_for('main.admin_pricing'))

        submitted = {}
        integer_costs = {'cheap_video_cost', 'kling_video_cost', 'image_to_video_cost'}
        for key in DEFAULT_PRICING:
            raw_value = (request.form.get(key) or '').strip()
            try:
                value = float(raw_value)
            except (TypeError, ValueError):
                value = None
            if value is None or not math.isfinite(value) or value <= 0:
                flash(f'{key.replace("_", " ").title()} must be a valid positive number.', 'danger')
                return redirect(url_for('main.admin_pricing'))
            if key in integer_costs and (not value.is_integer() or value > 10000):
                flash(f'{key.replace("_", " ").title()} must be a whole number between 1 and 10,000 credits.', 'danger')
                return redirect(url_for('main.admin_pricing'))
            if key == 'kling_credits_per_second' and value > 100:
                flash('Kling credits per second must be between 0 and 100.', 'danger')
                return redirect(url_for('main.admin_pricing'))
            submitted[key] = int(value) if key in integer_costs else value
        for key, value in submitted.items():
            row = PricingConfig.query.filter_by(key=key).first()
            if not row:
                db.session.add(PricingConfig(key=key, value=value))
            else:
                row.value = value
        db.session.commit()
        flash('Generation credit pricing updated.', 'success')
    pricing = {}
    for key, default in DEFAULT_PRICING.items():
        row = PricingConfig.query.filter_by(key=key).first()
        pricing[key] = row.value if row else default
    fal_cost_per_credit = {
        'cheap_video': estimate_fal_video_cost('fal-ai/ltx-video') / pricing['cheap_video_cost'],
        'kling_video': estimate_fal_video_cost('fal-ai/kling-video/v1/standard/text-to-video', '5') / pricing['kling_video_cost'],
        'image_to_video': estimate_fal_image_to_video_cost('5') / pricing['image_to_video_cost'],
    }
    from services.pricing import (
        get_subscription_pricing, get_usd_subscription_pricing,
        is_paystack_usd_enabled,
    )
    subscription_pricing = {
        key: value // 100
        for key, value in get_subscription_pricing().items()
    }
    usd_subscription_pricing = {
        key: f'{value / 100:.2f}'
        for key, value in get_usd_subscription_pricing().items()
    }
    return render_template(
        'main/admin_pricing.html',
        pricing=pricing,
        fal_cost_per_credit=fal_cost_per_credit,
        subscription_pricing=subscription_pricing,
        usd_subscription_pricing=usd_subscription_pricing,
        paystack_usd_enabled=is_paystack_usd_enabled(),
    )


def _admin_csv(filename, headers, rows):
    from flask import Response, stream_with_context
    import csv
    import io

    def generate_rows():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(headers)
        yield buffer.getvalue()
        for row in rows:
            buffer.seek(0)
            buffer.truncate(0)
            writer.writerow(row)
            yield buffer.getvalue()

    return Response(
        stream_with_context(generate_rows()),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@main.route('/admin/export/users.csv')
@admin_required
def export_users_csv():
    return _admin_csv('users.csv', ['id', 'username', 'email', 'plan', 'credits', 'signup_at', 'created_at'], (
        (user.id, user.username, user.email, user.plan, user.credits, (user.signup_at or user.created_at).isoformat() if (user.signup_at or user.created_at) else '', user.created_at.isoformat() if user.created_at else '')
        for user in User.query.order_by(User.id).yield_per(500)
    ))


@main.route('/admin/export/payments.csv')
@admin_required
def export_payments_csv():
    return _admin_csv('payments.csv', ['id', 'user_id', 'reference', 'amount_kobo', 'plan', 'created_at'], (
        (payment.id, payment.user_id, payment.reference, payment.amount, payment.plan, payment.created_at.isoformat() if payment.created_at else '')
        for payment in Payment.query.order_by(Payment.id).yield_per(500)
    ))


@main.route('/admin/export/generations.csv')
@admin_required
def export_generations_csv():
    return _admin_csv('generations.csv', ['id', 'user_id', 'type', 'status', 'credit_cost', 'fal_cost_usd', 'created_at'], (
        (generation.id, generation.user_id, generation.generation_type, generation.status, generation.credit_cost, generation.fal_cost_usd, generation.created_at.isoformat() if generation.created_at else '')
        for generation in Generation.query.order_by(Generation.id).yield_per(500)
    ))


@main.route('/admin/downgrade/<int:user_id>', methods=['POST'])
@admin_required
@limiter.exempt
def downgrade_user(user_id):
    user = db.session.get(User, user_id)
    if user:
        if is_admin_user(user):
            flash('Admin accounts cannot be downgraded here.', 'danger')
            return redirect(url_for('main.admin'))
        user.plan = 'free'
        previous_credits = user.credits or 0
        user.credits = 10
        from models import CreditLedger
        if previous_credits != 10:
            db.session.add(CreditLedger(user_id=user.id, delta=10 - previous_credits, reason='Admin downgrade credit adjustment'))
        db.session.commit()
        flash(f'{user.username} downgraded to Free!', 'warning')
    return redirect(url_for('main.admin'))


@main.route('/admin/ban/<int:user_id>', methods=['POST'])
@admin_required
@limiter.exempt
def ban_user(user_id):
    user = db.session.get(User, user_id)
    if user:
        if user.id == current_user.id or is_admin_user(user):
            flash('You cannot ban an admin account or yourself.', 'danger')
            return redirect(url_for('main.admin'))
        user.plan = 'banned'
        previous_credits = user.credits or 0
        user.credits = 0
        from models import CreditLedger
        if previous_credits:
            db.session.add(CreditLedger(user_id=user.id, delta=-previous_credits, reason='Admin ban credit removal'))
        db.session.commit()
        flash(f'{user.username} has been banned!', 'warning')
    return redirect(url_for('main.admin'))


@main.route('/admin/delete/<int:user_id>', methods=['POST'])
@admin_required
@limiter.exempt
def delete_user(user_id):
    user = db.session.get(User, user_id)
    if user:
        if user.id == current_user.id or is_admin_user(user):
            flash('You cannot delete an admin account or yourself.', 'danger')
            return redirect(url_for('main.admin'))
        from models import Referral
        Referral.query.filter((Referral.referrer_id == user_id) | (Referral.referred_id == user_id)).delete()
        Generation.query.filter_by(user_id=user_id).delete()
        db.session.delete(user)
        db.session.commit()
        flash(f'User deleted successfully!', 'danger')
    return redirect(url_for('main.admin'))


# ---------- Payments ----------
import requests as http_requests

@main.route('/upgrade')
def upgrade():
    from services.pricing import get_subscription_pricing, get_usd_subscription_pricing, is_paystack_usd_enabled
    prices = get_subscription_pricing()
    usd_prices = get_usd_subscription_pricing()
    usd_enabled = is_paystack_usd_enabled() and all(usd_prices.values())
    currency = (request.args.get('currency') or 'NGN').upper()
    if currency not in {'NGN', 'USD'} or (currency == 'USD' and not usd_enabled):
        currency = 'NGN'
    subscription_prices = {key: value // 100 for key, value in prices.items()}
    display_prices = {}
    for tier in ('creator', 'studio', 'director'):
        for cycle in ('monthly', 'annual'):
            if currency == 'USD':
                cents = usd_prices[f'{tier}_{cycle}_usd_cents']
                display_prices[f'{tier}_{cycle}'] = f'{cents / 100:,.2f}'
            else:
                naira = subscription_prices[f'{tier}_{cycle}_kobo']
                display_prices[f'{tier}_{cycle}'] = f'{naira:,.0f}'
        if currency == 'USD':
            savings = usd_prices[f'{tier}_monthly_usd_cents'] * 12 - usd_prices[f'{tier}_annual_usd_cents']
            display_prices[f'{tier}_savings'] = f'{savings / 100:,.2f}'
        else:
            savings = prices[f'{tier}_monthly_kobo'] * 12 - prices[f'{tier}_annual_kobo']
            display_prices[f'{tier}_savings'] = f'{savings / 100:,.0f}'
    return render_template(
        'main/upgrade.html',
        paystack_public_key=os.environ.get('PAYSTACK_PUBLIC_KEY'),
        subscription_prices=subscription_prices,
        display_prices=display_prices,
        usd_subscription_prices=usd_prices,
        usd_enabled=usd_enabled,
        currency=currency,
        currency_symbol=("$" if currency == 'USD' else '₦'),
    )


def _initialize_paystack_payment(amount, metadata_extra=None, currency='NGN'):
    from services.pricing import is_paystack_usd_enabled
    currency = (currency or 'NGN').upper()
    if currency not in {'NGN', 'USD'} or (currency == 'USD' and not is_paystack_usd_enabled()):
        flash('This payment currency is not currently available.', 'warning')
        return redirect(url_for('main.upgrade'))
    headers = {
        'Authorization': f"Bearer {os.environ.get('PAYSTACK_SECRET_KEY')}",
        'Content-Type': 'application/json'
    }
    metadata = {'user_id': current_user.id, 'username': current_user.username, 'currency': currency}
    if metadata_extra:
        metadata.update(metadata_extra)
    data = {
        'email': current_user.email,
        'amount': amount,
        'currency': currency,
        'callback_url': url_for('main.payment_callback', _external=True),
        'metadata': metadata,
    }
    try:
        response = http_requests.post('https://api.paystack.co/transaction/initialize', headers=headers, json=data, timeout=10)
        result = response.json()
    except (http_requests.RequestException, ValueError):
        logger.exception('Paystack checkout initialization failed')
        flash('We could not start checkout. Please try again.', 'danger')
        return redirect(url_for('main.upgrade', currency=currency))
    if result.get('status') and result.get('data', {}).get('authorization_url'):
        return redirect(result['data']['authorization_url'])
    flash('Payment initialization failed. Please try again.', 'danger')
    return redirect(url_for('main.upgrade', currency=currency))


def _start_subscription_checkout(tier, annual=False):
    from services.pricing import get_subscription_pricing, get_usd_subscription_pricing, is_paystack_usd_enabled
    currency = (request.form.get('currency') or 'NGN').upper()
    if currency not in {'NGN', 'USD'}:
        abort(400)
    if currency == 'USD':
        usd_prices = get_usd_subscription_pricing()
        if not is_paystack_usd_enabled() or not all(usd_prices.values()):
            flash('USD checkout is not currently available.', 'warning')
            return redirect(url_for('main.upgrade'))
        amount = usd_prices[f"{tier}_{'annual' if annual else 'monthly'}_usd_cents"]
    else:
        prices = get_subscription_pricing()
        amount = prices[f"{tier}_{'annual' if annual else 'monthly'}_kobo"]
    if not isinstance(amount, int) or amount <= 0:
        flash('This subscription price is not configured.', 'warning')
        return redirect(url_for('main.upgrade', currency=currency))
    return _initialize_paystack_payment(
        amount,
        {'plan': tier, 'billing_cycle': 'annual' if annual else 'monthly'},
        currency=currency,
    )


@main.route('/payment/initialize', methods=['POST'])
@login_required
def initialize_payment():
    return _start_subscription_checkout('creator')


@main.route('/payment/initialize/annual', methods=['POST'])
@login_required
def initialize_payment_annual():
    return _start_subscription_checkout('creator', annual=True)


@main.route('/payment/initialize/studio', methods=['POST'])
@login_required
def initialize_payment_studio():
    return _start_subscription_checkout('studio')


@main.route('/payment/initialize/studio/annual', methods=['POST'])
@login_required
def initialize_payment_studio_annual():
    return _start_subscription_checkout('studio', annual=True)


@main.route('/payment/initialize/director', methods=['POST'])
@login_required
def initialize_payment_director():
    return _start_subscription_checkout('director')


@main.route('/payment/initialize/director/annual', methods=['POST'])
@login_required
def initialize_payment_director_annual():
    return _start_subscription_checkout('director', annual=True)

@main.route('/payment/callback')
@login_required
def payment_callback():
    reference = request.args.get('reference')
    if not reference:
        flash('Payment reference not found!', 'danger')
        return redirect(url_for('main.upgrade'))

    headers = {"Authorization": f"Bearer {os.environ.get('PAYSTACK_SECRET_KEY')}"}
    response = http_requests.get(
        f"https://api.paystack.co/transaction/verify/{reference}",
        headers=headers, timeout=10
    )
    result = response.json()
    data = result.get('data', {}) if result.get('status') else {}
    amount = data.get('amount')
    currency = (data.get('currency') or '').upper()
    metadata = data.get('metadata') or {}
    metadata_currency = (metadata.get('currency') or 'NGN').upper()

    # Verify status, owner, currency and exact configured amount before granting credits.
    from services.pricing import get_subscription_payment_details
    payment_details = get_subscription_payment_details(amount, currency)
    verified = (
        result.get('status')
        and data.get('status') == 'success'
        and currency in {'NGN', 'USD'}
        and metadata_currency == currency
        and data.get('customer', {}).get('email', '').strip().lower() == current_user.email.strip().lower()
        and str(metadata.get('user_id')) == str(current_user.id)
        and payment_details is not None
    )

    if not verified:
        flash('Payment verification failed!', 'danger')
        return redirect(url_for('main.upgrade'))

    # Idempotency: each Paystack reference may grant credits exactly once.
    # Without this, revisiting an old successful callback URL would refill
    # credits for free (Paystack keeps returning "success" for the reference).
    if Payment.query.filter_by(reference=reference).first():
        flash('This payment has already been applied. ⭐', 'info')
        return redirect(url_for('main.dashboard'))

    # Tier and credits are resolved from the same configurable price table
    # used by checkout and the public pricing pages.
    new_plan, grant, is_annual = payment_details
    current_user.plan = new_plan
    current_user.credits = (current_user.credits or 0) + grant
    from models import CreditLedger
    db.session.add(CreditLedger(user_id=current_user.id, delta=grant, reason=f'Paystack {new_plan} {"annual" if is_annual else "monthly"} grant'))
    db.session.add(Payment(
        user_id=current_user.id,
        reference=reference,
        amount=amount,
        currency=currency,
        plan='annual' if is_annual else 'monthly'
    ))

    try:
        db.session.commit()
    except IntegrityError:
        # Reference was recorded concurrently (e.g. the webhook beat us to it).
        db.session.rollback()
        flash('This payment has already been applied. ⭐', 'info')
        return redirect(url_for('main.dashboard'))

    try:
        from services.email import send_pro_upgrade_email
        send_pro_upgrade_email(current_user.email, current_user.username)
    except Exception as e:
        print(f"Email error: {e}")
    flash(f'Payment successful! Welcome to {new_plan.title()}! ⭐', 'success')
    return redirect(url_for('main.dashboard'))


# ---------- Downloads with ad gate ----------
@main.route('/download/<int:generation_id>')
@login_required
def download_video(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)

    if not generation.video_url:
        flash('Video not available.', 'danger')
        return redirect(url_for('main.history'))

    if current_user.plan == 'pro':
        return redirect(url_for('main.download_video_file', generation_id=generation.id))

    if not generation.ad_watched:
        return redirect(url_for('main.watch_ad', generation_id=generation.id))

    return redirect(url_for('main.download_video_file', generation_id=generation.id))


@main.route('/watch-ad/<int:generation_id>')
@login_required
def watch_ad(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)

    # Set a session token to prove the user actually visited the ad page
    session[f'ad_started_{generation.id}'] = True
    return render_template('main/watch_ad.html', generation=generation)


@main.route('/unlock-download/<int:generation_id>', methods=['POST'])
@login_required
def unlock_download(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)

    # Pro users should not be here; redirect them directly to download
    if current_user.plan == 'pro':
        return redirect(url_for('main.download_video', generation_id=generation.id))

    # Verify the user came from the ad page
    if not session.pop(f'ad_started_{generation.id}', None):
        abort(403)

    generation.ad_watched = True
    db.session.commit()
    return redirect(url_for('main.download_video_file', generation_id=generation.id))


# ---------- Saved prompts, referrals, contact, docs ----------
@main.route('/save-prompt', methods=['POST'])
@login_required
def save_prompt():
    data = request.get_json(silent=True) or {}
    ok_orig, original = validate_clean_text(data.get('original'), field_name='Original prompt', required=True, max_length=4000)
    ok_ref, refined = validate_clean_text(data.get('refined'), field_name='Refined prompt', max_length=4000)
    if not ok_orig:
        return jsonify({"success": False, "error": original}), 400
    if not ok_ref:
        return jsonify({"success": False, "error": refined}), 400
    prompt_type = (data.get('type') or 'video').strip().lower()
    if prompt_type not in {'video', 'image', 'voice', 'animate'}:
        prompt_type = 'video'
    style = (data.get('style') or 'cinematic').strip().lower()[:50]
    saved = SavedPrompt(
        user_id=current_user.id,
        original_prompt=original,
        refined_prompt=refined or original,
        prompt_type=prompt_type,
        style=style
    )
    db.session.add(saved)
    db.session.commit()
    return jsonify({"success": True, "message": "Prompt saved!"})


@main.route('/saved-prompts')
@login_required
def saved_prompts():
    prompts = SavedPrompt.query.filter_by(
        user_id=current_user.id
    ).order_by(SavedPrompt.created_at.desc()).all()
    return render_template('main/saved_prompts.html', prompts=prompts)


@main.route('/referral')
@login_required
def referral():
    referral = Referral.query.filter_by(
        referrer_id=current_user.id, is_used=False
    ).first()
    if not referral:
        referral = Referral(
            referrer_id=current_user.id,
            referral_code=generate_referral_code()
        )
        db.session.add(referral)
        db.session.commit()

    referral_link = url_for('auth.register', ref=referral.referral_code, _external=True)

    # Get all successful referrals
    used_referrals = Referral.query.filter_by(
        referrer_id=current_user.id,
        is_used=True
    ).all()

    # Get referred users
    referred_users = []
    for r in used_referrals:
        if r.referred_id:
            from models import User
            user = User.query.get(r.referred_id)
            if user:
                referred_users.append({
                    "username": user.username,
                    "joined": user.created_at.strftime('%b %d, %Y'),
                    "plan": user.plan
                })

    total_referrals = len(used_referrals)
    videos_earned = total_referrals

    return render_template('main/referral.html',
        referral_link=referral_link,
        referral_code=referral.referral_code,
        referred_users=referred_users,
        total_referrals=total_referrals,
        videos_earned=videos_earned
    )


@main.route('/contact', methods=['GET', 'POST'])
@limiter.limit("10 per hour", methods=["POST"])
def contact():
    if request.method == 'POST':
        ok_name, name = validate_clean_text(request.form.get('name'), field_name='Name', required=True, max_length=120)
        ok_email, email = validate_email_input(request.form.get('email'), required=True)
        ok_msg, message = validate_clean_text(request.form.get('message'), field_name='Message', required=True, max_length=2000)
        if not ok_name:
            flash(name, 'danger')
            return redirect(url_for('main.contact'))
        if not ok_email:
            flash(email, 'danger')
            return redirect(url_for('main.contact'))
        if not ok_msg:
            flash(message, 'danger')
            return redirect(url_for('main.contact'))
        try:
            from services.email import send_contact_email
            send_contact_email(name, email, message)
            flash('Message sent successfully!', 'success')
        except Exception as e:
            logger.warning("Contact email error: %s", redact_sensitive_data(str(e)))
            flash('Message received! We will get back to you soon.', 'success')
        return redirect(url_for('main.contact'))
    return render_template('main/contact.html')


@main.route('/feedback', methods=['GET', 'POST'])
@limiter.limit("15 per hour", methods=["POST"])
def feedback():
    if request.method == 'POST':
        raw_rating = request.form.get('rating')
        try:
            rating_int = int(raw_rating)
            if not 1 <= rating_int <= 5:
                raise ValueError()
            rating = str(rating_int)
        except (TypeError, ValueError):
            flash('Please choose a rating between 1 and 5.', 'danger')
            return redirect(url_for('main.feedback'))
        ok_fb, feedback_text = validate_clean_text(request.form.get('feedback'), field_name='Feedback', required=True, max_length=2000)
        ok_feat, feature = validate_clean_text(request.form.get('feature'), field_name='Feature', max_length=120)
        if not ok_fb:
            flash(feedback_text, 'danger')
            return redirect(url_for('main.feedback'))
        if not ok_feat:
            flash(feature, 'danger')
            return redirect(url_for('main.feedback'))
        try:
            from services.email import send_feedback_email
            send_feedback_email(
                current_user.email if current_user.is_authenticated else 'Anonymous',
                rating, feedback_text, feature
            )
            flash('Thank you for your feedback! 🙏', 'success')
        except Exception as e:
            logger.warning("Feedback email error: %s", redact_sensitive_data(str(e)))
            flash('Thank you for your feedback! 🙏', 'success')
        return redirect(url_for('main.feedback'))
    return render_template('main/feedback.html')


@main.route('/docs')
def docs():
    from services.pricing import get_subscription_pricing
    prices = get_subscription_pricing()
    subscription_prices = {key: value // 100 for key, value in prices.items()}
    return render_template('main/docs.html', subscription_prices=subscription_prices)


@main.route('/blog')
def blog():
    from services.blog import get_all_posts
    return render_template('main/blog.html', posts=get_all_posts())


@main.route('/blog/<slug>')
def blog_post(slug):

    if not slug or slug.strip().lower() == 'null':
        return redirect(url_for('main.blog'))
    from services.blog import get_post
    post = get_post(slug)
    if not post:
        abort(404)
    return render_template('main/blog_post.html', post=post)


# ---------- Blog draft review (admin only) ----------

@main.route('/admin/blog')
@admin_required
def admin_blog():
    from services.blog import get_drafts, get_all_posts
    return render_template(
        'main/blog_admin.html',
        drafts=get_drafts(),
        published=get_all_posts(),
    )


@main.route('/admin/blog/publish/<int:post_id>', methods=['POST'])
@admin_required
def admin_blog_publish(post_id):
    from services.blog import get_post_by_id, publish_post
    post = get_post_by_id(post_id)
    if not post:
        abort(404)
    publish_post(post)
    flash(f'Published "{post.title}" — it is now live on the blog.', 'success')

    # Fire the content distribution GitHub Action asynchronously so the admin
    # doesn't wait. One failure here (e.g. no token configured) is non-fatal —
    # the manual workflow_dispatch is always available as a fallback.
    _trigger_distribution_async(f"https://afrigen.com.ng/blog/{post.slug}")

    return redirect(url_for('main.admin_blog'))


@main.route('/admin/blog/edit/<int:post_id>', methods=['GET', 'POST'])
@admin_required
def admin_blog_edit(post_id):
    from services.blog import get_post_by_id, update_post
    post = get_post_by_id(post_id)
    if not post:
        abort(404)
    if request.method == 'POST':
        ok_title, title = validate_clean_text(request.form.get('title'), field_name='Title', required=True, max_length=300)
        ok_desc, description = validate_clean_text(request.form.get('description'), field_name='Description', max_length=320)
        ok_body, body = validate_safe_html(request.form.get('body'), field_name='Body', required=True, max_length=200000)
        ok_tag, tag = validate_clean_text(request.form.get('tag'), field_name='Tag', max_length=60)
        ok_read, read_time = validate_clean_text(request.form.get('read_time'), field_name='Read time', max_length=40)
        for valid, err in ((ok_title, title), (ok_desc, description), (ok_body, body), (ok_tag, tag), (ok_read, read_time)):
            if not valid:
                flash(err, 'danger')
                return render_template('main/blog_edit.html', post=post)
        update_post(
            post,
            title=title,
            description=description,
            body=body,
            tag=tag,
            read_time=read_time,
        )
        flash(f'Saved changes to "{post.title}".', 'success')
        return redirect(url_for('main.admin_blog'))
    return render_template('main/blog_edit.html', post=post)


@main.route('/admin/blog/discard/<int:post_id>', methods=['POST'])
@admin_required
def admin_blog_discard(post_id):
    from services.blog import get_post_by_id, discard_post
    post = get_post_by_id(post_id)
    if not post:
        abort(404)
    title = post.title
    discard_post(post)
    flash(f'Discarded draft "{title}".', 'warning')
    return redirect(url_for('main.admin_blog'))


# ---------- Content Distribution (admin only) ----------

@main.route('/admin/distribution')
@admin_required
def admin_distribution():
    """Distribution dashboard — all runs + per-post status."""
    from services.distribution import get_all_runs
    from services.blog import get_all_posts
    runs = get_all_runs(limit=30)
    published = get_all_posts()
    return render_template(
        'main/distribution.html',
        runs=runs,
        published=published,
    )


@main.route('/admin/distribution/trigger/<int:post_id>', methods=['POST'])
@admin_required
def admin_distribution_trigger(post_id):
    """Trigger distribution for a published blog post. Returns JSON for the
    async frontend flow (button → spinner → results)."""
    from services.distribution import trigger_distribution
    try:
        run_id = trigger_distribution(post_id)
        return jsonify({"ok": True, "run_id": run_id})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        current_app.logger.exception("Distribution trigger failed")
        return jsonify({"ok": False, "error": "Distribution trigger failed."}), 500


@main.route('/admin/distribution/run/<int:run_id>')
@admin_required
def admin_distribution_run(run_id):
    """AJAX endpoint: return a single run's status as JSON (polled by the UI)."""
    from services.distribution import get_run
    run = get_run(run_id)
    if not run:
        abort(404)
    post = run.blog_post
    results = []
    for r in run.results:
        results.append({
            "platform": r.platform,
            "ok": r.ok,
            "error": r.error,
            "post_url": r.post_url,
        })
    return jsonify({
        "ok": True,
        "run": {
            "id": run.id,
            "status": run.status,
            "total_platforms": run.total_platforms,
            "success_count": run.success_count,
            "fail_count": run.fail_count,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "post": {
                "id": post.id,
                "title": post.title,
                "slug": post.slug,
                "url": f"https://afrigen.com.ng/blog/{post.slug}",
            } if post else None,
            "results": results,
        },
    })


@main.route('/admin/distribution/retry/<int:run_id>/<platform>', methods=['POST'])
@admin_required
def admin_distribution_retry(run_id, platform):
    """Retry a single failed platform within a run."""
    from services.distribution import retry_platform
    try:
        ok = retry_platform(run_id, platform)
        return jsonify({
            "ok": ok,
            "error": None if ok else "Publishing failed again. Check the platform error shown in this run.",
        })
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        current_app.logger.exception("Distribution retry failed")
        return jsonify({"ok": False, "error": "Distribution retry failed."}), 500


# ---------- Analytics ----------
@main.route('/analytics')
@login_required
def analytics():
    from sqlalchemy import func
    from datetime import datetime, timedelta

    total = Generation.query.filter(
        Generation.user_id == current_user.id,
        Generation.status.in_(['completed', 'failed'])
    ).count()

    completed = Generation.query.filter_by(
        user_id=current_user.id, status='completed'
    ).count()

    failed = Generation.query.filter_by(
        user_id=current_user.id, status='failed'
    ).count()

    videos = Generation.query.filter(
        Generation.user_id == current_user.id,
        Generation.status == 'completed',
        Generation.image_url == None
    ).count()

    images = Generation.query.filter(
        Generation.user_id == current_user.id,
        Generation.status == 'completed',
        Generation.generation_type == 'image',
        Generation.image_url != None,
        Generation.video_url == None
    ).count()

    # Last 7 days activity
    seven_days = []
    for i in range(6, -1, -1):
        day = date.today() - timedelta(days=i)
        count = Generation.query.filter(
            Generation.user_id == current_user.id,
            Generation.status.in_(['completed', 'failed']),
            func.date(Generation.created_at) == day
        ).count()
        seven_days.append({"day": day.strftime('%a'), "count": count})

    return render_template('main/analytics.html',
        total=total,
        completed=completed,
        failed=failed,
        videos=videos,
        images=images,
        success_rate=round((completed / total * 100) if total > 0 else 0),
        seven_days=seven_days,
        style_map={}
    )


@main.route('/terms')
def terms():
    return render_template('main/terms.html')

@main.route('/privacy')
def privacy():
    return render_template('main/privacy.html')

@main.route('/founder')
def founder():
    return render_template('main/founder.html')


def _trigger_distribution_async(blog_url: str):
    """Fire the GitHub Actions content distribution workflow via repository_dispatch.

    This runs in a background thread so the admin's publish flow returns
    immediately.  If the token isn't configured or GitHub is unreachable, the
    failure is logged but never surfaced to the admin — the manual
    workflow_dispatch is always available as a fallback.
    """
    import threading
    import requests as req

    token = os.environ.get("GITHUB_DISPATCH_TOKEN", "")
    if not token:
        print("[distribute] GITHUB_DISPATCH_TOKEN not set — skipping automatic trigger.")
        return

    def _fire():
        try:
            resp = req.post(
                "https://api.github.com/repos/Al-ameenolanrewaju/Afrigen/dispatches",
                json={
                    "event_type": "distribute_blog",
                    "client_payload": {"blog_url": blog_url},
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                timeout=10,
            )
            if resp.status_code == 204:
                print(f"[distribute] ✅ workflow triggered for {blog_url}")
            else:
                print(f"[distribute] ⚠️ GitHub dispatch returned {resp.status_code}: {resp.text}")
        except Exception as e:
            print(f"[distribute] ⚠️ GitHub dispatch failed (non-fatal): {e}")

    threading.Thread(target=_fire, daemon=True).start()


# ---------- Cron endpoints (key-protected) ----------


@main.route('/f3dd6d35491e4a168ba565d6e14ccffc.txt')
def indexnow_key():
    return 'f3dd6d35491e4a168ba565d6e14ccffc', 200, {'Content-Type': 'text/plain'}


def submit_to_indexnow(urls):
    payload = {
        "host": "afrigen.com.ng",
        "key": "f3dd6d35491e4a168ba565d6e14ccffc",
        "keyLocation": "https://afrigen.com.ng/f3dd6d35491e4a168ba565d6e14ccffc.txt",
        "urlList": urls
    }
    http_requests.post(
        "https://api.indexnow.org/indexnow",
        json=payload
    )

@main.route('/payment/webhook', methods=['POST'])
@csrf.exempt
def payment_webhook():
    import hmac
    import hashlib

    paystack_secret = (os.environ.get('PAYSTACK_SECRET_KEY') or '').strip()
    signature = (request.headers.get('x-paystack-signature') or '').strip()
    body = request.get_data()
    raw_body = body.decode('utf-8', errors='replace')
    from services.alerts import alert_once, clear_alert
    from services.webhook_tasks import enqueue_webhook_task, write_paystack_log

    def queue_log(outcome, verified):
        enqueue_webhook_task(
            lambda: write_paystack_log(raw_body, verified, outcome)
        )

    if not paystack_secret or not signature:
        queue_log('signature_failed', False)
        return '', 400

    expected = hmac.new(
        paystack_secret.encode('utf-8'),
        body,
        hashlib.sha512
    ).hexdigest()

    if not hmac.compare_digest(signature, expected):
        queue_log('signature_failed', False)
        enqueue_webhook_task(
            lambda: alert_once(
                'paystack-signature',
                'Paystack webhook signature failure',
                'A Paystack webhook was rejected because its signature did not verify.',
            )
        )
        return '', 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        queue_log('invalid_payload', True)
        return '', 400

    enqueue_webhook_task(lambda: clear_alert('paystack-signature'))
    from services.pricing import get_subscription_payment_details
    outcome = 'ignored'
    try:
        if data.get('event') == 'charge.success':
            charge = data.get('data', {})
            reference = charge.get('reference')
            user_id = (charge.get('metadata') or {}).get('user_id')
            amount = charge.get('amount')
            currency = (charge.get('currency') or '').upper()
            metadata_currency = ((charge.get('metadata') or {}).get('currency') or 'NGN').upper()
            customer_email = (charge.get('customer') or {}).get('email') or ''
            user = User.query.get(user_id) if user_id else None
            payment_details = get_subscription_payment_details(amount, currency)

            if (
                user
                and reference
                and charge.get('status') == 'success'
                and currency in {'NGN', 'USD'}
                and metadata_currency == currency
                and customer_email.strip().lower() == user.email.strip().lower()
                and payment_details is not None
                and not Payment.query.filter_by(reference=reference).first()
            ):
                new_plan, grant, is_annual = payment_details
                user.plan = new_plan
                user.credits = (user.credits or 0) + grant
                from models import CreditLedger
                db.session.add(CreditLedger(
                    user_id=user.id,
                    delta=grant,
                    reason=f'Paystack webhook {new_plan} {"annual" if is_annual else "monthly"} grant',
                ))
                db.session.add(Payment(
                    user_id=user.id,
                    reference=reference,
                    amount=amount,
                    currency=currency,
                    plan='annual' if is_annual else 'monthly'
                ))
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    outcome = 'duplicate_payment'
                else:
                    outcome = 'payment_applied'
                    try:
                        from services.email import send_pro_upgrade_email
                        send_pro_upgrade_email(user.email, user.username)
                    except Exception as e:
                        print(f"Email error: {e}")
    except Exception as exc:
        db.session.rollback()
        print(f"Paystack webhook processing error: {exc}")
        outcome = 'processing_error'
        queue_log(outcome, True)
        try:
            from services.admin_telegram_notifications import notify_admin_event
            notify_admin_event(
                "PAYMENT WEBHOOK ERROR",
                "Paystack webhook processing failed",
                {
                    "Event": data.get("event"),
                    "Outcome": outcome,
                    "Error type": type(exc).__name__,
                },
            )
        except Exception as alert_exc:
            current_app.logger.warning(
                "Could not queue Telegram payment alert: %s",
                type(alert_exc).__name__,
            )
        return '', 500

    queue_log(outcome, True)
    return '', 200

@main.route('/fal/webhook', methods=['POST'])
@csrf.exempt
def fal_webhook():
    client_request_id = request.args.get('client_request_id', '')
    supplied_token = request.args.get('token', '')
    try:
        expected_token = _fal_webhook_token(client_request_id)
    except RuntimeError:
        return '', 503
    if not client_request_id or not supplied_token or not hmac.compare_digest(
        supplied_token,
        expected_token,
    ):
        return '', 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return '', 400
    print(f"FAL WEBHOOK RECEIVED webhook_request_id={data.get('request_id')} status={data.get('status')}")

    request_id = data.get('request_id')
    if not request_id:
        return '', 400

    generation = Generation.query.filter_by(fal_request_id=request_id).with_for_update().first()
    if not generation:
        print(f"GENERATION webhook_request_id={request_id} status=unknown_generation")
        return '', 404

    if data.get('status') == 'ERROR':
        if generation.status in ('failed', 'completed'):
            return '', 200
        generation.status = 'failed'
        user = db.session.get(User, generation.user_id)
        if user:
            refund_video(
                user,
                generation.credit_cost,
                reason=(
                    "Image-to-video generation refund"
                    if generation.generation_type == "image"
                    else "Video generation refund"
                ),
            )
        generation.refund_applied = True
        db.session.commit()
        # The transactional outbox reports the failed Generation and its refund.
        return '', 200

    video_url = None
    if data.get('payload') and data['payload'].get('video'):
        video_url = data['payload']['video'].get('url')

    if video_url:
        # Idempotency: fal retries the webhook if it thinks the first call
        # failed (e.g. a slow response). Don't re-charge credits or resend the
        # email if we've already processed this completion.
        if generation.status == 'completed':
            return '', 200

        # A timeout worker may have refunded this generation before Fal sent a
        # late success webhook. Restore the charge before completing it.
        user = db.session.get(User, generation.user_id)
        if generation.status == 'failed' and user:
            if user.plan == 'free':
                user.monthly_videos_used = (user.monthly_videos_used or 0) + 1
            elif is_paid_plan(user.plan):
                if generation.generation_type == "image":
                    user.credits = max(0, (user.credits or 0) - generation.credit_cost)
                    from services.credits import record_credit_change
                    record_credit_change(
                        user,
                        -generation.credit_cost,
                        "Image-to-video generation",
                    )
                else:
                    charge_video(user, generation.credit_cost)

        generation.video_url = video_url
        generation.status = 'completed'
        from services.generation_notifications import notify_generation_ready
        notify_generation_ready(generation)
        print(f"GENERATION webhook_request_id={request_id} status=completed")

        # Check if user needs low credit warning
        user = db.session.get(User, generation.user_id)
        if user:
            if user.plan == 'pro' and user.credits <= 5:
                try:
                    from services.email import send_credits_low_email
                    send_credits_low_email(user.email, user.username, user.credits)
                except Exception as e:
                    print(f"Email error: {e}")

        # Persist completion + credit charge BEFORE the slow voiceover/merge
        # step, so a webhook retry hits the idempotency guard above instead of
        # double-charging. The video is marked ready against the raw URL first.
        db.session.commit()

        # Voiceover + merge: best-effort and slower (script + TTS + ffmpeg), and
        # only run after the video actually succeeded, so we never pay for it on
        # a failed generation. When it works, the narration is baked into the
        # video and generation.video_url is upgraded to the merged clip; on any
        # failure we keep the raw (silent) video as a valid fallback.
        if generation.wants_voiceover and not generation.audio_url:
            try:
                vo_script = generate_video_script(
                    generation.original_prompt,
                    visual_prompt=generation.refined_prompt or generation.original_prompt,
                )
                audio_url = generate_voiceover(vo_script)
                generation.audio_url = audio_url
                if audio_url:
                    merged = merge_audio_into_video(video_url, audio_url)
                    if merged:
                        generation.video_url = merged
                db.session.commit()
            except Exception as e:
                print("VOICEOVER ERROR:", str(e))

        # Burn any requested on-screen words onto the final clip (after voiceover
        # merge, so the caption sits on top of the delivered video). Best-effort:
        # add_text_overlay returns the unchanged URL on any failure.
        try:
            on_screen = extract_on_screen_text(generation.original_prompt)
            if on_screen:
                captioned = add_text_overlay(generation.video_url, on_screen)
                if captioned and captioned != generation.video_url:
                    generation.video_url = captioned
                    db.session.commit()
        except Exception as e:
            print("TEXT OVERLAY ERROR:", str(e))

        # Apply branding watermark for free tier users
        if user and not is_paid_plan(user.plan):
            try:
                from services.video import add_watermark_to_video
                watermarked = add_watermark_to_video(generation.video_url)
                if watermarked and watermarked != generation.video_url:
                    generation.video_url = watermarked
                    db.session.commit()
            except Exception as e:
                print("WATERMARK ERROR:", str(e))

        # Email last, linking the final (merged, when available) video. Videos
        # without voiceover skip the block above, so their email still goes
        # out promptly.
        try:
            email_sent = _send_generation_ready_email(user, generation, "video")
            print(f"EMAIL webhook_request_id={request_id} type=video_ready status={'sent' if email_sent else 'failed'}")
        except Exception as e:
            print(f"EMAIL webhook_request_id={request_id} type=video_ready status=error error={e}")
    else:
        if generation.status in ('failed', 'completed'):
            return '', 200

        generation.status = 'failed'
        user = db.session.get(User, generation.user_id)
        if user:
            refund_video(user, generation.credit_cost)
        generation.refund_applied = True
        db.session.commit()

    return '', 200


@main.route('/admin/paystack-webhooks')
@admin_required
def admin_paystack_webhooks():
    from models import PaystackWebhookLog
    verified = request.args.get('verified')
    query = PaystackWebhookLog.query
    if verified in {'true', 'false'}:
        query = query.filter_by(signature_verified=(verified == 'true'))
    webhook_logs = query.order_by(PaystackWebhookLog.created_at.desc()).limit(200).all()
    return render_template('main/admin_paystack_webhooks.html', webhook_logs=webhook_logs)



# ---------- Social Media Campaign Centre ----------

_MARKETING_CAMPAIGN_PREFIX = "__AFRIGEN_MARKETING_CAMPAIGN_V1__\\n"
_MARKETING_PLATFORMS = ("telegram", "facebook", "instagram", "linkedin", "devto")


def _marketing_campaign_payload(campaign):
    raw = campaign.html_body or ""
    if raw.startswith(_MARKETING_CAMPAIGN_PREFIX):
        try:
            payload = json.loads(raw[len(_MARKETING_CAMPAIGN_PREFIX):])
            if isinstance(payload, dict):
                return payload
        except (TypeError, ValueError):
            logger.exception("Could not decode social campaign %s", campaign.id)
    return {
        "brief": campaign.subject,
        "copies": {},
        "platforms": [],
        "flyer_url": None,
    }


@main.route('/admin/marketing', methods=['GET', 'POST'])
@admin_required
@limiter.exempt
def admin_marketing_campaigns():
    from models import NewsletterCampaign, SocialPost

    generated = None
    if request.method == 'POST':
        ok_brief, brief = validate_clean_text(request.form.get('campaign_brief'), field_name='Campaign brief', required=True, max_length=2000)
        platforms = [p for p in request.form.getlist('platforms') if p in _MARKETING_PLATFORMS]
        if not ok_brief:
            flash(brief if 'script' in brief.lower() or 'characters' in brief.lower() else 'Describe the promotion or announcement first.', 'danger')
        elif not platforms:
            flash('Choose at least one social channel.', 'danger')
        else:
            try:
                from services.promo_campaign import generate_promo_post, generate_promo_flyer
                copies = {
                    platform: generate_promo_post(brief, platform)
                    for platform in platforms
                }
                generated = {
                    "brief": brief,
                    "copies": copies,
                    "platforms": platforms,
                    "flyer_url": generate_promo_flyer(brief),
                }
                flash('Social campaign assets generated. Review each channel before saving.', 'success')
            except Exception as exc:
                logger.exception("Social campaign generation failed")
                flash('Could not generate the campaign. Check server logs for details.', 'danger')

    campaigns = [
        campaign for campaign in NewsletterCampaign.query.order_by(NewsletterCampaign.created_at.desc()).limit(100).all()
        if (campaign.html_body or '').startswith(_MARKETING_CAMPAIGN_PREFIX)
    ]
    automated_posts = SocialPost.query.order_by(
        SocialPost.scheduled_at.desc().nullslast(), SocialPost.created_at.desc()
    ).limit(20).all()
    campaign_rows = []
    for campaign in campaigns:
        payload = _marketing_campaign_payload(campaign)
        try:
            social_results = json.loads(campaign.social_results or "{}")
        except (TypeError, ValueError):
            social_results = {}
        campaign_rows.append({"campaign": campaign, "payload": payload, "social_results": social_results})
    return render_template(
        'admin/marketing_campaigns.html',
        generated=generated,
        campaign_rows=campaign_rows,
        automated_posts=automated_posts,
    )


@main.route('/admin/marketing/save', methods=['POST'])
@admin_required
@limiter.exempt
def admin_marketing_campaign_save():
    from models import NewsletterCampaign

    brief = request.form.get('campaign_brief', '').strip()
    platforms = [p for p in request.form.getlist('platforms') if p in _MARKETING_PLATFORMS]
    if not brief or not platforms:
        flash('Campaign brief and at least one social channel are required.', 'danger')
        return redirect(url_for('main.admin_marketing_campaigns'))

    copies = {
        platform: request.form.get('copy_' + platform, '').strip()
        for platform in platforms
    }
    payload = {
        "brief": brief,
        "copies": copies,
        "platforms": platforms,
        "flyer_url": request.form.get('flyer_url', '').strip() or None,
        "social_published": False,
    }
    campaign = NewsletterCampaign(
        subject=brief[:300],
        html_body=_MARKETING_CAMPAIGN_PREFIX + json.dumps(payload, ensure_ascii=False),
        social_results=json.dumps({}, ensure_ascii=False),
        status='draft',
        total_audience=0,
        batch_offset=0,
    )
    db.session.add(campaign)
    db.session.commit()
    flash('Social campaign saved as a draft. Nothing has been published yet.', 'success')
    return redirect(url_for('main.admin_marketing_campaigns'))


@main.route('/admin/marketing/<int:id>/launch', methods=['POST'])
@admin_required
@limiter.exempt
def admin_marketing_campaign_launch(id):
    from models import NewsletterCampaign

    campaign = NewsletterCampaign.query.get_or_404(id)
    payload = _marketing_campaign_payload(campaign)
    if campaign.status != 'draft':
        flash('Only draft campaigns can be launched.', 'warning')
        return redirect(url_for('main.admin_marketing_campaigns'))

    platforms = [p for p in (payload.get("platforms") or []) if p in _MARKETING_PLATFORMS]
    campaign.subject = (payload.get('brief') or campaign.subject or '')[:300]
    campaign.total_audience = len(platforms)
    campaign.batch_offset = 0
    campaign.status = 'sending'
    campaign.started_at = datetime.now(timezone.utc)
    campaign.social_results = json.dumps({
        platform: {"status": "pending", "ok": None, "message": "Awaiting publisher response."}
        for platform in platforms
    }, ensure_ascii=False)
    db.session.commit()

    if not platforms:
        campaign.status = 'complete'
        db.session.commit()
        flash('Social campaign completed: no channels were selected.', 'info')
        return redirect(url_for('main.admin_marketing_campaigns'))

    try:
        from services.promo_campaign import publish_prepared_campaign
        social = publish_prepared_campaign(
            payload.get('brief', ''), payload.get('copies', {}),
            platforms, payload.get('flyer_url')
        )
        platform_results = social.get("platforms", {})
        campaign.social_results = json.dumps(platform_results, ensure_ascii=False, default=str)
        campaign.batch_offset = len(platforms)
        failed = [
            name for name, result in platform_results.items()
            if not isinstance(result, dict) or result.get("ok") is not True
        ]
        campaign.status = 'failed' if failed else 'complete'
        db.session.commit()
        if failed:
            flash("Some social channels need attention: " + ", ".join(failed) + ".", "warning")
        else:
            flash('Social campaign published successfully.', 'success')
    except Exception:
        db.session.rollback()
        logger.exception("Social distribution failed for campaign %s", id)
        campaign = NewsletterCampaign.query.get(id)
        if campaign:
            campaign.status = 'failed'
            campaign.social_results = json.dumps({
                platform: {"ok": False, "status": "failed", "error": "Publisher failed before returning a result."}
                for platform in platforms
            })
            db.session.commit()
        flash('Social publishing failed. Review the campaign delivery status below.', 'warning')
    return redirect(url_for('main.admin_marketing_campaigns'))


@main.route('/admin/marketing/<int:id>/delete', methods=['POST'])
@admin_required
def admin_marketing_campaign_delete(id):
    from models import NewsletterCampaign

    campaign = NewsletterCampaign.query.get_or_404(id)
    if campaign.status != 'draft':
        flash('Only draft campaigns can be deleted.', 'danger')
        return redirect(url_for('main.admin_marketing_campaigns'))
    db.session.delete(campaign)
    db.session.commit()
    flash('Social campaign draft deleted.', 'success')
    return redirect(url_for('main.admin_marketing_campaigns'))


# ---------- Admin Zero-Cost YouTube Automation ----------

@main.route('/admin/analytics', methods=['GET'])
@admin_required
def admin_social_analytics():
    """Admin analytics dashboard. Shows only platform metrics actually stored from API syncs."""
    from models import ConnectedAccount, SocialPost, SocialAnalytics
    # Facebook publishing remains available; Facebook performance metrics are disabled.
    platforms = ("youtube", "tiktok")
    accounts = {
        account.provider: account
        for account in ConnectedAccount.query.filter(
            ConnectedAccount.user_id == current_user.id,
            ConnectedAccount.provider.in_(platforms),
        ).all()
    }
    posts = (
        SocialPost.query.filter(
            SocialPost.user_id == current_user.id,
            SocialPost.platform.in_(platforms),
            SocialPost.status == "published",
        )
        .order_by(SocialPost.published_at.desc(), SocialPost.created_at.desc())
        .limit(100)
        .all()
    )
    analytics_rows = SocialAnalytics.query.filter_by(user_id=current_user.id).all()
    analytics_by_post = {row.post_id: row for row in analytics_rows}
    totals = {key: 0 for key in ("impressions", "reactions", "comments", "shares", "clicks")}
    platform_totals = {
        key: {"posts": 0, "impressions": 0, "reactions": 0, "comments": 0, "shares": 0, "clicks": 0, "last_synced": None}
        for key in platforms
    }
    leaderboard = []
    for post in posts:
        item = analytics_by_post.get(post.id)
        bucket = platform_totals[post.platform]
        bucket["posts"] += 1
        row = {
            "id": post.id, "title": post.title or post.caption or "Published video",
            "platform": post.platform, "published_at": post.published_at,
            "url": post.published_url, "impressions": None, "reactions": None,
            "comments": None, "shares": None, "clicks": None, "synced_at": None,
        }
        if item:
            for key in ("impressions", "reactions", "comments", "shares", "clicks"):
                value = getattr(item, key, None)
                row[key] = value
                if value is not None:
                    totals[key] += value
                    bucket[key] += value
            row["synced_at"] = item.synced_at
            if item.synced_at and (bucket["last_synced"] is None or item.synced_at > bucket["last_synced"]):
                bucket["last_synced"] = item.synced_at
        leaderboard.append(row)
    measured_posts = sum(1 for post in posts if post.id in analytics_by_post)
    latest_sync = max((row.synced_at for row in analytics_rows if row.synced_at), default=None)
    return render_template(
        "main/admin_social_analytics.html",
        accounts=accounts, platforms=platforms, platform_totals=platform_totals,
        totals=totals, leaderboard=leaderboard, published_count=len(posts),
        measured_posts=measured_posts, latest_sync=latest_sync,
    )


@main.route('/admin/analytics/sync', methods=['POST'])
@admin_required
def admin_social_analytics_sync():
    """Manually sync a bounded batch of real provider metrics."""
    from services.live_social_metrics import sync_recent_posts

    try:
        result = sync_recent_posts(current_user.id, limit=30)
        if result["synced"]:
            flash(f"Analytics sync complete: {result['synced']} posts updated.", "success")
        elif result["checked"]:
            flash("No posts were updated. Check provider connection and permissions.", "warning")
        else:
            flash("There are no published posts with provider IDs to sync.", "info")
        failures = [item for item in result["results"] if not item["ok"]]
        if failures:
            details = "; ".join(
                f"{item['platform']} post #{item['post_id']}: {item['error']}"
                for item in failures[:3]
            )
            flash(f"Some metrics could not be fetched: {details}", "warning")
    except Exception:
        db.session.rollback()
        logger.exception("Admin social analytics sync failed for user %s", current_user.id)
        flash("Analytics sync failed unexpectedly. Existing metrics were not intentionally changed.", "danger")
    return redirect(url_for("main.admin_social_analytics"))


@main.route('/admin/youtube-automation', methods=['GET'])
@admin_required
def admin_youtube_automation():
    from models import ConnectedAccount, SocialPost
    from services.youtube_automation import get_available_topics

    youtube_account = ConnectedAccount.query.filter_by(user_id=current_user.id, provider="youtube").first()
    topics = get_available_topics()
    
    pending_shorts = (
        SocialPost.query.filter(
            SocialPost.user_id == current_user.id,
            SocialPost.platform == "youtube",
            SocialPost.status.in_(("ready", "publishing")),
        )
        .order_by(SocialPost.created_at.desc())
        .limit(20)
        .all()
    )
    published_shorts = (
        SocialPost.query.filter_by(user_id=current_user.id, platform="youtube", status="published")
        .order_by(SocialPost.published_at.desc(), SocialPost.created_at.desc())
        .limit(20)
        .all()
    )
    distribution_by_source = {}
    for short in pending_shorts + published_shorts:
        distribution_by_source[short.id] = {
            "facebook": SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"facebook-reel:source:{short.id}").first(),
            "tiktok": SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{short.id}").first(),
        }

    return render_template(
        'main/admin_youtube_automation.html',
        youtube_account=youtube_account,
        topics=topics,
        pending_shorts=pending_shorts,
        published_shorts=published_shorts,
        distribution_by_source=distribution_by_source,
    )


@main.route('/admin/youtube-automation/preview/<int:post_id>', methods=['GET'])
@admin_required
def admin_youtube_automation_preview(post_id):
    """Stream a pending preview from persistent Supabase Storage (or legacy local path)."""
    import os
    from io import BytesIO
    import requests
    from flask import send_file
    from models import SocialPost

    post = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).filter(SocialPost.status.in_(("ready", "publishing"))).first_or_404()
    preview_location = post.media_url
    if not preview_location:
        flash("This preview is no longer available. Generate a new preview.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    if preview_location.startswith(("https://", "http://")):
        try:
            response = requests.get(preview_location, stream=True, timeout=(10, 120))
            response.raise_for_status()
        except requests.RequestException:
            logger.exception("Could not retrieve persistent YouTube preview %s", post.id)
            flash("The stored preview could not be retrieved. Check storage connectivity before regenerating.", "warning")
            return redirect(url_for("main.admin_youtube_automation"))

        from flask import Response
        def stream_preview():
            try:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        yield chunk
            finally:
                response.close()
        return Response(
            stream_preview(),
            mimetype="video/mp4",
            headers={"Content-Disposition": f'inline; filename="youtube-short-{post.id}.mp4"'},
        )

    if not os.path.isfile(preview_location):
        flash("This legacy preview file is no longer available. Generate a new preview.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))
    return send_file(
        preview_location, mimetype="video/mp4", as_attachment=False,
        download_name=f"youtube-short-{post.id}.mp4", conditional=True,
    )


@main.route('/admin/youtube-automation/publish/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_publish_preview(post_id):
    """Publish a persistent preview once; ambiguous attempts are locked against duplicates."""
    import os
    import tempfile
    from datetime import datetime, timezone
    import requests
    from models import SocialPost, db
    from services.youtube_automation import upload_short_to_youtube, dispatch_youtube_automation_alert

    post = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).first_or_404()
    if post.status == "publishing":
        flash(
            "A previous upload attempt may already have reached YouTube. This item is locked to prevent a duplicate. Check your YouTube Studio before taking further action.",
            "warning",
        )
        return redirect(url_for("main.admin_youtube_automation"))
    if post.status != "ready":
        flash("This preview is not awaiting publication.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    preview_location = post.media_url
    if not preview_location:
        flash("This preview has no stored video. Generate a fresh preview.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    temp_path = None
    try:
        if preview_location.startswith(("https://", "http://")):
            response = requests.get(preview_location, stream=True, timeout=(10, 180))
            response.raise_for_status()
            fd, temp_path = tempfile.mkstemp(suffix=".mp4")
            try:
                with os.fdopen(fd, "wb") as video_file:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            video_file.write(chunk)
            finally:
                response.close()
            preview_path = temp_path
        else:
            preview_path = preview_location
            if not os.path.isfile(preview_path):
                flash("This legacy preview file has expired. Generate a new preview.", "warning")
                return redirect(url_for("main.admin_youtube_automation"))

        privacy_status = request.form.get("privacy_status", "public")
        if privacy_status not in ("public", "unlisted", "private"):
            privacy_status = "public"

        # Commit the lock before making the external, non-idempotent YouTube call.
        # If the process or DB fails after YouTube accepts the upload, a retry must
        # never silently upload the same preview a second time.
        post.status = "publishing"
        post.attempt_count = (post.attempt_count or 0) + 1
        post.last_attempt_at = datetime.now(timezone.utc)
        post.idempotency_key = post.idempotency_key or f"youtube:preview:{post.id}"
        db.session.commit()

        result = upload_short_to_youtube(
            admin_user_id=current_user.id,
            video_path=preview_path,
            title=post.title or post.caption or "Afrigen YouTube Short",
            description="Created with Afrigen AI. Discover Afrigen at https://afrigen.com.ng.",
            privacy_status=privacy_status,
        )
        if not result.get("ok") or not result.get("video_id"):
            # Even network failures can be ambiguous: YouTube may have accepted
            # the resumable upload before the connection was lost. Keep the lock.
            post.error_details = (result.get("error") or "YouTube did not return a video ID.")[:2000]
            db.session.commit()
            flash(
                "YouTube did not confirm the upload. The preview is locked to prevent duplicates; check YouTube Studio before retrying.",
                "warning",
            )
            return redirect(url_for("main.admin_youtube_automation"))

        # Retain the source MP4 for the other approved destinations (Facebook Reels
        # and TikTok). Cleanup must wait until every selected destination is done.
        post.status = "published"
        post.remote_post_id = result["video_id"]
        post.published_url = result.get("shorts_url") or result.get("url")
        post.published_at = datetime.now(timezone.utc)
        # Keep media_url available for approved cross-post destinations.
        post.error_details = None
        db.session.commit()

        try:
            dispatch_youtube_automation_alert(current_user.id, True, {
                "title": post.title or post.caption,
                "topic": "Admin-reviewed preview",
                "uploaded": True,
                "shorts_url": post.published_url,
            })
        except Exception:
            logger.exception("YouTube publish notification failed after preview upload")

        flash("Your reviewed Short is now published to YouTube: " + (post.published_url or ""), "success")
        return redirect(url_for("main.admin_youtube_automation"))
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("YouTube preview publish state could not be saved")
        flash(
            "Afrigen could not save the publishing state. No new upload was attempted if the initial lock could not be committed. Refresh and inspect the item before retrying.",
            "danger",
        )
        return redirect(url_for("main.admin_youtube_automation"))
    except requests.RequestException:
        db.session.rollback()
        logger.exception("Persistent YouTube preview download failed")
        flash("Afrigen could not download the stored preview. No YouTube upload was attempted.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                logger.warning("Could not remove temporary YouTube preview file %s", temp_path)


@main.route('/admin/youtube-automation/reconcile/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_reconcile(post_id):
    """Record an upload that an admin independently confirmed in YouTube Studio."""
    import re
    from datetime import datetime, timezone
    from models import SocialPost, db

    post = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube", status="publishing"
    ).first_or_404()
    video_id = (request.form.get("video_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,}", video_id):
        flash("Enter a valid YouTube video ID from YouTube Studio.", "danger")
        return redirect(url_for("main.admin_youtube_automation"))

    # Keep the source asset for the other approved distribution channels.
    post.status = "published"
    post.remote_post_id = video_id
    post.published_url = f"https://www.youtube.com/shorts/{video_id}"
    post.published_at = datetime.now(timezone.utc)
    post.error_details = None
    db.session.commit()
    flash("The confirmed YouTube upload has been reconciled into the published archive.", "success")
    return redirect(url_for("main.admin_youtube_automation"))


@main.route('/admin/youtube-automation/publish-facebook/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_publish_facebook_reel(post_id):
    """Publish a reviewed Short to the configured founder Facebook Page."""
    from datetime import datetime, timezone
    from models import SocialPost, db
    from services.connected_accounts.adapters.facebook import FacebookAdapter

    source = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).filter(SocialPost.status.in_(("ready", "published"))).first_or_404()
    if not source.media_url:
        flash("The stored video is unavailable. Generate a fresh preview before cross-posting.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    # Idempotent per source video: a retry cannot create a second Facebook post.
    key = f"facebook-reel:source:{source.id}"
    existing = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=key).first()
    if existing and existing.status == "published":
        flash("This Short has already been published to the Facebook Page.", "info")
        return redirect(url_for("main.admin_youtube_automation"))
    if existing and existing.status == "publishing":
        flash("A previous Facebook upload may still be processing. Check the Page before retrying.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    if existing is None:
        existing = SocialPost(
            user_id=current_user.id, platform="facebook",
            title=source.title, caption=source.caption,
            media_url=source.media_url, media_type="video",
            content_format="video", status="publishing",
            idempotency_key=key,
        )
        db.session.add(existing)
    else:
        existing.status = "publishing"
        existing.error_details = None
    db.session.commit()

    result = FacebookAdapter().publish(user_id=current_user.id, content=existing)
    if result.get("ok"):
        existing.status = "published"
        existing.remote_post_id = str(result.get("post_id") or "")
        existing.published_url = result.get("post_url")
        existing.published_at = datetime.now(timezone.utc)
        existing.error_details = None
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "facebook", "published", {
            "title": source.title, "topic": source.creative_instructions, "url": existing.published_url
        })
        flash("Facebook: PUBLISHED. YouTube: " + ("PUBLISHED" if source.status == "published" else "NOT PUBLISHED") + ". TikTok: " + ((SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first().status.upper()) if SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first() else "NOT SENT") + ".", "success")
    else:
        existing.status = "failed"
        existing.error_details = (result.get("error") or "Facebook Reel publishing failed.")[:2000]
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "facebook", "failed", {
            "title": source.title, "topic": source.creative_instructions, "error": existing.error_details
        })
        flash("Facebook: FAILED. YouTube: " + ("PUBLISHED" if source.status == "published" else "NOT PUBLISHED") + ". TikTok: " + ((SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first().status.upper()) if SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first() else "NOT SENT") + ". " + existing.error_details[:250], "danger")
    return redirect(url_for("main.admin_youtube_automation"))


@main.route('/admin/youtube-automation/publish-tiktok/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_upload_tiktok(post_id):
    """Send a reviewed Short to the connected TikTok account's inbox (not public posting)."""
    from models import ConnectedAccount, SocialPost, db
    from services.connected_accounts.adapters.tiktok import TiktokAdapter

    source = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).filter(SocialPost.status.in_(("ready", "published"))).first_or_404()
    if not source.media_url:
        flash("The stored video is unavailable. Generate a fresh preview before uploading to TikTok.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    account = ConnectedAccount.query.filter_by(
        user_id=current_user.id, provider="tiktok"
    ).first()
    if not account or not account.encrypted_access_token:
        flash("Connect your TikTok account first. TikTok inbox upload requires the video.upload permission.", "warning")
        return redirect(url_for("main.connected_accounts"))

    key = f"tiktok-inbox:source:{source.id}"
    existing = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=key).first()
    if existing and existing.status in ("uploaded_to_inbox", "published"):
        flash("This video has already been sent to TikTok. Open your TikTok inbox to finish publishing it.", "info")
        return redirect(url_for("main.admin_youtube_automation"))
    if existing and existing.status == "processing":
        refreshed = TiktokAdapter().check_inbox_upload_status(
            user_id=current_user.id, publish_id=existing.remote_post_id
        )
        if refreshed.get("ok"):
            previous_status = existing.status
            existing.status = refreshed.get("status", "processing")
            existing.error_details = None
            db.session.commit()
            if existing.status in ("uploaded_to_inbox", "failed") and existing.status != previous_status:
                from services.youtube_automation import dispatch_shorts_platform_alert
                dispatch_shorts_platform_alert(current_user.id, "tiktok", existing.status, {
                    "title": source.title, "topic": source.creative_instructions,
                    "error": refreshed.get("error"),
                })
            if existing.status == "uploaded_to_inbox":
                flash("TikTok has delivered the video to your inbox. Open TikTok notifications to finish publishing.", "success")
            else:
                flash("TikTok is still processing the video. Check again shortly; do not upload it again.", "info")
        else:
            flash("Could not refresh TikTok status: " + (refreshed.get("error") or "Unknown error"), "warning")
        return redirect(url_for("main.admin_youtube_automation"))
    if existing and existing.status == "uploading":
        flash("A previous TikTok upload may still be in progress. Check your TikTok inbox before retrying.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    if existing is None:
        existing = SocialPost(
            user_id=current_user.id, platform="tiktok",
            title=source.title, caption=source.caption,
            media_url=source.media_url, media_type="video",
            content_format="video", status="uploading",
            idempotency_key=key,
        )
        db.session.add(existing)
    else:
        existing.status = "uploading"
        existing.error_details = None
    db.session.commit()

    result = TiktokAdapter().publish(user_id=current_user.id, content=existing)
    if result.get("ok"):
        existing.remote_post_id = str(result.get("post_id") or "")
        existing.status = "uploaded_to_inbox" if result.get("status") == "uploaded_to_inbox" else "processing"
        existing.error_details = None
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "tiktok", existing.status, {
            "title": source.title, "topic": source.creative_instructions
        })
        fb = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"facebook-reel:source:{source.id}").first()
        yt_state = "PUBLISHED" if source.status == "published" else "NOT PUBLISHED"
        fb_state = fb.status.upper() if fb else "NOT SENT"
        tt_state = "SENT TO INBOX" if existing.status == "uploaded_to_inbox" else "PROCESSING"
        flash(f"YouTube: {yt_state}. Facebook: {fb_state}. TikTok: {tt_state}. " + ("Open TikTok notifications to finish publishing." if existing.status == "uploaded_to_inbox" else "TikTok is still processing; refresh status rather than uploading again."), "success" if existing.status == "uploaded_to_inbox" else "warning")
    else:
        existing.status = "failed"
        existing.error_details = (result.get("error") or "TikTok upload failed.")[:2000]
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "tiktok", "failed", {
            "title": source.title, "topic": source.creative_instructions, "error": existing.error_details
        })
        fb = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"facebook-reel:source:{source.id}").first()
        flash("YouTube: " + ("PUBLISHED" if source.status == "published" else "NOT PUBLISHED") + ". Facebook: " + (fb.status.upper() if fb else "NOT SENT") + ". TikTok: FAILED. " + existing.error_details[:250], "danger")
    return redirect(url_for("main.admin_youtube_automation"))


@main.route('/admin/youtube-automation/run', methods=['POST'])
@admin_required
def admin_youtube_automation_run():
    from services.youtube_automation import execute_youtube_automation_pipeline, dispatch_youtube_automation_alert
    from models import SocialPost, db

    if request.is_json:
        payload = request.get_json() or {}
        story_id = payload.get('story_id') or None
        privacy_status = payload.get('privacy_status', 'public')
        action = payload.get('action', 'preview')
    else:
        story_id = request.form.get('story_id') or None
        privacy_status = request.form.get('privacy_status', 'public')
        action = request.form.get('action', 'preview')
    upload_now = (action == 'upload')

    try:
        result = execute_youtube_automation_pipeline(
            admin_user_id=current_user.id,
            story_id=story_id,
            privacy_status=privacy_status,
            upload_now=upload_now,
        )

        if result.get('ok'):
            published_url = result.get("shorts_url") or result.get("video_url")
            # Stable key makes saving this exact YouTube upload idempotent, including
            # the case where PostgreSQL committed but the connection dropped before
            # the client received the commit acknowledgement.
            identity = published_url or result.get("local_video_path") or result.get("title") or "youtube-short"
            idempotency_key = "youtube:" + hashlib.sha256(
                f"{current_user.id}:{identity}".encode("utf-8")
            ).hexdigest()

            try:
                preview_media_url = None
                if not upload_now:
                    local_preview_path = result.get("local_video_path")
                    if not local_preview_path or not os.path.isfile(local_preview_path):
                        raise RuntimeError("Rendered preview file is missing.")
                    from services.media_storage import upload_media_bytes_to_supabase
                    with open(local_preview_path, "rb") as preview_file:
                        preview_media_url = upload_media_bytes_to_supabase(
                            preview_file, content_type="video/mp4", extension="mp4"
                        )
                    # The Supabase object is durable across Render restarts/redeploys.
                    try:
                        os.remove(local_preview_path)
                    except OSError:
                        logger.warning("Could not remove local preview after persistent upload")

                post = SocialPost.query.filter_by(idempotency_key=idempotency_key).first()
                if post is None:
                    post = SocialPost(
                        user_id=current_user.id,
                        platform="youtube",
                        title=result.get("title"),
                        caption=result.get("title"),
                        status="published" if upload_now else "ready",
                        media_url=preview_media_url,
                        published_url=published_url,
                        remote_post_id=result.get("video_id"),
                        published_at=datetime.now(timezone.utc) if upload_now else None,
                        media_type="video",
                        idempotency_key=idempotency_key,
                        creative_instructions=f"Autonomous zero-cost YouTube Short ({result.get('topic')})",
                    )
                    db.session.add(post)
                db.session.commit()
                result["record_saved"] = True
            except SQLAlchemyError:
                # A database outage must not turn a successful YouTube upload into
                # a false generation failure. Reset the failed scoped session before
                # any subsequent request work, and never re-upload automatically.
                db.session.rollback()
                db.session.remove()
                logger.exception(
                    "YouTube upload succeeded but its SocialPost record could not be saved"
                )
                result["record_saved"] = False
                result["warning"] = (
                    "The Short was uploaded to YouTube, but Afrigen could not save "
                    "its dashboard record because the database connection failed. "
                    "Do not generate it again; check YouTube before retrying."
                )
                result["uploaded"] = upload_now
                if request.headers.get('Accept') == 'application/json':
                    return jsonify(result), 202
                flash(result["warning"], 'warning')
                return redirect(url_for('main.admin_youtube_automation'))

            # Notification delivery is secondary to the completed upload and save.
            result['uploaded'] = upload_now
            try:
                dispatch_youtube_automation_alert(current_user.id, True, result)
            except Exception:
                db.session.rollback()
                logger.exception("YouTube success notification could not be dispatched")

            if request.headers.get('Accept') == 'application/json':
                return jsonify(result)

            msg = f"YouTube Short successfully produced and published: {result.get('shorts_url') or result.get('video_url')}" if upload_now else "Preview Short rendered successfully."
            flash(msg, 'success')
        else:
            err = result.get('error', 'Execution failed.')
            # Dispatch alert for failure
            dispatch_youtube_automation_alert(current_user.id, False, {"error": err, "topic": story_id or "random"})
            if request.headers.get('Accept') == 'application/json':
                return jsonify(result), 400
            flash(f"YouTube Automation Error: {err}", 'danger')

    except Exception as exc:
        logger.exception("YouTube Automation error")
        # Any failed flush/commit leaves this scoped session unusable until rollback.
        try:
            db.session.rollback()
        except Exception:
            logger.exception("Could not roll back failed YouTube automation database session")
        # A notification failure must never mask the original pipeline error.
        try:
            dispatch_youtube_automation_alert(current_user.id, False, {"error": str(exc), "topic": story_id or "random"})
        except Exception:
            db.session.rollback()
            logger.exception("YouTube failure notification could not be dispatched")
        if request.headers.get('Accept') == 'application/json':
            return jsonify({"ok": False, "error": "YouTube automation execution failed."}), 500
        flash("Failed to execute YouTube automation. Check server logs for details.", 'danger')

    return redirect(url_for('main.admin_youtube_automation'))


# ---------- Newsletter Engine Routes (Write -> Approve -> 80/Day Batches) ----------

@main.route('/admin/newsletter', methods=['GET'])
@admin_required
def admin_newsletter():
    from models import NewsletterIssue, Subscriber
    from services.newsletter import (
        DAILY_BATCH_SIZE,
        format_newsletter_body,
        get_active_campaign,
        get_audience_stats,
        get_current_draft,
        get_issue_progress,
    )

    draft = get_current_draft()
    active_campaign = get_active_campaign()
    campaign_progress = get_issue_progress(active_campaign) if active_campaign else None
    stats = get_audience_stats()
    past_issues = (
        NewsletterIssue.query.filter(NewsletterIssue.status.in_(('sent', 'failed')))
        .order_by(NewsletterIssue.id.desc())
        .limit(20)
        .all()
    )
    recent_subscribers = Subscriber.query.order_by(Subscriber.created_at.desc()).limit(50).all()
    preview_html = format_newsletter_body(draft.body) if (draft and draft.body) else ""
    return render_template(
        'main/newsletter_admin.html',
        draft=draft,
        active_campaign=active_campaign,
        campaign_progress=campaign_progress,
        daily_batch_limit=DAILY_BATCH_SIZE,
        preview_html=preview_html,
        stats=stats,
        past_issues=past_issues,
        recent_subscribers=recent_subscribers,
    )


@main.route('/admin/newsletter/save', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_save():
    from services.newsletter import save_draft

    issue_id = request.form.get('issue_id', type=int)
    ok_subj, subject = validate_clean_text(request.form.get('subject'), field_name='Subject', required=True, max_length=300)
    ok_body, body = validate_safe_html(request.form.get('body'), field_name='Newsletter body', required=True, max_length=200000)
    if not ok_subj or not ok_body:
        flash(subject if not ok_subj else body, 'danger')
        return redirect(url_for('main.admin_newsletter'))

    draft = save_draft(subject=subject, body=body, issue_id=issue_id)
    flash(f'Draft #{draft.id} saved.', 'success')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/test', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_test():
    from services.newsletter import get_current_draft, send_test_newsletter

    draft = get_current_draft()
    raw_subject = request.form.get('subject') or (draft.subject if draft else '')
    raw_body = request.form.get('body') or (draft.body if draft else '')
    ok_subj, subject = validate_clean_text(raw_subject, field_name='Subject', required=True, max_length=300)
    ok_body, body = validate_safe_html(raw_body, field_name='Newsletter body', required=True, max_length=200000)
    ok_email, test_email = validate_email_input(request.form.get('test_email') or current_user.email, required=True)

    if not ok_subj or not ok_body:
        flash(subject if not ok_subj else body, 'warning')
        return redirect(url_for('main.admin_newsletter'))
    if not ok_email:
        flash(test_email, 'warning')
        return redirect(url_for('main.admin_newsletter'))

    ok, err = send_test_newsletter(subject=subject, body=body, test_email=test_email)
    if ok:
        flash(f'Test preview sent to {test_email}.', 'success')
    else:
        flash(f'Test email failed: {err or "Check email provider credentials."}', 'danger')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/approve', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_approve():
    from services.newsletter import DAILY_BATCH_SIZE, approve_issue

    issue_id = request.form.get('issue_id', type=int)
    raw_subj = request.form.get('subject')
    raw_body = request.form.get('body')
    ok_subj, subject = validate_clean_text(raw_subj, field_name='Subject', max_length=300)
    ok_body, body = validate_safe_html(raw_body, field_name='Newsletter body', max_length=200000)
    if not ok_subj or not ok_body:
        flash(subject if not ok_subj else body, 'danger')
        return redirect(url_for('main.admin_newsletter'))
    subject = subject or None
    body = body or None
    try:
        issue = approve_issue(
            issue_id=issue_id,
            subject=subject,
            body=body,
            daily_batch_size=DAILY_BATCH_SIZE,
        )
        flash(
            f'Issue #{issue.id} ("{issue.subject}") approved for daily delivery at {issue.daily_batch_size} recipients/day!',
            'success',
        )
    except ValueError as exc:
        flash(str(exc), 'danger')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/send-batch', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_send_batch():
    from services.newsletter import (
        dispatch_next_batch_async,
        get_active_campaign,
        send_next_batch,
    )

    issue_id = request.form.get('issue_id', type=int)
    active = get_active_campaign() if not issue_id else None
    target_id = issue_id or (active.id if active else None)
    if not target_id:
        flash('No approved newsletter campaign found to send.', 'warning')
        return redirect(url_for('main.admin_newsletter'))

    if current_app.config.get('TESTING'):
        result = send_next_batch(
            target_id,
            admin_user_id=current_user.id,
            pace_seconds=0,
        )
        if result.get('ok'):
            if result.get('completed'):
                flash(
                    f"Campaign completed! {result['sent']} sent in final batch ({result.get('total_sent', 0)} total delivered).",
                    'success',
                )
            else:
                flash(
                    f"Daily batch sent: {result['sent']} delivered, {result['failed']} failed. {result['remaining']} remaining for tomorrow.",
                    'success',
                )
        else:
            flash(result.get('error') or 'Could not send batch.', 'warning' if result.get('daily_cap_reached') else 'danger')
    else:
        dispatch_next_batch_async(current_app._get_current_object(), target_id, admin_user_id=current_user.id)
        flash('Daily batch (up to 80 recipients) started in background! You will be notified upon completion.', 'info')

    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/pause', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_pause():
    from services.newsletter import toggle_pause_issue

    issue_id = request.form.get('issue_id', type=int)
    issue = toggle_pause_issue(issue_id) if issue_id else None
    if issue:
        flash(f'Campaign #{issue.id} is now {issue.status}.', 'info')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/delete', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_delete():
    from services.newsletter import delete_draft

    issue_id = request.form.get('issue_id', type=int)
    if issue_id and delete_draft(issue_id):
        flash(f'Draft #{issue_id} deleted.', 'info')
    else:
        flash('Only draft or paused issues can be deleted.', 'warning')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/archive', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_archive():
    from services.newsletter import archive_issue

    issue_id = request.form.get('issue_id', type=int)
    issue = archive_issue(issue_id) if issue_id else None
    if issue:
        flash(f'Campaign #{issue.id} cancelled and archived.', 'info')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/sync', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_sync():
    from services.newsletter import subscribe_public_email, sync_all_users_to_subscribers

    action = (request.form.get('action') or 'sync_users').strip()
    if action == 'add_subscriber':
        email = request.form.get('email') or ''
        name = request.form.get('name') or ''
        ok_name, name = validate_clean_text(name, field_name='Name', max_length=120)
        if not ok_name:
            flash(name, 'danger')
            return redirect(url_for('main.admin_newsletter'))
        ok, msg = subscribe_public_email(email=email, name=name)
        flash(msg, 'success' if ok else 'danger')
    else:
        changed = sync_all_users_to_subscribers()
        flash(f'Synchronized subscriber list ({changed} records updated).', 'success')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/newsletter/subscribe', methods=['POST'])
@limiter.limit("20 per hour")
def newsletter_subscribe():
    from services.newsletter import subscribe_public_email

    if request.is_json:
        payload = request.get_json() or {}
        email = payload.get('email', '')
        name = payload.get('name', '')
    else:
        email = request.form.get('email', '')
        name = request.form.get('name', '')

    ok_name, name = validate_clean_text(name, field_name='Name', max_length=120)
    if not ok_name:
        if request.is_json or request.headers.get('Accept') == 'application/json':
            return jsonify({'ok': False, 'message': name}), 400
        flash(name, 'danger')
        return redirect(request.referrer or url_for('main.index'))

    ok, msg = subscribe_public_email(email=email, name=name)
    if request.is_json or request.headers.get('Accept') == 'application/json':
        return jsonify({'ok': ok, 'message': msg}), (200 if ok else 400)

    flash(msg, 'success' if ok else 'danger')
    return redirect(request.referrer or url_for('main.index'))


@main.route('/unsubscribe', methods=['GET', 'POST'])
@limiter.limit("15 per hour", methods=["POST"])
def unsubscribe():
    from services.newsletter import process_unsubscribe, verify_unsubscribe_token

    if request.method == 'POST':
        ok_email, email = validate_email_input(request.form.get('email'), required=True)
        token = (request.form.get('token') or '').strip()
        if not ok_email:
            flash(email, 'warning')
            return render_template('main/unsubscribe.html', unsubscribed=False, email='', token=token)
        if token and not verify_unsubscribe_token(email, token):
            flash('Invalid or expired unsubscribe token.', 'danger')
            return render_template('main/unsubscribe.html', unsubscribed=False, email=email, token='')
        process_unsubscribe(email)
        return render_template('main/unsubscribe.html', unsubscribed=True, email=email)

    email = (request.args.get('email') or '').strip().lower()
    token = (request.args.get('token') or '').strip()
    if email and token and verify_unsubscribe_token(email, token):
        process_unsubscribe(email)
        return render_template('main/unsubscribe.html', unsubscribed=True, email=email)

    return render_template('main/unsubscribe.html', unsubscribed=False, email=email, token=token)


# ---------- Notifications API ----------

_NOTIFICATION_CATEGORY_TERMS = {
    'security': ('login', 'password', 'security', 'suspicious', 'authentication'),
    'movie_studio': ('movie studio', 'project', 'scene', 'render'),
    'billing': ('payment', 'subscription', 'credit', 'upgrade', 'billing', 'invoice', 'expir'),
    'generation': ('generation', 'video', 'image', 'voice', 'generated', 'failed'),
}


def _notification_text_expression(Notification):
    from sqlalchemy import func

    return func.lower(
        func.coalesce(Notification.title, '') + ' ' +
        func.coalesce(Notification.message, '') + ' ' +
        func.coalesce(Notification.type, '')
    )


def _notification_category_matches(Notification, category):
    from sqlalchemy import and_, not_, or_

    text = _notification_text_expression(Notification)
    matches = {
        name: or_(*(text.like('%' + term + '%') for term in terms))
        for name, terms in _NOTIFICATION_CATEGORY_TERMS.items()
    }

    if category == 'general':
        return not_(or_(*matches.values()))
    if category == 'security':
        return matches[category]
    if category == 'movie_studio':
        return and_(matches[category], not_(matches['security']))
    if category == 'billing':
        return and_(
            matches[category],
            not_(or_(matches['security'], matches['movie_studio'])),
        )
    return and_(
        matches['generation'],
        not_(or_(matches['security'], matches['movie_studio'], matches['billing'])),
    )


def _notification_category(notification):
    text = '{} {} {}'.format(
        notification.title or '',
        notification.message or '',
        notification.type or '',
    ).lower()
    for category in ('security', 'movie_studio', 'billing', 'generation'):
        if any(term in text for term in _NOTIFICATION_CATEGORY_TERMS[category]):
            return category
    return 'general'


def _serialize_notification(notification):
    from urllib.parse import urlparse
    from services.ai_products import sanitize_generated_text

    link = notification.link
    if link:
        parsed_link = urlparse(link)
        if parsed_link.netloc:
            request_host = (urlparse(request.host_url).hostname or '').lower()
            if (parsed_link.hostname or '').lower() == request_host:
                link = parsed_link.path or '/'
                if parsed_link.query:
                    link += '?' + parsed_link.query
                if parsed_link.fragment:
                    link += '#' + parsed_link.fragment
            else:
                link = None
        elif not link.startswith('/') or link.startswith('//'):
            link = None

    return {
        'id': notification.id,
        'title': sanitize_generated_text(notification.title),
        'message': sanitize_generated_text(notification.message),
        'link': link,
        'type': notification.type,
        'category': _notification_category(notification),
        'is_read': notification.is_read,
        'created_at': notification.created_at.isoformat() if notification.created_at else None,
    }


@main.route('/notifications')
@login_required
def notifications():
    return render_template('main/notifications.html')


@main.route('/api/notifications')
@login_required
def api_notifications():
    from flask import make_response
    from models import Notification

    unread_count = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).count()
    notifs = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(20).all()
    response = make_response(jsonify([_serialize_notification(n) for n in notifs]))
    response.headers['X-Unread-Count'] = str(unread_count)
    response.headers['Cache-Control'] = 'no-store'
    return response


@main.route('/api/notifications/history')
@login_required
def api_notification_history():
    from models import Notification

    status = request.args.get('status', 'all').lower()
    category = request.args.get('category', 'all').lower()
    if status not in ('all', 'unread', 'read'):
        return jsonify({'error': 'Invalid notification status.'}), 400
    if category not in ('all', 'general', 'generation', 'billing', 'security', 'movie_studio'):
        return jsonify({'error': 'Invalid notification category.'}), 400

    page = max(request.args.get('page', 1, type=int) or 1, 1)
    per_page = min(max(request.args.get('per_page', 20, type=int) or 20, 1), 50)
    query = Notification.query.filter_by(user_id=current_user.id)
    if status == 'unread':
        query = query.filter_by(is_read=False)
    elif status == 'read':
        query = query.filter_by(is_read=True)
    if category != 'all':
        query = query.filter(_notification_category_matches(Notification, category))

    search = request.args.get('q', '').strip()[:100]
    if search:
        escaped_search = search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        text = _notification_text_expression(Notification)
        query = query.filter(text.like('%' + escaped_search.lower() + '%', escape='\\'))

    total = query.count()
    page_count = (total + per_page - 1) // per_page
    if page_count and page > page_count:
        page = page_count
    notifications_page = query.order_by(
        Notification.created_at.desc(), Notification.id.desc()
    ).offset((page - 1) * per_page).limit(per_page).all()
    unread_count = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).count()
    return jsonify({
        'notifications': [_serialize_notification(n) for n in notifications_page],
        'total': total,
        'unread_count': unread_count,
        'page': page,
        'per_page': per_page,
        'pages': page_count,
    })


@main.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
@login_required
def api_notification_read(notif_id):
    from models import Notification
    notif = Notification.query.filter_by(id=notif_id, user_id=current_user.id).first_or_404()
    notif.is_read = True
    db.session.commit()
    return jsonify({'ok': True})


@main.route('/api/notifications/read-all', methods=['POST'])
@login_required
def api_notifications_read_all():
    from models import Notification

    updated = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).update({'is_read': True}, synchronize_session=False)
    db.session.commit()
    return jsonify({'ok': True, 'updated': updated})


@main.route('/admin/notifications/send', methods=['POST'])
@main.route('/admin/notifications/broadcast', methods=['POST'])
@admin_required
@csrf.exempt
@limiter.exempt
def admin_notifications_send():
    """Send in-app notifications to all users, specific plan tiers, or an individual user."""
    from models import Notification, User
    from sqlalchemy import or_

    is_json = request.is_json
    data = request.get_json(silent=True) if is_json else request.form

    ok_title, title = validate_clean_text(data.get('title'), field_name='Title', required=True, max_length=200)
    ok_msg, message = validate_clean_text(data.get('message'), field_name='Message', required=True, max_length=2000)
    ok_link, link = validate_relative_or_https_url(data.get('link'), allow_empty=True)
    notif_type = (data.get('type') or 'info').strip().lower()
    if notif_type not in ('info', 'success', 'warning', 'promo'):
        notif_type = 'info'

    target = (data.get('target') or 'all').strip().lower()

    if not ok_title or not ok_msg or not ok_link:
        err = title if not ok_title else (message if not ok_msg else link)
        if is_json:
            return jsonify({'ok': False, 'error': err}), 400
        flash(err, 'danger')
        return redirect(url_for('main.admin') + '#notifications')

    # Resolve target recipients
    recipients = []
    if target == 'single':
        user_id = data.get('user_id')
        user_identifier = (data.get('user_identifier') or '').strip()
        user = None
        if user_id:
            try:
                user = db.session.get(User, int(user_id))
            except (ValueError, TypeError):
                pass
        if not user and user_identifier:
            user = User.query.filter(
                or_(User.email.ilike(user_identifier), User.username.ilike(user_identifier))
            ).first()
        if not user:
            err = f"User '{user_identifier or user_id}' was not found."
            if is_json:
                return jsonify({'ok': False, 'error': err}), 404
            flash(err, 'danger')
            return redirect(url_for('main.admin') + '#notifications')
        recipients = [user]

    elif target == 'plan':
        plan = (data.get('plan') or '').strip().lower()
        if plan == 'paid':
            recipients = User.query.filter(User.plan.in_(['creator', 'pro', 'studio', 'director'])).all()
        elif plan == 'free':
            recipients = User.query.filter(or_(User.plan.in_(['free', 'spark', None]), User.plan == '')).all()
        elif plan in ('creator', 'studio', 'director'):
            if plan == 'creator':
                recipients = User.query.filter(User.plan.in_(['creator', 'pro'])).all()
            else:
                recipients = User.query.filter_by(plan=plan).all()
        else:
            recipients = User.query.filter(User.plan != 'banned').all()

    else:  # 'all'
        recipients = User.query.filter(User.plan != 'banned').all()

    if not recipients:
        err = 'No recipients found for this target selection.'
        if is_json:
            return jsonify({'ok': False, 'error': err}), 400
        flash(err, 'warning')
        return redirect(url_for('main.admin') + '#notifications')

    new_notifs = [
        Notification(
            user_id=u.id,
            title=title,
            message=message,
            link=link,
            type=notif_type,
        )
        for u in recipients
    ]
    db.session.add_all(new_notifs)
    db.session.commit()

    count = len(recipients)
    msg = f"In-app notification successfully delivered to {count} creator{'s' if count != 1 else ''}!"
    if is_json:
        return jsonify({'ok': True, 'sent_to': count, 'message': msg})

    flash(msg, 'success')
    return redirect(url_for('main.admin') + '#notifications')


# ---------- Legacy promo entry redirects to unified marketing ----------

@main.route('/admin/campaigns', methods=['GET', 'POST'])
@admin_required
@limiter.exempt
def admin_promo_campaigns():
    if request.method == 'POST':
        flash('Use the unified campaign composer to generate, review, and launch all channels together.', 'info')
    return redirect(url_for('main.admin_marketing_campaigns'))


# ---------- PWA Routes ----------

@main.route('/offline')
def offline():
    return render_template('main/offline.html')


@main.route('/download-app')
def download_app():
    return render_template('main/download.html')

@main.route('/download/video/<int:generation_id>')
@login_required
def download_video_file(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)
    if not generation.video_url:
        flash('Video not available.', 'danger')
        return redirect(url_for('main.history'))

    as_attachment = request.args.get('inline') != '1'
    if as_attachment and current_user.plan == 'free' and not generation.ad_watched:
        return redirect(url_for('main.watch_ad', generation_id=generation.id))

    return _proxy_generated_media(
        generation.video_url,
        f'afrigen-video-{generation_id}.mp4',
        'video/mp4',
        as_attachment=as_attachment,
    )


@main.route('/download/image/<int:generation_id>')
@login_required
def download_image_file(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)
    if not generation.image_url:
        flash('Image not available.', 'danger')
        return redirect(url_for('main.history'))

    return _proxy_generated_media(
        generation.image_url,
        f'afrigen-image-{generation_id}.jpg',
        'image/jpeg',
        as_attachment=request.args.get('inline') != '1',
    )


def _proxy_generated_media(url, filename, content_type, as_attachment=False):
    from services.media_proxy import MediaProxyError, proxy_media
    from services.ai_products import customer_error

    try:
        return proxy_media(url, filename, content_type, as_attachment=as_attachment)
    except MediaProxyError:
        logger.exception('Generated media proxy failed')
        product = (
            'video' if content_type.startswith('video/')
            else 'voice' if content_type.startswith('audio/')
            else 'image'
        )
        return customer_error(product), 502, {'Content-Type': 'text/plain; charset=utf-8'}


@main.route('/media/generation/<int:generation_id>/<media_type>')
@login_required
def generation_media(generation_id, media_type):
    generation = Generation.query.filter_by(
        id=generation_id,
        user_id=current_user.id,
    ).first_or_404()
    media = {
        'video': (generation.video_url, 'video/mp4'),
        'image': (generation.image_url, 'image/jpeg'),
        'audio': (generation.audio_url, 'audio/mpeg'),
    }.get(media_type)
    if not media or not media[0]:
        abort(404)
    return _proxy_generated_media(
        media[0],
        f'afrigen-{media_type}-{generation_id}',
        media[1],
        as_attachment=request.args.get('download') == '1',
    )


@main.route('/v/<token>/media/<media_type>')
def public_share_media(token, media_type):
    from services.share import load_share_token

    generation_id = load_share_token(token)
    if generation_id is None:
        abort(404)
    generation = Generation.query.get(generation_id)
    if not generation or generation.status != 'completed':
        abort(404)

    media = {
        'video': (generation.video_url, 'video/mp4'),
        'image': (generation.image_url, 'image/jpeg'),
    }.get(media_type)
    if not media or not media[0]:
        abort(404)
    return _proxy_generated_media(
        media[0],
        f'afrigen-{media_type}-{generation_id}',
        media[1],
    )

# --- RECREATED MISSING ROUTES ---

@main.route('/create')
@login_required
def create():
    from models import Generation
    raw_mode = (request.args.get('mode') or 'video').lower().strip()
    mode_aliases = {
        'video': 'video',
        't2v': 'video',
        'image': 'image',
        'photo': 'image',
        't2i': 'image',
        'animate': 'animate',
        'img2vid': 'animate',
        'image-to-video': 'animate',
        'voice': 'voice',
        'voiceover': 'voice',
        'tts': 'voice',
        'speech': 'voice',
    }
    initial_mode = mode_aliases.get(raw_mode, 'video')
    # Resolve creation-mode entitlements server-side so Free users cannot
    # enter video modes by opening /create?mode=video or ?mode=animate.
    can_generate_video = (
        is_paid_plan(current_user.plan)
        or (getattr(current_user, 'free_video_allowance', 0) or 0) > 0
    )
    from services.credits import get_tier
    can_generate_image_to_video = get_tier(current_user.plan) >= 2

    if initial_mode == 'video' and not can_generate_video:
        initial_mode = 'image'
    if initial_mode == 'animate' and not can_generate_image_to_video:
        initial_mode = 'image'

    recent_creations = Generation.query.filter_by(
        user_id=current_user.id
    ).order_by(
        Generation.created_at.desc()
    ).limit(6).all()

    return render_template(
        'main/create.html',
        initial_mode=initial_mode,
        can_generate_video=can_generate_video,
        can_generate_image_to_video=can_generate_image_to_video,
        recent_creations=recent_creations
    )

@main.route('/brands')
@login_required
def brands():
    return render_template('main/brands.html')


@main.route('/api/brands', methods=['GET', 'POST'])
@login_required
def api_brands():
    from models import Brand, db

    if request.method == 'GET':
        brands = Brand.query.filter_by(user_id=current_user.id).order_by(Brand.name.asc()).all()
        return jsonify({"brands": [
            {
                "id": brand.id,
                "name": brand.name,
                "industry": brand.industry,
                "voice": brand.voice,
                "colors": brand.primary_color,
                "audience": brand.target_audience,
                "instructions": brand.custom_instructions,
                "primary_color": brand.primary_color,
                "secondary_color": brand.secondary_color,
                "accent_color": brand.accent_color,
                "typography": brand.typography,
            }
            for brand in brands
        ]})

    data = request.get_json(silent=True) or {}
    ok_name, name = validate_clean_text(data.get('name'), field_name='Brand name', required=True, max_length=120)
    if not ok_name:
        return jsonify({"ok": False, "error": name}), 400
    ok_ind, industry = validate_clean_text(data.get('industry'), field_name='Industry', max_length=120)
    ok_voice, voice = validate_clean_text(data.get('voice'), field_name='Brand voice', max_length=120)
    ok_colors, colors = validate_clean_text(data.get('colors') or data.get('primary_color'), field_name='Colors', max_length=60)
    ok_aud, audience = validate_clean_text(data.get('audience') or data.get('target_audience'), field_name='Audience', max_length=500)
    ok_inst, instructions = validate_clean_text(data.get('instructions') or data.get('custom_instructions'), field_name='Instructions', max_length=2000)
    for valid, err in ((ok_ind, industry), (ok_voice, voice), (ok_colors, colors), (ok_aud, audience), (ok_inst, instructions)):
        if not valid:
            return jsonify({"ok": False, "error": err}), 400
    brand = Brand(
        user_id=current_user.id,
        name=name,
        industry=industry or None,
        voice=voice or None,
        primary_color=colors or None,
        target_audience=audience or None,
        custom_instructions=instructions or None,
    )
    db.session.add(brand)
    db.session.commit()
    return jsonify({"ok": True, "brand": {"id": brand.id, "name": brand.name}}), 201


@main.route('/api/brands/<int:brand_id>', methods=['DELETE'])
@login_required
def api_brand_delete(brand_id):
    from models import Brand, db
    brand = Brand.query.filter_by(id=brand_id, user_id=current_user.id).first()
    if not brand:
        return jsonify({"ok": False, "error": "Brand not found."}), 404
    db.session.delete(brand)
    db.session.commit()
    return jsonify({"ok": True})

@main.route('/campaigns')
@login_required
def campaigns():
    return render_template('main/campaigns.html')

@main.route('/automations')
@login_required
def automations():
    return render_template('main/automations.html')


# ==============================================================================
# AFRIGEN AUTONOMOUS SOCIAL MARKETING & PUBLISHING ENGINE
# ==============================================================================

@main.route('/social-automation')
@login_required
def social_automation_dashboard():
    abort(404)


@main.route('/social-automation/generate', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_generate_post():
    """Generate a single post or full daily batch autonomously."""
    from services.social_engine import generate_autonomous_post, generate_daily_social_schedule
    data = request.get_json() or request.form.to_dict() or {}
    mode = data.get("mode", "single")  # "single" or "daily_batch"
    platform = data.get("platform", "facebook")
    pillar = data.get("pillar")
    content_format = data.get("format")

    try:
        if mode == "daily_batch":
            posts = generate_daily_social_schedule(current_user.id)
            if posts:
                flash(f"Generated {len(posts)} daily autonomous posts (Facebook + LinkedIn).", "success")
                return jsonify({"ok": True, "count": len(posts), "message": "Daily schedule generated successfully."})
            else:
                return jsonify({"ok": False, "error": "Could not generate batch. Verify automation is enabled."}), 400
        else:
            post = generate_autonomous_post(
                user_id=current_user.id,
                platform=platform,
                preferred_pillar=pillar,
                preferred_format=content_format,
            )
            if post:
                flash(f"Autonomous {platform.capitalize()} post created ({post.status}).", "success")
                return jsonify({
                    "ok": True,
                    "post_id": post.id,
                    "title": post.title,
                    "caption": post.caption,
                    "media_url": post.media_url,
                    "status": post.status,
                    "quality_score": post.quality_score,
                })
            else:
                return jsonify({"ok": False, "error": "Post generation failed. Please check automation settings."}), 400
    except Exception as exc:
        logger.exception("Social generation route error: %s", redact_sensitive_data(str(exc)))
        return jsonify({"ok": False, "error": "Social post generation failed."}), 500


@main.route('/social-automation/pause', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_toggle_pause():
    """Emergency toggle to pause or resume autonomous publishing without deleting scheduled jobs."""
    from services.social_engine import get_or_create_settings
    settings = get_or_create_settings(current_user.id)
    settings.emergency_paused = not settings.emergency_paused
    db.session.commit()
    state_str = "PAUSED" if settings.emergency_paused else "RESUMED"
    flash(f"Autonomous social publishing has been {state_str}.", "warning" if settings.emergency_paused else "success")
    if request.is_json:
        return jsonify({"ok": True, "emergency_paused": settings.emergency_paused})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/settings', methods=['POST'])
@login_required
def social_automation_update_settings():
    """Update automation preferences, content pillar ratios, and Hugging Face models."""
    from services.social_engine import get_or_create_settings
    import json
    settings = get_or_create_settings(current_user.id)
    data = request.form.to_dict() or request.get_json() or {}

    settings.enabled = (data.get("enabled") in (True, "true", "on", "1"))
    settings.facebook_enabled = (data.get("facebook_enabled") in (True, "true", "on", "1"))
    settings.linkedin_enabled = (data.get("linkedin_enabled") in (True, "true", "on", "1"))
    settings.allow_video_generation = (data.get("allow_video_generation") in (True, "true", "on", "1"))
    settings.allow_image_generation = (data.get("allow_image_generation") in (True, "true", "on", "1"))

    if data.get("hf_image_model"):
        settings.hf_image_model = data.get("hf_image_model").strip()
    if data.get("hf_video_model"):
        settings.hf_video_model = data.get("hf_video_model").strip()

    # Pillar percentages
    pillars = ["education", "demo", "industry_insights", "product_updates", "community", "case_study", "promotion"]
    new_ratios = {}
    for p in pillars:
        val = data.get(f"pillar_{p}")
        if val is not None:
            try:
                new_ratios[p] = int(val)
            except (ValueError, TypeError):
                pass
    if new_ratios and sum(new_ratios.values()) > 0:
        settings.pillar_ratios_json = json.dumps(new_ratios)

    db.session.commit()
    flash("Social automation preferences saved successfully.", "success")
    if request.is_json:
        return jsonify({"ok": True, "message": "Settings updated."})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/posts/<int:post_id>/publish-now', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_publish_now(post_id):
    """Force immediate execution of a scheduled post."""
    from models import SocialPost, SocialPublishingJob
    from services.social_publisher import process_single_publishing_job

    post = SocialPost.query.filter_by(id=post_id, user_id=current_user.id).first_or_404()
    job = SocialPublishingJob.query.filter_by(post_id=post.id).first()
    if not job:
        job = SocialPublishingJob(
            user_id=current_user.id,
            post_id=post.id,
            platform=post.platform,
            status="pending",
            scheduled_time=datetime.now(timezone.utc),
            idempotency_key=f"manual_{post.id}_{uuid.uuid4().hex[:8]}"
        )
        db.session.add(job)
        db.session.commit()

    res = process_single_publishing_job(job)
    if res.get("ok"):
        flash(f"Post #{post.id} published successfully to {post.platform.capitalize()}!", "success")
        return jsonify({"ok": True, "post_url": res.get("post_url")})
    else:
        flash(f"Publishing failed: {res.get('error')}", "danger")
        return jsonify({"ok": False, "error": res.get("error")}), 400


@main.route('/social-automation/posts/<int:post_id>/cancel', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_cancel_post(post_id):
    """Cancel a pending/scheduled social post."""
    from models import SocialPost, SocialPublishingJob
    post = SocialPost.query.filter_by(id=post_id, user_id=current_user.id).first_or_404()
    post.status = "cancelled"
    for job in post.jobs:
        job.status = "cancelled"
    db.session.commit()
    flash(f"Post #{post.id} was cancelled.", "info")
    if request.is_json:
        return jsonify({"ok": True})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/analytics/sync', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_sync_analytics():
    """Trigger on-demand analytics synchronization for recent posts."""
    from services.social_analytics import sync_all_recent_analytics
    sync_all_recent_analytics(current_user.id)
    flash("Social media engagement metrics synchronized.", "success")
    if request.is_json:
        return jsonify({"ok": True})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/campaigns/create', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_create_campaign():
    """Create a new marketing campaign and optionally autogenerate scheduled posts."""
    from models import SocialCampaign
    from services.social_engine import generate_campaign_posts
    data = request.form.to_dict() or request.get_json() or {}

    name = data.get("name", "").strip()
    if not name:
        flash("Campaign name is required.", "danger")
        if request.is_json:
            return jsonify({"ok": False, "error": "Campaign name is required."}), 400
        return redirect(url_for('main.social_automation_dashboard'))

    objective = data.get("objective", "awareness")
    target_audience = data.get("target_audience", "African creators, entrepreneurs, and digital marketers")
    platforms = data.get("platforms", ["facebook", "linkedin"])
    if isinstance(platforms, str):
        try:
            platforms = json.loads(platforms)
        except Exception:
            platforms = [p.strip() for p in platforms.split(",") if p.strip()]
    if not platforms:
        platforms = ["facebook", "linkedin"]

    start_date_str = data.get("start_date")
    end_date_str = data.get("end_date")
    start_date = None
    end_date = None
    if start_date_str:
        try:
            start_date = datetime.fromisoformat(start_date_str)
        except Exception:
            pass
    if end_date_str:
        try:
            end_date = datetime.fromisoformat(end_date_str)
        except Exception:
            pass

    campaign = SocialCampaign(
        user_id=current_user.id,
        name=name,
        objective=objective,
        target_audience=target_audience,
        start_date=start_date,
        end_date=end_date,
        platforms_json=json.dumps(platforms),
        content_strategy=data.get("content_strategy", ""),
        creative_requirements=data.get("creative_requirements", ""),
        status="active"
    )
    db.session.add(campaign)
    db.session.commit()

    # Autogenerate posts if requested
    autogen = data.get("autogenerate_posts") in (True, "true", "on", "1")
    created_posts = []
    if autogen:
        created_posts = generate_campaign_posts(campaign.id, current_user.id, posts_count=4)

    flash(f"Campaign '{name}' created with {len(created_posts)} autonomous posts scheduled.", "success")
    if request.is_json:
        return jsonify({"ok": True, "campaign_id": campaign.id, "posts_count": len(created_posts)})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/campaigns/<int:campaign_id>/generate-posts', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_generate_campaign_posts_route(campaign_id):
    """Trigger AI generation of cohesive campaign posts."""
    from services.social_engine import generate_campaign_posts
    posts = generate_campaign_posts(campaign_id, current_user.id, posts_count=4)
    flash(f"Generated {len(posts)} scheduled posts for this campaign.", "success")
    if request.is_json:
        return jsonify({"ok": True, "posts_count": len(posts)})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/campaigns/<int:campaign_id>/delete', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_delete_campaign(campaign_id):
    """Delete marketing campaign and unlink associated posts."""
    from models import SocialCampaign
    campaign = SocialCampaign.query.filter_by(id=campaign_id, user_id=current_user.id).first_or_404()
    db.session.delete(campaign)
    db.session.commit()
    flash("Campaign deleted.", "info")
    if request.is_json:
        return jsonify({"ok": True})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/posts/<int:post_id>/edit', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_edit_post(post_id):
    """Update post caption, CTA, hashtags, or scheduled time, and recalculate QA score."""
    from models import SocialPost
    from services.social_qa import run_social_quality_audit
    post = SocialPost.query.filter_by(id=post_id, user_id=current_user.id).first_or_404()
    data = request.form.to_dict() or request.get_json() or {}

    if data.get("caption"):
        post.caption = data.get("caption").strip()
    if data.get("call_to_action"):
        post.call_to_action = data.get("call_to_action").strip()
    if data.get("hashtags"):
        post.hashtags = data.get("hashtags").strip()
    if data.get("title"):
        post.title = data.get("title").strip()

    if data.get("scheduled_at"):
        try:
            post.scheduled_at = datetime.fromisoformat(data.get("scheduled_at"))
            for job in post.jobs:
                job.scheduled_time = post.scheduled_at
        except Exception:
            pass

    # Recalculate QA score
    qa = run_social_quality_audit(
        caption=post.caption,
        platform=post.platform,
        content_format=post.content_format,
        media_url=post.media_url,
        call_to_action=post.call_to_action
    )
    post.quality_score = qa["score"]
    post.quality_checks_json = json.dumps(qa["checks"])
    if qa["passed"] and post.status in ("retry_pending", "failed"):
        post.status = "scheduled"

    db.session.commit()
    flash(f"Post #{post.id} updated (QA Score: {post.quality_score}%).", "success")
    if request.is_json:
        return jsonify({"ok": True, "post_id": post.id, "quality_score": post.quality_score})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/creative/generate', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_generate_creative_route():
    """Generate image or video creative directly in the Creative Studio via Hugging Face."""
    from models import SocialMediaAsset
    from services.social_creative_hf import generate_social_image, generate_social_video
    data = request.get_json() or request.form.to_dict() or {}

    prompt = data.get("prompt", "").strip()
    if not prompt:
        return jsonify({"ok": False, "error": "Creative prompt is required."}), 400

    media_type = data.get("media_type", "image")
    aspect_ratio = data.get("aspect_ratio", "1:1")
    model_override = data.get("model")

    if media_type == "video":
        result = generate_social_video(prompt, duration_seconds=5, aspect_ratio=aspect_ratio, model_override=model_override)
    else:
        result = generate_social_image(prompt, aspect_ratio=aspect_ratio, model_override=model_override, fallback_to_flyer=True)

    if result.get("ok"):
        asset = SocialMediaAsset(
            user_id=current_user.id,
            media_type=result.get("media_type", media_type),
            public_url=result.get("media_url"),
            provider=result.get("provider", "huggingface"),
            model_name=result.get("model_name"),
            dimensions=result.get("dimensions", "1080x1080"),
            duration_seconds=result.get("duration_seconds", 5 if media_type == "video" else None),
            status="ready"
        )
        db.session.add(asset)
        db.session.commit()
        return jsonify({
            "ok": True,
            "asset_id": asset.id,
            "media_url": asset.public_url,
            "media_type": asset.media_type,
            "provider": asset.provider,
            "model_name": asset.model_name
        })
    else:
        return jsonify({"ok": False, "error": result.get("error", "Creative generation failed.")}), 500


@main.route('/automations/assets/<asset_id>/media')
@login_required
def workflow_asset_media(asset_id):
    from models import WorkflowAsset

    asset = WorkflowAsset.query.filter_by(legacy_id=asset_id).first_or_404()
    if not asset.workflow or asset.workflow.user_id != current_user.id:
        abort(404)
    media_url = asset.file_url or asset.thumbnail_url
    content_type = {
        'image': 'image/jpeg',
        'video': 'video/mp4',
        'voice': 'audio/mpeg',
    }.get(asset.asset_type)
    if not media_url or not content_type:
        abort(404)
    return _proxy_generated_media(
        media_url,
        f'afrigen-automation-{asset.legacy_id}',
        content_type,
    )


@main.route('/automations/<log_id>')
@login_required
def automation_run_details(log_id):
    from services.automation import get_workflow_run, get_assets_for_run

    run = get_workflow_run(log_id)
    if run and run.get('workflow_id'):
        from models import Workflow
        workflow = Workflow.query.filter_by(
            legacy_id=run['workflow_id'], user_id=current_user.id
        ).first()
        if not workflow:
            run = None
    if not run:
        flash('Run details not found.', 'danger')
        return redirect(url_for('main.automations'))

    assets = get_assets_for_run(log_id)
    
    return render_template('main/automation_run_details.html', run=run, assets=assets)

@main.route('/assistant')
@login_required
def assistant():
    return render_template('main/assistant.html')

@main.route('/api/publishing/accounts', methods=['GET'])
@login_required
def publishing_accounts():
    from models import ConnectedAccount
    accounts = ConnectedAccount.query.filter_by(
        user_id=current_user.id, status='connected'
    ).order_by(ConnectedAccount.provider).all()
    accounts = [account for account in accounts if account.provider != 'facebook']
    return jsonify({
        'accounts': [
            {'provider': account.provider, 'name': account.account_name or account.provider.title()}
            for account in accounts
        ]
    })

@main.route('/api/publishing/publish', methods=['POST'])
@login_required
def publish_generated_content():
    from models import ConnectedAccount, PublishingRetryQueue, UserContent

    data = request.get_json(silent=True) or {}
    provider = (data.get('provider') or '').strip().lower()
    media_url = (data.get('media_url') or '').strip()
    generation_id = data.get('generation_id')
    if generation_id:
        media_type = data.get('media_type')
        if media_type not in ('video', 'image'):
            return jsonify({'ok': False, 'error': 'Choose a supported media type.'}), 400
        generation = Generation.query.filter_by(
            id=generation_id,
            user_id=current_user.id,
            status='completed',
        ).first()
        if not generation:
            return jsonify({'ok': False, 'error': 'Creation not found.'}), 404
        media_url = generation.video_url if media_type == 'video' else generation.image_url
        if not media_url:
            return jsonify({'ok': False, 'error': 'Media is not available.'}), 404
    if not provider or not media_url:
        return jsonify({'ok': False, 'error': 'A provider and media URL are required.'}), 400
    if not _is_safe_media_url(media_url):
        return jsonify({'ok': False, 'error': 'The media URL is not allowed.'}), 400
    data['media_url'] = media_url
    if provider == 'facebook':
        return jsonify({
            'ok': False,
            'error': 'Facebook integration has been discontinued.'
        }), 410

    account = ConnectedAccount.query.filter_by(
        user_id=current_user.id, provider=provider, status='connected'
    ).first()
    if not account:
        return jsonify({'ok': False, 'error': 'That account is not connected.'}), 404

    ok_title, title = validate_clean_text(data.get('title') or 'Created with Afrigen', field_name='Title', max_length=300)
    ok_body, body_text = validate_clean_text(data.get('text'), field_name='Post text', max_length=5000)
    if not ok_title or not ok_body:
        return jsonify({'ok': False, 'error': title if not ok_title else body_text}), 400
    content = UserContent(
        user_id=current_user.id,
        content_type=data.get('media_type') or 'video',
        title=title or 'Created with Afrigen',
        body=body_text,
        file_url=media_url,
        status='draft',
        source='manual_publish',
    )
    db.session.add(content)
    db.session.flush()

    action = data.get('action', 'publish_now')
    if action == 'schedule':
        scheduled_for = data.get('scheduled_for')
        try:
            next_attempt = datetime.fromisoformat(scheduled_for.replace('Z', '+00:00'))
            if next_attempt.tzinfo is None:
                next_attempt = next_attempt.replace(tzinfo=timezone.utc)
        except (AttributeError, ValueError):
            db.session.rollback()
            return jsonify({'ok': False, 'error': 'Choose a valid schedule time.'}), 400
        if next_attempt <= datetime.now(timezone.utc):
            db.session.rollback()
            return jsonify({'ok': False, 'error': 'Schedule time must be in the future.'}), 400

        db.session.add(PublishingRetryQueue(
            user_id=current_user.id,
            content_id=content.id,
            provider=provider,
            status='pending',
            next_attempt=next_attempt,
        ))
        db.session.commit()
        return jsonify({'ok': True, 'scheduled': True, 'message': 'Publishing scheduled.'})

    try:
        from services.connected_accounts.provider_registry import get_adapter
        result = get_adapter(provider).publish(current_user.id, content, data)
        logger.info("PUBLISH provider=%s user_id=%s status=%s", provider, current_user.id, 'success' if result.get('ok') else 'failed')
        if result.get('ok'):
            content.status = 'published'
            content.published_to = provider
            content.published_at = datetime.now(timezone.utc)
        db.session.commit()
        return jsonify(result)
    except Exception as exc:
        logger.error("PUBLISH provider=%s user_id=%s status=error type=%s", provider, current_user.id, type(exc).__name__)
        db.session.rollback()
        return jsonify({'ok': False, 'error': 'Publishing failed. Please try again.'}), 500

@main.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    from models import ServiceCredential, db
    from utils.encryption import encrypt_token
    from werkzeug.security import generate_password_hash
    from routes.auth import verify_user_password
    import json

    if request.method == 'POST':
        section = request.form.get('section')
        if section == 'account':
            current_password = request.form.get('current_password') or ''
            new_password = request.form.get('new_password') or ''
            confirm_password = request.form.get('confirm_password') or ''

            if not verify_user_password(current_user.password, current_password):
                flash('Your current password is incorrect.', 'danger')
                return redirect(url_for('main.settings'))
            if len(new_password) < 8 or len(new_password) > 256:
                flash('Your new password must be between 8 and 256 characters long.', 'danger')
                return redirect(url_for('main.settings'))
            if new_password != confirm_password:
                flash('The new passwords do not match.', 'danger')
                return redirect(url_for('main.settings'))

            current_user.password = generate_password_hash(new_password)
            db.session.commit()
            flash('Your password has been updated successfully.', 'success')
            return redirect(url_for('main.settings'))

        if section == 'notifications':
            current_user.email_notifications = bool(request.form.get('email_notifications') in ('on', 'true', '1', True))
            current_user.marketing_emails = bool(request.form.get('marketing_emails') in ('on', 'true', '1', True))
            current_user.product_updates = bool(request.form.get('product_updates') in ('on', 'true', '1', True))
            db.session.commit()
            try:
                from services.newsletter import sync_user_email_preferences
                sync_user_email_preferences(current_user)
            except Exception as exc:
                logger.warning("Could not sync newsletter preferences: %s", exc)
            flash('Notification preferences saved.', 'success')
            return redirect(url_for('main.settings'))

    # Load service credentials for UI
    creds = ServiceCredential.query.filter_by(user_id=current_user.id).all()
    service_creds = {}
    for c in creds:
        c.metadata_dict = json.loads(c.metadata_json) if c.metadata_json else {}
        service_creds[c.provider] = c

    return render_template('main/settings.html', service_creds=service_creds)

@main.route('/settings/credentials/save', methods=['POST'])
@login_required
def save_service_credential():
    from models import ServiceCredential, db
    from utils.encryption import encrypt_token
    import json
    
    service_type = request.form.get("service_type")
    provider_target = request.form.get("provider_target")
    allowed_email_targets = {'smtp', 'resend', 'mailgun', 'sendgrid'}
    if service_type != 'email' or provider_target not in allowed_email_targets:
        abort(404)
        
    cred = ServiceCredential.query.filter_by(user_id=current_user.id, provider=provider_target).first()
    if not cred:
        cred = ServiceCredential(user_id=current_user.id, provider=provider_target, service_type=service_type)
        db.session.add(cred)
        
    # Handle SMTP specifically
    if provider_target == 'smtp':
        ok_host, smtp_host = validate_clean_text(request.form.get("smtp_host"), field_name="SMTP host", required=True, max_length=255)
        ok_user, smtp_user = validate_clean_text(request.form.get("smtp_username"), field_name="SMTP username", required=True, max_length=255)
        raw_port = (request.form.get("smtp_port") or "587").strip()
        try:
            smtp_port_int = int(raw_port)
            if not 1 <= smtp_port_int <= 65535:
                raise ValueError()
        except (TypeError, ValueError):
            flash("SMTP port must be a number between 1 and 65535.", "danger")
            return redirect(url_for('main.settings'))
        if not ok_host or not ok_user:
            flash(smtp_host if not ok_host else smtp_user, "danger")
            return redirect(url_for('main.settings'))
        smtp_pass = request.form.get("smtp_password")
        
        if smtp_pass and smtp_pass != "********":
            cred.encrypted_key = encrypt_token(smtp_pass)
            
        cred.metadata_json = json.dumps({
            "host": smtp_host,
            "port": str(smtp_port_int),
            "username": smtp_user
        })
    else:
        # Standard API Key (e.g. openai, anthropic, resend)
        key = request.form.get(f"{provider_target}_key")
        if key and key != "********":
            cred.encrypted_key = encrypt_token(key)
            
    db.session.commit()
    flash(f"{provider_target.capitalize()} credentials saved successfully.", "success")
    
    return redirect(url_for('main.settings'))

@main.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    if request.method == 'POST':
        ok_username, new_username = validate_clean_text(
            request.form.get('username') if 'username' in request.form else current_user.username,
            field_name='Username',
            required=True,
            min_length=2,
            max_length=80,
        )
        ok_email, new_email = validate_email_input(
            request.form.get('email') if 'email' in request.form else current_user.email,
            required=True,
        )

        if not ok_username:
            flash(new_username, 'danger')
            return redirect(url_for('main.profile'))
        if not ok_email:
            flash(new_email, 'danger')
            return redirect(url_for('main.profile'))

        existing_username = User.query.filter(User.username == new_username, User.id != current_user.id).first()
        if existing_username:
            flash('This username is already taken. Please choose another one.', 'danger')
            return redirect(url_for('main.profile'))

        existing_email = User.query.filter(User.email == new_email, User.id != current_user.id).first()
        if existing_email:
            flash('This email is already registered to another account.', 'danger')
            return redirect(url_for('main.profile'))

        old_email = (current_user.email or '').strip().lower()
        email_changed = old_email != new_email.lower()
        current_user.username = new_username
        current_user.email = new_email

        profile_picture_file = request.files.get('profile_picture')
        if profile_picture_file and profile_picture_file.filename:
            ok_upload, ext_or_err = validate_image_upload(
                profile_picture_file,
                max_bytes=min(5 * 1024 * 1024, current_app.config.get('MAX_CONTENT_LENGTH', 10 * 1024 * 1024)),
            )
            if not ok_upload:
                flash(ext_or_err, 'danger')
                return redirect(url_for('main.profile'))

            extension = ext_or_err
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    suffix=f'.{extension}', delete=False
                ) as temp_file:
                    temp_path = temp_file.name
                profile_picture_file.save(temp_path)
                import fal_client
                profile_picture_url = fal_client.upload_file(temp_path)
                if not profile_picture_url:
                    raise RuntimeError('Fal did not return a profile image URL.')
                current_user.profile_picture = profile_picture_url
            except Exception:
                current_app.logger.exception('Profile picture upload failed')
                flash('Profile picture upload failed. Please try again.', 'danger')
                return redirect(url_for('main.profile'))
            finally:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('Something went wrong while saving your profile. Please try again.', 'danger')
            return redirect(url_for('main.profile'))

        flash('Profile updated successfully.', 'success')
        return redirect(url_for('main.profile'))

    return render_template('main/profile.html')

@main.route('/automation/build')
@login_required
def build_automation():
    from models import Brand, Campaign
    brand_id = request.args.get('brand_id') or None
    if brand_id:
        try:
            brand_id = int(brand_id)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Invalid brand ID."}), 400
    brand = None
    if brand_id:
        brand = Brand.query.filter_by(id=brand_id, user_id=current_user.id).first()
        if not brand:
            return jsonify({"ok": False, "error": "Selected brand was not found."}), 400
    campaigns = Campaign.query.filter_by(user_id=current_user.id).order_by(Campaign.created_at.desc()).all()
    brands = Brand.query.filter_by(user_id=current_user.id).order_by(Brand.name.asc()).all()
    return render_template('main/automation_builder.html', brand=brand, brands=brands, campaigns=campaigns)

@main.route('/campaign/build')
@login_required
def build_campaign():
    from models import Brand
    brands = Brand.query.filter_by(user_id=current_user.id).order_by(Brand.name.asc()).all()
    return render_template('main/campaign_builder.html', brands=brands)

@main.route('/campaign/<campaign_id>')
@login_required
def campaign_detail(campaign_id):
    from models import Campaign

    campaign = None
    if str(campaign_id).isdigit():
        campaign = Campaign.query.filter_by(id=int(campaign_id), user_id=current_user.id).first()
    else:
        campaign = Campaign.query.filter_by(title=campaign_id, user_id=current_user.id).first()

    if not campaign:
        flash('Campaign not found.', 'danger')
        return redirect(url_for('main.campaigns'))

    return render_template('main/campaign_dashboard.html', campaign_id=campaign.id)

# AI assistant endpoint
@main.route('/api/copilot', methods=['GET', 'POST'])
@login_required
def copilot_chat():
    data = request.get_json(silent=True) or {}
    ok_msg, message = validate_clean_text(data.get('message'), field_name='Prompt', required=True, max_length=4000)
    history = data.get('history') or []
    if not isinstance(history, list):
        return jsonify({"message": "Invalid conversation history.", "actions": []}), 400

    if not ok_msg:
        return jsonify({"message": message if 'script' in message.lower() else "Please send a prompt to begin.", "actions": []}), 400

    try:
        from services.copilot import process_copilot_request
        response = process_copilot_request(message, conversation_history=history)
        if not isinstance(response, dict):
            raise ValueError("Copilot response was not valid JSON.")
        return jsonify({
            "message": response.get("message") or "I can help with that.",
            "actions": response.get("actions") or []
        })
    except Exception as exc:
        print(f"COPILOT_ROUTE_ERROR: {exc}")
        return jsonify({
            "message": "I’m sorry, I’m having trouble responding right now. Please try again in a moment.",
            "actions": []
        }), 500

@main.route('/api/automations', methods=['GET'])
@login_required
def api_automations_list():
    from services.automation import get_workflows, get_logs
    workflows = get_workflows(user_id=current_user.id)
    logs = get_logs(user_id=current_user.id)
    return jsonify({"workflows": workflows, "logs": logs})

@main.route('/api/automations/run/<workflow_id>', methods=['POST'])
@login_required
def api_automations_run(workflow_id):
    from services.automation import trigger_workflow_async, get_workflows

    workflows = get_workflows(user_id=current_user.id)
    if not any(workflow.get('id') == workflow_id for workflow in workflows):
        return jsonify({"ok": False, "error": "Workflow not found"}), 404


    trigger_workflow_async(workflow_id, user_id=current_user.id)
    return jsonify({"ok": True, "workflow_id": workflow_id, "status": "started"})

@main.route('/api/automations/<workflow_id>', methods=['DELETE'])
@login_required
def api_automations_delete(workflow_id):
    from services.automation import delete_workflow
    delete_workflow(workflow_id, user_id=current_user.id)
    return jsonify({"ok": True})

@main.route('/api/automations/save', methods=['POST'])
@login_required
def api_automations_save():
    from services.automation import save_workflow
    data = request.get_json(silent=True) or {}

    ok_name, wf_name = validate_clean_text(data.get('name'), field_name='Workflow name', required=True, max_length=200)
    if not ok_name:
        return jsonify({"ok": False, "error": wf_name}), 400
    nodes = data.get("nodes", [])
    if not isinstance(nodes, list) or len(nodes) > 50:
        return jsonify({"ok": False, "error": "Invalid workflow nodes."}), 400
    for node in nodes:
        if not isinstance(node, dict):
            return jsonify({"ok": False, "error": "Invalid workflow node."}), 400
        for key in ("prompt", "text", "label"):
            if key in node and contains_script_payload(node.get(key)):
                return jsonify({"ok": False, "error": "Workflow node contains disallowed script content."}), 400

    # Attach campaign and brand context when provided
    from models import Brand, Campaign
    brand_id = data.get('brand_id') or None
    if brand_id:
        try:
            brand_id = int(brand_id)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Invalid brand ID."}), 400
    brand = None
    if brand_id:
        brand = Brand.query.filter_by(id=brand_id, user_id=current_user.id).first()
        if not brand:
            return jsonify({"ok": False, "error": "Selected brand was not found."}), 400
    campaign_id = data.get('campaign_id') or None
    if campaign_id:
        campaign = Campaign.query.filter_by(id=campaign_id, user_id=current_user.id).first()
        if not campaign:
            return jsonify({"ok": False, "error": "Selected campaign was not found."}), 400
        if brand_id and campaign.brand_id not in (None, brand_id):
            return jsonify({"ok": False, "error": "Campaign and brand do not match."}), 400

    workflow_data = {
        "id": data.get("id") or None,
        "name": data.get("name"),
        "trigger": data.get("trigger", "manual"),
        "nodes": data.get("nodes", []),
        "created_at": data.get("created_at"),
        "user_id": current_user.id,
        "brand_id": brand_id,
        "campaign_id": campaign_id,
        "brand": {
            "name": brand.name if brand else None,
            "primary_color": brand.primary_color if brand else None,
            "secondary_color": brand.secondary_color if brand else None,
            "accent_color": brand.accent_color if brand else None,
            "typography": brand.typography if brand else None,
        } if brand else None,
    }

    try:
        saved = save_workflow(workflow_data, user_id=current_user.id)
    except PermissionError:
        return jsonify({"ok": False, "error": "Workflow not found"}), 404
    return jsonify({"ok": True, "workflow": saved})

@main.route('/api/campaigns/plan', methods=['POST'])
@login_required
def api_campaign_plan():
    from flask import jsonify
    from models import Brand, Campaign, db
    from services.workflow_planner import workflow_planner

    data = request.get_json(silent=True) or {}
    ok_name, name = validate_clean_text(data.get('name') or data.get('title') or 'New Campaign', field_name='Campaign name', required=True, max_length=200)
    ok_goal, business_goal = validate_clean_text(data.get('goal') or data.get('business_goal'), field_name='Goal', required=True, max_length=2000)
    ok_aud, target_audience = validate_clean_text(data.get('target_audience'), field_name='Target audience', max_length=500)
    ok_ind, industry = validate_clean_text(data.get('industry'), field_name='Industry', max_length=120)
    ok_tone, tone = validate_clean_text(data.get('tone'), field_name='Tone', max_length=120)
    for valid, err in ((ok_name, name), (ok_goal, business_goal), (ok_aud, target_audience), (ok_ind, industry), (ok_tone, tone)):
        if not valid:
            return jsonify({"ok": False, "error": err}), 400


    brand_id = data.get('brand_id') or None
    if brand_id and not Brand.query.filter_by(id=brand_id, user_id=current_user.id).first():
        return jsonify({"ok": False, "error": "Selected brand was not found."}), 400

    campaign = Campaign(
        user_id=current_user.id,
        brand_id=brand_id,
        title=name,
        goal=business_goal,
        business_goal=business_goal,
        target_audience=target_audience or None,
        industry=industry or None,
        tone=tone or None,
    )
    db.session.add(campaign)
    db.session.commit()

    workflow_planner.create_plan(campaign)

    deliverables_requested = data.get('deliverables_requested') or []
    deliverables = []
    for index, deliverable in enumerate(deliverables_requested):
        if deliverable == 'image':
            deliverables.append({
                'id': f'{campaign.id}-image-{index}',
                'name': 'Promotional Image',
                'type': 'image',
                'prompt': f'Create a compelling image for {campaign.title or business_goal}.',
                'status': 'pending'
            })
        elif deliverable == 'video':
            deliverables.append({
                'id': f'{campaign.id}-video-{index}',
                'name': 'Promotional Video',
                'type': 'video',
                'prompt': f'Create a short promotional video for {campaign.title or business_goal}.',
                'status': 'pending'
            })
        else:
            deliverables.append({
                'id': f'{campaign.id}-content-{index}',
                'name': 'Social Copy',
                'type': 'content',
                'prompt': f'Create content for {campaign.title or business_goal}.',
                'status': 'pending'
            })

    strategy = {
        'theme': f'Position {campaign.title or business_goal} around a clear value proposition.',
        'key_messages': [
            f'{business_goal} with a strong narrative.',
            'Highlight audience benefits and social proof.',
            'Use a clear call to action.'
        ],
        'call_to_action': 'Learn more or get started today.',
        'suggested_hashtags': ['#marketing', '#growth', '#ai']
    }

    return jsonify({
        'ok': True,
        'campaign_id': campaign.id,
        'status': campaign.status,
        'strategy': strategy,
        'deliverables': deliverables
    })
 if currency == 'USD' else '₦',
    )


def _initialize_paystack_payment(amount, metadata_extra=None, currency='NGN'):
    """Initialize a Paystack checkout in a server-selected, allowlisted currency."""
    from services.pricing import is_paystack_usd_enabled
    currency = (currency or 'NGN').upper()
    if currency not in {'NGN', 'USD'} or (currency == 'USD' and not is_paystack_usd_enabled()):
        flash('This payment currency is not currently available.', 'warning')
        return redirect(url_for('main.upgrade'))
    headers = {
        "Authorization": f"Bearer {os.environ.get('PAYSTACK_SECRET_KEY')}",
        "Content-Type": "application/json"
    }
    metadata = {
        "user_id": current_user.id,
        "username": current_user.username,
        "currency": currency,
    }
    if metadata_extra:
        metadata.update(metadata_extra)
    data = {
        "email": current_user.email,
        "amount": amount,
        "currency": currency,
        "callback_url": url_for('main.payment_callback', _external=True),
        "metadata": metadata
    }
    try:
        response = http_requests.post(
            "https://api.paystack.co/transaction/initialize",
            headers=headers, json=data, timeout=10
        )
        result = response.json()
    except (http_requests.RequestException, ValueError):
        logger.exception("Paystack checkout initialization failed")
        flash('We could not start checkout. Please try again.', 'danger')
        return redirect(url_for('main.upgrade', currency=currency))
    if result.get('status') and result.get('data', {}).get('authorization_url'):
        return redirect(result['data']['authorization_url'])
    flash('Payment initialization failed. Please try again.', 'danger')
    return redirect(url_for('main.upgrade', currency=currency))


def _start_subscription_checkout(tier, annual=False):
    from services.pricing import (
        get_subscription_pricing, get_usd_subscription_pricing,
        is_paystack_usd_enabled,
    )
    currency = (request.form.get('currency') or 'NGN').upper()
    if currency not in {'NGN', 'USD'}:
        abort(400)
    if currency == 'USD':
        usd_prices = get_usd_subscription_pricing()
        if not is_paystack_usd_enabled() or not all(usd_prices.values()):
            flash('USD checkout is not currently available.', 'warning')
            return redirect(url_for('main.upgrade'))
        key = f"{tier}_{'annual' if annual else 'monthly'}_usd_cents"
        amount = usd_prices[key]
    else:
        prices = get_subscription_pricing()
        key = f"{tier}_{'annual' if annual else 'monthly'}_kobo"
        amount = prices[key]
    if not isinstance(amount, int) or amount <= 0:
        flash('This subscription price is not configured.', 'warning')
        return redirect(url_for('main.upgrade', currency=currency))
    return _initialize_paystack_payment(
        amount,
        {"plan": tier, "billing_cycle": "annual" if annual else "monthly"},
        currency=currency,
    )


@main.route('/payment/initialize', methods=['POST'])
@login_required
def initialize_payment():
    return _start_subscription_checkout('creator')


@main.route('/payment/initialize/annual', methods=['POST'])
@login_required
def initialize_payment_annual():
    return _start_subscription_checkout('creator', annual=True)


@main.route('/payment/initialize/studio', methods=['POST'])
@login_required
def initialize_payment_studio():
    return _start_subscription_checkout('studio')


@main.route('/payment/initialize/studio/annual', methods=['POST'])
@login_required
def initialize_payment_studio_annual():
    return _start_subscription_checkout('studio', annual=True)


@main.route('/payment/initialize/director', methods=['POST'])
@login_required
def initialize_payment_director():
    return _start_subscription_checkout('director')


@main.route('/payment/initialize/director/annual', methods=['POST'])
@login_required
def initialize_payment_director_annual():
    return _start_subscription_checkout('director', annual=True)


@main.route('/payment/callback')
@login_required
def payment_callback():
    reference = request.args.get('reference')
    if not reference:
        flash('Payment reference not found!', 'danger')
        return redirect(url_for('main.upgrade'))

    headers = {"Authorization": f"Bearer {os.environ.get('PAYSTACK_SECRET_KEY')}"}
    response = http_requests.get(
        f"https://api.paystack.co/transaction/verify/{reference}",
        headers=headers, timeout=10
    )
    result = response.json()
    data = result.get('data', {}) if result.get('status') else {}
    amount = data.get('amount')

    # Verify payment status, payer email, metadata user_id, AND that the amount
    # is one we actually charge (so the tier can't be downgraded by paying less).
    from services.pricing import get_subscription_payment_details
    payment_details = get_subscription_payment_details(amount)
    verified = (
        result.get('status')
        and data.get('status') == 'success'
        and data.get('currency') == 'NGN'
        and data.get('customer', {}).get('email', '').strip().lower() == current_user.email.strip().lower()
        and str((data.get('metadata') or {}).get('user_id')) == str(current_user.id)
        and payment_details is not None
    )

    if not verified:
        flash('Payment verification failed!', 'danger')
        return redirect(url_for('main.upgrade'))

    # Idempotency: each Paystack reference may grant credits exactly once.
    # Without this, revisiting an old successful callback URL would refill
    # credits for free (Paystack keeps returning "success" for the reference).
    if Payment.query.filter_by(reference=reference).first():
        flash('This payment has already been applied. ⭐', 'info')
        return redirect(url_for('main.dashboard'))

    # Tier and credits are resolved from the same configurable price table
    # used by checkout and the public pricing pages.
    new_plan, grant, is_annual = payment_details
    current_user.plan = new_plan
    current_user.credits = (current_user.credits or 0) + grant
    from models import CreditLedger
    db.session.add(CreditLedger(user_id=current_user.id, delta=grant, reason=f'Paystack {new_plan} {"annual" if is_annual else "monthly"} grant'))
    db.session.add(Payment(
        user_id=current_user.id,
        reference=reference,
        amount=amount,
        plan='annual' if is_annual else 'monthly'
    ))

    try:
        db.session.commit()
    except IntegrityError:
        # Reference was recorded concurrently (e.g. the webhook beat us to it).
        db.session.rollback()
        flash('This payment has already been applied. ⭐', 'info')
        return redirect(url_for('main.dashboard'))

    try:
        from services.email import send_pro_upgrade_email
        send_pro_upgrade_email(current_user.email, current_user.username)
    except Exception as e:
        print(f"Email error: {e}")
    flash(f'Payment successful! Welcome to {new_plan.title()}! ⭐', 'success')
    return redirect(url_for('main.dashboard'))


# ---------- Downloads with ad gate ----------
@main.route('/download/<int:generation_id>')
@login_required
def download_video(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)

    if not generation.video_url:
        flash('Video not available.', 'danger')
        return redirect(url_for('main.history'))

    if current_user.plan == 'pro':
        return redirect(url_for('main.download_video_file', generation_id=generation.id))

    if not generation.ad_watched:
        return redirect(url_for('main.watch_ad', generation_id=generation.id))

    return redirect(url_for('main.download_video_file', generation_id=generation.id))


@main.route('/watch-ad/<int:generation_id>')
@login_required
def watch_ad(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)

    # Set a session token to prove the user actually visited the ad page
    session[f'ad_started_{generation.id}'] = True
    return render_template('main/watch_ad.html', generation=generation)


@main.route('/unlock-download/<int:generation_id>', methods=['POST'])
@login_required
def unlock_download(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)

    # Pro users should not be here; redirect them directly to download
    if current_user.plan == 'pro':
        return redirect(url_for('main.download_video', generation_id=generation.id))

    # Verify the user came from the ad page
    if not session.pop(f'ad_started_{generation.id}', None):
        abort(403)

    generation.ad_watched = True
    db.session.commit()
    return redirect(url_for('main.download_video_file', generation_id=generation.id))


# ---------- Saved prompts, referrals, contact, docs ----------
@main.route('/save-prompt', methods=['POST'])
@login_required
def save_prompt():
    data = request.get_json(silent=True) or {}
    ok_orig, original = validate_clean_text(data.get('original'), field_name='Original prompt', required=True, max_length=4000)
    ok_ref, refined = validate_clean_text(data.get('refined'), field_name='Refined prompt', max_length=4000)
    if not ok_orig:
        return jsonify({"success": False, "error": original}), 400
    if not ok_ref:
        return jsonify({"success": False, "error": refined}), 400
    prompt_type = (data.get('type') or 'video').strip().lower()
    if prompt_type not in {'video', 'image', 'voice', 'animate'}:
        prompt_type = 'video'
    style = (data.get('style') or 'cinematic').strip().lower()[:50]
    saved = SavedPrompt(
        user_id=current_user.id,
        original_prompt=original,
        refined_prompt=refined or original,
        prompt_type=prompt_type,
        style=style
    )
    db.session.add(saved)
    db.session.commit()
    return jsonify({"success": True, "message": "Prompt saved!"})


@main.route('/saved-prompts')
@login_required
def saved_prompts():
    prompts = SavedPrompt.query.filter_by(
        user_id=current_user.id
    ).order_by(SavedPrompt.created_at.desc()).all()
    return render_template('main/saved_prompts.html', prompts=prompts)


@main.route('/referral')
@login_required
def referral():
    referral = Referral.query.filter_by(
        referrer_id=current_user.id, is_used=False
    ).first()
    if not referral:
        referral = Referral(
            referrer_id=current_user.id,
            referral_code=generate_referral_code()
        )
        db.session.add(referral)
        db.session.commit()

    referral_link = url_for('auth.register', ref=referral.referral_code, _external=True)

    # Get all successful referrals
    used_referrals = Referral.query.filter_by(
        referrer_id=current_user.id,
        is_used=True
    ).all()

    # Get referred users
    referred_users = []
    for r in used_referrals:
        if r.referred_id:
            from models import User
            user = User.query.get(r.referred_id)
            if user:
                referred_users.append({
                    "username": user.username,
                    "joined": user.created_at.strftime('%b %d, %Y'),
                    "plan": user.plan
                })

    total_referrals = len(used_referrals)
    videos_earned = total_referrals

    return render_template('main/referral.html',
        referral_link=referral_link,
        referral_code=referral.referral_code,
        referred_users=referred_users,
        total_referrals=total_referrals,
        videos_earned=videos_earned
    )


@main.route('/contact', methods=['GET', 'POST'])
@limiter.limit("10 per hour", methods=["POST"])
def contact():
    if request.method == 'POST':
        ok_name, name = validate_clean_text(request.form.get('name'), field_name='Name', required=True, max_length=120)
        ok_email, email = validate_email_input(request.form.get('email'), required=True)
        ok_msg, message = validate_clean_text(request.form.get('message'), field_name='Message', required=True, max_length=2000)
        if not ok_name:
            flash(name, 'danger')
            return redirect(url_for('main.contact'))
        if not ok_email:
            flash(email, 'danger')
            return redirect(url_for('main.contact'))
        if not ok_msg:
            flash(message, 'danger')
            return redirect(url_for('main.contact'))
        try:
            from services.email import send_contact_email
            send_contact_email(name, email, message)
            flash('Message sent successfully!', 'success')
        except Exception as e:
            logger.warning("Contact email error: %s", redact_sensitive_data(str(e)))
            flash('Message received! We will get back to you soon.', 'success')
        return redirect(url_for('main.contact'))
    return render_template('main/contact.html')


@main.route('/feedback', methods=['GET', 'POST'])
@limiter.limit("15 per hour", methods=["POST"])
def feedback():
    if request.method == 'POST':
        raw_rating = request.form.get('rating')
        try:
            rating_int = int(raw_rating)
            if not 1 <= rating_int <= 5:
                raise ValueError()
            rating = str(rating_int)
        except (TypeError, ValueError):
            flash('Please choose a rating between 1 and 5.', 'danger')
            return redirect(url_for('main.feedback'))
        ok_fb, feedback_text = validate_clean_text(request.form.get('feedback'), field_name='Feedback', required=True, max_length=2000)
        ok_feat, feature = validate_clean_text(request.form.get('feature'), field_name='Feature', max_length=120)
        if not ok_fb:
            flash(feedback_text, 'danger')
            return redirect(url_for('main.feedback'))
        if not ok_feat:
            flash(feature, 'danger')
            return redirect(url_for('main.feedback'))
        try:
            from services.email import send_feedback_email
            send_feedback_email(
                current_user.email if current_user.is_authenticated else 'Anonymous',
                rating, feedback_text, feature
            )
            flash('Thank you for your feedback! 🙏', 'success')
        except Exception as e:
            logger.warning("Feedback email error: %s", redact_sensitive_data(str(e)))
            flash('Thank you for your feedback! 🙏', 'success')
        return redirect(url_for('main.feedback'))
    return render_template('main/feedback.html')


@main.route('/docs')
def docs():
    from services.pricing import get_subscription_pricing
    prices = get_subscription_pricing()
    subscription_prices = {key: value // 100 for key, value in prices.items()}
    return render_template('main/docs.html', subscription_prices=subscription_prices)


@main.route('/blog')
def blog():
    from services.blog import get_all_posts
    return render_template('main/blog.html', posts=get_all_posts())


@main.route('/blog/<slug>')
def blog_post(slug):

    if not slug or slug.strip().lower() == 'null':
        return redirect(url_for('main.blog'))
    from services.blog import get_post
    post = get_post(slug)
    if not post:
        abort(404)
    return render_template('main/blog_post.html', post=post)


# ---------- Blog draft review (admin only) ----------

@main.route('/admin/blog')
@admin_required
def admin_blog():
    from services.blog import get_drafts, get_all_posts
    return render_template(
        'main/blog_admin.html',
        drafts=get_drafts(),
        published=get_all_posts(),
    )


@main.route('/admin/blog/publish/<int:post_id>', methods=['POST'])
@admin_required
def admin_blog_publish(post_id):
    from services.blog import get_post_by_id, publish_post
    post = get_post_by_id(post_id)
    if not post:
        abort(404)
    publish_post(post)
    flash(f'Published "{post.title}" — it is now live on the blog.', 'success')

    # Fire the content distribution GitHub Action asynchronously so the admin
    # doesn't wait. One failure here (e.g. no token configured) is non-fatal —
    # the manual workflow_dispatch is always available as a fallback.
    _trigger_distribution_async(f"https://afrigen.com.ng/blog/{post.slug}")

    return redirect(url_for('main.admin_blog'))


@main.route('/admin/blog/edit/<int:post_id>', methods=['GET', 'POST'])
@admin_required
def admin_blog_edit(post_id):
    from services.blog import get_post_by_id, update_post
    post = get_post_by_id(post_id)
    if not post:
        abort(404)
    if request.method == 'POST':
        ok_title, title = validate_clean_text(request.form.get('title'), field_name='Title', required=True, max_length=300)
        ok_desc, description = validate_clean_text(request.form.get('description'), field_name='Description', max_length=320)
        ok_body, body = validate_safe_html(request.form.get('body'), field_name='Body', required=True, max_length=200000)
        ok_tag, tag = validate_clean_text(request.form.get('tag'), field_name='Tag', max_length=60)
        ok_read, read_time = validate_clean_text(request.form.get('read_time'), field_name='Read time', max_length=40)
        for valid, err in ((ok_title, title), (ok_desc, description), (ok_body, body), (ok_tag, tag), (ok_read, read_time)):
            if not valid:
                flash(err, 'danger')
                return render_template('main/blog_edit.html', post=post)
        update_post(
            post,
            title=title,
            description=description,
            body=body,
            tag=tag,
            read_time=read_time,
        )
        flash(f'Saved changes to "{post.title}".', 'success')
        return redirect(url_for('main.admin_blog'))
    return render_template('main/blog_edit.html', post=post)


@main.route('/admin/blog/discard/<int:post_id>', methods=['POST'])
@admin_required
def admin_blog_discard(post_id):
    from services.blog import get_post_by_id, discard_post
    post = get_post_by_id(post_id)
    if not post:
        abort(404)
    title = post.title
    discard_post(post)
    flash(f'Discarded draft "{title}".', 'warning')
    return redirect(url_for('main.admin_blog'))


# ---------- Content Distribution (admin only) ----------

@main.route('/admin/distribution')
@admin_required
def admin_distribution():
    """Distribution dashboard — all runs + per-post status."""
    from services.distribution import get_all_runs
    from services.blog import get_all_posts
    runs = get_all_runs(limit=30)
    published = get_all_posts()
    return render_template(
        'main/distribution.html',
        runs=runs,
        published=published,
    )


@main.route('/admin/distribution/trigger/<int:post_id>', methods=['POST'])
@admin_required
def admin_distribution_trigger(post_id):
    """Trigger distribution for a published blog post. Returns JSON for the
    async frontend flow (button → spinner → results)."""
    from services.distribution import trigger_distribution
    try:
        run_id = trigger_distribution(post_id)
        return jsonify({"ok": True, "run_id": run_id})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        current_app.logger.exception("Distribution trigger failed")
        return jsonify({"ok": False, "error": "Distribution trigger failed."}), 500


@main.route('/admin/distribution/run/<int:run_id>')
@admin_required
def admin_distribution_run(run_id):
    """AJAX endpoint: return a single run's status as JSON (polled by the UI)."""
    from services.distribution import get_run
    run = get_run(run_id)
    if not run:
        abort(404)
    post = run.blog_post
    results = []
    for r in run.results:
        results.append({
            "platform": r.platform,
            "ok": r.ok,
            "error": r.error,
            "post_url": r.post_url,
        })
    return jsonify({
        "ok": True,
        "run": {
            "id": run.id,
            "status": run.status,
            "total_platforms": run.total_platforms,
            "success_count": run.success_count,
            "fail_count": run.fail_count,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "post": {
                "id": post.id,
                "title": post.title,
                "slug": post.slug,
                "url": f"https://afrigen.com.ng/blog/{post.slug}",
            } if post else None,
            "results": results,
        },
    })


@main.route('/admin/distribution/retry/<int:run_id>/<platform>', methods=['POST'])
@admin_required
def admin_distribution_retry(run_id, platform):
    """Retry a single failed platform within a run."""
    from services.distribution import retry_platform
    try:
        ok = retry_platform(run_id, platform)
        return jsonify({
            "ok": ok,
            "error": None if ok else "Publishing failed again. Check the platform error shown in this run.",
        })
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        current_app.logger.exception("Distribution retry failed")
        return jsonify({"ok": False, "error": "Distribution retry failed."}), 500


# ---------- Analytics ----------
@main.route('/analytics')
@login_required
def analytics():
    from sqlalchemy import func
    from datetime import datetime, timedelta

    total = Generation.query.filter(
        Generation.user_id == current_user.id,
        Generation.status.in_(['completed', 'failed'])
    ).count()

    completed = Generation.query.filter_by(
        user_id=current_user.id, status='completed'
    ).count()

    failed = Generation.query.filter_by(
        user_id=current_user.id, status='failed'
    ).count()

    videos = Generation.query.filter(
        Generation.user_id == current_user.id,
        Generation.status == 'completed',
        Generation.image_url == None
    ).count()

    images = Generation.query.filter(
        Generation.user_id == current_user.id,
        Generation.status == 'completed',
        Generation.generation_type == 'image',
        Generation.image_url != None,
        Generation.video_url == None
    ).count()

    # Last 7 days activity
    seven_days = []
    for i in range(6, -1, -1):
        day = date.today() - timedelta(days=i)
        count = Generation.query.filter(
            Generation.user_id == current_user.id,
            Generation.status.in_(['completed', 'failed']),
            func.date(Generation.created_at) == day
        ).count()
        seven_days.append({"day": day.strftime('%a'), "count": count})

    return render_template('main/analytics.html',
        total=total,
        completed=completed,
        failed=failed,
        videos=videos,
        images=images,
        success_rate=round((completed / total * 100) if total > 0 else 0),
        seven_days=seven_days,
        style_map={}
    )


@main.route('/terms')
def terms():
    return render_template('main/terms.html')

@main.route('/privacy')
def privacy():
    return render_template('main/privacy.html')

@main.route('/founder')
def founder():
    return render_template('main/founder.html')


def _trigger_distribution_async(blog_url: str):
    """Fire the GitHub Actions content distribution workflow via repository_dispatch.

    This runs in a background thread so the admin's publish flow returns
    immediately.  If the token isn't configured or GitHub is unreachable, the
    failure is logged but never surfaced to the admin — the manual
    workflow_dispatch is always available as a fallback.
    """
    import threading
    import requests as req

    token = os.environ.get("GITHUB_DISPATCH_TOKEN", "")
    if not token:
        print("[distribute] GITHUB_DISPATCH_TOKEN not set — skipping automatic trigger.")
        return

    def _fire():
        try:
            resp = req.post(
                "https://api.github.com/repos/Al-ameenolanrewaju/Afrigen/dispatches",
                json={
                    "event_type": "distribute_blog",
                    "client_payload": {"blog_url": blog_url},
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                timeout=10,
            )
            if resp.status_code == 204:
                print(f"[distribute] ✅ workflow triggered for {blog_url}")
            else:
                print(f"[distribute] ⚠️ GitHub dispatch returned {resp.status_code}: {resp.text}")
        except Exception as e:
            print(f"[distribute] ⚠️ GitHub dispatch failed (non-fatal): {e}")

    threading.Thread(target=_fire, daemon=True).start()


# ---------- Cron endpoints (key-protected) ----------


@main.route('/f3dd6d35491e4a168ba565d6e14ccffc.txt')
def indexnow_key():
    return 'f3dd6d35491e4a168ba565d6e14ccffc', 200, {'Content-Type': 'text/plain'}


def submit_to_indexnow(urls):
    payload = {
        "host": "afrigen.com.ng",
        "key": "f3dd6d35491e4a168ba565d6e14ccffc",
        "keyLocation": "https://afrigen.com.ng/f3dd6d35491e4a168ba565d6e14ccffc.txt",
        "urlList": urls
    }
    http_requests.post(
        "https://api.indexnow.org/indexnow",
        json=payload
    )

@main.route('/payment/webhook', methods=['POST'])
@csrf.exempt
def payment_webhook():
    import hmac
    import hashlib

    paystack_secret = (os.environ.get('PAYSTACK_SECRET_KEY') or '').strip()
    signature = (request.headers.get('x-paystack-signature') or '').strip()
    body = request.get_data()
    raw_body = body.decode('utf-8', errors='replace')
    from services.alerts import alert_once, clear_alert
    from services.webhook_tasks import enqueue_webhook_task, write_paystack_log

    def queue_log(outcome, verified):
        enqueue_webhook_task(
            lambda: write_paystack_log(raw_body, verified, outcome)
        )

    if not paystack_secret or not signature:
        queue_log('signature_failed', False)
        return '', 400

    expected = hmac.new(
        paystack_secret.encode('utf-8'),
        body,
        hashlib.sha512
    ).hexdigest()

    if not hmac.compare_digest(signature, expected):
        queue_log('signature_failed', False)
        enqueue_webhook_task(
            lambda: alert_once(
                'paystack-signature',
                'Paystack webhook signature failure',
                'A Paystack webhook was rejected because its signature did not verify.',
            )
        )
        return '', 400

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        queue_log('invalid_payload', True)
        return '', 400

    enqueue_webhook_task(lambda: clear_alert('paystack-signature'))
    from services.pricing import get_subscription_payment_details
    outcome = 'ignored'
    try:
        if data.get('event') == 'charge.success':
            charge = data.get('data', {})
            reference = charge.get('reference')
            user_id = (charge.get('metadata') or {}).get('user_id')
            amount = charge.get('amount')
            customer_email = (charge.get('customer') or {}).get('email') or ''
            user = User.query.get(user_id) if user_id else None

            if (
                user
                and reference
                and charge.get('status') == 'success'
                and charge.get('currency') == 'NGN'
                and customer_email.strip().lower() == user.email.strip().lower()
                and get_subscription_payment_details(amount) is not None
                and not Payment.query.filter_by(reference=reference).first()
            ):
                new_plan, grant, is_annual = get_subscription_payment_details(amount)
                user.plan = new_plan
                user.credits = (user.credits or 0) + grant
                from models import CreditLedger
                db.session.add(CreditLedger(
                    user_id=user.id,
                    delta=grant,
                    reason=f'Paystack webhook {new_plan} {"annual" if is_annual else "monthly"} grant',
                ))
                db.session.add(Payment(
                    user_id=user.id,
                    reference=reference,
                    amount=amount,
                    plan='annual' if is_annual else 'monthly'
                ))
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    outcome = 'duplicate_payment'
                else:
                    outcome = 'payment_applied'
                    try:
                        from services.email import send_pro_upgrade_email
                        send_pro_upgrade_email(user.email, user.username)
                    except Exception as e:
                        print(f"Email error: {e}")
    except Exception as exc:
        db.session.rollback()
        print(f"Paystack webhook processing error: {exc}")
        outcome = 'processing_error'
        queue_log(outcome, True)
        try:
            from services.admin_telegram_notifications import notify_admin_event
            notify_admin_event(
                "PAYMENT WEBHOOK ERROR",
                "Paystack webhook processing failed",
                {
                    "Event": data.get("event"),
                    "Outcome": outcome,
                    "Error type": type(exc).__name__,
                },
            )
        except Exception as alert_exc:
            current_app.logger.warning(
                "Could not queue Telegram payment alert: %s",
                type(alert_exc).__name__,
            )
        return '', 500

    queue_log(outcome, True)
    return '', 200

@main.route('/fal/webhook', methods=['POST'])
@csrf.exempt
def fal_webhook():
    client_request_id = request.args.get('client_request_id', '')
    supplied_token = request.args.get('token', '')
    try:
        expected_token = _fal_webhook_token(client_request_id)
    except RuntimeError:
        return '', 503
    if not client_request_id or not supplied_token or not hmac.compare_digest(
        supplied_token,
        expected_token,
    ):
        return '', 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return '', 400
    print(f"FAL WEBHOOK RECEIVED webhook_request_id={data.get('request_id')} status={data.get('status')}")

    request_id = data.get('request_id')
    if not request_id:
        return '', 400

    generation = Generation.query.filter_by(fal_request_id=request_id).with_for_update().first()
    if not generation:
        print(f"GENERATION webhook_request_id={request_id} status=unknown_generation")
        return '', 404

    if data.get('status') == 'ERROR':
        if generation.status in ('failed', 'completed'):
            return '', 200
        generation.status = 'failed'
        user = db.session.get(User, generation.user_id)
        if user:
            refund_video(
                user,
                generation.credit_cost,
                reason=(
                    "Image-to-video generation refund"
                    if generation.generation_type == "image"
                    else "Video generation refund"
                ),
            )
        generation.refund_applied = True
        db.session.commit()
        # The transactional outbox reports the failed Generation and its refund.
        return '', 200

    video_url = None
    if data.get('payload') and data['payload'].get('video'):
        video_url = data['payload']['video'].get('url')

    if video_url:
        # Idempotency: fal retries the webhook if it thinks the first call
        # failed (e.g. a slow response). Don't re-charge credits or resend the
        # email if we've already processed this completion.
        if generation.status == 'completed':
            return '', 200

        # A timeout worker may have refunded this generation before Fal sent a
        # late success webhook. Restore the charge before completing it.
        user = db.session.get(User, generation.user_id)
        if generation.status == 'failed' and user:
            if user.plan == 'free':
                user.monthly_videos_used = (user.monthly_videos_used or 0) + 1
            elif is_paid_plan(user.plan):
                if generation.generation_type == "image":
                    user.credits = max(0, (user.credits or 0) - generation.credit_cost)
                    from services.credits import record_credit_change
                    record_credit_change(
                        user,
                        -generation.credit_cost,
                        "Image-to-video generation",
                    )
                else:
                    charge_video(user, generation.credit_cost)

        generation.video_url = video_url
        generation.status = 'completed'
        from services.generation_notifications import notify_generation_ready
        notify_generation_ready(generation)
        print(f"GENERATION webhook_request_id={request_id} status=completed")

        # Check if user needs low credit warning
        user = db.session.get(User, generation.user_id)
        if user:
            if user.plan == 'pro' and user.credits <= 5:
                try:
                    from services.email import send_credits_low_email
                    send_credits_low_email(user.email, user.username, user.credits)
                except Exception as e:
                    print(f"Email error: {e}")

        # Persist completion + credit charge BEFORE the slow voiceover/merge
        # step, so a webhook retry hits the idempotency guard above instead of
        # double-charging. The video is marked ready against the raw URL first.
        db.session.commit()

        # Voiceover + merge: best-effort and slower (script + TTS + ffmpeg), and
        # only run after the video actually succeeded, so we never pay for it on
        # a failed generation. When it works, the narration is baked into the
        # video and generation.video_url is upgraded to the merged clip; on any
        # failure we keep the raw (silent) video as a valid fallback.
        if generation.wants_voiceover and not generation.audio_url:
            try:
                vo_script = generate_video_script(
                    generation.original_prompt,
                    visual_prompt=generation.refined_prompt or generation.original_prompt,
                )
                audio_url = generate_voiceover(vo_script)
                generation.audio_url = audio_url
                if audio_url:
                    merged = merge_audio_into_video(video_url, audio_url)
                    if merged:
                        generation.video_url = merged
                db.session.commit()
            except Exception as e:
                print("VOICEOVER ERROR:", str(e))

        # Burn any requested on-screen words onto the final clip (after voiceover
        # merge, so the caption sits on top of the delivered video). Best-effort:
        # add_text_overlay returns the unchanged URL on any failure.
        try:
            on_screen = extract_on_screen_text(generation.original_prompt)
            if on_screen:
                captioned = add_text_overlay(generation.video_url, on_screen)
                if captioned and captioned != generation.video_url:
                    generation.video_url = captioned
                    db.session.commit()
        except Exception as e:
            print("TEXT OVERLAY ERROR:", str(e))

        # Apply branding watermark for free tier users
        if user and not is_paid_plan(user.plan):
            try:
                from services.video import add_watermark_to_video
                watermarked = add_watermark_to_video(generation.video_url)
                if watermarked and watermarked != generation.video_url:
                    generation.video_url = watermarked
                    db.session.commit()
            except Exception as e:
                print("WATERMARK ERROR:", str(e))

        # Email last, linking the final (merged, when available) video. Videos
        # without voiceover skip the block above, so their email still goes
        # out promptly.
        try:
            email_sent = _send_generation_ready_email(user, generation, "video")
            print(f"EMAIL webhook_request_id={request_id} type=video_ready status={'sent' if email_sent else 'failed'}")
        except Exception as e:
            print(f"EMAIL webhook_request_id={request_id} type=video_ready status=error error={e}")
    else:
        if generation.status in ('failed', 'completed'):
            return '', 200

        generation.status = 'failed'
        user = db.session.get(User, generation.user_id)
        if user:
            refund_video(user, generation.credit_cost)
        generation.refund_applied = True
        db.session.commit()

    return '', 200


@main.route('/admin/paystack-webhooks')
@admin_required
def admin_paystack_webhooks():
    from models import PaystackWebhookLog
    verified = request.args.get('verified')
    query = PaystackWebhookLog.query
    if verified in {'true', 'false'}:
        query = query.filter_by(signature_verified=(verified == 'true'))
    webhook_logs = query.order_by(PaystackWebhookLog.created_at.desc()).limit(200).all()
    return render_template('main/admin_paystack_webhooks.html', webhook_logs=webhook_logs)



# ---------- Social Media Campaign Centre ----------

_MARKETING_CAMPAIGN_PREFIX = "__AFRIGEN_MARKETING_CAMPAIGN_V1__\\n"
_MARKETING_PLATFORMS = ("telegram", "facebook", "instagram", "linkedin", "devto")


def _marketing_campaign_payload(campaign):
    raw = campaign.html_body or ""
    if raw.startswith(_MARKETING_CAMPAIGN_PREFIX):
        try:
            payload = json.loads(raw[len(_MARKETING_CAMPAIGN_PREFIX):])
            if isinstance(payload, dict):
                return payload
        except (TypeError, ValueError):
            logger.exception("Could not decode social campaign %s", campaign.id)
    return {
        "brief": campaign.subject,
        "copies": {},
        "platforms": [],
        "flyer_url": None,
    }


@main.route('/admin/marketing', methods=['GET', 'POST'])
@admin_required
@limiter.exempt
def admin_marketing_campaigns():
    from models import NewsletterCampaign, SocialPost

    generated = None
    if request.method == 'POST':
        ok_brief, brief = validate_clean_text(request.form.get('campaign_brief'), field_name='Campaign brief', required=True, max_length=2000)
        platforms = [p for p in request.form.getlist('platforms') if p in _MARKETING_PLATFORMS]
        if not ok_brief:
            flash(brief if 'script' in brief.lower() or 'characters' in brief.lower() else 'Describe the promotion or announcement first.', 'danger')
        elif not platforms:
            flash('Choose at least one social channel.', 'danger')
        else:
            try:
                from services.promo_campaign import generate_promo_post, generate_promo_flyer
                copies = {
                    platform: generate_promo_post(brief, platform)
                    for platform in platforms
                }
                generated = {
                    "brief": brief,
                    "copies": copies,
                    "platforms": platforms,
                    "flyer_url": generate_promo_flyer(brief),
                }
                flash('Social campaign assets generated. Review each channel before saving.', 'success')
            except Exception as exc:
                logger.exception("Social campaign generation failed")
                flash('Could not generate the campaign. Check server logs for details.', 'danger')

    campaigns = [
        campaign for campaign in NewsletterCampaign.query.order_by(NewsletterCampaign.created_at.desc()).limit(100).all()
        if (campaign.html_body or '').startswith(_MARKETING_CAMPAIGN_PREFIX)
    ]
    automated_posts = SocialPost.query.order_by(
        SocialPost.scheduled_at.desc().nullslast(), SocialPost.created_at.desc()
    ).limit(20).all()
    campaign_rows = []
    for campaign in campaigns:
        payload = _marketing_campaign_payload(campaign)
        try:
            social_results = json.loads(campaign.social_results or "{}")
        except (TypeError, ValueError):
            social_results = {}
        campaign_rows.append({"campaign": campaign, "payload": payload, "social_results": social_results})
    return render_template(
        'admin/marketing_campaigns.html',
        generated=generated,
        campaign_rows=campaign_rows,
        automated_posts=automated_posts,
    )


@main.route('/admin/marketing/save', methods=['POST'])
@admin_required
@limiter.exempt
def admin_marketing_campaign_save():
    from models import NewsletterCampaign

    brief = request.form.get('campaign_brief', '').strip()
    platforms = [p for p in request.form.getlist('platforms') if p in _MARKETING_PLATFORMS]
    if not brief or not platforms:
        flash('Campaign brief and at least one social channel are required.', 'danger')
        return redirect(url_for('main.admin_marketing_campaigns'))

    copies = {
        platform: request.form.get('copy_' + platform, '').strip()
        for platform in platforms
    }
    payload = {
        "brief": brief,
        "copies": copies,
        "platforms": platforms,
        "flyer_url": request.form.get('flyer_url', '').strip() or None,
        "social_published": False,
    }
    campaign = NewsletterCampaign(
        subject=brief[:300],
        html_body=_MARKETING_CAMPAIGN_PREFIX + json.dumps(payload, ensure_ascii=False),
        social_results=json.dumps({}, ensure_ascii=False),
        status='draft',
        total_audience=0,
        batch_offset=0,
    )
    db.session.add(campaign)
    db.session.commit()
    flash('Social campaign saved as a draft. Nothing has been published yet.', 'success')
    return redirect(url_for('main.admin_marketing_campaigns'))


@main.route('/admin/marketing/<int:id>/launch', methods=['POST'])
@admin_required
@limiter.exempt
def admin_marketing_campaign_launch(id):
    from models import NewsletterCampaign

    campaign = NewsletterCampaign.query.get_or_404(id)
    payload = _marketing_campaign_payload(campaign)
    if campaign.status != 'draft':
        flash('Only draft campaigns can be launched.', 'warning')
        return redirect(url_for('main.admin_marketing_campaigns'))

    platforms = [p for p in (payload.get("platforms") or []) if p in _MARKETING_PLATFORMS]
    campaign.subject = (payload.get('brief') or campaign.subject or '')[:300]
    campaign.total_audience = len(platforms)
    campaign.batch_offset = 0
    campaign.status = 'sending'
    campaign.started_at = datetime.now(timezone.utc)
    campaign.social_results = json.dumps({
        platform: {"status": "pending", "ok": None, "message": "Awaiting publisher response."}
        for platform in platforms
    }, ensure_ascii=False)
    db.session.commit()

    if not platforms:
        campaign.status = 'complete'
        db.session.commit()
        flash('Social campaign completed: no channels were selected.', 'info')
        return redirect(url_for('main.admin_marketing_campaigns'))

    try:
        from services.promo_campaign import publish_prepared_campaign
        social = publish_prepared_campaign(
            payload.get('brief', ''), payload.get('copies', {}),
            platforms, payload.get('flyer_url')
        )
        platform_results = social.get("platforms", {})
        campaign.social_results = json.dumps(platform_results, ensure_ascii=False, default=str)
        campaign.batch_offset = len(platforms)
        failed = [
            name for name, result in platform_results.items()
            if not isinstance(result, dict) or result.get("ok") is not True
        ]
        campaign.status = 'failed' if failed else 'complete'
        db.session.commit()
        if failed:
            flash("Some social channels need attention: " + ", ".join(failed) + ".", "warning")
        else:
            flash('Social campaign published successfully.', 'success')
    except Exception:
        db.session.rollback()
        logger.exception("Social distribution failed for campaign %s", id)
        campaign = NewsletterCampaign.query.get(id)
        if campaign:
            campaign.status = 'failed'
            campaign.social_results = json.dumps({
                platform: {"ok": False, "status": "failed", "error": "Publisher failed before returning a result."}
                for platform in platforms
            })
            db.session.commit()
        flash('Social publishing failed. Review the campaign delivery status below.', 'warning')
    return redirect(url_for('main.admin_marketing_campaigns'))


@main.route('/admin/marketing/<int:id>/delete', methods=['POST'])
@admin_required
def admin_marketing_campaign_delete(id):
    from models import NewsletterCampaign

    campaign = NewsletterCampaign.query.get_or_404(id)
    if campaign.status != 'draft':
        flash('Only draft campaigns can be deleted.', 'danger')
        return redirect(url_for('main.admin_marketing_campaigns'))
    db.session.delete(campaign)
    db.session.commit()
    flash('Social campaign draft deleted.', 'success')
    return redirect(url_for('main.admin_marketing_campaigns'))


# ---------- Admin Zero-Cost YouTube Automation ----------

@main.route('/admin/analytics', methods=['GET'])
@admin_required
def admin_social_analytics():
    """Admin analytics dashboard. Shows only platform metrics actually stored from API syncs."""
    from models import ConnectedAccount, SocialPost, SocialAnalytics
    # Facebook publishing remains available; Facebook performance metrics are disabled.
    platforms = ("youtube", "tiktok")
    accounts = {
        account.provider: account
        for account in ConnectedAccount.query.filter(
            ConnectedAccount.user_id == current_user.id,
            ConnectedAccount.provider.in_(platforms),
        ).all()
    }
    posts = (
        SocialPost.query.filter(
            SocialPost.user_id == current_user.id,
            SocialPost.platform.in_(platforms),
            SocialPost.status == "published",
        )
        .order_by(SocialPost.published_at.desc(), SocialPost.created_at.desc())
        .limit(100)
        .all()
    )
    analytics_rows = SocialAnalytics.query.filter_by(user_id=current_user.id).all()
    analytics_by_post = {row.post_id: row for row in analytics_rows}
    totals = {key: 0 for key in ("impressions", "reactions", "comments", "shares", "clicks")}
    platform_totals = {
        key: {"posts": 0, "impressions": 0, "reactions": 0, "comments": 0, "shares": 0, "clicks": 0, "last_synced": None}
        for key in platforms
    }
    leaderboard = []
    for post in posts:
        item = analytics_by_post.get(post.id)
        bucket = platform_totals[post.platform]
        bucket["posts"] += 1
        row = {
            "id": post.id, "title": post.title or post.caption or "Published video",
            "platform": post.platform, "published_at": post.published_at,
            "url": post.published_url, "impressions": None, "reactions": None,
            "comments": None, "shares": None, "clicks": None, "synced_at": None,
        }
        if item:
            for key in ("impressions", "reactions", "comments", "shares", "clicks"):
                value = getattr(item, key, None)
                row[key] = value
                if value is not None:
                    totals[key] += value
                    bucket[key] += value
            row["synced_at"] = item.synced_at
            if item.synced_at and (bucket["last_synced"] is None or item.synced_at > bucket["last_synced"]):
                bucket["last_synced"] = item.synced_at
        leaderboard.append(row)
    measured_posts = sum(1 for post in posts if post.id in analytics_by_post)
    latest_sync = max((row.synced_at for row in analytics_rows if row.synced_at), default=None)
    return render_template(
        "main/admin_social_analytics.html",
        accounts=accounts, platforms=platforms, platform_totals=platform_totals,
        totals=totals, leaderboard=leaderboard, published_count=len(posts),
        measured_posts=measured_posts, latest_sync=latest_sync,
    )


@main.route('/admin/analytics/sync', methods=['POST'])
@admin_required
def admin_social_analytics_sync():
    """Manually sync a bounded batch of real provider metrics."""
    from services.live_social_metrics import sync_recent_posts

    try:
        result = sync_recent_posts(current_user.id, limit=30)
        if result["synced"]:
            flash(f"Analytics sync complete: {result['synced']} posts updated.", "success")
        elif result["checked"]:
            flash("No posts were updated. Check provider connection and permissions.", "warning")
        else:
            flash("There are no published posts with provider IDs to sync.", "info")
        failures = [item for item in result["results"] if not item["ok"]]
        if failures:
            details = "; ".join(
                f"{item['platform']} post #{item['post_id']}: {item['error']}"
                for item in failures[:3]
            )
            flash(f"Some metrics could not be fetched: {details}", "warning")
    except Exception:
        db.session.rollback()
        logger.exception("Admin social analytics sync failed for user %s", current_user.id)
        flash("Analytics sync failed unexpectedly. Existing metrics were not intentionally changed.", "danger")
    return redirect(url_for("main.admin_social_analytics"))


@main.route('/admin/youtube-automation', methods=['GET'])
@admin_required
def admin_youtube_automation():
    from models import ConnectedAccount, SocialPost
    from services.youtube_automation import get_available_topics

    youtube_account = ConnectedAccount.query.filter_by(user_id=current_user.id, provider="youtube").first()
    topics = get_available_topics()
    
    pending_shorts = (
        SocialPost.query.filter(
            SocialPost.user_id == current_user.id,
            SocialPost.platform == "youtube",
            SocialPost.status.in_(("ready", "publishing")),
        )
        .order_by(SocialPost.created_at.desc())
        .limit(20)
        .all()
    )
    published_shorts = (
        SocialPost.query.filter_by(user_id=current_user.id, platform="youtube", status="published")
        .order_by(SocialPost.published_at.desc(), SocialPost.created_at.desc())
        .limit(20)
        .all()
    )
    distribution_by_source = {}
    for short in pending_shorts + published_shorts:
        distribution_by_source[short.id] = {
            "facebook": SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"facebook-reel:source:{short.id}").first(),
            "tiktok": SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{short.id}").first(),
        }

    return render_template(
        'main/admin_youtube_automation.html',
        youtube_account=youtube_account,
        topics=topics,
        pending_shorts=pending_shorts,
        published_shorts=published_shorts,
        distribution_by_source=distribution_by_source,
    )


@main.route('/admin/youtube-automation/preview/<int:post_id>', methods=['GET'])
@admin_required
def admin_youtube_automation_preview(post_id):
    """Stream a pending preview from persistent Supabase Storage (or legacy local path)."""
    import os
    from io import BytesIO
    import requests
    from flask import send_file
    from models import SocialPost

    post = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).filter(SocialPost.status.in_(("ready", "publishing"))).first_or_404()
    preview_location = post.media_url
    if not preview_location:
        flash("This preview is no longer available. Generate a new preview.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    if preview_location.startswith(("https://", "http://")):
        try:
            response = requests.get(preview_location, stream=True, timeout=(10, 120))
            response.raise_for_status()
        except requests.RequestException:
            logger.exception("Could not retrieve persistent YouTube preview %s", post.id)
            flash("The stored preview could not be retrieved. Check storage connectivity before regenerating.", "warning")
            return redirect(url_for("main.admin_youtube_automation"))

        from flask import Response
        def stream_preview():
            try:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        yield chunk
            finally:
                response.close()
        return Response(
            stream_preview(),
            mimetype="video/mp4",
            headers={"Content-Disposition": f'inline; filename="youtube-short-{post.id}.mp4"'},
        )

    if not os.path.isfile(preview_location):
        flash("This legacy preview file is no longer available. Generate a new preview.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))
    return send_file(
        preview_location, mimetype="video/mp4", as_attachment=False,
        download_name=f"youtube-short-{post.id}.mp4", conditional=True,
    )


@main.route('/admin/youtube-automation/publish/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_publish_preview(post_id):
    """Publish a persistent preview once; ambiguous attempts are locked against duplicates."""
    import os
    import tempfile
    from datetime import datetime, timezone
    import requests
    from models import SocialPost, db
    from services.youtube_automation import upload_short_to_youtube, dispatch_youtube_automation_alert

    post = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).first_or_404()
    if post.status == "publishing":
        flash(
            "A previous upload attempt may already have reached YouTube. This item is locked to prevent a duplicate. Check your YouTube Studio before taking further action.",
            "warning",
        )
        return redirect(url_for("main.admin_youtube_automation"))
    if post.status != "ready":
        flash("This preview is not awaiting publication.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    preview_location = post.media_url
    if not preview_location:
        flash("This preview has no stored video. Generate a fresh preview.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    temp_path = None
    try:
        if preview_location.startswith(("https://", "http://")):
            response = requests.get(preview_location, stream=True, timeout=(10, 180))
            response.raise_for_status()
            fd, temp_path = tempfile.mkstemp(suffix=".mp4")
            try:
                with os.fdopen(fd, "wb") as video_file:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            video_file.write(chunk)
            finally:
                response.close()
            preview_path = temp_path
        else:
            preview_path = preview_location
            if not os.path.isfile(preview_path):
                flash("This legacy preview file has expired. Generate a new preview.", "warning")
                return redirect(url_for("main.admin_youtube_automation"))

        privacy_status = request.form.get("privacy_status", "public")
        if privacy_status not in ("public", "unlisted", "private"):
            privacy_status = "public"

        # Commit the lock before making the external, non-idempotent YouTube call.
        # If the process or DB fails after YouTube accepts the upload, a retry must
        # never silently upload the same preview a second time.
        post.status = "publishing"
        post.attempt_count = (post.attempt_count or 0) + 1
        post.last_attempt_at = datetime.now(timezone.utc)
        post.idempotency_key = post.idempotency_key or f"youtube:preview:{post.id}"
        db.session.commit()

        result = upload_short_to_youtube(
            admin_user_id=current_user.id,
            video_path=preview_path,
            title=post.title or post.caption or "Afrigen YouTube Short",
            description="Created with Afrigen AI. Discover Afrigen at https://afrigen.com.ng.",
            privacy_status=privacy_status,
        )
        if not result.get("ok") or not result.get("video_id"):
            # Even network failures can be ambiguous: YouTube may have accepted
            # the resumable upload before the connection was lost. Keep the lock.
            post.error_details = (result.get("error") or "YouTube did not return a video ID.")[:2000]
            db.session.commit()
            flash(
                "YouTube did not confirm the upload. The preview is locked to prevent duplicates; check YouTube Studio before retrying.",
                "warning",
            )
            return redirect(url_for("main.admin_youtube_automation"))

        # Retain the source MP4 for the other approved destinations (Facebook Reels
        # and TikTok). Cleanup must wait until every selected destination is done.
        post.status = "published"
        post.remote_post_id = result["video_id"]
        post.published_url = result.get("shorts_url") or result.get("url")
        post.published_at = datetime.now(timezone.utc)
        # Keep media_url available for approved cross-post destinations.
        post.error_details = None
        db.session.commit()

        try:
            dispatch_youtube_automation_alert(current_user.id, True, {
                "title": post.title or post.caption,
                "topic": "Admin-reviewed preview",
                "uploaded": True,
                "shorts_url": post.published_url,
            })
        except Exception:
            logger.exception("YouTube publish notification failed after preview upload")

        flash("Your reviewed Short is now published to YouTube: " + (post.published_url or ""), "success")
        return redirect(url_for("main.admin_youtube_automation"))
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("YouTube preview publish state could not be saved")
        flash(
            "Afrigen could not save the publishing state. No new upload was attempted if the initial lock could not be committed. Refresh and inspect the item before retrying.",
            "danger",
        )
        return redirect(url_for("main.admin_youtube_automation"))
    except requests.RequestException:
        db.session.rollback()
        logger.exception("Persistent YouTube preview download failed")
        flash("Afrigen could not download the stored preview. No YouTube upload was attempted.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                logger.warning("Could not remove temporary YouTube preview file %s", temp_path)


@main.route('/admin/youtube-automation/reconcile/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_reconcile(post_id):
    """Record an upload that an admin independently confirmed in YouTube Studio."""
    import re
    from datetime import datetime, timezone
    from models import SocialPost, db

    post = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube", status="publishing"
    ).first_or_404()
    video_id = (request.form.get("video_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,}", video_id):
        flash("Enter a valid YouTube video ID from YouTube Studio.", "danger")
        return redirect(url_for("main.admin_youtube_automation"))

    # Keep the source asset for the other approved distribution channels.
    post.status = "published"
    post.remote_post_id = video_id
    post.published_url = f"https://www.youtube.com/shorts/{video_id}"
    post.published_at = datetime.now(timezone.utc)
    post.error_details = None
    db.session.commit()
    flash("The confirmed YouTube upload has been reconciled into the published archive.", "success")
    return redirect(url_for("main.admin_youtube_automation"))


@main.route('/admin/youtube-automation/publish-facebook/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_publish_facebook_reel(post_id):
    """Publish a reviewed Short to the configured founder Facebook Page."""
    from datetime import datetime, timezone
    from models import SocialPost, db
    from services.connected_accounts.adapters.facebook import FacebookAdapter

    source = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).filter(SocialPost.status.in_(("ready", "published"))).first_or_404()
    if not source.media_url:
        flash("The stored video is unavailable. Generate a fresh preview before cross-posting.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    # Idempotent per source video: a retry cannot create a second Facebook post.
    key = f"facebook-reel:source:{source.id}"
    existing = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=key).first()
    if existing and existing.status == "published":
        flash("This Short has already been published to the Facebook Page.", "info")
        return redirect(url_for("main.admin_youtube_automation"))
    if existing and existing.status == "publishing":
        flash("A previous Facebook upload may still be processing. Check the Page before retrying.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    if existing is None:
        existing = SocialPost(
            user_id=current_user.id, platform="facebook",
            title=source.title, caption=source.caption,
            media_url=source.media_url, media_type="video",
            content_format="video", status="publishing",
            idempotency_key=key,
        )
        db.session.add(existing)
    else:
        existing.status = "publishing"
        existing.error_details = None
    db.session.commit()

    result = FacebookAdapter().publish(user_id=current_user.id, content=existing)
    if result.get("ok"):
        existing.status = "published"
        existing.remote_post_id = str(result.get("post_id") or "")
        existing.published_url = result.get("post_url")
        existing.published_at = datetime.now(timezone.utc)
        existing.error_details = None
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "facebook", "published", {
            "title": source.title, "topic": source.creative_instructions, "url": existing.published_url
        })
        flash("Facebook: PUBLISHED. YouTube: " + ("PUBLISHED" if source.status == "published" else "NOT PUBLISHED") + ". TikTok: " + ((SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first().status.upper()) if SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first() else "NOT SENT") + ".", "success")
    else:
        existing.status = "failed"
        existing.error_details = (result.get("error") or "Facebook Reel publishing failed.")[:2000]
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "facebook", "failed", {
            "title": source.title, "topic": source.creative_instructions, "error": existing.error_details
        })
        flash("Facebook: FAILED. YouTube: " + ("PUBLISHED" if source.status == "published" else "NOT PUBLISHED") + ". TikTok: " + ((SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first().status.upper()) if SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"tiktok-inbox:source:{source.id}").first() else "NOT SENT") + ". " + existing.error_details[:250], "danger")
    return redirect(url_for("main.admin_youtube_automation"))


@main.route('/admin/youtube-automation/publish-tiktok/<int:post_id>', methods=['POST'])
@admin_required
def admin_youtube_automation_upload_tiktok(post_id):
    """Send a reviewed Short to the connected TikTok account's inbox (not public posting)."""
    from models import ConnectedAccount, SocialPost, db
    from services.connected_accounts.adapters.tiktok import TiktokAdapter

    source = SocialPost.query.filter_by(
        id=post_id, user_id=current_user.id, platform="youtube"
    ).filter(SocialPost.status.in_(("ready", "published"))).first_or_404()
    if not source.media_url:
        flash("The stored video is unavailable. Generate a fresh preview before uploading to TikTok.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    account = ConnectedAccount.query.filter_by(
        user_id=current_user.id, provider="tiktok"
    ).first()
    if not account or not account.encrypted_access_token:
        flash("Connect your TikTok account first. TikTok inbox upload requires the video.upload permission.", "warning")
        return redirect(url_for("main.connected_accounts"))

    key = f"tiktok-inbox:source:{source.id}"
    existing = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=key).first()
    if existing and existing.status in ("uploaded_to_inbox", "published"):
        flash("This video has already been sent to TikTok. Open your TikTok inbox to finish publishing it.", "info")
        return redirect(url_for("main.admin_youtube_automation"))
    if existing and existing.status == "processing":
        refreshed = TiktokAdapter().check_inbox_upload_status(
            user_id=current_user.id, publish_id=existing.remote_post_id
        )
        if refreshed.get("ok"):
            previous_status = existing.status
            existing.status = refreshed.get("status", "processing")
            existing.error_details = None
            db.session.commit()
            if existing.status in ("uploaded_to_inbox", "failed") and existing.status != previous_status:
                from services.youtube_automation import dispatch_shorts_platform_alert
                dispatch_shorts_platform_alert(current_user.id, "tiktok", existing.status, {
                    "title": source.title, "topic": source.creative_instructions,
                    "error": refreshed.get("error"),
                })
            if existing.status == "uploaded_to_inbox":
                flash("TikTok has delivered the video to your inbox. Open TikTok notifications to finish publishing.", "success")
            else:
                flash("TikTok is still processing the video. Check again shortly; do not upload it again.", "info")
        else:
            flash("Could not refresh TikTok status: " + (refreshed.get("error") or "Unknown error"), "warning")
        return redirect(url_for("main.admin_youtube_automation"))
    if existing and existing.status == "uploading":
        flash("A previous TikTok upload may still be in progress. Check your TikTok inbox before retrying.", "warning")
        return redirect(url_for("main.admin_youtube_automation"))

    if existing is None:
        existing = SocialPost(
            user_id=current_user.id, platform="tiktok",
            title=source.title, caption=source.caption,
            media_url=source.media_url, media_type="video",
            content_format="video", status="uploading",
            idempotency_key=key,
        )
        db.session.add(existing)
    else:
        existing.status = "uploading"
        existing.error_details = None
    db.session.commit()

    result = TiktokAdapter().publish(user_id=current_user.id, content=existing)
    if result.get("ok"):
        existing.remote_post_id = str(result.get("post_id") or "")
        existing.status = "uploaded_to_inbox" if result.get("status") == "uploaded_to_inbox" else "processing"
        existing.error_details = None
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "tiktok", existing.status, {
            "title": source.title, "topic": source.creative_instructions
        })
        fb = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"facebook-reel:source:{source.id}").first()
        yt_state = "PUBLISHED" if source.status == "published" else "NOT PUBLISHED"
        fb_state = fb.status.upper() if fb else "NOT SENT"
        tt_state = "SENT TO INBOX" if existing.status == "uploaded_to_inbox" else "PROCESSING"
        flash(f"YouTube: {yt_state}. Facebook: {fb_state}. TikTok: {tt_state}. " + ("Open TikTok notifications to finish publishing." if existing.status == "uploaded_to_inbox" else "TikTok is still processing; refresh status rather than uploading again."), "success" if existing.status == "uploaded_to_inbox" else "warning")
    else:
        existing.status = "failed"
        existing.error_details = (result.get("error") or "TikTok upload failed.")[:2000]
        db.session.commit()
        from services.youtube_automation import dispatch_shorts_platform_alert
        dispatch_shorts_platform_alert(current_user.id, "tiktok", "failed", {
            "title": source.title, "topic": source.creative_instructions, "error": existing.error_details
        })
        fb = SocialPost.query.filter_by(user_id=current_user.id, idempotency_key=f"facebook-reel:source:{source.id}").first()
        flash("YouTube: " + ("PUBLISHED" if source.status == "published" else "NOT PUBLISHED") + ". Facebook: " + (fb.status.upper() if fb else "NOT SENT") + ". TikTok: FAILED. " + existing.error_details[:250], "danger")
    return redirect(url_for("main.admin_youtube_automation"))


@main.route('/admin/youtube-automation/run', methods=['POST'])
@admin_required
def admin_youtube_automation_run():
    from services.youtube_automation import execute_youtube_automation_pipeline, dispatch_youtube_automation_alert
    from models import SocialPost, db

    if request.is_json:
        payload = request.get_json() or {}
        story_id = payload.get('story_id') or None
        privacy_status = payload.get('privacy_status', 'public')
        action = payload.get('action', 'preview')
    else:
        story_id = request.form.get('story_id') or None
        privacy_status = request.form.get('privacy_status', 'public')
        action = request.form.get('action', 'preview')
    upload_now = (action == 'upload')

    try:
        result = execute_youtube_automation_pipeline(
            admin_user_id=current_user.id,
            story_id=story_id,
            privacy_status=privacy_status,
            upload_now=upload_now,
        )

        if result.get('ok'):
            published_url = result.get("shorts_url") or result.get("video_url")
            # Stable key makes saving this exact YouTube upload idempotent, including
            # the case where PostgreSQL committed but the connection dropped before
            # the client received the commit acknowledgement.
            identity = published_url or result.get("local_video_path") or result.get("title") or "youtube-short"
            idempotency_key = "youtube:" + hashlib.sha256(
                f"{current_user.id}:{identity}".encode("utf-8")
            ).hexdigest()

            try:
                preview_media_url = None
                if not upload_now:
                    local_preview_path = result.get("local_video_path")
                    if not local_preview_path or not os.path.isfile(local_preview_path):
                        raise RuntimeError("Rendered preview file is missing.")
                    from services.media_storage import upload_media_bytes_to_supabase
                    with open(local_preview_path, "rb") as preview_file:
                        preview_media_url = upload_media_bytes_to_supabase(
                            preview_file, content_type="video/mp4", extension="mp4"
                        )
                    # The Supabase object is durable across Render restarts/redeploys.
                    try:
                        os.remove(local_preview_path)
                    except OSError:
                        logger.warning("Could not remove local preview after persistent upload")

                post = SocialPost.query.filter_by(idempotency_key=idempotency_key).first()
                if post is None:
                    post = SocialPost(
                        user_id=current_user.id,
                        platform="youtube",
                        title=result.get("title"),
                        caption=result.get("title"),
                        status="published" if upload_now else "ready",
                        media_url=preview_media_url,
                        published_url=published_url,
                        remote_post_id=result.get("video_id"),
                        published_at=datetime.now(timezone.utc) if upload_now else None,
                        media_type="video",
                        idempotency_key=idempotency_key,
                        creative_instructions=f"Autonomous zero-cost YouTube Short ({result.get('topic')})",
                    )
                    db.session.add(post)
                db.session.commit()
                result["record_saved"] = True
            except SQLAlchemyError:
                # A database outage must not turn a successful YouTube upload into
                # a false generation failure. Reset the failed scoped session before
                # any subsequent request work, and never re-upload automatically.
                db.session.rollback()
                db.session.remove()
                logger.exception(
                    "YouTube upload succeeded but its SocialPost record could not be saved"
                )
                result["record_saved"] = False
                result["warning"] = (
                    "The Short was uploaded to YouTube, but Afrigen could not save "
                    "its dashboard record because the database connection failed. "
                    "Do not generate it again; check YouTube before retrying."
                )
                result["uploaded"] = upload_now
                if request.headers.get('Accept') == 'application/json':
                    return jsonify(result), 202
                flash(result["warning"], 'warning')
                return redirect(url_for('main.admin_youtube_automation'))

            # Notification delivery is secondary to the completed upload and save.
            result['uploaded'] = upload_now
            try:
                dispatch_youtube_automation_alert(current_user.id, True, result)
            except Exception:
                db.session.rollback()
                logger.exception("YouTube success notification could not be dispatched")

            if request.headers.get('Accept') == 'application/json':
                return jsonify(result)

            msg = f"YouTube Short successfully produced and published: {result.get('shorts_url') or result.get('video_url')}" if upload_now else "Preview Short rendered successfully."
            flash(msg, 'success')
        else:
            err = result.get('error', 'Execution failed.')
            # Dispatch alert for failure
            dispatch_youtube_automation_alert(current_user.id, False, {"error": err, "topic": story_id or "random"})
            if request.headers.get('Accept') == 'application/json':
                return jsonify(result), 400
            flash(f"YouTube Automation Error: {err}", 'danger')

    except Exception as exc:
        logger.exception("YouTube Automation error")
        # Any failed flush/commit leaves this scoped session unusable until rollback.
        try:
            db.session.rollback()
        except Exception:
            logger.exception("Could not roll back failed YouTube automation database session")
        # A notification failure must never mask the original pipeline error.
        try:
            dispatch_youtube_automation_alert(current_user.id, False, {"error": str(exc), "topic": story_id or "random"})
        except Exception:
            db.session.rollback()
            logger.exception("YouTube failure notification could not be dispatched")
        if request.headers.get('Accept') == 'application/json':
            return jsonify({"ok": False, "error": "YouTube automation execution failed."}), 500
        flash("Failed to execute YouTube automation. Check server logs for details.", 'danger')

    return redirect(url_for('main.admin_youtube_automation'))


# ---------- Newsletter Engine Routes (Write -> Approve -> 80/Day Batches) ----------

@main.route('/admin/newsletter', methods=['GET'])
@admin_required
def admin_newsletter():
    from models import NewsletterIssue, Subscriber
    from services.newsletter import (
        DAILY_BATCH_SIZE,
        format_newsletter_body,
        get_active_campaign,
        get_audience_stats,
        get_current_draft,
        get_issue_progress,
    )

    draft = get_current_draft()
    active_campaign = get_active_campaign()
    campaign_progress = get_issue_progress(active_campaign) if active_campaign else None
    stats = get_audience_stats()
    past_issues = (
        NewsletterIssue.query.filter(NewsletterIssue.status.in_(('sent', 'failed')))
        .order_by(NewsletterIssue.id.desc())
        .limit(20)
        .all()
    )
    recent_subscribers = Subscriber.query.order_by(Subscriber.created_at.desc()).limit(50).all()
    preview_html = format_newsletter_body(draft.body) if (draft and draft.body) else ""
    return render_template(
        'main/newsletter_admin.html',
        draft=draft,
        active_campaign=active_campaign,
        campaign_progress=campaign_progress,
        daily_batch_limit=DAILY_BATCH_SIZE,
        preview_html=preview_html,
        stats=stats,
        past_issues=past_issues,
        recent_subscribers=recent_subscribers,
    )


@main.route('/admin/newsletter/save', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_save():
    from services.newsletter import save_draft

    issue_id = request.form.get('issue_id', type=int)
    ok_subj, subject = validate_clean_text(request.form.get('subject'), field_name='Subject', required=True, max_length=300)
    ok_body, body = validate_safe_html(request.form.get('body'), field_name='Newsletter body', required=True, max_length=200000)
    if not ok_subj or not ok_body:
        flash(subject if not ok_subj else body, 'danger')
        return redirect(url_for('main.admin_newsletter'))

    draft = save_draft(subject=subject, body=body, issue_id=issue_id)
    flash(f'Draft #{draft.id} saved.', 'success')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/test', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_test():
    from services.newsletter import get_current_draft, send_test_newsletter

    draft = get_current_draft()
    raw_subject = request.form.get('subject') or (draft.subject if draft else '')
    raw_body = request.form.get('body') or (draft.body if draft else '')
    ok_subj, subject = validate_clean_text(raw_subject, field_name='Subject', required=True, max_length=300)
    ok_body, body = validate_safe_html(raw_body, field_name='Newsletter body', required=True, max_length=200000)
    ok_email, test_email = validate_email_input(request.form.get('test_email') or current_user.email, required=True)

    if not ok_subj or not ok_body:
        flash(subject if not ok_subj else body, 'warning')
        return redirect(url_for('main.admin_newsletter'))
    if not ok_email:
        flash(test_email, 'warning')
        return redirect(url_for('main.admin_newsletter'))

    ok, err = send_test_newsletter(subject=subject, body=body, test_email=test_email)
    if ok:
        flash(f'Test preview sent to {test_email}.', 'success')
    else:
        flash(f'Test email failed: {err or "Check email provider credentials."}', 'danger')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/approve', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_approve():
    from services.newsletter import DAILY_BATCH_SIZE, approve_issue

    issue_id = request.form.get('issue_id', type=int)
    raw_subj = request.form.get('subject')
    raw_body = request.form.get('body')
    ok_subj, subject = validate_clean_text(raw_subj, field_name='Subject', max_length=300)
    ok_body, body = validate_safe_html(raw_body, field_name='Newsletter body', max_length=200000)
    if not ok_subj or not ok_body:
        flash(subject if not ok_subj else body, 'danger')
        return redirect(url_for('main.admin_newsletter'))
    subject = subject or None
    body = body or None
    try:
        issue = approve_issue(
            issue_id=issue_id,
            subject=subject,
            body=body,
            daily_batch_size=DAILY_BATCH_SIZE,
        )
        flash(
            f'Issue #{issue.id} ("{issue.subject}") approved for daily delivery at {issue.daily_batch_size} recipients/day!',
            'success',
        )
    except ValueError as exc:
        flash(str(exc), 'danger')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/send-batch', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_send_batch():
    from services.newsletter import (
        dispatch_next_batch_async,
        get_active_campaign,
        send_next_batch,
    )

    issue_id = request.form.get('issue_id', type=int)
    active = get_active_campaign() if not issue_id else None
    target_id = issue_id or (active.id if active else None)
    if not target_id:
        flash('No approved newsletter campaign found to send.', 'warning')
        return redirect(url_for('main.admin_newsletter'))

    if current_app.config.get('TESTING'):
        result = send_next_batch(
            target_id,
            admin_user_id=current_user.id,
            pace_seconds=0,
        )
        if result.get('ok'):
            if result.get('completed'):
                flash(
                    f"Campaign completed! {result['sent']} sent in final batch ({result.get('total_sent', 0)} total delivered).",
                    'success',
                )
            else:
                flash(
                    f"Daily batch sent: {result['sent']} delivered, {result['failed']} failed. {result['remaining']} remaining for tomorrow.",
                    'success',
                )
        else:
            flash(result.get('error') or 'Could not send batch.', 'warning' if result.get('daily_cap_reached') else 'danger')
    else:
        dispatch_next_batch_async(current_app._get_current_object(), target_id, admin_user_id=current_user.id)
        flash('Daily batch (up to 80 recipients) started in background! You will be notified upon completion.', 'info')

    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/pause', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_pause():
    from services.newsletter import toggle_pause_issue

    issue_id = request.form.get('issue_id', type=int)
    issue = toggle_pause_issue(issue_id) if issue_id else None
    if issue:
        flash(f'Campaign #{issue.id} is now {issue.status}.', 'info')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/delete', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_delete():
    from services.newsletter import delete_draft

    issue_id = request.form.get('issue_id', type=int)
    if issue_id and delete_draft(issue_id):
        flash(f'Draft #{issue_id} deleted.', 'info')
    else:
        flash('Only draft or paused issues can be deleted.', 'warning')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/archive', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_archive():
    from services.newsletter import archive_issue

    issue_id = request.form.get('issue_id', type=int)
    issue = archive_issue(issue_id) if issue_id else None
    if issue:
        flash(f'Campaign #{issue.id} cancelled and archived.', 'info')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/admin/newsletter/sync', methods=['POST'])
@admin_required
@limiter.exempt
def admin_newsletter_sync():
    from services.newsletter import subscribe_public_email, sync_all_users_to_subscribers

    action = (request.form.get('action') or 'sync_users').strip()
    if action == 'add_subscriber':
        email = request.form.get('email') or ''
        name = request.form.get('name') or ''
        ok_name, name = validate_clean_text(name, field_name='Name', max_length=120)
        if not ok_name:
            flash(name, 'danger')
            return redirect(url_for('main.admin_newsletter'))
        ok, msg = subscribe_public_email(email=email, name=name)
        flash(msg, 'success' if ok else 'danger')
    else:
        changed = sync_all_users_to_subscribers()
        flash(f'Synchronized subscriber list ({changed} records updated).', 'success')
    return redirect(url_for('main.admin_newsletter'))


@main.route('/newsletter/subscribe', methods=['POST'])
@limiter.limit("20 per hour")
def newsletter_subscribe():
    from services.newsletter import subscribe_public_email

    if request.is_json:
        payload = request.get_json() or {}
        email = payload.get('email', '')
        name = payload.get('name', '')
    else:
        email = request.form.get('email', '')
        name = request.form.get('name', '')

    ok_name, name = validate_clean_text(name, field_name='Name', max_length=120)
    if not ok_name:
        if request.is_json or request.headers.get('Accept') == 'application/json':
            return jsonify({'ok': False, 'message': name}), 400
        flash(name, 'danger')
        return redirect(request.referrer or url_for('main.index'))

    ok, msg = subscribe_public_email(email=email, name=name)
    if request.is_json or request.headers.get('Accept') == 'application/json':
        return jsonify({'ok': ok, 'message': msg}), (200 if ok else 400)

    flash(msg, 'success' if ok else 'danger')
    return redirect(request.referrer or url_for('main.index'))


@main.route('/unsubscribe', methods=['GET', 'POST'])
@limiter.limit("15 per hour", methods=["POST"])
def unsubscribe():
    from services.newsletter import process_unsubscribe, verify_unsubscribe_token

    if request.method == 'POST':
        ok_email, email = validate_email_input(request.form.get('email'), required=True)
        token = (request.form.get('token') or '').strip()
        if not ok_email:
            flash(email, 'warning')
            return render_template('main/unsubscribe.html', unsubscribed=False, email='', token=token)
        if token and not verify_unsubscribe_token(email, token):
            flash('Invalid or expired unsubscribe token.', 'danger')
            return render_template('main/unsubscribe.html', unsubscribed=False, email=email, token='')
        process_unsubscribe(email)
        return render_template('main/unsubscribe.html', unsubscribed=True, email=email)

    email = (request.args.get('email') or '').strip().lower()
    token = (request.args.get('token') or '').strip()
    if email and token and verify_unsubscribe_token(email, token):
        process_unsubscribe(email)
        return render_template('main/unsubscribe.html', unsubscribed=True, email=email)

    return render_template('main/unsubscribe.html', unsubscribed=False, email=email, token=token)


# ---------- Notifications API ----------

_NOTIFICATION_CATEGORY_TERMS = {
    'security': ('login', 'password', 'security', 'suspicious', 'authentication'),
    'movie_studio': ('movie studio', 'project', 'scene', 'render'),
    'billing': ('payment', 'subscription', 'credit', 'upgrade', 'billing', 'invoice', 'expir'),
    'generation': ('generation', 'video', 'image', 'voice', 'generated', 'failed'),
}


def _notification_text_expression(Notification):
    from sqlalchemy import func

    return func.lower(
        func.coalesce(Notification.title, '') + ' ' +
        func.coalesce(Notification.message, '') + ' ' +
        func.coalesce(Notification.type, '')
    )


def _notification_category_matches(Notification, category):
    from sqlalchemy import and_, not_, or_

    text = _notification_text_expression(Notification)
    matches = {
        name: or_(*(text.like('%' + term + '%') for term in terms))
        for name, terms in _NOTIFICATION_CATEGORY_TERMS.items()
    }

    if category == 'general':
        return not_(or_(*matches.values()))
    if category == 'security':
        return matches[category]
    if category == 'movie_studio':
        return and_(matches[category], not_(matches['security']))
    if category == 'billing':
        return and_(
            matches[category],
            not_(or_(matches['security'], matches['movie_studio'])),
        )
    return and_(
        matches['generation'],
        not_(or_(matches['security'], matches['movie_studio'], matches['billing'])),
    )


def _notification_category(notification):
    text = '{} {} {}'.format(
        notification.title or '',
        notification.message or '',
        notification.type or '',
    ).lower()
    for category in ('security', 'movie_studio', 'billing', 'generation'):
        if any(term in text for term in _NOTIFICATION_CATEGORY_TERMS[category]):
            return category
    return 'general'


def _serialize_notification(notification):
    from urllib.parse import urlparse
    from services.ai_products import sanitize_generated_text

    link = notification.link
    if link:
        parsed_link = urlparse(link)
        if parsed_link.netloc:
            request_host = (urlparse(request.host_url).hostname or '').lower()
            if (parsed_link.hostname or '').lower() == request_host:
                link = parsed_link.path or '/'
                if parsed_link.query:
                    link += '?' + parsed_link.query
                if parsed_link.fragment:
                    link += '#' + parsed_link.fragment
            else:
                link = None
        elif not link.startswith('/') or link.startswith('//'):
            link = None

    return {
        'id': notification.id,
        'title': sanitize_generated_text(notification.title),
        'message': sanitize_generated_text(notification.message),
        'link': link,
        'type': notification.type,
        'category': _notification_category(notification),
        'is_read': notification.is_read,
        'created_at': notification.created_at.isoformat() if notification.created_at else None,
    }


@main.route('/notifications')
@login_required
def notifications():
    return render_template('main/notifications.html')


@main.route('/api/notifications')
@login_required
def api_notifications():
    from flask import make_response
    from models import Notification

    unread_count = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).count()
    notifs = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(20).all()
    response = make_response(jsonify([_serialize_notification(n) for n in notifs]))
    response.headers['X-Unread-Count'] = str(unread_count)
    response.headers['Cache-Control'] = 'no-store'
    return response


@main.route('/api/notifications/history')
@login_required
def api_notification_history():
    from models import Notification

    status = request.args.get('status', 'all').lower()
    category = request.args.get('category', 'all').lower()
    if status not in ('all', 'unread', 'read'):
        return jsonify({'error': 'Invalid notification status.'}), 400
    if category not in ('all', 'general', 'generation', 'billing', 'security', 'movie_studio'):
        return jsonify({'error': 'Invalid notification category.'}), 400

    page = max(request.args.get('page', 1, type=int) or 1, 1)
    per_page = min(max(request.args.get('per_page', 20, type=int) or 20, 1), 50)
    query = Notification.query.filter_by(user_id=current_user.id)
    if status == 'unread':
        query = query.filter_by(is_read=False)
    elif status == 'read':
        query = query.filter_by(is_read=True)
    if category != 'all':
        query = query.filter(_notification_category_matches(Notification, category))

    search = request.args.get('q', '').strip()[:100]
    if search:
        escaped_search = search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        text = _notification_text_expression(Notification)
        query = query.filter(text.like('%' + escaped_search.lower() + '%', escape='\\'))

    total = query.count()
    page_count = (total + per_page - 1) // per_page
    if page_count and page > page_count:
        page = page_count
    notifications_page = query.order_by(
        Notification.created_at.desc(), Notification.id.desc()
    ).offset((page - 1) * per_page).limit(per_page).all()
    unread_count = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).count()
    return jsonify({
        'notifications': [_serialize_notification(n) for n in notifications_page],
        'total': total,
        'unread_count': unread_count,
        'page': page,
        'per_page': per_page,
        'pages': page_count,
    })


@main.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
@login_required
def api_notification_read(notif_id):
    from models import Notification
    notif = Notification.query.filter_by(id=notif_id, user_id=current_user.id).first_or_404()
    notif.is_read = True
    db.session.commit()
    return jsonify({'ok': True})


@main.route('/api/notifications/read-all', methods=['POST'])
@login_required
def api_notifications_read_all():
    from models import Notification

    updated = Notification.query.filter_by(
        user_id=current_user.id, is_read=False
    ).update({'is_read': True}, synchronize_session=False)
    db.session.commit()
    return jsonify({'ok': True, 'updated': updated})


@main.route('/admin/notifications/send', methods=['POST'])
@main.route('/admin/notifications/broadcast', methods=['POST'])
@admin_required
@csrf.exempt
@limiter.exempt
def admin_notifications_send():
    """Send in-app notifications to all users, specific plan tiers, or an individual user."""
    from models import Notification, User
    from sqlalchemy import or_

    is_json = request.is_json
    data = request.get_json(silent=True) if is_json else request.form

    ok_title, title = validate_clean_text(data.get('title'), field_name='Title', required=True, max_length=200)
    ok_msg, message = validate_clean_text(data.get('message'), field_name='Message', required=True, max_length=2000)
    ok_link, link = validate_relative_or_https_url(data.get('link'), allow_empty=True)
    notif_type = (data.get('type') or 'info').strip().lower()
    if notif_type not in ('info', 'success', 'warning', 'promo'):
        notif_type = 'info'

    target = (data.get('target') or 'all').strip().lower()

    if not ok_title or not ok_msg or not ok_link:
        err = title if not ok_title else (message if not ok_msg else link)
        if is_json:
            return jsonify({'ok': False, 'error': err}), 400
        flash(err, 'danger')
        return redirect(url_for('main.admin') + '#notifications')

    # Resolve target recipients
    recipients = []
    if target == 'single':
        user_id = data.get('user_id')
        user_identifier = (data.get('user_identifier') or '').strip()
        user = None
        if user_id:
            try:
                user = db.session.get(User, int(user_id))
            except (ValueError, TypeError):
                pass
        if not user and user_identifier:
            user = User.query.filter(
                or_(User.email.ilike(user_identifier), User.username.ilike(user_identifier))
            ).first()
        if not user:
            err = f"User '{user_identifier or user_id}' was not found."
            if is_json:
                return jsonify({'ok': False, 'error': err}), 404
            flash(err, 'danger')
            return redirect(url_for('main.admin') + '#notifications')
        recipients = [user]

    elif target == 'plan':
        plan = (data.get('plan') or '').strip().lower()
        if plan == 'paid':
            recipients = User.query.filter(User.plan.in_(['creator', 'pro', 'studio', 'director'])).all()
        elif plan == 'free':
            recipients = User.query.filter(or_(User.plan.in_(['free', 'spark', None]), User.plan == '')).all()
        elif plan in ('creator', 'studio', 'director'):
            if plan == 'creator':
                recipients = User.query.filter(User.plan.in_(['creator', 'pro'])).all()
            else:
                recipients = User.query.filter_by(plan=plan).all()
        else:
            recipients = User.query.filter(User.plan != 'banned').all()

    else:  # 'all'
        recipients = User.query.filter(User.plan != 'banned').all()

    if not recipients:
        err = 'No recipients found for this target selection.'
        if is_json:
            return jsonify({'ok': False, 'error': err}), 400
        flash(err, 'warning')
        return redirect(url_for('main.admin') + '#notifications')

    new_notifs = [
        Notification(
            user_id=u.id,
            title=title,
            message=message,
            link=link,
            type=notif_type,
        )
        for u in recipients
    ]
    db.session.add_all(new_notifs)
    db.session.commit()

    count = len(recipients)
    msg = f"In-app notification successfully delivered to {count} creator{'s' if count != 1 else ''}!"
    if is_json:
        return jsonify({'ok': True, 'sent_to': count, 'message': msg})

    flash(msg, 'success')
    return redirect(url_for('main.admin') + '#notifications')


# ---------- Legacy promo entry redirects to unified marketing ----------

@main.route('/admin/campaigns', methods=['GET', 'POST'])
@admin_required
@limiter.exempt
def admin_promo_campaigns():
    if request.method == 'POST':
        flash('Use the unified campaign composer to generate, review, and launch all channels together.', 'info')
    return redirect(url_for('main.admin_marketing_campaigns'))


# ---------- PWA Routes ----------

@main.route('/offline')
def offline():
    return render_template('main/offline.html')


@main.route('/download-app')
def download_app():
    return render_template('main/download.html')

@main.route('/download/video/<int:generation_id>')
@login_required
def download_video_file(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)
    if not generation.video_url:
        flash('Video not available.', 'danger')
        return redirect(url_for('main.history'))

    as_attachment = request.args.get('inline') != '1'
    if as_attachment and current_user.plan == 'free' and not generation.ad_watched:
        return redirect(url_for('main.watch_ad', generation_id=generation.id))

    return _proxy_generated_media(
        generation.video_url,
        f'afrigen-video-{generation_id}.mp4',
        'video/mp4',
        as_attachment=as_attachment,
    )


@main.route('/download/image/<int:generation_id>')
@login_required
def download_image_file(generation_id):
    generation = Generation.query.get_or_404(generation_id)
    if generation.user_id != current_user.id:
        abort(403)
    if not generation.image_url:
        flash('Image not available.', 'danger')
        return redirect(url_for('main.history'))

    return _proxy_generated_media(
        generation.image_url,
        f'afrigen-image-{generation_id}.jpg',
        'image/jpeg',
        as_attachment=request.args.get('inline') != '1',
    )


def _proxy_generated_media(url, filename, content_type, as_attachment=False):
    from services.media_proxy import MediaProxyError, proxy_media
    from services.ai_products import customer_error

    try:
        return proxy_media(url, filename, content_type, as_attachment=as_attachment)
    except MediaProxyError:
        logger.exception('Generated media proxy failed')
        product = (
            'video' if content_type.startswith('video/')
            else 'voice' if content_type.startswith('audio/')
            else 'image'
        )
        return customer_error(product), 502, {'Content-Type': 'text/plain; charset=utf-8'}


@main.route('/media/generation/<int:generation_id>/<media_type>')
@login_required
def generation_media(generation_id, media_type):
    generation = Generation.query.filter_by(
        id=generation_id,
        user_id=current_user.id,
    ).first_or_404()
    media = {
        'video': (generation.video_url, 'video/mp4'),
        'image': (generation.image_url, 'image/jpeg'),
        'audio': (generation.audio_url, 'audio/mpeg'),
    }.get(media_type)
    if not media or not media[0]:
        abort(404)
    return _proxy_generated_media(
        media[0],
        f'afrigen-{media_type}-{generation_id}',
        media[1],
        as_attachment=request.args.get('download') == '1',
    )


@main.route('/v/<token>/media/<media_type>')
def public_share_media(token, media_type):
    from services.share import load_share_token

    generation_id = load_share_token(token)
    if generation_id is None:
        abort(404)
    generation = Generation.query.get(generation_id)
    if not generation or generation.status != 'completed':
        abort(404)

    media = {
        'video': (generation.video_url, 'video/mp4'),
        'image': (generation.image_url, 'image/jpeg'),
    }.get(media_type)
    if not media or not media[0]:
        abort(404)
    return _proxy_generated_media(
        media[0],
        f'afrigen-{media_type}-{generation_id}',
        media[1],
    )

# --- RECREATED MISSING ROUTES ---

@main.route('/create')
@login_required
def create():
    from models import Generation
    raw_mode = (request.args.get('mode') or 'video').lower().strip()
    mode_aliases = {
        'video': 'video',
        't2v': 'video',
        'image': 'image',
        'photo': 'image',
        't2i': 'image',
        'animate': 'animate',
        'img2vid': 'animate',
        'image-to-video': 'animate',
        'voice': 'voice',
        'voiceover': 'voice',
        'tts': 'voice',
        'speech': 'voice',
    }
    initial_mode = mode_aliases.get(raw_mode, 'video')
    # Resolve creation-mode entitlements server-side so Free users cannot
    # enter video modes by opening /create?mode=video or ?mode=animate.
    can_generate_video = (
        is_paid_plan(current_user.plan)
        or (getattr(current_user, 'free_video_allowance', 0) or 0) > 0
    )
    from services.credits import get_tier
    can_generate_image_to_video = get_tier(current_user.plan) >= 2

    if initial_mode == 'video' and not can_generate_video:
        initial_mode = 'image'
    if initial_mode == 'animate' and not can_generate_image_to_video:
        initial_mode = 'image'

    recent_creations = Generation.query.filter_by(
        user_id=current_user.id
    ).order_by(
        Generation.created_at.desc()
    ).limit(6).all()

    return render_template(
        'main/create.html',
        initial_mode=initial_mode,
        can_generate_video=can_generate_video,
        can_generate_image_to_video=can_generate_image_to_video,
        recent_creations=recent_creations
    )

@main.route('/brands')
@login_required
def brands():
    return render_template('main/brands.html')


@main.route('/api/brands', methods=['GET', 'POST'])
@login_required
def api_brands():
    from models import Brand, db

    if request.method == 'GET':
        brands = Brand.query.filter_by(user_id=current_user.id).order_by(Brand.name.asc()).all()
        return jsonify({"brands": [
            {
                "id": brand.id,
                "name": brand.name,
                "industry": brand.industry,
                "voice": brand.voice,
                "colors": brand.primary_color,
                "audience": brand.target_audience,
                "instructions": brand.custom_instructions,
                "primary_color": brand.primary_color,
                "secondary_color": brand.secondary_color,
                "accent_color": brand.accent_color,
                "typography": brand.typography,
            }
            for brand in brands
        ]})

    data = request.get_json(silent=True) or {}
    ok_name, name = validate_clean_text(data.get('name'), field_name='Brand name', required=True, max_length=120)
    if not ok_name:
        return jsonify({"ok": False, "error": name}), 400
    ok_ind, industry = validate_clean_text(data.get('industry'), field_name='Industry', max_length=120)
    ok_voice, voice = validate_clean_text(data.get('voice'), field_name='Brand voice', max_length=120)
    ok_colors, colors = validate_clean_text(data.get('colors') or data.get('primary_color'), field_name='Colors', max_length=60)
    ok_aud, audience = validate_clean_text(data.get('audience') or data.get('target_audience'), field_name='Audience', max_length=500)
    ok_inst, instructions = validate_clean_text(data.get('instructions') or data.get('custom_instructions'), field_name='Instructions', max_length=2000)
    for valid, err in ((ok_ind, industry), (ok_voice, voice), (ok_colors, colors), (ok_aud, audience), (ok_inst, instructions)):
        if not valid:
            return jsonify({"ok": False, "error": err}), 400
    brand = Brand(
        user_id=current_user.id,
        name=name,
        industry=industry or None,
        voice=voice or None,
        primary_color=colors or None,
        target_audience=audience or None,
        custom_instructions=instructions or None,
    )
    db.session.add(brand)
    db.session.commit()
    return jsonify({"ok": True, "brand": {"id": brand.id, "name": brand.name}}), 201


@main.route('/api/brands/<int:brand_id>', methods=['DELETE'])
@login_required
def api_brand_delete(brand_id):
    from models import Brand, db
    brand = Brand.query.filter_by(id=brand_id, user_id=current_user.id).first()
    if not brand:
        return jsonify({"ok": False, "error": "Brand not found."}), 404
    db.session.delete(brand)
    db.session.commit()
    return jsonify({"ok": True})

@main.route('/campaigns')
@login_required
def campaigns():
    return render_template('main/campaigns.html')

@main.route('/automations')
@login_required
def automations():
    return render_template('main/automations.html')


# ==============================================================================
# AFRIGEN AUTONOMOUS SOCIAL MARKETING & PUBLISHING ENGINE
# ==============================================================================

@main.route('/social-automation')
@login_required
def social_automation_dashboard():
    abort(404)


@main.route('/social-automation/generate', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_generate_post():
    """Generate a single post or full daily batch autonomously."""
    from services.social_engine import generate_autonomous_post, generate_daily_social_schedule
    data = request.get_json() or request.form.to_dict() or {}
    mode = data.get("mode", "single")  # "single" or "daily_batch"
    platform = data.get("platform", "facebook")
    pillar = data.get("pillar")
    content_format = data.get("format")

    try:
        if mode == "daily_batch":
            posts = generate_daily_social_schedule(current_user.id)
            if posts:
                flash(f"Generated {len(posts)} daily autonomous posts (Facebook + LinkedIn).", "success")
                return jsonify({"ok": True, "count": len(posts), "message": "Daily schedule generated successfully."})
            else:
                return jsonify({"ok": False, "error": "Could not generate batch. Verify automation is enabled."}), 400
        else:
            post = generate_autonomous_post(
                user_id=current_user.id,
                platform=platform,
                preferred_pillar=pillar,
                preferred_format=content_format,
            )
            if post:
                flash(f"Autonomous {platform.capitalize()} post created ({post.status}).", "success")
                return jsonify({
                    "ok": True,
                    "post_id": post.id,
                    "title": post.title,
                    "caption": post.caption,
                    "media_url": post.media_url,
                    "status": post.status,
                    "quality_score": post.quality_score,
                })
            else:
                return jsonify({"ok": False, "error": "Post generation failed. Please check automation settings."}), 400
    except Exception as exc:
        logger.exception("Social generation route error: %s", redact_sensitive_data(str(exc)))
        return jsonify({"ok": False, "error": "Social post generation failed."}), 500


@main.route('/social-automation/pause', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_toggle_pause():
    """Emergency toggle to pause or resume autonomous publishing without deleting scheduled jobs."""
    from services.social_engine import get_or_create_settings
    settings = get_or_create_settings(current_user.id)
    settings.emergency_paused = not settings.emergency_paused
    db.session.commit()
    state_str = "PAUSED" if settings.emergency_paused else "RESUMED"
    flash(f"Autonomous social publishing has been {state_str}.", "warning" if settings.emergency_paused else "success")
    if request.is_json:
        return jsonify({"ok": True, "emergency_paused": settings.emergency_paused})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/settings', methods=['POST'])
@login_required
def social_automation_update_settings():
    """Update automation preferences, content pillar ratios, and Hugging Face models."""
    from services.social_engine import get_or_create_settings
    import json
    settings = get_or_create_settings(current_user.id)
    data = request.form.to_dict() or request.get_json() or {}

    settings.enabled = (data.get("enabled") in (True, "true", "on", "1"))
    settings.facebook_enabled = (data.get("facebook_enabled") in (True, "true", "on", "1"))
    settings.linkedin_enabled = (data.get("linkedin_enabled") in (True, "true", "on", "1"))
    settings.allow_video_generation = (data.get("allow_video_generation") in (True, "true", "on", "1"))
    settings.allow_image_generation = (data.get("allow_image_generation") in (True, "true", "on", "1"))

    if data.get("hf_image_model"):
        settings.hf_image_model = data.get("hf_image_model").strip()
    if data.get("hf_video_model"):
        settings.hf_video_model = data.get("hf_video_model").strip()

    # Pillar percentages
    pillars = ["education", "demo", "industry_insights", "product_updates", "community", "case_study", "promotion"]
    new_ratios = {}
    for p in pillars:
        val = data.get(f"pillar_{p}")
        if val is not None:
            try:
                new_ratios[p] = int(val)
            except (ValueError, TypeError):
                pass
    if new_ratios and sum(new_ratios.values()) > 0:
        settings.pillar_ratios_json = json.dumps(new_ratios)

    db.session.commit()
    flash("Social automation preferences saved successfully.", "success")
    if request.is_json:
        return jsonify({"ok": True, "message": "Settings updated."})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/posts/<int:post_id>/publish-now', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_publish_now(post_id):
    """Force immediate execution of a scheduled post."""
    from models import SocialPost, SocialPublishingJob
    from services.social_publisher import process_single_publishing_job

    post = SocialPost.query.filter_by(id=post_id, user_id=current_user.id).first_or_404()
    job = SocialPublishingJob.query.filter_by(post_id=post.id).first()
    if not job:
        job = SocialPublishingJob(
            user_id=current_user.id,
            post_id=post.id,
            platform=post.platform,
            status="pending",
            scheduled_time=datetime.now(timezone.utc),
            idempotency_key=f"manual_{post.id}_{uuid.uuid4().hex[:8]}"
        )
        db.session.add(job)
        db.session.commit()

    res = process_single_publishing_job(job)
    if res.get("ok"):
        flash(f"Post #{post.id} published successfully to {post.platform.capitalize()}!", "success")
        return jsonify({"ok": True, "post_url": res.get("post_url")})
    else:
        flash(f"Publishing failed: {res.get('error')}", "danger")
        return jsonify({"ok": False, "error": res.get("error")}), 400


@main.route('/social-automation/posts/<int:post_id>/cancel', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_cancel_post(post_id):
    """Cancel a pending/scheduled social post."""
    from models import SocialPost, SocialPublishingJob
    post = SocialPost.query.filter_by(id=post_id, user_id=current_user.id).first_or_404()
    post.status = "cancelled"
    for job in post.jobs:
        job.status = "cancelled"
    db.session.commit()
    flash(f"Post #{post.id} was cancelled.", "info")
    if request.is_json:
        return jsonify({"ok": True})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/analytics/sync', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_sync_analytics():
    """Trigger on-demand analytics synchronization for recent posts."""
    from services.social_analytics import sync_all_recent_analytics
    sync_all_recent_analytics(current_user.id)
    flash("Social media engagement metrics synchronized.", "success")
    if request.is_json:
        return jsonify({"ok": True})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/campaigns/create', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_create_campaign():
    """Create a new marketing campaign and optionally autogenerate scheduled posts."""
    from models import SocialCampaign
    from services.social_engine import generate_campaign_posts
    data = request.form.to_dict() or request.get_json() or {}

    name = data.get("name", "").strip()
    if not name:
        flash("Campaign name is required.", "danger")
        if request.is_json:
            return jsonify({"ok": False, "error": "Campaign name is required."}), 400
        return redirect(url_for('main.social_automation_dashboard'))

    objective = data.get("objective", "awareness")
    target_audience = data.get("target_audience", "African creators, entrepreneurs, and digital marketers")
    platforms = data.get("platforms", ["facebook", "linkedin"])
    if isinstance(platforms, str):
        try:
            platforms = json.loads(platforms)
        except Exception:
            platforms = [p.strip() for p in platforms.split(",") if p.strip()]
    if not platforms:
        platforms = ["facebook", "linkedin"]

    start_date_str = data.get("start_date")
    end_date_str = data.get("end_date")
    start_date = None
    end_date = None
    if start_date_str:
        try:
            start_date = datetime.fromisoformat(start_date_str)
        except Exception:
            pass
    if end_date_str:
        try:
            end_date = datetime.fromisoformat(end_date_str)
        except Exception:
            pass

    campaign = SocialCampaign(
        user_id=current_user.id,
        name=name,
        objective=objective,
        target_audience=target_audience,
        start_date=start_date,
        end_date=end_date,
        platforms_json=json.dumps(platforms),
        content_strategy=data.get("content_strategy", ""),
        creative_requirements=data.get("creative_requirements", ""),
        status="active"
    )
    db.session.add(campaign)
    db.session.commit()

    # Autogenerate posts if requested
    autogen = data.get("autogenerate_posts") in (True, "true", "on", "1")
    created_posts = []
    if autogen:
        created_posts = generate_campaign_posts(campaign.id, current_user.id, posts_count=4)

    flash(f"Campaign '{name}' created with {len(created_posts)} autonomous posts scheduled.", "success")
    if request.is_json:
        return jsonify({"ok": True, "campaign_id": campaign.id, "posts_count": len(created_posts)})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/campaigns/<int:campaign_id>/generate-posts', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_generate_campaign_posts_route(campaign_id):
    """Trigger AI generation of cohesive campaign posts."""
    from services.social_engine import generate_campaign_posts
    posts = generate_campaign_posts(campaign_id, current_user.id, posts_count=4)
    flash(f"Generated {len(posts)} scheduled posts for this campaign.", "success")
    if request.is_json:
        return jsonify({"ok": True, "posts_count": len(posts)})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/campaigns/<int:campaign_id>/delete', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_delete_campaign(campaign_id):
    """Delete marketing campaign and unlink associated posts."""
    from models import SocialCampaign
    campaign = SocialCampaign.query.filter_by(id=campaign_id, user_id=current_user.id).first_or_404()
    db.session.delete(campaign)
    db.session.commit()
    flash("Campaign deleted.", "info")
    if request.is_json:
        return jsonify({"ok": True})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/posts/<int:post_id>/edit', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_edit_post(post_id):
    """Update post caption, CTA, hashtags, or scheduled time, and recalculate QA score."""
    from models import SocialPost
    from services.social_qa import run_social_quality_audit
    post = SocialPost.query.filter_by(id=post_id, user_id=current_user.id).first_or_404()
    data = request.form.to_dict() or request.get_json() or {}

    if data.get("caption"):
        post.caption = data.get("caption").strip()
    if data.get("call_to_action"):
        post.call_to_action = data.get("call_to_action").strip()
    if data.get("hashtags"):
        post.hashtags = data.get("hashtags").strip()
    if data.get("title"):
        post.title = data.get("title").strip()

    if data.get("scheduled_at"):
        try:
            post.scheduled_at = datetime.fromisoformat(data.get("scheduled_at"))
            for job in post.jobs:
                job.scheduled_time = post.scheduled_at
        except Exception:
            pass

    # Recalculate QA score
    qa = run_social_quality_audit(
        caption=post.caption,
        platform=post.platform,
        content_format=post.content_format,
        media_url=post.media_url,
        call_to_action=post.call_to_action
    )
    post.quality_score = qa["score"]
    post.quality_checks_json = json.dumps(qa["checks"])
    if qa["passed"] and post.status in ("retry_pending", "failed"):
        post.status = "scheduled"

    db.session.commit()
    flash(f"Post #{post.id} updated (QA Score: {post.quality_score}%).", "success")
    if request.is_json:
        return jsonify({"ok": True, "post_id": post.id, "quality_score": post.quality_score})
    return redirect(url_for('main.social_automation_dashboard'))


@main.route('/social-automation/creative/generate', methods=['POST'])
@csrf.exempt
@login_required
def social_automation_generate_creative_route():
    """Generate image or video creative directly in the Creative Studio via Hugging Face."""
    from models import SocialMediaAsset
    from services.social_creative_hf import generate_social_image, generate_social_video
    data = request.get_json() or request.form.to_dict() or {}

    prompt = data.get("prompt", "").strip()
    if not prompt:
        return jsonify({"ok": False, "error": "Creative prompt is required."}), 400

    media_type = data.get("media_type", "image")
    aspect_ratio = data.get("aspect_ratio", "1:1")
    model_override = data.get("model")

    if media_type == "video":
        result = generate_social_video(prompt, duration_seconds=5, aspect_ratio=aspect_ratio, model_override=model_override)
    else:
        result = generate_social_image(prompt, aspect_ratio=aspect_ratio, model_override=model_override, fallback_to_flyer=True)

    if result.get("ok"):
        asset = SocialMediaAsset(
            user_id=current_user.id,
            media_type=result.get("media_type", media_type),
            public_url=result.get("media_url"),
            provider=result.get("provider", "huggingface"),
            model_name=result.get("model_name"),
            dimensions=result.get("dimensions", "1080x1080"),
            duration_seconds=result.get("duration_seconds", 5 if media_type == "video" else None),
            status="ready"
        )
        db.session.add(asset)
        db.session.commit()
        return jsonify({
            "ok": True,
            "asset_id": asset.id,
            "media_url": asset.public_url,
            "media_type": asset.media_type,
            "provider": asset.provider,
            "model_name": asset.model_name
        })
    else:
        return jsonify({"ok": False, "error": result.get("error", "Creative generation failed.")}), 500


@main.route('/automations/assets/<asset_id>/media')
@login_required
def workflow_asset_media(asset_id):
    from models import WorkflowAsset

    asset = WorkflowAsset.query.filter_by(legacy_id=asset_id).first_or_404()
    if not asset.workflow or asset.workflow.user_id != current_user.id:
        abort(404)
    media_url = asset.file_url or asset.thumbnail_url
    content_type = {
        'image': 'image/jpeg',
        'video': 'video/mp4',
        'voice': 'audio/mpeg',
    }.get(asset.asset_type)
    if not media_url or not content_type:
        abort(404)
    return _proxy_generated_media(
        media_url,
        f'afrigen-automation-{asset.legacy_id}',
        content_type,
    )


@main.route('/automations/<log_id>')
@login_required
def automation_run_details(log_id):
    from services.automation import get_workflow_run, get_assets_for_run

    run = get_workflow_run(log_id)
    if run and run.get('workflow_id'):
        from models import Workflow
        workflow = Workflow.query.filter_by(
            legacy_id=run['workflow_id'], user_id=current_user.id
        ).first()
        if not workflow:
            run = None
    if not run:
        flash('Run details not found.', 'danger')
        return redirect(url_for('main.automations'))

    assets = get_assets_for_run(log_id)
    
    return render_template('main/automation_run_details.html', run=run, assets=assets)

@main.route('/assistant')
@login_required
def assistant():
    return render_template('main/assistant.html')

@main.route('/api/publishing/accounts', methods=['GET'])
@login_required
def publishing_accounts():
    from models import ConnectedAccount
    accounts = ConnectedAccount.query.filter_by(
        user_id=current_user.id, status='connected'
    ).order_by(ConnectedAccount.provider).all()
    accounts = [account for account in accounts if account.provider != 'facebook']
    return jsonify({
        'accounts': [
            {'provider': account.provider, 'name': account.account_name or account.provider.title()}
            for account in accounts
        ]
    })

@main.route('/api/publishing/publish', methods=['POST'])
@login_required
def publish_generated_content():
    from models import ConnectedAccount, PublishingRetryQueue, UserContent

    data = request.get_json(silent=True) or {}
    provider = (data.get('provider') or '').strip().lower()
    media_url = (data.get('media_url') or '').strip()
    generation_id = data.get('generation_id')
    if generation_id:
        media_type = data.get('media_type')
        if media_type not in ('video', 'image'):
            return jsonify({'ok': False, 'error': 'Choose a supported media type.'}), 400
        generation = Generation.query.filter_by(
            id=generation_id,
            user_id=current_user.id,
            status='completed',
        ).first()
        if not generation:
            return jsonify({'ok': False, 'error': 'Creation not found.'}), 404
        media_url = generation.video_url if media_type == 'video' else generation.image_url
        if not media_url:
            return jsonify({'ok': False, 'error': 'Media is not available.'}), 404
    if not provider or not media_url:
        return jsonify({'ok': False, 'error': 'A provider and media URL are required.'}), 400
    if not _is_safe_media_url(media_url):
        return jsonify({'ok': False, 'error': 'The media URL is not allowed.'}), 400
    data['media_url'] = media_url
    if provider == 'facebook':
        return jsonify({
            'ok': False,
            'error': 'Facebook integration has been discontinued.'
        }), 410

    account = ConnectedAccount.query.filter_by(
        user_id=current_user.id, provider=provider, status='connected'
    ).first()
    if not account:
        return jsonify({'ok': False, 'error': 'That account is not connected.'}), 404

    ok_title, title = validate_clean_text(data.get('title') or 'Created with Afrigen', field_name='Title', max_length=300)
    ok_body, body_text = validate_clean_text(data.get('text'), field_name='Post text', max_length=5000)
    if not ok_title or not ok_body:
        return jsonify({'ok': False, 'error': title if not ok_title else body_text}), 400
    content = UserContent(
        user_id=current_user.id,
        content_type=data.get('media_type') or 'video',
        title=title or 'Created with Afrigen',
        body=body_text,
        file_url=media_url,
        status='draft',
        source='manual_publish',
    )
    db.session.add(content)
    db.session.flush()

    action = data.get('action', 'publish_now')
    if action == 'schedule':
        scheduled_for = data.get('scheduled_for')
        try:
            next_attempt = datetime.fromisoformat(scheduled_for.replace('Z', '+00:00'))
            if next_attempt.tzinfo is None:
                next_attempt = next_attempt.replace(tzinfo=timezone.utc)
        except (AttributeError, ValueError):
            db.session.rollback()
            return jsonify({'ok': False, 'error': 'Choose a valid schedule time.'}), 400
        if next_attempt <= datetime.now(timezone.utc):
            db.session.rollback()
            return jsonify({'ok': False, 'error': 'Schedule time must be in the future.'}), 400

        db.session.add(PublishingRetryQueue(
            user_id=current_user.id,
            content_id=content.id,
            provider=provider,
            status='pending',
            next_attempt=next_attempt,
        ))
        db.session.commit()
        return jsonify({'ok': True, 'scheduled': True, 'message': 'Publishing scheduled.'})

    try:
        from services.connected_accounts.provider_registry import get_adapter
        result = get_adapter(provider).publish(current_user.id, content, data)
        logger.info("PUBLISH provider=%s user_id=%s status=%s", provider, current_user.id, 'success' if result.get('ok') else 'failed')
        if result.get('ok'):
            content.status = 'published'
            content.published_to = provider
            content.published_at = datetime.now(timezone.utc)
        db.session.commit()
        return jsonify(result)
    except Exception as exc:
        logger.error("PUBLISH provider=%s user_id=%s status=error type=%s", provider, current_user.id, type(exc).__name__)
        db.session.rollback()
        return jsonify({'ok': False, 'error': 'Publishing failed. Please try again.'}), 500

@main.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    from models import ServiceCredential, db
    from utils.encryption import encrypt_token
    from werkzeug.security import generate_password_hash
    from routes.auth import verify_user_password
    import json

    if request.method == 'POST':
        section = request.form.get('section')
        if section == 'account':
            current_password = request.form.get('current_password') or ''
            new_password = request.form.get('new_password') or ''
            confirm_password = request.form.get('confirm_password') or ''

            if not verify_user_password(current_user.password, current_password):
                flash('Your current password is incorrect.', 'danger')
                return redirect(url_for('main.settings'))
            if len(new_password) < 8 or len(new_password) > 256:
                flash('Your new password must be between 8 and 256 characters long.', 'danger')
                return redirect(url_for('main.settings'))
            if new_password != confirm_password:
                flash('The new passwords do not match.', 'danger')
                return redirect(url_for('main.settings'))

            current_user.password = generate_password_hash(new_password)
            db.session.commit()
            flash('Your password has been updated successfully.', 'success')
            return redirect(url_for('main.settings'))

        if section == 'notifications':
            current_user.email_notifications = bool(request.form.get('email_notifications') in ('on', 'true', '1', True))
            current_user.marketing_emails = bool(request.form.get('marketing_emails') in ('on', 'true', '1', True))
            current_user.product_updates = bool(request.form.get('product_updates') in ('on', 'true', '1', True))
            db.session.commit()
            try:
                from services.newsletter import sync_user_email_preferences
                sync_user_email_preferences(current_user)
            except Exception as exc:
                logger.warning("Could not sync newsletter preferences: %s", exc)
            flash('Notification preferences saved.', 'success')
            return redirect(url_for('main.settings'))

    # Load service credentials for UI
    creds = ServiceCredential.query.filter_by(user_id=current_user.id).all()
    service_creds = {}
    for c in creds:
        c.metadata_dict = json.loads(c.metadata_json) if c.metadata_json else {}
        service_creds[c.provider] = c

    return render_template('main/settings.html', service_creds=service_creds)

@main.route('/settings/credentials/save', methods=['POST'])
@login_required
def save_service_credential():
    from models import ServiceCredential, db
    from utils.encryption import encrypt_token
    import json
    
    service_type = request.form.get("service_type")
    provider_target = request.form.get("provider_target")
    allowed_email_targets = {'smtp', 'resend', 'mailgun', 'sendgrid'}
    if service_type != 'email' or provider_target not in allowed_email_targets:
        abort(404)
        
    cred = ServiceCredential.query.filter_by(user_id=current_user.id, provider=provider_target).first()
    if not cred:
        cred = ServiceCredential(user_id=current_user.id, provider=provider_target, service_type=service_type)
        db.session.add(cred)
        
    # Handle SMTP specifically
    if provider_target == 'smtp':
        ok_host, smtp_host = validate_clean_text(request.form.get("smtp_host"), field_name="SMTP host", required=True, max_length=255)
        ok_user, smtp_user = validate_clean_text(request.form.get("smtp_username"), field_name="SMTP username", required=True, max_length=255)
        raw_port = (request.form.get("smtp_port") or "587").strip()
        try:
            smtp_port_int = int(raw_port)
            if not 1 <= smtp_port_int <= 65535:
                raise ValueError()
        except (TypeError, ValueError):
            flash("SMTP port must be a number between 1 and 65535.", "danger")
            return redirect(url_for('main.settings'))
        if not ok_host or not ok_user:
            flash(smtp_host if not ok_host else smtp_user, "danger")
            return redirect(url_for('main.settings'))
        smtp_pass = request.form.get("smtp_password")
        
        if smtp_pass and smtp_pass != "********":
            cred.encrypted_key = encrypt_token(smtp_pass)
            
        cred.metadata_json = json.dumps({
            "host": smtp_host,
            "port": str(smtp_port_int),
            "username": smtp_user
        })
    else:
        # Standard API Key (e.g. openai, anthropic, resend)
        key = request.form.get(f"{provider_target}_key")
        if key and key != "********":
            cred.encrypted_key = encrypt_token(key)
            
    db.session.commit()
    flash(f"{provider_target.capitalize()} credentials saved successfully.", "success")
    
    return redirect(url_for('main.settings'))

@main.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    if request.method == 'POST':
        ok_username, new_username = validate_clean_text(
            request.form.get('username') if 'username' in request.form else current_user.username,
            field_name='Username',
            required=True,
            min_length=2,
            max_length=80,
        )
        ok_email, new_email = validate_email_input(
            request.form.get('email') if 'email' in request.form else current_user.email,
            required=True,
        )

        if not ok_username:
            flash(new_username, 'danger')
            return redirect(url_for('main.profile'))
        if not ok_email:
            flash(new_email, 'danger')
            return redirect(url_for('main.profile'))

        existing_username = User.query.filter(User.username == new_username, User.id != current_user.id).first()
        if existing_username:
            flash('This username is already taken. Please choose another one.', 'danger')
            return redirect(url_for('main.profile'))

        existing_email = User.query.filter(User.email == new_email, User.id != current_user.id).first()
        if existing_email:
            flash('This email is already registered to another account.', 'danger')
            return redirect(url_for('main.profile'))

        old_email = (current_user.email or '').strip().lower()
        email_changed = old_email != new_email.lower()
        current_user.username = new_username
        current_user.email = new_email

        profile_picture_file = request.files.get('profile_picture')
        if profile_picture_file and profile_picture_file.filename:
            ok_upload, ext_or_err = validate_image_upload(
                profile_picture_file,
                max_bytes=min(5 * 1024 * 1024, current_app.config.get('MAX_CONTENT_LENGTH', 10 * 1024 * 1024)),
            )
            if not ok_upload:
                flash(ext_or_err, 'danger')
                return redirect(url_for('main.profile'))

            extension = ext_or_err
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    suffix=f'.{extension}', delete=False
                ) as temp_file:
                    temp_path = temp_file.name
                profile_picture_file.save(temp_path)
                import fal_client
                profile_picture_url = fal_client.upload_file(temp_path)
                if not profile_picture_url:
                    raise RuntimeError('Fal did not return a profile image URL.')
                current_user.profile_picture = profile_picture_url
            except Exception:
                current_app.logger.exception('Profile picture upload failed')
                flash('Profile picture upload failed. Please try again.', 'danger')
                return redirect(url_for('main.profile'))
            finally:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)

        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('Something went wrong while saving your profile. Please try again.', 'danger')
            return redirect(url_for('main.profile'))

        flash('Profile updated successfully.', 'success')
        return redirect(url_for('main.profile'))

    return render_template('main/profile.html')

@main.route('/automation/build')
@login_required
def build_automation():
    from models import Brand, Campaign
    brand_id = request.args.get('brand_id') or None
    if brand_id:
        try:
            brand_id = int(brand_id)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Invalid brand ID."}), 400
    brand = None
    if brand_id:
        brand = Brand.query.filter_by(id=brand_id, user_id=current_user.id).first()
        if not brand:
            return jsonify({"ok": False, "error": "Selected brand was not found."}), 400
    campaigns = Campaign.query.filter_by(user_id=current_user.id).order_by(Campaign.created_at.desc()).all()
    brands = Brand.query.filter_by(user_id=current_user.id).order_by(Brand.name.asc()).all()
    return render_template('main/automation_builder.html', brand=brand, brands=brands, campaigns=campaigns)

@main.route('/campaign/build')
@login_required
def build_campaign():
    from models import Brand
    brands = Brand.query.filter_by(user_id=current_user.id).order_by(Brand.name.asc()).all()
    return render_template('main/campaign_builder.html', brands=brands)

@main.route('/campaign/<campaign_id>')
@login_required
def campaign_detail(campaign_id):
    from models import Campaign

    campaign = None
    if str(campaign_id).isdigit():
        campaign = Campaign.query.filter_by(id=int(campaign_id), user_id=current_user.id).first()
    else:
        campaign = Campaign.query.filter_by(title=campaign_id, user_id=current_user.id).first()

    if not campaign:
        flash('Campaign not found.', 'danger')
        return redirect(url_for('main.campaigns'))

    return render_template('main/campaign_dashboard.html', campaign_id=campaign.id)

# AI assistant endpoint
@main.route('/api/copilot', methods=['GET', 'POST'])
@login_required
def copilot_chat():
    data = request.get_json(silent=True) or {}
    ok_msg, message = validate_clean_text(data.get('message'), field_name='Prompt', required=True, max_length=4000)
    history = data.get('history') or []
    if not isinstance(history, list):
        return jsonify({"message": "Invalid conversation history.", "actions": []}), 400

    if not ok_msg:
        return jsonify({"message": message if 'script' in message.lower() else "Please send a prompt to begin.", "actions": []}), 400

    try:
        from services.copilot import process_copilot_request
        response = process_copilot_request(message, conversation_history=history)
        if not isinstance(response, dict):
            raise ValueError("Copilot response was not valid JSON.")
        return jsonify({
            "message": response.get("message") or "I can help with that.",
            "actions": response.get("actions") or []
        })
    except Exception as exc:
        print(f"COPILOT_ROUTE_ERROR: {exc}")
        return jsonify({
            "message": "I’m sorry, I’m having trouble responding right now. Please try again in a moment.",
            "actions": []
        }), 500

@main.route('/api/automations', methods=['GET'])
@login_required
def api_automations_list():
    from services.automation import get_workflows, get_logs
    workflows = get_workflows(user_id=current_user.id)
    logs = get_logs(user_id=current_user.id)
    return jsonify({"workflows": workflows, "logs": logs})

@main.route('/api/automations/run/<workflow_id>', methods=['POST'])
@login_required
def api_automations_run(workflow_id):
    from services.automation import trigger_workflow_async, get_workflows

    workflows = get_workflows(user_id=current_user.id)
    if not any(workflow.get('id') == workflow_id for workflow in workflows):
        return jsonify({"ok": False, "error": "Workflow not found"}), 404


    trigger_workflow_async(workflow_id, user_id=current_user.id)
    return jsonify({"ok": True, "workflow_id": workflow_id, "status": "started"})

@main.route('/api/automations/<workflow_id>', methods=['DELETE'])
@login_required
def api_automations_delete(workflow_id):
    from services.automation import delete_workflow
    delete_workflow(workflow_id, user_id=current_user.id)
    return jsonify({"ok": True})

@main.route('/api/automations/save', methods=['POST'])
@login_required
def api_automations_save():
    from services.automation import save_workflow
    data = request.get_json(silent=True) or {}

    ok_name, wf_name = validate_clean_text(data.get('name'), field_name='Workflow name', required=True, max_length=200)
    if not ok_name:
        return jsonify({"ok": False, "error": wf_name}), 400
    nodes = data.get("nodes", [])
    if not isinstance(nodes, list) or len(nodes) > 50:
        return jsonify({"ok": False, "error": "Invalid workflow nodes."}), 400
    for node in nodes:
        if not isinstance(node, dict):
            return jsonify({"ok": False, "error": "Invalid workflow node."}), 400
        for key in ("prompt", "text", "label"):
            if key in node and contains_script_payload(node.get(key)):
                return jsonify({"ok": False, "error": "Workflow node contains disallowed script content."}), 400

    # Attach campaign and brand context when provided
    from models import Brand, Campaign
    brand_id = data.get('brand_id') or None
    if brand_id:
        try:
            brand_id = int(brand_id)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Invalid brand ID."}), 400
    brand = None
    if brand_id:
        brand = Brand.query.filter_by(id=brand_id, user_id=current_user.id).first()
        if not brand:
            return jsonify({"ok": False, "error": "Selected brand was not found."}), 400
    campaign_id = data.get('campaign_id') or None
    if campaign_id:
        campaign = Campaign.query.filter_by(id=campaign_id, user_id=current_user.id).first()
        if not campaign:
            return jsonify({"ok": False, "error": "Selected campaign was not found."}), 400
        if brand_id and campaign.brand_id not in (None, brand_id):
            return jsonify({"ok": False, "error": "Campaign and brand do not match."}), 400

    workflow_data = {
        "id": data.get("id") or None,
        "name": data.get("name"),
        "trigger": data.get("trigger", "manual"),
        "nodes": data.get("nodes", []),
        "created_at": data.get("created_at"),
        "user_id": current_user.id,
        "brand_id": brand_id,
        "campaign_id": campaign_id,
        "brand": {
            "name": brand.name if brand else None,
            "primary_color": brand.primary_color if brand else None,
            "secondary_color": brand.secondary_color if brand else None,
            "accent_color": brand.accent_color if brand else None,
            "typography": brand.typography if brand else None,
        } if brand else None,
    }

    try:
        saved = save_workflow(workflow_data, user_id=current_user.id)
    except PermissionError:
        return jsonify({"ok": False, "error": "Workflow not found"}), 404
    return jsonify({"ok": True, "workflow": saved})

@main.route('/api/campaigns/plan', methods=['POST'])
@login_required
def api_campaign_plan():
    from flask import jsonify
    from models import Brand, Campaign, db
    from services.workflow_planner import workflow_planner

    data = request.get_json(silent=True) or {}
    ok_name, name = validate_clean_text(data.get('name') or data.get('title') or 'New Campaign', field_name='Campaign name', required=True, max_length=200)
    ok_goal, business_goal = validate_clean_text(data.get('goal') or data.get('business_goal'), field_name='Goal', required=True, max_length=2000)
    ok_aud, target_audience = validate_clean_text(data.get('target_audience'), field_name='Target audience', max_length=500)
    ok_ind, industry = validate_clean_text(data.get('industry'), field_name='Industry', max_length=120)
    ok_tone, tone = validate_clean_text(data.get('tone'), field_name='Tone', max_length=120)
    for valid, err in ((ok_name, name), (ok_goal, business_goal), (ok_aud, target_audience), (ok_ind, industry), (ok_tone, tone)):
        if not valid:
            return jsonify({"ok": False, "error": err}), 400


    brand_id = data.get('brand_id') or None
    if brand_id and not Brand.query.filter_by(id=brand_id, user_id=current_user.id).first():
        return jsonify({"ok": False, "error": "Selected brand was not found."}), 400

    campaign = Campaign(
        user_id=current_user.id,
        brand_id=brand_id,
        title=name,
        goal=business_goal,
        business_goal=business_goal,
        target_audience=target_audience or None,
        industry=industry or None,
        tone=tone or None,
    )
    db.session.add(campaign)
    db.session.commit()

    workflow_planner.create_plan(campaign)

    deliverables_requested = data.get('deliverables_requested') or []
    deliverables = []
    for index, deliverable in enumerate(deliverables_requested):
        if deliverable == 'image':
            deliverables.append({
                'id': f'{campaign.id}-image-{index}',
                'name': 'Promotional Image',
                'type': 'image',
                'prompt': f'Create a compelling image for {campaign.title or business_goal}.',
                'status': 'pending'
            })
        elif deliverable == 'video':
            deliverables.append({
                'id': f'{campaign.id}-video-{index}',
                'name': 'Promotional Video',
                'type': 'video',
                'prompt': f'Create a short promotional video for {campaign.title or business_goal}.',
                'status': 'pending'
            })
        else:
            deliverables.append({
                'id': f'{campaign.id}-content-{index}',
                'name': 'Social Copy',
                'type': 'content',
                'prompt': f'Create content for {campaign.title or business_goal}.',
                'status': 'pending'
            })

    strategy = {
        'theme': f'Position {campaign.title or business_goal} around a clear value proposition.',
        'key_messages': [
            f'{business_goal} with a strong narrative.',
            'Highlight audience benefits and social proof.',
            'Use a clear call to action.'
        ],
        'call_to_action': 'Learn more or get started today.',
        'suggested_hashtags': ['#marketing', '#growth', '#ai']
    }

    return jsonify({
        'ok': True,
        'campaign_id': campaign.id,
        'status': campaign.status,
        'strategy': strategy,
        'deliverables': deliverables
    })
