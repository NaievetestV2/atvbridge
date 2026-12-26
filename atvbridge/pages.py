"""All ATV XML screens for ATVBridge.

Every page is built against the Host header of the current request, so URLs
work no matter which hijacked app domain the Apple TV used to get here.
"""

import json
import logging
import os
import re
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import sites, xmlutil, youtube
from .iptv import b64d, b64e

log = logging.getLogger("atvbridge.pages")

VERSION = "1.0.0"


# ---------- playback preferences + phone-cast queue (persisted in data_dir) ----------

def _playback_path(cfg):
    return os.path.join(cfg.data_dir, "playback.json")


def playback_state(cfg):
    try:
        with open(_playback_path(cfg)) as f:
            d = json.load(f)
        return {"autoplay": bool(d.get("autoplay")), "loop": bool(d.get("loop"))}
    except (OSError, ValueError):
        return {"autoplay": False, "loop": False}


def save_playback_state(cfg, state):
    try:
        with open(_playback_path(cfg), "w") as f:
            json.dump(state, f)
    except OSError as e:
        log.warning("cannot save playback state: %s", e)


def cast_queue_path(cfg):
    return os.path.join(cfg.data_dir, "cast.json")


def cast_state(cfg):
    try:
        with open(cast_queue_path(cfg)) as f:
            d = json.load(f)
        url = (d.get("url") or "").strip()
        return url or None
    except (OSError, ValueError):
        return None


_YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/)([\w-]{11})")


def _dur(seconds):
    try:
        s = int(float(seconds))
    except (TypeError, ValueError):
        return None
    if s <= 0:
        return None
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _host_label(url):
    try:
        netloc = urllib.parse.urlparse(url).netloc
        return netloc.removeprefix("www.") or url
    except Exception:
        return url


