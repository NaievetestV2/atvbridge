"""HTTP/HTTPS server for ATVBridge.

Plain HTTP on 80 (profile install + fallback) and TLS on 443 (the hijacked app).
Routing:
  /xml/*          ATV XML screens (pages.py)
  /static/*       client JS and images
  /log            POST: client console.log relay (the ATV has no debugger)
  /cert           DER certificate for the ATV profile install
  /img            image proxy (logos etc, cached)
  /hls/*          HLS playlist/segment proxy + ffmpeg live sessions
  /media/proxy    progressive file proxy (Range passthrough)
  /ytfile/*       locally cached remuxed YouTube files (Range)
  *.plist         minimal bag.plist
  anything else   application.js (entry path differs per hijacked app)
"""

import json
import logging
import mimetypes
import os
import re
import ssl
import threading
import time
import urllib.parse
from collections import OrderedDict
from html import escape as htmlesc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from . import certs, sites, youtube
from .iptv import b64d
from .pages import Pages

log = logging.getLogger("atvbridge.web")

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")

_img_cache = OrderedDict()
_IMG_CAP = 300
_CHUNK = 64 * 1024

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "expect",
    "proxy-connection",
}


class TLSServer(ThreadingHTTPServer):
    """HTTPS server that logs every connection and handshake outcome.

    Python's socketserver silently swallows handshake errors in get_request()
    (ssl.SSLError is an OSError), which would hide exactly the failures we
    need to see from the Apple TV - so accept and handshake manually here.
    """

    tls_ctx = None

    def get_request(self):
        conn, addr = self.socket.accept()
        log.info("tls: connection from %s:%d", addr[0], addr[1])
        try:
            conn = self.tls_ctx.wrap_socket(conn, server_side=True)
        except (ssl.SSLError, OSError) as e:
            log.warning("tls: handshake FAILED from %s:%d: %s", addr[0], addr[1], e)
            try:
                conn.close()
            except OSError:
                pass
            raise OSError("tls handshake failed")
        log.info("tls: handshake ok from %s:%d (%s)", addr[0], addr[1], conn.version())
        return conn, addr


def _js_parts():
    with open(os.path.join(STATIC_DIR, "js", "atvutils.js")) as f:
        lib = f.read()
    with open(os.path.join(STATIC_DIR, "js", "entry.js")) as f:
        entry = f.read()
    return lib, entry


