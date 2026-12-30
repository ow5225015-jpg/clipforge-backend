# ClipForge AI — Video Processing Backend

Python FastAPI backend: upload or URL → audio extract → transcription (faster-whisper optional) → clip moment detection → 9:16 ffmpeg render with free OpenCV face-tracking reframe (largest face sampled every 0.5s, smoothed pan keeps it centered; center-crop fallback when no face is found), white hook banner, optional burned captions, free-plan watermark. Each clip reports `reframe` metadata (mode/samples/faces_detected). Set `FACE_TRACKING=0` to disable or `FACE_SAMPLE_SECONDS` to tune sampling.

## Endpoints
- `GET /health`
- `POST /jobs/upload` (multipart: file, clips, hook, watermark) → `{job_id}`
- `POST /jobs/url` (JSON: url, clips, hook, watermark) → `{job_id}` (yt-dlp)
- `GET /jobs/{job_id}` → status/progress/clips/transcript
- `GET /jobs/{job_id}/clips/{n}` → MP4 download
- Docs: `/docs`

## Run locally
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# optional real captions: pip install faster-whisper && ENABLE_WHISPER=1
uvicorn app.main:app --reload --port 8000
```

## Free hosting deploy
- **Render (free web service):** New → Web Service → connect GitHub repo → Docker → deploy. Free tier sleeps when idle and has limited CPU/RAM/disk; long videos will be slow/time out. Set env from `.env.example`.
- **Railway:** New Project → Deploy from GitHub → Dockerfile auto-detected. Trial/usage credits; video processing costs CPU minutes.
- **Oracle Cloud Always Free VM (best for video):** Create Ampere A1 VM, install Docker, `docker build -t clipforge . && docker run -d -p 8000:8000 --env-file .env clipforge`, put Caddy/Nginx HTTPS in front. More setup, best free power.

## Limits / legal
- Only process videos you own or have rights/permission to use. Downloading from YouTube/social may violate platform Terms and copyright; the URL feature does not grant rights.
- In-memory job store + local disk: jobs lost on restart. Production needs Redis queue + S3/object storage + auth + rate limits.
- Whisper on CPU is slow; use `tiny`/`base` model free, GPU for scale.
- OpenCV Haar face tracking (profile/occluded faces may fall back to center crop); hook/caption text is simple burned text.
