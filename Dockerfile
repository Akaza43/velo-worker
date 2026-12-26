FROM python:3.11-slim

# Pasang Deno (mesin JS resmi untuk menembus proteksi YouTube / SABR di yt-dlp)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir -U \
    fastapi \
    uvicorn \
    pydantic \
    "yt-dlp[default]" \
    curl-cffi

COPY app.py .

CMD sh -c "uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000}"
