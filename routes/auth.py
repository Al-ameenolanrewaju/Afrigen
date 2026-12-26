import re

from flask import Blueprint, render_template, request, redirect, url_for,flash, session
from flask_login import login_user, logout_user, current_user, login_required
from werkzeug.security import generate_password_hash, check_password_hash
from email_validator import EmailNotValidError, validate_email
import dns.resolver
from datetime import datetime, timezone
from models import db, User, Referral, CreditLedger, FoundingUsersOffer
from sqlalchemy import update
from services.email import generate_reset_token, verify_reset_token, send_reset_password_email
from services.email import send_welcome_email
from services.newsletter import upsert_subscriber_from_user
from services.tracking import get_country_from_request, resolve_signup_source
from extensions import limiter
from utils.logging_redaction import redact_sensitive_data
from utils.validation import contains_script_payload, validate_clean_text, validate_email_input
import logging
import os

auth = Blueprint('auth', __name__)
logger = logging.getLogger(__name__)


def _allocate_founding_youtube_access(user):
    """Atomically allocate one of the next 100 post-activation access slots."""
    # Atomic conditional UPDATE prevents two concurrent registrations from
    # consuming the same final slot (including on databases where FOR UPDATE
    # is ignored or ineffective for this query shape).
    allocated = db.session.execute(
        update(FoundingUsersOffer)
        .where(
            FoundingUsersOffer.id == 1,
            FoundingUsersOffer.active.is_(True),
            FoundingUsersOffer.remaining_slots > 0,
        )
        .values(remaining_slots=FoundingUsersOffer.remaining_slots - 1)
        .returning(FoundingUsersOffer.id)
    ).scalar_one_or_none()
    if allocated is not None:
        user.youtube_studio_access = True


def _email_domain_accepts_mail(email):
    """Return False only when DNS confirms the domain has no mail route."""
    domain = email.rsplit('@', 1)[1]
    resolver = dns.resolver.Resolver()
    resolver.timeout = 2.0
    resolver.lifetime = 3.0

    try:
        mx_records = resolver.resolve(domain, 'MX')
        if any(str(record.exchange).rstrip('.') for record in mx_records):
            return True
    except dns.resolver.NXDOMAIN:
        return False
    except dns.resolver.NoAnswer:
        pass
    except (dns.resolver.LifetimeTimeout, dns.resolver.NoNameservers) as exc:
        logger.warning("Email domain lookup failed for %s: %s", domain, exc)
        return True
    except Exception as exc:
        logger.warning("Unexpected email domain lookup error for %s: %s", domain, exc)
        return True

    for record_type in ('A', 'AAAA'):
        try:
            if resolver.resolve(domain, record_type):
                return True
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            continue
        except (dns.resolver.LifetimeTimeout, dns.resolver.NoNameservers) as exc:
            logger.warning("Email domain fallback lookup failed for %s: %s", domain, exc)
            return True
        except Exception as exc:
            logger.warning(
                "Unexpected email domain fallback error for %s: %s",
                domain,
                exc,
            )
            return True

    return False


def verify_user_password(stored_password, provided_password):
    """Verify a password against its stored Werkzeug hash."""
    if not stored_password:
        return False

    try:
        return check_password_hash(stored_password, provided_password)
    except (TypeError, ValueError):
        return False


def sanitize_name(value, *, max_length=80):
    text = str(value or "").replace("\x00", "").strip()
    text = re.sub(r"(?is)<script.*?>.*?</script>", "", text)
    text = re.sub(r"(?is)<.*?>", "", text)
    return text[:max_length]


