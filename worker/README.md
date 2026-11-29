# Private URL-job worker

Render queues YouTube URL jobs in Supabase. This worker runs on the owner's
computer, where the existing yt-dlp/cookie setup works, and sends finished
clips back through Supabase Storage.

Secrets are read from `/home/comrade/.maxclipper/secrets.env` by default.
Override the path with `MAXCLIPPER_SECRETS` if needed.

Run manually:

```bash
/home/comrade/.maxclipper/venv/bin/python worker/remote_worker.py
```

Recommended background runner:

```bash
setsid /home/comrade/.maxclipper/venv/bin/python \
  /tmp/opencode/MaxClipper/worker/remote_worker.py \
  >> /home/comrade/.maxclipper/worker.log 2>&1 < /dev/null &
```

Environment options:

- `WORKER_POLL_SECONDS` — queue poll interval, default `5`.
- `WORKER_CLIP_TTL_DAYS` — delete stored clips older than this, default `7`.
- `YOUTUBE_COOKIES_FILE` — cookie file path, default `/home/comrade/.maxclipper/youtube-cookies.txt`.
