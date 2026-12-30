from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
import secrets
import uuid
from datetime import datetime, date, timezone

import enum

class CampaignStatus(str, enum.Enum):
    DRAFT = "draft"
    PLANNING = "planning"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    ARCHIVED = "archived"

class TaskStatus(str, enum.Enum):
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    RETRYING = "retrying"
    CANCELLED = "cancelled"

class AssetType(str, enum.Enum):
    STRATEGY = "strategy"
    BLOG = "blog"
    NEWSLETTER = "newsletter"
    FACEBOOK = "facebook"
    LINKEDIN = "linkedin"
    X = "x"
    INSTAGRAM = "instagram"
    WHATSAPP = "whatsapp"
    IMAGE = "image"
    VIDEO = "video"
    VOICE = "voice"
    LANDING_PAGE = "landing_page"

def generate_referral_code():
    return secrets.token_urlsafe(16)

db = SQLAlchemy()

from monitoring_models import (
    MonitoringDailyReport,
    MonitoringIncident,
    MonitoringIncidentEvent,
    MonitoringSnapshot,
)

class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)

    plan = db.Column(db.String(20), default="free")

    # Daily credits
    credits = db.Column(db.Integer, default=10)
    daily_credits_used = db.Column(db.Integer, default=0)
    last_credit_reset = db.Column(db.Date, nullable=True)
    monthly_videos_used = db.Column(db.Integer, default=0)
    last_video_reset = db.Column(db.Date, nullable=True)

    monthly_images_used = db.Column(db.Integer, default=0)
    last_image_reset = db.Column(db.Date, nullable=True)
    free_video_allowance = db.Column(db.Integer, default=0, nullable=False)

    monthly_free_images_left = db.Column(db.Integer, default=2)
    monthly_free_videos_left = db.Column(db.Integer, default=1)
    last_quota_reset_at = db.Column(db.DateTime, nullable=True)

    is_banned = db.Column(db.Boolean, default=False)
    youtube_studio_access = db.Column(db.Boolean, default=False, nullable=False)

    # One-time code shown on the dashboard so a user can link their Telegram
    # account to this website account (sent to the bot as `/link <code>` or `/start <code>`).
    telegram_link_code = db.Column(db.String(20), nullable=True)

    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
    )
    signup_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    country = db.Column(db.String(100), nullable=True)
    signup_source = db.Column(db.String(100), nullable=True, default='direct')
    
    # Profile & Settings
    profile_picture = db.Column(db.String(500), nullable=True)
    email_notifications = db.Column(db.Boolean, default=True)
    marketing_emails = db.Column(db.Boolean, default=True)
    product_updates = db.Column(db.Boolean, default=True)
    default_ai_provider = db.Column(db.String(50), nullable=True, default='gemini')

    @property
    def free_images_remaining(self):
        """Daily free-image balance for free/Spark accounts (UTC day)."""
        today = datetime.now(timezone.utc).date()
        used = (self.monthly_images_used or 0) if self.last_image_reset == today else 0
        return max(0, 2 - used)

    def __repr__(self):
        return f"<User {self.username}>"


class FoundingUsersOffer(db.Model):
    """Singleton state for the YouTube Studio founding-user access offer."""
    __tablename__ = "founding_users_offer"

    id = db.Column(db.Integer, primary_key=True)
    active = db.Column(db.Boolean, nullable=False, default=False)
    remaining_slots = db.Column(db.Integer, nullable=False, default=100)
    activated_at = db.Column(db.DateTime(timezone=True), nullable=True)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class CreditLedger(db.Model):
    __tablename__ = "credit_ledger"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    delta = db.Column(db.Integer, nullable=False)
    reason = db.Column(db.Text, nullable=False)
    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
    )

    user = db.relationship("User", backref=db.backref("credit_ledger", cascade="all, delete-orphan"))


class WebsiteVisit(db.Model):
    __tablename__ = "website_visits"

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(120), nullable=False, index=True)
    country = db.Column(db.String(100), nullable=True, index=True)
    landing_page = db.Column(db.String(500), nullable=False)
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )


class PricingConfig(db.Model):
    __tablename__ = "pricing_config"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Float, nullable=False)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class AlertState(db.Model):
    __tablename__ = "alert_states"

    alert_type = db.Column(db.String(100), primary_key=True)
    active = db.Column(db.Boolean, nullable=False, default=False)
    last_alerted_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

class Brand(db.Model):
    __tablename__ = "brands"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    
    name = db.Column(db.String(255), nullable=False)
    logo_url = db.Column(db.String(500), nullable=True)
    cover_image_url = db.Column(db.String(500), nullable=True)
    
    primary_color = db.Column(db.String(50), nullable=True)
    secondary_color = db.Column(db.String(50), nullable=True)
    accent_color = db.Column(db.String(50), nullable=True)
    typography = db.Column(db.String(100), nullable=True)
    
    voice = db.Column(db.String(100), nullable=True)
    tone = db.Column(db.String(100), nullable=True)
    industry = db.Column(db.String(100), nullable=True)
    country = db.Column(db.String(100), nullable=True)
    target_audience = db.Column(db.String(255), nullable=True)
    languages = db.Column(db.String(255), nullable=True)
    
    website = db.Column(db.String(255), nullable=True)
    social_links = db.Column(db.Text, nullable=True) # JSON string
    
    mission = db.Column(db.Text, nullable=True)
    vision = db.Column(db.Text, nullable=True)
    
    keywords = db.Column(db.String(500), nullable=True)
    negative_keywords = db.Column(db.String(500), nullable=True)
    
    preferred_art_style = db.Column(db.String(100), nullable=True)
    preferred_video_style = db.Column(db.String(100), nullable=True)
    voice_preference = db.Column(db.String(100), nullable=True)
    default_ai_models = db.Column(db.Text, nullable=True) # JSON string
    
    custom_instructions = db.Column(db.Text, nullable=True)
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("brands", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<Brand {self.name}>"

class Project(db.Model):
    __tablename__ = "projects"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    
    name = db.Column(db.String(255), nullable=False, default="Untitled Project")
    description = db.Column(db.Text, nullable=True)
    cover_image_url = db.Column(db.String(500), nullable=True)
    tags = db.Column(db.String(500), nullable=True)  # Comma separated tags
    
    is_favorite = db.Column(db.Boolean, default=False)
    is_archived = db.Column(db.Boolean, default=False)
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("projects", cascade="all, delete-orphan"))

    @property
    def generation_count(self):
        return len(self.generations)

    def __repr__(self):
        return f"<Project {self.name}>"


class Generation(db.Model):
    __tablename__ = "generations"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False
    )
    
    project_id = db.Column(
        db.Integer,
        db.ForeignKey("projects.id"),
        nullable=True
    )

    original_prompt = db.Column(db.Text, nullable=False)
    refined_prompt = db.Column(db.Text, nullable=False)

    video_url = db.Column(db.String(500), nullable=True)
    audio_url = db.Column(db.String(500), nullable=True)
    image_url = db.Column(db.String(500), nullable=True)

    generation_type = db.Column(db.String(20), default="text")
    status = db.Column(db.String(20), default="pending")

    # Whether the user requested an AI voiceover (Pro). The voiceover is
    # generated in the fal webhook once the video actually succeeds, so we
    # remember the choice here at request time.
    wants_voiceover = db.Column(db.Boolean, default=False)


    ad_watched = db.Column(db.Boolean, default=False)

    # Credits charged for this generation. Premium (Kling) videos cost more than
    # the cheaper AnimateDiff path, so we record the price at request time and
    # deduct exactly that amount once the video succeeds.
    credit_cost = db.Column(db.Integer, nullable=False, default=5, server_default="5")
    fal_cost_usd = db.Column(db.Float, nullable=False, default=0.0, server_default="0")
    refund_applied = db.Column(db.Boolean, nullable=False, default=False, server_default="0")

    created_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
    )
    fal_request_id = db.Column(db.String(200), nullable=True)

    fal_request_id = db.Column(db.String(200), nullable=True)

    user = db.relationship("User", backref=db.backref("generations", cascade="all, delete-orphan"))
    project = db.relationship("Project", backref=db.backref("generations", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<Generation {self.id}>"


class Payment(db.Model):
    __tablename__ = "payments"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    # Paystack transaction reference. Unique so a given payment can only ever
    # grant credits once (prevents reference-replay credit refills).
    reference = db.Column(db.String(200), unique=True, nullable=False)
    amount = db.Column(db.Integer, nullable=True)
    plan = db.Column(db.String(20), default="monthly")

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("payments", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<Payment {self.reference}>"

class PaystackWebhookLog(db.Model):
    __tablename__ = "paystack_webhook_logs"

    id = db.Column(db.Integer, primary_key=True)
    raw_body = db.Column(db.Text, nullable=False)
    signature_verified = db.Column(db.Boolean, nullable=False, default=False)
    outcome = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))


class TelegramUser(db.Model):
    __tablename__ = "telegram_users"

    id = db.Column(db.Integer, primary_key=True)
    telegram_id = db.Column(db.String(50), unique=True, nullable=False)

    username = db.Column(db.String(80), nullable=True)
    first_name = db.Column(db.String(80), nullable=True)
    chat_id = db.Column(db.String(80), nullable=True)
    chat_title = db.Column(db.String(255), nullable=True)

    mode = db.Column(db.String(20), default="video")
    style = db.Column(db.String(50), default="cinematic")
    prompts_refined = db.Column(db.Integer, default=0)

    # Linked website account
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    user = db.relationship("User", backref=db.backref("telegram_accounts", cascade="all, delete-orphan"))

    joined_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f"<TelegramUser {self.username or self.telegram_id}>"


class SavedPrompt(db.Model):
    __tablename__ = "saved_prompts"

    id = db.Column(db.Integer, primary_key=True)

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False
    )

    original_prompt = db.Column(db.Text, nullable=False)
    refined_prompt = db.Column(db.Text, nullable=True)

    prompt_type = db.Column(db.String(20), default="video")
    style = db.Column(db.String(20), default="cinematic")

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("saved_prompts", cascade="all, delete-orphan"))