@auth.route('/register', methods=['GET', 'POST'])
@limiter.limit("10 per hour")
def register():
    if request.method == 'POST':
        raw_username = request.form.get('username')
        if contains_script_payload(raw_username):
            flash('Username contains disallowed characters.', 'danger')
            return redirect(url_for('auth.register'))
        username = sanitize_name(raw_username)
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password')
        ref_code = session.get('ref_code') or request.args.get('ref')
        if ref_code and (contains_script_payload(ref_code) or len(str(ref_code)) > 64):
            ref_code = None
        signup_source = resolve_signup_source(request, session, default='direct')

        if not username or len(username) < 2:
            flash('Please enter a valid username.', 'danger')
            return redirect(url_for('auth.register'))
        if len(username) > 80:
            flash('Username is too long.', 'danger')
            return redirect(url_for('auth.register'))
        if len(password or '') < 6 or len(password or '') > 256:
            flash('Password must be between 6 and 256 characters long.', 'danger')
            return redirect(url_for('auth.register'))

        try:
            validated_email = validate_email(
                email or '',
                check_deliverability=False,
            )
            email = validated_email.normalized
        except EmailNotValidError:
            flash('Please enter a valid email address.', 'danger')
            return redirect(url_for('auth.register'))

        if not _email_domain_accepts_mail(email):
            flash("This email domain doesn't appear to accept mail.", 'danger')
            return redirect(url_for('auth.register'))

        existing_user = User.query.filter_by(email=email).first()
        if existing_user:
            logger.warning("Registration failed - email already exists")
            flash('Email already registered!', 'danger')
            return redirect(url_for('auth.register'))

        # username is also unique in the DB; check it too, otherwise the commit
        # below raises an IntegrityError and 500s instead of a friendly message.
        if User.query.filter_by(username=username).first():
            logger.warning("Registration failed - username already taken")
            flash('Username already taken!', 'danger')
            return redirect(url_for('auth.register'))

        country = get_country_from_request(request)
        if country == 'Unknown' and session.get('signup_country'):
            country = session.get('signup_country')

        hashed_password = generate_password_hash(password)
        new_user = User(
            username=username,
            email=email,
            password=hashed_password,
            credits=5,
            country=country,
            signup_source=signup_source,
            marketing_emails=True,
            signup_at=datetime.now(timezone.utc),
        )
        db.session.add(new_user)
        db.session.flush()
        _allocate_founding_youtube_access(new_user)
        upsert_subscriber_from_user(new_user)

        # Handle referral
        if ref_code:
            referral = Referral.query.filter_by(
                referral_code=ref_code,
                is_used=False
            ).first()

            if referral:
                referrer = User.query.get(referral.referrer_id)
                if referrer:
                    if referrer.plan == 'pro':
                        referrer.credits += 10  # Equivalent value for pro users, or whatever is appropriate
                        db.session.add(CreditLedger(user_id=referrer.id, delta=10, reason='Referral reward'))
                
                referral.referred_id = new_user.id
                referral.is_used = True
                flash('Referral recorded successfully!', 'success')

        db.session.commit()

        # Clear session
        session.pop('signup_source', None)
        session.pop('signup_country', None)
        session.pop('ref_code', None)

        logger.info("New user registered: user_id=%s from %s via %s", new_user.id, country, signup_source)
        try:
            from services.admin_telegram_notifications import notify_admin_event
            notify_admin_event("NEW USER", "A new account has registered", {
                "User ID": new_user.id,
                "Username": new_user.username,
                "Country": country,
                "Signup source": signup_source,
                "Plan": new_user.plan or "free",
            })
        except Exception as exc:
            logger.warning("Could not queue Telegram signup alert: %s", type(exc).__name__)

        try:
            send_welcome_email(email, username)
        except Exception as e:
            logger.error("Welcome email failed for user_id=%s: %s", new_user.id, redact_sensitive_data(str(e)))

        flash('Account created! Please login.', 'success')
        return redirect(url_for('auth.login'))

    return render_template('auth/register.html')


@auth.route('/login', methods=['GET', 'POST'])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    if request.method == 'POST':
        ok_email, email = validate_email_input(request.form.get('email'), required=True)
        password = request.form.get('password') or ''
        if not ok_email or not password or len(password) > 256:
            flash('Invalid email or password!', 'danger')
            return render_template('auth/login.html')

        user = User.query.filter_by(email=email).first()

        if user and verify_user_password(user.password, password):
            if user.plan == 'banned':
                logger.warning("Banned user login attempt: user_id=%s", user.id)
                flash('Your account has been banned!', 'danger')
                return redirect(url_for('auth.login'))

            if user.password == password:
                user.password = generate_password_hash(password)
                db.session.commit()

            login_user(user, remember=True)
            logger.info("User logged in: user_id=%s", user.id)
            flash('Welcome back!', 'success')
            return redirect(url_for('main.dashboard'))
        else:
            logger.warning("Failed login attempt")
            flash('Invalid email or password!', 'danger')

    return render_template('auth/login.html')
