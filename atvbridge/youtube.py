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
import shutil
import requests
import subprocess
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import cookies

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


def _jar(cfg):
    """Fallback netscape jar (only used when Firefox has no cookies).

    All real cookie material is read FRESH from Firefox at request time by
    atvbridge.cookies - YouTube rotates login cookies every few minutes, so
    any stored jar goes stale almost immediately (feeds start 401-ing).
    """
    return getattr(cfg, "yt_cookies", "") if cfg is not None else ""


def search(cfg, term, limit=24):
    """Flat YouTube search. Returns list of dicts."""
    term = (term or "").strip()
    if not term:
        return []
    tmpl = SEP.join(["%(id)s", "%(title)s", "%(duration)s", "%(channel)s"])
    proc = None
    for attempt in range(2):
        try:
            with cookies.yt_cookies(guest=True, fallback=_jar(cfg)) as cargs:
                proc = _run([
                    "yt-dlp", "--flat-playlist", "--no-warnings",
                    "--playlist-end", str(limit), "--socket-timeout", "10",
                    "--print", tmpl,
                ] + cargs + [f"ytsearch{limit}:{term}"], timeout=45)
            break
        except subprocess.TimeoutExpired:
            log.warning("search timeout for %r", term)
            if attempt + 1 < 2:
                time.sleep(4)
                continue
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


def search_playlists(cfg, term, limit=8):
    """Playlist-only YouTube search. Flat ytsearch never returns playlists,
    but the results page with the playlist filter (sp=EgIQAw==) does.
    Returns [{id, title}] with real playlist ids."""
    term = (term or "").strip()
    if not term:
        return []
    url = ("https://www.youtube.com/results?search_query="
           + urllib.parse.quote(term) + "&sp=EgIQAw%3D%3D")
    tmpl = SEP.join(["%(id)s", "%(title)s"])
    with cookies.yt_cookies(guest=True, fallback=_jar(cfg)) as cargs:
        cmd = [
            "yt-dlp", "--flat-playlist", "--no-warnings", "--playlist-end", str(limit),
            "--socket-timeout", "10", "--print", tmpl,
        ] + cargs + [url]
        try:
            proc = _run(cmd, timeout=45)
        except subprocess.TimeoutExpired:
            log.warning("playlist search timeout for %r", term)
            return []
    out, seen = [], set()
    for line in proc.stdout.splitlines():
        parts = line.split(SEP)
        if len(parts) < 2 or not parts[0]:
            continue
        pid = parts[0]
        # playlist ids only (RD mixes can't be opened as playlist?list=)
        if not pid.startswith(("PL", "UU", "OL")) or pid in seen:
            continue
        seen.add(pid)
        out.append({"id": pid, "title": parts[1]})
    return out


# ---- related / up-next (innertube next API, watch page as fallback) ----

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
# public YouTube web client key (same one every web player sends)
NEXT_URL = ("https://www.youtube.com/youtubei/v1/next"
            "?key=AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8")
_related_cache = {}
_RELATED_TTL = 60


def _scan_json_objs(text, key, limit=40):
    """Parsed JSON objects following '"key":' in text (brace-balanced scan).

    The watch page embeds ytInitialData as a JS literal; naive regex can't
    match nested objects, so count braces while respecting strings."""
    out, i = [], 0
    needle = '"' + key + '":'
    while len(out) < limit:
        i = text.find(needle, i)
        if i == -1:
            break
        j = text.find("{", i)
        if j == -1:
            break
        depth, k, instr, esc = 0, j, False, False
        while k < len(text):
            c = text[k]
            if instr:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    instr = False
            else:
                if c == '"':
                    instr = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        break
            k += 1
        try:
            out.append(json.loads(text[j:k + 1]))
        except (ValueError, IndexError):
            pass
        i = k + 1
    return out


def _channel_from(parts):
    """First metadata part that isn't a view count / duration / date."""
    for c in parts:
        if re.fullmatch(r"\d[\d.,]*\s*[KMB]?", c):        # 53K, 1.2M, 388
            continue
        if re.fullmatch(r"\d+:\d{2}(:\d{2})?", c):        # 12:34
            continue
        if re.fullmatch(r"\d+\s*[hdwmy]s?\s+ago", c):     # 1d ago, 2w ago
            continue
        return c
    return ""


