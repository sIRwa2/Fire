"""Instagram, Reddit, YouTube and Vimeo media downloader: paste a link, pick media, download."""
import io
import os
import re
import shutil
import tempfile
import zipfile
from urllib.parse import urlparse

import requests
from flask import Flask, Response, abort, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException
from yt_dlp import YoutubeDL
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.extractor.instagram import InstagramIE

import reddit
import vimeo
import youtube

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIES = os.environ.get("IG_COOKIES", os.path.join(BASE_DIR, "cookies.txt"))
REDDIT_COOKIES = os.environ.get("REDDIT_COOKIES", os.path.join(BASE_DIR, "reddit-cookies.txt"))
YT_COOKIES = os.environ.get("YT_COOKIES", os.path.join(BASE_DIR, "youtube-cookies.txt"))
VIMEO_COOKIES = os.environ.get("VIMEO_COOKIES", os.path.join(BASE_DIR, "vimeo-cookies.txt"))
# The cookie file each site reads, by the name the panel and /api/cookies use,
# and the domain a pasted export must contain cookies for to be accepted.
COOKIE_FILES = {"instagram": COOKIES, "reddit": REDDIT_COOKIES, "youtube": YT_COOKIES,
                "vimeo": VIMEO_COOKIES}
COOKIE_DOMAINS = {"instagram": "instagram.com", "reddit": "reddit.com", "youtube": "youtube.com",
                  "vimeo": "vimeo.com"}
MAX_COOKIES_BYTES = 256 * 1024
# What /api/file will fetch: the CDNs that serve media and thumbnails, plus the
# YouTube and Vimeo page URLs that merged downloads hand to yt-dlp.
ALLOWED_HOST_SUFFIXES = (".cdninstagram.com", ".fbcdn.net", ".redd.it", ".ytimg.com", ".vimeocdn.com")
YOUTUBE_HOSTS = ("youtube.com", "www.youtube.com", "youtu.be")
# Page URLs only yt-dlp may fetch (merge=1), never proxied as a file.
ALLOWED_HOSTS = YOUTUBE_HOSTS + vimeo.HOSTS
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

# yt-dlp format selectors a merged download may ask for, by key. Reddit's DASH
# manifests only ever have one of each stream, so "video" fits them as well.
FORMATS = {
    "video": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
    "video-max": "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b",
    "audio": "ba[ext=m4a]/ba/b",
}
MIME = {"mp4": "video/mp4", "m4a": "audio/mp4", "webm": "video/webm", "mkv": "video/x-matroska"}

app = Flask(__name__, static_folder=None)


class CapturingInstagramIE(InstagramIE):
    """Reuses yt-dlp's fetching/auth but keeps the raw post data, so photos are included too."""

    def _extract_product(self, product_info, video_id=None, get_comments=True):
        self.captured = product_info
        return {"_type": "playlist", "entries": []}


def _best(candidates):
    candidates = [c for c in candidates or [] if c.get("url")]
    return max(candidates, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0), default=None)


def _media_items(product_info):
    nodes = product_info.get("carousel_media") or [product_info]
    shortcode = product_info.get("code") or "instagram"
    items = []
    for i, node in enumerate(nodes, 1):
        image = _best((node.get("image_versions2") or {}).get("candidates"))
        video = _best(node.get("video_versions"))
        if not image and not video:
            continue
        is_video = video is not None
        items.append({
            "index": i,
            "type": "video" if is_video else "image",
            "url": (video or image)["url"],
            "thumbnail": image["url"] if image else None,
            "width": (video or image).get("width"),
            "height": (video or image).get("height"),
            "filename": f"{shortcode}_{i}.{'mp4' if is_video else 'jpg'}",
        })
    return items


def fetch_post(url):
    opts = {"quiet": True, "no_warnings": True}
    if os.path.isfile(COOKIES):
        # yt-dlp writes the jar back to this file when it closes, with whatever
        # Instagram's answer changed: refreshed tokens, or a session it rejected
        # dropped. So the folder has to be writable (a read-only mount fails the
        # request at exit), and a "may be expired" after a paste means the site
        # threw the session out.
        opts["cookiefile"] = COOKIES
    with YoutubeDL(opts) as ydl:
        ie = CapturingInstagramIE(ydl)
        ie.captured = None
        ie.extract(url)
        info = ie.captured
    if not info:
        raise RuntimeError("No media found in this post.")
    user = info.get("user") or info.get("owner") or {}
    caption = (info.get("caption") or {}).get("text") or ""
    return {
        "shortcode": info.get("code"),
        "username": user.get("username"),
        "caption": caption[:300],
        "items": _media_items(info),
    }


def _host(url):
    return (urlparse(url).hostname or "").lower()


