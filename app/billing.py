"""Accounts, free-trial quota, and Paystack billing for the hosted Max Clipper app.

All secret keys are read from environment variables. Nothing in this file is
safe to expose in the browser, and no secret is stored in the repository.
"""
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, HTMLResponse

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
SUPABASE_PUBLISHABLE_KEY = os.getenv("SUPABASE_PUBLISHABLE_KEY", "")
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "")
PAYSTACK_PUBLIC_KEY = os.getenv("PAYSTACK_PUBLIC_KEY", "")
PAYSTACK_PLAN_CODE = os.getenv("PAYSTACK_PLAN_CODE", "")
PUBLIC_APP_URL = os.getenv("PUBLIC_APP_URL", "http://localhost:3000").rstrip("/")

FREE_JOBS = 2
PRICE_NAIRA = 5000
AMOUNT_KOBO = PRICE_NAIRA * 100
MONTH = timedelta(days=30)
CLIPS_BUCKET = os.getenv("CLIPS_BUCKET", "clips").strip() or "clips"
SIGNED_URL_TTL = 7 * 24 * 3600

AUTH_EXEMPT_PATHS = {
    "/api/health",
    "/api/billing/webhook",
    "/api/billing/config",
    "/api/billing/callback",
    "/api/publish/youtube/callback",
    "/api/auth/signup",
    "/api/auth/login",
}

billing_router = APIRouter()


# ---------------- Supabase helpers ----------------

def _sb_headers(service: bool = True):
    key = SUPABASE_SERVICE_KEY if service else SUPABASE_PUBLISHABLE_KEY
    return {"apikey": key, "Authorization": "Bearer " + key}


def sb_get(path: str, service: bool = True, token: str = ""):
    headers = _sb_headers(service)
    if token:
        headers["Authorization"] = "Bearer " + token
    r = requests.get(SUPABASE_URL + path, headers=headers, timeout=20)
    return r.status_code, r.json() if r.content else []


def sb_post(path: str, payload: dict, service: bool = True, prefer: str = "return=representation"):
    headers = _sb_headers(service)
    headers["Content-Type"] = "application/json"
    headers["Prefer"] = prefer
    r = requests.post(SUPABASE_URL + path, headers=headers, json=payload, timeout=20)
    return r.status_code, r.json() if r.content else None


def sb_patch(path: str, payload: dict):
    headers = _sb_headers()
    headers["Content-Type"] = "application/json"
    headers["Prefer"] = "return=representation"
    r = requests.patch(SUPABASE_URL + path, headers=headers, json=payload, timeout=20)
    return r.status_code, r.json() if r.content else None


def sb_delete(path: str):
    r = requests.delete(SUPABASE_URL + path, headers=_sb_headers(), timeout=20)
    return r.status_code


def verify_token(token: str):
    if not token or not SUPABASE_URL:
        return None
    status, data = sb_get("/auth/v1/user", service=False, token=token)
    if status == 200 and isinstance(data, dict) and data.get("id"):
        return data
    return None


def ensure_profile(user: dict):
    uid = user["id"]
    status, rows = sb_get("/rest/v1/profiles?id=eq." + uid + "&select=*")
    if status == 200 and rows:
        return rows[0]
    sb_post("/rest/v1/profiles", {
        "id": uid,
        "email": user.get("email", ""),
        "plan": "free",
        "credits": 0,
    })
    return {"id": uid, "email": user.get("email", ""), "plan": "free", "credits": 0}


def track_event(user_id: str, event_type: str, metadata: dict = None):
    sb_post("/rest/v1/events", {
        "user_id": user_id,
        "event_type": event_type,
        "metadata": metadata or {},
    }, prefer="return=minimal")


def create_event(user_id: str, event_type: str, metadata: dict = None):
    """Insert an event and return the created row, for private job queues."""
    status, rows = sb_post("/rest/v1/events", {
        "user_id": user_id,
        "event_type": event_type,
        "metadata": metadata or {},
    })
    if status in (200, 201) and isinstance(rows, list) and rows:
        return rows[0]
    return None


def job_count(user_id: str) -> int:
    # Only successfully rendered clips count. Failed YouTube jobs are never
    # charged to the user's free trial or paid quota.
    status, rows = sb_get(
        "/rest/v1/events?select=id&user_id=eq." + user_id +
        "&event_type=eq.job_completed&limit=1000"
    )
    return len(rows) if status == 200 else 0


def _remote_task_rows(task_id: str = "", user_id: str = ""):
    path = "/rest/v1/events?select=id,event_type,metadata,created_at&order=created_at.asc&limit=1000"
    if user_id:
        path += "&user_id=eq." + quote(str(user_id))
    if task_id:
        path += "&metadata->>task_id=eq." + quote(str(task_id))
    path += "&or=(event_type.eq.url_job_queued,event_type.eq.url_job_status,event_type.eq.url_job_cancel)"
    status, rows = sb_get(path)
    return rows if status == 200 else []


