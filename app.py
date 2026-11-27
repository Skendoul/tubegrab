#!/usr/bin/env python3
"""
TubeGrab - local web app to download YouTube videos & playlists in high quality,
with subtitle selection.

Run:  python app.py   ->  opens http://127.0.0.1:5000
"""

import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser

try:
    from flask import Flask, jsonify, request, send_from_directory, Response
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled
except ImportError:
    sys.exit("Missing packages. Run:  pip install -r requirements.txt")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")


# ---------------------------------------------------------------- auth
#
# When deployed remotely (not on 127.0.0.1), this app is gated behind a
# single shared password set via the AUTH_PASSWORD env var. Set it on your
# hosting provider's dashboard as a secret. If AUTH_PASSWORD is unset, auth
# is skipped (used for pure local runs on your own machine).

AUTH_PASSWORD = os.environ.get("AUTH_PASSWORD", "").strip()
AUTH_USER = os.environ.get("AUTH_USER", "tubegrab").strip()


# ---------------------------------------------------------------- cookies
#
# Cloud-host IPs (Render, AWS, etc.) get flagged by YouTube's bot-check far
# more than home connections. Fix: export your own YouTube cookies (while
# logged in, in Netscape cookie-file format, e.g. via the "Get cookies.txt
# LOCALLY" browser extension) and set their full contents as the YT_COOKIES
# env var on the host. If set, yt-dlp uses them to look like a real browser.

COOKIE_FILE = None
_yt_cookies = os.environ.get("YT_COOKIES", "").strip()
if _yt_cookies:
    COOKIE_FILE = os.path.join(BASE_DIR, ".yt_cookies.txt")
    with open(COOKIE_FILE, "w", encoding="utf-8") as _f:
        _f.write(_yt_cookies + "\n")


def _unauthorized():
    return Response(
        "Authentication required.", 401,
        {"WWW-Authenticate": 'Basic realm="TubeGrab"'},
    )


@app.before_request
def require_auth():
    if not AUTH_PASSWORD:
        return None
    auth = request.authorization
    if not auth or auth.username != AUTH_USER or auth.password != AUTH_PASSWORD:
        return _unauthorized()
    return None


jobs: dict[str, dict] = {}
job_order: list[str] = []
jobs_lock = threading.Lock()
job_queue: "queue.Queue[str]" = queue.Queue()


# ---------------------------------------------------------------- config

def load_config() -> dict:
    cfg = {"download_dir": os.path.join(BASE_DIR, "downloads")}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return cfg


def save_config() -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


config = load_config()


# ---------------------------------------------------------------- helpers

def clean_err(e) -> str:
    msg = ANSI_RE.sub("", str(e))
    msg = msg.replace("ERROR: ", "").strip()
    return msg[:400]


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def pick_thumb(info) -> str | None:
    if not info:
        return None
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    for t in reversed(thumbs):
        if t.get("url"):
            return t["url"]
    return None


def sub_list(d) -> list[dict]:
    out = []
    for code, tracks in (d or {}).items():
        if code == "live_chat":
            continue
        name = next((t.get("name") for t in tracks or [] if t.get("name")), None) or code
        out.append({"code": code, "name": name})
    out.sort(key=lambda x: x["name"].lower())
    return out


def describe_formats(sample) -> dict:
    if not sample:
        return {"heights": [2160, 1440, 1080, 720, 480, 360], "subs": [], "auto_subs": []}
    heights = sorted(
        {f["height"] for f in sample.get("formats") or []
         if f.get("height") and f.get("vcodec") not in (None, "none")},
        reverse=True,
    )
    return {
        "heights": heights,
        "subs": sub_list(sample.get("subtitles")),
        "auto_subs": sub_list(sample.get("automatic_captions")),
    }


