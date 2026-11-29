#!/usr/bin/env python3
"""Private URL-job worker for Max Clipper.

Render queues YouTube jobs in Supabase. This worker runs on the owner's
computer, where the existing yt-dlp/cookie setup already works, renders the
clips, uploads them to private Supabase Storage, and writes status events
back so the hosted app can show progress and signed download links.

No secrets are stored in this file. They are read from the private secrets
file or the process environment.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parents[1]
SECRETS_FILE = Path(os.getenv("MAXCLIPPER_SECRETS", "/home/comrade/.maxclipper/secrets.env"))


def load_secrets() -> None:
    if not SECRETS_FILE.exists():
        return
    for line in SECRETS_FILE.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


load_secrets()
os.environ.setdefault("YOUTUBE_COOKIES_FILE", "/home/comrade/.maxclipper/youtube-cookies.txt")
sys.path.insert(0, str(REPO_ROOT))

import requests  # noqa: E402

from app.main import (  # noqa: E402
    ProcessRequest,
    clear_cancel_hook,
    register_cancel_hook,
    run_processing_pipeline,
    tasks_state,
)
from app.config import YOUTUBE_COOKIES_PATH  # noqa: E402

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
BUCKET = os.getenv("CLIPS_BUCKET", "clips").strip() or "clips"
POLL_SECONDS = max(2, int(os.getenv("WORKER_POLL_SECONDS", "5")))
CLIP_TTL_DAYS = max(1, int(os.getenv("WORKER_CLIP_TTL_DAYS", "7")))
CLAIM_TTL_SECONDS = 90
STATUS_FRESH_SECONDS = 180
MAX_UPLOAD_BYTES = 40 * 1024 * 1024
WORKER_INDEX = os.getenv("MAXCLIPPER_WORKER_INDEX", "0")
WORKER_LOG = Path(os.getenv("MAXCLIPPER_WORKER_LOG", "/home/comrade/.maxclipper/worker.log"))
TERMINAL = ("completed", "failed", "cancelled", "interrupted")

_last_posted: dict[str, tuple] = {}
_cleanup_at = 0.0
_forced_cancels: set[str] = set()
_cancel_watch_stop = threading.Event()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_time(value: str):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def headers() -> dict:
    return {
        "apikey": SERVICE_KEY,
        "Authorization": "Bearer " + SERVICE_KEY,
        "Content-Type": "application/json",
    }


def sb_get(path: str):
    r = requests.get(SUPABASE_URL + path, headers=headers(), timeout=30)
    return r.status_code, r.json() if r.content else []


def sb_post(path: str, payload: dict):
    r = requests.post(
        SUPABASE_URL + path,
        headers={**headers(), "Prefer": "return=representation"},
        json=payload,
        timeout=60,
    )
    return r.status_code, r.json() if r.content else None


def sb_patch(path: str, payload: dict):
    r = requests.patch(
        SUPABASE_URL + path,
        headers={**headers(), "Prefer": "return=representation"},
        json=payload,
        timeout=30,
    )
    return r.status_code, r.json() if r.content else None


def sb_delete(path: str):
    r = requests.delete(SUPABASE_URL + path, headers=headers(), timeout=30)
    return r.status_code


def ensure_bucket() -> None:
    status, buckets = sb_get("/storage/v1/bucket")
    names = {b.get("name") for b in buckets} if status == 200 and isinstance(buckets, list) else set()
    if BUCKET in names:
        print(f"[worker] storage bucket ready: {BUCKET}", flush=True)
        return
    status, result = sb_post("/storage/v1/bucket", {"name": BUCKET, "public": False})
    print(f"[worker] storage bucket create: {status}", flush=True)


def queued_jobs():
    status, rows = sb_get(
        "/rest/v1/events?select=id,event_type,metadata,created_at"
        "&event_type=eq.url_job_queued&order=created_at.desc&limit=50"
    )
    if status != 200 or not isinstance(rows, list):
        return []

    jobs = []
    now = datetime.now(timezone.utc)
    for row in rows:
        meta = row.get("metadata") or {}
        task_id = meta.get("task_id")
        user_id = meta.get("user_id")
        if not task_id or not user_id:
            continue

        status_code, states = sb_get(
            "/rest/v1/events?select=id,metadata,created_at&event_type=eq.url_job_status"
            "&metadata->>task_id=eq." + quote(str(task_id)) +
            "&order=created_at.desc&limit=20"
        )
        states = states if status_code == 200 and isinstance(states, list) else []
        seen = [(entry.get("metadata") or {}).get("status") for entry in states]
        if any(s in TERMINAL for s in seen):
            continue

        last_status_at = parse_time(states[0].get("created_at")) if states else None
        status_fresh = bool(
            last_status_at
            and (now - last_status_at).total_seconds() < STATUS_FRESH_SECONDS
        )

        claimed_at = parse_time(meta.get("claimed_at"))
        if claimed_at:
            age = (now - claimed_at).total_seconds()
            if age < CLAIM_TTL_SECONDS or status_fresh:
                continue
            # Claim is stale and the job stopped posting progress. Clear it so
            # another worker can pick it up without waiting ten minutes.
            cleared = dict(meta)
            cleared.pop("claimed_at", None)
            cleared.pop("claimed_by", None)
            sb_patch(
                "/rest/v1/events?id=eq." + str(row.get("id")) +
                "&metadata->>claimed_at=lt." + quote(claimed_at.isoformat(), safe=""),
                {"metadata": cleared},
            )
            meta = cleared
            row = dict(row)
            row["metadata"] = cleared

        jobs.append((row, meta))
    return jobs


def claim_job(row: dict, meta: dict, token: str) -> bool:
    """Claim a job with a unique token that the render child must present."""
    updated = dict(meta)
    updated.pop("requeue", None)
    updated["claimed_at"] = now_iso()
    updated["claimed_by"] = f"{socket.gethostname()}#{WORKER_INDEX}"
    updated["claim_token"] = token
    status, result = sb_patch(
        "/rest/v1/events?id=eq." + str(row.get("id")),
        {"metadata": updated},
    )
    return status in (200, 201) and bool(result)


def cancel_requested(task_id: str) -> bool:
    status, rows = sb_get(
        "/rest/v1/events?select=id&event_type=eq.url_job_cancel"
        "&metadata->>task_id=eq." + quote(str(task_id)) + "&limit=1"
    )
    return status == 200 and bool(rows)


def kill_child_processes() -> None:
    """Stop FFmpeg/yt-dlp children so a cancelled job frees the worker now."""
    try:
        subprocess.run(
            ["pkill", "-TERM", "-P", str(os.getpid())],
            capture_output=True,
            timeout=10,
        )
    except Exception:
        pass


def cancel_watch_loop(task_id: str) -> None:
    while not _cancel_watch_stop.wait(1):
        try:
            if cancel_requested(task_id) or task_id in _forced_cancels:
                _forced_cancels.add(task_id)
                print(f"[worker] cancel detected {task_id}; stopping render", flush=True)
                if task_id in tasks_state:
                    tasks_state[task_id]["status"] = "cancelled"
                    tasks_state[task_id]["message"] = "Cancelled by user."
                kill_child_processes()
                return
        except Exception:
            traceback.print_exc()


def status_signature(state: dict) -> tuple:
    return (
        state.get("status", "queued"),
        int(state.get("progress") or 0),
        str(state.get("message") or "")[:160],
        str(state.get("stage") or "")[:40],
        str(state.get("error") or "")[:160],
        str(state.get("error_code") or "")[:40],
        len(state.get("clips") or []),
    )


def post_status(user_id: str, task_id: str, state: dict, force: bool = False) -> None:
    signature = status_signature(state)
    if not force and _last_posted.get(task_id) == signature:
        return
    payload = {
        "task_id": task_id,
        "user_id": user_id,
        "status": state.get("status", "queued"),
        "progress": int(state.get("progress") or 0),
        "message": str(state.get("message") or "")[:300],
        "stage": str(state.get("stage") or "processing")[:60],
        "error": str(state.get("error") or "")[:300],
        "error_code": str(state.get("error_code") or "")[:60],
        "error_cause": str(state.get("error_cause") or "")[:500],
        "clips": state.get("clips") or [],
        "updated_at": now_iso(),
    }
    status, _ = sb_post("/rest/v1/events", {
        "user_id": user_id,
        "event_type": "url_job_status",
        "metadata": payload,
    })
    if status in (200, 201):
        _last_posted[task_id] = signature


def _shrink_clip_for_upload(source: Path) -> Path | None:
    """Re-encode an oversized clip so Supabase's free 50 MB object cap is safe."""
    target = source.with_name(source.stem + "_upload.mp4")
    cmd = [
        "ffmpeg", "-y", "-nostdin",
        "-i", str(source),
        "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
        "-maxrate", "1200k", "-bufsize", "2400k",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        str(target),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=300)
        if result.returncode == 0 and target.exists() and target.stat().st_size < MAX_UPLOAD_BYTES:
            return target
    except Exception as exc:
        print(f"[worker] clip shrink error {source.name}: {exc}", flush=True)
    target.unlink(missing_ok=True)
    return None


