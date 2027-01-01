import os
import re
import sys
import asyncio
import json
import logging
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv

load_dotenv()

from flask import Flask, render_template, redirect, url_for, request, session, jsonify, Response, send_from_directory
from flask_migrate import Migrate
from flask_login import LoginManager
from flask_mail import Mail, Message
from flask_apscheduler import APScheduler
from authlib.integrations.flask_client import OAuth
from werkzeug.middleware.proxy_fix import ProxyFix
from urllib.parse import urlparse
from datetime import datetime, timezone
from sqlalchemy import text

from models import db, User, Generation, SavedPrompt, Referral, WebsiteVisit, TelegramUser, PushSubscription, BachsSubscription, BachsWebhookEvent, BachsProductCache, BachsCreditGrant
import marketing_engines  # Register isolated v2 marketing tables with SQLAlchemy metadata.
# Register monitoring-query indexes before Flask-Migrate reads model metadata.
import monitoring_indexes
from config import DevelopmentConfig, ProductionConfig, TestingConfig
from extensions import csrf, limiter
from utils.logging_redaction import install_log_redaction
from routes.main import main, is_admin_user
from routes.auth import auth
from routes.api import api
from routes.campaigns import campaigns_bp
from routes.telegram import telegram_bp
from routes.movie_studio import movie_studio_bp
from routes.edu_editor import edu_editor_bp
from routes.drama_studio import drama_studio_bp
from routes.faceless_youtube import faceless_youtube_bp
from routes.admin_intelligence import admin_intelligence
from routes.marketing_v2 import marketing_v2_bp
from services.credits import refund_video
from services.monitoring import generate_daily_intelligence_report, run_monitoring_cycle
from constants import (
    FACEBOOK_URL, TWITTER_URL, INSTAGRAM_URL, LINKEDIN_URL, TELEGRAM_URL
)

app = Flask(__name__)
app.url_map.strict_slashes = False


def get_missing_required_env_vars():
    """Return the set of required env vars for the current deployment."""
    required = {
        "SECRET_KEY": "Flask session signing and auth token security",
        "DATABASE_URL": "Database connection for the app",
        "GROQ_API_KEY": "AI assistant and content generation flows",
        "FAL_KEY": "Paid video generation provider",
        "PAYSTACK_SECRET_KEY": "Payments and Pro upgrades",
        "PAYSTACK_PUBLIC_KEY": "Frontend payment initialization",
        "CLOUDFLARE_ACCOUNT_ID": "Cloudflare Workers AI account",
        "CLOUDFLARE_API_TOKEN": "Cloudflare Workers AI image generation",
        "SUPABASE_URL": "Supabase Storage project URL",
        "SUPABASE_SERVICE_ROLE_KEY": "Server-side Supabase Storage uploads",
    }
    return [key for key, _ in required.items() if not os.environ.get(key)]


app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)
is_production = (
    os.environ.get("RENDER", "").lower() == "true"
    or os.environ.get("FLASK_ENV", "").lower() == "production"
    or os.environ.get("APP_ENV", "").lower() == "production"
    or bool(os.environ.get("RAILWAY_ENVIRONMENT"))
    or bool(os.environ.get("FLY_APP_NAME"))
    or bool(os.environ.get("DYNO"))
    or "gunicorn" in sys.modules
    or "gunicorn" in os.environ.get("SERVER_SOFTWARE", "").lower()
)
pytest_mode = (
    "pytest" in sys.modules
    or any("pytest" in arg.lower() for arg in sys.argv)
    or os.environ.get("PYTEST_CURRENT_TEST") is not None
)
is_flask_db_command = any(argument.lower() == "db" for argument in sys.argv[1:])
app.config.from_object(TestingConfig if pytest_mode else (ProductionConfig if is_production else DevelopmentConfig))
if is_production and not pytest_mode:
    app.config["DEBUG"] = False
    app.config["PROPAGATE_EXCEPTIONS"] = False
    app.config["TRAP_HTTP_EXCEPTIONS"] = False
    app.config["TRAP_BAD_REQUEST_ERRORS"] = False