def oembed_meta(vid):
    """Title/channel/thumb via YouTube's public oEmbed endpoint - tiny,
    instant and never bot-checked. Fallback for detail pages when the
    watch-page scrape (related()) is rate-limited or has no meta yet."""
    try:
        r = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={vid}",
                    "format": "json"},
            headers={"User-Agent": _UA},
            timeout=10,
        )
        if not r.ok:
            return None
        d = r.json()
    except (requests.RequestException, ValueError):
        return None
    title = d.get("title") or ""
    if not title:
        return None
    meta = {
        "id": vid,
        "title": title,
        "duration": None,
        "channel": d.get("author_name") or "",
        "thumb": (d.get("thumbnail_url")
                  or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"),
    }
    remember_meta(vid, meta)
    return meta


def _find_key(obj, key):
    """Every value stored under `key` anywhere in a parsed JSON tree."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                yield v
            else:
                yield from _find_key(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from _find_key(v, key)


def _lockup_meta(o):
    """search()-shaped dict from a lockupViewModel, or None when the entry
    isn't a plain video (ads, playlists, channels, malformed)."""
    cid = o.get("contentId") or ""
    if not re.fullmatch(r"[\w-]{11}", cid):
        return None
    md = (o.get("metadata") or {}).get("lockupMetadataViewModel") or {}
    title = (md.get("title") or {}).get("content") or ""
    if not title:
        return None
    parts = []
    rows = ((md.get("metadata") or {}).get("contentMetadataViewModel")
            or {}).get("metadataRows") or []
    for row in rows:
        for p in row.get("metadataParts") or []:
            c = (p.get("text") or {}).get("content")
            if c:
                parts.append(c)
    return {
        "id": cid,
        "title": title,
        "duration": None,
        "channel": _channel_from(parts),
        "thumb": f"https://i.ytimg.com/vi/{cid}/hqdefault.jpg",
    }


def related(cfg, vid, limit=12):
    """Up-next / related videos - the "what plays next" shelf.

    Primary source: the innertube /youtubei/v1/next POST, which is the same
    API YouTube's own player calls for up-next. It answers even while plain
    watch-page GETs are bot-check-walled (429 google.com/sorry), and returns
    slightly different entries with the full cookie header, i.e. personalized
    for the logged-in account. Falls back to scraping the watch page, which
    also carries the CURRENT video's title/channel/length for meta.
    Plain requests: no cookie file for yt-dlp to mutate.
    Returns search()-shaped dicts."""
    hit = _related_cache.get(vid)
    if hit and time.time() - hit[0] < _RELATED_TTL:
        return hit[1]
    ck = cookies.cookie_header()
    lockups = None
    try:
        r = requests.post(
            NEXT_URL,
            json={"context": {"client": {
                      "clientName": "WEB", "clientVersion": "2.20261120.01.00",
                      "hl": "en", "gl": "US"}},
                  "videoId": vid},
            headers={"User-Agent": _UA, "Content-Type": "application/json",
                     "Accept-Language": "en-US,en;q=0.9", "Cookie": ck},
            timeout=15,
        )
        r.raise_for_status()
        found = [o for o in _find_key(r.json(), "lockupViewModel")
                 if isinstance(o, dict)]
        if found:
            lockups = found
    except (requests.RequestException, ValueError) as e:
        log.warning("related next-api failed for %s: %s", vid, e)
    if lockups is None:
        # fallback: the watch page (also carries the current video's details)
        try:
            r = requests.get(
                f"https://www.youtube.com/watch?v={vid}",
                headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9",
                         "Accept": "text/html,application/xhtml+xml",
                         "Cookie": ck},
                timeout=15,
            )
            r.raise_for_status()
        except requests.RequestException as e:
            # 429 google.com/sorry = IP-level burst bot-check; rate-limit
            # windows are minutes long, so don't retry inline - remember the
            # miss for a minute (titles still come from oembed_meta)
            log.warning("related fetch failed for %s: %s", vid, e)
            _related_cache[vid] = (time.time(), [])
            return []
        for vd in _scan_json_objs(r.text, "videoDetails", limit=2):
            if vd.get("videoId") == vid and vd.get("title"):
                remember_meta(vid, {
                    "id": vid,
                    "title": vd["title"],
                    "duration": vd.get("lengthSeconds") or None,
                    "channel": vd.get("author") or "",
                    "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                })
                break
        lockups = _scan_json_objs(r.text, "lockupViewModel")
    out, seen = [], {vid}
    for o in lockups:
        meta = _lockup_meta(o)
        if meta is None or meta["id"] in seen:
            continue
        remember_meta(meta["id"], meta)
        seen.add(meta["id"])
        out.append(meta)
        if len(out) >= limit:
            break
    if out:
        if len(_related_cache) > 24:
            _related_cache.clear()
        _related_cache[vid] = (time.time(), out)
    return out


# feed results are stable enough for a minute - keeps repeat opens on the
# ATV instant instead of re-running yt-dlp each time
_feed_cache = {}
_FEED_TTL = 60


_FEED_DISK = os.path.expanduser("~/.local/share/atvbridge/yt_feed_cache.json")
_FEED_DISK_TTL = 1800.0        # soft: younger than this, serve from disk as-is
_FEED_DISK_MAX_AGE = 7 * 86400.0  # hard: older than this, never serve


def _feed_disk_load():
    """Last-good feed results (disk) - used when a fresh yt-dlp run comes
    back empty, so a transient YouTube hiccup doesn't blank the ATV feeds."""
    try:
        with open(_FEED_DISK) as f:
            data = json.load(f)
        out = {}
        now = time.time()
        feeds = data.get("feeds") or {}
        for k, v in feeds.items():
            if now - v.get("ts", 0) < _FEED_DISK_MAX_AGE:
                out[k] = (v["ts"], v["items"])
        return out
    except (OSError, ValueError):
        return {}


def _feed_disk_save(key, items):
    try:
        data = {"feeds": {}}
        try:
            with open(_FEED_DISK) as f:
                data = json.load(f)
        except (OSError, ValueError):
            pass
        feeds = data.get("feeds") or {}
        feeds[str(key)] = {"ts": time.time(), "items": items}
        with open(_FEED_DISK, "w") as f:
            json.dump(data, f)
    except OSError:
        pass


def _run_feed(cfg, url, limit):
    """One yt-dlp flat-feed run -> (results, returncode, stderr_tail)."""
    tmpl = SEP.join(["%(id)s", "%(title)s", "%(duration)s", "%(channel)s"])
    # FULL jar: feeds need the login. cookies.yt_cookies hands yt-dlp a temp
    # file (yt-dlp rewrites its --cookies file after every run and used to
    # drop LOGIN_INFO from the real one, permanently killing the feeds).
    with cookies.yt_cookies(guest=False, fallback=_jar(cfg)) as cargs:
        proc = _run([
            "yt-dlp", "--flat-playlist", "--no-warnings",
            "--playlist-end", str(limit), "--socket-timeout", "10",
            "--print", tmpl,
        ] + cargs + [url], timeout=60)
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
    return results, proc.returncode, (proc.stderr or "")[-500:]


def feed(cfg, url, limit=30):
    """Flat list of a logged-in feed/playlist URL (subscriptions, history,
    liked, mixes, channel pages). Same dict shape as search()."""
    key = (url, limit)
    hit = _feed_cache.get(key)
    if hit and time.time() - hit[0] < _FEED_TTL:
        return hit[1]
    disk = _feed_disk_load().get(str(key))
    if disk and time.time() - disk[0] < _FEED_DISK_TTL:
        _feed_cache[key] = disk
        return disk[1]
    results, rc, err = [], 0, ""
    for attempt in range(2):
        results, rc, err = _run_feed(cfg, url, limit)
        if results:
            break
        if attempt + 1 < 2:
            log.info("feed %s empty/failed (rc=%s) - retrying once", url, rc)
            time.sleep(6)
            continue
        break
    if not results and rc != 0:
        log.warning("yt-dlp feed failed (%s): %s", url, err)
    if results:
        if len(_feed_cache) > 32:
            _feed_cache.clear()
        _feed_cache[key] = (time.time(), results)
        _feed_disk_save(key, results)
        return results
    if disk and disk[1]:
        # fresh runs came back empty (transient auth/session flake): serve
        # the last-good disk copy instead of blanking the feed
        log.warning("feed %s: serving last-good disk copy (age %.0fs)",
                    url, time.time() - disk[0])
        _feed_cache[key] = (time.time(), disk[1])
        return disk[1]
    return results


def _fetch_info(cfg, url_or_id):
    """Full yt-dlp JSON for a watch URL / id. Raises RuntimeError on failure."""
    target = url_or_id
    if re.fullmatch(r"[\w-]{11}", url_or_id):
        target = f"https://www.youtube.com/watch?v={url_or_id}"
    with cookies.yt_cookies(guest=True, fallback=_jar(cfg)) as cargs:
        proc = _run(
            ["yt-dlp", "-J", "--no-warnings", "--socket-timeout", "15", "--no-playlist"]
            + cargs + [target],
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
    # very long videos have to be fully downloaded (split streams), so halve
    # the payload above 45 minutes: 480p is still fine on an ATV and the
    # first play finishes in roughly half the time
    if (info.get("duration") or 0) > 2700:
        small = [f for f in videos if 0 < h(f) <= 480]
        videos = small or videos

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


# ---------------------------------------------------------------------------
# Grow sessions: "watch while prepping".
#
# Long split-format videos can't be handed to the ATV as one file (the whole
# download would have to finish first). Instead an ffmpeg job reads the two
# googlevideo streams and writes local HLS segments faster than realtime, and
# the ATV starts playing from a gated playlist while the rest keeps arriving.
#
# Gating: the playlist only ever shows segments the ATV should be at - first
# segment alone until it fetches a segment, then one segment of lead beyond
# whatever it has already fetched. So a (re)joining player always starts at
# the beginning instead of jumping to the live edge. When ffmpeg finishes it
# writes #EXT-X-ENDLIST and the session becomes the on-disk cache.

_GROW_SEG_TIME = 6       # target segment seconds
_GROW_LEAD = 4           # segments published beyond the highest fetched (~24s buffer)
_GROW_STALL = 600        # no playlist/segment write for this long -> dead
_GROW_JOIN_GAP = 30      # playlist silence that means the player left
# Seconds to wait for the first segment. googlevideo sometimes takes 30-40s
# to produce it (observed worst: 36s); failing at 15s answered 502 "stream
# did not start" and the ATV reported "failed to play" - retried, it failed
# the same way again = the "in pairs" symptom. 60s covers the observed worst
# with margin; the request just holds the ATV spinner, which is honest.
_GROW_FIRST_WAIT = 60

# googlevideo occasionally RSTs a connection mid-download (~2 MB in).
# Without -reconnect ffmpeg treats the reset as EOF: the audio input dies,
# ffmpeg keeps going video-only, exits 0 with a clean ENDLIST - and the
# video plays with the sound gone from that point on. -reconnect makes it
# re-issue the request with a Range header from the current offset.
_RECONNECT = ["-reconnect", "1", "-reconnect_streamed", "1",
              "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2"]


class _GrowSession:
    __slots__ = ("key", "dir", "proc", "created", "last_write", "last_req",
                 "highest", "failed", "expect_audio")

    def __init__(self, key, sdir, proc):
        self.key = key
        self.dir = sdir
        self.proc = proc
        self.created = time.time()
        self.last_write = time.time()
        self.last_req = time.time()
        self.highest = None   # highest segment index the ATV has fetched
        self.expect_audio = None  # None = unknown (adopted cache)
        self.failed = None


class GrowSessions:
    """ffmpeg -> local HLS for long YouTube videos (watch while prepping)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.sessions = {}          # key -> _GrowSession
        self.failed = set()         # keys that fell back to download
        self.base = cfg.yt_cache_dir
        self._cleanup_stale()       # leftovers from a previous run
        threading.Thread(target=self._reaper, daemon=True).start()

    # ---------- lifecycle ----------

    def _cleanup_stale(self):
        try:
            names = os.listdir(self.base)
        except OSError:
            return
        for name in names:
            if not name.endswith(".hls"):
                continue
            p = os.path.join(self.base, name)
            if not os.path.isdir(p):
                continue
            # ffmpeg is not running after a restart: keep only finished
            # sessions (they are a valid cache), drop partial ones
            if not self._is_complete(p):
                shutil.rmtree(p, ignore_errors=True)

    @staticmethod
    def _has_endlist(sdir):
        try:
            with open(os.path.join(sdir, "index.m3u8")) as f:
                return "#EXT-X-ENDLIST" in f.read()
        except OSError:
            return False

    _TRUNCATED_MARKER = "# ATVBRIDGE-TRUNCATED"

    @classmethod
    def _is_complete(cls, sdir):
        """A session is a valid cache only if ffmpeg finished it cleanly.
        Gracefully-ended sessions (writer died mid-stream, we appended
        ENDLIST so the player could finish what exists) carry a marker
        and must not be adopted as complete videos."""
        try:
            with open(os.path.join(sdir, "index.m3u8")) as f:
                text = f.read()
            return "#EXT-X-ENDLIST" in text and cls._TRUNCATED_MARKER not in text
        except OSError:
            return False

    _AUDIOOK = ".audiook"   # sentinel: audio validated after a clean finish

    @staticmethod
    def _has_audio_packets(path):
        """True when a segment contains at least one audio packet."""
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a",
                 "-count_packets", "-show_entries", "stream=nb_read_packets",
                 "-of", "csv=p=0", path],
                capture_output=True, text=True, timeout=30)
        except Exception:
            return True    # can't prove it broken: never fail a good session
        out = [l for l in r.stdout.strip().splitlines() if l.strip()]
        return bool(out) and out[0] not in ("0", "N/A")

    def _audio_died(self, sdir, expect_audio):
        """True when ffmpeg exited rc=0 with a clean ENDLIST but its audio
        input had died mid-download (googlevideo RST): the tail segments
        carry no audio packets. Such sessions must never become cache."""
        if os.path.exists(os.path.join(sdir, self._AUDIOOK)):
            return False
        try:
            segs = sorted(n for n in os.listdir(sdir)
                          if re.fullmatch(r"seg\d+\.ts", n))
        except OSError:
            return False
        if len(segs) < 2:
            return False
        if self._has_audio_packets(os.path.join(sdir, segs[-1])):
            return False
        if expect_audio:
            return True    # separate audio stream exists: it must be here
        # plan unknown/no separate audio: only dead if audio was there
        # at the start and vanished later (a video with no audio at all
        # has none in the first segment either)
        return self._has_audio_packets(os.path.join(sdir, segs[0]))

    def _mark_audio_ok(self, sdir):
        try:
            with open(os.path.join(sdir, self._AUDIOOK), "w") as f:
                f.write(str(int(time.time())))
        except OSError:
            pass

    def dir_for(self, key):
        return os.path.join(self.base, key + ".hls")

    @staticmethod
    def is_done(sess):
        """True when ffmpeg finished writing this session (ENDLIST present)."""
        return sess.proc is None or GrowSessions._has_endlist(sess.dir)

    def get_or_start(self, key, plan):
        """Return the session for key, spawning ffmpeg if needed.
        None = cannot grow now (failed key or at capacity) -> caller
        falls back to the resumable full download."""
        with self.lock:
            if key in self.failed:
                return None
            sess = self.sessions.get(key)
            if sess is not None:
                if sess.failed:
                    # gracefully-ended truncated session from a dead writer:
                    # next play starts over via the full-download fallback
                    shutil.rmtree(sess.dir, ignore_errors=True)
                    self.sessions.pop(key, None)
                    self.failed.add(key)
                    return None
                if (sess.proc is not None and sess.proc.poll() is not None
                        and not self._has_endlist(sess.dir)):
                    self._fail_locked(sess, "ffmpeg exited early")
                    return None
                # only re-gate when the player actually left (long gap);
                # an immediate Play re-press must not yank the playlist
                # back to segment 0 under a playing session
                if time.time() - sess.last_req > _GROW_JOIN_GAP:
                    sess.highest = None
                sess.last_req = time.time()
                return sess
            sdir = self.dir_for(key)
            if os.path.isdir(sdir):
                if self._is_complete(sdir):     # finished earlier: pure cache
                    if self._audio_died(sdir, bool(plan.get("audio_url"))):
                        # pre-fix leftover with a silent tail: drop it and
                        # start a fresh session instead of serving it
                        log.warning("yt grow: %s cached copy lost its audio "
                                    "- respawning", key)
                        shutil.rmtree(sdir, ignore_errors=True)
                        return self._spawn(key, plan, sdir)
                    self._mark_audio_ok(sdir)
                    sess = _GrowSession(key, sdir, None)
                    self.sessions[key] = sess
                    return sess
                shutil.rmtree(sdir, ignore_errors=True)
            if key in self.failed:
                return None
            self._evict_idle_locked()
            running = [s for s in self.sessions.values()
                       if s.proc is not None and s.proc.poll() is None]
            if len(running) >= self.cfg.yt_max_grow:
                return None
            return self._spawn(key, plan, sdir)

    def has(self, key):
        """True when prewarming would gain nothing: session already runs,
        finished copy on disk, or the key already failed."""
        with self.lock:
            if key in self.sessions or key in self.failed:
                return True
        sdir = self.dir_for(key)
        return os.path.isdir(sdir) and self._is_complete(sdir)

    def _spawn(self, key, plan, sdir):
        shutil.rmtree(sdir, ignore_errors=True)
        os.makedirs(sdir, exist_ok=True)
        ua = self.cfg.iptv_user_agent
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-nostdin",
               "-user_agent", ua] + _RECONNECT + ["-i", plan["video_url"]]
        if plan.get("audio_url"):
            cmd += ["-user_agent", ua] + _RECONNECT + [
                "-i", plan["audio_url"], "-map", "0:v:0", "-map", "1:a:0"]
        else:
            # keep embedded audio when there is no separate audio stream
            # (the old `-map 0:v:0` alone silently dropped it)
            cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
        if plan["kind"] == "transcode":
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                    "-c:a", "aac", "-b:a", "128k"]
        else:
            cmd += ["-c", "copy"]
        cmd += ["-f", "hls", "-hls_time", str(_GROW_SEG_TIME),
                "-hls_list_size", "0",
                "-hls_flags", "temp_file+independent_segments",
                "-hls_segment_filename", os.path.join(sdir, "seg%05d.ts"),
                os.path.join(sdir, "index.m3u8")]
        log.info("yt grow: starting %s (%s)", key, plan["kind"])
        # stderr to a file, not a pipe: an unread pipe fills up and would
        # block ffmpeg halfway through a 3-hour video
        errf = open(os.path.join(sdir, "ffmpeg.log"), "w")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                    stderr=errf, text=True)
        finally:
            errf.close()
        sess = _GrowSession(key, sdir, proc)
        sess.expect_audio = bool(plan.get("audio_url"))
        self.sessions[key] = sess
        return sess

    @staticmethod
    def _kill(sess):
        try:
            if sess.proc is not None:
                sess.proc.terminate()
                try:
                    sess.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    sess.proc.kill()
        except Exception:
            pass

    def _fail_locked(self, sess, why, keep_segments=False):
        """Mark a session dead. With keep_segments and segments already on
        disk, end the playlist gracefully (ENDLIST + truncation marker)
        and keep the session registered so a player mid-playback can
        finish what exists instead of getting 404s; the next fresh play
        discards it and falls back to the full download. Without segments
        (or when evicting for capacity) the directory is deleted as before."""
        kept = False
        segs = []
        if keep_segments:
            pl = os.path.join(sess.dir, "index.m3u8")
            try:
                with open(pl) as f:
                    text = f.read()
                segs, _ended = self._parse(text)
                if segs:
                    if self._TRUNCATED_MARKER not in text:
                        # re-emit the playlist with the marker in front of
                        # ENDLIST (ffmpeg may already have written ENDLIST,
                        # e.g. when we detect a dead audio input after a
                        # clean rc=0 finish)
                        lines = [l for l in text.splitlines()
                                 if l.strip() != "#EXT-X-ENDLIST"]
                        lines.append(self._TRUNCATED_MARKER)
                        lines.append("#EXT-X-ENDLIST")
                        with open(pl, "w") as f:
                            f.write("\n".join(lines) + "\n")
                    kept = True
            except OSError:
                kept = False
        if kept:
            log.warning("yt grow: %s failed (%s) - keeping %d segments playable",
                        sess.key, why, len(segs))
            self._kill(sess)
            sess.proc = None
            sess.failed = why
            return
        log.warning("yt grow: %s failed (%s)", sess.key, why)
        self._kill(sess)
        shutil.rmtree(sess.dir, ignore_errors=True)
        self.sessions.pop(sess.key, None)
        self.failed.add(sess.key)   # that key falls back to _ffmpeg_remap

    def _evict_idle_locked(self):
        cap = self.cfg.yt_max_grow
        while True:
            running = [s for s in self.sessions.values()
                       if s.proc is not None and s.proc.poll() is None]
            if len(running) < cap:
                return
            idle = [s for s in running if time.time() - s.last_req > 120]
            if not idle:
                return
            victim = min(idle, key=lambda s: s.last_req)
            log.info("yt grow: evicting idle session %s", victim.key)
            self._fail_locked(victim, "evicted (idle)")

    def _reaper(self):
        while True:
            time.sleep(15)
            with self.lock:
                for sess in list(self.sessions.values()):
                    now = time.time()
                    if sess.proc is None:      # adopted finished cache
                        if sess.failed and now - sess.last_req > 300:
                            # truncated session drained: clean up so the
                            # next play falls back to a full download
                            shutil.rmtree(sess.dir, ignore_errors=True)
                            self.sessions.pop(sess.key, None)
                            self.failed.add(sess.key)
                        elif not os.path.isdir(sess.dir):
                            self.sessions.pop(sess.key, None)
                        continue
                    rc = sess.proc.poll()
                    if rc is not None:
                        if rc == 0 and self._has_endlist(sess.dir):
                            if self._audio_died(sess.dir,
                                                bool(sess.expect_audio)):
                                # clean finish but the audio input died
                                # mid-download: keep the video playable up
                                # to the last good segment, but mark it
                                # truncated so it never becomes cache
                                log.warning("yt grow: %s finished but audio "
                                            "died mid-stream", sess.key)
                                self._fail_locked(sess, "audio died mid-stream",
                                                  keep_segments=True)
                            else:
                                self._mark_audio_ok(sess.dir)
                                log.info("yt grow: %s finished", sess.key)
                                sess.proc = None    # stays as cache
                        else:
                            err = ""
                            try:
                                with open(os.path.join(sess.dir, "ffmpeg.log")) as f:
                                    err = f.read()[-300:]
                            except OSError:
                                pass
                            self._fail_locked(sess, f"rc={rc} {err}".strip(),
                                                keep_segments=True)
                        continue
                    # stall: no new playlist write for _GROW_STALL seconds
                    pl = os.path.join(sess.dir, "index.m3u8")
                    try:
                        last = os.path.getmtime(pl)
                    except OSError:
                        last = sess.created
                    if now - max(last, sess.created) > _GROW_STALL:
                        self._fail_locked(sess, "stalled (no segments)",
                                            keep_segments=True)

    # ---------- serving ----------

    @staticmethod
    def _parse(text):
        """Tolerant m3u8 parse -> ([(dur, name), ...], ended)."""
        segs, ended, dur = [], False, None
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("#EXTINF:"):
                try:
                    dur = float(line[8:].split(",")[0])
                except ValueError:
                    dur = float(_GROW_SEG_TIME)
            elif line.startswith("#EXT-X-ENDLIST"):
                ended = True
            elif not line.startswith("#") and re.fullmatch(r"seg\d+\.ts", line):
                segs.append((dur if dur is not None else float(_GROW_SEG_TIME), line))
                dur = None
        return segs, ended

    def _read_playlist(self, sess, wait, min_segs=1):
        path = os.path.join(sess.dir, "index.m3u8")
        deadline = time.time() + wait
        segs, ended = [], False
        while True:
            try:
                with open(path) as f:
                    text = f.read()
                segs, ended = self._parse(text)
                if ended or len(segs) >= min_segs:
                    return segs, ended
            except OSError:
                pass
            if sess.proc is not None and sess.proc.poll() is not None:
                if segs:
                    return segs, ended
                raise RuntimeError("video stream failed to start")
            if time.time() >= deadline:
                if segs:
                    return segs, ended
                raise RuntimeError("stream did not start")
            time.sleep(0.3)

    def playlist(self, key, wait=_GROW_FIRST_WAIT):
        with self.lock:
            sess = self.sessions.get(key)
            if sess is None:
                # finished session from before a restart: adopt from disk
                sdir = self.dir_for(key)
                if os.path.isdir(sdir) and self._is_complete(sdir):
                    sess = _GrowSession(key, sdir, None)
                    self.sessions[key] = sess
                else:
                    raise KeyError(key)
            # a long gap since the last request = the player left and came
            # back: restart the reveal at the beginning
            now = time.time()
            if now - sess.last_req > _GROW_JOIN_GAP:
                sess.highest = None
            sess.last_req = now
            joining = sess.highest is None
        # a joining player waits until a small buffer exists (2 segments)
        # so a slow start doesn't stall it right after segment 0; on
        # timeout whatever is available is served
        segs, ended = self._read_playlist(sess, wait, min_segs=2 if joining else 1)
        with self.lock:
            if ended:
                shown = segs
            elif sess.highest is None:
                shown = segs[:1]          # gate: only the first segment
            else:
                shown = segs[:sess.highest + 1 + _GROW_LEAD]
            if not shown:
                shown = segs[:1]
        return self._render(shown, ended)

    def chain_playlist(self, keys, host, repeats=1, wait=_GROW_FIRST_WAIT):
        """Combined media playlist stitching several grow sessions back to
        back (autoplay-next) and/or repeating the sequence (loop).

        The currently-playing (first unfinished) part uses the same seg0
        gate + lead reveal as playlist(); later parts only appear once the
        previous part has ended, so no segment is ever referenced before
        its download reaches it. Segment URLs are absolute (cross-key)."""
        parts = list(keys) * max(1, int(repeats))
        entries = []          # (dur, absolute_url)
        # same no-drift rule as _render: a chained playlist is refreshed by
        # the player while the current part grows, so TARGETDURATION must be
        # constant for the life of the session
        target = 10
        complete = True
        for pi, key in enumerate(parts):
            with self.lock:
                sess = self.sessions.get(key)
                if sess is None:
                    sdir = self.dir_for(key)
                    if os.path.isdir(sdir) and self._is_complete(sdir):
                        sess = _GrowSession(key, sdir, None)
                        self.sessions[key] = sess
                    elif pi == 0:
                        raise KeyError(key)
                    else:
                        complete = False
                        break
                now = time.time()
                if now - sess.last_req > _GROW_JOIN_GAP:
                    sess.highest = None
                sess.last_req = now
            try:
                segs, ended = self._read_playlist(sess, wait if pi == 0 else 0)
            except RuntimeError:
                if pi == 0:
                    raise
                complete = False
                break
            with self.lock:
                if ended:
                    shown = segs
                elif sess.highest is None:
                    shown = segs[:1]
                else:
                    shown = segs[:sess.highest + 1 + _GROW_LEAD]
                if not shown:
                    shown = segs[:1]
            if pi > 0 and entries:
                entries.append((0.0, "#EXT-X-DISCONTINUITY"))
            for dur, name in shown:
                url = f"https://{host}/hls/yt/{key}/{name}"
                if pi > 0:
                    url += f"?r={pi}"
                entries.append((dur, url))
            if not ended:
                complete = False
                break
        out = ["#EXTM3U", "#EXT-X-VERSION:3",
               f"#EXT-X-TARGETDURATION:{target}",
               "#EXT-X-MEDIA-SEQUENCE:0"]
        for dur, url in entries:
            if url == "#EXT-X-DISCONTINUITY":
                out.append(url)
            else:
                out.append(f"#EXTINF:{dur:.6f},")
                out.append(url)
        if complete and entries:
            out.append("#EXT-X-ENDLIST")
        return "\n".join(out) + "\n", complete

    @staticmethod
    def _render(shown, ended):
        # EXT-X-TARGETDURATION MUST NOT change between versions of a media
        # playlist (RFC 8216 4.3.3.1). Computing it from the shown segments
        # made it drift 7 -> 8 as the reveal grew past segment 4, and the
        # ATV3's strict 2012-era player rejects a refresh whose target
        # duration changed - playback died right after the first segment.
        # Fixed for the life of the session: 10 covers every segment the
        # hls_time=6 remux produces for realistic GOPs (<=4s keyframes, and
        # even GOP 5 lands on exactly 10.0s), with no drift.
        target = 10
        out = ["#EXTM3U", "#EXT-X-VERSION:3",
               f"#EXT-X-TARGETDURATION:{target}",
               "#EXT-X-MEDIA-SEQUENCE:0"]
        for dur, name in shown:
            out.append(f"#EXTINF:{dur:.6f},")
            out.append(name)
        if ended:
            out.append("#EXT-X-ENDLIST")
        return "\n".join(out) + "\n"

    def segment(self, key, name):
        if not re.fullmatch(r"seg\d{5,}\.ts", name):
            raise ValueError("bad segment name")
        with self.lock:
            sess = self.sessions.get(key)
            if sess is None:
                raise KeyError(key)
            sess.last_req = time.time()
            try:
                sess.highest = max(sess.highest or 0,
                                   int(re.search(r"\d+", name).group()))
            except ValueError:
                pass
        path = os.path.join(sess.dir, name)
        if not os.path.exists(path):
            raise FileNotFoundError(name)
        return path


_grow = None
_grow_lock = threading.Lock()


def grow_sessions(cfg):
    global _grow
    with _grow_lock:
        if _grow is None:
            _grow = GrowSessions(cfg)
        return _grow


def _entry_size(p):
    if not os.path.isdir(p):
        try:
            return os.stat(p).st_size
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(p):
        for name in files:
            try:
                total += os.stat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _evict(cfg):
    """Keep the remux cache under max_cache_gb (oldest first).

    Counts grow-session directories (.hls) too, but never evicts one that
    is still running - those are live playback, not cache.
    """
    active = set()
    try:
        grow = grow_sessions(cfg)
        with grow.lock:
            active = {s.dir for s in grow.sessions.values()}
    except Exception:  # noqa: BLE001 - eviction must never fail playback
        pass
    files = []
    total = 0
    for name in os.listdir(cfg.yt_cache_dir):
        p = os.path.join(cfg.yt_cache_dir, name)
        if p in active:
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        size = _entry_size(p)
        files.append((st.st_mtime, size, p))
        total += size
    cap = int(cfg.max_cache_gb * 1024 ** 3)
    if total <= cap:
        return
    files.sort()  # oldest first
    for _, size, path in files:
        if total <= cap:
            break
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)
            total -= size
            log.info("evicted cache %s", os.path.basename(path))
        except OSError:
            pass


def _fetch_to(url, dest, ua):
    """Stream url into dest with resume support.

    Partial data lives in dest.part and survives retries and service
    restarts: the next attempt continues with an HTTP Range request instead
    of starting the whole download over. Returns the final size.
    """
    tmp = dest + ".part"
    start = os.path.getsize(tmp) if os.path.exists(tmp) else 0
    headers = {"User-Agent": ua}
    if start:
        headers["Range"] = f"bytes={start}-"
    log.info("dl: %s%s", os.path.basename(dest),
             f" (resuming at {start})" if start else "")
    resp = requests.get(url, headers=headers, stream=True, timeout=(10, 60))
    if resp.status_code == 206:
        mode = "ab"
        total = None
        cr = resp.headers.get("Content-Range") or ""
        if "/" in cr:
            try:
                total = int(cr.rsplit("/", 1)[1])
            except ValueError:
                total = None
    elif resp.status_code == 200:
        mode = "wb"  # server ignored the Range header: restart from zero
        start = 0
        try:
            total = int(resp.headers.get("Content-Length") or 0) or None
        except ValueError:
            total = None
    else:
        raise RuntimeError(f"download HTTP {resp.status_code}")
    with resp:
        with open(tmp, mode) as f:
            for chunk in resp.iter_content(256 * 1024):
                if chunk:
                    f.write(chunk)
    size = os.path.getsize(tmp)
    if total is not None and size < total:
        raise RuntimeError(f"download stopped early ({size}/{total} bytes)")
    if total is not None and size > total:
        os.unlink(tmp)  # corrupt/mismatched resume: start over next time
        raise RuntimeError("download corrupt - restarting")
    os.replace(tmp, dest)
    log.info("dl: %s complete (%d bytes)", os.path.basename(dest), size)
    return size


def _ffmpeg_remap(cfg, kind, plan, info, cache_key):
    """Download (resumable) then remux/transcode locally into the cache."""
    out = _cache_path(cfg, cache_key)
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    tmp = out + ".part"
    with _ffmpeg_lock:
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return out
        ua = cfg.iptv_user_agent
        made = []
        if plan["kind"] in ("remux", "transcode"):
            v = os.path.join(cfg.yt_cache_dir, cache_key + ".v.mp4")
            jobs = [(plan["video_url"], v)]
            made.append(v)
            inputs = ["-i", v]
            if plan.get("audio_url"):
                a = os.path.join(cfg.yt_cache_dir, cache_key + ".a.m4a")
                jobs.append((plan["audio_url"], a))
                made.append(a)
                inputs += ["-i", a, "-map", "0:v:0", "-map", "1:a:0"]
            # throttled streams: fetch video+audio in parallel (each is
            # rate-limited per-connection, sequential took >100s/title)
            if len(jobs) > 1:
                with ThreadPoolExecutor(max_workers=2) as ex:
                    futs = [ex.submit(_fetch_to, u, p, ua) for u, p in jobs]
                    for fut in futs:
                        fut.result()  # propagate first failure
            else:
                _fetch_to(jobs[0][0], jobs[0][1], ua)
            if plan["kind"] == "remux":
                inputs += ["-c", "copy"]
            else:
                inputs += [
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                    "-c:a", "aac", "-b:a", "128k",
                ]
        else:
            src = os.path.join(cfg.yt_cache_dir, cache_key + ".src")
            _fetch_to(plan["url"], src, ua)
            made.append(src)
            inputs = ["-i", src, "-c", "copy"]
        # everything is a local file now: no network options, no stalls
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-nostdin"] + inputs
        cmd += ["-movflags", "+faststart", "-f", "mp4", tmp]
        log.info("ffmpeg %s: %s (local)", plan["kind"], cache_key)
        t0 = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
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
        os.replace(tmp, out)  # inside the lock: waiters see a complete file
        for p in made:  # intermediates only needed until the final exists
            try:
                os.unlink(p)
            except OSError:
                pass
    _evict(cfg)
    return out


_prewarm_lock = threading.Lock()
_prewarming = set()        # keys currently being prewarmed (dedupe spam)


def prewarm(cfg, vid):
    """Start the grow session as soon as the DETAIL page opens (the user is
    about to press Play), so by Play time ffmpeg is running and the first
    segment usually exists - the first playlist request then returns at once
    instead of holding the ATV spinner for the whole startup.

    Best-effort background work: never raises, never falls through to the
    full-download fallback (get_or_start is cap-aware and returns None when
    the grow cap is full - a video the user never plays must not start a
    100+ MB download), and skips keys that are running/cached/failed."""
    key = re.sub(r"[^\w-]", "_", str(vid))[:64]
    grow = grow_sessions(cfg)
    if grow.has(key):
        return
    with _prewarm_lock:
        if key in _prewarming:
            return
        _prewarming.add(key)
    try:
        info = _fetch_info(cfg, vid)
        plan = _pick(info)
        if plan["kind"] in ("remux", "transcode"):
            sess = grow.get_or_start(key, plan)
            if sess is not None:
                log.info("yt prewarm: %s ready before Play", key)
    except Exception as e:  # noqa: BLE001 - best effort only
        log.debug("yt prewarm %s: %s", vid, e)
    finally:
        with _prewarm_lock:
            _prewarming.discard(key)


def resolve(cfg, target):
    """Resolve a video id/URL to something the ATV3 native player can play.

    Returns dict: {kind: 'file'|'url'|'hls', location, title, description, thumb}
    """
    try:
        info = _fetch_info(cfg, target)
    except RuntimeError:
        # transient yt-dlp failure (bot-check / network blip): retry once -
        # finished videos resolve through the remux cache, long ones through
        # the instant grow-HLS path on the second pass
        log.warning("ytplay resolve retrying after transient failure: %s", target)
        info = _fetch_info(cfg, target)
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
    # finished remux cache: instant local file, no network at all
    cached = _cache_path(cfg, key)
    if os.path.exists(cached) and os.path.getsize(cached) > 0:
        return {"kind": "file", "location": cached, "title": title,
                "description": description, "thumb": thumb}
    # split-format videos (any length): play while downloading via local
    # growing HLS. Download-then-remux first plays routinely take >100s
    # (throttled googlevideo streams), which reads to the user as
    # "doesn't work"; grow starts in seconds and finishes in background.
    # Finished grow sessions double as the cache.
    if plan["kind"] in ("remux", "transcode"):
        grow = grow_sessions(cfg)
        sess = grow.get_or_start(key, plan)
        if sess is not None:
            # still growing = live-style asset; finished = normal VOD
            done = grow.is_done(sess)
            return {"kind": "grow", "location": key, "title": title,
                    "description": description, "thumb": thumb,
                    "indefinite": not done}
    path = _ffmpeg_remap(cfg, plan["kind"], plan, info, key)
    return {"kind": "file", "location": path, "title": title,
            "description": description, "thumb": thumb}


def resolve_any_url(cfg, url):
    """Try to extract a playable stream from an arbitrary URL (reader try-play)."""
    return resolve(cfg, url)