def upload_clips(user_id: str, task_id: str, clips: list) -> list:
    uploaded = []
    for index, clip in enumerate(clips, 1):
        filepath = str(clip.get("filepath") or "")
        if not filepath or not Path(filepath).exists():
            continue
        source = Path(filepath)
        filename = f"clip-{index:02d}{source.suffix or '.mp4'}"
        storage_path = f"url-jobs/{user_id}/{task_id}/{filename}"
        safe_path = quote(storage_path, safe="/")
        content_type = "video/mp4" if source.suffix.lower() in (".mp4", ".mov", ".m4v") else "video/webm"

        upload_source = source
        temp_source = None
        if source.stat().st_size > MAX_UPLOAD_BYTES:
            temp_source = _shrink_clip_for_upload(source)
            if temp_source:
                upload_source = temp_source

        posted = False
        try:
            with upload_source.open("rb") as handle:
                r = requests.post(
                    f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{safe_path}",
                    headers={
                        "apikey": SERVICE_KEY,
                        "Authorization": "Bearer " + SERVICE_KEY,
                        "Content-Type": content_type,
                        "x-upsert": "true",
                        "cache-control": "3600",
                    },
                    data=handle,
                    timeout=(10, 300),
                )
            if r.status_code in (200, 201):
                posted = True
            elif r.status_code == 413 and temp_source is None:
                temp_source = _shrink_clip_for_upload(source)
                if temp_source:
                    with temp_source.open("rb") as handle:
                        r = requests.post(
                            f"{SUPABASE_URL}/storage/v1/object/{BUCKET}/{safe_path}",
                            headers={
                                "apikey": SERVICE_KEY,
                                "Authorization": "Bearer " + SERVICE_KEY,
                                "Content-Type": content_type,
                                "x-upsert": "true",
                                "cache-control": "3600",
                            },
                            data=handle,
                            timeout=(10, 300),
                        )
                    posted = r.status_code in (200, 201)
            if not posted:
                print(f"[worker] clip upload failed {task_id}: {r.status_code} {r.text[:200]}", flush=True)
                continue
        except Exception as exc:
            print(f"[worker] clip upload error {task_id}: {exc}", flush=True)
            continue
        finally:
            if temp_source:
                temp_source.unlink(missing_ok=True)

        item = dict(clip)
        for key in ("filepath", "source_video", "clip_words"):
            item.pop(key, None)
        item["storage_path"] = storage_path
        item["filename"] = filename
        uploaded.append(item)
    return uploaded