class Subscriber(db.Model):
    """Pre-launch waitlist / newsletter signup (from the /launch page)."""
    __tablename__ = "subscribers"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    newsletter = db.Column(db.Boolean, default=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self):
        return f"<Subscriber {self.email}>"


class NewsletterIssue(db.Model):
    """A newsletter written and approved by the admin, delivered in daily batches."""
    __tablename__ = "newsletter_issues"

    id = db.Column(db.Integer, primary_key=True)
    subject = db.Column(db.String(300), nullable=False, default="")
    body = db.Column(db.Text, nullable=False, default="")  # HTML body, editable
    research_sources_json = db.Column(db.Text, nullable=True)  # Legacy metadata
    status = db.Column(db.String(20), default="draft")      # draft | approved | sending | paused | sent | failed
    auto_generated = db.Column(db.Boolean, default=False)
    daily_batch_size = db.Column(db.Integer, default=80)
    recipients_count = db.Column(db.Integer, default=0)
    attempted_count = db.Column(db.Integer, nullable=True)
    failed_count = db.Column(db.Integer, nullable=True)
    delivery_failures = db.Column(db.Text, nullable=True)
    send_attempted_at = db.Column(db.DateTime, nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    last_batch_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    sent_at = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f"<NewsletterIssue {self.id} {self.status}>"


class NewsletterDelivery(db.Model):
    """Per-recipient delivery ledger so daily 80-recipient batches never duplicate."""
    __tablename__ = "newsletter_deliveries"
    __table_args__ = (
        db.UniqueConstraint("issue_id", "email", name="uq_newsletter_delivery_issue_email"),
    )

    id = db.Column(db.Integer, primary_key=True)
    issue_id = db.Column(db.Integer, db.ForeignKey("newsletter_issues.id", ondelete="CASCADE"), nullable=False, index=True)
    email = db.Column(db.String(120), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="sent")  # sent | failed
    error = db.Column(db.Text, nullable=True)
    batch_date = db.Column(db.String(10), nullable=True, index=True)  # YYYY-MM-DD
    sent_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    issue = db.relationship("NewsletterIssue", backref=db.backref("deliveries", cascade="all, delete-orphan"))

class UserContent(db.Model):
    """Unified user-owned content library for generated assets.

    This replaces the old admin-only blog draft path for customer-generated
    content. Every item belongs to a logged-in user and can be published through
    the existing publishing engine later.
    """
    __tablename__ = "user_contents"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    content_type = db.Column(db.String(50), nullable=False, default="text")
    title = db.Column(db.String(300), nullable=True)
    body = db.Column(db.Text, nullable=True)
    summary = db.Column(db.Text, nullable=True)
    file_url = db.Column(db.String(500), nullable=True)
    thumbnail_url = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(30), default="draft")
    source = db.Column(db.String(50), default="manual")
    provider_used = db.Column(db.String(100), nullable=True)
    content_metadata = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    published_at = db.Column(db.DateTime, nullable=True)
    published_to = db.Column(db.String(100), nullable=True)

    user = db.relationship("User", backref=db.backref("contents", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<UserContent {self.id} {self.content_type}>"


class ConnectedAccount(db.Model):
    __tablename__ = "connected_accounts"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    provider = db.Column(db.String(50), nullable=False)
    account_name = db.Column(db.String(100), nullable=True)
    account_identifier = db.Column(db.String(255), nullable=True)
    encrypted_access_token = db.Column(db.Text, nullable=True)
    encrypted_refresh_token = db.Column(db.Text, nullable=True)
    token_expiry = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default="connected")
    connected_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    last_sync = db.Column(db.DateTime, nullable=True)
    metadata_json = db.Column(db.Text, nullable=True)

    user = db.relationship('User', backref=db.backref('connected_accounts', lazy=True, cascade="all, delete-orphan"))


class ServiceCredential(db.Model):
    """Stores system credentials (e.g. AI API keys, SMTP passwords) centrally, 
    separating them from external publishing ConnectedAccounts."""
    __tablename__ = "service_credentials"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    service_type = db.Column(db.String(50), nullable=False) # e.g. 'ai', 'email'
    provider = db.Column(db.String(50), nullable=False) # e.g. 'openai', 'smtp', 'resend'
    
    account_name = db.Column(db.String(100), nullable=True) # Optional friendly name
    encrypted_key = db.Column(db.Text, nullable=False)
    metadata_json = db.Column(db.Text, nullable=True) # e.g. host, port, username for SMTP
    
    status = db.Column(db.String(20), default="active")
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('service_credentials', lazy=True, cascade="all, delete-orphan"))


class PublishingPreference(db.Model):
    __tablename__ = "publishing_preferences"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    provider = db.Column(db.String(50), nullable=False)
    content_type = db.Column(db.String(50), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    auto_publish = db.Column(db.Boolean, default=False)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('publishing_preferences', lazy=True, cascade="all, delete-orphan"))


class PublishingLog(db.Model):
    __tablename__ = "publishing_logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    content_id = db.Column(db.Integer, db.ForeignKey('user_contents.id'), nullable=False)
    provider = db.Column(db.String(50), nullable=False)
    status = db.Column(db.String(20), nullable=False)
    message = db.Column(db.Text, nullable=True)
    published_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    request_id = db.Column(db.String(100), nullable=True)
    response_id = db.Column(db.String(255), nullable=True)
    published_url = db.Column(db.Text, nullable=True)
    execution_time_ms = db.Column(db.Integer, nullable=True)
    error_details = db.Column(db.Text, nullable=True) # Stored as JSON string

    user = db.relationship('User', backref=db.backref('publishing_logs', lazy=True, cascade="all, delete-orphan"))
    content = db.relationship('UserContent', backref=db.backref('publishing_logs', lazy=True, cascade="all, delete-orphan"))

class PublishingRetryQueue(db.Model):
    __tablename__ = "publishing_retry_queue"
    
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    content_id = db.Column(db.Integer, db.ForeignKey('user_contents.id'), nullable=False)
    provider = db.Column(db.String(50), nullable=False)
    status = db.Column(db.String(20), default="pending") # pending, processing, failed, success
    retry_count = db.Column(db.Integer, default=0)
    next_attempt = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    
    user = db.relationship('User', backref=db.backref('publishing_retry_queue', lazy=True, cascade="all, delete-orphan"))
    content = db.relationship('UserContent', backref=db.backref('publishing_retry_queue', lazy=True, cascade="all, delete-orphan"))

class ProviderHealth(db.Model):
    __tablename__ = "provider_health"
    
    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(50), unique=True, nullable=False)
    status = db.Column(db.String(20), default="healthy") # healthy, degraded, down
    success_count = db.Column(db.Integer, default=0)
    failure_count = db.Column(db.Integer, default=0)
    avg_latency_ms = db.Column(db.Integer, default=0)
    last_error = db.Column(db.Text, nullable=True)
    last_error_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    @property
    def provider_name(self):
        return self.provider

class BlogPost(db.Model):
    """A blog article shown at /blog. Auto-generated posts land as status='draft'
    and stay completely invisible to the public until an admin approves them at
    /admin/blog (which sets status='published' + published_at). Mirrors the
    NewsletterIssue draft→approve lifecycle."""
    __tablename__ = "blog_posts"

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(200), unique=True, nullable=False)
    title = db.Column(db.String(300), nullable=False)
    description = db.Column(db.String(320), nullable=False, default="")
    body = db.Column(db.Text, nullable=False, default="")   # trusted HTML, rendered with | safe
    tag = db.Column(db.String(60), default="")
    read_time = db.Column(db.String(40), default="")

    status = db.Column(db.String(20), default="draft")       # draft | published
    auto_generated = db.Column(db.Boolean, default=False)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    published_at = db.Column(db.DateTime, nullable=True)

    @property
    def date(self):
        """Human display date used by the templates (matches the old dict field)."""
        d = self.published_at or self.created_at
        return d.strftime("%B %d, %Y") if d else ""

    def __repr__(self):
        return f"<BlogPost {self.slug} {self.status}>"


