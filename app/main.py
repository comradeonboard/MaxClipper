import os
import shutil
import uuid
import signal
import threading
import traceback
import asyncio
import logging
import time
from typing import Dict, Any, Optional, List
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.config import (
    BASE_DIR, OUTPUTS_DIR, CLIPS_DIR, DOWNLOADS_DIR, STATIC_DIR,
    YOUTUBE_COOKIES_PATH, youtube_cookie_args, youtube_pot_args,
)
from app.downloader import save_uploaded_file
from app.transcriber import transcribe_audio
from app.viral_detector import detect_viral_clips
from app.video_engine import render_clip
from app.clip_editor import adjust_and_reexport_clip
from app.publishing import publishing_router
from app.billing import (
    billing_router, verify_token, ensure_profile, check_access,
    track_event, create_event, sb_get, latest_remote_status,
    remote_tasks_for_user, find_active_remote_job,
    AUTH_EXEMPT_PATHS, is_admin_email,
)

REMOTE_URL_WORKER = os.getenv("REMOTE_URL_WORKER", "") == "1"

app = FastAPI(
    title="Max Clipper",
    description="Free, local-first desktop app that turns YouTube/Twitch links into ready-to-post vertical Shorts with a CapCut-style editor.",
    version="7.1.0"
)

app.include_router(billing_router)
app.include_router(publishing_router)

# Enable CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def account_and_quota_middleware(request, call_next):
    """Require a Supabase login and enforce the 2 free job trial."""
    path = request.url.path
    if path.startswith("/api/") and path not in AUTH_EXEMPT_PATHS:
        auth = request.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        user = verify_token(token) if token else None
        if not user:
            return JSONResponse({"detail": "Please sign in to continue."}, status_code=401)
        profile = ensure_profile(user)
        request.state.user = user
        request.state.profile = profile

        if path in ("/api/process", "/api/upload"):
            allowed, reason = check_access(user, profile)
            if not allowed:
                return JSONResponse(
                    {"detail": {"code": "PAYWALL", "message": reason}},
                    status_code=402,
                )
            track_event(user["id"], "job_started", {"path": path})
    return await call_next(request)


@app.get("/login", response_class=FileResponse)
def serve_login():
    """Sign in / create account page."""
    return FileResponse(STATIC_DIR / "login.html")


@app.get("/admin", response_class=FileResponse)
def serve_admin():
    """Owner-only analytics dashboard."""
    return FileResponse(STATIC_DIR / "landing" / "admin.html")


@app.get("/privacy", response_class=FileResponse)
def serve_privacy():
    """Public privacy policy for OAuth consent and user trust."""
    return FileResponse(STATIC_DIR / "landing" / "privacy.html")


@app.get("/terms", response_class=FileResponse)
def serve_terms():
    """Public terms of service for OAuth consent and user trust."""
    return FileResponse(STATIC_DIR / "landing" / "terms.html")


@app.get("/favicon.ico", include_in_schema=False)
def serve_favicon():
    """Round favicon for the app."""
    return FileResponse(STATIC_DIR / "favicon.ico")

# Mount static files
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount(
    "/assets",
    StaticFiles(directory=str(STATIC_DIR / "landing" / "assets")),
    name="landing-assets",
)

# In-memory task state tracking for real-time progress
tasks_state: Dict[str, Dict[str, Any]] = {}

# Cooperative cancellation hooks. The private worker registers a hook for its
# job so a cancel click can stop the rendering loop instead of letting FFmpeg
# finish every remaining clip while the next job sits in the queue.
CANCEL_HOOKS: Dict[str, Any] = {}


def register_cancel_hook(task_id: str, hook) -> None:
    CANCEL_HOOKS[task_id] = hook


def clear_cancel_hook(task_id: str) -> None:
    CANCEL_HOOKS.pop(task_id, None)


def is_cancelled(task_id: str) -> bool:
    hook = CANCEL_HOOKS.get(task_id)
    return bool(hook and hook())


def cancel_checkpoint(task_id: str) -> bool:
    """Return True (and mark the task cancelled) when a cancel was requested."""
    if not is_cancelled(task_id):
        return False
    tasks_state[task_id]["status"] = "cancelled"
    tasks_state[task_id]["message"] = "Cancelled by user."
    tasks_state[task_id]["progress"] = 0
    tasks_state[task_id]["clips"] = []
    pipeline_logger.info(f"[{task_id}] CANCELLED at checkpoint")
    return True

# On-disk mirror of tasks_state so that a server restart leaves every
# in-flight job as a clean INTERRUPTED card with Resume/Delete (SPRINT
# Block C / checklist E) instead of silently losing it.
TASKS_FILE = OUTPUTS_DIR / "tasks.json"
# Large transient payloads that are never needed after a restart.
_TASKS_PERSIST_SKIP = {"transcript_words"}


def _save_tasks() -> None:
    """Atomically persist task state to disk (crash-safe, cheap)."""
    import json
    data = {}
    for tid, state in tasks_state.items():
        slim = {k: v for k, v in state.items() if k not in _TASKS_PERSIST_SKIP}
        slim["task_id"] = tid
        data[tid] = slim
    tmp = TASKS_FILE.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=1, default=str))
        os.replace(tmp, TASKS_FILE)
    except Exception as e:  # never let persistence break the pipeline
        pipeline_logger.warning(f"task persistence failed: {e}")


def _load_tasks() -> None:
    """Load task state from disk and mark anything mid-flight as INTERRUPTED."""
    if not TASKS_FILE.exists():
        return
    import json
    try:
        data = json.loads(TASKS_FILE.read_text())
    except Exception as e:
        pipeline_logger.warning(f"task load failed: {e}")
        return
    now = time.time()
    for tid, state in data.items():
        state["task_id"] = tid
        if state.get("status") in ("queued", "running", "processing"):
            # The worker died with the old server process.
            state["status"] = "interrupted"
            state["progress"] = 0
            state["message"] = "Server restarted while the job was running."
            state["error"] = "The job was interrupted by a server restart."
            state["suggested_fix"] = "Press Resume to restart the job, or Delete to remove it."
            state["can_resume"] = True
            state["can_delete"] = True
            state["heartbeat"] = now
        tasks_state[tid] = state

# Track the PID of each running pipeline worker
# so the orphan detector can distinguish a genuinely-dead worker
# from a slow subprocess call (yt-dlp, FFmpeg).
_active_workers: Dict[str, int] = {}

# ── Error Classifier ──

def _worker_alive(pid: object) -> bool:
    """Check whether the worker with this PID is still alive.

    In-process BackgroundTasks share the process lifetime, so we treat a
    missing/invalid PID as dead and any traceable PID as alive. This avoids
    false-positive orphan kills during long yt-dlp/FFmpeg operations.
    """
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except (PermissionError, OSError):
        # PermissionError on Linux can mean the PID exists under another user;
        # treat as alive to avoid killing our own in-process workers.
        return True
    return True


