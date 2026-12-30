# Free, self-hosted PO-token provider (no paid proxy / cookies needed for
# the PO-token step). Pinned to match bgutil-ytdlp-pot-provider in requirements.
FROM brainicism/bgutil-ytdlp-pot-provider:2.0.2-deno AS pot
FROM denoland/deno:bin-2.5.6 AS deno

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core curl ca-certificates && rm -rf /var/lib/apt/lists/*
# Deno is the JS runtime yt-dlp needs for YouTube n-challenge solving (EJS).
COPY --from=deno /deno /usr/local/bin/deno
COPY --from=pot /app /opt/bgutil-pot
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && yt-dlp --version && deno --version
# Bake tiny model into image so Render free cold starts do not re-download it
RUN python -c "from faster_whisper import WhisperModel; WhisperModel('tiny', device='cpu', compute_type='int8')"
COPY app ./app
ENV PORT=8000 STORAGE_DIR=/app/storage ENABLE_WHISPER=1 WHISPER_MODEL=tiny POT_PROVIDER_URL=http://127.0.0.1:4416 DENO_DIR=/opt/bgutil-pot/.cache/deno DENO_NO_PROMPT=1 DENO_NO_UPDATE_CHECK=1
EXPOSE 8000
# Start the local PO-token server in the background, then the API. If the
# token server fails, the API still starts and yt-dlp falls back gracefully.
# The -deno image ships src/main.ts (not build/main.js).
CMD ["sh","-c","(cd /opt/bgutil-pot && deno run --allow-env --allow-net --allow-ffi=/opt/bgutil-pot/node_modules --allow-read=/opt/bgutil-pot/node_modules src/main.ts --host 127.0.0.1 --port 4416 &); exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT}"]
