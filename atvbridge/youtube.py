"""YouTube via yt-dlp for ATVBridge.

- search():      flat ytsearch (fast) -> list of {id,title,duration,channel}
- resolve():     pick ATV3-playable formats (H.264/MP4), remux with ffmpeg into
                 a disk cache, or return a direct/HLS URL for live
- resolve_any_url(): same pipeline for arbitrary URLs (try-play from the reader)

Never cache googlevideo URLs (they expire in ~6h) - cache the remuxed file.
"""

import json
import logging
import os
import re
import subprocess
import threading
import time

log = logging.getLogger("atvbridge.youtube")

SEP = "\x1f"  # field separator for --print templates (cannot appear in titles)

# in-memory meta cache: video id -> {title, duration, channel, thumb}
_meta = {}
_meta_lock = threading.Lock()
_META_MAX = 500

# serialize ffmpeg remuxes (disk bandwidth) - one at a time is plenty on a LAN
_ffmpeg_lock = threading.Lock()


def remember_meta(vid, meta):
    with _meta_lock:
        _meta[vid] = meta
        while len(_meta) > _META_MAX:
            _meta.pop(next(iter(_meta)))


def get_meta(vid):
    with _meta_lock:
        return _meta.get(vid)


def _run(cmd, timeout=120):
    log.debug("run: %s", " ".join(cmd))
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, errors="replace"
    )


def search(term, limit=24):
    """Flat YouTube search. Returns list of dicts."""
    term = (term or "").strip()
    if not term:
        return []
    tmpl = SEP.join(["%(id)s", "%(title)s", "%(duration)s", "%(channel)s"])
    cmd = [
        "yt-dlp", "--flat-playlist", "--no-warnings", "--playlist-end", str(limit),
        "--socket-timeout", "10", "--print", tmpl,
        f"ytsearch{limit}:{term}",
    ]
    try:
        proc = _run(cmd, timeout=45)
    except subprocess.TimeoutExpired:
        log.warning("search timeout for %r", term)
        return []
    results = []
    for line in proc.stdout.splitlines():
        parts = line.split(SEP)
        if len(parts) < 4 or not parts[0]:
            continue
        vid, title, dur, channel = parts[0], parts[1], parts[2], parts[3]
        meta = {
            "id": vid,
            "title": title,
            "duration": dur if dur not in ("NA", "None", "") else None,
            "channel": channel if channel not in ("NA", "None", "") else "",
            "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        }
        remember_meta(vid, meta)
        results.append(meta)
    if not results and proc.returncode != 0:
        log.warning("yt-dlp search failed: %s", (proc.stderr or "")[-500:])
    return results


def _fetch_info(url_or_id):
    """Full yt-dlp JSON for a watch URL / id. Raises RuntimeError on failure."""
    target = url_or_id
    if re.fullmatch(r"[\w-]{11}", url_or_id):
        target = f"https://www.youtube.com/watch?v={url_or_id}"
    proc = _run(
        ["yt-dlp", "-J", "--no-warnings", "--socket-timeout", "15", "--no-playlist", target],
        timeout=180,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError("yt-dlp failed: " + (proc.stderr or "unknown error")[-400:])
    return json.loads(proc.stdout)


def _pick(info):
    """Choose ATV3-playable formats. Returns dict with keys:
    kind: 'hls' | 'direct' | 'remux' | 'transcode'
    """
    if info.get("is_live"):
        # YouTube live: hand the native HLS manifest straight to the ATV
        for f in info.get("formats") or []:
            if f.get("protocol", "").startswith("m3u8") and f.get("url"):
                return {"kind": "hls", "url": f["url"]}
        if info.get("manifest_url"):
            return {"kind": "hls", "url": info["manifest_url"]}

    formats = [f for f in (info.get("formats") or []) if f.get("url")]

    def h(f):
        return f.get("height") or 0

    def cap720(fmts):
        # 720p keeps waits short on first play; fall back to anything if empty
        ok = [f for f in fmts if 0 < h(f) <= 720]
        return ok or fmts

    # progressive (video+audio in one URL), H.264/MP4 preferred
    progressive = [
        f for f in formats
        if f.get("vcodec") not in (None, "", "none")
        and f.get("acodec") not in (None, "", "none")
        and f.get("ext") == "mp4"
    ]
    progressive = cap720(progressive)
    progressive.sort(key=lambda f: (f.get("vcodec", "").startswith("avc1"), h(f)))
    if progressive:
        best = progressive[-1]
        if h(best) <= 1080:
            return {"kind": "direct", "url": best["url"]}

    # separate streams -> remux (or transcode if not H.264)
    videos = [
        f for f in formats
        if f.get("vcodec") not in (None, "", "none") and f.get("acodec") in (None, "", "none")
    ]
    audios = [
        f for f in formats
        if f.get("acodec") not in (None, "", "none") and f.get("vcodec") in (None, "", "none")
    ]
    if not videos:
        # last resort: anything with video
        videos = [f for f in formats if f.get("vcodec") not in (None, "", "none")]
    if not videos:
        raise RuntimeError("no playable formats found")
    videos = cap720(videos)

    def vid_score(f):
        avc = 2 if f.get("vcodec", "").startswith("avc1") else 0
        mp4 = 1 if f.get("ext") == "mp4" else 0
        http = 1 if str(f.get("protocol", "")).startswith("http") else 0
        return (avc, mp4, http, min(h(f), 1080))

    videos.sort(key=vid_score)
    video = videos[-1]

    def aud_score(f):
        m4a = 1 if f.get("ext") in ("m4a", "mp4") else 0
        return (m4a, f.get("abr") or 0)

    audio = sorted(audios, key=aud_score)[-1] if audios else None

    transcode = not video.get("vcodec", "").startswith("avc1")
    return {
        "kind": "transcode" if transcode else "remux",
        "video_url": video["url"],
        "audio_url": audio["url"] if audio else None,
        "height": h(video),
    }


def _cache_path(cfg, key):
    return os.path.join(cfg.yt_cache_dir, key + ".mp4")


def _evict(cfg):
    """Keep the remux cache under max_cache_gb (oldest first)."""
    files = []
    total = 0
    for name in os.listdir(cfg.yt_cache_dir):
        p = os.path.join(cfg.yt_cache_dir, name)
        try:
            st = os.stat(p)
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, p))
        total += st.st_size
    cap = int(cfg.max_cache_gb * 1024 ** 3)
    if total <= cap:
        return
    files.sort()  # oldest first
    for _, size, path in files:
        if total <= cap:
            break
        try:
            os.unlink(path)
            total -= size
            log.info("evicted cache file %s", os.path.basename(path))
        except OSError:
            pass


