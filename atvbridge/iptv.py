"""IPTV / live TV for ATVBridge.

- Parses M3U playlists (default: iptv-org incl. Thailand -> Channel 3 / "3 HD")
- Classifies streams: HLS -> proxied playlist, MP4 -> media proxy,
  TS/DASH/unknown -> ffmpeg session remuxed to HLS on demand
- HLS proxy rewrites every URI (variants, segments, EXT-X-KEY/MAP) through this
  server and attaches the configured User-Agent / Referer, because most IPTV
  servers reject unknown clients.
"""

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse

import requests

log = logging.getLogger("atvbridge.iptv")

ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


def b64e(url):
    return base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def b64d(tok):
    pad = "=" * (-len(tok) % 4)
    return base64.urlsafe_b64decode(tok + pad).decode("utf-8", "replace")


def parse_m3u(text, source_label=""):
    channels = []
    name, attrs = None, {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            head, _, name = line.partition(",")
            name = name.strip() or "Unknown"
            attrs = dict(ATTR_RE.findall(head))
        elif not line.startswith("#"):
            if name:
                category = (attrs.get("group-title") or "").strip() or "General"
                channels.append({
                    "name": name,
                    "url": line,
                    "logo": (attrs.get("tvg-logo") or "").strip(),
                    "source": source_label or "Other",
                    "group": category,
                    "tvg_id": (attrs.get("tvg-id") or "").strip(),
                })
            name, attrs = None, {}
    return channels


# Channel 3 (TV3 Thailand, "3 HD"/HD33 - DTT 33) is the priority channel here;
# Thairath TV is 32 and must not be confused with it.
CH3_RE = re.compile(r"^(3\s*HD|channel\s*3\b|ch\.?\s*3\b|tv3\b)", re.I)

# Verified-working replacements for playlist URLs that died upstream
# (iptv-org th.m3u entries on dead CDNs). Sourced from the tested
# huakwan/iptv Thai playlist and probe-verified through our own proxy.
# Keyed by lowercase tvg-id; re-check before extending.
URL_OVERRIDES = {
    "one31.th@sd": "https://live-us1.thaimomo.com/live-as/chone-2/playlist.m3u8",
    "channel5.th@sd": "https://nodelive.thaitv5hd.com/hls/tv5hdlive-for-thaitv5hdcom/stream_1.m3u8",
    "channel7.th@sd": "https://live-cdn.ch7.com/out/v1/eafeb02c55b64a15b278b1e66c7fc776/playlist.m3u8",
    "gmm25.th@sd": "https://live-us1.thaimomo.com/live-as/chgmmchannel-2/playlist.m3u8",
    "true4u.th@sd": "https://live-us1.thaimomo.com/live-as/chTrue4u-2/playlist.m3u8",
    "workpointtv.th@sd": "https://live-us1.thaimomo.com/live-as/chworkpointt-2/playlist.m3u8",
}

# Fallback by normalized channel-name prefix (letters/digits only), for
# entries whose tvg-id does not match the table above.
NAME_OVERRIDES = {
    "one31": URL_OVERRIDES["one31.th@sd"],
    "channel5": URL_OVERRIDES["channel5.th@sd"],
    "channel7": URL_OVERRIDES["channel7.th@sd"],
    "gmm25": URL_OVERRIDES["gmm25.th@sd"],
    "true4u": URL_OVERRIDES["true4u.th@sd"],
    "workpointtv": URL_OVERRIDES["workpointtv.th@sd"],
    "workpoint": URL_OVERRIDES["workpointtv.th@sd"],
}

# Channels confirmed dead upstream on 2026-12-06 (404 dead CDN / 403 for
# every UA / connect timeout). Hidden from the ATV lists instead of leaving
# broken entries; delete a line here if the channel comes back upstream.
DEAD_TVG_IDS = {
    "altv.th@sd",                      # byteark 403
    "cartoonnetworkasia.sg@thailand",  # connection refused
    "dramachannel.th@sd",              # v2h-cdn 404 (CDN gone)
    "etv.th@sd",                       # connect timeout
    "jkn18.th@sd",                     # v2h-cdn 404
    "laothaitv.us@sd",                 # malimarcdn 403
    "mangorn.th@sd",                   # connect timeout
    "mayachannel.th@sd",               # connect timeout
    "nattv.us@sd",                     # malimarcdn 403
    "policetv.th@sd",                  # 404
    "stouchannel.th@sd",               # connect timeout
    "thaiban83.th@sd",                 # v2h-cdn 404
    "tnn16.th@sd",                     # v2h-cdn 404
    "zeenung.th@sd",                   # geo/connect fail (amagi)
    "dopachannel.th@sd",               # connect timeout
}


def _norm_name(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def load_health_dead(cfg):
    """Tvg-ids recorded dead by scripts/probe-channels.py (data_dir/
    iptv_health.json). Editable without a code change; re-running the
    probe script refreshes it."""
    try:
        with open(os.path.join(cfg.data_dir, "iptv_health.json")) as f:
            data = json.load(f)
        dead = data.get("dead") or {}
        return {str(k).strip().lower() for k in dead}
    except (OSError, ValueError):
        return set()


def apply_channel_fixes(channels, dead_extra=()):
    """Drop confirmed-dead channels, swap dead URLs for verified ones, and
    remove exact duplicates. Applied on disk load and after every refresh,
    so playlist updates cannot resurrect dead entries."""
    dead = DEAD_TVG_IDS | set(dead_extra)
    out, seen = [], set()
    for ch in channels:
        tid = (ch.get("tvg_id") or "").strip().lower()
        if tid in dead:
            continue
        url = URL_OVERRIDES.get(tid)
        if not url:
            nn = _norm_name(ch.get("name"))
            for pref, u in NAME_OVERRIDES.items():
                if nn.startswith(pref):
                    url = u
                    break
        if url and ch.get("url") != url:
            ch = dict(ch)
            ch["url"] = url
        key = (tid, ch.get("url"))
        if key in seen:
            continue
        seen.add(key)
        out.append(ch)
    return out


def _ch3_sort_key(ch):
    if CH3_RE.match(ch["name"]) or ch["tvg_id"].lower().startswith("3hd"):
        return (0, "")
    return (1, ch["name"].lower())


class IPTV:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.channels = []
        self.loaded_at = 0.0
        self._refreshing = False
        self._load_disk()

    # ---------- playlist loading ----------

    def _load_disk(self):
        try:
            with open(self.cfg.iptv_cache_file) as f:
                data = json.load(f)
            # drop entries from older cache formats (missing fields force a refresh)
            loaded = [c for c in data.get("channels", [])
                      if "source" in c and "name" in c and "url" in c]
            self.channels = apply_channel_fixes(
                loaded, dead_extra=load_health_dead(self.cfg))
            self.loaded_at = data.get("loaded_at", 0)
            log.info("iptv: loaded %d channels from disk cache", len(self.channels))
        except (OSError, ValueError):
            pass

    def _save_disk(self):
        try:
            with open(self.cfg.iptv_cache_file, "w") as f:
                json.dump({"loaded_at": self.loaded_at, "channels": self.channels}, f)
        except OSError as e:
            log.warning("iptv: cannot write cache: %s", e)

    def refresh(self, force=False):
        """Refresh playlists if stale. Returns True if data is available."""
        max_age = self.cfg.iptv_refresh_hours * 3600
        with self.lock:
            fresh = time.time() - self.loaded_at < max_age
            if self.channels and fresh:
                return True
            if self._refreshing:
                return bool(self.channels)
            self._refreshing = True
        threading.Thread(target=self._do_refresh, daemon=True).start()
        # wait up to 20s for first-ever load
        deadline = time.time() + 20
        while time.time() < deadline:
            with self.lock:
                if self.channels:
                    return True
                if not self._refreshing:
                    return bool(self.channels)
            time.sleep(0.3)
        return bool(self.channels)

    def _do_refresh(self):
        channels = []
        seen_tid = {}  # tvg-id -> playlist index; first source wins
        for idx, url in enumerate(self.cfg.iptv_playlists):
            label = self._source_label(url)
            try:
                r = requests.get(
                    url, timeout=30,
                    headers={"User-Agent": self.cfg.iptv_user_agent},
                )
                r.raise_for_status()
                got = parse_m3u(r.text, source_label=label)
                kept = []
                for ch in got:
                    # later sources (e.g. huakwan th.m3u) only contribute
                    # channels the earlier sources do not have; dead URLs in
                    # the first source are repaired by URL_OVERRIDES below.
                    tid = (ch.get("tvg_id") or "").strip().lower()
                    if tid and seen_tid.get(tid, idx) != idx:
                        continue
                    if tid:
                        seen_tid.setdefault(tid, idx)
                    kept.append(ch)
                channels.extend(kept)
                log.info("iptv: %s -> %d channels (%d new)", label, len(got), len(kept))
            except Exception as e:
                log.warning("iptv: failed to load %s: %s", url, e)
        channels = apply_channel_fixes(
            channels, dead_extra=load_health_dead(self.cfg))
        if channels:
            with self.lock:
                self.channels = channels
                self.loaded_at = time.time()
                self._refreshing = False
            self._save_disk()
        else:
            with self.lock:
                self._refreshing = False

    @staticmethod
    def _source_label(url):
        path = urllib.parse.urlparse(url).path.rstrip("/")
        name = path.rsplit("/", 1)[-1] or "playlist"
        name = name.rsplit(".", 1)[0]
        special = {"th": "Thailand", "news": "News", "sports": "Sports",
                   "entertainment": "Entertainment", "kids": "Kids"}
        return special.get(name, name.replace("-", " ").title())

    # ---------- queries ----------

    def groups(self):
        # group by source playlist (Thailand first), not by category
        counts = {}
        for ch in self.channels:
            counts[ch["source"]] = counts.get(ch["source"], 0) + 1

        def key(item):
            name = item[0]
            return (0 if name == "Thailand" else 1, name.lower())
        return sorted(counts.items(), key=key)

    def channels_in(self, source):
        cap = self.cfg.max_channels_per_group
        chans = [c for c in self.channels if c["source"] == source]
        chans.sort(key=_ch3_sort_key)
        return chans[:cap]

    def find(self, url):
        for ch in self.channels:
            if ch["url"] == url:
                return ch
        return None

    # ---------- stream handling ----------

    @staticmethod
    def classify(url):
        low = url.split("?")[0].lower()
        if ".m3u8" in low:
            return "hls"
        if ".mp4" in low or ".m4v" in low:
            return "file"
        return "live"  # .ts / .mpd / no extension -> ffmpeg session

    def stream_headers(self, url):
        headers = {"User-Agent": self.cfg.iptv_user_agent}
        referer = self.cfg.iptv_referer
        if not referer:
            parts = urllib.parse.urlparse(url)
            if parts.scheme and parts.netloc:
                referer = f"{parts.scheme}://{parts.netloc}/"
        if referer:
            headers["Referer"] = referer
        return headers

    def proxied_playlist(self, url, host):
        """Fetch an upstream playlist and rewrite all URIs through our server."""
        r = requests.get(url, headers=self.stream_headers(url), timeout=15)
        r.raise_for_status()
        # relative URIs must resolve against the FINAL url (redirects), and a
        # master playlist's non-comment lines are variant playlists -> proxy,
        # while a media playlist's are segments -> seg
        if "#EXTM3U" not in r.text[:500] and "#EXTINF" not in r.text \
                and "#EXT-X-" not in r.text:
            # geo-block / error pages served with HTTP 200 (plain text)
            raise ValueError("upstream did not return a playlist: "
                             + r.text[:120].replace("\n", " "))
        is_master = "#EXT-X-STREAM-INF" in r.text or "#EXT-X-MEDIA:" in r.text
        return self.rewrite_playlist(r.text, r.url, host, is_master=is_master)

    @staticmethod
    def rewrite_playlist(text, base_url, host, is_master=False):
        scheme = "https"  # page is served over https
        out = []

        def target(absu, playlist=False):
            ep = "/hls/proxy" if playlist else "/hls/seg"
            return f"{scheme}://{host}{ep}?src={b64e(absu)}"

        for line in text.splitlines():
            s = line.strip()
            if not s:
                out.append("")
                continue
            if s.startswith("#"):
                def repl(m):
                    absu = urllib.parse.urljoin(base_url, m.group(1))
                    return 'URI="' + target(absu, playlist=is_master) + '"'
                out.append(re.sub(r'URI="([^"]+)"', repl, line))
            else:
                absu = urllib.parse.urljoin(base_url, s)
                out.append(target(absu, playlist=is_master))
        if not any(l.startswith("#EXTM3U") for l in out):
            # headerless segment lists exist upstream; the ATV parser
            # requires the EXTM3U tag - synthesize a minimal header
            out = ["#EXTM3U", "#EXT-X-VERSION:3"] + out
        return "\n".join(out) + "\n"

    def fetch_segment(self, url, range_header=None):
        headers = self.stream_headers(url)
        headers["Accept-Encoding"] = "identity"
        if range_header:
            headers["Range"] = range_header
        return requests.get(url, headers=headers, timeout=20, stream=True)


class LiveSessions:
    """On-demand ffmpeg remux of raw TS/DASH/no-ext live streams to HLS."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()  # reentrant: _start/_evict run with it held
        self.sessions = {}  # key -> {dir, proc, last, failed}
        self.base = os.path.join(cfg.data_dir, "live")
        os.makedirs(self.base, exist_ok=True)
        threading.Thread(target=self._reaper, daemon=True).start()

    @staticmethod
    def key_for(url):
        return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]

    def playlist(self, key, url, wait=12):
        with self.lock:
            sess = self.sessions.get(key)
            if sess is None or not os.path.isdir(sess["dir"]):
                self._evict_for_new()
                sess = self._start(key, url)
            sess["last"] = time.time()
        return self._await_ready(
            sess, key, wait,
            lambda transcode: self._restart(key, url, transcode))

    def chain_playlist(self, inputs, wait=30):
        """HLS session playing several inputs back-to-back (autoplay-next /
        loop): ffmpeg concat demuxer -> local HLS, keys are content-derived
        so repeat plays reuse the session. Returns the session key."""
        key = hashlib.sha1(
            ("chain:\n" + "\n".join(inputs)).encode("utf-8")).hexdigest()[:16]
        with self.lock:
            sess = self.sessions.get(key)
            if sess is None or not os.path.isdir(sess["dir"]):
                self._evict_for_new()
                sess = self._start_chain(key, inputs)
            sess["last"] = time.time()
        self._await_ready(
            sess, key, wait,
            lambda transcode: self._restart_chain(key, inputs, transcode))
        return key

    def _restart(self, key, url, transcode):
        with self.lock:
            old = self.sessions.get(key)
            if old:
                self._kill(old)
            return self._start(key, url, transcode=transcode)

    def _restart_chain(self, key, inputs, transcode):
        with self.lock:
            old = self.sessions.get(key)
            if old:
                self._kill(old)
            return self._start_chain(key, inputs, transcode=transcode)

    def _await_ready(self, sess, key, wait, restart):
        path = os.path.join(sess["dir"], "index.m3u8")
        deadline = time.time() + wait
        while time.time() < deadline:
            if os.path.exists(path) and os.path.getsize(path) > 0:
                with open(path) as f:
                    return f.read()
            if sess["proc"].poll() is not None and sess["proc"].returncode != 0:
                if not sess.get("retried"):
                    sess["retried"] = True
                    sess = restart(transcode=True)
                    sess["retried"] = True
                    path = os.path.join(sess["dir"], "index.m3u8")
                    continue
                raise RuntimeError("stream failed: " + (sess.get("err") or "ffmpeg error")[-300:])
            time.sleep(0.3)
        if os.path.exists(path):
            with open(path) as f:
                return f.read()
        raise RuntimeError("stream did not start")

    def segment(self, key, name):
        if not re.fullmatch(r"[\w.-]+\.(?:ts|m4s|mp4|aac|vtt)", name):
            raise ValueError("bad segment name")
        sess = self.sessions.get(key)
        if not sess:
            raise KeyError("no session")
        sess["last"] = time.time()
        path = os.path.join(sess["dir"], name)
        if not os.path.exists(path):
            raise FileNotFoundError(name)
        return path

    def _start(self, key, url, transcode=False):
        sdir = os.path.join(self.cfg.data_dir, "live", key)
        shutil.rmtree(sdir, ignore_errors=True)
        os.makedirs(sdir, exist_ok=True)
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", "-nostdin",
            "-user_agent", self.cfg.iptv_user_agent,
            "-headers", f"Referer: {self.cfg.iptv_referer or url}\r\n",
            "-i", url,
        ]
        if transcode:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
                    "-c:a", "aac", "-b:a", "96k"]
        else:
            cmd += ["-c", "copy"]
        cmd += [
            "-f", "hls", "-hls_time", "4", "-hls_list_size", "10",
            "-hls_flags", "delete_segments+append_list+omit_endlist+independent_segments",
            "-hls_segment_filename", os.path.join(sdir, "seg%05d.ts"),
            os.path.join(sdir, "index.m3u8"),
        ]
        log.info("live: starting %s (%s)", key, "transcode" if transcode else "copy")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True)
        sess = {"dir": sdir, "proc": proc, "last": time.time(),
                "retried": transcode, "url": url}
        with self.lock:
            self.sessions[key] = sess
        return sess

    def _start_chain(self, key, inputs, transcode=False):
        """ffmpeg concat of several inputs (local files or http(s) URLs)
        remuxed to HLS. Copy first; the caller retries transcoded."""
        sdir = os.path.join(self.cfg.data_dir, "live", key)
        shutil.rmtree(sdir, ignore_errors=True)
        os.makedirs(sdir, exist_ok=True)
        list_path = os.path.join(sdir, "inputs.txt")
        with open(list_path, "w") as f:
            for inp in inputs:
                f.write("file '%s'\n" % str(inp).replace("'", "'\\''"))
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", "-nostdin",
            "-protocol_whitelist", "file,http,https,tcp,tls",
            "-f", "concat", "-safe", "0", "-i", list_path,
        ]
        if transcode:
            # normalize: concat filter needs identical params; scale/pad
            cmd += [
                "-filter_complex",
                "[0:v]scale=1280:-2:force_original_aspect_ratio=decrease,"
                "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v]",
                "-map", "[v]", "-map", "0:a:0?",
                "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
                "-c:a", "aac", "-b:a", "96k",
            ]
        else:
            cmd += ["-c", "copy"]
        cmd += [
            "-user_agent", self.cfg.iptv_user_agent,
            "-f", "hls", "-hls_time", "4", "-hls_list_size", "10",
            "-hls_flags", "delete_segments+append_list+omit_endlist+independent_segments",
            "-hls_segment_filename", os.path.join(sdir, "seg%05d.ts"),
            os.path.join(sdir, "index.m3u8"),
        ]
        log.info("live chain: starting %s (%d inputs, %s)",
                 key, len(inputs), "transcode" if transcode else "copy")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        sess = {"dir": sdir, "proc": proc, "last": time.time(),
                "retried": transcode, "url": None, "inputs": list(inputs)}
        with self.lock:
            self.sessions[key] = sess
        return sess

    @staticmethod
    def _kill(sess):
        try:
            sess["proc"].terminate()
            try:
                sess["proc"].wait(timeout=5)
            except subprocess.TimeoutExpired:
                sess["proc"].kill()
        except Exception:
            pass
        shutil.rmtree(sess["dir"], ignore_errors=True)

    def _evict_for_new(self):
        cap = self.cfg.max_live_sessions
        with self.lock:
            while len(self.sessions) >= cap:
                oldest = min(self.sessions.items(), key=lambda kv: kv[1]["last"])
                log.info("live: evicting idle session %s", oldest[0])
                self._kill(oldest[1])
                del self.sessions[oldest[0]]

    def _reaper(self):
        while True:
            time.sleep(30)
            with self.lock:
                for key, sess in list(self.sessions.items()):
                    dead = sess["proc"].poll() is not None
                    idle = time.time() - sess["last"] > 180
                    if dead or idle:
                        log.info("live: reaping %s", key)
                        self._kill(sess)
                        del self.sessions[key]