@auth.route('/logout')
@login_required
def logout():
    # Stop server-side delivery immediately when this account signs out.
    # The browser's PushManager subscription remains local and is reattached
    # after the next authenticated visit if the user grants permission.
    try:
        from models import PushSubscription
        PushSubscription.query.filter_by(user_id=current_user.id).delete(synchronize_session=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Could not clean up push subscriptions on logout")
    logout_user()
    flash('Logged out successfully!', 'success')
    return redirect(url_for('main.index'))




@auth.route('/google')
def google_login():
    from app import google
    # Only force HTTPS in production. Locally, it should remain HTTP to match standard Flask behavior.
    if os.environ.get('FLASK_ENV') == 'production' or os.environ.get('RENDER'):
        redirect_uri = url_for('auth.google_callback', _external=True, _scheme='https')
    else:
        redirect_uri = url_for('auth.google_callback', _external=True)
    return google.authorize_redirect(redirect_uri)

@auth.route('/google/callback')
def google_callback():
    from app import google
    try:
        token = google.authorize_access_token()
        user_info = token.get('userinfo')
    except Exception as e:
        flash('Google login failed or was cancelled.', 'danger')
        return redirect(url_for('auth.login'))

    if user_info:
        email = user_info['email']
        username = user_info['name']

        # Check if user exists
        user = User.query.filter_by(email=email).first()

        if not user:
            # username comes from the Google profile name, which is not unique;
            # disambiguate so the unique constraint doesn't 500 the callback.
            if User.query.filter_by(username=username).first():
                username = f"{username}_{os.urandom(3).hex()}"

            country = get_country_from_request(request)
            if country == 'Unknown' and session.get('signup_country'):
                country = session.get('signup_country')
            signup_source = resolve_signup_source(request, session, default='google')

            # Create new user (match email signup: 5 starting credits)
            user = User(
                username=username,
                email=email,
                password=generate_password_hash(os.urandom(24).hex()),
                credits=5,
                country=country,
                signup_source=signup_source,
                marketing_emails=True,
                signup_at=datetime.now(timezone.utc),
            )
            db.session.add(user)
            db.session.flush()
            _allocate_founding_youtube_access(user)
            upsert_subscriber_from_user(user)

            # Honor a referral code if the user arrived via a referral link
            ref_code = session.get('ref_code')
            if ref_code:
                referral = Referral.query.filter_by(
                    referral_code=ref_code, is_used=False
                ).first()
                if referral:
                    referrer = User.query.get(referral.referrer_id)
                    if referrer:
                        if referrer.plan == 'pro':
                            referrer.credits += 10
                            db.session.add(CreditLedger(user_id=referrer.id, delta=10, reason='Referral reward'))
                            
                    referral.referred_id = user.id
                    referral.is_used = True

            db.session.commit()

            session.pop('signup_source', None)
            session.pop('signup_country', None)
            session.pop('ref_code', None)

            try:
                from services.admin_telegram_notifications import notify_admin_event
                notify_admin_event("NEW USER", "A new account registered with Google", {
                    "User ID": user.id,
                    "Username": user.username,
                    "Country": country,
                    "Signup source": signup_source,
                    "Plan": user.plan or "free",
                })
            except Exception as alert_exc:
                logger.warning(
                    "Could not queue Telegram Google signup alert: %s",
                    type(alert_exc).__name__,
                )

            # Send welcome email
            try:
                from services.email import send_welcome_email
                send_welcome_email(email, username)
            except Exception as e:
                logger.warning("Welcome email error: %s", redact_sensitive_data(str(e)))

        login_user(user, remember=True)
        flash('Logged in with Google! 🎉', 'success')
        return redirect(url_for('main.dashboard'))

    flash('Google login failed!', 'danger')
    return redirect(url_for('auth.login'))



@auth.route('/forgot-password', methods=['GET', 'POST'])
@limiter.limit("5 per hour", methods=["POST"])
def forgot_password():
    if request.method == 'POST':
        ok_email, email = validate_email_input(request.form.get('email'), required=True)
        user = User.query.filter_by(email=email).first() if ok_email else None

        if user:
            # Generate reset token
            token = generate_reset_token(email)
            reset_url = url_for('auth.reset_password',
                                token=token, _external=True)

            # Send reset email
            try:
                send_reset_password_email(email, user.username, reset_url)
            except Exception as e:
                logger.warning("Password reset email error: %s", redact_sensitive_data(str(e)))
                # Don't flash an error here to prevent enumeration by observing email failures
        
        flash('If that email exists, a reset link has been sent!', 'success')

        return redirect(url_for('auth.forgot_password'))

    return render_template('auth/forgot_password.html')


@auth.route('/reset-password/<token>', methods=['GET', 'POST'])
@limiter.limit("10 per hour", methods=["POST"])
def reset_password(token):
    # Verify token
    email = verify_reset_token(token)

    if not email:
        flash('Invalid or expired reset link!', 'danger')
        return redirect(url_for('auth.forgot_password'))

    if request.method == 'POST':
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')

        if len(password or '') < 8 or len(password or '') > 256:
            flash('Password must be between 8 and 256 characters long.', 'danger')
            return redirect(url_for('auth.reset_password', token=token))

        if password != confirm_password:
            flash('Passwords do not match!', 'danger')
            return redirect(url_for('auth.reset_password', token=token))

        # Update password
        user = User.query.filter_by(email=email).first()
        if user:
            user.password = generate_password_hash(password)
            db.session.commit()
            flash('Password reset successfully! Please login.', 'success')
            return redirect(url_for('auth.login'))

    return render_template('auth/reset_password.html', token=token)



