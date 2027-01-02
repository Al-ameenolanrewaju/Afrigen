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
                <p style="color: #333333; font-size: 11px; margin: 24px 0 0 0; text-align: center;">© {__import__("datetime").datetime.now().year} Afrigen. All rights reserved.</p>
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


def send_generation_ready_email(
    user_email,
    username,
    original_prompt,
    result_url,
    media_type="video",
    preview_url=None,
    generation_id=None,
    created_at=None,
    plan=None,
):
    """Send the branded, personalised completion email for a generated asset."""
    try:
        kind = "image" if media_type == "image" else "video"
        label = "AI image" if kind == "image" else "AI video"
        safe_username = html.escape((username or "").strip() or "creator")
        safe_prompt = html.escape(original_prompt or "Your creative idea")
        safe_result_url = html.escape(result_url or f"{BASE_URL}/dashboard", quote=True)
        safe_preview_url = html.escape(preview_url or "", quote=True)
        safe_generation_id = html.escape(str(generation_id or "—"))
        safe_plan = html.escape(str(plan or "Your current plan").replace("_", " ").title())

        if created_at:
            try:
                date_value = created_at
                if getattr(date_value, "tzinfo", None) is None:
                    from datetime import timezone
                    date_value = date_value.replace(tzinfo=timezone.utc)
                created_label = date_value.strftime("%b %d, %Y · %I:%M %p UTC")
            except Exception:
                created_label = "Recently"
        else:
            created_label = "Recently"

        if safe_preview_url:
            preview_html = f"""
            <tr><td style="padding:0 0 22px 0;">
                <a href="{safe_result_url}" target="_blank" style="text-decoration:none;">
                    <img src="{safe_preview_url}" alt="Your Afrigen {kind} preview"
                         width="100%" style="display:block;width:100%;max-width:520px;height:auto;border:0;border-radius:12px;">
                </a>
            </td></tr>"""
        else:
            preview_html = f"""
            <tr><td style="padding:0 0 22px 0;">
                <table width="100%" role="presentation" cellspacing="0" cellpadding="0" border="0"
                       style="background:#151d2b;border:1px solid #303b4d;border-radius:12px;">
                    <tr><td align="center" style="padding:30px 18px;">
                        <div style="font-size:30px;line-height:1;margin-bottom:12px;">{"▧" if kind == "image" else "▶"}</div>
                        <p style="margin:0;color:#f4c15b;font-size:12px;letter-spacing:1.5px;font-weight:700;">YOUR {kind.upper()} IS READY</p>
                        <p style="margin:8px 0 0;color:#aeb9ca;font-size:12px;">Open Afrigen to view your completed creation</p>
                    </td></tr>
                </table>
            </td></tr>"""

        content = f"""
        <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0">
            <tr><td>
                <p style="display:inline-block;margin:0 0 18px;padding:6px 11px;border:1px solid #285c49;border-radius:20px;background:#10271f;color:#7be0ad;font-size:11px;font-weight:700;letter-spacing:.7px;">
                    ✓ &nbsp; GENERATION COMPLETED SUCCESSFULLY
                </p>
                <h2 style="color:#FFFFFF;font-size:29px;line-height:1.18;font-weight:700;margin:0 0 15px;letter-spacing:-.7px;">
                    Your creation is ready,<br><span style="color:#F5B638;">{safe_username}.</span>
                </h2>
                <p style="color:#AAB5C5;font-size:15px;line-height:1.7;margin:0 0 20px;">
                    Your {label} has finished generating successfully. It is ready to watch, save and share.
                </p>
            </td></tr>
            {preview_html}
            <tr><td style="padding:0 0 18px;">
                <table role="presentation" border="0" cellspacing="0" cellpadding="0">
                    <tr><td align="center" bgcolor="#F5B638" style="border-radius:9px;">
                        <a href="{safe_result_url}" target="_blank"
                           style="display:inline-block;padding:13px 23px;color:#211707;font-size:14px;font-weight:700;text-decoration:none;border-radius:9px;">
                           {"View your image" if kind == "image" else "▶ &nbsp; Watch your video"}
                        </a>
                    </td></tr>
                </table>
                <p style="color:#7f8da1;font-size:11px;line-height:1.6;margin:10px 0 0;">
                    If the button does not open, copy this link into your browser:<br>
                    <a href="{safe_result_url}" style="color:#e8bd60;word-break:break-all;">{safe_result_url}</a>
                </p>
            </td></tr>

            <tr><td style="border-top:1px solid #293244;padding-top:21px;">
                <h3 style="color:#F3F5F8;font-size:17px;margin:0 0 8px;">Your generation details</h3>
                <p style="color:#8794a7;font-size:12px;margin:0 0 12px;">A quick record of what you just created.</p>
                <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0"
                       style="background:#141c29;border:1px solid #2b3547;border-radius:10px;">
                    <tr><td style="padding:11px 13px;color:#8794a7;font-size:12px;border-bottom:1px solid #ffffff10;">Prompt</td>
                        <td align="right" style="padding:11px 13px;color:#e8edf5;font-size:12px;border-bottom:1px solid #ffffff10;">{safe_prompt}</td></tr>
                    <tr><td style="padding:11px 13px;color:#8794a7;font-size:12px;border-bottom:1px solid #ffffff10;">Creation type</td>
                        <td align="right" style="padding:11px 13px;color:#e8edf5;font-size:12px;border-bottom:1px solid #ffffff10;">{label.title()}</td></tr>
                    <tr><td style="padding:11px 13px;color:#8794a7;font-size:12px;border-bottom:1px solid #ffffff10;">Status</td>
                        <td align="right" style="padding:11px 13px;color:#7be0ad;font-size:12px;border-bottom:1px solid #ffffff10;">Completed</td></tr>
                    <tr><td style="padding:11px 13px;color:#8794a7;font-size:12px;border-bottom:1px solid #ffffff10;">Created</td>
                        <td align="right" style="padding:11px 13px;color:#e8edf5;font-size:12px;border-bottom:1px solid #ffffff10;">{html.escape(created_label)}</td></tr>
                    <tr><td style="padding:11px 13px;color:#8794a7;font-size:12px;">Generation ID</td>
                        <td align="right" style="padding:11px 13px;color:#e8edf5;font-size:12px;">{safe_generation_id}</td></tr>
                </table>
            </td></tr>

            <tr><td style="border-top:1px solid #293244;padding-top:22px;">
                <h3 style="color:#F3F5F8;font-size:18px;margin:0 0 8px;">There’s more to create with Afrigen</h3>
                <p style="color:#AAB5C5;font-size:13px;line-height:1.7;margin:0 0 14px;">
                    Your next idea could become something entirely different. Explore the creative tools available in your account.
                </p>
                <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0">
                    <tr>
                        <td width="50%" valign="top" style="padding:0 6px 10px 0;">
                            <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0" style="background:#141c29;border:1px solid #2b3547;border-radius:10px;"><tr><td style="padding:12px;">
                                <strong style="color:#F5C15B;font-size:13px;">AI Video Generation</strong>
                                <p style="color:#AAB5C5;font-size:11px;line-height:1.5;margin:5px 0 0;">Turn written ideas into engaging videos.</p>
                            </td></tr></table>
                        </td>
                        <td width="50%" valign="top" style="padding:0 0 10px 6px;">
                            <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0" style="background:#141c29;border:1px solid #2b3547;border-radius:10px;"><tr><td style="padding:12px;">
                                <strong style="color:#F5C15B;font-size:13px;">AI Image Generation</strong>
                                <p style="color:#AAB5C5;font-size:11px;line-height:1.5;margin:5px 0 0;">Create original visuals from your imagination.</p>
                            </td></tr></table>
                        </td>
                    </tr>
                    <tr>
                        <td width="50%" valign="top" style="padding:0 6px 0 0;">
                            <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0" style="background:#141c29;border:1px solid #2b3547;border-radius:10px;"><tr><td style="padding:12px;">
                                <strong style="color:#F5C15B;font-size:13px;">Image to Video</strong>
                                <p style="color:#AAB5C5;font-size:11px;line-height:1.5;margin:5px 0 0;">Bring still images to life with motion.</p>
                            </td></tr></table>
                        </td>
                        <td width="50%" valign="top" style="padding:0 0 0 6px;">
                            <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0" style="background:#141c29;border:1px solid #2b3547;border-radius:10px;"><tr><td style="padding:12px;">
                                <strong style="color:#F5C15B;font-size:13px;">AI Content Creation</strong>
                                <p style="color:#AAB5C5;font-size:11px;line-height:1.5;margin:5px 0 0;">Develop ideas and content for your next project.</p>
                            </td></tr></table>
                        </td>
                    </tr>
                </table>
                <p style="color:#7f8da1;font-size:11px;line-height:1.6;margin:11px 0 0;">
                    Some tools and generation limits depend on your subscription. Your current plan: {safe_plan}.
                </p>
            </td></tr>

            <tr><td style="border-top:1px solid #293244;padding-top:22px;">
                <h3 style="color:#F3F5F8;font-size:17px;margin:0 0 12px;">What to do next</h3>
                <p style="color:#AAB5C5;font-size:13px;line-height:1.8;margin:0;">
                    <strong style="color:#F5C15B;">1. Review your result.</strong> Make sure it matches your idea.<br>
                    <strong style="color:#F5C15B;">2. Save and share it.</strong> Keep your creation or share it with your audience.<br>
                    <strong style="color:#F5C15B;">3. Try another tool.</strong> Experiment with a new prompt, image or video.
                </p>
            </td></tr>

            <tr><td style="border-top:1px solid #293244;padding-top:22px;">
                <h3 style="color:#F3F5F8;font-size:17px;margin:0 0 8px;">Your Afrigen workspace</h3>
                <p style="color:#AAB5C5;font-size:13px;line-height:1.6;margin:0 0 12px;">
                    Return to your dashboard to manage your projects and creations.
                </p>
                <p style="margin:0;font-size:12px;line-height:2;">
                    <a href="{html.escape(BASE_URL.rstrip('/') + '/dashboard', quote=True)}" style="color:#F5C15B;text-decoration:none;">Open dashboard ↗</a>
                    &nbsp; · &nbsp;
                    <a href="{html.escape(BASE_URL.rstrip('/') + '/history', quote=True)}" style="color:#F5C15B;text-decoration:none;">View creation history ↗</a>
                    &nbsp; · &nbsp;
                    <a href="{html.escape(BASE_URL.rstrip('/') + '/settings', quote=True)}" style="color:#F5C15B;text-decoration:none;">Account settings ↗</a>
                </p>
            </td></tr>

            <tr><td style="border-top:1px solid #293244;padding-top:22px;">
                <h3 style="color:#F3F5F8;font-size:17px;margin:0 0 7px;">Need a hand?</h3>
                <p style="color:#AAB5C5;font-size:13px;line-height:1.6;margin:0;">
                    Need help with a generation or using Afrigen? Contact our support team at
                    <a href="mailto:contact@afrigen.com.ng" style="color:#F5C15B;">contact@afrigen.com.ng</a>.
                </p>
            </td></tr>

            <tr><td style="border-top:1px solid #293244;padding-top:22px;">
                <table width="100%" role="presentation" border="0" cellspacing="0" cellpadding="0"
                       style="background:#201b12;border:1px solid #493a21;border-radius:10px;">
                    <tr><td style="padding:15px;">
                        <p style="color:#F5C15B;font-size:11px;letter-spacing:1.3px;font-weight:700;margin:0 0 6px;">WHY AFRIGEN</p>
                        <p style="color:#F4D18B;font-size:15px;font-weight:700;margin:0 0 6px;">Africa Creates. AI Generates. 🌍</p>
                        <p style="color:#B7B1A4;font-size:12px;line-height:1.6;margin:0;">
                            Afrigen is built to make AI-powered creativity more accessible, helping people turn ideas into images, videos and content.
                        </p>
                    </td></tr>
                </table>
            </td></tr>
        </table>
        """

        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": user_email,
            "subject": f"Your Afrigen {kind} is ready",
            "html": get_base_email_html(content),
        })
        logger.info(
            "EMAIL type=generation_ready media_type=%s generation_id=%s status=sent",
            kind, generation_id or "unknown",
        )
        return True
    except Exception as e:
        logger.warning(
            "EMAIL type=generation_ready media_type=%s generation_id=%s status=failed resend_api_key_configured=%s error=%s",
            media_type,
            generation_id or "unknown",
            bool(os.environ.get("RESEND_API_KEY")),
            redact_sensitive_data(str(e)),
        )
        return False