class Pages:
    def __init__(self, cfg, iptv, sessions=None):
        self.cfg = cfg
        self.iptv = iptv
        self.sessions = sessions

    # ---------- helpers ----------

    def u(self, host, path):
        return f"https://{host}{path}"

    def _doc(self, host, body):
        script = self.u(host, "/static/js/atvutils.js")
        return xmlutil.doc(body, head_scripts=(script,))

    def _player(self, host, result, indefinite=False):
        kind = result["kind"]
        if kind == "file":
            name = result["location"].rsplit("/", 1)[-1]
            media = self.u(host, f"/ytfile/{name}")
            asset = "file"
        elif kind == "url":
            media = result["location"]
            asset = "file"
        elif kind == "grow":
            # locally generated, still-growing HLS: play while downloading
            media = self.u(host, f"/hls/yt/{result['location']}/index.m3u8")
            asset = "hls"
            indefinite = result.get("indefinite", True)
        elif kind == "chain":
            # stitched grow-HLS playlist (autoplay-next / loop)
            media = result["location"]
            asset = "hls"
            indefinite = result.get("indefinite", True)
        elif kind == "livechain":
            # ffmpeg concat session (file/url parts, autoplay-next / loop)
            media = self.u(host, f"/hls/live/{result['location']}/index.m3u8")
            asset = "hls"
            indefinite = True
        else:  # hls
            media = result["location"]
            asset = "hls"
        return xmlutil.video_player(
            asset, media,
            title=result.get("title") or "Playback",
            description=result.get("description") or "",
            image=result.get("thumb"),
            indefinite=indefinite,
        )

    # ---------- home ----------

    def home(self, host):
        u = lambda p: self.u(host, p)
        yt = xmlutil.section(xmlutil.divider("YouTube"), [
            xmlutil.menu_item("Search YouTube", u("/xml/ytsearch.xml")),
            xmlutil.menu_item("Subscriptions", u("/xml/ytfeed.xml?which=subs")),
            xmlutil.menu_item("History", u("/xml/ytfeed.xml?which=history")),
            xmlutil.menu_item("Liked videos", u("/xml/ytfeed.xml?which=liked")),
            xmlutil.menu_item("My playlists", u("/xml/ytfeed.xml?which=playlists")),
            xmlutil.menu_item("Playback settings (autoplay/loop)", u("/xml/playback.xml")),
            xmlutil.menu_item("Play from phone (cast)", u("/xml/cast.xml")),
            xmlutil.raw_item("Open video link", "atv.openVideoURL()"),
        ])
        tv = xmlutil.section(xmlutil.divider("Live TV"), [
            xmlutil.menu_item("Browse channels", u("/xml/tvgroups.xml")),
            xmlutil.menu_item("Thailand", u("/xml/tvchannels.xml?group=" +
                                            urllib.parse.quote("Thailand"))),
        ])
        site_items = [
            xmlutil.menu_item("Web Search", u("/xml/websearch.xml")),
            xmlutil.raw_item("Open website", "atv.openSiteURL()"),
        ]
        for bm in self.cfg.bookmarks:
            site_items.append(xmlutil.menu_item(
                _host_label(bm), u("/xml/read.xml?src=" + b64e(bm))))
        web = xmlutil.section(xmlutil.divider("Websites"), site_items)
        system = xmlutil.section(xmlutil.divider("System"), [
            xmlutil.menu_item("About & Help", u("/xml/about.xml")),
            xmlutil.raw_item("Reload interface", f"atvutils.loadURL('{u('/xml/home.xml')}')"),
        ])
        return self._doc(host, xmlutil.list_page(
            "ATVBridge", [yt, tv, web, system],
            header_image=u("/static/img/icon.png"),
        ))

    # ---------- YouTube ----------

    def yt_search_page(self, host):
        base = self.u(host, "/xml/ytresults.xml?searchTerm=")
        return self._doc(host, xmlutil.search_page("Search YouTube", base))

    def yt_results(self, host, term):
        u = lambda p: self.u(host, p)
        # videos and playlists in parallel - the ATV's XHR allows 120s, but
        # two sequential yt-dlp runs would make typing feel sluggish
        with ThreadPoolExecutor(max_workers=2) as ex:
            fv = ex.submit(youtube.search, self.cfg, term, 24)
            fp = ex.submit(youtube.search_playlists, self.cfg, term, 8)
            results, playlists = fv.result(), fp.result()
        sections = []
        if playlists:
            pitems = [
                xmlutil.menu_item(
                    p["title"][:80],
                    u("/xml/ytfeed.xml?which=pl&list="
                      + urllib.parse.quote(p["id"])),
                    label2="Playlist")
                for p in playlists
            ]
            sections.append(xmlutil.section(
                xmlutil.divider("Playlists"), pitems))
        if results:
            items = []
            for r in results:
                play = u(f"/xml/ytplay.xml?id={r['id']}")
                items.append(xmlutil.poster_item(
                    r["title"],
                    u(f"/xml/ytdetail.xml?id={r['id']}"),
                    image=r["thumb"],
                    label2=_dur(r.get("duration")) or r.get("channel") or "",
                    on_play=play,
                ))
            sections.append(xmlutil.section(
                xmlutil.divider(f'Results for "{term[:40]}"'), items))
        if not sections:
            sections = [xmlutil.section(
                xmlutil.divider("Results"),
                [xmlutil.menu_item("No results - check your connection",
                                   u("/xml/home.xml"))])]
        return self._doc(host, xmlutil.search_results(sections))

    # logged-in feeds (need the cookies.txt - see scripts/extract-youtube-cookies.py)
    _FEEDS = {
        "subs": ("Subscriptions", "https://www.youtube.com/feed/subscriptions"),
        "history": ("History", "https://www.youtube.com/feed/history"),
        "liked": ("Liked videos",
                  "https://www.youtube.com/playlist?list=LL"),
        "playlists": ("My playlists", "https://www.youtube.com/feed/playlists"),
    }

    def yt_feed(self, host, which, list_id=""):
        u = lambda p: self.u(host, p)
        if which == "pl":
            label = "Playlist"
            url = f"https://www.youtube.com/playlist?list={list_id}"
        else:
            label, url = self._FEEDS.get(which, self._FEEDS["subs"])
        results = youtube.feed(self.cfg, url, limit=30)
        if not results:
            section = xmlutil.section(
                xmlutil.divider(label),
                [xmlutil.menu_item(
                    "Nothing here - login cookies may be missing/stale",
                    u("/xml/home.xml"))])
            return self._doc(host, xmlutil.list_page(
                label, [section], header_image=u("/static/img/icon.png")))
        items = []
        for r in results:
            vid = r["id"] or ""
            if re.fullmatch(r"[\w-]{11}", vid):
                play = u(f"/xml/ytplay.xml?id={vid}")
                items.append(xmlutil.poster_item(
                    r["title"],
                    u(f"/xml/ytdetail.xml?id={vid}"),
                    image=r["thumb"],
                    label2=_dur(r.get("duration")) or r.get("channel") or "",
                    on_play=play,
                ))
            elif vid.startswith("PL") or vid.startswith("UU") or vid.startswith("OL"):
                # a playlist/channel-ish entry - drill into it
                items.append(xmlutil.menu_item(
                    r["title"],
                    u(f"/xml/ytfeed.xml?which=pl&list={vid}")))
        if not items:
            items = [xmlutil.menu_item("No playable entries", u("/xml/home.xml"))]
        section = xmlutil.section(xmlutil.divider(label), items)
        return self._doc(host, xmlutil.list_page(
            label, [section], header_image=u("/static/img/icon.png")))

    def yt_detail(self, host, vid):
        u = lambda p: self.u(host, p)
        # fetch related FIRST: it also remembers the current video's title/
        # channel from the watch page, so direct opens don't show placeholders
        rel = youtube.related(self.cfg, vid)
        meta = youtube.get_meta(vid) or {}
        if not meta.get("title"):
            # watch page was rate-limited or opened cold - oEmbed still works
            meta = youtube.oembed_meta(vid) or meta
        # start the grow session NOW in the background: by the time the user
        # presses Play, ffmpeg + the first segment are usually ready and
        # playback starts without the long initial spinner
        threading.Thread(target=youtube.prewarm, args=(self.cfg, vid),
                         daemon=True).start()
        bottom = ""
        extra = []
        if rel:
            extra.append(("autoplay", "Play + Next",
                          u(f"/xml/ytplay.xml?id={vid}&autoplay=1")))
            items = "".join(
                xmlutil.shelf_video(
                    r["title"],
                    u(f"/xml/ytdetail.xml?id={r['id']}"),
                    image=r["thumb"],
                    subtitle=r.get("channel") or None,
                    on_play=u(f"/xml/ytplay.xml?id={r['id']}"),
                )
                for r in rel
            )
            bottom = xmlutil.bottom_shelf("relatedShelf", items)
        extra.append(("loop", "Loop", u(f"/xml/ytplay.xml?id={vid}&loop=1")))
        return self._doc(host, xmlutil.item_detail(
            f"yt-{vid}",
            title=meta.get("title") or "YouTube video",
            summary=(meta.get("channel") or "") + (
                f"\nDuration: {_dur(meta['duration'])}" if meta.get("duration") else ""),
            image=meta.get("thumb") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            play_url=u(f"/xml/ytplay.xml?id={vid}"),
            footnote=f"youtube.com/watch?v={vid}",
            bottom=bottom,
            extra_buttons=extra,
        ))

    def yt_play(self, host, vid, autoplay=None, loop=None):
        # Resolve in a worker with a bounded wait. First play of a long
        # video can mean downloading 100+ MB before the player page can be
        # built; an unbounded handler starves the ATV's XHR until it gives
        # up with "HTTP 0". After 100s show a preparing dialog instead - the
        # download keeps running and the retry hits the cache instantly.
        state = playback_state(self.cfg)
        want_autoplay = state["autoplay"] if autoplay is None else autoplay == "1"
        want_loop = state["loop"] if loop is None else loop == "1"
        box = {}

        def work():
            try:
                box["ok"] = youtube.resolve(self.cfg, vid)
            except Exception as e:  # noqa: BLE001 - surfaced via the dialog
                box["err"] = e

        t = threading.Thread(target=work, daemon=True)
        t.start()
        # 100s (was 45) - long videos resolve through the instant grow-HLS path
        # (~5s); the old bound false-positived into the "Preparing video" dialog
        # when a first-time remux/grow start pushed past it
        t.join(100)
        if "ok" in box:
            if want_autoplay or want_loop:
                chained = self._chained_player(host, vid, box["ok"],
                                               want_autoplay, want_loop)
                if chained is not None:
                    return self._doc(host, self._player(host, chained))
            return self._doc(host, self._player(host, box["ok"]))
        if "err" in box:
            log.warning("ytplay %s failed: %s", vid, box["err"])
            return self._doc(host, xmlutil.dialog(
                "Playback failed", str(box["err"])[:400]))
        log.info("ytplay %s still preparing after %ss", vid, 100)
        return self._doc(host, xmlutil.dialog(
            "Preparing video",
            "This video is large and is downloading in the background - "
            "progress is saved between attempts. Press Play again in a few "
            "minutes; it will start as soon as the download finishes."))

    def _resolve_bounded(self, vid, wait=25):
        box = {}

        def work():
            try:
                box["ok"] = youtube.resolve(self.cfg, vid)
            except Exception as e:  # noqa: BLE001
                box["err"] = e

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(wait)
        return box.get("ok")

    def _chained_player(self, host, vid, cur, autoplay, loop):
        """Build an autoplay-next / loop player result, or None to fall back
        to plain play. The ATV3 player has no end-of-playback callback, so
        chaining happens at the stream level: grow-HLS parts are stitched
        into one media playlist; file/url parts go through an ffmpeg
        concat->HLS session."""
        try:
            parts = [cur]
            if autoplay:
                rel = youtube.related(self.cfg, vid, limit=5)
                if not rel:
                    return None
                nxt = self._resolve_bounded(rel[0]["id"], wait=25)
                if nxt is None:
                    log.info("ytplay %s: next video not ready in time, "
                             "playing single", vid)
                    return None
                parts.append(nxt)
            repeats = 3 if loop else 1
            suffix = ""
            if autoplay and len(parts) > 1:
                suffix += " + up next"
            if loop:
                suffix += " (loop)"
            base = {"title": (cur.get("title") or "Playback") + suffix,
                    "description": cur.get("description") or "",
                    "thumb": cur.get("thumb")}
            if all(p["kind"] == "grow" for p in parts):
                keys = [p["location"] for p in parts]
                grow = youtube.grow_sessions(self.cfg)
                _, complete = grow.chain_playlist(keys, host, repeats=repeats)
                url = self.u(host, "/hls/ytchain.m3u8?keys="
                             + ",".join(keys) + f"&repeat={repeats}")
                return {"kind": "chain", "location": url,
                        "indefinite": not complete, **base}
            if self.sessions is None:
                return None
            inputs = []
            for p in parts:
                if p["kind"] in ("file", "url"):
                    inputs.append(p["location"])
                else:
                    # mixed grow/hls/live parts cannot be ffmpeg-stitched
                    # reliably while still growing - plain play instead
                    return None
            if loop:
                inputs = inputs * 3
            key = self.sessions.chain_playlist(inputs)
            return {"kind": "livechain", "location": key, **base}
        except Exception as e:  # noqa: BLE001 - fallback to plain play
            log.info("chained play unavailable for %s: %s", vid, e)
            return None

    # ---------- playback settings + phone cast ----------

    def playback_page(self, host):
        u = lambda p: self.u(host, p)
        st = playback_state(self.cfg)

        def mark(v):
            return "ON" if v else "OFF"

        items = [
            xmlutil.menu_item(f"Autoplay next: {mark(st['autoplay'])}",
                            u("/xml/playtoggle.xml?which=autoplay")),
            xmlutil.menu_item(f"Loop: {mark(st['loop'])}",
                            u("/xml/playtoggle.xml?which=loop")),
            xmlutil.menu_item("Play from phone (cast)", u("/xml/cast.xml")),
            xmlutil.menu_item("Home", u("/xml/home.xml")),
        ]
        note = xmlutil.section(xmlutil.divider("Playback"), [xmlutil.menu_item(
            "Autoplay/loop take effect on the next Play",
            u("/xml/home.xml"))])
        return self._doc(host, xmlutil.list_page(
            "Playback settings",
            [xmlutil.section(xmlutil.divider("Toggles"), items), note],
            header_image=u("/static/img/icon.png")))

    def play_toggle(self, host, which):
        if which not in ("autoplay", "loop"):
            which = "autoplay"
        st = playback_state(self.cfg)
        st[which] = not st[which]
        save_playback_state(self.cfg, st)
        log.info("playback toggle %s -> %s", which, st[which])
        return self.playback_page(host)

    def cast_page(self, host):
        u = lambda p: self.u(host, p)
        url = cast_state(self.cfg)
        if not url:
            section = xmlutil.section(xmlutil.divider("Phone cast"), [
                xmlutil.menu_item(
                    "Nothing queued - on your phone open http://<this-PC-IP>/cast",
                    u("/xml/home.xml"))])
            return self._doc(host, xmlutil.list_page(
                "Play from phone", [section],
                header_image=u("/static/img/icon.png")))
        m = _YT_ID_RE.search(url)
        if m:
            play = u(f"/xml/ytplay.xml?id={m.group(1)}")
            label = "Play YouTube video from phone"
        else:
            play = u("/xml/tryplay.xml?src=" + b64e(url))
            label = "Play link from phone: " + _host_label(url)
        items = [
            xmlutil.menu_item(label[:90], play),
            xmlutil.menu_item("Clear queued link", u("/xml/castclear.xml")),
            xmlutil.menu_item("Home", u("/xml/home.xml")),
        ]
        return self._doc(host, xmlutil.list_page(
            "Play from phone",
            [xmlutil.section(xmlutil.divider("Queued"), items)],
            header_image=u("/static/img/icon.png")))

    def cast_clear(self, host):
        try:
            os.remove(cast_queue_path(self.cfg))
        except OSError:
            pass
        return self.cast_page(host)

    # ---------- live TV ----------

    def tv_groups(self, host):
        u = lambda p: self.u(host, p)
        self.iptv.refresh()
        groups = self.iptv.groups()
        if not groups:
            return self._doc(host, xmlutil.dialog(
                "No playlists", "Could not load IPTV playlists. Check the "
                "server log and settings.cfg [iptv] playlists."))
        items = [
            xmlutil.menu_item(f"{name} ({count})",
                              u("/xml/tvchannels.xml?group=" + urllib.parse.quote(name)))
            for name, count in groups
        ]
        return self._doc(host, xmlutil.list_page(
            "Live TV", [xmlutil.section(xmlutil.divider("Groups"), items)]))

    def tv_channels(self, host, group):
        u = lambda p: self.u(host, p)
        self.iptv.refresh()
        channels = self.iptv.channels_in(group)
        if not channels:
            return self._doc(host, xmlutil.dialog("Empty group", f"No channels in {group}"))
        items = []
        for ch in channels:
            play = u("/xml/tvplay.xml?src=" + b64e(ch["url"]) +
                     "&name=" + urllib.parse.quote(ch["name"]))
            image = u("/img?src=" + b64e(ch["logo"])) if ch["logo"] else None
            items.append(xmlutil.poster_item(
                ch["name"], play, image=image, on_play=play,
                label2=ch.get("group") or None))
        return self._doc(host, xmlutil.list_page(
            group, [xmlutil.section(xmlutil.divider(f"{len(items)} channels"), items)]))

    def tv_play(self, host, src, name):
        url = b64d(src)
        kind = self.iptv.classify(url)
        try:
            if kind == "hls":
                media = self.u(host, "/hls/proxy?src=" + b64e(url))
                body = xmlutil.video_player("hls", media, title=name,
                                            indefinite=True)
            elif kind == "file":
                media = self.u(host, "/media/proxy?src=" + b64e(url))
                body = xmlutil.video_player("file", media, title=name)
            else:
                key = self.sessions.key_for(url)
                self.sessions.playlist(key, url)  # warm up / surface errors now
                media = self.u(host, f"/hls/live/{key}/index.m3u8")
                body = xmlutil.video_player("hls", media, title=name,
                                            indefinite=True)
            return self._doc(host, body)
        except Exception as e:
            log.warning("tvplay failed for %s: %s", name, e)
            return self._doc(host, xmlutil.dialog(
                "Channel unavailable", f"{name}\n\n{str(e)[:300]}"))

    # ---------- websites (reader) ----------

    def sites_home(self, host):
        # kept for completeness; home() inlines the Websites section
        return self.home(host)

    def web_search_page(self, host):
        base = self.u(host, "/xml/webresults.xml?searchTerm=")
        return self._doc(host, xmlutil.search_page("Web Search", base))

    def web_results(self, host, term):
        u = lambda p: self.u(host, p)
        try:
            results = sites.web_search(term, self.cfg)
        except Exception as e:
            return self._doc(host, xmlutil.dialog("Search failed", str(e)[:300]))
        if not results:
            return self._doc(host, xmlutil.search_results([
                xmlutil.section(xmlutil.divider("Results"),
                                [xmlutil.menu_item("No results", u("/xml/home.xml"))])]))
        items = []
        for r in results:
            read = u("/xml/read.xml?src=" + b64e(r["url"]))
            items.append(xmlutil.menu_item(
                r["title"], read,
                on_play=u("/xml/tryplay.xml?src=" + b64e(r["url"])),
                label2=_host_label(r["url"])))
        return self._doc(host, xmlutil.search_results([
            xmlutil.section(xmlutil.divider(f'Results for "{term[:40]}"'), items)]))

    def read(self, host, src):
        u = lambda p: self.u(host, p)
        url = b64d(src)
        try:
            page = sites.read(url, self.cfg)
        except Exception as e:
            return self._doc(host, xmlutil.dialog("Cannot load page", str(e)[:300]))
        buttons = [
            {"title": f"Links ({len(page['links'])})",
             "url": u("/xml/links.xml?src=" + b64e(url))},
            {"title": "Web Search", "url": u("/xml/websearch.xml")},
            {"title": "Home", "url": u("/xml/home.xml")},
        ]
        body = xmlutil.scrolling_text(
            "reader", page["title"], page["text"][:self.cfg.reader_max_chars],
            buttons=buttons)
        return self._doc(host, body)

    def links(self, host, src):
        u = lambda p: self.u(host, p)
        url = b64d(src)
        try:
            page = sites.read(url, self.cfg)
        except Exception as e:
            return self._doc(host, xmlutil.dialog("Cannot load page", str(e)[:300]))
        items = []
        for link in page["links"]:
            items.append(xmlutil.menu_item(
                link["title"],
                u("/xml/read.xml?src=" + b64e(link["url"])),
                on_play=u("/xml/tryplay.xml?src=" + b64e(link["url"]))))
        return self._doc(host, xmlutil.list_page(
            f"Links - {page['title'][:50]}",
            [xmlutil.section(xmlutil.divider(f"{len(items)} links"), items)]))

    def tryplay(self, host, src):
        url = b64d(src)
        try:
            result = youtube.resolve_any_url(self.cfg, url)
            return self._doc(host, self._player(host, result))
        except Exception as e:
            log.info("tryplay not playable %s: %s", url[:80], e)
            return self._doc(host, xmlutil.dialog(
                "Not directly playable",
                "This link could not be extracted as video.\n\n"
                "Use Select to open it in the reader instead.\n\n"
                f"{str(e)[:200]}"))

    # ---------- system ----------

    def about(self, host):
        desc = (
            f"ATVBridge v{VERSION}\n\n"
            "A PlexConnect-style layer for the Apple TV 3.\n"
            "YouTube: search from the home screen.\n"
            "Live TV: IPTV playlists from settings.cfg.\n"
            "Websites: reader mode (the ATV3 cannot render HTML).\n\n"
            "Logs: ~/.local/share/atvbridge/atvbridge.log\n"
            "Setup guide: docs/SETUP.md in the repository."
        )
        return self._doc(host, xmlutil.dialog("About ATVBridge", desc))
