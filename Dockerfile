FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Official Deno binary (yt-dlp needs a JavaScript runtime for YouTube)
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -U -r requirements.txt

COPY server.py .

CMD gunicorn server:app --bind 0.0.0.0:${PORT:-10000} --workers 1 --threads 4 --timeout 300