def format_remote_state(metadata: dict) -> dict:
    """Turn a worker status event into the shape the app's poller expects."""
    meta = dict(metadata or {})
    clips = []
    for clip in meta.get("clips") or []:
        item = dict(clip)
        storage_path = item.pop("storage_path", "")
        if storage_path:
            signed = sign_storage_path(storage_path)
            if signed:
                item["download_url"] = signed
        clips.append(item)
    meta["clips"] = clips
    meta.setdefault("progress", 0)
    meta.setdefault("message", "")
    meta.setdefault("stage", "processing")
    meta.setdefault("error", "")
    meta["heartbeat"] = time.time()
    meta["remote"] = True
    return meta


def latest_remote_status(task_id: str, user_id: str = ""):
    rows = [
        row for row in _remote_task_rows(task_id, user_id)
        if row.get("event_type") == "url_job_status"
    ]
    if not rows:
        return None
    return format_remote_state(rows[-1].get("metadata") or {})


def remote_tasks_for_user(user_id: str):
    by_task = {}
    for row in _remote_task_rows(user_id=user_id):
        meta = row.get("metadata") or {}
        task_id = meta.get("task_id")
        if not task_id:
            continue
        state = by_task.setdefault(task_id, {
            "task_id": task_id,
            "status": "queued",
            "progress": 0,
            "message": "Queued for processing",
            "clips": [],
            "error": None,
            "created_at": row.get("created_at"),
            "remote": True,
        })
        if row.get("event_type") == "url_job_status":
            state.update(format_remote_state(meta))
        elif row.get("event_type") == "url_job_cancel":
            state.update({"status": "cancelled", "message": "Cancelled by user."})
    return list(by_task.values())


def find_active_remote_job(user_id: str, url: str):
    """Return the task id of an active queued URL job for the same link."""
    status, rows = sb_get(
        "/rest/v1/events?select=id,metadata&user_id=eq." + quote(str(user_id)) +
        "&event_type=eq.url_job_queued&order=created_at.desc&limit=50"
    )
    if status != 200:
        return ""
    for row in rows:
        meta = row.get("metadata") or {}
        payload = meta.get("payload") or {}
        if payload.get("url") != url:
            continue
        task_id = meta.get("task_id", "")
        latest = latest_remote_status(task_id, user_id)
        if not latest or latest.get("status") not in ("completed", "failed", "cancelled", "interrupted"):
            return task_id
    return ""


def sign_storage_path(path: str, expires_in: int = SIGNED_URL_TTL) -> str:
    """Create a time-limited public URL for a private clip in Supabase Storage."""
    if not path:
        return ""
    clean = str(path).lstrip("/")
    status, data = sb_post(
        f"/storage/v1/object/sign/{CLIPS_BUCKET}/{clean}",
        {"expiresIn": expires_in},
    )
    if status != 200 or not data:
        return ""
    signed = data.get("signedURL") if isinstance(data, dict) else ""
    if not signed and isinstance(data, list) and data:
        signed = data[0].get("signedURL", "")
    if not signed:
        return ""
    if signed.startswith("/"):
        return SUPABASE_URL + "/storage/v1" + signed
    return signed


def paid_until(user_id: str):
    status, rows = sb_get(
        "/rest/v1/payments?select=status,created_at&user_id=eq." + user_id +
        "&order=created_at.desc&limit=1"
    )
    if status != 200 or not rows:
        return None
    row = rows[0]
    if row.get("status") != "paid":
        return None
    try:
        created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created + MONTH
    except Exception:
        return None


def is_admin_email(email: str) -> bool:
    """Admins listed in Supabase get unlimited free access to the tool."""
    if not email:
        return False
    status, rows = sb_get(
        "/rest/v1/admin_emails?select=email&email=eq." + quote(str(email).strip().lower())
    )
    return status == 200 and bool(rows)


def access_info(user: dict, profile: dict):
    used = job_count(user["id"])
    if is_admin_email(user.get("email", "")):
        return True, "admin", None, used
    until = paid_until(user["id"])
    if until and until > datetime.now(timezone.utc):
        return True, "pro", until.isoformat(), used
    if used < FREE_JOBS:
        return True, "free", None, used
    return False, "free", None, used


def check_access(user: dict, profile: dict):
    allowed, plan, until, used = access_info(user, profile)
    if allowed:
        return True, ""
    return False, "You have used your 2 free jobs. Upgrade to Pro for ₦5,000/month to keep making clips."


# ---------------- Paystack helpers ----------------

