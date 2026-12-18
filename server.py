import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

import yt_dlp
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS

app = Flask(__name__)

# Set ALLOWED_ORIGIN on Render to your blog, e.g. https://yourblog.blogspot.com
allowed_origin = os.environ.get("ALLOWED_ORIGIN", "*")
CORS(app, origins=[allowed_origin] if allowed_origin != "*" else "*")

# Jobs live in memory, so the server must run with ONE worker (the Dockerfile does this)
JOBS = {}
JOBS_LOCK = threading.Lock()
MAX_ACTIVE_JOBS = 3          # protects the small free plan
FINISHED_TTL = 15 * 60       # delete finished files after 15 minutes
HARD_TTL = 60 * 60           # delete anything older than 1 hour

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def clean_error(e):
    return ANSI_RE.sub("", str(e))


@app.route("/")
def home():
    return "Video downloader API is running."


@app.route("/debug")
def debug():
    """Open this page in your browser to check the server setup."""
    deno_path = shutil.which("deno")
    deno_version = None
    if deno_path:
        try:
            deno_version = subprocess.run(
                ["deno", "--version"], capture_output=True, text=True, timeout=10
            ).stdout.splitlines()[0]
        except Exception as e:
            deno_version = f"error: {e}"

    return jsonify({
        "yt_dlp_version": yt_dlp.version.__version__,
        "deno_found": bool(deno_path),
        "deno_version": deno_version,
        "ffmpeg_found": bool(shutil.which("ffmpeg")),
        "active_jobs": sum(1 for j in JOBS.values() if j["phase"] in ("starting", "downloading", "processing")),
    })


@app.route("/api/formats")
def formats():
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"error": "Missing url"}), 400

    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        return jsonify({"error": clean_error(e)}), 400

    best_by_height = {}
    for f in info.get("formats", []):
        if f.get("vcodec") in (None, "none") or not f.get("height"):
            continue
        size = f.get("filesize") or f.get("filesize_approx") or 0
        cur = best_by_height.get(f["height"])
        if cur is None or size > cur["size"]:
            best_by_height[f["height"]] = {
                "format_id": f["format_id"],
                "label": f"{f['height']}p" + (f" {int(f['fps'])}fps" if f.get("fps") else ""),
                "size": size,
            }

    qualities = sorted(best_by_height.values(), key=lambda q: int(q["label"].split("p")[0]), reverse=True)
    qualities.append({"format_id": "audio", "label": "Audio only (mp3)", "size": 0})

    return jsonify({
        "title": info.get("title", "video"),
        "thumbnail": info.get("thumbnail"),
        "qualities": qualities,
    })


def run_job(job_id, url, format_id):
    job = JOBS[job_id]
    audio_only = format_id == "audio"

    if audio_only:
        fmt = "bestaudio/best"
    else:
        fmt = f"{format_id}+bestaudio[ext=m4a]/{format_id}+bestaudio/best"

    def progress_hook(d):
        fn = d.get("filename") or "stream"
        downloaded = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0

        if d.get("status") == "finished" and total:
            downloaded = total

        job["bytes"][fn] = downloaded
        job["totals"][fn] = total
        job["phase"] = "downloading"
        job["touched"] = time.time()

        done_bytes = sum(job["bytes"].values())
        if job["expected"]:
            pct = done_bytes / job["expected"] * 100
        else:
            # Total size unknown: split progress evenly between the streams
            idx = list(job["bytes"]).index(fn)
            frac = (downloaded / total) if total else 0
            pct = (idx + frac) / max(job["stream_count"], 1) * 100

        job["percent"] = round(min(pct, 99), 1)
        job["speed"] = d.get("speed")
        job["eta"] = d.get("eta")

    def pp_hook(d):
        if d.get("status") == "started":
            job["phase"] = "processing"
            job["percent"] = 99
            job["speed"] = None
            job["eta"] = None
            job["touched"] = time.time()

    opts = {
        "outtmpl": os.path.join(job["dir"], "%(title).100s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "format": fmt,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [pp_hook],
    }
    if audio_only:
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            streams = info.get("requested_formats") or [info]
            job["stream_count"] = len(streams)
            job["expected"] = sum(s.get("filesize") or s.get("filesize_approx") or 0 for s in streams)
            ydl.process_ie_result(info, download=True)

        files = [f for f in os.listdir(job["dir"]) if not f.endswith((".part", ".ytdl", ".temp"))]
        if not files:
            raise RuntimeError("Download finished but no file was created.")

        job["filename"] = files[0]
        job["file"] = os.path.join(job["dir"], files[0])
        job["percent"] = 100
        job["speed"] = None
        job["eta"] = None
        job["phase"] = "done"
    except Exception as e:
        job["error"] = clean_error(e)
        job["phase"] = "error"
        shutil.rmtree(job["dir"], ignore_errors=True)
    finally:
        job["touched"] = time.time()


@app.route("/api/start")
def start():
    url = request.args.get("url", "").strip()
    format_id = request.args.get("format_id", "").strip()
    if not url or not format_id:
        return jsonify({"error": "Missing url or format_id"}), 400

    with JOBS_LOCK:
        active = sum(1 for j in JOBS.values() if j["phase"] in ("starting", "downloading", "processing"))
        if active >= MAX_ACTIVE_JOBS:
            return jsonify({"error": "Server is busy with other downloads. Please try again in a minute."}), 429

        job_id = uuid.uuid4().hex
        JOBS[job_id] = {
            "phase": "starting",
            "percent": 0,
            "speed": None,
            "eta": None,
            "error": None,
            "file": None,
            "filename": None,
            "dir": tempfile.mkdtemp(),
            "bytes": {},
            "totals": {},
            "expected": 0,
            "stream_count": 1,
            "created": time.time(),
            "touched": time.time(),
        }

    threading.Thread(target=run_job, args=(job_id, url, format_id), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/progress/<job_id>")
def progress(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "Job not found (the server may have restarted). Please try again."}), 404

    return jsonify({
        "phase": job["phase"],
        "percent": job["percent"],
        "speed": job["speed"],
        "eta": job["eta"],
        "error": job["error"],
    })


@app.route("/api/file/<job_id>")
def get_file(job_id):
    job = JOBS.get(job_id)
    if not job or job["phase"] != "done" or not job["file"] or not os.path.exists(job["file"]):
        return jsonify({"error": "File not ready or expired. Please start the download again."}), 404

    return send_file(job["file"], as_attachment=True, download_name=job["filename"])


def cleaner():
    """Deletes old files so the server disk never fills up."""
    while True:
        time.sleep(60)
        now = time.time()
        for job_id, job in list(JOBS.items()):
            finished = job["phase"] in ("done", "error")
            too_old = (finished and now - job["touched"] > FINISHED_TTL) or (now - job["created"] > HARD_TTL)
            if too_old:
                shutil.rmtree(job["dir"], ignore_errors=True)
                JOBS.pop(job_id, None)


threading.Thread(target=cleaner, daemon=True).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
