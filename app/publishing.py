"""Pro-only YouTube Shorts publishing for hosted Max Clipper.

YouTube credentials stay encrypted in Supabase. The browser never sees the
refresh token, and the app never writes tokens to the repository or logs.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import quote, urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.billing import (
    SUPABASE_URL,
    SUPABASE_SERVICE_KEY,
    PUBLIC_APP_URL,
    CLIPS_BUCKET,
    access_info,
    sb_get,
    track_event,
)

publishing_router = APIRouter()

YOUTUBE_CLIENT_ID = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
YOUTUBE_CLIENT_SECRET = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
TOKEN_SECRET = os.getenv("PUBLISH_TOKEN_SECRET", "").strip() or SUPABASE_SERVICE_KEY
REDIRECT_URI = PUBLIC_APP_URL.rstrip("/") + "/api/publish/youtube/callback"
OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload "
    "https://www.googleapis.com/auth/youtube.readonly"
)
TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"


class PublishRequest(BaseModel):
    clip: dict
    task_id: str = ""
    privacy: str = "private"


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(TOKEN_SECRET.encode()).digest())
    return Fernet(key)


def _encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def _decrypt(value: str) -> str:
    try:
        return _fernet().decrypt(value.encode()).decode()
    except (InvalidToken, ValueError):
        raise HTTPException(status_code=401, detail="YouTube connection is no longer valid. Please reconnect.")


def youtube_ready() -> bool:
    return bool(YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET)


def _require_pro(request: Request, user: dict):
    profile = getattr(request.state, "profile", {}) or {}
    allowed, plan, _, _ = access_info(user, profile)
    if plan not in ("pro", "admin"):
        raise HTTPException(
            status_code=402,
            detail={
                "code": "PAYWALL",
                "message": "Publishing is a Pro feature. Upgrade to connect and publish to YouTube.",
            },
        )
    return user


def _state_for(user_id: str) -> str:
    payload = _b64e(
        (
            '{"uid":"%s","nonce":"%s","exp":%d}'
            % (user_id, secrets.token_urlsafe(10), int(time.time()) + 600)
        ).encode()
    )
    signature = hmac.new(TOKEN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return payload + "." + signature


def _verify_state(state: str) -> str:
    try:
        payload, signature = state.split(".", 1)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    expected = hmac.new(TOKEN_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    import json

    try:
        data = json.loads(_b64d(payload))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid OAuth state.")
    if int(data.get("exp", 0)) < int(time.time()):
        raise HTTPException(status_code=400, detail="YouTube sign-in expired. Please try again.")
    return str(data.get("uid") or "")


def _user_from_state(request: Request) -> dict:
    user = getattr(request.state, "user", {}) or {}
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in to continue.")
    return _require_pro(request, user)


def _storage_headers():
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": "Bearer " + SUPABASE_SERVICE_KEY,
    }


def _connection_path(user_id: str) -> str:
    return "connections/" + str(user_id) + ".json"


def _connection_row(user_id: str):
    """Read encrypted tokens from private Storage, never from the events feed."""
    path = quote(_connection_path(user_id), safe="/")
    response = requests.get(
        f"{SUPABASE_URL}/storage/v1/object/{CLIPS_BUCKET}/{path}",
        headers=_storage_headers(),
        timeout=20,
    )
    if response.status_code != 200:
        return None
    try:
        meta = response.json()
    except ValueError:
        return None
    return {"metadata": meta if isinstance(meta, dict) else {}}


def _store_connection(user_id: str, payload: dict) -> None:
    path = quote(_connection_path(user_id), safe="/")
    response = requests.post(
        f"{SUPABASE_URL}/storage/v1/object/{CLIPS_BUCKET}/{path}",
        headers={**_storage_headers(), "Content-Type": "application/json", "x-upsert": "true"},
        json=payload,
        timeout=30,
    )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Could not save the YouTube connection.")


def _access_token(user_id: str, force_refresh: bool = False):
    row = _connection_row(user_id)
    if not row:
        raise HTTPException(status_code=400, detail="Connect YouTube from the Menu first.")
    meta = row["metadata"]
    access_token = _decrypt(str(meta.get("access_token") or ""))
    refresh_token = _decrypt(str(meta.get("refresh_token") or ""))
    expires_at = float(meta.get("expires_at") or 0)

    if not force_refresh and expires_at > time.time() + 60:
        return access_token, meta

    response = requests.post(TOKEN_URL, data={
        "client_id": YOUTUBE_CLIENT_ID,
        "client_secret": YOUTUBE_CLIENT_SECRET,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }, timeout=30)
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="YouTube connection expired. Please reconnect.")

    data = response.json()
    access_token = data["access_token"]
    refresh_token = data.get("refresh_token", refresh_token)
    meta["access_token"] = _encrypt(access_token)
    meta["refresh_token"] = _encrypt(refresh_token)
    meta["expires_at"] = time.time() + int(data.get("expires_in", 3600))
    _store_connection(user_id, meta)
    return access_token, meta


@publishing_router.get("/api/publish/config")
def publish_config():
    return {
        "youtube_ready": youtube_ready(),
        "redirect_uri": REDIRECT_URI,
    }


@publishing_router.get("/api/publish/youtube/connect")
def connect_youtube(request: Request):
    user = _user_from_state(request)
    if not youtube_ready():
        raise HTTPException(status_code=503, detail="YouTube publishing is not configured yet.")
    params = {
        "client_id": YOUTUBE_CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": OAUTH_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": _state_for(user["id"]),
    }
    return {"authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)}


@publishing_router.get("/api/publish/youtube/callback", response_class=HTMLResponse)
def youtube_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error or not code:
        return _callback_page(False, "YouTube sign-in was cancelled.")
    user_id = _verify_state(state)
    response = requests.post(TOKEN_URL, data={
        "client_id": YOUTUBE_CLIENT_ID,
        "client_secret": YOUTUBE_CLIENT_SECRET,
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "grant_type": "authorization_code",
    }, timeout=30)
    if response.status_code != 200:
        return _callback_page(False, "Could not complete YouTube sign-in.")

    tokens = response.json()
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        old = _connection_row(user_id)
        if old and old["metadata"].get("refresh_token"):
            refresh_token = _decrypt(str(old["metadata"]["refresh_token"]))
    if not refresh_token:
        return _callback_page(False, "Google did not return a refresh token. Please try again.")

    access_token = tokens["access_token"]
    channel = requests.get(
        CHANNELS_URL,
        params={"part": "snippet", "mine": "true"},
        headers={"Authorization": "Bearer " + access_token},
        timeout=30,
    )
    channel_title = ""
    channel_id = ""
    if channel.status_code == 200:
        items = channel.json().get("items") or []
        if items:
            channel_title = ((items[0].get("snippet") or {}).get("title") or "")[:120]
            channel_id = items[0].get("id", "")

    _store_connection(user_id, {
        "channel_id": channel_id,
        "channel_title": channel_title,
        "access_token": _encrypt(access_token),
        "refresh_token": _encrypt(refresh_token),
        "expires_at": time.time() + int(tokens.get("expires_in", 3600)),
        "scope": tokens.get("scope", OAUTH_SCOPES),
    })
    track_event(user_id, "youtube_connected", {"channel_id": channel_id})
    return _callback_page(True, "YouTube connected. You can close this window.")


def _callback_page(success: bool, message: str) -> HTMLResponse:
    color = "#7ee2a8" if success else "#ff9a9a"
    return HTMLResponse(
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>YouTube connection</title>"
        "<style>body{background:#0b0d12;color:#eef1f7;font:16px system-ui;display:grid;"
        "place-items:center;min-height:100vh;margin:0;padding:24px;text-align:center}"
        ".box{max-width:420px;background:#171b25;border:1px solid #262b38;border-radius:18px;padding:32px}"
        "b{color:%s}</style></head><body><div class='box'><h2>YouTube</h2><p><b>%s</b></p>"
        "<p>You can return to Max Clipper.</p></div></body></html>" % (color, message)
    )


@publishing_router.get("/api/publish/youtube/status")
def youtube_status(request: Request):
    user = _user_from_state(request)
    row = _connection_row(user["id"])
    if not row:
        return {"connected": False, "youtube_ready": youtube_ready()}
    meta = row["metadata"]
    return {
        "connected": True,
        "youtube_ready": youtube_ready(),
        "channel_id": meta.get("channel_id", ""),
        "channel_title": meta.get("channel_title", ""),
        "privacy_default": "private",
    }


@publishing_router.post("/api/publish/youtube/disconnect")
def youtube_disconnect(request: Request):
    user = _user_from_state(request)
    path = quote(_connection_path(user["id"]), safe="/")
    requests.delete(
        f"{SUPABASE_URL}/storage/v1/object/{CLIPS_BUCKET}/{path}",
        headers=_storage_headers(),
        timeout=20,
    )
    track_event(user["id"], "youtube_disconnected", {})
    return {"success": True}


def _validate_completed_task(user_id: str, task_id: str) -> None:
    """Only publish clips that belong to a completed job for this user."""
    if not task_id:
        raise HTTPException(status_code=400, detail="Missing job reference.")
    status, rows = sb_get(
        "/rest/v1/events?select=id&user_id=eq." + quote(str(user_id)) +
        "&event_type=eq.job_completed&metadata->>task_id=eq." + quote(str(task_id)) +
        "&limit=1"
    )
    if status != 200 or not rows:
        raise HTTPException(status_code=403, detail="That job does not belong to this account.")


def _clip_bytes(clip: dict) -> tuple:
    url = str(clip.get("download_url") or clip.get("filepath") or "")
    if not url:
        raise HTTPException(status_code=400, detail="This clip has no playable file.")
    if url.startswith("/"):
        url = PUBLIC_APP_URL + url
    allowed = (PUBLIC_APP_URL, SUPABASE_URL)
    if not any(url.startswith(prefix) for prefix in allowed if prefix):
        raise HTTPException(status_code=400, detail="That clip file is not available for publishing.")
    response = requests.get(url, timeout=(10, 180))
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Could not download the clip for publishing.")
    filename = str(clip.get("filename") or "maxclipper-short.mp4")
    if not filename.lower().endswith((".mp4", ".mov", ".m4v", ".webm")):
        filename += ".mp4"
    content_type = response.headers.get("Content-Type") or "video/mp4"
    return filename, response.content, content_type


def _upload_to_youtube(access_token: str, filename: str, content: bytes, content_type: str,
                       title: str, description: str, privacy: str):
    metadata = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": ["shorts", "maxclipper"],
            "categoryId": "22",
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
            "embeddable": True,
        },
    }
    start = requests.post(
        UPLOAD_URL,
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": "Bearer " + access_token,
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": content_type,
            "X-Upload-Content-Length": str(len(content)),
        },
        json=metadata,
        timeout=60,
    )
    if start.status_code >= 400:
        return start.status_code, start.text[:500]
    location = start.headers.get("Location") or start.headers.get("location")
    if not location:
        return 502, "YouTube did not return an upload session."
    upload = requests.put(
        location,
        headers={"Content-Type": content_type, "Content-Length": str(len(content))},
        data=content,
        timeout=(15, 300),
    )
    if upload.status_code >= 400:
        return upload.status_code, upload.text[:500]
    return upload.status_code, upload.json()


@publishing_router.post("/api/publish/youtube")
def publish_to_youtube(request: Request, body: PublishRequest):
    user = _user_from_state(request)
    if not youtube_ready():
        raise HTTPException(status_code=503, detail="YouTube publishing is not configured yet.")
    privacy = body.privacy if body.privacy in ("private", "unlisted", "public") else "private"
    _validate_completed_task(user["id"], body.task_id)
    filename, content, content_type = _clip_bytes(body.clip)

    headline = str(body.clip.get("headline") or body.clip.get("title") or "My Short").strip()
    title = headline[:90]
    if "#shorts" not in title.lower():
        title = (title + " #Shorts")[:100]
    description = (headline + "\n\nCreated with Max Clipper.")[:5000]

    access_token, _ = _access_token(user["id"])
    status, data = _upload_to_youtube(
        access_token, filename, content, content_type, title, description, privacy
    )
    if status == 401:
        access_token, _ = _access_token(user["id"], force_refresh=True)
        status, data = _upload_to_youtube(
            access_token, filename, content, content_type, title, description, privacy
        )
    if status >= 400:
        raise HTTPException(status_code=502, detail="YouTube upload failed. Please try again.")

    video_id = data.get("id", "") if isinstance(data, dict) else ""
    track_event(user["id"], "publish_completed", {
        "platform": "youtube",
        "task_id": body.task_id,
        "video_id": video_id,
        "privacy": privacy,
    })
    return {
        "success": True,
        "video_id": video_id,
        "video_url": "https://youtu.be/" + video_id if video_id else "",
        "privacy": privacy,
    }