class EmailOptOut(db.Model):
    """Emails that have unsubscribed from the newsletter."""
    __tablename__ = "email_opt_outs"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), unique=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f"<EmailOptOut {self.email}>"


class Referral(db.Model):
    __tablename__ = "referrals"

    id = db.Column(db.Integer, primary_key=True)

    referrer_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=False
    )

    referred_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id"),
        nullable=True
    )

    referral_code = db.Column(
        db.String(20),
        unique=True,
        nullable=False
    )

    is_used = db.Column(db.Boolean, default=False)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f"<Referral {self.referral_code}>"


class DistributionRun(db.Model):
    """One distribution attempt for a blog post — triggered from the admin panel.
    Tracks overall status and per-platform results so the admin can see what
    succeeded, what failed, and retry individual platforms."""
    __tablename__ = "distribution_runs"

    id = db.Column(db.Integer, primary_key=True)
    blog_post_id = db.Column(
        db.Integer, db.ForeignKey("blog_posts.id"), nullable=False
    )
    blog_post = db.relationship("BlogPost", backref=db.backref("distribution_runs", cascade="all, delete-orphan"))

    status = db.Column(db.String(20), default="running")  # running | completed | failed
    started_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    finished_at = db.Column(db.DateTime, nullable=True)

    # Summary counts (denormalized for fast display)
    total_platforms = db.Column(db.Integer, default=0)
    success_count = db.Column(db.Integer, default=0)
    fail_count = db.Column(db.Integer, default=0)

    results = db.relationship(
        "DistributionResult", back_populates="run",
        cascade="all, delete-orphan", order_by="DistributionResult.platform"
    )

    def __repr__(self):
        return f"<DistributionRun {self.id} post={self.blog_post_id} {self.status}>"


class DistributionResult(db.Model):
    """Per-platform result within a distribution run."""
    __tablename__ = "distribution_results"

    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(
        db.Integer, db.ForeignKey("distribution_runs.id"), nullable=False
    )
    run = db.relationship("DistributionRun", back_populates="results")

    platform = db.Column(db.String(30), nullable=False)  # twitter, linkedin, etc.
    ok = db.Column(db.Boolean, default=False)
    error = db.Column(db.Text, nullable=True)
    post_url = db.Column(db.String(500), nullable=True)   # live link to the posted content
    extra = db.Column(db.Text, nullable=True)              # JSON blob for platform-specific data

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f"<DistributionResult {self.platform} ok={self.ok}>"


class FacebookPostHistory(db.Model):
    """Tracks what has been posted to Facebook to prevent duplicate content."""
    __tablename__ = "facebook_post_history"

    id = db.Column(db.Integer, primary_key=True)
    content_type = db.Column(db.String(50), nullable=False) # 'blog_update' or 'brand_awareness'
    blog_url = db.Column(db.String(500), nullable=True)
    post_text = db.Column(db.Text, nullable=False)
    facebook_post_id = db.Column(db.String(200), nullable=False)
    image_used = db.Column(db.String(500), nullable=True)
    timestamp = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f"<FacebookPostHistory {self.id} {self.content_type}>"





class ProviderLog(db.Model):
    __tablename__ = "provider_logs"

    id = db.Column(db.Integer, primary_key=True)
    task_type = db.Column(db.String(50), nullable=False)
    provider_used = db.Column(db.String(50), nullable=False)
    fallback_triggered = db.Column(db.Boolean, default=False)
    latency = db.Column(db.Float, default=0.0)
    estimated_tokens = db.Column(db.Integer, default=0)
    estimated_cost = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(20), default="success") # success, error
    error_message = db.Column(db.Text, nullable=True)
    timestamp = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f"<ProviderLog {self.task_type} via {self.provider_used}>"