if is_production and not app.config.get("SECRET_KEY"):
    raise RuntimeError("SECRET_KEY must be configured in production.")
if is_production and not app.config.get("SQLALCHEMY_DATABASE_URI"):
    raise RuntimeError("DATABASE_URL must be configured in production.")
limiter.init_app(app)
csrf.init_app(app)


def sanitize_text(value, *, max_length=500):
    if value is None:
        return ""
    text = str(value).replace("\x00", "").strip()
    text = re.sub(r"(?is)<script.*?>.*?</script>", "", text)
    text = re.sub(r"(?is)<.*?>", "", text)
    return text[:max_length]


def _allowed_cors_origin(origin: str):
    if not origin:
        return None
    normalized = origin.strip().rstrip("/")
    allowed = {o.rstrip("/") for o in (app.config.get("CORS_ALLOWED_ORIGINS") or []) if o}
    if not is_production or app.config.get("TESTING"):
        host_origin = request.host_url.rstrip("/")
        allowed.add(host_origin)
    return normalized if normalized in allowed else None


@app.before_request
def handle_cors_preflight():
    if request.method == "OPTIONS":
        origin = request.headers.get("Origin")
        allowed_origin = _allowed_cors_origin(origin)
        if origin and not allowed_origin:
            return jsonify({"error": "Origin not allowed"}), 403
        resp = app.make_default_options_response()
        if allowed_origin:
            resp.headers["Access-Control-Allow-Origin"] = allowed_origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRFToken, Authorization"
            resp.headers["Access-Control-Max-Age"] = "600"
            resp.headers["Vary"] = "Origin"
        return resp


@app.after_request
def add_security_headers(response):
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
        "img-src 'self' data: https: blob:; "
        "media-src 'self' https: blob: data:; "
        "font-src 'self' https://fonts.gstatic.com data: https://cdnjs.cloudflare.com; "
        "connect-src 'self' https:; "
        "frame-ancestors 'self'; "
        "base-uri 'self'; "
        "form-action 'self' https://checkout.paystack.com; "
        "object-src 'none'"
    )
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if is_production or request.is_secure:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    origin = request.headers.get("Origin")
    allowed_origin = _allowed_cors_origin(origin)
    if allowed_origin:
        response.headers["Access-Control-Allow-Origin"] = allowed_origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRFToken, Authorization"
        vary = response.headers.get("Vary", "")
        if "Origin" not in vary:
            response.headers["Vary"] = f"{vary}, Origin".strip(", ")
    elif origin:
        response.headers.pop("Access-Control-Allow-Origin", None)
        response.headers.pop("Access-Control-Allow-Credentials", None)

    # Admin HTML contains per-session CSRF tokens. Never let browsers or proxies
    # cache a token-bearing page and replay it after its session has changed.
    if request.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["Vary"] = "Cookie"
    return response


@app.before_request
def capture_signup_tracking():
    from services.tracking import resolve_signup_source, get_country_from_request

    ref_code = request.args.get('ref')
    if ref_code and 'ref_code' not in session:
        session['ref_code'] = ref_code

    existing_source = (session.get('signup_source') or '').strip().lower()
    if not existing_source or existing_source == 'direct':
        detected_source = resolve_signup_source(request, sess=None, default='')
        if detected_source and detected_source != 'direct':
            session['signup_source'] = detected_source

    if not session.get('signup_country') or session.get('signup_country') == 'Unknown':
        header_country = get_country_from_request(request, allow_network=False)
        if header_country and header_country != 'Unknown':
            session['signup_country'] = header_country


