import os
import math
import tempfile
import base64
import hashlib
import secrets
import requests
from datetime import datetime, timezone, timedelta
from flask import request, session
from typing import Dict, Any
from urllib.parse import urlencode
from ..base import BaseProviderAdapter
from models import ConnectedAccount
from utils.encryption import decrypt_token
from utils.encryption import encrypt_token
from models import db

class TiktokAdapter(BaseProviderAdapter):
    def _get_redirect_uri(self):
        configured_uri = os.environ.get("TIKTOK_REDIRECT_URI")
        if configured_uri:
            return configured_uri.strip()
        base_url = os.environ.get("APP_BASE_URL")
        if base_url:
            return base_url.strip().rstrip("/") + "/connected-accounts/tiktok/callback"
        return request.url_root.rstrip("/") + "/connected-accounts/tiktok/callback"

    @classmethod
    def get_auth_methods(cls) -> list[str]:
        return ['oauth']

    def connect(self, user_id: int, **kwargs) -> Dict[str, Any]:
        client_key = os.environ.get("TIKTOK_CLIENT_KEY")
        client_secret = os.environ.get("TIKTOK_CLIENT_SECRET")
        missing = [name for name, value in {
            "TIKTOK_CLIENT_KEY": client_key,
            "TIKTOK_CLIENT_SECRET": client_secret,
        }.items() if not value]
        if missing:
            return {"ok": False, "error": f"TikTok OAuth is not configured. Missing: {', '.join(missing)}. Add them to the deployment environment and restart the app."}

        state = os.urandom(32).hex()
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        session["tiktok_oauth_state"] = state
        session["tiktok_oauth_code_verifier"] = code_verifier
        configured_scopes = {
            item.strip() for item in os.environ.get(
                "TIKTOK_SCOPE", "user.info.basic,video.upload"
            ).split(",") if item.strip()
        }
        # Inbox uploads require video.upload; do not let an older Render
        # environment override omit it from the OAuth consent screen.
        configured_scopes.update({"user.info.basic", "video.upload"})
        scope = ",".join(sorted(configured_scopes))
        params = {
            "client_key": client_key,
            "response_type": "code",
            "scope": scope,
            "redirect_uri": self._get_redirect_uri(),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return {
            "ok": True,
            "type": "redirect",
            "url": "https://www.tiktok.com/v2/auth/authorize/?" + urlencode(params),
        }
        
    def handle_callback(self, request_args: Dict[str, Any], user_id: int) -> Dict[str, Any]:
        if request_args.get("error"):
            return {"ok": False, "error": request_args.get("error_description", request_args["error"])}
        if request_args.get("state") != session.pop("tiktok_oauth_state", None):
            return {"ok": False, "error": "Invalid OAuth state."}
        code_verifier = session.pop("tiktok_oauth_code_verifier", None)
        if not code_verifier:
            return {"ok": False, "error": "TikTok OAuth verifier is missing. Please try connecting again."}

        code = request_args.get("code")
        if not code:
            return {"ok": False, "error": "No authorization code provided."}

        try:
            response = requests.post(
                "https://open.tiktokapis.com/v2/oauth/token/",
                data={
                    "client_key": os.environ.get("TIKTOK_CLIENT_KEY"),
                    "client_secret": os.environ.get("TIKTOK_CLIENT_SECRET"),
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": self._get_redirect_uri(),
                    "code_verifier": code_verifier,
                },
                timeout=15,
            )
            if response.status_code != 200:
                return {"ok": False, "error": f"TikTok token exchange failed: {response.text}"}

            token_data = response.json()
            access_token = token_data.get("access_token")
            requested_scopes = {
                item.strip() for item in os.environ.get(
                    "TIKTOK_SCOPE", "user.info.basic,video.upload"
                ).split(",") if item.strip()
            }
            requested_scopes.update({"user.info.basic", "video.upload"})
            open_id = token_data.get("open_id")
            account_name = "TikTok User"
            if access_token:
                profile = requests.get(
                    "https://open.tiktokapis.com/v2/user/info/",
                    params={"fields": "display_name"},
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=15,
                )
                if profile.status_code == 200:
                    account_name = profile.json().get("data", {}).get("user", {}).get("display_name") or account_name

            return {
                "ok": True,
                "access_token": access_token,
                "refresh_token": token_data.get("refresh_token"),
                "expires_in": token_data.get("expires_in"),
                "account_identifier": open_id,
                "account_name": account_name,
                "metadata": {
                    "granted_scopes": token_data.get("scope", ""),
                    "requested_scopes": ",".join(sorted(requested_scopes)),
                },
            }
        except requests.RequestException as exc:
            return {"ok": False, "error": str(exc)}

    def disconnect(self, user_id: int) -> Dict[str, Any]:
        return {"ok": True}

    def refresh(self, user_id: int) -> Dict[str, Any]:
        account = ConnectedAccount.query.filter_by(user_id=user_id, provider="tiktok").first()
        if not account or not account.encrypted_refresh_token:
            return {"ok": False, "error": "TikTok refresh token is unavailable. Reconnect TikTok."}
        try:
            response = requests.post(
                "https://open.tiktokapis.com/v2/oauth/token/",
                data={
                    "client_key": os.environ.get("TIKTOK_CLIENT_KEY"),
                    "client_secret": os.environ.get("TIKTOK_CLIENT_SECRET"),
                    "grant_type": "refresh_token",
                    "refresh_token": decrypt_token(account.encrypted_refresh_token),
                },
                timeout=15,
            )
            if response.status_code != 200:
                return {"ok": False, "error": f"TikTok token refresh failed: {response.text[:500]}"}
            token_data = response.json()
            if not token_data.get("access_token"):
                return {"ok": False, "error": "TikTok token refresh returned no access token."}
            account.encrypted_access_token = encrypt_token(token_data["access_token"])
            if token_data.get("refresh_token"):
                account.encrypted_refresh_token = encrypt_token(token_data["refresh_token"])
            if token_data.get("expires_in"):
                account.token_expiry = datetime.now(timezone.utc) + timedelta(seconds=int(token_data["expires_in"]))
            db.session.commit()
            return {"ok": True, "access_token": token_data["access_token"]}
        except requests.RequestException as exc:
            return {"ok": False, "error": str(exc)}

    def test_connection(self, user_id: int) -> Dict[str, Any]:
        return {"ok": True}

    def check_inbox_upload_status(self, user_id: int, publish_id: str) -> Dict[str, Any]:
        """Refresh the TikTok inbox upload state without initiating another upload."""
        account = ConnectedAccount.query.filter_by(user_id=user_id, provider="tiktok").first()
        if not account or not account.encrypted_access_token:
            return {"ok": False, "error": "TikTok is not connected."}
        access_token = decrypt_token(account.encrypted_access_token)
        expiry = account.token_expiry
        if expiry and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if account.encrypted_refresh_token and (not expiry or expiry <= datetime.now(timezone.utc)):
            refreshed = self.refresh(user_id)
            if not refreshed.get("ok"):
                return refreshed
            access_token = refreshed["access_token"]
        try:
            response = requests.post(
                "https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json; charset=UTF-8"},
                json={"publish_id": publish_id},
                timeout=20,
            )
            payload = response.json()
            error = payload.get("error", {})
            if response.status_code != 200 or error.get("code") not in (None, "ok"):
                return {"ok": False, "error": error.get("message") or response.text[:400]}
            data = payload.get("data", {})
            status = data.get("status")
            if status == "FAILED":
                return {"ok": False, "status": "failed", "error": data.get("fail_reason") or "TikTok rejected the upload."}
            if status in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
                return {"ok": True, "status": "uploaded_to_inbox", "message": "Video is available in TikTok inbox. Finish editing and publishing in TikTok."}
            return {"ok": True, "status": "processing", "message": "TikTok is still processing the video. Check again shortly."}
        except (requests.RequestException, ValueError) as exc:
            return {"ok": False, "error": f"Could not check TikTok upload status: {exc}"}

    def publish(self, user_id: int, content: Any, preferences: Any = None) -> Dict[str, Any]:
        """Upload a reviewed video to the creator's TikTok inbox for final editing/posting."""
        account = ConnectedAccount.query.filter_by(user_id=user_id, provider="tiktok").first()
        if not account or not account.encrypted_access_token:
            return {"ok": False, "error": "TikTok is not connected. Connect the account first."}

        access_token = decrypt_token(account.encrypted_access_token)
        expiry = account.token_expiry
        if expiry and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if account.encrypted_refresh_token and (not expiry or expiry <= datetime.now(timezone.utc)):
            refreshed = self.refresh(user_id)
            if not refreshed.get("ok"):
                return refreshed
            access_token = refreshed["access_token"]

        # SocialPost uses media_url. Keep legacy aliases for other callers.
        video_url = (
            getattr(content, "media_url", None)
            or getattr(content, "file_url", None)
            or getattr(content, "video_url", None)
        )
        if not video_url:
            return {"ok": False, "error": "TikTok requires a stored video URL."}

        temp_path = None
        try:
            with requests.get(video_url, stream=True, timeout=(15, 180)) as response:
                response.raise_for_status()
                with tempfile.NamedTemporaryFile(delete=False, suffix=".mp4") as video_file:
                    temp_path = video_file.name
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            video_file.write(chunk)

            video_size = os.path.getsize(temp_path)
            if video_size <= 0:
                return {"ok": False, "error": "TikTok video download was empty."}

            # TikTok inbox upload uses video.upload and does not publish directly.
            chunk_size = video_size if video_size <= 5 * 1024 * 1024 else 10 * 1024 * 1024
            total_chunk_count = math.ceil(video_size / chunk_size)
            init_response = requests.post(
                "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
                json={
                    "source_info": {
                        "source": "FILE_UPLOAD",
                        "video_size": video_size,
                        "chunk_size": chunk_size,
                        "total_chunk_count": total_chunk_count,
                    }
                },
                timeout=30,
            )
            try:
                init_data = init_response.json()
            except ValueError:
                init_data = {}
            init_error = init_data.get("error", {}) if isinstance(init_data, dict) else {}
            data = init_data.get("data", {}) if isinstance(init_data, dict) else {}
            if init_response.status_code != 200 or init_error.get("code") not in (None, "ok"):
                message = init_error.get("message") or init_response.text[:500]
                if init_error.get("code") == "scope_not_authorized":
                    message = "TikTok permission video.upload is missing. Reconnect TikTok and approve the video upload permission."
                return {"ok": False, "error": f"TikTok inbox upload initialization failed: {message}"}

            upload_url = data.get("upload_url")
            publish_id = data.get("publish_id")
            if not upload_url or not publish_id:
                return {"ok": False, "error": "TikTok did not return an upload URL and publish ID."}

            with open(temp_path, "rb") as video_file:
                for chunk_number in range(total_chunk_count):
                    first_byte = chunk_number * chunk_size
                    chunk = video_file.read(chunk_size)
                    if not chunk:
                        return {"ok": False, "error": "TikTok upload stopped before all video bytes were sent."}
                    last_byte = first_byte + len(chunk) - 1
                    upload_response = requests.put(
                        upload_url,
                        headers={
                            "Content-Type": "video/mp4",
                            "Content-Length": str(len(chunk)),
                            "Content-Range": f"bytes {first_byte}-{last_byte}/{video_size}",
                        },
                        data=chunk,
                        timeout=180,
                    )
                    if upload_response.status_code not in (200, 201, 206):
                        return {
                            "ok": False,
                            "error": f"TikTok video transfer failed ({upload_response.status_code}): {upload_response.text[:400]}",
                        }

            # Confirm TikTok accepted the upload action. It is not a published post.
            status_response = requests.post(
                "https://open.tiktokapis.com/v2/post/publish/status/fetch/",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
                json={"publish_id": publish_id},
                timeout=20,
            )
            try:
                status_data = status_response.json()
            except ValueError:
                status_data = {}
            status_error = status_data.get("error", {}) if isinstance(status_data, dict) else {}
            status = (status_data.get("data", {}) or {}).get("status")
            if status_response.status_code != 200 or status_error.get("code") not in (None, "ok"):
                # Keep the publish ID so the user can investigate/reconcile instead of retrying blindly.
                return {
                    "ok": True,
                    "post_id": publish_id,
                    "status": "processing",
                    "message": "TikTok accepted the upload. Processing status is not confirmed yet; check the TikTok inbox before retrying.",
                }
            if status == "FAILED":
                return {
                    "ok": False,
                    "error": f"TikTok rejected the uploaded video: {(status_data.get('data') or {}).get('fail_reason', 'unknown reason')}",
                }
            if status not in ("SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"):
                return {
                    "ok": True,
                    "post_id": publish_id,
                    "status": "processing",
                    "message": "TikTok is still processing the upload. Check the TikTok inbox shortly; this is not published yet.",
                }

            return {
                "ok": True,
                "post_id": publish_id,
                "status": "uploaded_to_inbox",
                "message": "Video delivered to TikTok inbox. Open TikTok notifications/inbox to edit and publish it.",
            }
        except requests.RequestException as exc:
            return {"ok": False, "error": f"TikTok inbox upload failed: {exc}"}
        finally:
            if temp_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
