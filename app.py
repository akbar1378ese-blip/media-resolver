"""
media-resolver — tiny yt-dlp HTTP service for the Telegram bot.

Endpoints (all require ?key= or x-api-key):
  GET /                      -> health
  GET /prepare?url=&q=&audio= -> JSON {ok, title, thumb, kind, stream, direct}
  GET /dl?url=&q=&audio=      -> the media file itself (range requests supported)

The bot calls /prepare to get metadata + a ready-to-send URL, and hands the
returned URL to Telegram. For Instagram / X / Pinterest the direct CDN link is
returned (Telegram can fetch it), everything else is proxied through /dl.
"""

import os
import re
import json
import shutil
import tempfile
import threading
import subprocess
import asyncio
from urllib.parse import quote

from flask import Flask, request, jsonify, send_file, abort

from yt_dlp import YoutubeDL

app = Flask(__name__)

KEY = os.environ.get("RESOLVER_KEY", "").strip()
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or "").rstrip("/")
WORK = "/tmp/ytdl"
os.makedirs(WORK, exist_ok=True)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

# hosts whose CDN links are not IP-locked AND are reliably muxed (video+audio).
# Instagram/Facebook CDN mp4s are often video-only DASH fragments; those must be
# proxied through /dl so yt-dlp+ffmpeg can merge audio+video.
DIRECT_HOSTS = (
    "video.twimg.com",
    "pbs.twimg.com",
    "pinimg.com",
)

MAX_BYTES = 48 * 1024 * 1024  # telegram bot api upload ceiling (50 MB)


def authorised() -> bool:
    if not KEY:
        return True
    return request.headers.get("x-api-key") == KEY or request.args.get("key") == KEY


