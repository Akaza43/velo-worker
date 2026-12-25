FROM python:3.10-slim

RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn yt-dlp pydantic

COPY app.py .

CMD sh -c "uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000}"