def record_completed(user_id: str, task_id: str, clip_count: int) -> None:
    sb_post("/rest/v1/events", {
        "user_id": user_id,
        "event_type": "job_completed",
        "metadata": {"task_id": task_id, "source": "url", "clips": clip_count},
    })


def post_heartbeat() -> None:
    status, _ = sb_post("/rest/v1/events", {
        "event_type": "worker_heartbeat",
        "metadata": {
            "hostname": socket.gethostname(),
            "cookies_ready": bool(YOUTUBE_COOKIES_PATH),
            "bucket": BUCKET,
            "worker_index": WORKER_INDEX,
            "version": "2",
        },
    })
    if status in (200, 201):
        print("[worker] heartbeat sent", flush=True)


def heartbeat_loop() -> None:
    while True:
        try:
            post_heartbeat()
        except Exception:
            traceback.print_exc()
        time.sleep(60)


def process_job(row: dict, meta: dict, already_claimed: bool = False) -> None:
    task_id = str(meta.get("task_id") or "")
    user_id = str(meta.get("user_id") or "")
    payload = meta.get("payload") or {}
    print(f"[worker] claimed {task_id} for user {user_id}", flush=True)
    if not already_claimed:
        token = uuid.uuid4().hex
        if not claim_job(row, meta, token):
            print(f"[worker] could not claim {task_id}; skipping", flush=True)
            return

    try:
        req = ProcessRequest(**payload)
    except Exception as exc:
        post_status(user_id, task_id, {
            "status": "failed",
            "error": "Queued job settings were invalid.",
            "error_cause": str(exc)[:300],
            "clips": [],
        }, force=True)
        return

    base_state = {
        "task_id": task_id,
        "status": "queued",
        "progress": 0,
        "message": "Queued for processing",
        "stage": "processing",
        "clips": [],
        "error": None,
        "heartbeat": time.time(),
    }
    tasks_state[task_id] = base_state

    _forced_cancels.discard(task_id)
    _cancel_watch_stop.clear()
    register_cancel_hook(
        task_id,
        lambda: cancel_requested(task_id) or task_id in _forced_cancels,
    )
    watcher = threading.Thread(
        target=cancel_watch_loop,
        args=(task_id,),
        daemon=True,
        name=f"cancel-watch-{task_id}",
    )
    watcher.start()

    # Do not pass user_id: quota is charged only after clips are uploaded.
    thread = threading.Thread(
        target=run_processing_pipeline,
        args=(task_id, req, ""),
        daemon=True,
        name=f"url-job-{task_id}",
    )
    thread.start()

    while thread.is_alive():
        if cancel_requested(task_id):
            tasks_state[task_id]["status"] = "cancelled"
            tasks_state[task_id]["message"] = "Cancelled by user."
        snapshot = dict(tasks_state.get(task_id, base_state))
        # Never expose "completed" before clips are uploaded and signed by Render.
        if snapshot.get("status") == "completed":
            snapshot["status"] = "processing"
            snapshot["message"] = "Uploading finished clips..."
            snapshot["progress"] = 98
            snapshot["clips"] = []
        post_status(user_id, task_id, snapshot)
        time.sleep(2)

    thread.join()
    _cancel_watch_stop.set()
    clear_cancel_hook(task_id)
    state = dict(tasks_state.get(task_id, base_state))
    cancelled = (
        cancel_requested(task_id)
        or task_id in _forced_cancels
        or state.get("status") == "cancelled"
    )

    if cancelled:
        state.update({
            "status": "cancelled",
            "message": "Cancelled by user.",
            "clips": [],
        })
    elif state.get("status") == "completed":
        state["clips"] = upload_clips(user_id, task_id, state.get("clips") or [])
        if state["clips"]:
            record_completed(user_id, task_id, len(state["clips"]))
        else:
            state.update({
                "status": "failed",
                "message": "Clips were rendered but could not be uploaded.",
                "error": "Clip upload failed.",
                "error_code": "UPLOAD_FAILED",
                "clips": [],
            })

    post_status(user_id, task_id, state, force=True)
    print(f"[worker] finished {task_id}: {state.get('status')}", flush=True)