def send_video_ready_email(
    user_email, username, original_prompt, video_url,
    preview_url=None, generation_id=None, created_at=None, plan=None,
):
    """Backward-compatible video-ready entry point used by the generation webhook."""
    return send_generation_ready_email(
        user_email=user_email,
        username=username,
        original_prompt=original_prompt,
        result_url=video_url,
        media_type="video",
        preview_url=preview_url,
        generation_id=generation_id,
        created_at=created_at,
        plan=plan,
    )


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



def build_retention_email_html(username, signal, cta_url):
    """Build the responsive, premium Creator Dispatch email for retention campaigns."""
    safe_name = html.escape((username or "").strip() or "creator")
    safe_url = html.escape(cta_url or f"{BASE_URL}/dashboard", quote=True)

    if signal == "never-generated":
        eyebrow = "YOUR CREATIVE JOURNEY STARTS HERE"
        headline = "Your first creation is waiting."
        intro = "Your Afrigen workspace is ready. Bring one idea, however simple, and turn it into something real."
        cta = "Create your first project"
        feature_heading = "Start with what inspires you"
        feature_copy = "Create an image, explore video, or shape a voiceover. Choose a tool available on your plan and make your first move."
        prompt = "A product campaign. A cinematic scene. A portrait. Start with one idea."
    elif signal == "inactive":
        eyebrow = "A LITTLE CREATIVE RESTART"
        headline = "Still creating? Your next idea awaits."
        intro = "It has been a little while since your last completed creation. Your creative workspace is ready whenever inspiration returns."
        cta = "Return to your workspace"
        feature_heading = "Make something new today"
        feature_copy = "Pick up a project, explore another creative tool, or give an old idea a fresh direction."
        prompt = "Revisit a project. Try a new visual direction. Make the next version better."
    else:
        eyebrow = "MORE ROOM TO CREATE"
        headline = "Put your remaining credits to work."
        intro = "You still have Afrigen credits available. Explore another creative direction and get more from your workspace."
        cta = "Explore my creative tools"
        feature_heading = "Make your next credit count"
        feature_copy = "Try an image, develop a video concept, or explore another workflow available on your current plan."
        prompt = "One brief can become a visual, a story, or the start of a campaign."

    # Table-based structure and inline styles are intentional for broad email-client support.
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="dark">
<title>Afrigen Creator Dispatch</title>
</head>
<body style="margin:0;padding:0;background-color:#070B13;font-family:Arial,Helvetica,sans-serif;color:#F7F8FB;-webkit-text-size-adjust:100%;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{html.escape(headline)} Open your Afrigen workspace when you're ready.</div>
<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color:#070B13;">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="600" border="0" cellspacing="0" cellpadding="0" style="width:100%;max-width:600px;background-color:#0D1421;border:1px solid #263247;border-radius:16px;overflow:hidden;">
<tr><td height="4" style="height:4px;background-color:#F5B638;font-size:1px;line-height:1px;">&nbsp;</td></tr>
<tr><td style="padding:24px 28px;border-bottom:1px solid #263247;">
<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0"><tr>
<td valign="middle"><span style="font-size:22px;line-height:1;font-weight:800;letter-spacing:1.5px;color:#F5B638;">AFRIGEN</span><span style="padding-left:12px;margin-left:12px;border-left:1px solid #526074;color:#E7ECF4;font-size:13px;">Creator Dispatch</span></td>
<td align="right" valign="middle"><a href="{BASE_URL}" style="color:#AAB7C9;font-size:12px;text-decoration:none;">afrigen.com.ng</a></td>
</tr></table>
</td></tr>
<tr><td style="padding:34px 28px 26px;">
<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0">
<tr><td style="padding:0 0 13px;"><p style="margin:0;color:#F5B638;font-size:10px;line-height:1.5;font-weight:bold;letter-spacing:2px;">{eyebrow}</p></td></tr>
<tr><td style="padding:0 0 14px;"><h1 style="margin:0;color:#F7F8FB;font-size:34px;line-height:1.15;letter-spacing:-1px;font-weight:800;">{headline}</h1></td></tr>
<tr><td style="padding:0 0 24px;"><p style="margin:0;color:#BBC6D5;font-size:15px;line-height:1.8;">Hi {safe_name}, {intro}</p></td></tr>
<tr><td style="padding:0 0 22px;">
<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color:#151F30;border:1px solid #34445B;border-radius:12px;">
<tr><td style="padding:22px 20px;">
<p style="margin:0 0 9px;color:#F5C15B;font-size:10px;line-height:1.5;font-weight:bold;letter-spacing:1.5px;">AFRIGEN CREATION STUDIO</p>
<h2 style="margin:0 0 9px;color:#FFFFFF;font-size:20px;line-height:1.35;">{feature_heading}</h2>
<p style="margin:0 0 16px;color:#B8C4D4;font-size:13px;line-height:1.75;">{feature_copy}</p>
<table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0"><tr>
<td width="33%" valign="top" style="padding:12px 8px;background-color:#0C1523;border:1px solid #2A3A50;border-radius:8px;text-align:center;">
<div style="font-size:22px;line-height:1.4;color:#F5B638;">▧</div><strong style="color:#F5F7FA;font-size:12px;">Images</strong><p style="margin:5px 0 0;color:#9EADBF;font-size:11px;line-height:1.4;">Create visuals</p>
</td>
<td width="8"></td>
<td width="33%" valign="top" style="padding:12px 8px;background-color:#0C1523;border:1px solid #2A3A50;border-radius:8px;text-align:center;">
<div style="font-size:22px;line-height:1.4;color:#F5B638;">▶</div><strong style="color:#F5F7FA;font-size:12px;">Video</strong><p style="margin:5px 0 0;color:#9EADBF;font-size:11px;line-height:1.4;">Tell stories</p>
</td>
<td width="8"></td>
<td width="33%" valign="top" style="padding:12px 8px;background-color:#0C1523;border:1px solid #2A3A50;border-radius:8px;text-align:center;">
<div style="font-size:22px;line-height:1.4;color:#F5B638;">♫</div><strong style="color:#F5F7FA;font-size:12px;">Voice</strong><p style="margin:5px 0 0;color:#9EADBF;font-size:11px;line-height:1.4;">Add narration</p>
</td>
</tr></table>
</td></tr></table>
</td></tr>
<tr><td align="left" style="padding:0 0 24px;">
<table role="presentation" border="0" cellspacing="0" cellpadding="0"><tr><td align="center" bgcolor="#F5B638" style="background-color:#F5B638;border-radius:8px;">
<a href="{safe_url}" target="_blank" style="display:inline-block;padding:15px 23px;color:#17120A;font-size:14px;line-height:1.2;font-weight:bold;text-decoration:none;border-radius:8px;">{cta} &nbsp; &#8594;</a>
</td></tr></table>
</td></tr>
<tr><td style="padding:17px 0 0;border-top:1px solid #263247;">
<p style="margin:0;color:#AAB7C9;font-size:12px;line-height:1.7;">A little inspiration for your next project</p>
<p style="margin:7px 0 0;color:#7F8DA1;font-size:12px;line-height:1.7;">{prompt}</p>
</td></tr>
</table>
</td></tr>
<tr><td style="padding:20px 28px 24px;background-color:#090F19;border-top:1px solid #263247;text-align:center;">
<p style="margin:0 0 8px;color:#F5B638;font-size:18px;font-weight:800;letter-spacing:2px;">AFRIGEN</p>
<p style="margin:0 0 14px;color:#AAB7C9;font-size:12px;line-height:1.6;">Create &nbsp; • &nbsp; Generate &nbsp; • &nbsp; Imagine &nbsp; • &nbsp; Publish</p>
<p style="margin:0;color:#7F8DA1;font-size:11px;line-height:1.7;">You received this email because you have an Afrigen account and enabled email updates.<br>
<a href="{BASE_URL}/settings" style="color:#F5B638;text-decoration:underline;">Manage preferences</a>
&nbsp; | &nbsp; <a href="{BASE_URL}/unsubscribe" style="color:#F5B638;text-decoration:underline;">Unsubscribe</a>
</p>
<p style="margin:12px 0 0;color:#66758A;font-size:10px;">© {__import__("datetime").datetime.now().year} Afrigen. All rights reserved.</p>
</td></tr>
</table>
</td></tr></table>
</body></html>"""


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
            "html": (html_body if (html_body or "").lstrip().lower().startswith("<!doctype html") else wrap_newsletter_email_html(html_body, unsubscribe_url=unsub_href, preheader=preheader)),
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