def _paystack(path: str, payload: dict = None, method: str = "POST"):
    if not PAYSTACK_SECRET_KEY:
        return 503, {"message": "Payments are not configured yet."}
    headers = {
        "Authorization": "Bearer " + PAYSTACK_SECRET_KEY,
        "Content-Type": "application/json",
    }
    url = "https://api.paystack.co/" + path
    r = requests.request(method, url, headers=headers, json=payload, timeout=30)
    return r.status_code, r.json() if r.content else {}


def _record_payment(user_id, reference, amount, status, plan="pro_monthly"):
    sb_post("/rest/v1/payments", {
        "user_id": user_id,
        "reference": reference,
        "amount": amount / 100 if amount else PRICE_NAIRA,
        "currency": "NGN",
        "status": status,
        "plan": plan,
    })
    sb_patch("/rest/v1/profiles?id=eq." + user_id, {
        "plan": "pro" if status == "paid" else "free",
    })
    track_event(user_id, "payment", {"status": status, "reference": reference})


def _create_subscription(email, user_id, authorization_code):
    if not PAYSTACK_PLAN_CODE:
        return 503, {"message": "Subscription plan is not configured yet."}
    start = (datetime.now(timezone.utc) + MONTH).strftime("%Y-%m-%d")
    return _paystack("subscription", {
        "customer": email,
        "plan": PAYSTACK_PLAN_CODE,
        "authorization": authorization_code,
        "start_date": start,
        "metadata": {"user_id": user_id},
    })


# ---------------- Account endpoints ----------------

def _token_for(email: str, password: str):
    if not SUPABASE_URL:
        return 503, {"message": "Accounts are not configured yet."}
    r = requests.post(
        SUPABASE_URL + "/auth/v1/token?grant_type=password",
        headers=_sb_headers(service=False),
        json={"email": email, "password": password},
        timeout=20,
    )
    return r.status_code, r.json() if r.content else {}


@billing_router.post("/api/auth/signup")
async def auth_signup(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "Bad request"}, status_code=400)
    email = str(body.get("email", "")).strip().lower()
    password = str(body.get("password", ""))
    if not email or "@" not in email or len(password) < 6:
        return JSONResponse({"detail": "Enter a valid email and a password of at least 6 characters."}, status_code=400)

    headers = _sb_headers()
    headers["Content-Type"] = "application/json"
    r = requests.post(
        SUPABASE_URL + "/auth/v1/admin/users",
        headers=headers,
        json={"email": email, "password": password, "email_confirm": True},
        timeout=30,
    )
    if r.status_code >= 400:
        payload = r.json() if r.content else {}
        msg = payload.get("msg") or payload.get("message") or "Could not create that account."
        return JSONResponse({"detail": msg}, status_code=r.status_code)

    status, token_data = _token_for(email, password)
    if status != 200:
        return JSONResponse({"access_token": "", "email": email, "needs_login": True})
    return {"access_token": token_data.get("access_token", ""), "email": email}


@billing_router.post("/api/auth/login")
async def auth_login(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "Bad request"}, status_code=400)
    status, data = _token_for(str(body.get("email", "")).strip().lower(), str(body.get("password", "")))
    if status != 200:
        return JSONResponse({"detail": "Incorrect email or password."}, status_code=401)
    return {"access_token": data.get("access_token", ""), "email": data.get("user", {}).get("email", "")}


# ---------------- Public config / status ----------------

@billing_router.get("/api/billing/config")
async def billing_config():
    return {
        "price_naira": PRICE_NAIRA,
        "free_jobs": FREE_JOBS,
        "paystack_public_key": PAYSTACK_PUBLIC_KEY,
        "payments_ready": bool(PAYSTACK_SECRET_KEY),
        "subscriptions_ready": bool(PAYSTACK_PLAN_CODE),
    }


