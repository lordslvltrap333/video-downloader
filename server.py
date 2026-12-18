import os
import shutil
import subprocess
import tempfile

import yt_dlp
from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS

app = Flask(__name__)

# Set ALLOWED_ORIGIN on Render to your blog, e.g. https://yourblog.blogspot.com
allowed_origin = os.environ.get("ALLOWED_ORIGIN", "*")
CORS(app, origins=[allowed_origin] if allowed_origin != "*" else "*")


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
        return jsonify({"error": str(e)}), 400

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


@app.route("/api/download")
def download():
    url = request.args.get("url", "").strip()
    format_id = request.args.get("format_id", "").strip()
    if not url or not format_id:
        return jsonify({"error": "Missing url or format_id"}), 400

    tmp_dir = tempfile.mkdtemp()

    opts = {
        "outtmpl": os.path.join(tmp_dir, "%(title)s.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
    }
    if format_id == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        opts["format"] = f"{format_id}+bestaudio/best"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
    except Exception as e:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return jsonify({"error": str(e)}), 400

    filename = os.listdir(tmp_dir)[0]
    path = os.path.join(tmp_dir, filename)

    @after_this_request
    def cleanup(response):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return response

    return send_file(path, as_attachment=True, download_name=filename)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