def cleanup_old_heartbeats() -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    path = (
        "/rest/v1/events?select=id&event_type=eq.worker_heartbeat"
        "&created_at=lt." + quote(cutoff.isoformat(), safe="") + "&limit=1000"
    )
    status, rows = sb_get(path)
    if status != 200 or not isinstance(rows, list):
        return
    removed = 0
    for row in rows:
        if sb_delete("/rest/v1/events?id=eq." + str(row.get("id"))) in (200, 204):
            removed += 1
    if removed:
        print(f"[worker] cleaned {removed} old heartbeats", flush=True)


def cleanup_old_clips() -> None:
    status, files = sb_post(f"/storage/v1/object/list/{BUCKET}", {
        "prefix": "url-jobs/",
        "limit": 1000,
        "offset": 0,
    })
    if status != 200 or not isinstance(files, list):
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=CLIP_TTL_DAYS)
    removed = 0
    for item in files:
        name = item.get("name")
        if not name:
            continue
        stamp = parse_time(item.get("created_at") or item.get("updated_at"))
        if stamp and stamp < cutoff:
            if sb_delete(f"/storage/v1/object/{BUCKET}/{quote(name, safe='/')}") in (200, 204):
                removed += 1
    if removed:
        print(f"[worker] cleaned {removed} old clips", flush=True)