def _classify_ytdlp_error(err_msg: str) -> Dict[str, str]:
    """Classify yt-dlp/FFmpeg errors into user-friendly categories."""
    err_lower = err_msg.lower() if err_msg else ""
    
    if "sign in to confirm" in err_lower or "not a bot" in err_lower:
        return {
            "user_msg": "YouTube thinks you're a bot. Use cookies or try a different network.",
            "tech_detail": err_msg,
            "fix": "Use --cookies-from-browser chrome, or export cookies to cookies.txt and use --cookies cookies.txt. Alternatively, upload the video file locally."
        }
    elif "private" in err_lower or "unavailable" in err_lower:
        return {
            "user_msg": "This video is private, removed, or unavailable.",
            "tech_detail": err_msg,
            "fix": "Check if the video is still available on YouTube. If it's your video, make sure it's public or unlisted."
        }
    elif "geo" in err_lower or "blocked" in err_lower:
        return {
            "user_msg": "This video is not available in your region.",
            "tech_detail": err_msg,
            "fix": "Use a VPN or proxy, or upload the video file locally."
        }
    elif "403" in err_msg or "404" in err_msg:
        return {
            "user_msg": "YouTube returned an error (403/404). The video may be private or removed.",
            "tech_detail": err_msg,
            "fix": "Try a different video or upload the file locally."
        }
    elif "timed out" in err_lower or "timeout" in err_lower:
        return {
            "user_msg": "YouTube did not respond in time. Check your internet connection.",
            "tech_detail": err_msg,
            "fix": "Retry, or upload the video file locally."
        }
    elif "no such file" in err_lower or "not found" in err_lower:
        return {
            "user_msg": "The video URL is invalid or the video was removed.",
            "tech_detail": err_msg,
            "fix": "Check the URL and try again."
        }
    else:
        return {
            "user_msg": "Download failed.",
            "tech_detail": err_msg,
            "fix": "Retry with a different network, use cookies, or upload the video file locally."
        }


def _check_and_clear_orphan_tasks():
    """Mark orphaned tasks as INTERRUPTED.

    A task is an orphan when its worker PID no longer exists. Because
    FastAPI BackgroundTasks run in-thread (same process), we guard against
    false positives: any task with a live worker PID is considered alive
    regardless of heartbeat age. No heuristic-age cutoff means yt-dlp/FFmpeg
    downloads that take minutes are never killed by mistake.
    """
    now = time.time()
    for task_id, state in list(tasks_state.items()):
        status = state.get("status", "")
        if status not in ("running", "working", "processing"):
            continue
        pid = _active_workers.get(task_id)
        # If the task never registered a worker, skip (it hasn't started yet)
        if pid is None:
            continue
        if _worker_alive(pid):
            continue  # Worker still alive → not an orphan
        # Worker truly dead → mark interrupted
        pipeline_logger.warning(
            f"[{task_id}] ORPHAN_TASK: status={status}, worker_pid={pid} dead"
        )
        state["status"] = "interrupted"
        state["error"] = "The job's worker stopped unexpectedly."
        state["message"] = "Job interrupted. Retry or delete."
        state["can_resume"] = True
        state["can_delete"] = True
        state["heartbeat"] = now


class ProcessRequest(BaseModel):
    url: Optional[str] = None
    filepath: Optional[str] = None
    ai_method: str = "heuristic"
    api_key: Optional[str] = ""
    subtitle_style: str = "hormozi"
    layout: str = "split_blur"
    min_duration: float = 20.0
    max_duration: float = 60.0
    max_clips: int = 5
    measured_speed_mbps: float = 1.0
    # New fields from UI Create screen
    clip_count: Optional[int] = None
    length_min: Optional[float] = None
    length_max: Optional[float] = None
    aspect: Optional[str] = "9:16"
    caption_style: Optional[str] = "pop-bold"
    framing: Optional[str] = "auto"
    hook_text: Optional[bool] = False
    tighten_pauses: Optional[bool] = True
    focus_text: Optional[str] = ""
    range_start: Optional[float] = None
    range_end: Optional[float] = None
    captions: Optional[dict] = None


class EditRequest(BaseModel):
    source_video: str
    start_time: float
    end_time: float
    headline: str
    layout: str = "split_blur"
    subtitle_style: str = "hormozi"
    custom_text: Optional[str] = ""
    words: Optional[list] = []


# ── Structured logging ──
LOGS_DIR = BASE_DIR / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)
pipeline_logger = logging.getLogger("maxclipper.pipeline")
pipeline_logger.setLevel(logging.INFO)
_fh = logging.FileHandler(LOGS_DIR / "pipeline.log")
_fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
pipeline_logger.addHandler(_fh)


def _ytdlp_bin() -> str:
    """Locate the yt-dlp executable in the active Python environment."""
    import shutil
    import sys
    found = shutil.which("yt-dlp")
    if found:
        return found
    candidates = [
        Path(sys.executable).parent / "yt-dlp",
        Path(sys.executable).parent / "yt-dlp.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    raise FileNotFoundError(
        "yt-dlp not found on PATH or in the active Python environment. "
        "Install it with: pip install yt-dlp"
    )


def _extract_video_id(url: str) -> Optional[str]:
    """Normalize any YouTube URL (youtu.be, watch?v=, shorts/, embed/, ?si=) to the video ID."""
    if not url:
        return None
    import re
    m = re.search(r"(?:v=|youtu\.be\/|shorts\/|embed\/|watch\?v=)([A-Za-z0-9_-]{6,})", url)
    if m:
        return m.group(1)
    return None


# ── Module-level async helpers ──

