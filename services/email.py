import resend
import os
import json
import html
import logging
import re

from utils.logging_redaction import redact_sensitive_data

resend.api_key = os.environ.get("RESEND_API_KEY")

BASE_URL = os.environ.get("BASE_URL", "https://afrigen.com.ng")
FROM_EMAIL = "Afrigen <hello@afrigen.com.ng>"
PLACEHOLDER_EMAIL_DOMAINS = {"example.com", "example.net", "example.org", "example"}
logger = logging.getLogger(__name__)


def get_base_email_html(content):
    social_links_text_html = ""
    try:
        from models import Brand
        afrigen_brand = Brand.query.filter(Brand.name.ilike('%afrigen%')).first()
        if not afrigen_brand:
            afrigen_brand = Brand.query.first()
            
        if afrigen_brand and afrigen_brand.social_links:
            if isinstance(afrigen_brand.social_links, str):
                social_links = json.loads(afrigen_brand.social_links)
            else:
                social_links = afrigen_brand.social_links
                
            if social_links and isinstance(social_links, dict):
                for platform, url in social_links.items():
                    platform_name = platform.capitalize()
                    social_links_text_html += f'<a href="{url}" target="_blank" style="color: #666666; font-size: 12px; text-decoration: none; margin-right: 16px;">{platform_name}</a>\n'
    except Exception as e:
        print(f"Error fetching social links for email template: {e}")

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Afrigen</title>
</head>
<body style="margin: 0; padding: 0; background-color: #000000; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; -webkit-font-smoothing: antialiased;">
    <table width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color: #000000;">
        <tr>
            <td align="center" style="padding: 60px 20px;">
                <!-- Main Container -->
                <table width="480" border="0" cellspacing="0" cellpadding="0" style="max-width: 480px; width: 100%; background-color: #0A0A0A; border: 1px solid #1A1A1A; border-radius: 12px; overflow: hidden;">
                    
                    <!-- Accent Line -->
                    <tr>
                        <td style="height: 2px; background-color: #F5A623;"></td>
                    </tr>
                    
                    <tr>
                        <td align="left" style="padding: 40px;">
                            <!-- Header -->
                            <table width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-bottom: 40px;">
                                <tr>
                                    <td align="left">
                                        <h1 style="color: #FFFFFF; margin: 0; font-size: 16px; font-weight: 700; letter-spacing: 1.5px; text-transform: uppercase;">Afrigen</h1>
                                    </td>
                                </tr>
                            </table>
                            
                            <!-- Content -->
                            {content}
                            
                            <!-- Footer -->
                            <table width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-top: 60px;">
                                <tr>
                                    <td style="border-top: 1px solid #222222; padding-top: 24px;" align="left">
                                        <div style="margin-bottom: 16px;">
                                            <a href="{BASE_URL}" target="_blank" style="color: #666666; font-size: 12px; text-decoration: none; margin-right: 16px;">Website</a>
                                            <a href="{BASE_URL}/blog" target="_blank" style="color: #666666; font-size: 12px; text-decoration: none; margin-right: 16px;">Blog</a>
                                            {social_links_text_html}
                                        </div>
                                        <p style="color: #444444; font-size: 12px; margin: 0;">Africa Creates, AI Generates 🌍</p>
                                    </td>
                                </tr>
                            </table>
                        </td>
                    </tr>
                </table>
                <p style="color: #333333; font-size: 11px; margin: 24px 0 0 0; text-align: center;">© 2026 Afrigen. All rights reserved.</p>
            </td>
        </tr>
    </table>