def public_base() -> str:
    if PUBLIC_URL:
        return PUBLIC_URL.rstrip("/")
    proto = (request.headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip()
    host = request.headers.get("Host") or request.host
    return f"{proto}://{host}".rstrip("/")


def ydl_opts(quality: str, audio: bool, outtmpl: str | None = None) -> dict:
    q = re.sub(r"\D", "", quality or "") or "720"
    if audio:
        fmt = "ba/b"
    else:
        fmt = (f"bv*[height<={q}]+ba/b[height<={q}]/bv*[height<={q}]+ba/b")

    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "retries": 2,
        "fragment_retries": 2,
        "socket_timeout": 30,
        "format": fmt,
        "merge_output_format": "mp4",
        "restrictfilenames": False,
        "http_headers": {"User-Agent": UA},
        "extractor_args": {
            "youtube": {
                "player_client": ["ios", "android", "tv_embedded", "web_creator", "mweb"],
            }
        },
    }
    proxy = os.environ.get("YTDLP_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    # proxy is applied by callers only when needed (e.g. YouTube) to avoid slowing Instagram
    if proxy and os.environ.get("YTDLP_PROXY_ALL") == "1":
        opts["proxy"] = proxy
    cookiefile = os.environ.get("COOKIE_FILE")
    if cookiefile and os.path.exists(cookiefile):
        opts["cookiefile"] = cookiefile
    if outtmpl:
        opts["outtmpl"] = outtmpl
    if audio:
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    return opts


def _is_youtube(url: str) -> bool:
    u = (url or "").lower()
    return "youtube.com" in u or "youtu.be" in u or u.startswith("ytsearch")


def _apply_proxy(opts: dict, url: str) -> dict:
    proxy = os.environ.get("YTDLP_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    # Only proxy YouTube (bot-check on datacenter IPs). Never proxy Instagram/others.
    if proxy and _is_youtube(url):
        opts["proxy"] = proxy
    return opts


def _has(v, bad=("none",)):
    return v not in (None, "", *bad)


def pick_best(formats: list, audio: bool):
    """Pick the best muxed (or audio) format we can hand to Telegram."""
    if not formats:
        return None
    if audio:
        cands = [f for f in formats if _has(f.get("acodec")) and not _has(f.get("vcodec"))]
        cands.sort(key=lambda f: f.get("abr") or f.get("tbr") or 0, reverse=True)
        return cands[0] if cands else None

    muxed = [f for f in formats
             if _has(f.get("vcodec")) and _has(f.get("acodec"))
             and f.get("ext") in ("mp4", "webm", "m4a")]
    if muxed:
        muxed.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        for f in muxed:
            size = f.get("filesize") or f.get("filesize_approx") or 0
            if not size or size <= MAX_BYTES:
                return f
        return muxed[-1]

    # no confirmed muxed stream: prefer progressive/unknown mp4 (instagram-style)
    progressive = [f for f in formats if (f.get("ext") in ("mp4", "m4a")) and not str(f.get("format_id", "")).startswith("dash-")]
    if progressive:
        progressive.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        return progressive[0]

    video = [f for f in formats if _has(f.get("vcodec"))]
    if video:
        video.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        return video[0]
    return formats[-1]


@app.get("/")
def health():
    return jsonify(ok=True, service="media-resolver", auth=bool(KEY), base=public_base())


@app.get("/prepare")
def prepare():
    if not authorised():
        abort(403)
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify(ok=False, error="url required"), 400
    quality = request.args.get("q") or "720"
    audio = request.args.get("audio") == "1"

    def _extract(opts):
        with YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)

    try:
        info = _extract(_apply_proxy(ydl_opts(quality, audio), url))
    except Exception as e:  # noqa: BLE001
        msg = str(e) or repr(e)
        tried = [msg]
        info = None
        is_botcheck = "Sign in" in msg or "bot" in msg.lower() or "cookies" in msg.lower()
        has_proxy = bool(os.environ.get("YTDLP_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY"))
        has_cookies = bool(os.environ.get("COOKIE_FILE"))
        # bot-check on datacenter IP without proxy/cookies: fail fast (retries won't help)
        if is_botcheck and _is_youtube(url) and not has_proxy and not has_cookies:
            return jsonify(ok=False, error=("YouTube bot-check on server IP (no proxy/cookies). " + (tried[-1] or ""))[:400]), 502
        # bot-check / sign-in -> try alternate youtube clients
        if is_botcheck:
            for clients in (["android_music"], ["tv"]):
                try:
                    opts = _apply_proxy(ydl_opts(quality, audio), url)
                    opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = clients
                    info = _extract(opts)
                    break
                except Exception as e2:
                    tried.append(str(e2) or repr(e2))
        if info is None:
            try:
                opts = _apply_proxy(ydl_opts(quality, audio), url)
                opts.pop("extractor_args", None)
                opts["format"] = "b[height<=720]+ba/b/best" if not audio else "ba/b"
                info = _extract(opts)
            except Exception as e2:
                tried.append(str(e2) or repr(e2))
                return jsonify(ok=False, error=(tried[-1] or tried[0])[:400]), 502

    if not info:
        return jsonify(ok=False, error="no info"), 502
    if info.get("_type") == "playlist" and info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if not entries:
            return jsonify(ok=False, error="empty playlist"), 502
        info = entries[0]

    title = info.get("title") or info.get("description") or "media"
    thumb = info.get("thumbnail")
    ext = (info.get("ext") or "").lower()

    # photo / slideshow post
    if not audio and ext in ("jpg", "jpeg", "png", "webp"):
        direct = info.get("url")
        if direct:
            return jsonify(ok=True, kind="photo", title=title, thumb=thumb, direct=direct, items=[direct])

    best = pick_best(info.get("formats") or [], audio)
    direct = None
    if best:
        direct = best.get("url")
        if direct and not any(h in direct for h in DIRECT_HOSTS):
            direct = None  # IP locked, must proxy

    proxy = f"{public_base()}/dl?url={quote(url, safe='')}&q={quality}&audio={1 if audio else 0}"
    if KEY:
        proxy += f"&key={quote(KEY, safe='')}"

    if audio and not (info.get("formats") or []):
        pass

    return jsonify(
        ok=True,
        kind="audio" if audio else "video",
        title=title,
        description=(info.get("description") or "")[:500],
        uploader=info.get("uploader") or info.get("channel") or "",
        thumb=thumb,
        duration=info.get("duration"),
        direct=direct,
        stream=proxy,
        height=(best or {}).get("height"),
    )


def _trim_audio(src: str, dst: str, seconds: int = 45) -> str:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", src, "-t", str(seconds), "-vn", "-ac", "1", "-ar", "44100",
        "-b:a", "96k", dst,
    ]
    subprocess.run(cmd, check=True, timeout=60)
    return dst


