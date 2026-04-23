#!/usr/bin/env python3
"""
MediaDrop - Web-based media downloader
Supports YouTube, SoundCloud, and Spotify (via YouTube search)

Install:  pip install flask yt-dlp requests
Run:      python app.py
Open:     http://localhost:8080
"""

from flask import Flask, request, jsonify, send_from_directory, render_template
import yt_dlp
import requests
import re
import os
import threading
import uuid
from pathlib import Path

app = Flask(__name__, template_folder="templates")
DOWNLOAD_DIR = Path("downloads")
DOWNLOAD_DIR.mkdir(exist_ok=True)

jobs = {}


def detect_platform(url):
    u = url.lower()
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "spotify.com" in u:
        return "spotify"
    if "soundcloud.com" in u:
        return "soundcloud"
    return "generic"


def resolve_spotify(url):
    try:
        r = requests.get(
            "https://open.spotify.com/oembed?url=" + url, timeout=10
        )
        r.raise_for_status()
        title = r.json().get("title", "")
        return re.sub(r"\s*-\s*", " ", title)
    except Exception:
        return None


def find_final_file(stem, prefer_ext=None):
    """
    After yt-dlp + FFmpeg finish, find the actual output file by stem name.
    FFmpeg may have changed the extension (e.g. .webm -> .mp3).
    """
    # Priority order: preferred ext first, then mp3, mp4, then anything
    candidates = list(DOWNLOAD_DIR.glob(stem + ".*"))
    if not candidates:
        # fallback: fuzzy match (handles minor title sanitisation differences)
        candidates = [f for f in DOWNLOAD_DIR.iterdir()
                      if f.stem.startswith(stem[:30])]
    if not candidates:
        return None
    if prefer_ext:
        for c in candidates:
            if c.suffix.lower() == "." + prefer_ext:
                return c.name
    for ext in (".mp3", ".mp4", ".m4a", ".opus", ".ogg"):
        for c in candidates:
            if c.suffix.lower() == ext:
                return c.name
    return candidates[0].name


def run_download(job_id, url, mode):
    jobs[job_id]["status"] = "downloading"
    platform = detect_platform(url)
    audio_only = mode == "audio"

    raw_stem = [None]   # mutable closure to capture stem from hook

    def progress_hook(d):
        if d["status"] == "downloading":
            pct = d.get("_percent_str", "0%").strip().replace("%", "")
            try:
                jobs[job_id]["progress"] = float(pct)
            except ValueError:
                pass
            jobs[job_id]["speed"] = d.get("_speed_str", "").strip()
            jobs[job_id]["eta"] = d.get("_eta_str", "").strip()
        elif d["status"] == "finished":
            # Capture stem of the raw downloaded file (before FFmpeg conversion)
            raw_stem[0] = Path(d["filename"]).stem

    if platform == "spotify":
        query = resolve_spotify(url)
        if not query:
            jobs[job_id]["status"] = "error"
            jobs[job_id]["error"] = "Could not resolve Spotify track metadata."
            return
        jobs[job_id]["info"] = "Spotify -> searching YouTube for: " + query
        actual_url = "ytsearch1:" + query + " official audio"
    else:
        actual_url = url

    if audio_only or platform in ("soundcloud", "spotify"):
        fmt = "bestaudio/best"
        postprocessors = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
        prefer_ext = "mp3"
    else:
        quality_map = {
            "best":  "bestvideo+bestaudio/best",
            "1080p": "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
            "720p":  "bestvideo[height<=720]+bestaudio/best[height<=720]",
            "480p":  "bestvideo[height<=480]+bestaudio/best[height<=480]",
        }
        fmt = quality_map.get(jobs[job_id].get("quality", "best"), "bestvideo+bestaudio/best")
        postprocessors = []
        prefer_ext = "mp4"

    ydl_opts = {
        "format": fmt,
        "outtmpl": str(DOWNLOAD_DIR / "%(title)s.%(ext)s"),
        "postprocessors": postprocessors,
        "progress_hooks": [progress_hook],
        "merge_output_format": "mp4" if not audio_only else None,
        "quiet": True,
        "no_warnings": True,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(actual_url, download=True)
            if info and "title" in info:
                jobs[job_id]["title"] = info.get("title", "")
                jobs[job_id]["thumbnail"] = info.get("thumbnail", "")
                jobs[job_id]["duration"] = info.get("duration_string", "")

        # Resolve the final filename AFTER FFmpeg has run
        stem = raw_stem[0] or (jobs[job_id].get("title", "")[:80])
        final = find_final_file(stem, prefer_ext=prefer_ext)
        jobs[job_id]["filename"] = final or (stem + "." + prefer_ext)
        jobs[job_id]["status"] = "done"
        jobs[job_id]["progress"] = 100
    except Exception as e:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"] = str(e)


@app.route("/api/download", methods=["POST"])
def start_download():
    data = request.json
    url = (data.get("url") or "").strip()
    mode = data.get("mode", "video")
    quality = data.get("quality", "best")

    if not url:
        return jsonify({"error": "No URL provided"}), 400

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
        "status": "queued",
        "progress": 0,
        "url": url,
        "mode": mode,
        "quality": quality,
        "platform": detect_platform(url),
        "filename": None,
        "title": "",
        "thumbnail": "",
        "speed": "",
        "eta": "",
        "error": "",
        "info": "",
    }

    t = threading.Thread(target=run_download, args=(job_id, url, mode), daemon=True)
    t.start()
    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def job_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(job)


@app.route("/api/file/<job_id>")
def serve_file(job_id):
    job = jobs.get(job_id)
    if not job or not job.get("filename"):
        return jsonify({"error": "File not ready"}), 404
    filepath = DOWNLOAD_DIR / job["filename"]
    if not filepath.exists():
        # Last-resort scan: find any new file whose name contains part of the title
        title_fragment = job.get("title", "")[:20]
        matches = [f for f in DOWNLOAD_DIR.iterdir()
                   if title_fragment and title_fragment[:15] in f.name]
        if matches:
            job["filename"] = matches[0].name
        else:
            return jsonify({"error": "File not found on disk"}), 404
    return send_from_directory(DOWNLOAD_DIR.resolve(), job["filename"], as_attachment=True)


@app.route("/downloads/<filename>")
def download_file(filename):
    return send_from_directory(DOWNLOAD_DIR.resolve(), filename, as_attachment=True)


@app.route("/")
def index():
    return render_template("index.html")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print("\n  MediaDrop running on port " + str(port) + "\n")
    app.run(host="0.0.0.0", port=port, debug=False)