def _ffmpeg_remap(cfg, kind, plan, info, cache_key):
    """Download/remux (or transcode) into the cache. Returns local file path."""
    out = _cache_path(cfg, cache_key)
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    tmp = out + ".part"
    with _ffmpeg_lock:
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return out
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-nostdin"]
        cmd += ["-user_agent", cfg.iptv_user_agent]
        # abort a stalled transfer after 60s (microseconds) instead of
        # holding the global remux lock for the full 30-minute timeout
        stall = ["-rw_timeout", "60000000"]
        if plan["kind"] in ("remux", "transcode"):
            cmd += stall + ["-i", plan["video_url"]]
            if plan.get("audio_url"):
                cmd += stall + ["-i", plan["audio_url"], "-map", "0:v:0", "-map", "1:a:0"]
            if plan["kind"] == "remux":
                cmd += ["-c", "copy"]
            else:
                cmd += [
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                    "-c:a", "aac", "-b:a", "128k",
                ]
        else:
            cmd += stall + ["-i", plan["url"], "-c", "copy"]
        cmd += ["-movflags", "+faststart", "-f", "mp4", tmp]
        log.info("ffmpeg %s: %s", plan["kind"], cache_key)
        t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise RuntimeError("ffmpeg timed out")
        log.info("ffmpeg %s: %s done in %.0fs (rc=%s)", plan["kind"], cache_key,
                 time.monotonic() - t0, proc.returncode)
        if proc.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise RuntimeError("ffmpeg failed: " + (proc.stderr or "")[-400:])
    os.replace(tmp, out)
    _evict(cfg)
    return out


def resolve(cfg, target):
    """Resolve a video id/URL to something the ATV3 native player can play.

    Returns dict: {kind: 'file'|'url'|'hls', location, title, description, thumb}
    """
    info = _fetch_info(target)
    vid = info.get("id") or target
    title = info.get("title") or "YouTube"
    description = (info.get("description") or "")[:600]
    thumb = None
    thumbs = info.get("thumbnails") or []
    if thumbs:
        thumb = thumbs[-1].get("url")
    elif vid:
        thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

    plan = _pick(info)
    if plan["kind"] == "hls":
        return {"kind": "hls", "location": plan["url"], "title": title,
                "description": description, "thumb": thumb}
    if plan["kind"] == "direct":
        return {"kind": "url", "location": plan["url"], "title": title,
                "description": description, "thumb": thumb}
    key = re.sub(r"[^\w-]", "_", str(vid))[:64]
    path = _ffmpeg_remap(cfg, plan["kind"], plan, info, key)
    return {"kind": "file", "location": path, "title": title,
            "description": description, "thumb": thumb}


def resolve_any_url(cfg, url):
    """Try to extract a playable stream from an arbitrary URL (reader try-play)."""
    return resolve(cfg, url)
