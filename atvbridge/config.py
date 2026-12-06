"""Configuration loading for ATVBridge (settings.cfg, INI format)."""

import configparser
import os
import socket


def _expand(path):
    return os.path.abspath(os.path.expanduser(path))


def detect_lan_ip():
    """Best-effort detection of the LAN IP this PC has on the ATV's network."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("1.1.1.1", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Config:
    def __init__(self, path):
        self.path = path
        cp = configparser.ConfigParser()
        if not cp.read(path):
            raise FileNotFoundError(f"config not found: {path}")
        self.cp = cp

        # [server]
        host_ip = cp.get("server", "host_ip", fallback="auto").strip()
        self.host_ip = detect_lan_ip() if host_ip in ("", "auto") else host_ip
        self.dns_port = cp.getint("server", "dns_port", fallback=53)
        self.http_port = cp.getint("server", "http_port", fallback=80)
        self.https_port = cp.getint("server", "https_port", fallback=443)
        self.upstream_dns = cp.get("server", "upstream_dns", fallback="1.1.1.1").strip()
        self.block_apple_updates = cp.getboolean("server", "block_apple_updates", fallback=True)
        self.data_dir = _expand(cp.get("server", "data_dir", fallback="~/.local/share/atvbridge"))
        os.makedirs(self.data_dir, exist_ok=True)

        # [hijack]
        domains = cp.get("hijack", "domains", fallback="trailers.apple.com")
        self.hijack_domains = [d.strip().lower().rstrip(".") for d in domains.split(",") if d.strip()]
        # domains whose traffic we pass through to the real origin (reverse proxy)
        proxy = cp.get("hijack", "proxy_domains", fallback="")
        self.proxy_domains = [d.strip().lower().rstrip(".") for d in proxy.split(",") if d.strip()]

        # [youtube]
        self.youtube_enabled = cp.getboolean("youtube", "enabled", fallback=True)
        self.max_cache_gb = cp.getfloat("youtube", "max_cache_gb", fallback=20)
        # concurrent "watch while prepping" grow sessions (long split videos)
        self.yt_max_grow = cp.getint("youtube", "max_grow_sessions", fallback=3)
        self.yt_format = cp.get(
            "youtube", "format",
            fallback="bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/b[ext=mp4][vcodec^=avc1]/b",
        )
        self.yt_cache_dir = os.path.join(self.data_dir, "cache", "youtube")
        os.makedirs(self.yt_cache_dir, exist_ok=True)
        # optional Netscape cookies.txt (logged-in YouTube: subscriptions feed,
        # mixes, age-restricted videos). Extracted from the PC's Firefox with
        # scripts/extract-youtube-cookies.py
        self.yt_cookies = _expand(cp.get(
            "youtube", "cookies_file",
            fallback=os.path.join(self.data_dir, "youtube-cookies.txt")))

        # [iptv]
        playlists = cp.get("iptv", "playlists", fallback="")
        self.iptv_playlists = [u.strip() for u in playlists.split(",") if u.strip()]
        self.iptv_refresh_hours = cp.getfloat("iptv", "refresh_hours", fallback=12)
        self.iptv_user_agent = cp.get("iptv", "user_agent", fallback="Mozilla/5.0")
        self.iptv_referer = cp.get("iptv", "referer", fallback="").strip()
        self.max_channels_per_group = cp.getint("iptv", "max_channels_per_group", fallback=200)
        self.max_live_sessions = cp.getint("iptv", "max_live_sessions", fallback=6)
        self.iptv_cache_file = os.path.join(self.data_dir, "iptv_cache.json")

        # [web]
        bookmarks = cp.get("web", "bookmarks", fallback="")
        self.bookmarks = [u.strip() for u in bookmarks.split(",") if u.strip()]
        self.reader_timeout = cp.getint("web", "reader_timeout", fallback=15)
        self.reader_max_chars = cp.getint("web", "reader_max_chars", fallback=30000)
        self.reader_max_links = cp.getint("web", "reader_max_links", fallback=150)

        # [log]
        self.log_level = cp.getint("log", "level", fallback=2)
        self.log_file = _expand(cp.get("log", "file", fallback="~/.local/share/atvbridge/atvbridge.log"))
