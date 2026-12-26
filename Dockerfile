FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir -U fastapi uvicorn pydantic "yt-dlp[default]"

COPY app.py .

CMD sh -c "uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000}"