def _check_cdn_url(url):
    host = _host(url)
    if urlparse(url).scheme != "https" or not (
            host in ALLOWED_HOSTS or host.endswith(ALLOWED_HOST_SUFFIXES)):
        abort(400, "Only Instagram, Reddit, YouTube and Vimeo URLs are allowed.")


def _is_page_url(url):
    """A YouTube or Vimeo page: yt-dlp fetches it on merge; it is never proxied as a file."""
    return _host(url) in ALLOWED_HOSTS


def _page_cookies(url):
    """The cookie file for a page URL's site, if there is one."""
    host = _host(url)
    path = YT_COOKIES if host in YOUTUBE_HOSTS else VIMEO_COOKIES if host in vimeo.HOSTS else None
    return path if path and os.path.isfile(path) else None


def _merged(url, fmt="video"):
    """Download the best streams for `fmt` (a FORMATS key), merged into one file.

    Reddit videos and every YouTube and Vimeo download come through here: their
    picture and sound are separate streams, and YouTube's media URLs are bound
    to the IP that fetched them, so yt-dlp does the fetching on the user's behalf.
    Returns (path, tmpdir); the caller removes tmpdir when done with the file.
    """
    if fmt not in FORMATS:
        abort(400, "Unknown format.")
    tmp = tempfile.mkdtemp(prefix="down-")
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "cachedir": False,
            "noplaylist": True, "format": FORMATS[fmt], "merge_output_format": "mp4",
            "outtmpl": os.path.join(tmp, "media.%(ext)s")}
    if fmt == "audio":
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}]
    if _page_cookies(url):
        opts["cookiefile"] = _page_cookies(url)
    try:
        with YoutubeDL(opts) as ydl:
            ydl.download([url])
        files = [f for f in os.listdir(tmp) if f.startswith("media.")]
        if not files:
            raise RuntimeError("yt-dlp produced no file")
        return os.path.join(tmp, files[0]), tmp
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _stream_and_remove(path, tmp):
    try:
        with open(path, "rb") as f:
            while chunk := f.read(64 * 1024):
                yield chunk
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _safe_name(name, default):
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name or "")[:100]
    return name or default


def _clean_error(e):
    """yt-dlp's message without its colour codes and [extractor] prefix."""
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")
    return re.sub(r"^\[[\w:]+\] \S+: ", "", msg)


def _cookie_error(site, blurb):
    """A 502 that names the site whose cookies would help, so the panel can offer its paste box."""
    path = COOKIE_FILES[site]
    hint = (f"Your {os.path.basename(path)} may be expired; paste a fresh export."
            if os.path.isfile(path) else
            f"Paste cookies exported from a browser that is logged in to {site.capitalize()}.")
    return jsonify(error=f"{blurb} {hint}", cookies=site), 502


@app.get("/")
def index():
    return send_from_directory(os.path.join(BASE_DIR, "static"), "index.html")


@app.post("/api/info")
def info():
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if reddit.suitable(url):
        try:
            return jsonify(reddit.fetch_post(url, REDDIT_COOKIES))
        except reddit.RedditError as e:
            if e.needs_cookies:
                return _cookie_error("reddit", str(e))
            return jsonify(error=str(e)), 502
        except Exception as e:
            return jsonify(error=f"Reddit: {e}"), 502
    if youtube.suitable(url):
        try:
            return jsonify(youtube.fetch_post(url, YT_COOKIES))
        except youtube.YouTubeError as e:
            return jsonify(error=str(e)), 502
        except Exception as e:
            msg = _clean_error(e)
            if re.search(r"sign in|cookies|bot", msg, re.I):
                return _cookie_error("youtube", "YouTube wants the server to sign in before serving this video.")
            return jsonify(error=f"YouTube: {msg}"), 502
    if youtube.is_youtube(url):
        return jsonify(error="That's a YouTube playlist, channel or page link; paste a link to one video."), 400
    if vimeo.suitable(url):
        try:
            return jsonify(vimeo.fetch_post(url, VIMEO_COOKIES))
        except vimeo.VimeoError as e:
            return jsonify(error=str(e)), 502
        except Exception as e:
            msg = _clean_error(e)
            if re.search(r"logged-in|login|cookies|password", msg, re.I):
                return _cookie_error("vimeo", "Vimeo only serves videos to a logged-in account.")
            if "No video formats found" in msg:
                # The API answered, but without play or files: the account can't
                # view it (privacy settings), or the session isn't a real login.
                msg = "Vimeo listed this video without any playable files (its privacy settings, or your account can't view it)."
            return jsonify(error=f"Vimeo: {msg}"), 502
    if vimeo.is_vimeo(url):
        return jsonify(error="That's a Vimeo showcase, channel or page link; paste a link to one video."), 400
    if not InstagramIE.suitable(url):
        return jsonify(error="That doesn't look like an Instagram, Reddit, YouTube or Vimeo link."), 400
    try:
        return jsonify(fetch_post(url))
    except Exception as e:  # yt-dlp raises many error types; surface the message
        msg = _clean_error(e)
        if re.search(r"cookies|login|rate-limit|empty media response|available to everyone", msg, re.I):
            return _cookie_error("instagram", "Instagram wouldn't serve this post anonymously "
                                 "(private or restricted post, or rate limit).")
        return jsonify(error=msg), 502