def open_folder(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    system = platform.system()
    if system == "Windows":
        os.startfile(path)  # type: ignore[attr-defined]
    elif system == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


# ---------------------------------------------------------------- job runner

class JobLogger:
    def __init__(self, job):
        self.job = job

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        self.job["errors"].append(clean_err(msg)[:300])


def build_opts(job: dict) -> dict:
    out_dir = job["download_dir"]
    audio = job["quality"] == "audio"
    ffmpeg = has_ffmpeg()

    def progress_hook(d):
        if job["cancel"]:
            raise DownloadCancelled("Cancelled by user")
        info = d.get("info_dict") or {}
        if info.get("title"):
            job["current"] = info["title"]
        idx = info.get("playlist_autonumber") or info.get("playlist_index")
        if idx:
            job["item_index"] = idx
        if info.get("n_entries"):
            job["item_total"] = info["n_entries"]
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            got = d.get("downloaded_bytes") or 0
            job["percent"] = round(got * 100 / total, 1) if total else None
            job["speed"] = d.get("speed")
            job["eta"] = d.get("eta")
            if info.get("vcodec") == "none":
                job["stage"] = "Downloading audio"
            elif info.get("acodec") == "none":
                job["stage"] = "Downloading video"
            else:
                job["stage"] = "Downloading"
        elif d["status"] == "finished":
            job["percent"] = 100
            job["speed"] = None
            job["eta"] = None
            job["stage"] = "Processing"

    pp_names = {
        "Merger": "Merging video + audio",
        "FFmpegMerger": "Merging video + audio",
        "FFmpegExtractAudio": "Converting to MP3",
        "FFmpegEmbedSubtitle": "Embedding subtitles",
        "FFmpegSubtitlesConvertor": "Converting subtitles",
        "FFmpegMetadata": "Writing metadata",
    }

    def pp_hook(d):
        if job["cancel"]:
            raise DownloadCancelled("Cancelled by user")
        if d.get("status") == "started":
            job["stage"] = pp_names.get(d.get("postprocessor"), "Processing")

    def post_hook(filename):
        job["done_items"] += 1
        job["files"].append(os.path.basename(filename))

    def match_filter(info, *args, **kwargs):
        if job["cancel"]:
            raise DownloadCancelled("Cancelled by user")
        return None

    opts = {
        "outtmpl": os.path.join(
            out_dir,
            "%(playlist_title|)s",
            "%(playlist_index&{} - |)s%(title)s [%(id)s].%(ext)s",
        ),
        "ignoreerrors": True,
        "noplaylist": False,
        "continuedl": True,
        "retries": 10,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 4,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [pp_hook],
        "post_hooks": [post_hook],
        "match_filter": match_filter,
        "logger": JobLogger(job),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
    }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    if job.get("playlist_items"):
        opts["playlist_items"] = job["playlist_items"]

    pps = []
    if audio:
        opts["format"] = "bestaudio/best"
        if ffmpeg:
            pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                        "preferredquality": "320"})
    else:
        q = job["quality"]
        if q == "best":
            opts["format"] = "bestvideo*+bestaudio/best"
        else:
            h = int(q)
            opts["format"] = f"bestvideo*[height<={h}]+bestaudio/best[height<={h}]/best"
        opts["merge_output_format"] = job["container"]

    subs = job.get("subs") or []
    if subs:
        opts["writesubtitles"] = True
        opts["writeautomaticsub"] = bool(job.get("auto_subs"))
        opts["subtitleslangs"] = subs
        opts["subtitlesformat"] = "srt/vtt/best"
        opts["sleep_interval_subtitles"] = 1  # avoid HTTP 429 on big playlists
        if ffmpeg:
            pps.append({"key": "FFmpegSubtitlesConvertor", "format": "srt",
                        "when": "before_dl"})
            if not audio and job["sub_mode"] in ("embed", "both"):
                pps.append({"key": "FFmpegEmbedSubtitle",
                            "already_have_subtitle": job["sub_mode"] == "both"})

    if ffmpeg:
        pps.append({"key": "FFmpegMetadata", "add_metadata": True})
    opts["postprocessors"] = pps
    return opts


def run_job(job: dict) -> None:
    job["status"] = "running"
    job["stage"] = "Starting"
    job["started"] = time.time()
    try:
        os.makedirs(job["download_dir"], exist_ok=True)
        with yt_dlp.YoutubeDL(build_opts(job)) as ydl:
            ydl.download([job["url"]])
        if job["cancel"]:
            job["status"] = "cancelled"
        elif job["errors"] and not job["files"]:
            job["status"] = "error"
        elif job["errors"]:
            job["status"] = "partial"
        else:
            job["status"] = "done"
    except DownloadCancelled:
        job["status"] = "cancelled"
    except Exception as e:  # noqa: BLE001
        job["errors"].append(clean_err(e))
        job["status"] = "error"
    finally:
        job["finished"] = time.time()
        job["stage"] = ""
        job["speed"] = None
        job["eta"] = None


def worker() -> None:
    while True:
        jid = job_queue.get()
        job = jobs.get(jid)
        if job and job["status"] == "queued" and not job["cancel"]:
            run_job(job)
        job_queue.task_done()


# ---------------------------------------------------------------- routes

@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/status")
def api_status():
    return jsonify(
        ffmpeg=has_ffmpeg(),
        deno=shutil.which("deno") is not None,
        ytdlp_version=yt_dlp.version.__version__,
        download_dir=config["download_dir"],
    )


@app.post("/api/settings")
def api_settings():
    path = ((request.json or {}).get("download_dir") or "").strip()
    if not path:
        return jsonify(error="Folder path empty."), 400
    path = os.path.abspath(os.path.expanduser(path))
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        return jsonify(error=f"Cannot use folder: {e}"), 400
    config["download_dir"] = path
    save_config()
    return jsonify(download_dir=path)