class Campaign(db.Model):
    __tablename__ = "campaigns"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    brand_id = db.Column(db.Integer, db.ForeignKey("brands.id"), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id"), nullable=True)
    
    title = db.Column(db.String(255), nullable=True)
    goal = db.Column(db.Text, nullable=False)
    business_goal = db.Column(db.Text, nullable=True)
    target_audience = db.Column(db.String(255), nullable=True)
    tone = db.Column(db.String(100), nullable=True)
    industry = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(50), default="planning") # planning, generating, completed, failed
    progress = db.Column(db.Integer, default=0)
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("campaigns", cascade="all, delete-orphan"))
    brand = db.relationship("Brand", backref=db.backref("campaigns", cascade="all, delete-orphan"))
    project = db.relationship("Project", backref=db.backref("campaigns", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<Campaign {self.id} for Goal: {self.goal[:20]}>"

class CampaignTask(db.Model):
    __tablename__ = "campaign_tasks"

    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("campaigns.id"), nullable=False)
    
    name = db.Column(db.String(255), nullable=False)
    task_type = db.Column(db.String(50), nullable=False)
    provider = db.Column(db.String(50), nullable=True)
    status = db.Column(db.String(50), default="pending")
    priority = db.Column(db.Integer, default=0)
    progress = db.Column(db.Integer, default=0)
    
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    campaign = db.relationship("Campaign", backref=db.backref("campaign_tasks", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<CampaignTask {self.name} (Status: {self.status})>"


class Workflow(db.Model):
    __tablename__ = "workflows"

    id = db.Column(db.Integer, primary_key=True)
    legacy_id = db.Column(db.String(100), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    brand_id = db.Column(db.Integer, db.ForeignKey("brands.id"), nullable=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("campaigns.id"), nullable=True)
    name = db.Column(db.String(255), nullable=False, default="Untitled workflow")
    trigger = db.Column(db.String(50), nullable=False, default="manual")
    
    status = db.Column(db.String(50), default="pending") # pending, running, completed, failed
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("workflows", cascade="all, delete-orphan"))
    brand = db.relationship("Brand", backref=db.backref("workflows", cascade="all, delete-orphan"))
    campaign = db.relationship("Campaign", backref=db.backref("workflows", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<Workflow {self.legacy_id}>"


class WorkflowTask(db.Model):
    __tablename__ = "workflow_tasks"

    id = db.Column(db.Integer, primary_key=True)
    workflow_id = db.Column(db.Integer, db.ForeignKey("workflows.id"), nullable=False)
    
    task_type = db.Column(db.String(50), nullable=False) # e.g. campaign_strategy, blog_article, facebook_post
    status = db.Column(db.String(50), default="pending") # pending, in_progress, completed, failed
    node_index = db.Column(db.Integer, nullable=False, default=0)
    node_config = db.Column(db.Text, nullable=True) # JSON node input/configuration
    
    # Store dependencies as a JSON list of internal task string IDs (e.g., ["strategy", "blog"])
    # We will map these string IDs to the actual DB rows upon insertion.
    dependencies = db.Column(db.Text, nullable=True) # JSON array of internal IDs
    internal_id = db.Column(db.String(50), nullable=True) # E.g., "task_1", used for resolving dependencies
    
    result_data = db.Column(db.Text, nullable=True) # JSON payload containing the output
    error_msg = db.Column(db.Text, nullable=True)
    retry_count = db.Column(db.Integer, default=0)
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    workflow = db.relationship("Workflow", backref=db.backref("tasks", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<WorkflowTask {self.task_type} (Status: {self.status})>"


class WorkflowRun(db.Model):
    __tablename__ = "workflow_runs"

    id = db.Column(db.Integer, primary_key=True)
    legacy_id = db.Column(db.String(100), unique=True, nullable=False)
    workflow_id = db.Column(db.Integer, db.ForeignKey("workflows.id"), nullable=False)
    workflow_name = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(50), nullable=False, default="running")
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    credits_used = db.Column(db.Integer, nullable=False, default=0)
    nodes_executed = db.Column(db.Text, nullable=True)
    error = db.Column(db.Text, nullable=True)

    workflow = db.relationship("Workflow", backref=db.backref("runs", cascade="all, delete-orphan"))


class WorkflowAsset(db.Model):
    __tablename__ = "workflow_assets"

    id = db.Column(db.Integer, primary_key=True)
    legacy_id = db.Column(db.String(100), unique=True, nullable=False)
    workflow_id = db.Column(db.Integer, db.ForeignKey("workflows.id"), nullable=False)
    run_id = db.Column(db.Integer, db.ForeignKey("workflow_runs.id"), nullable=False)
    node_id = db.Column(db.String(100), nullable=True)
    asset_type = db.Column(db.String(50), nullable=False)
    title = db.Column(db.String(255), nullable=True)
    content = db.Column(db.Text, nullable=False, default="")
    file_url = db.Column(db.String(500), nullable=True)
    thumbnail_url = db.Column(db.String(500), nullable=True)
    provider_used = db.Column(db.String(100), nullable=True)
    generation_time = db.Column(db.Float, nullable=True)
    meta_data = db.Column("metadata", db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    workflow = db.relationship("Workflow", backref=db.backref("workflow_assets", cascade="all, delete-orphan"))
    run = db.relationship("WorkflowRun", backref=db.backref("assets", cascade="all, delete-orphan"))


class CampaignAsset(db.Model):
    __tablename__ = "campaign_assets"

    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("campaigns.id"), nullable=False)
    task_id = db.Column(db.Integer, nullable=True) # Removed FK to allow workflow_tasks OR campaign_tasks IDs
    
    asset_type = db.Column(db.String(50), nullable=False) # image, video, blog_text, social_post
    title = db.Column(db.String(255), nullable=True)
    content = db.Column(db.Text, nullable=False) # URL to media or raw text content
    file_url = db.Column(db.String(500), nullable=True)
    thumbnail_url = db.Column(db.String(500), nullable=True)
    meta_data = db.Column("metadata", db.Text, nullable=True)
    provider_used = db.Column(db.String(100), nullable=True)
    generation_time = db.Column(db.Float, nullable=True)
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    campaign = db.relationship("Campaign", backref=db.backref("assets", cascade="all, delete-orphan"))
    task = db.relationship("CampaignTask", primaryjoin="CampaignAsset.task_id == CampaignTask.id", foreign_keys=[task_id], backref=db.backref("generated_asset", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<CampaignAsset {self.asset_type}>"


class CampaignAnalytics(db.Model):
    __tablename__ = "campaign_analytics"

    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("campaigns.id"), nullable=False, unique=True)
    
    metrics = db.Column(db.Text, nullable=True) # JSON storing likes, shares, clicks, etc.
    
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    campaign = db.relationship("Campaign", backref=db.backref("analytics", uselist=False, cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<CampaignAnalytics for Campaign {self.campaign_id}>"


class NewsletterCampaign(db.Model):
    __tablename__ = 'newsletter_campaigns'
    id = db.Column(db.Integer, primary_key=True)
    subject = db.Column(db.String(300), nullable=False)
    html_body = db.Column(db.Text, nullable=False)
    social_results = db.Column(db.Text, nullable=True)  # JSON per-platform delivery outcomes
    status = db.Column(db.String(20), default='draft')  # draft | sending | paused | complete
    batch_size = db.Column(db.Integer, default=80)
    batch_offset = db.Column(db.Integer, default=0)
    total_audience = db.Column(db.Integer, default=0)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f'<NewsletterCampaign {self.id} {self.status}>'


class PushSubscription(db.Model):
    """One browser/device Web Push subscription owned by one Afrigen user."""
    __tablename__ = "push_subscriptions"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint = db.Column(db.Text, nullable=False, unique=True)
    p256dh = db.Column(db.String(255), nullable=False)
    auth = db.Column(db.String(255), nullable=False)
    expiration_time = db.Column(db.BigInteger, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("push_subscriptions", cascade="all, delete-orphan"))

    def __repr__(self):
        return f"<PushSubscription {self.id} user={self.user_id}>"



class NotificationPreference(db.Model):
    """Per-user delivery preferences; critical security alerts are never muted."""
    __tablename__ = "notification_preferences"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    account_security = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    ai_generation = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    youtube_studio = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    newsletter_studio = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    social_media = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    billing_credits = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    afrigen_announcements = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    user = db.relationship("User", backref=db.backref("notification_preferences", uselist=False, cascade="all, delete-orphan"))


class PushDeliveryOutbox(db.Model):
    """Durable, idempotent queue entry for a newly-created in-app notification."""
    __tablename__ = "push_delivery_outbox"
    id = db.Column(db.Integer, primary_key=True)
    notification_id = db.Column(db.Integer, db.ForeignKey("notifications.id", ondelete="CASCADE"), nullable=False, unique=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="queued", server_default="queued")
    attempts = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    max_attempts = db.Column(db.Integer, nullable=False, default=8, server_default="8")
    available_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), index=True)
    locked_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    notification = db.relationship("Notification", backref=db.backref("push_delivery", uselist=False, cascade="all, delete-orphan"))
    user = db.relationship("User")


class PushDeliveryAttempt(db.Model):
    """Auditable provider attempt; never stores VAPID secrets or raw payloads."""
    __tablename__ = "push_delivery_attempts"
    id = db.Column(db.Integer, primary_key=True)
    outbox_id = db.Column(db.Integer, db.ForeignKey("push_delivery_outbox.id", ondelete="CASCADE"), nullable=False, index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey("push_subscriptions.id", ondelete="SET NULL"), nullable=True, index=True)
    outcome = db.Column(db.String(20), nullable=False)
    http_status = db.Column(db.Integer, nullable=True)
    error_code = db.Column(db.String(80), nullable=True)
    attempted_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    outbox = db.relationship("PushDeliveryOutbox", backref=db.backref("delivery_attempts", cascade="all, delete-orphan"))
    subscription = db.relationship("PushSubscription")

class Notification(db.Model):
    __tablename__ = 'notifications'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    message = db.Column(db.Text, nullable=False)
    link = db.Column(db.String(500), nullable=True)
    type = db.Column(db.String(50), default='info')  # info, success, warning, promo
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('notifications', cascade='all, delete-orphan'))

    def __repr__(self):
        return f'<Notification {self.id} {self.type}>'


# =====================================================================
# AFRIGEN 2.0 — MOVIE STUDIO (AI FILMMAKING PRODUCTION ENVIRONMENT)
# Gated strictly to Director Tier (Tier 3)
# =====================================================================


# ==============================================================================
# AI DRAMA STUDIO — SERIES, EPISODE, CHARACTER CONTINUITY & USAGE
# ==============================================================================

class DramaSeries(db.Model):
    __tablename__ = "drama_series"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    title = db.Column(db.String(255), nullable=False)
    logline = db.Column(db.Text, nullable=True)
    synopsis = db.Column(db.Text, nullable=True)
    genre = db.Column(db.String(100), nullable=False, default="Drama")
    visual_style = db.Column(db.String(100), nullable=False, default="cinematic")
    dialogue_language = db.Column(db.String(40), nullable=False, default="nigerian_pidgin")
    aspect_ratio = db.Column(db.String(20), nullable=False, default="9:16")
    episode_duration_seconds = db.Column(db.Integer, nullable=False, default=60)
    status = db.Column(db.String(30), nullable=False, default="active", index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship("User", backref=db.backref("drama_series", cascade="all, delete-orphan"))
    episodes = db.relationship("DramaEpisode", back_populates="series", cascade="all, delete-orphan", order_by="DramaEpisode.episode_number")
    characters = db.relationship("DramaCharacter", back_populates="series", cascade="all, delete-orphan", order_by="DramaCharacter.name")


class DramaCharacter(db.Model):
    """Canonical series-level character profile; reused across every episode."""
    __tablename__ = "drama_characters"
    __table_args__ = (db.UniqueConstraint("series_id", "name", name="uq_drama_character_series_name"),)

    id = db.Column(db.Integer, primary_key=True)
    series_id = db.Column(db.Integer, db.ForeignKey("drama_series.id"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    role = db.Column(db.String(100), nullable=False, default="Supporting")
    description = db.Column(db.Text, nullable=True)
    personality = db.Column(db.Text, nullable=True)
    physical_appearance = db.Column(db.Text, nullable=True)
    signature_clothing = db.Column(db.Text, nullable=True)
    voice_id = db.Column(db.String(120), nullable=True)
    reference_image_url = db.Column(db.String(1000), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    series = db.relationship("DramaSeries", back_populates="characters")


class DramaEpisode(db.Model):
    __tablename__ = "drama_episodes"
    __table_args__ = (db.UniqueConstraint("series_id", "episode_number", name="uq_drama_episode_number"),)

    id = db.Column(db.Integer, primary_key=True)
    series_id = db.Column(db.Integer, db.ForeignKey("drama_series.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    movie_project_id = db.Column(db.Integer, db.ForeignKey("movie_projects.id"), nullable=True, unique=True)
    episode_number = db.Column(db.Integer, nullable=False)
    title = db.Column(db.String(255), nullable=False)
    logline = db.Column(db.Text, nullable=True)
    synopsis = db.Column(db.Text, nullable=True)
    target_duration_seconds = db.Column(db.Integer, nullable=False, default=60)
    status = db.Column(db.String(30), nullable=False, default="draft", index=True)
    quota_period_start = db.Column(db.Date, nullable=True, index=True)
    quota_status = db.Column(db.String(20), nullable=False, default="reserved")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    series = db.relationship("DramaSeries", back_populates="episodes")
    user = db.relationship("User", backref=db.backref("drama_episodes", cascade="all, delete-orphan"))
    movie_project = db.relationship("MovieProject")
    character_links = db.relationship("DramaEpisodeCharacter", back_populates="episode", cascade="all, delete-orphan")


class DramaEpisodeCharacter(db.Model):
    """Episode cast membership plus the episode-local MovieCharacter engine record."""
    __tablename__ = "drama_episode_characters"
    __table_args__ = (db.UniqueConstraint("episode_id", "character_id", name="uq_drama_episode_character"),)

    id = db.Column(db.Integer, primary_key=True)
    episode_id = db.Column(db.Integer, db.ForeignKey("drama_episodes.id"), nullable=False, index=True)
    character_id = db.Column(db.Integer, db.ForeignKey("drama_characters.id"), nullable=False, index=True)
    movie_character_id = db.Column(db.Integer, db.ForeignKey("movie_characters.id"), nullable=True, unique=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    episode = db.relationship("DramaEpisode", back_populates="character_links")
    character = db.relationship("DramaCharacter")
    movie_character = db.relationship("MovieCharacter")


class DramaShotCharacter(db.Model):
    """Explicit cast-to-shot assignment; never infer cast from prompt text."""
    __tablename__ = "drama_shot_characters"
    __table_args__ = (db.UniqueConstraint("movie_shot_id", "episode_character_id", name="uq_drama_shot_character"),)

    id = db.Column(db.Integer, primary_key=True)
    movie_shot_id = db.Column(db.Integer, db.ForeignKey("movie_shots.id"), nullable=False, index=True)
    episode_character_id = db.Column(db.Integer, db.ForeignKey("drama_episode_characters.id"), nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    movie_shot = db.relationship("MovieShot")
    episode_character = db.relationship("DramaEpisodeCharacter")


class DramaMonthlyUsage(db.Model):
    """Atomic monthly episode allowance accounting for Director subscribers."""
    __tablename__ = "drama_monthly_usage"
    __table_args__ = (db.UniqueConstraint("user_id", "period_start", name="uq_drama_usage_user_period"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    period_start = db.Column(db.Date, nullable=False)
    episodes_reserved = db.Column(db.Integer, nullable=False, default=0)
    episodes_completed = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship("User")


class DramaProductionJob(db.Model):
    """Durable, retryable orchestration record for one episode production run."""
    __tablename__ = "drama_production_jobs"

    id = db.Column(db.Integer, primary_key=True)
    episode_id = db.Column(db.Integer, db.ForeignKey("drama_episodes.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    idempotency_key = db.Column(db.String(160), nullable=False, unique=True)
    status = db.Column(db.String(24), nullable=False, default="queued", index=True)
    current_step = db.Column(db.String(50), nullable=False, default="screenplay")
    progress = db.Column(db.Integer, nullable=False, default=0)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    error_message = db.Column(db.Text, nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    episode = db.relationship("DramaEpisode", backref=db.backref("production_jobs", cascade="all, delete-orphan"))
    user = db.relationship("User")


class DramaUsageLedger(db.Model):
    """Idempotent record of episode reservations, releases and generation spend."""
    __tablename__ = "drama_usage_ledger"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    episode_id = db.Column(db.Integer, db.ForeignKey("drama_episodes.id"), nullable=True, index=True)
    usage_type = db.Column(db.String(40), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="recorded")
    credits_charged = db.Column(db.Integer, nullable=False, default=0)
    provider_cost_usd = db.Column(db.Float, nullable=False, default=0.0)
    idempotency_key = db.Column(db.String(180), nullable=False, unique=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    user = db.relationship("User")
    episode = db.relationship("DramaEpisode")


class MovieProject(db.Model):
    __tablename__ = 'movie_projects'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    title = db.Column(db.String(255), nullable=False, default="Untitled Movie")
    logline = db.Column(db.Text, nullable=True)
    synopsis = db.Column(db.Text, nullable=True)
    genre = db.Column(db.String(100), default="Afrofuturism")
    cinematic_tone = db.Column(db.String(100), default="Moody & Cinematic")
    aspect_ratio = db.Column(db.String(20), default="16:9")
    target_duration = db.Column(db.Integer, default=60) # In seconds
    visual_style = db.Column(db.String(100), default="cinematic")
    status = db.Column(db.String(50), default="draft") # draft, storyboarding, generating, ready_to_render, rendering, completed
    final_video_url = db.Column(db.String(500), nullable=True)
    cover_image_url = db.Column(db.String(500), nullable=True)
    settings_json = db.Column(db.Text, nullable=True) # JSON configurations

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('movie_projects', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<MovieProject {self.title}>"


class MovieCharacter(db.Model):
    __tablename__ = 'movie_characters'

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('movie_projects.id'), nullable=False, index=True)

    name = db.Column(db.String(120), nullable=False)
    role = db.Column(db.String(100), default="Protagonist") # Protagonist, Antagonist, Supporting, Narrator
    description = db.Column(db.Text, nullable=True)
    personality = db.Column(db.Text, nullable=True)
    physical_appearance = db.Column(db.Text, nullable=True)
    clothing = db.Column(db.Text, nullable=True)
    voice_attributes = db.Column(db.String(120), nullable=True)
    reference_image_url = db.Column(db.String(500), nullable=True)
    notes = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    project = db.relationship('MovieProject', backref=db.backref('characters', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<MovieCharacter {self.name}>"


class MovieScene(db.Model):
    __tablename__ = 'movie_scenes'

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('movie_projects.id'), nullable=False, index=True)

    scene_number = db.Column(db.Integer, default=1)
    title = db.Column(db.String(255), default="Scene")
    slugline = db.Column(db.String(255), default="INT. ROOM - DAY")
    location = db.Column(db.String(150), nullable=True)
    time_of_day = db.Column(db.String(50), default="DAY")
    description = db.Column(db.Text, nullable=True)
    screenplay_text = db.Column(db.Text, nullable=True)
    order = db.Column(db.Integer, default=0)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    project = db.relationship('MovieProject', backref=db.backref('scenes', cascade='all, delete-orphan', order_by='MovieScene.order'))

    def __repr__(self):
        return f"<MovieScene {self.scene_number}: {self.title}>"


class MovieShot(db.Model):
    __tablename__ = 'movie_shots'

    id = db.Column(db.Integer, primary_key=True)
    scene_id = db.Column(db.Integer, db.ForeignKey('movie_scenes.id'), nullable=False, index=True)
    project_id = db.Column(db.Integer, db.ForeignKey('movie_projects.id'), nullable=False, index=True)

    shot_number = db.Column(db.Integer, default=1)
    visual_prompt = db.Column(db.Text, nullable=False)
    refined_prompt = db.Column(db.Text, nullable=True)
    camera_angle = db.Column(db.String(100), default="Wide Shot")
    camera_movement = db.Column(db.String(100), default="Slow Push-In")
    lighting = db.Column(db.String(100), default="Volumetric Golden")
    duration = db.Column(db.String(10), default="5")
    reference_image_url = db.Column(db.String(500), nullable=True)
    video_url = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(50), default="draft") # draft, generating, completed, failed
    fal_request_id = db.Column(db.String(100), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    order = db.Column(db.Integer, default=0)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    scene = db.relationship('MovieScene', backref=db.backref('shots', cascade='all, delete-orphan', order_by='MovieShot.order'))
    project = db.relationship('MovieProject', backref=db.backref('all_shots', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<MovieShot {self.shot_number} in Scene {self.scene_id}>"


class StoryboardFrame(db.Model):
    __tablename__ = 'storyboard_frames'

    id = db.Column(db.Integer, primary_key=True)
    shot_id = db.Column(db.Integer, db.ForeignKey('movie_shots.id'), nullable=True, index=True)
    scene_id = db.Column(db.Integer, db.ForeignKey('movie_scenes.id'), nullable=False, index=True)
    project_id = db.Column(db.Integer, db.ForeignKey('movie_projects.id'), nullable=False, index=True)

    image_url = db.Column(db.String(500), nullable=False)
    visual_description = db.Column(db.Text, nullable=True)
    caption = db.Column(db.Text, nullable=True)
    is_approved = db.Column(db.Boolean, default=False)
    order = db.Column(db.Integer, default=0)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    project = db.relationship('MovieProject', backref=db.backref('storyboards', cascade='all, delete-orphan', order_by='StoryboardFrame.order'))

    def __repr__(self):
        return f"<StoryboardFrame {self.id}>"


class MovieAudioTrack(db.Model):
    __tablename__ = 'movie_audio_tracks'

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('movie_projects.id'), nullable=False, index=True)

    track_type = db.Column(db.String(50), default="narration") # dialogue, narration, music, sfx
    title = db.Column(db.String(200), default="Audio Track")
    audio_url = db.Column(db.String(500), nullable=False)
    script_text = db.Column(db.Text, nullable=True)
    voice_id = db.Column(db.String(100), default="en-NG-AbeoNeural")
    start_time = db.Column(db.Float, default=0.0)
    duration = db.Column(db.Float, default=0.0)
    volume = db.Column(db.Float, default=1.0)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    project = db.relationship('MovieProject', backref=db.backref('audio_tracks', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<MovieAudioTrack {self.title}>"


class MovieTimeline(db.Model):
    __tablename__ = 'movie_timelines'

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('movie_projects.id'), nullable=False, unique=True)

    timeline_data = db.Column(db.Text, nullable=True) # JSON representation of tracks, clips, transitions
    duration = db.Column(db.Float, default=0.0)
    fps = db.Column(db.Integer, default=24)
    resolution = db.Column(db.String(20), default="1080p")
    aspect_ratio = db.Column(db.String(20), default="16:9")

    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    project = db.relationship('MovieProject', backref=db.backref('timeline', uselist=False, cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<MovieTimeline for Project {self.project_id}>"


class MovieRenderJob(db.Model):
    __tablename__ = 'movie_render_jobs'

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('movie_projects.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    status = db.Column(db.String(50), default="pending", index=True) # pending, processing, completed, failed
    progress = db.Column(db.Integer, default=0) # 0 to 100
    output_video_url = db.Column(db.String(500), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    settings_json = db.Column(db.Text, nullable=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    started_at = db.Column(db.DateTime, nullable=True)
    next_retry_at = db.Column(db.DateTime, nullable=True, index=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    completed_at = db.Column(db.DateTime, nullable=True)

    project = db.relationship('MovieProject', backref=db.backref('render_jobs', cascade='all, delete-orphan'))
    user = db.relationship('User', backref=db.backref('movie_render_jobs', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<MovieRenderJob {self.id} {self.status}>"


# ==============================================================================
# AFRIGEN SOCIAL MARKETING & AUTONOMOUS AUTOMATION ENGINE MODELS
# ==============================================================================

class SocialCampaign(db.Model):
    """Marketing campaign with target pillars, audience, and multi-platform schedule."""
    __tablename__ = 'social_campaigns'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    objective = db.Column(db.String(100), default="awareness")  # awareness, growth, engagement, traffic, conversions
    target_audience = db.Column(db.String(255), default="African creators, entrepreneurs and digital marketers")
    start_date = db.Column(db.DateTime, nullable=True)
    end_date = db.Column(db.DateTime, nullable=True)
    platforms_json = db.Column(db.Text, default='["facebook", "linkedin"]')
    content_strategy = db.Column(db.Text, nullable=True)
    creative_requirements = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(30), default="active", index=True)  # draft, active, paused, completed
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('social_campaigns', cascade='all, delete-orphan'))
    posts = db.relationship('SocialPost', back_populates='campaign', cascade='all, delete-orphan')

    def __repr__(self):
        return f"<SocialCampaign {self.id} '{self.name}'>"


class SocialPost(db.Model):
    """Autonomous marketing post planned, generated, validated, and scheduled for publishing."""
    __tablename__ = 'social_posts'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey('social_campaigns.id'), nullable=True, index=True)

    platform = db.Column(db.String(50), nullable=False, index=True)  # 'facebook', 'linkedin'
    title = db.Column(db.String(255), nullable=True)
    content_pillar = db.Column(db.String(50), default="education", index=True)
    marketing_objective = db.Column(db.String(50), default="awareness")
    target_audience = db.Column(db.String(255), nullable=True)
    content_format = db.Column(db.String(50), default="text")  # 'text', 'image', 'flyer', 'video'

    caption = db.Column(db.Text, nullable=False)
    hashtags = db.Column(db.String(500), nullable=True)
    call_to_action = db.Column(db.String(255), nullable=True)
    creative_instructions = db.Column(db.Text, nullable=True)

    # Generated creative / media reference
    media_url = db.Column(db.Text, nullable=True)
    media_type = db.Column(db.String(50), nullable=True)  # 'image', 'flyer', 'video'

    # Publishing lifecycle state:
    # draft -> planned -> generating -> creative_processing -> ready -> scheduled -> publishing -> published | failed | cancelled | retry_pending
    status = db.Column(db.String(30), default="planned", index=True)
    scheduled_at = db.Column(db.DateTime, nullable=True, index=True)
    published_at = db.Column(db.DateTime, nullable=True)

    remote_post_id = db.Column(db.String(255), nullable=True)
    published_url = db.Column(db.String(500), nullable=True)

    attempt_count = db.Column(db.Integer, default=0)
    last_attempt_at = db.Column(db.DateTime, nullable=True)
    error_details = db.Column(db.Text, nullable=True)

    quality_score = db.Column(db.Integer, default=100)
    quality_checks_json = db.Column(db.Text, nullable=True)
    idempotency_key = db.Column(db.String(120), unique=True, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('social_posts', cascade='all, delete-orphan'))
    campaign = db.relationship('SocialCampaign', back_populates='posts')
    jobs = db.relationship('SocialPublishingJob', back_populates='post', cascade='all, delete-orphan')
    analytics = db.relationship('SocialAnalytics', back_populates='post', uselist=False, cascade='all, delete-orphan')

    def __repr__(self):
        return f"<SocialPost {self.id} [{self.platform}] status={self.status}>"


class SocialMediaAsset(db.Model):
    """Persistent creative assets generated via Hugging Face or PIL for social posts."""
    __tablename__ = 'social_media_assets'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('social_posts.id'), nullable=True, index=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey('social_campaigns.id'), nullable=True, index=True)

    media_type = db.Column(db.String(50), nullable=False)  # 'image', 'flyer', 'video'
    storage_path = db.Column(db.String(500), nullable=True)
    public_url = db.Column(db.Text, nullable=False)
    provider = db.Column(db.String(50), default="huggingface")  # 'huggingface', 'python_pil', 'fal'
    model_name = db.Column(db.String(150), nullable=True)
    dimensions = db.Column(db.String(50), default="1080x1080")
    duration_seconds = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(30), default="ready")  # 'processing', 'ready', 'failed'
    error = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('social_media_assets', cascade='all, delete-orphan'))
    post = db.relationship('SocialPost', backref=db.backref('media_assets', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<SocialMediaAsset {self.id} type={self.media_type}>"


class SocialPublishingJob(db.Model):
    """Database-backed execution queue with distributed worker lease locking."""
    __tablename__ = 'social_publishing_jobs'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('social_posts.id'), nullable=False, index=True)
    platform = db.Column(db.String(50), nullable=False)

    status = db.Column(db.String(30), default="pending", index=True)  # pending, running, completed, failed, retrying
    scheduled_time = db.Column(db.DateTime, nullable=False, index=True)

    # Worker lease lock fields (Render multi-instance safe)
    locked_at = db.Column(db.DateTime, nullable=True)
    locked_by = db.Column(db.String(100), nullable=True)
    lease_expires_at = db.Column(db.DateTime, nullable=True, index=True)

    attempt_count = db.Column(db.Integer, default=0)
    max_attempts = db.Column(db.Integer, default=3)
    next_retry_at = db.Column(db.DateTime, nullable=True)

    idempotency_key = db.Column(db.String(120), unique=True, nullable=False)
    response_data_json = db.Column(db.Text, nullable=True)
    error_details = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('social_publishing_jobs', cascade='all, delete-orphan'))
    post = db.relationship('SocialPost', back_populates='jobs')

    def __repr__(self):
        return f"<SocialPublishingJob {self.id} post={self.post_id} status={self.status}>"


class SocialAnalytics(db.Model):
    """Post engagement & performance analytics synchronized from platform APIs."""
    __tablename__ = 'social_analytics'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('social_posts.id'), nullable=False, unique=True)
    platform = db.Column(db.String(50), nullable=False, index=True)
    remote_post_id = db.Column(db.String(255), nullable=True)

    impressions = db.Column(db.Integer, default=0)
    reactions = db.Column(db.Integer, default=0)
    comments = db.Column(db.Integer, default=0)
    shares = db.Column(db.Integer, default=0)
    clicks = db.Column(db.Integer, default=0)
    engagement_rate = db.Column(db.Float, default=0.0)

    raw_metrics_json = db.Column(db.Text, nullable=True)
    synced_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('social_analytics', cascade='all, delete-orphan'))
    post = db.relationship('SocialPost', back_populates='analytics')

    def __repr__(self):
        return f"<SocialAnalytics post={self.post_id} eng_rate={self.engagement_rate}%>"


class SocialAutomationSettings(db.Model):
    """User-scoped autonomous social marketing configuration & emergency controls."""
    __tablename__ = 'social_automation_settings'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, unique=True)

    enabled = db.Column(db.Boolean, default=True)
    emergency_paused = db.Column(db.Boolean, default=False)

    facebook_enabled = db.Column(db.Boolean, default=True)
    linkedin_enabled = db.Column(db.Boolean, default=True)

    daily_limit_facebook = db.Column(db.Integer, default=1)
    daily_limit_linkedin = db.Column(db.Integer, default=1)

    preferred_posting_hours_json = db.Column(db.Text, default='[6, 6]')
    timezone_str = db.Column(db.String(50), default="Africa/Lagos")

    # Content pillar target ratios (% summing to 100)
    pillar_ratios_json = db.Column(
        db.Text,
        default='{"education": 25, "demo": 20, "industry_insights": 15, "product_updates": 15, "community": 10, "case_study": 10, "promotion": 5}'
    )

    allow_video_generation = db.Column(db.Boolean, default=True)
    allow_image_generation = db.Column(db.Boolean, default=True)

    hf_image_model = db.Column(db.String(150), default="black-forest-labs/FLUX.1-schnell")
    hf_video_model = db.Column(db.String(150), default="damo-vilab/text-to-video-ms-1.7m")

    max_monthly_video_budget = db.Column(db.Integer, default=20)
    notify_on_publish = db.Column(db.Boolean, default=True)
    notify_on_failure = db.Column(db.Boolean, default=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('social_automation_settings', uselist=False, cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<SocialAutomationSettings user={self.user_id} enabled={self.enabled} paused={self.emergency_paused}>"


class AIContentHistory(db.Model):
    """Historical record for originality and duplicate detection."""
    __tablename__ = 'ai_content_history'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    post_id = db.Column(db.Integer, db.ForeignKey('social_posts.id'), nullable=True, index=True)
    platform = db.Column(db.String(50), nullable=False)

    caption_hash = db.Column(db.String(64), nullable=False, index=True)
    hook_text = db.Column(db.String(255), nullable=True)
    topic = db.Column(db.String(150), nullable=True)
    keywords_json = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    user = db.relationship('User', backref=db.backref('ai_content_history', cascade='all, delete-orphan'))
    post = db.relationship('SocialPost', backref=db.backref('content_history_entries', cascade='all, delete-orphan'))

    def __repr__(self):
        return f"<AIContentHistory {self.id} hash={self.caption_hash[:10]}>"


# ==============================================================================
# EDUCATIONAL STUDIO HYBRID VIDEO EDITOR MODELS
# ==============================================================================

class EduProject(db.Model):
    """Editable Educational Studio video project backed by normalized scenes & versions."""
    __tablename__ = "edu_projects"

    id = db.Column(db.Integer, primary_key=True)
    project_uid = db.Column(
        db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()), index=True
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    title = db.Column(db.String(300), nullable=False, default="Untitled Educational Lesson")
    course = db.Column(db.String(255), nullable=True)
    lesson = db.Column(db.String(300), nullable=True)
    prompt = db.Column(db.Text, nullable=True)
    sop_text = db.Column(db.Text, nullable=True)

    language_mode = db.Column(db.String(20), nullable=False, default="en")  # en | pcm | both
    visual_mode = db.Column(db.String(30), nullable=False, default="hybrid")  # hybrid | demonstration | storyboard
    voice_id = db.Column(db.String(100), nullable=False, default="en-NG-AbeoNeural")
    target_duration_minutes = db.Column(db.Integer, nullable=False, default=3)
    aspect_ratio = db.Column(db.String(20), nullable=False, default="16:9")

    # draft | storyboard_ready | approved | queued | rendering | ready | failed
    status = db.Column(db.String(30), nullable=False, default="storyboard_ready", index=True)
    revision = db.Column(db.Integer, nullable=False, default=1)
    current_version_number = db.Column(db.Integer, nullable=False, default=1)
    approved_version_id = db.Column(db.Integer, nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)

    # Single source of truth JSON for non-scene tracks (background music, global subtitles/timing options)
    timeline_data = db.Column(db.Text, nullable=True)
    latest_user_content_id = db.Column(
        db.Integer, db.ForeignKey("user_contents.id", ondelete="SET NULL"), nullable=True
    )

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    user = db.relationship("User", backref=db.backref("edu_projects", cascade="all, delete-orphan"))
    latest_user_content = db.relationship("UserContent", foreign_keys=[latest_user_content_id])
    scenes = db.relationship(
        "EduScene",
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="EduScene.order_index",
    )
    assets = db.relationship(
        "EduSceneAsset",
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="EduSceneAsset.created_at.desc()",
    )
    versions = db.relationship(
        "EduProjectVersion",
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="EduProjectVersion.version_number.desc()",
    )
    production_jobs = db.relationship(
        "EduProductionJob",
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="EduProductionJob.created_at.desc()",
    )

    def __repr__(self):
        return f"<EduProject {self.id} '{self.title[:30]}' status={self.status}>"


class EduScene(db.Model):
    """Individual scene within an EduProject, shared by storyboard and timeline."""
    __tablename__ = "edu_scenes"

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(
        db.Integer, db.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scene_uid = db.Column(
        db.String(36), nullable=False, default=lambda: str(uuid.uuid4()), index=True
    )
    order_index = db.Column(db.Integer, nullable=False, default=0)
    scene_number = db.Column(db.Integer, nullable=False, default=1)
    section_type = db.Column(db.String(20), nullable=False, default="scene")  # opening | scene | conclusion

    title = db.Column(db.String(255), nullable=False, default="Untitled Scene")
    description = db.Column(db.Text, nullable=True)
    visual_direction = db.Column(db.Text, nullable=True)
    callout = db.Column(db.String(500), nullable=True)

    vo_en = db.Column(db.Text, nullable=True)
    vo_pcm = db.Column(db.Text, nullable=True)
    voice_id = db.Column(db.String(100), nullable=True)

    duration_seconds = db.Column(db.Float, nullable=False, default=10.0)
    transition_type = db.Column(db.String(30), nullable=False, default="crossfade")  # cut | fade | crossfade | slide
    transition_duration = db.Column(db.Float, nullable=False, default=0.5)

    active_asset_id = db.Column(db.Integer, nullable=True)
    overlay_asset_id = db.Column(db.Integer, nullable=True)
    overlay_settings_json = db.Column(db.Text, nullable=True)

    narration_en_url = db.Column(db.String(1000), nullable=True)
    narration_en_duration = db.Column(db.Float, nullable=True)
    narration_en_hash = db.Column(db.String(64), nullable=True)

    narration_pcm_url = db.Column(db.String(1000), nullable=True)
    narration_pcm_duration = db.Column(db.Float, nullable=True)
    narration_pcm_hash = db.Column(db.String(64), nullable=True)

    audio_offset_seconds = db.Column(db.Float, nullable=False, default=0.0)
    subtitles_json = db.Column(db.Text, nullable=True)  # JSON list of {id, lang, start, end, text}

    asset_status = db.Column(db.String(30), nullable=False, default="ready")  # pending | ready | generating | failed
    subtitle_status = db.Column(db.String(30), nullable=False, default="synced")  # synced | edited | missing

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    project = db.relationship("EduProject", back_populates="scenes")

    def __repr__(self):
        return f"<EduScene {self.id} proj={self.project_id} #{self.scene_number}>"


class EduSceneAsset(db.Model):
    """Reusable media asset attached to an Educational Studio project or scene."""
    __tablename__ = "edu_scene_assets"

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(
        db.Integer, db.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scene_id = db.Column(db.Integer, nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    asset_kind = db.Column(db.String(20), nullable=False, default="video")  # image | video | audio
    source_type = db.Column(db.String(40), nullable=False, default="generated_demo")
    url = db.Column(db.String(1000), nullable=False)
    thumbnail_url = db.Column(db.String(1000), nullable=True)
    provider = db.Column(db.String(60), nullable=True)
    title = db.Column(db.String(255), nullable=True)
    attribution_json = db.Column(db.Text, nullable=True)
    duration_seconds = db.Column(db.Float, nullable=True)
    credit_cost = db.Column(db.Integer, nullable=False, default=0)
    is_ai_generated = db.Column(db.Boolean, nullable=False, default=False)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    project = db.relationship("EduProject", back_populates="assets")
    user = db.relationship("User")

    def __repr__(self):
        return f"<EduSceneAsset {self.id} kind={self.asset_kind} source={self.source_type}>"


class EduProjectVersion(db.Model):
    """Persistent version snapshot for an Educational Studio project."""
    __tablename__ = "edu_project_versions"
    __table_args__ = (
        db.UniqueConstraint("project_id", "version_number", name="uq_edu_project_version_num"),
    )

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(
        db.Integer, db.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_number = db.Column(db.Integer, nullable=False)
    save_type = db.Column(db.String(30), nullable=False, default="manual")
    change_summary = db.Column(db.String(500), nullable=True)
    snapshot_json = db.Column(db.Text, nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    project = db.relationship("EduProject", back_populates="versions")
    creator = db.relationship("User", foreign_keys=[created_by])

    def __repr__(self):
        return f"<EduProjectVersion proj={self.project_id} v{self.version_number}>"


class EduProductionJob(db.Model):
    """Immutable approved snapshot and idempotent billing record for final production."""
    __tablename__ = "edu_production_jobs"

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(
        db.Integer, db.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    version_id = db.Column(db.Integer, db.ForeignKey("edu_project_versions.id"), nullable=True)
    user_content_id = db.Column(
        db.Integer, db.ForeignKey("user_contents.id", ondelete="SET NULL"), nullable=True, index=True
    )

    idempotency_key = db.Column(db.String(160), unique=True, nullable=False)
    approved_snapshot_json = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(30), nullable=False, default="queued", index=True)
    total_duration_seconds = db.Column(db.Float, nullable=False, default=0.0)

    credit_cost = db.Column(db.Integer, nullable=False, default=0)
    credit_charged = db.Column(db.Boolean, nullable=False, default=False)
    credit_refunded = db.Column(db.Boolean, nullable=False, default=False)

    outputs_json = db.Column(db.Text, nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    completed_at = db.Column(db.DateTime, nullable=True)

    project = db.relationship("EduProject", back_populates="production_jobs")
    user = db.relationship("User")
    version = db.relationship("EduProjectVersion", foreign_keys=[version_id])
    user_content = db.relationship("UserContent", foreign_keys=[user_content_id])

    def __repr__(self):
        return f"<EduProductionJob {self.id} proj={self.project_id} status={self.status}>"


class EduMediaGenerationJob(db.Model):
    """Persistent scene-level media generation job for Educational Video only.

    Tracks FAL.ai video and Cloudflare image jobs across worker restarts,
    prevents duplicate provider submissions via idempotency_key + provider_job_id,
    and preserves completed scene outputs during scene-level recovery.
    """
    __tablename__ = "edu_media_generation_jobs"

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(
        db.Integer, db.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=True, index=True
    )
    scene_id = db.Column(
        db.Integer, db.ForeignKey("edu_scenes.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_content_id = db.Column(
        db.Integer, db.ForeignKey("user_contents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    edu_production_job_id = db.Column(
        db.Integer, db.ForeignKey("edu_production_jobs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)

    scene_number = db.Column(db.Integer, nullable=False, default=1)
    media_category = db.Column(db.String(20), nullable=False, default="video")  # image | video
    generation_mode = db.Column(db.String(30), nullable=False, default="text_to_video")  # text_to_video | image_to_video | image
    idempotency_key = db.Column(db.String(180), unique=True, nullable=False)
    content_hash = db.Column(db.String(64), nullable=False, index=True)

    provider = db.Column(db.String(40), nullable=False, default="fal_ai")
    model_id = db.Column(db.String(160), nullable=True)
    fallback_model_id = db.Column(db.String(160), nullable=True)
    provider_job_id = db.Column(db.String(200), nullable=True, index=True)

    # pending | submitted | processing | completed | pending_recovery | failed
    status = db.Column(db.String(30), nullable=False, default="pending", index=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    max_attempts = db.Column(db.Integer, nullable=False, default=3)
    next_retry_at = db.Column(db.DateTime, nullable=True, index=True)

    prompt = db.Column(db.Text, nullable=True)
    source_image_url = db.Column(db.String(1000), nullable=True)
    duration_seconds = db.Column(db.Float, nullable=True)
    aspect_ratio = db.Column(db.String(20), nullable=False, default="16:9")

    provider_video_url = db.Column(db.String(1000), nullable=True)
    storage_url = db.Column(db.String(1000), nullable=True)
    validation_json = db.Column(db.Text, nullable=True)

    estimated_cost_usd = db.Column(db.Float, nullable=False, default=0.0)
    credit_cost = db.Column(db.Integer, nullable=False, default=0)
    credit_charged = db.Column(db.Boolean, nullable=False, default=False)
    credit_refunded = db.Column(db.Boolean, nullable=False, default=False)

    error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    submitted_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)

    project = db.relationship("EduProject", foreign_keys=[project_id])
    scene = db.relationship("EduScene", foreign_keys=[scene_id])
    user = db.relationship("User", foreign_keys=[user_id])

    def __repr__(self):
        return f"<EduMediaGenerationJob {self.id} scene={self.scene_number} status={self.status}>"


class EduAIUsageLog(db.Model):
    """Token, model, and cost telemetry isolated to Educational Video."""
    __tablename__ = "edu_ai_usage_logs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    project_id = db.Column(db.Integer, nullable=True, index=True)
    scene_id = db.Column(db.Integer, nullable=True)

    task_type = db.Column(db.String(80), nullable=False, index=True)
    provider = db.Column(db.String(40), nullable=False)
    model_id = db.Column(db.String(160), nullable=False)

    prompt_tokens = db.Column(db.Integer, nullable=False, default=0)
    completion_tokens = db.Column(db.Integer, nullable=False, default=0)
    total_tokens = db.Column(db.Integer, nullable=False, default=0)
    estimated_cost_usd = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(30), nullable=False, default="success")
    metadata_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    def __repr__(self):
        return f"<EduAIUsageLog {self.id} {self.task_type} {self.model_id}>"

class FacelessYoutubeRenderJob(db.Model):
    """Durable request for a Faceless YouTube Short rendered by GitHub Actions."""
    __tablename__ = "faceless_youtube_render_jobs"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    topic = db.Column(db.Text, nullable=False)
    tone = db.Column(db.String(40), nullable=False, default="documentary")
    script = db.Column(db.Text, nullable=False)
    video_format = db.Column(db.String(20), nullable=False, default="short", server_default="short")
    status = db.Column(db.String(30), nullable=False, default="pending", index=True)
    progress = db.Column(db.Integer, nullable=False, default=0)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    next_retry_at = db.Column(db.DateTime, nullable=True, index=True)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    output_video_url = db.Column(db.String(1000), nullable=True)
    youtube_video_id = db.Column(db.String(80), nullable=True)
    youtube_video_url = db.Column(db.String(500), nullable=True)
    youtube_publish_status = db.Column(db.String(20), nullable=False, default="not_started", server_default="not_started")
    youtube_publish_started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    youtube_publish_error = db.Column(db.String(500), nullable=True)
    title = db.Column(db.String(200), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=lambda: datetime.now(timezone.utc), index=True)

    user = db.relationship("User", backref=db.backref("faceless_youtube_render_jobs", lazy=True))


class BachsSubscription(db.Model):
    """Current Bachs subscription state; separate from one-time Paystack payments."""
    __tablename__ = "bachs_subscriptions"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    environment = db.Column(db.String(20), nullable=False, default="sandbox", index=True)
    subscription_id = db.Column(db.String(160), unique=True, nullable=False)
    customer_id = db.Column(db.String(160), nullable=True)
    product_id = db.Column(db.String(160), nullable=True)
    plan = db.Column(db.String(20), nullable=False)
    interval = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(30), nullable=False, default="incomplete")
    current_period_end = db.Column(db.DateTime(timezone=True), nullable=True)
    cancel_at_period_end = db.Column(db.Boolean, nullable=False, default=False)
    next_credit_grant_at = db.Column(db.DateTime(timezone=True), nullable=True)
    provider_updated_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    user = db.relationship("User", backref=db.backref("bachs_subscriptions", lazy=True))


class BachsWebhookEvent(db.Model):
    """Unique provider event ledger for webhook idempotency."""
    __tablename__ = "bachs_webhook_events"
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.String(160), unique=True, nullable=False)
    event_type = db.Column(db.String(100), nullable=False)
    received_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class BachsProductCache(db.Model):
    """Provider product IDs keyed by tier/cadence and exact configured price."""
    __tablename__ = "bachs_product_cache"
    id = db.Column(db.Integer, primary_key=True)
    cache_key = db.Column(db.String(100), unique=True, nullable=False)
    product_id = db.Column(db.String(160), nullable=False)
    price_usd = db.Column(db.Numeric(12, 2), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class BachsCreditGrant(db.Model):
    """Idempotency ledger for invoice and scheduled monthly subscription credits."""
    __tablename__ = "bachs_credit_grants"
    id = db.Column(db.Integer, primary_key=True)
    subscription_id = db.Column(db.String(160), db.ForeignKey("bachs_subscriptions.subscription_id"), nullable=False, index=True)
    grant_key = db.Column(db.String(200), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    amount = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (db.UniqueConstraint("subscription_id", "grant_key", name="uq_bachs_credit_grant_subscription_key"),)

class BachsInvoicePayment(db.Model):
    """Immutable financial record for a Bachs invoice; kept separate from NGN Paystack payments."""
    __tablename__ = "bachs_invoice_payments"
    __table_args__ = (
        db.UniqueConstraint("environment", "invoice_id", name="uq_bachs_invoice_environment_invoice"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    subscription_id = db.Column(db.String(160), nullable=True, index=True)
    environment = db.Column(db.String(20), nullable=False, default="sandbox", index=True)
    invoice_id = db.Column(db.String(160), nullable=False)
    payment_id = db.Column(db.String(160), nullable=True, index=True)
    event_id = db.Column(db.String(160), nullable=True, index=True)
    customer_id = db.Column(db.String(160), nullable=True)
    plan = db.Column(db.String(20), nullable=True)
    interval = db.Column(db.String(10), nullable=True)
    currency = db.Column(db.String(3), nullable=False, default="USD")
    amount = db.Column(db.Numeric(12, 2), nullable=True)
    status = db.Column(db.String(30), nullable=False, default="paid")
    paid_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    user = db.relationship("User", backref=db.backref("bachs_invoice_payments", lazy=True))


class RetentionIntervention(db.Model):
    """Idempotent subscriber re-engagement delivery and 30-day outcome ledger."""
    __tablename__ = "retention_interventions"
    __table_args__ = (
        db.UniqueConstraint("user_id", "signal_key", name="uq_retention_intervention_user_signal"),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    signal_key = db.Column(db.String(40), nullable=False)
    baseline_generations = db.Column(db.Integer, nullable=False, default=0)
    baseline_payments = db.Column(db.Integer, nullable=False, default=0)
    email_status = db.Column(db.String(20), nullable=False, default="pending")
    email_error = db.Column(db.String(300), nullable=True)
    in_app_status = db.Column(db.String(20), nullable=False, default="pending")
    followup_generations = db.Column(db.Integer, nullable=True)
    followup_payments = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc), index=True)
    measured_at = db.Column(db.DateTime(timezone=True), nullable=True)
    user = db.relationship("User", backref=db.backref("retention_interventions", cascade="all, delete-orphan"))