def _bag_plist(host):
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>javascript-url</key>
\t<string>https://{host}/application.js</string>
\t<key>auth-type</key>
\t<string>js</string>
\t<key>enabled</key>
\t<string>YES</string>
\t<key>menu-title</key>
\t<string>ATVBridge</string>
\t<key>merchant</key>
\t<string>atvbridge</string>
</dict>
</plist>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ATVBridge"

    # filled by make_handler()
    cfg = None
    pages: Pages = None
    iptv = None
    sessions = None

    # ---------- plumbing ----------

    def log_message(self, fmt, *args):
        # INFO for everything except high-volume media streaming paths, so the
        # journal shows exactly what the Apple TV asks for (and what it never
        # asks for) without drowning in segment fetches.
        line = fmt % args
        p = self.path or ""
        chatty = (
            p.startswith("/hls/seg")
            or p.startswith("/ytfile/")
            or p.startswith("/img")
            or (p.startswith("/hls/live/") and not p.endswith("index.m3u8"))
            or (p.startswith("/hls/yt/") and not p.endswith("index.m3u8"))
        )
        if chatty:
            log.debug("http: %s - %s", line, self.client_address[0])
        else:
            log.info("http: %s - %s", line, self.client_address[0])

    @property
    def host(self):
        # keep a non-standard port if present (dev on high ports); on the real
        # ATV the header has no port and this is just the hijacked domain
        return (self.headers.get("Host") or self.cfg.host_ip).strip()

    def _query(self):
        parts = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        return parts.path, q

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, code, msg):
        try:
            self._send(code, msg)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---------- reverse proxy (proxy_domains) ----------

    def _proxy_host(self):
        h = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        return h if h in self.cfg.proxy_domains else None

    def _maybe_proxy(self):
        """If this request targets a proxy_domain, forward it to the real
        origin over modern TLS and stream the response back. Returns True if
        the request was (attempted to be) handled here."""
        host = self._proxy_host()
        if not host:
            return False
        if (self.headers.get("Expect") or "").lower() == "100-continue":
            self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        length = int(self.headers.get("Content-Length") or 0)
        body = None
        if length:
            if length > 20_000_000:
                self._send(413, "request body too large")
                return True
            body = self.rfile.read(length)
        headers = {}
        for k, v in self.headers.items():
            if k.lower() in HOP_BY_HOP or k.lower() == "host":
                continue
            headers[k] = v
        headers["Host"] = self.headers.get("Host") or host
        headers["Accept-Encoding"] = "identity"
        url = f"https://{host}{self.path}"
        log.info("proxy: %s %s -> %s", self.command, self.path[:160], host)
        if body:
            log.info("proxy: body %s %s: %s", self.command, self.path[:80],
                     body[:600].decode("utf-8", "replace"))
        try:
            resp = requests.request(
                self.command, url, headers=headers, data=body,
                stream=True, timeout=(10, 120), allow_redirects=False,
            )
        except requests.exceptions.SSLError as e:
            # CNAME'd origins sometimes present a cert for the apex name only;
            # the ATV already trusts *us* for this host, so retry without
            # hostname verification rather than failing the app.
            log.warning("proxy: upstream cert mismatch for %s, retrying unverified: %s",
                        host, e)
            try:
                resp = requests.request(
                    self.command, url, headers=headers, data=body,
                    stream=True, timeout=(10, 120), allow_redirects=False,
                    verify=False,
                )
            except Exception as e2:
                log.warning("proxy: upstream failed for %s: %s", url[:160], e2)
                self._send(502, f"upstream unreachable: {e2}")
                return True
        except Exception as e:
            log.warning("proxy: upstream failed for %s: %s", url[:160], e)
            self._send(502, f"upstream unreachable: {e}")
            return True
        with resp:
            self._proxy_stream(resp)
        return True

    def _proxy_stream(self, resp):
        hdrs = {}
        for k, v in resp.headers.items():
            if k.lower() in HOP_BY_HOP:
                continue
            hdrs[k] = v
        # iter_content() yields decoded bytes - drop encoding/length headers
        if (resp.headers.get("Content-Encoding") or "identity").lower() != "identity":
            hdrs = {k: v for k, v in hdrs.items()
                    if k.lower() not in ("content-encoding", "content-length")}
        has_len = any(k.lower() == "content-length" for k in hdrs)
        self.send_response(resp.status_code)
        for k, v in hdrs.items():
            self.send_header(k, v)
        if not has_len:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            for chunk in resp.iter_content(_CHUNK):
                if not chunk:
                    continue
                if has_len:
                    self.wfile.write(chunk)
                else:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            if not has_len:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            pass  # client went away mid-stream - normal for media

    # ---------- GET ----------

    def do_GET(self):
        try:
            if self._maybe_proxy():
                return
            self._route_GET()
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            pass
        except Exception as e:
            log.exception("GET %s failed", self.path)
            try:
                self._error(500, f"server error: {e}")
            except Exception:
                pass

    def do_HEAD(self):
        try:
            if self._maybe_proxy():
                return
            self._route_GET()
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            pass
        except Exception as e:
            log.exception("HEAD %s failed", self.path)
            try:
                self._error(500, f"server error: {e}")
            except Exception:
                pass

    def _route_GET(self):
        path, q = self._query()

        if path == "/":
            return self._send(200, "ATVBridge is running.\n")
        if path == "/favicon.ico":
            return self._send(204, b"")
        if path == "/cert":
            return self._send(200, certs.cert_der_bytes(self.cfg),
                              ctype="application/x-x509-ca-cert")
        if path == "/log":
            return self._send(204, b"")

        # phone "cast": a phone browser on the LAN queues a link here and
        # the ATV plays it from the "Play from phone" menu (the ATV3 has no
        # cast/AirPlay-receiver API we can implement, this is the LAN queue)
        if path == "/cast":
            return self._serve_cast(q)

        # ATV XML screens
        if path.startswith("/xml/"):
            return self._serve_page(path, q)

        # client JS
        if path.endswith("application.js") or path.endswith(".js") and path.count("/") <= 2 and not path.startswith("/static/"):
            lib, entry = _js_parts()
            js = lib + "\n" + entry.replace("__ATVB_HOST__", self.host)
            return self._send(200, js, ctype="application/javascript; charset=utf-8")
        if path.endswith(".plist"):
            return self._send(200, _bag_plist(self.host), ctype="application/xml")

        # static files
        if path.startswith("/static/"):
            return self._serve_static(path)

        # image proxy
        if path == "/img":
            return self._serve_img(q.get("src", ""))

        # HLS
        if path == "/hls/proxy":
            return self._serve_hls_proxy(q.get("src", ""))
        if path == "/hls/seg":
            return self._serve_hls_seg(q.get("src", ""))
        if path.startswith("/hls/live/"):
            return self._serve_live(path)
        if path == "/hls/ytchain.m3u8":
            return self._serve_ytchain(q)
        if path.startswith("/hls/yt/"):
            return self._serve_yt_grow(path)

        # media
        if path == "/media/proxy":
            return self._serve_media_proxy(q.get("src", ""))
        if path.startswith("/ytfile/"):
            return self._serve_ytfile(path)

        # unknown path on a hijacked host: the app is probably asking for its
        # entry JS at a firmware-specific location -> hand it ours.
        lib, entry = _js_parts()
        js = lib + "\n" + entry.replace("__ATVB_HOST__", self.host)
        return self._send(200, js, ctype="application/javascript; charset=utf-8")

    # ---------- pages ----------

    def _serve_page(self, path, q):
        p = self.pages
        host = self.host
        routes = {
            "/xml/home.xml": lambda: p.home(host),
            "/xml/ytsearch.xml": lambda: p.yt_search_page(host),
            "/xml/ytresults.xml": lambda: p.yt_results(host, q.get("searchTerm", "")),
            "/xml/ytfeed.xml": lambda: p.yt_feed(
                host, q.get("which", "subs"), q.get("list", "")),
            "/xml/ytdetail.xml": lambda: p.yt_detail(host, q.get("id", "")),
            "/xml/ytplay.xml": lambda: p.yt_play(
                host, q.get("id", ""), q.get("autoplay"), q.get("loop")),
            "/xml/playback.xml": lambda: p.playback_page(host),
            "/xml/playtoggle.xml": lambda: p.play_toggle(host, q.get("which", "")),
            "/xml/cast.xml": lambda: p.cast_page(host),
            "/xml/castclear.xml": lambda: p.cast_clear(host),
            "/xml/tvgroups.xml": lambda: p.tv_groups(host),
            "/xml/tvchannels.xml": lambda: p.tv_channels(host, q.get("group", "")),
            "/xml/tvplay.xml": lambda: p.tv_play(host, q.get("src", ""), q.get("name", "Live TV")),
            "/xml/websearch.xml": lambda: p.web_search_page(host),
            "/xml/webresults.xml": lambda: p.web_results(host, q.get("searchTerm", "")),
            "/xml/read.xml": lambda: p.read(host, q.get("src", "")),
            "/xml/links.xml": lambda: p.links(host, q.get("src", "")),
            "/xml/tryplay.xml": lambda: p.tryplay(host, q.get("src", "")),
            "/xml/about.xml": lambda: p.about(host),
        }
        fn = routes.get(path)
        if fn is None:
            return self._send(404, "unknown page")
        body = fn()
        return self._send(200, body, ctype="application/xml; charset=utf-8")

    # ---------- POST (client logs) ----------

    def do_POST(self):
        if self._maybe_proxy():
            return
        path, _ = self._query()
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(min(length, 64_000)) if length else b""
        if path == "/log":
            try:
                line = data.decode("utf-8", "replace").strip()
                if line:
                    with open(os.path.join(self.cfg.data_dir, "client.log"), "a") as f:
                        f.write(line[:4000] + "\n")
                    log.debug("client: %s", line[:300])
            except OSError:
                pass
            return self._send(204, b"")
        self._send(404, "not found")

    # ---------- static ----------

    def _serve_static(self, path):
        rel = os.path.normpath(path[len("/static/"):])
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not full.startswith(STATIC_DIR + os.sep) or not os.path.isfile(full):
            return self._send(404, "not found")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as f:
            return self._send(200, f.read(), ctype=ctype)

    # ---------- proxies ----------

    def _serve_img(self, src):
        if not src:
            return self._send(400, "missing src")
        try:
            url = b64d(src)
        except Exception:
            return self._send(400, "bad src")
        if url in _img_cache:
            _img_cache.move_to_end(url)
            entry = _img_cache[url]
            return self._send(200, entry[1], ctype=entry[0])
        try:
            r = requests.get(url, timeout=10, headers={"User-Agent": sites.UA})
            r.raise_for_status()
            body = r.content[:5_000_000]
            ctype = r.headers.get("Content-Type", "image/jpeg")
        except Exception as e:
            return self._send(502, f"image fetch failed: {e}")
        _img_cache[url] = (ctype, body)
        while len(_img_cache) > _IMG_CAP:
            _img_cache.popitem(last=False)
        return self._send(200, body, ctype=ctype)

    def _serve_hls_proxy(self, src):
        try:
            url = b64d(src)
            text = self.iptv.proxied_playlist(url, self.host)
        except Exception as e:
            log.warning("hls proxy failed: %s", e)
            return self._send(502, f"playlist fetch failed: {e}")
        return self._send(200, text, ctype="application/vnd.apple.mpegurl")

    def _serve_hls_seg(self, src):
        try:
            url = b64d(src)
            resp = self.iptv.fetch_segment(url, self.headers.get("Range"))
        except Exception as e:
            return self._send(502, f"segment fetch failed: {e}")
        with resp:
            default = resp.headers.get("Content-Type", "video/mp2t")
            self._stream_upstream(resp, default)

    def _stream_upstream(self, resp, default_ctype):
        """Stream an upstream requests.Response to the client (identity encoding,
        Content-Length passthrough or chunked)."""
        ctype = resp.headers.get("Content-Type") or default_ctype
        status = resp.status_code if resp.status_code in (200, 206) else 502
        has_len = bool(resp.headers.get("Content-Length"))
        extra = {}
        for h in ("Content-Range", "Content-Length"):
            if resp.headers.get(h):
                extra[h] = resp.headers[h]
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for k, v in extra.items():
            self.send_header(k, v)
        chunked = not has_len
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            for chunk in resp.iter_content(_CHUNK):
                if not chunk:
                    continue
                if chunked:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                else:
                    self.wfile.write(chunk)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            pass  # client (ATV/ffprobe) went away mid-stream - normal for HLS

    def _serve_live(self, path):
        parts = path.strip("/").split("/")  # hls, live, key, name
        if len(parts) != 4:
            return self._send(404, "bad path")
        _, _, key, name = parts
        try:
            with self.sessions.lock:
                sess = self.sessions.sessions.get(key)
            if sess is None:
                return self._send(404, "unknown session")
            if name == "index.m3u8":
                text = self.sessions.playlist(key, sess["url"])
                return self._send(200, text,
                                  ctype="application/vnd.apple.mpegurl")
            path_file = self.sessions.segment(key, name)
            return self._serve_local_file(path_file, self.headers.get("Range"),
                                          default_ctype="video/mp2t")
        except FileNotFoundError:
            return self._send(404, "segment not found")
        except Exception as e:
            log.warning("live request failed: %s", e)
            return self._send(502, str(e)[:300])

    def _serve_yt_grow(self, path):
        # /hls/yt/<key>/index.m3u8 or /hls/yt/<key>/seg00001.ts
        parts = path.strip("/").split("/")
        if len(parts) != 4 or parts[:2] != ["hls", "yt"]:
            return self._send(404, "bad path")
        _, _, key, name = parts
        if not re.fullmatch(r"[\w-]{1,64}", key):
            return self._send(404, "bad key")
        grow = youtube.grow_sessions(self.cfg)
        try:
            if name == "index.m3u8":
                text = grow.playlist(key)
                return self._send(200, text,
                                  ctype="application/vnd.apple.mpegurl")
            seg = grow.segment(key, name)
            return self._serve_local_file(seg, self.headers.get("Range"),
                                          default_ctype="video/mp2t")
        except (FileNotFoundError, ValueError):
            return self._send(404, "segment not found")
        except KeyError:
            return self._send(404, "unknown session")
        except Exception as e:
            log.warning("yt grow request failed: %s", e)
            return self._send(502, str(e)[:300])

    def _serve_ytchain(self, q):
        keys = [k for k in (q.get("keys", "").split(",")) if k]
        if not keys or len(keys) > 4 or not all(
                re.fullmatch(r"[\w-]{1,64}", k) for k in keys):
            return self._send(400, "bad keys")
        try:
            repeat = max(1, min(5, int(q.get("repeat", "1"))))
        except ValueError:
            repeat = 1
        grow = youtube.grow_sessions(self.cfg)
        try:
            text, _complete = grow.chain_playlist(keys, self.host, repeats=repeat)
            return self._send(200, text,
                              ctype="application/vnd.apple.mpegurl")
        except KeyError:
            return self._send(404, "unknown session")
        except Exception as e:
            log.warning("ytchain request failed: %s", e)
            return self._send(502, str(e)[:300])

    def _serve_cast(self, q):
        """Phone-browser page (http://<PC-IP>/cast): queue a video link for
        the ATV's "Play from phone" menu."""
        url = (q.get("url", "") or "").strip()
        head = ("<meta name='viewport' content='width=device-width'>"
                "<title>ATVBridge cast</title>"
                "<body style='font-family:sans-serif;margin:20px'>"
                "<h2>Cast to Apple TV (ATVBridge)</h2>")
        form = ("<form method='get' action='/cast'>"
                "<input name='url' style='width:95%;font-size:16px' "
                "placeholder='Paste a YouTube or video link'>"
                "<p><button style='font-size:16px'>Send to TV</button></p>"
                "</form><p>Then on the TV open: Play from phone (cast).</p>")
        if url:
            if url.startswith(("http://", "https://")) and len(url) < 2000:
                try:
                    with open(os.path.join(self.cfg.data_dir, "cast.json"), "w") as f:
                        json.dump({"url": url, "ts": time.time()}, f)
                    body = (head + "<p><b>Queued:</b> " + htmlesc(url[:200]) +
                            "</p><p>On the TV open <b>Play from phone</b> "
                            "in the YouTube section.</p>" + form + "</body>")
                    return self._send(200, body, ctype="text/html; charset=utf-8")
                except OSError as e:
                    return self._send(500, f"cannot queue: {e}")
            body = (head + "<p>Please paste a full http(s) link.</p>" +
                    form + "</body>")
            return self._send(200, body, ctype="text/html; charset=utf-8")
        return self._send(200, head + form + "</body>",
                          ctype="text/html; charset=utf-8")

    def _serve_media_proxy(self, src):
        try:
            url = b64d(src)
        except Exception:
            return self._send(400, "bad src")
        headers = self.iptv.stream_headers(url)
        headers["Accept-Encoding"] = "identity"
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        try:
            resp = requests.get(url, headers=headers, timeout=20, stream=True)
        except Exception as e:
            return self._send(502, f"fetch failed: {e}")
        with resp:
            self._stream_upstream(resp, "video/mp4")

    def _serve_ytfile(self, path):
        name = os.path.basename(path)
        full = os.path.normpath(os.path.join(self.cfg.yt_cache_dir, name))
        if not full.startswith(self.cfg.yt_cache_dir + os.sep) or not os.path.isfile(full):
            return self._send(404, "not cached")
        return self._serve_local_file(full, self.headers.get("Range"),
                                      default_ctype="video/mp4")

    def _serve_local_file(self, full, range_header, default_ctype):
        size = os.path.getsize(full)
        start, end = 0, size - 1
        code = 200
        if range_header and range_header.startswith("bytes="):
            try:
                spec = range_header[6:].split(",")[0]
                s, _, e = spec.partition("-")
                if s:
                    start = int(s)
                if e:
                    end = min(int(e), size - 1)
                if start > end or start >= size:
                    raise ValueError("bad range")
                code = 206
            except ValueError:
                start, end, code = 0, size - 1, 200
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", default_ctype)
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        try:
            with open(full, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def make_handler(cfg, pages, iptv, sessions):
    return type("BoundHandler", (Handler,), {
        "cfg": cfg, "pages": pages, "iptv": iptv, "sessions": sessions,
    })


def start(cfg, log_, stop, cert_file, key_file):
    """Start HTTPS (443) and HTTP (80) servers. Returns (https_srv, http_srv)."""
    iptv = None
    sessions = None
    # late imports to avoid cycles at module load
    from .iptv import IPTV, LiveSessions
    iptv = IPTV(cfg)
    sessions = LiveSessions(cfg)
    pages = Pages(cfg, iptv, sessions)
    handler = make_handler(cfg, pages, iptv, sessions)

    # warm playlists in the background
    threading.Thread(target=iptv.refresh, kwargs={"force": True}, daemon=True).start()

    http_srv = ThreadingHTTPServer(("0.0.0.0", cfg.http_port), handler)
    http_srv.daemon_threads = True

    https_srv = TLSServer(("0.0.0.0", cfg.https_port), handler)
    https_srv.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_file, key_file)
    # the listening socket stays raw: TLSServer.get_request() accepts and
    # handshakes per connection so every attempt is logged
    https_srv.tls_ctx = ctx

    threading.Thread(target=http_srv.serve_forever, name="http", daemon=True).start()
    threading.Thread(target=https_srv.serve_forever, name="https", daemon=True).start()
    log_.info("web: http/%d and https/%d listening", cfg.http_port, cfg.https_port)
    return https_srv, http_srv