@app.after_request
def track_website_visit(response):
    if (
        request.method != 'GET'
        or response.status_code >= 400
        or response.mimetype != 'text/html'
        or request.endpoint == 'static'
        or request.path == '/admin'
        or request.path.startswith('/admin/')
    ):
        return response

    now = datetime.now(timezone.utc)
    last_visit = session.get('_website_visit_at')
    try:
        if last_visit is not None and now.timestamp() - float(last_visit) < 30 * 60:
            return response
    except (TypeError, ValueError):
        pass

    from services.tracking import resolve_visit_source, get_country_from_request

    source = resolve_visit_source(request)
    country = get_country_from_request(request, allow_network=not app.config.get("TESTING", False))
    if country and country != 'Unknown':
        session['signup_country'] = country

    try:
        db.session.add(
            WebsiteVisit(
                source=source,
                country=country if country != 'Unknown' else None,
                landing_page=request.path[:500],
                created_at=now,
            )
        )
        db.session.commit()
        session['_website_visit_at'] = now.timestamp()
    except Exception:
        db.session.rollback()
        app.logger.exception('Could not record website visit')
    return response


mail = Mail(app)
oauth = OAuth(app)
scheduler = APScheduler()
enable_scheduler = (
    not pytest_mode
    and not is_flask_db_command
    and os.environ.get("ENABLE_SCHEDULER", "true").lower() in ("1", "true", "yes")
)
if enable_scheduler:
    scheduler.init_app(app)
    def run_monitoring_cycle_job():
        with app.app_context():
            run_monitoring_cycle()

    def generate_daily_intelligence_report_job():
        with app.app_context():
            generate_daily_intelligence_report()

    scheduler.add_job(
        id="monitoring_cycle",
        func=run_monitoring_cycle_job,
        trigger="interval",
        seconds=60,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    def process_admin_telegram_outbox_job():
        with app.app_context():
            from services.admin_telegram_outbox import process_pending_notifications
            process_pending_notifications()

    scheduler.add_job(
        id="admin_telegram_outbox",
        func=process_admin_telegram_outbox_job,
        trigger="interval",
        seconds=5,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    def process_push_delivery_outbox_job():
        with app.app_context():
            from services.push_delivery import process_push_delivery_batch
            process_push_delivery_batch()

    scheduler.add_job(
        id="push_delivery_outbox",
        func=process_push_delivery_outbox_job,
        trigger="interval",
        seconds=10,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    def grant_bachs_annual_credits_job():
        with app.app_context():
            from routes.main import grant_due_bachs_annual_credits
            grant_due_bachs_annual_credits()

    scheduler.add_job(
        id="bachs_annual_monthly_credits",
        func=grant_bachs_annual_credits_job,
        trigger="interval",
        hours=1,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.add_job(
        id="monitoring_daily_report",
        func=generate_daily_intelligence_report_job,
        trigger="cron",
        hour=0,
        minute=5,
        timezone="UTC",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    def run_retention_cycle_job():
        with app.app_context():
            try:
                from services.retention import run_retention_interventions, measure_retention_interventions
                measured = measure_retention_interventions()
                outcome = run_retention_interventions()
                logger.info("Retention cycle: %s; measured=%s", outcome, measured)
            except Exception:
                db.session.rollback()
                logger.exception("Automated retention cycle failed")

    def purge_expired_notifications_job():
        with app.app_context():
            try:
                from services.notification_retention import purge_expired_notifications
                deleted = purge_expired_notifications()
                logger.info("Notification retention cleanup deleted %s expired rows", deleted)
            except Exception:
                db.session.rollback()
                logger.exception("Notification retention cleanup failed")

    scheduler.add_job(
        id="notification_retention_cleanup",
        func=purge_expired_notifications_job,
        trigger="cron",
        hour=2,
        minute=15,
        timezone="UTC",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.add_job(
        id="subscriber_retention_cycle",
        func=run_retention_cycle_job,
        trigger="interval",
        hours=24,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    scheduler.start()




db.init_app(app)

from services.push_notifications import register_push_notification_hooks
register_push_notification_hooks()

# Register transactional capture after Flask-SQLAlchemy has initialized its session factory.
from services.admin_telegram_outbox import register_financial_event_capture
register_financial_event_capture()


def ensure_legacy_schema_columns():
    """Repair missing columns added after older DB schemas were created.

    Some production databases were created from older migrations before newer
    timestamp columns were backfilled. This startup check keeps the ORM and the
    live schema in sync without crashing admin and homepage queries.
    """
    try:
        with app.app_context():
            inspector = db.inspect(db.engine)
            if not inspector.has_table('website_visits'):
                WebsiteVisit.__table__.create(bind=db.engine, checkfirst=True)
            if not inspector.has_table('telegram_users'):
                TelegramUser.__table__.create(bind=db.engine, checkfirst=True)
            from models import (
                Notification, NotificationPreference, PushDeliveryOutbox, RetentionIntervention, NewsletterCampaign, NewsletterDelivery, MovieProject, MovieCharacter,
                MovieScene, MovieShot, StoryboardFrame, MovieAudioTrack,
                MovieTimeline, MovieRenderJob,
                DramaSeries, DramaCharacter, DramaEpisode, DramaEpisodeCharacter,
                DramaShotCharacter, DramaMonthlyUsage, DramaProductionJob, DramaUsageLedger,
                SocialCampaign, SocialPost, SocialMediaAsset, SocialPublishingJob,
                SocialAnalytics, SocialAutomationSettings, AIContentHistory,
                EduProject, EduScene, EduSceneAsset, EduProjectVersion, EduProductionJob,
                EduMediaGenerationJob, EduAIUsageLog
            )
            BachsSubscription.__table__.create(bind=db.engine, checkfirst=True)
            BachsWebhookEvent.__table__.create(bind=db.engine, checkfirst=True)
            BachsProductCache.__table__.create(bind=db.engine, checkfirst=True)
            RetentionIntervention.__table__.create(bind=db.engine, checkfirst=True)
            if not inspector.has_table('notifications'):
                Notification.__table__.create(bind=db.engine, checkfirst=True)
            if not inspector.has_table('push_subscriptions'):
                PushSubscription.__table__.create(bind=db.engine, checkfirst=True)
            # Retained as backing storage for social campaign outcomes.
            if not inspector.has_table('newsletter_campaigns'):
                NewsletterCampaign.__table__.create(bind=db.engine, checkfirst=True)
            if not inspector.has_table('newsletter_deliveries'):
                NewsletterDelivery.__table__.create(bind=db.engine, checkfirst=True)
            for movie_table in (
                MovieProject, MovieCharacter, MovieScene, MovieShot,
                StoryboardFrame, MovieAudioTrack, MovieTimeline, MovieRenderJob,
                DramaSeries, DramaCharacter, DramaEpisode, DramaEpisodeCharacter,
                DramaShotCharacter, DramaMonthlyUsage, DramaProductionJob, DramaUsageLedger,
                SocialCampaign, SocialPost, SocialMediaAsset, SocialPublishingJob,
                SocialAnalytics, SocialAutomationSettings, AIContentHistory,
                EduProject, EduScene, EduSceneAsset, EduProjectVersion, EduProductionJob,
                EduMediaGenerationJob, EduAIUsageLog
            ):
                if not inspector.has_table(movie_table.__tablename__):
                    movie_table.__table__.create(bind=db.engine, checkfirst=True)
            from monitoring_models import ensure_monitoring_tables
            ensure_monitoring_tables(db.engine)
            if db.engine.dialect.name != 'postgresql':
                return

            repairs = {
                'users': [
                    ('signup_at', 'TIMESTAMPTZ', "UPDATE users SET signup_at = created_at WHERE signup_at IS NULL"),
                    ('telegram_link_code', 'VARCHAR(20)', None),
                    ('free_video_allowance', 'INTEGER', "UPDATE users SET free_video_allowance = 0 WHERE free_video_allowance IS NULL"),
                    ('monthly_free_images_left', 'INTEGER DEFAULT 2', "UPDATE users SET monthly_free_images_left = 2 WHERE monthly_free_images_left IS NULL"),
                    ('monthly_free_videos_left', 'INTEGER DEFAULT 1', "UPDATE users SET monthly_free_videos_left = 1 WHERE monthly_free_videos_left IS NULL"),
                    ('last_quota_reset_at', 'TIMESTAMPTZ', None),
                ],
                # Additive compatibility repairs only; no records or tables are removed.
                'bachs_subscriptions': [
                    ('environment', "VARCHAR(20) DEFAULT 'sandbox'", "UPDATE bachs_subscriptions SET environment = 'sandbox' WHERE environment IS NULL"),
                    ('next_credit_grant_at', 'TIMESTAMPTZ', None),
                ],
                'website_visits': [
                    ('country', 'VARCHAR(100)', None),
                ],
                'subscribers': [
                    ('updated_at', 'TIMESTAMPTZ', "UPDATE subscribers SET updated_at = created_at WHERE updated_at IS NULL")
                ],
                'newsletter_issues': [
                    ('research_sources_json', 'TEXT', None),
                    ('daily_batch_size', 'INTEGER DEFAULT 80', "UPDATE newsletter_issues SET daily_batch_size = 80 WHERE daily_batch_size IS NULL"),
                    ('approved_at', 'TIMESTAMPTZ', None),
                    ('last_batch_at', 'TIMESTAMPTZ', None),
                ],
                'newsletter_campaigns': [
                    ('social_results', 'TEXT', None),
                ],
                'telegram_users': [
                    ('mode', "VARCHAR(20) DEFAULT 'video'", "UPDATE telegram_users SET mode = 'video' WHERE mode IS NULL"),
                    ('style', "VARCHAR(50) DEFAULT 'cinematic'", "UPDATE telegram_users SET style = 'cinematic' WHERE style IS NULL"),
                    ('chat_id', 'VARCHAR(80)', None),
                    ('chat_title', 'VARCHAR(255)', None),
                    ('prompts_refined', 'INTEGER DEFAULT 0', "UPDATE telegram_users SET prompts_refined = 0 WHERE prompts_refined IS NULL"),
                    ('user_id', 'INTEGER', None),
                ],
            }

            preparer = db.engine.dialect.identifier_preparer
            for table_name, column_specs in repairs.items():
                if not re.fullmatch(r"[a-z_][a-z0-9_]*", table_name):
                    continue
                if not inspector.has_table(table_name):
                    continue
                quoted_table = preparer.quote_identifier(table_name)
                columns = {col['name'] for col in inspector.get_columns(table_name)}
                for column_name, sql_type, backfill_sql in column_specs:
                    if not re.fullmatch(r"[a-z_][a-z0-9_]*", column_name):
                        continue
                    if column_name in columns:
                        continue
                    quoted_column = preparer.quote_identifier(column_name)
                    with db.engine.begin() as conn:
                        conn.execute(db.text(f"ALTER TABLE {quoted_table} ADD COLUMN {quoted_column} {sql_type}"))
                        if backfill_sql:
                            conn.execute(db.text(backfill_sql))
                        if 'timestamptz' in sql_type.lower() or 'timestamp' in sql_type.lower():
                            conn.execute(db.text(f"ALTER TABLE {quoted_table} ALTER COLUMN {quoted_column} SET DEFAULT NOW()"))
    except Exception as exc:
        logging.getLogger('app').warning("Could not repair legacy DB schema columns: %s", exc)


if not is_flask_db_command:
    ensure_legacy_schema_columns()

from services.webhook_tasks import start_webhook_worker
migrate = Migrate(app, db)

if not is_flask_db_command:
    start_webhook_worker(app)
login_manager = LoginManager(app)
login_manager.login_view = "auth.login"


@login_manager.user_loader
def load_user(user_id):
    user = db.session.get(User, int(user_id))
    if user:
        from routes.main import is_admin_user
        if is_admin_user(user):
            # Ensure in-memory admin properties are set without forcing constant DB writes
            if user.plan != 'pro' or (user.credits or 0) < 900000:
                user.plan = 'pro'
                user.credits = 999999
    return user


google = oauth.register(
    name='google',
    client_id=app.config.get('GOOGLE_CLIENT_ID'),
    client_secret=app.config.get('GOOGLE_CLIENT_SECRET'),
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)


@scheduler.task('interval', id='fail_stuck_generations', minutes=5)
def fail_stuck_generations():
    """Rescue videos orphaned in 'processing'."""
    from datetime import datetime, timedelta, timezone
    with app.app_context():
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)
            # Query without row lock: we don't need with_for_update() here since:
            # 1. The status change to 'failed' is idempotent
            # 2. Multiple concurrent runs won't cause data corruption (both set status='failed')
            # 3. Using with_for_update() fails on read-only database replicas
            stuck = Generation.query.filter(
                Generation.status == 'processing',
                Generation.created_at < cutoff,
            ).all()
            if not stuck:
                return
            for gen in stuck:
                gen.status = 'failed'
                # A provider-accepted request is charged at submission time.
                # Only those requests can be refunded by this recovery job.
                if gen.fal_request_id and (gen.credit_cost or 0) > 0 and not gen.refund_applied:
                    user = db.session.get(User, gen.user_id)
                    if user:
                        refund_video(user, gen.credit_cost)
                        gen.refund_applied = True
            db.session.commit()
            print(f"⏱️ Failed {len(stuck)} stuck generation(s) past the 15-min timeout.")
        except Exception as e:
            db.session.rollback()
            print(f"Error in fail_stuck_generations: {e}")


@scheduler.task('cron', id='alert_failed_generation_rate', hour=23, minute=55)
def alert_failed_generation_rate():
    from datetime import datetime, timedelta, timezone
    with app.app_context():
        since = datetime.now(timezone.utc) - timedelta(days=1)
        total = Generation.query.filter(Generation.created_at >= since).count()
        failed = Generation.query.filter(Generation.created_at >= since, Generation.status == 'failed').count()
        if total >= 10 and failed / total >= 0.5:
            try:
                from services.alerts import notify_admin_alert
                notify_admin_alert("Generation failure rate spike", f"{failed} of {total} generations failed in the last 24 hours.")
            except Exception as exc:
                print(f"Failure-rate alert error: {exc}")


@scheduler.task('interval', id='process_publishing_queue', seconds=30)
def process_publishing_queue():
    """Poll the publishing retry queue and autonomous social distribution queue every 30 seconds."""
    with app.app_context():
        try:
            from services.connected_accounts.queue import process_queue
            process_queue()
        except Exception as e:
            print(f"Publishing queue processor error: {e}")

        try:
            from services.social_publisher import run_social_publishing_cycle
            run_social_publishing_cycle()
        except Exception as e:
            logger.warning(f"Social automation queue processor error: {e}")


@scheduler.task('interval', id='process_drama_production_queue', seconds=30, max_instances=1, coalesce=True)
def process_drama_production_queue_job():
    """Consume queued Drama Studio production jobs and recover abandoned claims."""
    with app.app_context():
        try:
            from services.drama_worker import process_drama_production_queue
            process_drama_production_queue(limit=1)
        except Exception:
            logger.exception("AI Drama Studio production queue worker failed")


@scheduler.task('cron', id='social_automation_daily_planner', hour=5, minute=0)
def social_automation_daily_planner_job():
    """Prepare daily social content at 6:00 AM WAT (05:00 UTC) for 7:00 AM WAT publishing."""
    with app.app_context():
        try:
            from models import SocialAutomationSettings, User
            from services.social_engine import generate_daily_social_schedule
            active_settings = SocialAutomationSettings.query.filter_by(enabled=True, emergency_paused=False).all()
            for setting in active_settings:
                generate_daily_social_schedule(setting.user_id)
            logger.info("Daily autonomous social planning completed for %s active accounts.", len(active_settings))
        except Exception as e:
            logger.error(f"Daily social automation planner error: {e}")


@scheduler.task('cron', id='generate_daily_content', hour=10)
def generate_daily_content():
    with app.app_context():
        try:
            from content_engine.pipeline import ContentPipeline
            pipeline = ContentPipeline()
            pipeline.run_automatic()
        except Exception as e:
            print(f"Daily Content Engine generation failed: {e}")


@scheduler.task('cron', id='daily_newsletter_batch', hour=8, minute=0)
def daily_newsletter_batch_job():
    """Send up to 80 daily recipients for the admin-approved newsletter issue (09:00 WAT)."""
    with app.app_context():
        try:
            from services.newsletter import run_daily_approved_newsletter_batch
            run_daily_approved_newsletter_batch()
        except Exception as e:
            logger.warning("Daily newsletter batch failed: %s", e)


@scheduler.task('cron', id='monthly_quota_reset', day=1, hour=0, minute=0)
def monthly_quota_reset_job():
    with app.app_context():
        from models import db, User
        from datetime import datetime, timezone
        try:
            spark_users = User.query.filter(User.plan.in_(['free', 'spark'])).all()
            for u in spark_users:
                u.monthly_images_used = 0
                u.free_video_allowance = 1
                u.monthly_free_images_left = 2
                u.monthly_free_videos_left = 1
                u.last_quota_reset_at = datetime.now(timezone.utc)
            db.session.commit()
            logger.info(f"Monthly quota reset for {len(spark_users)} Spark users")
        except Exception as e:
            logger.error(f"Monthly quota reset failed: {e}")
            db.session.rollback()


# Automatic promotional rotations are intentionally disabled. Promotional campaigns
# are launched only through the admin approval workflow.

# Setup logging
if not os.path.exists('logs'):
    os.makedirs('logs')

logging.basicConfig(level=logging.INFO)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("apscheduler.executors.default").setLevel(logging.WARNING)
logging.getLogger("werkzeug").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

file_handler = RotatingFileHandler(
    'logs/afrigen.log',
    maxBytes=10240000,
    backupCount=10
)
file_handler.setFormatter(logging.Formatter(
    '%(asctime)s %(levelname)s %(message)s'
))
file_handler.setLevel(logging.INFO)
logger.addHandler(file_handler)
install_log_redaction(app)

missing = get_missing_required_env_vars()
if missing:
    logger.warning("Missing required environment variables: %s", ", ".join(missing))
else:
    logger.info("All required environment variables are present.")
logger.info('Afrigen startup!')

from routes.push_notifications import push_notifications_bp
app.register_blueprint(push_notifications_bp)

app.register_blueprint(main)
app.register_blueprint(auth, url_prefix='/auth')
app.register_blueprint(api, url_prefix='/api/v1')
app.register_blueprint(campaigns_bp, url_prefix='/api/campaigns')
app.register_blueprint(telegram_bp)
app.register_blueprint(movie_studio_bp)
app.register_blueprint(edu_editor_bp)
app.register_blueprint(drama_studio_bp)
app.register_blueprint(faceless_youtube_bp)
app.register_blueprint(admin_intelligence)
app.register_blueprint(marketing_v2_bp, url_prefix='/api/v2/marketing')


@app.context_processor
def inject_socials():
    return dict(
        FACEBOOK_URL=FACEBOOK_URL,
        TWITTER_URL=TWITTER_URL,
        INSTAGRAM_URL=INSTAGRAM_URL,
        LINKEDIN_URL=LINKEDIN_URL,
        TELEGRAM_URL=TELEGRAM_URL,
        is_admin_user=is_admin_user,
    )


def _wants_json_error():
    return (
        request.path.startswith("/api/")
        or request.is_json
        or request.accept_mimetypes.best == "application/json"
    )


@app.errorhandler(400)
def bad_request_error(e):
    if _wants_json_error():
        return jsonify({"ok": False, "error": "Invalid request."}), 400
    return render_template("errors/404.html"), 400


@app.errorhandler(404)
def page_not_found(e):
    if _wants_json_error():
        return jsonify({"ok": False, "error": "Resource not found."}), 404
    return render_template("errors/404.html"), 404


@app.errorhandler(413)
def payload_too_large(e):
    if _wants_json_error():
        return jsonify({"ok": False, "error": "Uploaded file or payload exceeds the maximum allowed size."}), 413
    return render_template("errors/404.html"), 413


@app.errorhandler(429)
def rate_limit_exceeded(e):
    if _wants_json_error():
        return jsonify({"ok": False, "error": "Too many requests. Please slow down and try again."}), 429
    return render_template("errors/403.html"), 429


@app.errorhandler(500)
def server_error(e):
    # A failed DB request leaves the scoped session in a failed transaction.
    # Roll it back before rendering the error page to avoid PendingRollbackError.
    try:
        db.session.rollback()
    except Exception:
        app.logger.exception("Failed to rollback SQLAlchemy session after HTTP 500")
    try:
        from services.admin_telegram_notifications import notify_admin_event
        notify_admin_event("APPLICATION ERROR", "HTTP 500 response", {
            "Path": request.path[:300],
            "Method": request.method,
            "Error type": type(e).__name__,
        })
    except Exception as alert_exc:
        app.logger.warning("Could not queue HTTP 500 Telegram alert: %s", type(alert_exc).__name__)
    if _wants_json_error():
        return jsonify({"ok": False, "error": "An internal error occurred. Please try again later."}), 500
    return render_template("errors/500.html"), 500


@app.errorhandler(403)
def forbidden(e):
    if _wants_json_error():
        return jsonify({"ok": False, "error": "Access denied."}), 403
    return render_template("errors/403.html"), 403


@app.route("/healthz", methods=["GET"])
def healthz():
    try:
        required_tables = {
            "users",
            "generations",
            "monitoring_snapshots",
            "monitoring_incidents",
            "monitoring_incident_events",
            "monitoring_daily_reports",
            "admin_telegram_outbox",
        }
        available_tables = set(db.inspect(db.engine).get_table_names())
        if not required_tables.issubset(available_tables):
            app.logger.error("Readiness check found required application tables missing.")
            return jsonify(status="unhealthy", dependency="schema"), 503
        db.session.execute(text("SELECT 1"))
    except Exception as exc:
        db.session.rollback()
        app.logger.error("Readiness database check failed (%s)", type(exc).__name__)
        return jsonify(status="unhealthy", dependency="database"), 503
    return jsonify(status="ok"), 200


@app.route('/sw.js')
def service_worker():
    """Serve the PWA worker at the origin root so it can control the whole app."""
    response = send_from_directory(
        app.static_folder,
        'sw.js',
        mimetype='application/javascript',
    )
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.route('/favicon.ico')
def favicon():
    return redirect(url_for('static', filename='favicon.png'))





@app.route('/robots.txt')
def robots():
    return send_from_directory('static', 'robots.txt')


@app.route('/sitemap.xml')
def sitemap():

    base = "https://afrigen.com.ng"
    static_pages = [
        ("/", "1.00"),
        ("/blog", "0.80"),
        ("/login", "0.80"),
        ("/register", "0.80"),
        ("/founder", "0.70"),
        ("/upgrade", "0.60"),
        ("/contact", "0.60"),
        ("/docs", "0.60"),
        ("/privacy", "0.40"),
        ("/terms", "0.40"),
    ]

    urls = [f"    <url>\n        <loc>{base}{path}</loc>\n        <priority>{pri}</priority>\n    </url>"
            for path, pri in static_pages]

    # Select scalar slugs directly; avoid cached, detached ORM instances.
    try:
        from models import BlogPost, db

        published_slugs = (
            db.session.query(BlogPost.slug)
            .filter_by(status="published")
            .order_by(BlogPost.published_at.desc().nullslast(), BlogPost.created_at.desc())
            .all()
        )
        for (slug_row,) in published_slugs:
            urls.append(
                f"    <url>\\n        <loc>{base}/blog/{slug_row}</loc>\\n"
                f"        <priority>0.70</priority>\\n    </url>"
            )
    except Exception:
        # Keep static URLs available when the blog database is unavailable.
        app.logger.exception("Could not load published blog slugs for sitemap")

    xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "\n".join(urls)
            + "\n</urlset>"
    )
    return Response(xml, mimetype="application/xml")


@app.route('/ads.txt')
def ads_txt():
    return send_from_directory('static', 'ads.txt', mimetype='text/plain')


if __name__ == '__main__':
    app.run(debug=bool(app.config.get("DEBUG", False)))