@app.errorhandler(HTTPException)
def _json_errors(e):
    """The panel reads /api/cookies answers as JSON; the other routes keep Flask's HTML pages."""
    if request.path == "/api/cookies":
        return jsonify(error=e.description), e.code
    return e


@app.post("/api/cookies")
def cookies():
    """Save a pasted Netscape cookies.txt as one site's cookie file.

    The page cannot read another origin's cookies, so the user exports them with
    a browser extension and pastes the text here; that beats copying a file onto
    the docker host by hand. The text is checked the way the fetchers will read
    it (yt-dlp's jar, which also takes the #HttpOnly_ lines the extensions
    write), must hold at least one cookie for the site, and lands in place with a
    rename, so a request in flight never sees a half-written file.
    """
    body = request.get_json(silent=True) or {}
    site = body.get("site")
    text = body.get("text")
    if site not in COOKIE_FILES or not isinstance(text, str):
        abort(400, "Expected a site and the cookie text.")
    text = text.strip()
    if not text:
        abort(400, "Paste the exported cookies first.")
    if len(text) > MAX_COOKIES_BYTES:
        abort(400, "That's too big to be a cookies.txt.")
    if not re.match(r"#( Netscape)? HTTP Cookie File", text):
        # The jar insists on the magic header; an export pasted without it is still fine.
        text = "# Netscape HTTP Cookie File\n" + text
    path = COOKIE_FILES[site]
    folder = os.path.dirname(path) or "."
    try:
        fd, tmp = tempfile.mkstemp(prefix=".cookies-", dir=folder)
    except OSError:
        abort(500, f"The server cannot write to {folder}. On the docker host, run: "
                   f"mkdir -p down/data && chown 10002 down/data")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        jar = YoutubeDLCookieJar(tmp)
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
        except Exception as e:
            abort(400, f"That doesn't parse as a Netscape cookies.txt ({_clean_error(e)}). "
                       "Use the extension's Copy button and paste everything it gives you.")
        domain = COOKIE_DOMAINS[site]
        n = sum(1 for c in jar if c.domain.lstrip(".").endswith(domain))
        if not n:
            abort(400, f"No cookies for {domain} in that text. Export from a tab that is on {domain}.")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return jsonify(saved=site, cookies=n)


@app.get("/api/file")
def file():
    url = request.args.get("url", "")
    _check_cdn_url(url)
    name = _safe_name(request.args.get("name"), "media")
    if request.args.get("merge") == "1":
        try:
            path, tmp = _merged(url, request.args.get("format", "video"))
        except HTTPException:
            raise
        except Exception as e:
            abort(502, f"Could not download the video: {_clean_error(e)}")
        ext = path.rsplit(".", 1)[-1].lower()
        return Response(_stream_and_remove(path, tmp), headers={
            "Content-Type": MIME.get(ext, "application/octet-stream"),
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(os.path.getsize(path)),
        })
    if _is_page_url(url):
        abort(400, "YouTube and Vimeo downloads go through merge=1.")
    upstream = requests.get(url, stream=True, timeout=30, headers={"User-Agent": UA})
    if upstream.status_code != 200:
        abort(502, f"The CDN returned {upstream.status_code}")
    preview = request.args.get("inline") == "1"
    headers = {
        "Content-Type": upstream.headers.get("Content-Type", "application/octet-stream"),
        "Content-Disposition": f'{"inline" if preview else "attachment"}; filename="{name}"',
    }
    if "Content-Length" in upstream.headers:
        headers["Content-Length"] = upstream.headers["Content-Length"]
    return Response(upstream.iter_content(64 * 1024), headers=headers)


@app.post("/api/zip")
def zip_files():
    data = request.get_json(silent=True) or {}
    files = data.get("files") or []
    if not files:
        abort(400, "No files selected.")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for i, f in enumerate(files, 1):
            _check_cdn_url(f.get("url", ""))
            name = _safe_name(f.get("filename"), f"media_{i}")
            if f.get("merge") or _is_page_url(f.get("url", "")):
                path, tmp = _merged(f["url"], f.get("format") or "video")
                try:
                    zf.write(path, name)
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
                continue
            r = requests.get(f["url"], timeout=60, headers={"User-Agent": UA})
            r.raise_for_status()
            zf.writestr(name, r.content)
    zip_name = _safe_name(data.get("name"), "media") + ".zip"
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{zip_name}"'})


if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)))