def run_child_job(task_id: str, token: str) -> None:
    """Render one claimed job in an isolated process."""
    status, rows = sb_get(
        "/rest/v1/events?select=id,metadata&event_type=eq.url_job_queued"
        "&metadata->>task_id=eq." + quote(task_id) + "&limit=1"
    )
    if status != 200 or not rows:
        print(f"[worker] child could not find queued row for {task_id}", flush=True)
        return
    row = rows[0]
    meta = row.get("metadata") or {}
    if str(meta.get("claim_token") or "") != token:
        print(f"[worker] child token mismatch for {task_id}; another dispatcher owns it", flush=True)
        return
    process_job(row, meta, already_claimed=True)


def spawn_job_child(task_id: str, token: str) -> None:
    try:
        log = WORKER_LOG.open("a", buffering=1)
        subprocess.Popen(
            [sys.executable, str(SCRIPT_PATH), "--job", task_id, "--token", token],
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        print(f"[worker] started render child for {task_id}", flush=True)
    except Exception:
        traceback.print_exc()


def main() -> None:
    if not SUPABASE_URL or not SERVICE_KEY:
        raise SystemExit("Supabase credentials are missing.")

    # Child mode: one claimed job, isolated from every other render.
    if len(sys.argv) >= 5 and sys.argv[1] == "--job":
        run_child_job(sys.argv[2], sys.argv[4])
        return

    ensure_bucket()
    threading.Thread(target=heartbeat_loop, daemon=True, name="worker-heartbeat").start()
    print(f"[worker] YouTube cookies: {'ready' if YOUTUBE_COOKIES_PATH else 'missing'}", flush=True)
    print(f"[worker] dispatcher polling every {POLL_SECONDS}s", flush=True)
    while True:
        try:
            global _cleanup_at
            if time.time() - _cleanup_at > 3600:
                cleanup_old_clips()
                cleanup_old_heartbeats()
                _cleanup_at = time.time()
            for row, meta in queued_jobs():
                task_id = str(meta.get("task_id") or "")
                if not task_id:
                    continue
                token = uuid.uuid4().hex
                if claim_job(row, meta, token):
                    spawn_job_child(task_id, token)
        except Exception:
            traceback.print_exc()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