async def _run_subprocess_async(
    cmd: List[str],
    timeout: float,
    label: str = "",
) -> Dict[str, Any]:
    """Run a subprocess with guaranteed termination within ``timeout`` seconds.

    Why this helper exists (confirmed root cause of stuck jobs):
    yt-dlp can hang on network timeouts. A naive
    ``await asyncio.wait_for(proc.wait(), ...)`` followed by ``proc.kill()``
    + ``await proc.wait()`` can itself hang on Python 3.12+ when the
    subprocess ignores SIGTERM or pipes stay open after the kill.
    This helper:
      1. runs the child in its own process group (start_new_session) so
         every grandchild (yt-dlp -> ffprobe, etc.) is killed together,
      2. drains stdout/stderr in the background from the start,
      3. on timeout sends SIGKILL to the whole process group (cannot be ignored),
      4. always returns within ``timeout`` + a small grace period.

    Returns a dict: ``{returncode, stdout, stderr, timed_out}``.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        start_new_session=True,  # own process group -> killpg on timeout
    )

    async def _drain():
        out, err = await proc.communicate()
        return out, err

    drain_task = asyncio.ensure_future(_drain())
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, OSError):
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
    try:
        out, err = await asyncio.wait_for(drain_task, timeout=5.0)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        out = err = b""
        drain_task.cancel()
    return {
        "returncode": proc.returncode,
        "stdout": out,
        "stderr": err,
        "timed_out": timed_out,
    }


async def _fetch_metadata_and_captions(url: str) -> Dict[str, Any]:
    """Fetch metadata + caption tracks without downloading the video.

    Tries multiple player clients and a generous timeout because the first
    request to YouTube is the slowest part of the whole pipeline on a
    0.2-1 MB/s connection. A 30 s timeout is too tight in practice.
    """
    import json
    last_err = ""
    for client in (None, "android", "web", "android_vr", "tv_embedded", "web_safari", "mweb", "ios"):
        try:
            yt = _ytdlp_bin()
            cmd = [yt, "--no-playlist", "--skip-download", "--dump-json",
                   "--socket-timeout", "20", "--js-runtimes", "node"]
            cmd += youtube_cookie_args()
            cmd += youtube_pot_args()
            if client:
                cmd += ["--extractor-args", f"youtube:player_client={client}"]
            cmd.append(url)
            res = await _run_subprocess_async(cmd, timeout=60.0, label=f"metadata-{client or 'default'}")
            if res["timed_out"]:
                last_err = "YouTube did not respond in 60s (metadata fetch timed out)"
                continue
            if res["returncode"] != 0:
                err = res["stderr"].decode("utf-8", errors="replace")[:2000]
                last_err = f"yt-dlp failed: {err}"
                continue
            data = json.loads(res["stdout"].decode("utf-8", errors="replace"))
            captions = data.get("automatic_captions", {}) or {}
            manual_captions = data.get("captions", {}) or {}
            all_caps = {**manual_captions, **captions}
            return {
                "success": True,
                "title": data.get("title", "Untitled"),
                "duration": data.get("duration", 0),
                "thumbnail": data.get("thumbnail", ""),
                "available_captions": list(all_caps.keys()),
                "video_id": data.get("id", ""),
            }
        except Exception as e:
            last_err = f"yt-dlp failed: {e}"
            continue
    pipeline_logger.error(f"Metadata fetch error: {last_err}")
    return {"success": False, "error": last_err or "Metadata fetch failed"}


async def _download_audio_from_url(url: str, work_dir: str = "", progress_callback=None, error_holder: dict = None) -> str:
    """Download low-bitrate audio (~64 kbps) from a URL for analysis only.

    Each job gets its OWN work directory so two same-link jobs can never
    collide on a .part file or file lock (suspect (a) from the 12% stall).
    """
    if not url:
        return ""
    yt = _ytdlp_bin()
    # Unique per-job work directory
    work_path = Path(work_dir) if work_dir else DOWNLOADS_DIR
    work_path.mkdir(parents=True, exist_ok=True)
    audio_path = str(work_path / f"audio_{uuid.uuid4().hex[:8]}.wav")
    cmd = [
        yt,
        "-o", audio_path,
        "--format", "bestaudio/best",
        "--quiet", "--no-warnings", "--no-playlist",
        "--retries", "3", "--fragment-retries", "3",
        "--socket-timeout", "15",
        "--js-runtimes", "node",
    ]
    cmd += youtube_cookie_args()
    cmd += youtube_pot_args()
    cmd += [
        "--extract-audio",
        "--audio-format", "wav",
        "--audio-quality", "192",
        url,
    ]
    try:
        res = await _run_subprocess_async(cmd, timeout=180.0, label="audio-download")
        if res["timed_out"]:
            if error_holder is not None:
                error_holder["raw"] = "Audio download timed out after 180 seconds"
            pipeline_logger.warning("Audio download timed out (180s)")
            return ""
        if res["returncode"] == 0 and Path(audio_path).exists():
            return audio_path
        err = res["stderr"].decode("utf-8", errors="replace")[:500] if res["stderr"] else "Unknown error"
        if error_holder is not None:
            error_holder["raw"] = err
        pipeline_logger.error(f"Audio download failed: {err}")
        try:
            Path(audio_path).unlink(missing_ok=True)
        except Exception:
            pass
        return ""
    except Exception as e:
        if error_holder is not None:
            error_holder["raw"] = str(e)
        pipeline_logger.error(f"Audio download error: {e}")
        return ""


async def _download_sections(
    url: str,
    sections: List[Dict[str, float]],
    output_path: str,
    target_height: int = 720,
    progress_callback=None,
) -> Dict[str, Any]:
    """Download only the selected time window at low resolution for local cutting.

    Robust ladder (each step is tried only if the previous failed):
      1. auto client selection (no extractor-args) — yt-dlp picks what works
      2. android client
      3. web_safari client
      4. tv client
      5. ios client

    For each client we try several format selectors, from best quality down to
    "worst" (any video at all), because some videos have no formats <= 720p and
    some have no separate audio streams. We never give up while any stream exists.

    Timeouts are short (90s per attempt) so a blocked client fails fast instead
    of hanging the UI at 70% for many minutes.
    """
    if not sections:
        return {"success": False, "error": "No valid sections specified"}

    # Format ladders: prefer capped-resolution muxed/best, degrade gracefully.
    format_ladders = [
        f"bv*[height<={target_height}][ext=mp4]+ba[ext=m4a]/b[height<={target_height}][ext=mp4]",
        f"bv*[height<={target_height}]+ba/b[height<={target_height}]",
        f"bestvideo[height<={target_height}]+bestaudio/best[height<={target_height}]",
        "bv*+ba/b",          # any video+audio, any resolution
        "b",                 # best muxed stream
        "worst",             # last resort: smallest single stream
    ]

    # Client ladder: None = let yt-dlp choose (most reliable today).
    client_ladder = [None, "android", "android_vr", "web_safari", "tv", "ios"]

    last_err = "Unknown error"

    def _report(msg: str) -> None:
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    for client in client_ladder:
        for fi, fmt in enumerate(format_ladders):
            yt = _ytdlp_bin()
            cmd = [
                yt,
                "-o", output_path,
                "--format", fmt,
                "--merge-output-format", "mp4",
                "--no-playlist", "--no-warnings",
                "--retries", "2", "--fragment-retries", "2",
                "--socket-timeout", "15",
                "--no-part",
            ]
            # Only pass js-runtimes when node is actually available.
            if shutil.which("node"):
                cmd += ["--js-runtimes", "node"]
            cmd += youtube_cookie_args()
            cmd += youtube_pot_args()
            if client:
                cmd += ["--extractor-args", f"youtube:player_client={client}"]

            # Download only the requested clip window. Downloading a full
            # long video/livestream wasted data and delayed every queued job.
            first = sections[0] if sections else {}
            sec_start = max(0.0, float(first.get("start") or 0.0))
            sec_end = float(first.get("end") or (sec_start + 30.0))
            if sec_end <= sec_start:
                sec_end = sec_start + 30.0
            cmd += [
                "--download-sections",
                f"*{sec_start:.3f}-{sec_end:.3f}",
                "--force-keyframes-at-cuts",
            ]

            cmd.append(url)

            label = f"dl-{client or 'auto'}-{fi}"
            _report(f"Downloading video (attempt {label})...")
            try:
                res = await _run_subprocess_async(cmd, timeout=90.0, label=label)
                if res["timed_out"]:
                    last_err = f"{label}: timed out (90s)"
                    pipeline_logger.warning(last_err)
                    continue
                if res["returncode"] == 0 and Path(output_path).exists():
                    file_size = Path(output_path).stat().st_size
                    if file_size < 100_000:  # sanity: <100 KB means broken
                        last_err = f"{label}: output too small ({file_size} bytes)"
                        pipeline_logger.warning(last_err)
                        try:
                            Path(output_path).unlink(missing_ok=True)
                        except Exception:
                            pass
                        continue
                    pipeline_logger.info(
                        f"Download succeeded (client={client or 'auto'}, fmt={fmt}, "
                        f"{file_size/1e6:.1f} MB)"
                    )
                    return {
                        "success": True,
                        "filepath": str(output_path),
                        "file_size_mb": round(file_size / 1e6, 2),
                        "client": client or "auto",
                        "format": fmt,
                    }
                err = res["stderr"].decode("utf-8", errors="replace").strip()[-300:]
                last_err = f"{label}: {err or 'non-zero exit'}"
                pipeline_logger.warning(last_err)
                # If the error is a hard "video unavailable", stop early.
                low = err.lower()
                if any(k in low for k in ("video unavailable", "private video", "removed by the uploader", "age-restricted")):
                    pipeline_logger.error("Video is not downloadable; aborting ladder.")
                    return {
                        "success": False,
                        "error": err,
                        "abort": True,
                    }
            except Exception as e:
                last_err = f"{label}: exception {e}"
                pipeline_logger.warning(last_err)

    return {
        "success": False,
        "error": f"All download attempts failed. Last error: {last_err}",
    }


def _run_async(coro):
    """Run an async coroutine from a sync background-task thread."""
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None
    if loop and not loop.is_closed():
        return loop.run_until_complete(coro)
    return asyncio.run(coro)


# ── Pipeline worker ──

def run_processing_pipeline(task_id: str, req: ProcessRequest, user_id: str = ""):
    """Background worker executing the complete pipeline with structured logging."""
    start_time = time.time()
    # Track lifecycle: queued -> running -> done/failed/interrupted/cancelled
    # Transition from queued to running when worker starts
    tasks_state[task_id]["status"] = "running"

    def set_status(msg: str, progress: int, stage: str = "processing"):
        tasks_state[task_id]["message"] = msg
        tasks_state[task_id]["progress"] = progress
        tasks_state[task_id]["stage"] = stage
        tasks_state[task_id]["heartbeat"] = time.time()
        # Transition to running on first progress update
        if tasks_state[task_id]["status"] == "queued":
            tasks_state[task_id]["status"] = "running"
        pipeline_logger.info(f"[{task_id}] [{stage}] p={progress}% | {msg}")
        _save_tasks()

    def fail_with(message: str, raw: str = "", stage: str = "ingesting"):
        """Mark job failed with a classified, plain-language error."""
        # Use the comprehensive error classifier to generate structured error info
        from app.error_classifier import ErrorClassifier
        classified = ErrorClassifier.classify(raw if raw else message, stage)
        
        tasks_state[task_id]["status"] = "failed"
        tasks_state[task_id]["progress"] = 0
        tasks_state[task_id]["heartbeat"] = time.time()
        tasks_state[task_id]["error"] = classified["title"]  # Use error title as the main error message
        tasks_state[task_id]["error_code"] = classified["code"]
        tasks_state[task_id]["error_cause"] = classified["cause"]
        tasks_state[task_id]["error_detail"] = classified["technical_detail"]
        tasks_state[task_id]["suggested_fix"] = classified["fix_action"]
        
        # Log the detailed error for debugging
        pipeline_logger.error(f"[{task_id}] JOB_FAILED: {classified['title']} - {classified['cause']} - Fix: {classified['fix_action']}")
        _save_tasks()

    def record_stage(stage_name: str, details: str = ""):
        elapsed = time.time() - start_time
        pipeline_logger.info(f"[{task_id}] STAGE_COMPLETE: {stage_name} in {elapsed:.2f}s | {details}")

    # Heartbeat every 2s — prevents false stuck detection
    def _heartbeat_loop():
        while tasks_state[task_id].get("status") in ("running", "processing", "queued"):
            tasks_state[task_id]["heartbeat"] = time.time()
            time.sleep(2)
    threading.Thread(target=_heartbeat_loop, daemon=True, name=f"hb-{task_id}").start()

    try:
        # ── Step 0: Validate user-provided range server-side ──
        if req.range_start is not None or req.range_end is not None:
            r_start = req.range_start if req.range_start is not None else 0.0
            r_end = req.range_end if req.range_end is not None else None
            if r_start < 0 or (r_end is not None and r_end <= 0):
                tasks_state[task_id]["status"] = "failed"
                tasks_state[task_id]["error"] = "Invalid time range: times must be positive (use mm:ss or h:mm:ss)."
                pipeline_logger.error(f"[{task_id}] BAD_RANGE: start={r_start} end={r_end}")
                return
            if r_end is not None and r_end <= r_start:
                tasks_state[task_id]["status"] = "failed"
                tasks_state[task_id]["error"] = "Invalid time range: 'To' must be later than 'From'."
                pipeline_logger.error(f"[{task_id}] BAD_RANGE: start={r_start} >= end={r_end}")
                return
        if req.length_min is not None and req.length_max is not None and req.length_max < req.length_min:
            tasks_state[task_id]["status"] = "failed"
            tasks_state[task_id]["error"] = "Invalid clip length: max is shorter than min."
            pipeline_logger.error(f"[{task_id}] BAD_LENGTH: min={req.length_min} max={req.length_max}")
            return

        if cancel_checkpoint(task_id):
            return

        # ── Step 1: Metadata (tiny, no download) ──
        if req.url:
            set_status("Fetching video metadata and captions...", 5, "ingesting")
            meta_res = _run_async(_fetch_metadata_and_captions(req.url))
            if not meta_res.get("success"):
                fail_with("YouTube did not answer; retry, try cookies, or upload the file.", meta_res.get("error", "Metadata fetch failed"), "ingesting")
                return
            video_meta = meta_res
            set_status(f"Metadata: {video_meta.get('title','Video')} ({video_meta.get('duration',0)}s)", 10, "ingesting")
        elif req.filepath and os.path.exists(req.filepath):
            set_status("Loading local video file...", 5, "loading")
            video_meta = {
                "title": Path(req.filepath).stem,
                "duration": 0,
                "filepath": req.filepath,
                "available_captions": [],
            }
        else:
            fail_with("No valid URL or video file provided.", "", "initial_validation")
            return

        source_video = video_meta.get("filepath", "")
        tasks_state[task_id]["video_info"] = video_meta
        record_stage("ingest", f"title={video_meta.get('title')}")

        if cancel_checkpoint(task_id):
            return

        # ── Step 2: YouTube captions FIRST (no download needed) ──
        set_status("Checking for YouTube captions...", 12, "captions")
        captions_result = {"success": False, "words": [], "segments": []}
        if req.url:
            try:
                from app.youtube_captions import fetch_youtube_captions
                captions_result = fetch_youtube_captions(
                    req.url,
                    progress_callback=lambda m, p: set_status(m, p, "captions"),
                )
            except Exception as e:
                pipeline_logger.warning(f"[{task_id}] Caption fetch failed: {e}")

        if captions_result.get("success") and captions_result.get("words"):
            set_status(f"Captions loaded ({len(captions_result['words'])} words)", 20, "captions")
            # We have real word-timed captions — skip Whisper, use these directly
            words = captions_result.get("words", [])
            for w in words:
                if isinstance(w.get("start"), (float,)):
                    w["start"] = float(w["start"])
                if isinstance(w.get("end"), (float,)):
                    w["end"] = float(w["end"])
            trans_res = {
                "success": True,
                "language": captions_result.get("language", "en"),
                "duration": captions_result.get("duration", 0),
                "text": captions_result.get("text", ""),
                "segments": captions_result.get("segments", []),
                "words": words,
                "source": "youtube_captions",
                "is_mock": False,
            }
            tasks_state[task_id]["transcript_words"] = words
            record_stage("captions", f"words={len(words)},source=youtube_captions")
        else:
            # No captions available — download audio for Whisper transcription
            set_status("Downloading low-bitrate audio for analysis...", 15, "downloading")
            # Step 1: If YouTube captions (json3) are available, use them instead of failing
            if req.captions and req.captions.get("has_captions"):
                tasks_state[task_id]["transcript_words"] = req.captions["words"]
                tasks_state[task_id]["status"] = "ready_for_selection"
                tasks_state[task_id]["stage_counts"] = tasks_state[task_id].get("stage_counts", {})
                tasks_state[task_id]["stage_counts"]["captions"] = len(req.captions["words"])
                pipeline_logger.info(f"[{task_id}] Using YouTube captions for transcription")
                audio_path = ""
            elif source_video and Path(source_video).exists():
                # Step 2: Extract audio from local video file (no network needed)
                import subprocess
                audio_path = str(Path(source_video).with_suffix(".wav"))
                cmd = ["ffmpeg", "-y", "-nostdin", "-i", source_video, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-loglevel", "error", audio_path]
                subprocess.run(cmd, capture_output=True, timeout=60)
                if not Path(audio_path).exists():
                    audio_path = ""
            elif req.url:
                # Step 3: Try YouTube URL audio download (last resort)
                audio_error = {}
                try:
                    audio_path = _run_async(_download_audio_from_url(
                        req.url,
                        str(OUTPUTS_DIR / f"work_{task_id}"),
                        error_holder=audio_error,
                    ))
                except Exception as e:
                    pipeline_logger.error(f"[{task_id}] Audio download exception: {e}")
                    audio_error["raw"] = str(e)
                    audio_path = ""
            else:
                audio_path = ""

            if not audio_path:
                raw_error = audio_error.get("raw", "") if req.url else ""
                if not source_video and not req.url:
                    message = "No video source was provided."
                elif source_video and not Path(source_video).exists():
                    raw_error = raw_error or "FFmpeg could not read the video file."
                    message = "Could not read the uploaded video."
                elif req.url:
                    message = "Could not download this video."
                else:
                    message = "Could not prepare audio for captions."

                # Save the raw yt-dlp/FFmpeg error for diagnostics only.
                import platformdirs
                log_dir = platformdirs.user_log_dir("MaxClipper")
                os.makedirs(log_dir, exist_ok=True)
                log_path = Path(log_dir) / f"job-{task_id}.log"
                with open(log_path, "a") as f:
                    f.write(f"\n--- Audio download error ---\n{message}\n{raw_error}\n--- End ---\n")
                fail_with(message, raw_error, "downloading")
                return  # EXIT EARLY: no audio, no transcription possible
            else:
                # Audio is available — extract transcript words
                trans_input = audio_path if (audio_path and Path(audio_path).exists()) else (source_video if source_video else req.filepath)
                trans_res = transcribe_audio(video_path=trans_input)
            if not trans_res.get("success"):
                tasks_state[task_id]["status"] = "failed"
                tasks_state[task_id]["error"] = "Transcription failed."
                pipeline_logger.error(f"[{task_id}] TRANSCRIBE_FAILED")
                return

            words = trans_res.get("words", [])
            for w in words:
                if isinstance(w.get("start"), (float,)):
                    w["start"] = float(w["start"])
                if isinstance(w.get("end"), (float,)):
                    w["end"] = float(w["end"])
            trans_res["words"] = words
            tasks_state[task_id]["transcript_words"] = words
            record_stage("transcribe", f"words={len(words)},is_mock={trans_res.get('is_mock', False)}")

        if cancel_checkpoint(task_id):
            return

        # ── Step 4: Clip selection ──
        # Use new UI fields for clip count and length
        clip_count = req.clip_count if req.clip_count and req.clip_count > 0 else req.max_clips
        length_min = req.length_min if req.length_min is not None else req.min_duration
        length_max = req.length_max if req.length_max is not None else req.max_duration

        set_status("Analyzing hooks, speech pacing & retention scores...", 55, "analyzing")
        clips_candidates = detect_viral_clips(
            trans_res,
            method=req.ai_method,
            api_key=req.api_key or "",
            min_duration=length_min,
            max_duration=length_max,
            max_clips=clip_count,
            progress_callback=lambda m, p: set_status(m, p, "analyzing"),
        )

        if not clips_candidates:
            if trans_res.get("is_mock") and not trans_res.get("words"):
                tasks_state[task_id]["status"] = "failed"
                tasks_state[task_id]["error"] = "No viral clips found and no real transcript available. Enable offline STT or provide a video with captions."
                pipeline_logger.error(f"[{task_id}] NO_CLIPS_NO_TRANSCRIPT")
                return
            tasks_state[task_id]["status"] = "failed"
            tasks_state[task_id]["error"] = "No viral clips could be identified."
            pipeline_logger.error(f"[{task_id}] NO_CLIPS_FOUND")
            return

        record_stage("select", f"candidates={len(clips_candidates)}")

        if cancel_checkpoint(task_id):
            return

        # ── Step 5: Prepare render sources ──
        # URL jobs download ONLY the selected windows. A full/live video can be
        # hours long; downloading it wasted data and blocked the worker queue.
        selected = clips_candidates[:clip_count]
        video_for_render = source_video  # local file, if provided
        target_h = 480 if req.measured_speed_mbps < 0.5 else 720
        section_files: list[str] = []

        if req.url:
            set_status(f"Preparing {len(selected)} short video sections...", 70, "downloading")
        elif not (video_for_render and Path(video_for_render).exists()):
            tasks_state[task_id]["status"] = "failed"
            tasks_state[task_id]["error"] = "No video file available to render clips."
            pipeline_logger.error(f"[{task_id}] NO_VIDEO_FILE")
            return

        record_stage("prepare_sources", f"count={len(selected)}")

        if cancel_checkpoint(task_id):
            return

        # ── Step 6: Render clips from their own short source section ──
        set_status(f"Rendering {len(selected)} vertical shorts...", 85, "rendering")
        rendered_clips = []

        for idx, cand in enumerate(selected):
            if cancel_checkpoint(task_id):
                return
            set_status(
                f"Downloading clip {idx + 1}/{len(selected)}: '{cand.get('headline', 'Clip')}'...",
                int(70 + (idx / len(selected)) * 10),
                "downloading",
            )

            clip_source = video_for_render
            local_start = float(cand["start"])
            local_end = float(cand["end"])
            local_words = words

            if req.url:
                section_path = str(DOWNLOADS_DIR / f"video_{task_id}_{idx}.mp4")
                dl_res = _run_async(_download_sections(
                    req.url,
                    [{"start": cand["start"], "end": cand["end"]}],
                    section_path,
                    target_height=target_h,
                ))
                if not dl_res.get("success"):
                    pipeline_logger.error(
                        f"[{task_id}] Section download failed for clip {idx}: {dl_res.get('error')}"
                    )
                    continue
                section_files.append(section_path)
                clip_source = dl_res["filepath"]
                local_start = 0.0
                local_end = max(1.0, min(local_end - local_start, length_max or 60.0))
                local_words = []
                for word in words:
                    ws = float(word.get("start", 0.0)) - float(cand["start"])
                    we = float(word.get("end", 0.0)) - float(cand["start"])
                    if we > 0 and ws < local_end:
                        local_words.append({
                            **word,
                            "start": round(max(0.0, ws), 3),
                            "end": round(min(local_end, we), 3),
                        })

            if cancel_checkpoint(task_id):
                return
            set_status(
                f"Rendering clip {idx + 1}/{len(selected)}: '{cand.get('headline', 'Clip')}'...",
                int(85 + (idx / len(selected)) * 13),
                "rendering",
            )
            render_res = render_clip(
                source_video=clip_source,
                start_time=local_start,
                end_time=local_end,
                words=local_words,
                headline=cand.get("headline", ""),
                layout=req.layout,
                subtitle_style=req.caption_style or req.subtitle_style,
            )
            if cancel_checkpoint(task_id):
                return
            if render_res.get("success"):
                render_res["score"] = cand.get("score", 90)
                render_res["reason"] = cand.get("reason", "Strong viral hook.")
                render_res["source_video"] = clip_source
                render_res["clip_words"] = [
                    w for w in local_words
                    if w["end"] >= local_start and w["start"] <= local_end
                ]
                rendered_clips.append(render_res)
            else:
                pipeline_logger.error(f"[{task_id}] Render failed for clip {idx}: {render_res.get('error')}")

        for section_file in section_files:
            try:
                Path(section_file).unlink(missing_ok=True)
            except Exception:
                pass

        # Force release the render lock after all clips are done
        # This ensures the next upload can start rendering immediately
        try:
            from app.render_manager import _release_render_lock as _release_lock
            _release_lock()
        except Exception:
            pass

        if cancel_checkpoint(task_id):
            return

        # Never mark a job READY/completed with zero rendered clips — that
        # leaves the user seeing "READY" with nothing to show. If every clip
        # failed to render, surface it as failed so the user can retry.
        if not rendered_clips:
            tasks_state[task_id]["status"] = "failed"
            tasks_state[task_id]["progress"] = 0
            tasks_state[task_id]["error"] = "All clips failed to render. Check FFmpeg/logs and try again."
            tasks_state[task_id]["message"] = "Rendering failed — no clips were produced."
            tasks_state[task_id]["clips"] = []
            _save_tasks()
            return

        tasks_state[task_id]["status"] = "completed"
        tasks_state[task_id]["progress"] = 100
        tasks_state[task_id]["message"] = f"Successfully generated {len(rendered_clips)} viral shorts!"
        tasks_state[task_id]["clips"] = rendered_clips
        _save_tasks()

        # Quota is charged only after real clips exist. Failed jobs never count.
        if user_id:
            try:
                track_event(user_id, "job_completed", {
                    "task_id": task_id,
                    "source": "url" if req.url else "file",
                    "clips": len(rendered_clips),
                })
            except Exception as e:
                pipeline_logger.warning(f"[{task_id}] Could not record completed job for quota: {e}")

        # Cleanup temp audio (only if we downloaded it for Whisper)
        if 'audio_path' in locals() and audio_path and Path(audio_path).exists():
            try:
                Path(audio_path).unlink(missing_ok=True)
            except Exception:
                pass

    except Exception as e:
        tb = traceback.format_exc()
        pipeline_logger.error(f"[{task_id}] PIPELINE_CRASH: {type(e).__name__}: {e}\n{tb}")
        tasks_state[task_id]["status"] = "failed"
        tasks_state[task_id]["error"] = f"{type(e).__name__}: {str(e)}"
        tasks_state[task_id]["message"] = "Pipeline crashed — check logs/pipeline.log for details."


# ── FastAPI HTTP Routes ──

@app.get("/api/health")
async def health_check():
    """Health check endpoint for load balancers and monitoring."""
    import importlib.metadata
    try:
        version = importlib.metadata.version("maxclipper")
    except Exception:
        version = "unknown"
    return {
        "status": "ok",
        "name": "Max Clipper",
        "version": version,
        "youtube_cookies": bool(YOUTUBE_COOKIES_PATH),
    }


@app.get("/")
def serve_landing():
    """The public entry point is the landing page, served by Render."""
    return FileResponse(STATIC_DIR / "landing" / "index.html")


@app.get("/app")
def serve_index():
    """Serve the bundled frontend studio after sign-in."""
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/api/process")
def process_video_endpoint(req: ProcessRequest, background_tasks: BackgroundTasks, request: Request):
    """Start background video clipping pipeline."""
    user = getattr(request.state, "user", {}) or {}
    user_id = user.get("id", "")
    # Deduplicate: same video ID + same settings while a job is queued or running.
    # Normalize youtu.be, youtube.com/watch, shorts and ?si= links to the video ID.
    video_id = _extract_video_id(req.url) if req.url else None
    if video_id:
        for existing_task_id, existing_state in tasks_state.items():
            if existing_state.get("status") in ("queued", "running", "processing"):
                existing_url = existing_state.get("url", "")
                existing_id = _extract_video_id(existing_url) if existing_url else None
                if existing_id == video_id:
                    # Same video being processed already — return existing job
                    return {
                        "success": True,
                        "task_id": existing_task_id,
                        "already_processing": True,
                        "message": "Already processing this video",
                    }
    if req.url and REMOTE_URL_WORKER:
        existing_remote = find_active_remote_job(user_id, req.url)
        if existing_remote:
            return {
                "success": True,
                "task_id": existing_remote,
                "already_processing": True,
                "message": "Already processing this video",
            }
    task_id = str(uuid.uuid4())[:8]
    if req.url and REMOTE_URL_WORKER:
        payload = req.model_dump() if hasattr(req, "model_dump") else req.dict()
        queued = create_event(user_id, "url_job_queued", {
            "task_id": task_id,
            "user_id": user_id,
            "status": "queued",
            "payload": payload,
        })
        if not queued:
            raise HTTPException(status_code=503, detail="Could not queue this job. Please try again.")
        return {"success": True, "task_id": task_id, "remote": True}
    tasks_state[task_id] = {
        "task_id": task_id,
        "status": "queued",
        "progress": 0,
        "message": "Queued for processing",
        "clips": [],
        "error": None,
        "heartbeat": time.time(),
        "queued_at": time.time(),
        "url": req.url,
    }
    _active_workers[task_id] = os.getpid()
    _check_and_clear_orphan_tasks()
    _save_tasks()
    background_tasks.add_task(run_processing_pipeline, task_id, req, user_id)
    return {"success": True, "task_id": task_id}


@app.post("/api/upload")
async def upload_file_endpoint(background_tasks: BackgroundTasks, request: Request, file: UploadFile = File(...)):
    """Upload a local video file directly into system."""
    user = getattr(request.state, "user", {}) or {}
    user_id = user.get("id", "")
    contents = await file.read()
    result = save_uploaded_file(contents, file.filename)
    
    # Create a processing job from the uploaded file
    task_id = str(uuid.uuid4())[:8]
    tasks_state[task_id] = {
        "task_id": task_id,
        "status": "queued",
        "progress": 0,
        "message": "Queued for processing",
        "url": None,
        "filepath": result["filepath"],
        "title": result["title"],
        "heartbeat": time.time(),
        "stage_counts": {},
        "stage_times": {},
    }
    
    # Start processing in background
    def process_uploaded_file():
        try:
            run_processing_pipeline(task_id, ProcessRequest(
                filepath=result["filepath"],
                clip_count=3,  # Default
                length_min=15.0,
                length_max=30.0,
                aspect="9:16",
                caption_style="pop-bold",
                framing="auto",
            ), user_id)
        except Exception as e:
            tasks_state[task_id]["status"] = "failed"
            tasks_state[task_id]["error"] = str(e)
            tasks_state[task_id]["heartbeat"] = time.time()
    
    background_tasks.add_task(process_uploaded_file)
    
    return {
        "success": True,
        "task_id": task_id,
        "title": result["title"],
        "duration": result["duration"],
        "filepath": result["filepath"],
        "thumbnail": "",
        "author": "Local Upload",
        "width": result["width"],
        "height": result["height"]
    }


@app.get("/api/status/{task_id}")
def get_task_status(task_id: str, request: Request):
    """Poll pipeline processing status and generated clips."""
    user = getattr(request.state, "user", {}) or {}
    user_id = user.get("id", "")
    remote = latest_remote_status(task_id, user_id)
    if remote and REMOTE_URL_WORKER:
        return remote
    state = tasks_state.get(task_id)
    if not state:
        raise HTTPException(status_code=404, detail="Task not found")
    # Include heartbeat age for stuck detection
    now = time.time()
    heartbeat_age = now - state.get("heartbeat", now)
    # A job with no heartbeat for 10+ s is never shown as working
    no_heartbeat = heartbeat_age > 10 and not state.get("heartbeat")
    # Ensure status is always one of the valid terminal states
    valid_statuses = ("queued", "running", "processing", "completed", "failed", "interrupted", "cancelled")
    state_status = state.get("status", "queued")
    if state_status not in valid_statuses:
        state_status = "queued"
    return {
        **state,
        "heartbeat_age": round(heartbeat_age, 1),
        "is_stuck": heartbeat_age > 60 and state_status in ("running", "processing"),
        "no_heartbeat": no_heartbeat,
        "valid_status": state_status in valid_statuses,
    }


@app.post("/api/edit")
def edit_clip_endpoint(req: EditRequest):
    """Adjust timestamps, captions, or layout and re-render."""
    res = adjust_and_reexport_clip(
        source_video=req.source_video,
        start_time=req.start_time,
        end_time=req.end_time,
        words=req.words or [],
        headline=req.headline,
        layout=req.layout,
        subtitle_style=req.subtitle_style,
        custom_text=req.custom_text or "",
    )
    return res


@app.get("/api/clips/download/{filename}")
def download_clip_endpoint(filename: str):
    """Stream or download a generated MP4 clip."""
    file_path = CLIPS_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(file_path, media_type="video/mp4", filename=filename)


@app.get("/api/clips/thumb/{filename}")
def get_clip_thumbnail(filename: str):
    """Serve a video thumbnail image."""
    file_path = CLIPS_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    return FileResponse(file_path, media_type="image/jpeg")


@app.get("/api/clips")
def list_clips():
    """List all previously generated clips."""
    files = list(CLIPS_DIR.glob("*.mp4"))
    clips = []
    for f in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
        thumb_name = f"thumb_{f.stem.replace('clip_', '').split('_')[0]}.jpg"
        thumb_path = CLIPS_DIR / thumb_name
        clips.append({
            "filename": f.name,
            "filepath": str(f),
            "download_url": f"/api/clips/download/{f.name}",
            "thumbnail": f"/api/clips/thumb/{thumb_path.name}" if thumb_path.exists() else "",
        })
    return {"clips": clips}


# ── NEW: Create-screen endpoints ──

# ── Startup: Recover orphan tasks & start janitor ──

@app.on_event("startup")
async def startup_event():
    """On startup, recover orphan tasks, load persisted state, and start the janitor."""
    import asyncio
    _load_tasks()
    _check_and_clear_orphan_tasks()
    # Start background janitor (runs every 10s)
    asyncio.create_task(_janitor_loop())


async def _janitor_loop():
    """Background loop that checks for orphaned tasks every 10 seconds."""
    while True:
        await asyncio.sleep(10)
        _check_and_clear_orphan_tasks()


@app.get("/api/validate")
async def validate_endpoint(url: str = ""):
    """Validate a YouTube URL for the Create screen."""
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    import re
    yt_re = re.compile(
        r"^(https?:\/\/)?(www\.|m\.)?(youtube\.com\/(watch\?v=|shorts\/|embed\/)|youtu\.be\/)[\w-]{6,}",
        re.IGNORECASE,
    )
    if not yt_re.match(url):
        return {"success": False, "error": "That does not look like a YouTube link."}
    try:
        cmd = [
            _ytdlp_bin(), "--no-playlist", "--skip-download", "--dump-json",
            "--socket-timeout", "20", "--js-runtimes", "node",
        ]
        cmd += youtube_cookie_args()
        cmd += youtube_pot_args()
        cmd.append(url)
        res = await _run_subprocess_async(cmd, timeout=60.0, label="validate")
        if res["returncode"] == 0:
            import json as _json
            data = _json.loads(res["stdout"].decode("utf-8", errors="replace"))
            return {
                "success": True,
                "title": data.get("title", url),
                "duration": data.get("duration", 0),
                "thumbnail": data.get("thumbnail", ""),
            }
    except Exception:
        pass
    return {"success": True, "title": url, "duration": 0, "thumbnail": ""}


@app.get("/api/tasks")
def list_tasks_endpoint(request: Request):
    """List persisted local tasks plus private jobs handled by the home worker."""
    user = getattr(request.state, "user", {}) or {}
    user_id = user.get("id", "")
    remote = remote_tasks_for_user(user_id) if REMOTE_URL_WORKER else []
    return {"tasks": remote + list(tasks_state.values())}


@app.get("/api/worker/status")
def worker_status_endpoint(request: Request):
    """Admin-only health check for the private URL worker."""
    user = getattr(request.state, "user", {}) or {}
    if not is_admin_email(user.get("email", "")):
        raise HTTPException(status_code=404, detail="Not found")

    from datetime import datetime, timezone

    status, rows = sb_get(
        "/rest/v1/events?select=created_at,metadata&event_type=eq.worker_heartbeat"
        "&order=created_at.desc&limit=1"
    )
    heartbeat = rows[0] if status == 200 and rows else {}
    meta = heartbeat.get("metadata") or {}
    last_seen = heartbeat.get("created_at", "")
    age_seconds = None
    if last_seen:
        try:
            stamp = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
            age_seconds = max(0, int(time.time() - stamp.timestamp()))
        except Exception:
            age_seconds = None

    terminal = {"completed", "failed", "cancelled", "interrupted"}
    _, status_rows = sb_get(
        "/rest/v1/events?select=metadata&event_type=eq.url_job_status"
        "&order=created_at.desc&limit=1000"
    )
    done_ids = {
        str((row.get("metadata") or {}).get("task_id", ""))
        for row in status_rows
        if (row.get("metadata") or {}).get("status") in terminal
    }
    queue_status, queued_rows = sb_get(
        "/rest/v1/events?select=metadata&event_type=eq.url_job_queued"
        "&order=created_at.asc&limit=1000"
    )
    queued = 0
    if queue_status == 200:
        queued = sum(
            1 for row in queued_rows
            if str((row.get("metadata") or {}).get("task_id", "")) not in done_ids
        )

    return {
        "enabled": REMOTE_URL_WORKER,
        "online": age_seconds is not None and age_seconds <= 180,
        "age_seconds": age_seconds,
        "last_seen": last_seen,
        "hostname": str(meta.get("hostname") or ""),
        "queued_jobs": queued,
        "cookies_ready": bool(meta.get("cookies_ready")),
    }


@app.post("/api/tasks/cancel/{task_id}")
def cancel_task_endpoint(task_id: str, request: Request):
    """Cancel a running task."""
    state = tasks_state.get(task_id)
    if not state and REMOTE_URL_WORKER:
        user = getattr(request.state, "user", {}) or {}
        create_event(user.get("id", ""), "url_job_cancel", {
            "task_id": task_id,
            "user_id": user.get("id", ""),
        })
        create_event(user.get("id", ""), "url_job_status", {
            "task_id": task_id,
            "user_id": user.get("id", ""),
            "status": "cancelled",
            "message": "Cancelled by user.",
            "clips": [],
        })
        return {"success": True}
    if not state:
        raise HTTPException(status_code=404, detail="Task not found")
    state["status"] = "cancelled"
    state["message"] = "Cancelled by user."
    _save_tasks()
    return {"success": True}


@app.post("/api/tasks/resume/{task_id}")
def resume_task_endpoint(task_id: str, background_tasks: BackgroundTasks, request: Request):
    """Resume an INTERRUPTED job by re-running it with the same settings."""
    user = getattr(request.state, "user", {}) or {}
    user_id = user.get("id", "")
    state = tasks_state.get(task_id)
    if not state:
        raise HTTPException(status_code=404, detail="Task not found")
    if state.get("status") not in ("interrupted", "failed"):
        raise HTTPException(status_code=400, detail="Task is not resumable")
    url = state.get("url")
    if not url:
        raise HTTPException(status_code=400, detail="Task has no URL to resume")
    # Rebuild the request from the stored snapshot (best-effort).
    req = ProcessRequest(
        url=url,
        clip_count=state.get("clip_count") or state.get("max_clips") or 5,
        length_min=state.get("length_min") or state.get("min_duration") or 20.0,
        length_max=state.get("length_max") or state.get("max_duration") or 60.0,
        measured_speed_mbps=state.get("measured_speed_mbps", 2.0),
        layout=state.get("layout", "split_blur"),
        caption_style=state.get("caption_style", "pop-bold"),
    )
    # Mark the old task as superseded so the new run is the live one.
    state["status"] = "interrupted"
    state["message"] = "Superseded by a Resume."
    _save_tasks()
    new_id = str(uuid.uuid4())[:8]
    tasks_state[new_id] = {
        "task_id": new_id,
        "status": "queued",
        "progress": 0,
        "message": "Resumed from " + task_id,
        "clips": [],
        "error": None,
        "heartbeat": time.time(),
        "queued_at": time.time(),
        "url": url,
        "resumed_from": task_id,
    }
    _active_workers[new_id] = os.getpid()
    _save_tasks()
    background_tasks.add_task(run_processing_pipeline, new_id, req, user_id)
    return {"success": True, "task_id": new_id, "resumed_from": task_id}


@app.post("/api/tasks/delete/{task_id}")
def delete_task_endpoint(task_id: str):
    """Delete a task record (and its downloaded source video)."""
    state = tasks_state.get(task_id)
    if not state:
        raise HTTPException(status_code=404, detail="Task not found")
    if state.get("status") in ("queued", "running", "processing"):
        raise HTTPException(status_code=400, detail="Stop the job first, then delete it.")
    tasks_state.pop(task_id, None)
    _active_workers.pop(task_id, None)
    _save_tasks()
    return {"success": True}


@app.get("/api/videos/folder")
def videos_folder_endpoint(task_id: str = ""):
    """Return the output folder path for a task."""
    return {"path": str(OUTPUTS_DIR)}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=3000, reload=True)