@billing_router.get("/api/billing/status")
async def billing_status(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        return JSONResponse({"detail": "Please sign in."}, status_code=401)
    allowed, plan, until, used = access_info(user, getattr(request.state, "profile", {}))
    return {
        "plan": plan,
        "jobs_used": used,
        "free_jobs": FREE_JOBS,
        "paid_until": until,
        "access": allowed,
    }


@billing_router.post("/api/billing/track")
async def billing_track(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        return JSONResponse({"detail": "Please sign in."}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    track_event(user["id"], str(body.get("event", "page_view"))[:40], body.get("metadata") or {})
    return {"success": True}


@billing_router.post("/api/billing/checkout")
async def billing_checkout(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        return JSONResponse({"detail": "Please sign in."}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    mode = body.get("mode", "once")
    email = user.get("email", "")

    if mode == "subscribe" and body.get("authorization_code"):
        status, data = _create_subscription(email, user["id"], body["authorization_code"])
        if status >= 400:
            return JSONResponse(data, status_code=status)
        return {"success": True, "subscription": True, "data": data}

    purpose = "subscription_auth" if mode == "subscribe" else "monthly_access"
    status, data = _paystack("transaction/initialize", {
        "email": email,
        "amount": AMOUNT_KOBO,
        "currency": "NGN",
        "callback_url": PUBLIC_APP_URL + "/billing/callback",
        "metadata": {"user_id": user["id"], "purpose": purpose},
    })
    if status >= 400:
        return JSONResponse(data, status_code=status)
    return {"success": True, "authorization_url": data.get("data", {}).get("authorization_url")}


@billing_router.get("/api/billing/verify")
async def billing_verify(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        return JSONResponse({"detail": "Please sign in."}, status_code=401)
    reference = request.query_params.get("reference", "").strip()
    if not reference:
        return JSONResponse({"detail": "Missing payment reference."}, status_code=400)

    status, existing = sb_get(
        "/rest/v1/payments?select=id&reference=eq." + quote(reference)
    )
    if status == 200 and existing:
        return {"success": True, "already_recorded": True}

    status, data = _paystack("transaction/verify/" + quote(reference), method="GET")
    tx = data.get("data") or {}
    if status >= 400 or tx.get("status") != "success":
        return JSONResponse({"detail": "Payment is not confirmed yet."}, status_code=400)
    if int(tx.get("amount", 0) or 0) < AMOUNT_KOBO:
        return JSONResponse({"detail": "Payment amount does not match the Pro plan."}, status_code=400)

    meta = tx.get("metadata") or {}
    if meta.get("user_id") and meta.get("user_id") != user["id"]:
        return JSONResponse({"detail": "This payment belongs to another account."}, status_code=403)

    _record_payment(user["id"], tx.get("reference", reference), tx.get("amount", AMOUNT_KOBO), "paid")
    if meta.get("purpose") == "subscription_auth":
        auth_code = (tx.get("authorization") or {}).get("authorization_code", "")
        if auth_code:
            _create_subscription(tx.get("email", ""), user["id"], auth_code)
    return {"success": True, "plan": "pro"}


@billing_router.post("/api/billing/webhook")
async def billing_webhook(request: Request):
    if not PAYSTACK_SECRET_KEY:
        return JSONResponse({"detail": "Payments are not configured yet."}, status_code=503)
    raw = await request.body()
    signature = request.headers.get("x-paystack-signature", "")
    expected = hmac.new(PAYSTACK_SECRET_KEY.encode(), raw, hashlib.sha512).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return JSONResponse({"detail": "Invalid signature"}, status_code=401)
    try:
        event = json.loads(raw)
    except Exception:
        return JSONResponse({"detail": "Bad payload"}, status_code=400)

    kind = event.get("event")
    data = event.get("data") or {}
    metadata = data.get("metadata") or {}
    user_id = metadata.get("user_id") or ""

    if kind == "charge.success" and user_id:
        amount = data.get("amount")
        reference = data.get("reference", "")
        auth_code = (data.get("authorization") or {}).get("authorization_code", "")
        _record_payment(user_id, reference, amount, "paid")
        if metadata.get("purpose") == "subscription_auth" and auth_code:
            _create_subscription(data.get("email", ""), user_id, auth_code)
    elif kind in ("subscription.renewed", "invoice.success") and user_id:
        _record_payment(user_id, data.get("reference", "renewal"), AMOUNT_KOBO, "paid")
    elif kind in ("subscription.expired", "subscription.cancelled", "invoice.payment_failed") and user_id:
        _record_payment(user_id, data.get("reference", "expired"), 0, "expired")

    return {"success": True}


@billing_router.get("/billing/callback", response_class=HTMLResponse)
async def billing_callback():
    return """<!doctype html><html><head><meta charset="utf-8">
    <title>Payment received - Max Clipper</title>
    <style>body{background:#0b0d12;color:#eef1f7;font:16px system-ui;display:grid;
    place-items:center;min-height:100vh;text-align:center}a{color:#21d4c2}</style></head>
    <body><div><h1>Payment received</h1>
    <p id="msg">Confirming your payment...</p>
    <p><a href="/app">Click here if you are not redirected</a></p></div>
    <script>
    (function(){
      var msg=document.getElementById('msg');
      var ref=new URLSearchParams(location.search).get('reference');
      var token=localStorage.getItem('mc_token');
      if(!ref||!token){setTimeout(function(){location.replace('/app')},2000);return;}
      fetch('/api/billing/verify?reference='+encodeURIComponent(ref),
        {headers:{Authorization:'Bearer '+token}})
        .then(function(r){return r.json().then(function(d){return {ok:r.ok,data:d}})})
        .then(function(x){
          msg.textContent=x.ok?'Payment confirmed. Unlocking Pro...':'Still confirming. Check back in a few seconds.';
          setTimeout(function(){location.replace('/app')},x.ok?1200:3500);
        })
        .catch(function(){setTimeout(function(){location.replace('/app')},2500)});
    })();
    </script></body></html>"""
