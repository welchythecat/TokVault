FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg/ffprobe for transcoding, audio extraction, thumbnails and slideshows;
# yt-dlp as the fallback extractor; libgomp1 for faster-whisper's CPU runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# The headless browser is only used for the sound-listing route (see app/extractor/browser.py).
# Without it every listing method returns "unavailable" and the rest of the app still works.
RUN python -m playwright install --with-deps chromium || echo "playwright browser not installed; browser listing disabled"

COPY . .

RUN chmod +x /app/docker-entrypoint.sh && mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