</body>
</html>
"""


def send_welcome_email(user_email, username):
    try:
        safe_username = html.escape(username or "")
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 24px; font-weight: 600; margin: 0 0 24px 0; letter-spacing: -0.5px;">Welcome to Afrigen.</h2>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 16px 0;">Hi <strong style="color: #FFFFFF;">{safe_username}</strong>,</p>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.7; margin: 0 0 22px 0;">
            Welcome to Afrigen — a creative AI workspace built to help creators, entrepreneurs, brands and teams turn ideas into content. From a single visual to a coordinated campaign or a complete film project, Afrigen brings creative tools together in one place.
        </p>

        <h3 style="color: #FFFFFF; font-size: 17px; margin: 28px 0 12px 0;">What you can do with Afrigen</h3>
        <table width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-bottom: 24px;">
            <tr><td style="padding: 0 0 13px 0;">
                <strong style="color: #F5A623; font-size: 14px;">AI Image Studio</strong>
                <p style="color: #A1A1AA; font-size: 13px; line-height: 1.6; margin: 4px 0 0 0;">Create portraits, product images, fashion concepts, campaign artwork and social media visuals from written ideas.</p>
            </td></tr>
            <tr><td style="padding: 0 0 13px 0;">
                <strong style="color: #F5A623; font-size: 14px;">AI Video &amp; Image Animation</strong>
                <p style="color: #A1A1AA; font-size: 13px; line-height: 1.6; margin: 4px 0 0 0;">Turn creative directions into cinematic video and bring still images to life. Availability depends on your plan.</p>
            </td></tr>
            <tr><td style="padding: 0 0 13px 0;">
                <strong style="color: #F5A623; font-size: 14px;">Nigerian AI Voiceovers</strong>
                <p style="color: #A1A1AA; font-size: 13px; line-height: 1.6; margin: 4px 0 0 0;">Add narration to adverts, explainers, stories and other creative projects with Nigerian voice options.</p>
            </td></tr>
            <tr><td style="padding: 0 0 13px 0;">
                <strong style="color: #F5A623; font-size: 14px;">Campaign &amp; Content Studio</strong>
                <p style="color: #A1A1AA; font-size: 13px; line-height: 1.6; margin: 4px 0 0 0;">Develop campaign ideas, marketing strategies, blog content and social media copy from a single brief.</p>
            </td></tr>
            <tr><td style="padding: 0 0 13px 0;">
                <strong style="color: #F5A623; font-size: 14px;">Creative Automation</strong>
                <p style="color: #A1A1AA; font-size: 13px; line-height: 1.6; margin: 4px 0 0 0;">Build workflows that connect content generation, image and video creation, and social publishing.</p>
            </td></tr>
            <tr><td style="padding: 0;">
                <strong style="color: #F5A623; font-size: 14px;">Movie Studio</strong>
                <p style="color: #A1A1AA; font-size: 13px; line-height: 1.6; margin: 4px 0 0 0;">For advanced filmmaking, develop screenplays, characters, storyboards, shot sequences, dialogue and film projects with the Director experience.</p>
            </td></tr>
        </table>

        <h3 style="color: #FFFFFF; font-size: 17px; margin: 28px 0 12px 0;">Your free Spark account</h3>
        <p style="color: #A1A1AA; font-size: 14px; line-height: 1.7; margin: 0 0 12px 0;">
            You can start creating right away. Spark includes:
        </p>
        <ul style="color: #A1A1AA; font-size: 14px; line-height: 1.8; padding-left: 20px; margin: 0 0 22px 0;">
            <li><strong style="color: #FFFFFF;">2 free AI image generations every day</strong> — your daily allowance refreshes each day.</li>
            <li>Access to the AI Prompt Refiner to help shape your ideas.</li>
            <li>Access to the Afrigen Telegram bot.</li>
        </ul>
        <p style="color: #A1A1AA; font-size: 13px; line-height: 1.7; margin: 0 0 22px 0;">
            Need more production power? Creator, Studio and Director plans unlock additional creative capabilities, credits and advanced workflows. You can compare the current plans on our website.
        </p>

        <h3 style="color: #FFFFFF; font-size: 17px; margin: 28px 0 12px 0;">A simple way to get started</h3>
        <ol style="color: #A1A1AA; font-size: 14px; line-height: 1.8; padding-left: 20px; margin: 0 0 28px 0;">
            <li>Open your dashboard and visit the Creation Studio.</li>
            <li>Choose an available creative tool.</li>
            <li>Describe what you want to make, refine your prompt and generate.</li>
            <li>Find and manage your generated work in your Afrigen workspace.</li>
        </ol>

        <p style="color: #A1A1AA; font-size: 14px; line-height: 1.7; margin: 0 0 24px 0;">
            We're building Afrigen to make powerful creative production more accessible to African creators and the world. We're glad to have you with us.
        </p>
        <table border="0" cellspacing="0" cellpadding="0">
            <tr>
                <td align="center" style="background-color: #EDEDED; border-radius: 6px;">
                    <a href="{BASE_URL}/dashboard" target="_blank" style="display: inline-block; padding: 10px 24px; font-weight: 500; font-size: 14px; color: #000000; text-decoration: none; border-radius: 6px;">Start Generating</a>
                </td>
            </tr>
        </table>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user_email,
            "subject": "Welcome to Afrigen",
            "html": get_base_email_html(content)
        })
        print("Welcome email sent!")
    except Exception as e:
        print(f"Email error: {e}")


def send_video_ready_email(user_email, username, original_prompt, video_url):
    try:
        safe_username = html.escape(username or "")
        safe_original_prompt = html.escape(original_prompt or "")
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 24px; font-weight: 600; margin: 0 0 24px 0; letter-spacing: -0.5px;">Generation complete.</h2>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 24px 0;">Hi <strong style="color: #FFFFFF;">{safe_username}</strong>, your AI generation has finished successfully based on your prompt:</p>
        
        <table width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-bottom: 32px;">
            <tr>
                <td style="border-left: 2px solid #333333; padding-left: 16px;">
                    <p style="color: #E4E4E7; font-size: 15px; margin: 0; line-height: 1.6;">{safe_original_prompt}</p>
                </td>
            </tr>
        </table>

        <table border="0" cellspacing="0" cellpadding="0">
            <tr>
                <td align="center" style="background-color: #EDEDED; border-radius: 6px;">
                    <a href="{video_url}" target="_blank" style="display: inline-block; padding: 10px 24px; font-weight: 500; font-size: 14px; color: #000000; text-decoration: none; border-radius: 6px;">View Result</a>
                </td>
            </tr>
        </table>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user_email,
            "subject": "Your generation is ready",
            "html": get_base_email_html(content)
        })
        print("Video ready email sent!")
        return True
    except Exception as e:
        logger.warning(
            "EMAIL type=video_ready status=failed resend_api_key_configured=%s error=%s",
            bool(os.environ.get('RESEND_API_KEY')),
            redact_sensitive_data(str(e)),
        )
        return False


def send_credits_low_email(user_email, username, credits_left):
    try:
        safe_username = html.escape(username or "")
        safe_credits_left = html.escape(str(credits_left or "0"))
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 24px; font-weight: 600; margin: 0 0 24px 0; letter-spacing: -0.5px;">Action required.</h2>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 16px 0;">Hi <strong style="color: #FFFFFF;">{safe_username}</strong>,</p>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 32px 0;">
            You only have {safe_credits_left} credits remaining in your account. To ensure uninterrupted access to generations, please upgrade to a Pro plan.
        </p>
        <table border="0" cellspacing="0" cellpadding="0">
            <tr>
                <td align="center" style="background-color: #EDEDED; border-radius: 6px;">
                    <a href="{BASE_URL}/upgrade" target="_blank" style="display: inline-block; padding: 10px 24px; font-weight: 500; font-size: 14px; color: #000000; text-decoration: none; border-radius: 6px;">View Plans</a>
                </td>
            </tr>
        </table>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user_email,
            "subject": f"Action required: {safe_credits_left} credits remaining",
            "html": get_base_email_html(content)
        })
        print("Credits low email sent!")
    except Exception as e:
        print(f"Email error: {e}")


def send_credits_exhausted_email(user_email, username):
    try:
        safe_username = html.escape(username or "")
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 24px; font-weight: 600; margin: 0 0 24px 0; letter-spacing: -0.5px;">Usage limit reached.</h2>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 16px 0;">Hi {safe_username},</p>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 32px 0;">
            You've used today's 2 free image generations. Your free allowance will reset tomorrow. You can continue creating images with available credits, or upgrade to Pro for video generation, image-to-video, and premium Fal images.
        </p>
        <table border="0" cellspacing="0" cellpadding="0">
            <tr>
                <td align="center" style="background-color: #EDEDED; border-radius: 6px;">
                    <a href="{BASE_URL}/upgrade" target="_blank" style="display: inline-block; padding: 10px 24px; font-weight: 500; font-size: 14px; color: #000000; text-decoration: none; border-radius: 6px;">Upgrade to Pro</a>
                </td>
            </tr>
        </table>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user_email,
            "subject": "Usage limit reached",
            "html": get_base_email_html(content)
        })
        print("Credits exhausted email sent!")
    except Exception as e:
        print(f"Email error: {e}")


def send_pro_upgrade_email(user_email, username):
    try:
        safe_username = html.escape(username or "")
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 24px; font-weight: 600; margin: 0 0 24px 0; letter-spacing: -0.5px;">Welcome to Pro.</h2>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 24px 0;">Hi <strong style="color: #FFFFFF;">{safe_username}</strong>, your account has been successfully upgraded to the Pro plan. You now have access to:</p>
        
        <table width="100%" border="0" cellspacing="0" cellpadding="0" style="margin-bottom: 32px;">
            <tr><td style="padding-bottom: 8px; color: #E4E4E7; font-size: 15px;">— Video generation using your monthly credits</td></tr>
            <tr><td style="padding-bottom: 8px; color: #E4E4E7; font-size: 15px;">— 100 credits per month</td></tr>
            <tr><td style="padding-bottom: 8px; color: #E4E4E7; font-size: 15px;">— Image to video capabilities</td></tr>
            <tr><td style="padding-bottom: 8px; color: #E4E4E7; font-size: 15px;">— AI voiceovers</td></tr>
            <tr><td style="color: #E4E4E7; font-size: 15px;">— Direct downloads without ads</td></tr>
        </table>

        <table border="0" cellspacing="0" cellpadding="0">
            <tr>
                <td align="center" style="background-color: #EDEDED; border-radius: 6px;">
                    <a href="{BASE_URL}/dashboard" target="_blank" style="display: inline-block; padding: 10px 24px; font-weight: 500; font-size: 14px; color: #000000; text-decoration: none; border-radius: 6px;">Go to Dashboard</a>
                </td>
            </tr>
        </table>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user_email,
            "subject": "Your account has been upgraded",
            "html": get_base_email_html(content)
        })
        print("Pro upgrade email sent!")
    except Exception as e:
        print(f"Email error: {e}")


def _get_email_secret_key():
    try:
        from flask import current_app
        if current_app and current_app.config.get("SECRET_KEY"):
            return current_app.config["SECRET_KEY"]
    except Exception:
        pass
    return os.environ.get("SECRET_KEY") or "fallback-email-secret-key"


def generate_reset_token(email):
    from itsdangerous import URLSafeTimedSerializer
    serializer = URLSafeTimedSerializer(_get_email_secret_key())
    return serializer.dumps(email, salt='password-reset')


def verify_reset_token(token, expiration=3600):
    from itsdangerous import URLSafeTimedSerializer
    serializer = URLSafeTimedSerializer(_get_email_secret_key())
    try:
        email = serializer.loads(token, salt='password-reset', max_age=expiration)
        return email
    except Exception:
        return None


def send_reset_password_email(user_email, username, reset_url):
    try:
        safe_username = html.escape(username or "")
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 24px; font-weight: 600; margin: 0 0 24px 0; letter-spacing: -0.5px;">Password Reset</h2>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0 0 24px 0;">
            A request was made to reset the password for your account. Click the button below to proceed.
        </p>
        <table border="0" cellspacing="0" cellpadding="0" style="margin-bottom: 24px;">
            <tr>
                <td align="center" style="background-color: #EDEDED; border-radius: 6px;">
                    <a href="{reset_url}" target="_blank" style="display: inline-block; padding: 10px 24px; font-weight: 500; font-size: 14px; color: #000000; text-decoration: none; border-radius: 6px;">Reset Password</a>
                </td>
            </tr>
        </table>
        <p style="color: #52525B; font-size: 13px; margin: 0; line-height: 1.6;">
            This link expires in 1 hour. If you did not make this request, you can safely ignore this email.
        </p>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user_email,
            "subject": "Reset your password",
            "html": get_base_email_html(content)
        })
        print("Reset email sent!")
    except Exception as e:
        print(f"Email error: {e}")


def send_contact_email(name, email, message):
    try:
        safe_name = html.escape(name or "")
        safe_email = html.escape(email or "")
        safe_message = html.escape(message or "")
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 20px; font-weight: 600; margin: 0 0 32px 0;">New Contact Message</h2>
        
        <p style="color: #A1A1AA; font-size: 13px; margin: 0 0 4px 0; text-transform: uppercase; letter-spacing: 1px;">From</p>
        <p style="color: #E4E4E7; font-size: 15px; margin: 0 0 24px 0;">{safe_name} &lt;{safe_email}&gt;</p>
        
        <p style="color: #A1A1AA; font-size: 13px; margin: 0 0 12px 0; text-transform: uppercase; letter-spacing: 1px;">Message</p>
        <table width="100%" border="0" cellspacing="0" cellpadding="0">
            <tr>
                <td style="border-left: 2px solid #333333; padding-left: 16px;">
                    <p style="color: #E4E4E7; font-size: 15px; line-height: 1.6; margin: 0; white-space: pre-wrap;">{safe_message}</p>
                </td>
            </tr>
        </table>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": "contact@afrigen.com.ng",
            "subject": f"Contact: {name}",
            "html": get_base_email_html(content)
        })
        print("Contact email sent!")
    except Exception as e:
        print(f"Contact email error: {e}")


def send_admin_notice(to_email, heading, message, button_url=None, button_text=None):
    safe_heading = html.escape(heading or "")
    safe_message = html.escape(message or "")
    safe_button_text = html.escape(button_text or "")
    button_html = ""
    if button_url and button_text:
        button_html = f"""
        <table border="0" cellspacing="0" cellpadding="0" style="margin-top: 24px;">
            <tr>
                <td align="center" style="background-color: #EDEDED; border-radius: 6px;">
                    <a href="{button_url}" target="_blank" style="display: inline-block; padding: 8px 20px; font-weight: 500; font-size: 13px; color: #000000; text-decoration: none; border-radius: 6px;">{safe_button_text}</a>
                </td>
            </tr>
        </table>
        """
    try:
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 20px; font-weight: 600; margin: 0 0 16px 0;">{safe_heading}</h2>
        <p style="color: #A1A1AA; font-size: 15px; line-height: 1.6; margin: 0;">{safe_message}</p>
        {button_html}
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": to_email,
            "subject": f"Notice: {heading}",
            "html": get_base_email_html(content)
        })
        print("Admin notice sent!")
    except Exception as e:
        print(f"Admin notice email error: {e}")


def send_feedback_email(user_email, rating, feedback_text, feature):
    try:
        safe_user_email = html.escape(user_email or "")
        safe_rating = html.escape(rating or "")
        safe_feedback_text = html.escape(feedback_text or "")
        safe_feature = html.escape(feature or "")
        content = f"""
        <h2 style="color: #FFFFFF; font-size: 20px; font-weight: 600; margin: 0 0 32px 0;">User Feedback</h2>
        
        <p style="color: #A1A1AA; font-size: 13px; margin: 0 0 4px 0; text-transform: uppercase; letter-spacing: 1px;">From</p>
        <p style="color: #E4E4E7; font-size: 15px; margin: 0 0 20px 0;">{safe_user_email}</p>
        
        <p style="color: #A1A1AA; font-size: 13px; margin: 0 0 4px 0; text-transform: uppercase; letter-spacing: 1px;">Rating</p>
        <p style="color: #E4E4E7; font-size: 15px; margin: 0 0 20px 0;">{safe_rating} / 5</p>
        
        <p style="color: #A1A1AA; font-size: 13px; margin: 0 0 4px 0; text-transform: uppercase; letter-spacing: 1px;">Feature</p>
        <p style="color: #E4E4E7; font-size: 15px; margin: 0 0 24px 0;">{safe_feature}</p>
        
        <p style="color: #A1A1AA; font-size: 13px; margin: 0 0 12px 0; text-transform: uppercase; letter-spacing: 1px;">Feedback</p>
        <table width="100%" border="0" cellspacing="0" cellpadding="0">
            <tr>
                <td style="border-left: 2px solid #333333; padding-left: 16px;">
                    <p style="color: #E4E4E7; font-size: 15px; line-height: 1.6; margin: 0; white-space: pre-wrap;">{safe_feedback_text}</p>
                </td>
            </tr>
        </table>
        """
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": "contact@afrigen.com.ng",
            "subject": f"Feedback ({rating}/5): {feature}",
            "html": get_base_email_html(content)
        })
        print("Feedback email sent!")
    except Exception as e:
        print(f"Feedback email error: {e}")


def wrap_newsletter_email_html(body_html, unsubscribe_url=None, preheader=""):
    """Wrap newsletter HTML content in Afrigen's responsive dark-gold magazine frame."""
    unsub_href = unsubscribe_url or f"{BASE_URL}/unsubscribe"
    safe_preheader = html.escape(preheader or "Creative AI dispatches & studio tools from Afrigen.")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Afrigen Dispatch</title>