@app.get("/recognize")
def recognize():
    if not authorised():
        abort(403)
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify(ok=False, error="url required"), 400

    folder = tempfile.mkdtemp(dir=WORK)
    outtmpl = os.path.join(folder, "src.%(ext)s")
    try:
        opts = _apply_proxy(ydl_opts("720", True, outtmpl), url)
        # prefer short download; still need a real file for shazam
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            path = ydl.prepare_filename(info)
        # postprocessor may have produced mp3
        mp3 = os.path.splitext(path)[0] + ".mp3"
        if os.path.exists(mp3):
            path = mp3
        if not os.path.exists(path):
            files = [f for f in os.listdir(folder) if not f.endswith(".part")]
            if not files:
                raise RuntimeError("nothing downloaded")
            path = os.path.join(folder, files[0])

        sample = os.path.join(folder, "sample.mp3")
        _trim_audio(path, sample, seconds=45)

        from shazamio import Shazam

        async def _rec():
            shazam = Shazam()
            return await shazam.recognize(sample)

        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(_rec())
        finally:
            try:
                loop.close()
            except Exception:
                pass

        track = (result or {}).get("track") or {}
        title = track.get("title")
        artist = track.get("subtitle")
        if not title:
            return jsonify(ok=False, error="not recognized", raw=(result or {})), 404

        images = track.get("images") or {}
        share = track.get("share") or {}
        return jsonify(
            ok=True,
            title=title,
            artist=artist,
            cover=images.get("coverart") or images.get("background"),
            shazam_url=share.get("href"),
            isrc=track.get("isrc"),
        )
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error=(str(e) or repr(e))[:400]), 502
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@app.get("/dl")
def dl():
    if not authorised():
        abort(403)
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify(ok=False, error="url required"), 400
    quality = request.args.get("q") or "720"
    audio = request.args.get("audio") == "1"

    folder = tempfile.mkdtemp(dir=WORK)
    outtmpl = os.path.join(folder, "media.%(ext)s")
    try:
        with YoutubeDL(_apply_proxy(ydl_opts(quality, audio, outtmpl), url)) as ydl:
            info = ydl.extract_info(url, download=True)
            path = ydl.prepare_filename(info)
        if audio:
            path = os.path.splitext(path)[0] + ".mp3"
        if not os.path.exists(path):
            files = [f for f in os.listdir(folder) if not f.endswith(".part")]
            if not files:
                raise RuntimeError("nothing downloaded")
            path = os.path.join(folder, files[0])
    except Exception as e:  # noqa: BLE001
        # one retry with simpler options
        shutil.rmtree(folder, ignore_errors=True)
        folder = tempfile.mkdtemp(dir=WORK)
        outtmpl = os.path.join(folder, "media.%(ext)s")
        try:
            opts = _apply_proxy(ydl_opts(quality, audio, outtmpl), url)
            opts.pop("extractor_args", None)
            opts["format"] = "b[height<=720]+ba/b/best" if not audio else "ba/b"
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                path = ydl.prepare_filename(info)
            if audio:
                path = os.path.splitext(path)[0] + ".mp3"
            if not os.path.exists(path):
                files = [f for f in os.listdir(folder) if not f.endswith(".part")]
                if not files:
                    raise RuntimeError("nothing downloaded")
                path = os.path.join(folder, files[0])
        except Exception as e2:
            shutil.rmtree(folder, ignore_errors=True)
            return jsonify(ok=False, error=(str(e2) or repr(e2))[:400]), 502

    size = os.path.getsize(path)
    if size > MAX_BYTES:
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify(ok=False, error=f"file too big ({size // 1048576}MB)"), 413

    ext = os.path.splitext(path)[1].lstrip(".")
    name = re.sub(r"[^\w\-. \u0600-\u06FF]", "_", (info.get("title") or "media"))[:60]
    mimetype = "audio/mpeg" if audio or ext == "mp3" else "video/mp4"

    threading.Timer(180, lambda: shutil.rmtree(folder, ignore_errors=True)).start()
    return send_file(path, mimetype=mimetype, as_attachment=False,
                     download_name=f"{name}.{ext}", conditional=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True)
