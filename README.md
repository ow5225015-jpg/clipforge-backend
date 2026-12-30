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

## Credits enforcement (Supabase ledger)

Job creation (`POST /jobs/url`, `POST /jobs/upload`) deducts
`CREDITS_PER_CLIP` (default 10) x clips from an append-only Supabase ledger
before work is queued. Failed jobs are refunded automatically. Every
movement is a `credit_ledger` row with an idempotency key
(`free:<user>`, `checkout:<id>`, `deduct:<job>`, `refund:<job>`), so retries
never double-grant or double-charge, and the SQL RPC locks per account so
concurrent jobs cannot spend the same credits.

- New accounts get a one-time `FREE_CREDITS` (default 100) grant.
- Verified/admin-approved checkouts grant plan credits by email; they merge
  into the account with that email at sign-in.
- `GET /api/credits/balance` (Bearer Supabase token) returns the balance.
- Responses: `401 sign_in_required` / `invalid_session`,
  `402 insufficient_credits` (with `balance` and `required`),
  `503 credits_not_configured` / `credits_unavailable`.

### Activation (one time)

1. In Supabase, run `supabase/migrations/20261230000000_credit_ledger.sql`
   (SQL editor or `supabase db push`).
2. On Render set `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` (secret),
   `SUPABASE_ANON_KEY`, and `CREDITS_ENFORCEMENT=1`.
3. Verify `GET /health` shows `"credits_enforcement": true`.

Until step 2, `CREDITS_ENFORCEMENT=auto` (default) leaves jobs open so a
deploy cannot break the site before the ledger exists. Set it to `1` to
fail closed.

### Tests

```bash
python3 -m unittest discover -s tests -v
```