</head>
<body style="margin:0;padding:0;background-color:#070A12;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;-webkit-font-smoothing:antialiased;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{safe_preheader}</div>
  <table width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color:#070A12;">
    <tr>
      <td align="center" style="padding:36px 16px;">
        <table width="580" border="0" cellspacing="0" cellpadding="0" style="max-width:580px;width:100%;background-color:#0E1422;border:1px solid #1F2A3F;border-radius:16px;overflow:hidden;">
          <tr><td style="height:3px;background:linear-gradient(90deg,#F5A623,#FFD175,#F5A623);"></td></tr>
          <tr>
            <td style="padding:28px 32px 16px 32px;border-bottom:1px solid #1B2538;">
              <table width="100%" border="0" cellspacing="0" cellpadding="0">
                <tr>
                  <td align="left">
                    <span style="color:#F5A623;font-size:15px;font-weight:800;letter-spacing:2px;text-transform:uppercase;">AFRIGEN</span>
                    <span style="color:#64748B;font-size:12px;margin-left:8px;">CREATOR DISPATCH</span>
                  </td>
                  <td align="right">
                    <a href="{BASE_URL}" target="_blank" style="color:#94A3B8;font-size:12px;text-decoration:none;">afrigen.com.ng</a>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:32px;">
              {body_html}
            </td>
          </tr>
          <tr>
            <td style="padding:20px 32px 28px 32px;border-top:1px solid #1B2538;background-color:#0A0F1A;">
              <p style="color:#94A3B8;font-size:12px;line-height:1.6;margin:0 0 8px 0;">
                Africa Creates, AI Generates 🌍 · <a href="{BASE_URL}/create" style="color:#F5A623;text-decoration:none;">Open Creation Studio</a>
              </p>
              <p style="color:#64748B;font-size:11px;line-height:1.5;margin:0;">
                You received this dispatch because you opted in to Afrigen updates.
                <a href="{unsub_href}" style="color:#94A3B8;text-decoration:underline;margin-left:6px;">Unsubscribe</a>
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_newsletter_email(to_email, subject, html_body, unsubscribe_url=None, preheader=""):
    """Send a single newsletter dispatch via Resend with List-Unsubscribe headers.

    Returns (ok: bool, error_message: Optional[str]).
    """
    try:
        unsub_href = unsubscribe_url or f"{BASE_URL}/unsubscribe"
        payload = {
            "from": FROM_EMAIL,
            "to": to_email,
            "subject": subject,
            "html": wrap_newsletter_email_html(html_body, unsubscribe_url=unsub_href, preheader=preheader),
            "headers": {
                "List-Unsubscribe": f"<{unsub_href}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            },
        }
        resend.Emails.send(payload)
        return True, None
    except Exception as exc:
        logger.warning("Newsletter email failed: %s", redact_sensitive_data(str(exc)))
        return False, str(exc)