@app.post("/api/info")
def api_info():
    url = ((request.json or {}).get("url") or "").strip()
    if not url:
        return jsonify(error="Paste a link first."), 400

    base = {"quiet": True, "no_warnings": True, "skip_download": True}
    if COOKIE_FILE:
        base["cookiefile"] = COOKIE_FILE
    try:
        with yt_dlp.YoutubeDL({**base, "extract_flat": "in_playlist"}) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=clean_err(e)), 400
    if not info:
        return jsonify(error="Nothing found at that link."), 400

    result = {"url": url}
    if info.get("_type") == "playlist" or info.get("entries") is not None:
        entries = [e for e in list(info.get("entries") or []) if e]
        result.update(
            is_playlist=True,
            title=info.get("title") or "Playlist",
            uploader=info.get("uploader") or info.get("channel") or "",
            count=len(entries),
            duration=sum(e.get("duration") or 0 for e in entries) or None,
            items=[{"index": i + 1, "title": e.get("title") or e.get("id"),
                    "duration": e.get("duration")} for i, e in enumerate(entries)],
        )
        # inspect first reachable video for qualities & subtitle tracks
        sample = None
        for e in entries[:3]:
            u = e.get("url") or e.get("webpage_url")
            if not u:
                continue
            try:
                with yt_dlp.YoutubeDL({**base, "noplaylist": True}) as ydl:
                    sample = ydl.extract_info(u, download=False)
                break
            except Exception:  # noqa: BLE001
                continue
        result["thumbnail"] = pick_thumb(info) or pick_thumb(sample)
    else:
        sample = info
        result.update(
            is_playlist=False,
            title=info.get("title") or "Video",
            uploader=info.get("uploader") or info.get("channel") or "",
            count=1,
            duration=info.get("duration"),
            items=[],
            thumbnail=pick_thumb(info),
        )
    result.update(describe_formats(sample))
    return jsonify(result)


@app.post("/api/download")
def api_download():
    data = request.json or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify(error="No link."), 400

    quality = str(data.get("quality") or "best")
    if quality not in ("best", "audio") and not quality.isdigit():
        quality = "best"
    container = data.get("container") if data.get("container") in ("mp4", "mkv") else "mkv"
    sub_mode = data.get("sub_mode") if data.get("sub_mode") in ("embed", "separate", "both") else "embed"
    subs = [s for s in (data.get("subs") or []) if isinstance(s, str) and re.fullmatch(r"[\w\-]+", s)]
    items = (data.get("playlist_items") or "").strip()
    if items and not re.fullmatch(r"[\d,\-: ]+", items):
        return jsonify(error="Bad playlist range."), 400

    jid = uuid.uuid4().hex[:10]
    job = {
        "id": jid,
        "url": url,
        "title": data.get("title") or url,
        "thumbnail": data.get("thumbnail"),
        "is_playlist": bool(data.get("is_playlist")),
        "quality": quality,
        "container": container,
        "subs": subs,
        "auto_subs": bool(data.get("auto_subs")),
        "sub_mode": sub_mode,
        "playlist_items": items,
        "download_dir": config["download_dir"],
        "status": "queued",
        "stage": "Waiting",
        "current": "",
        "percent": None,
        "speed": None,
        "eta": None,
        "item_index": 0,
        "item_total": int(data.get("expected_total") or 1),
        "done_items": 0,
        "files": [],
        "errors": [],
        "cancel": False,
        "created": time.time(),
    }
    with jobs_lock:
        jobs[jid] = job
        job_order.insert(0, jid)
    job_queue.put(jid)
    return jsonify(id=jid)


@app.get("/api/jobs")
def api_jobs():
    with jobs_lock:
        out = [{k: v for k, v in jobs[j].items() if k != "cancel"}
               for j in job_order if j in jobs]
    return jsonify(out)


@app.post("/api/jobs/<jid>/cancel")
def api_cancel(jid):
    job = jobs.get(jid)
    if not job:
        return jsonify(error="Not found"), 404
    job["cancel"] = True
    if job["status"] == "queued":
        job["status"] = "cancelled"
    return jsonify(ok=True)


@app.delete("/api/jobs/<jid>")
def api_remove(jid):
    with jobs_lock:
        job = jobs.get(jid)
        if job and job["status"] not in ("running", "queued"):
            jobs.pop(jid, None)
            job_order.remove(jid)
    return jsonify(ok=True)


@app.post("/api/jobs/clear")
def api_clear():
    with jobs_lock:
        for jid in list(job_order):
            if jobs[jid]["status"] not in ("running", "queued"):
                jobs.pop(jid, None)
                job_order.remove(jid)
    return jsonify(ok=True)


@app.post("/api/open-folder")
def api_open_folder():
    try:
        open_folder(config["download_dir"])
    except Exception as e:  # noqa: BLE001
        return jsonify(error=clean_err(e)), 500
    return jsonify(ok=True)


# ---------------------------------------------------------------- main

if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "127.0.0.1")
    url = f"http://127.0.0.1:{port}"
    print(f"\n  TubeGrab running at {url}\n  Downloads -> {config['download_dir']}\n  Ctrl+C to stop.\n")
    if AUTH_PASSWORD:
        print(f"  Password-protected (user: {AUTH_USER})\n")
    if not os.environ.get("NO_BROWSER") and host == "127.0.0.1":
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host=host, port=port, debug=False, threaded=True)
