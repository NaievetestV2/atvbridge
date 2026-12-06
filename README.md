# ATVBridge

A **PlexConnect-style translation layer** for the **Apple TV 3rd generation**
(AppleTV3,2 — the non-jailbroken one, firmware 8.9.x). It runs on a PC on your
LAN and turns any of the ATV's interceptable built-in apps into a media hub:

- 📺 **YouTube** — search, details, and native playback (H.264/HLS via the
  Apple TV's own player), plus "open video link" for any URL `yt-dlp` supports.
  The detail page offers **Play + Next** (autoplay: the next related video is
  stitched onto the same stream, since the ATV3 player has no end-of-playback
  callback) and **Loop**, both also toggleable globally in
  *Playback settings*. From a phone browser on the LAN, open
  `http://<PC-IP>/cast` to queue a link for **Play from phone**
- 📡 **Live TV** — IPTV playlists (default: iptv-org Thailand + a tested Thai
  mirror playlist / News / Sports), with **Channel 3 (TV3 Thailand,
  "3 HD" / HD33)** pinned to the top of the Thailand group. Dead upstream
  channels are hidden (curated list + `scripts/probe-channels.py` health
  cache) instead of showing broken tiles
- 🌐 **Websites** — server-side reader mode (text + navigable links), web
  search, and bookmarks — because the ATV3 XML/JS framework has **no HTML or
  webview support at all**
- ▶️ **Try-play** — from any reader link, press *Play* to attempt native
  extraction of embedded video via `yt-dlp`

## How it works

```
                    ┌────────────────────────── PC (this repo) ─────────────────────────┐
 Apple TV 3         │  dns_server.py : UDP 53  ─ hijacks app domains → PC IP          │
 ┌───────────┐      │  web_server.py : HTTPS 443 / HTTP 80                             │
 │ Trailers/ │ DNS  │     ├─ /application.js   (client JS, entry point)                │
 │ Vevo/...  ├─────►│     ├─ /xml/*             (native ATV XML menus)                  │
 │ app boots │      │     ├─ /hls/* /media/*   (stream proxies + ffmpeg live remux)    │
 │ our JS    │ HTTPS│     ├─ /ytfile/*          (cached remuxed YouTube files)         │
 │ instead of│─────►│     └─ /cert              (profile for ATV trust)                 │
 │ real backend     │  youtube.py (yt-dlp+ffmpeg) · iptv.py (m3u/HLS) · sites.py       │
 └───────────┘      └──────────────────────────────────────────────────────────────────┘
```

1. The ATV's DNS is pointed at the PC. The DNS server answers the hijacked
   app domains (Trailers, Vevo, Vimeo, WSJ, …) with the PC's IP and forwards
   everything else upstream (1.1.1.1).
2. The app on the ATV requests its `application.js` over HTTPS from that
   domain; our server presents a self-signed certificate (installed once as a
   profile on the ATV) and serves our client JS for **any** path — the entry
   path differs per app/firmware, so catch-all is the reliable approach.
3. Our JS loads native ATV XML screens from `/xml/*`, and video plays through
   the ATV's built-in `videoPlayer` (progressive MP4 or HLS) — no jailbreak,
   no side-loading, no third-party app.

## Requirements

- A PC on the same LAN as the Apple TV (Linux tested; systemd unit provided)
- Python 3.10+, `yt-dlp`, `ffmpeg`
- Python packages: `requests`, `beautifulsoup4`, `lxml`, `cryptography`
  (see `requirements.txt`)

## Quick start (Linux)

```bash
# 1. install as a boot service (needs sudo for ports 53/80/443)
./scripts/install-service.sh

# 2. on the Apple TV:
#    Settings → Network → your network → Manual DNS → <PC's IP>
#    Settings → General → Send Data to Apple → press ▶ Play → Add Profile
#    → enter  http://<PC's IP>/cert
#    Full walkthrough + troubleshooting: docs/SETUP.md

# 3. open any hijacked app on the ATV home screen (Trailers, Vevo, Vimeo,
#    WSJ, Qello, KorTV, Crunchyroll, Red Bull TV, Bloomberg, …) → ATVBridge
```

Development run (high ports, no root):

```bash
python3 run.py --dns-port 5353 --http-port 8080 --https-port 9443 --host 127.0.0.1
```

## Configuration — `settings.cfg`

| Section    | What it controls                                              |
|------------|---------------------------------------------------------------|
| `[server]` | PC IP (auto), ports, upstream DNS, Apple-update blocking      |
| `[hijack]` | which app domains get hijacked (multi-app, one cert covers all) |
| `[youtube]`| format selection, disk-cache size                             |
| `[iptv]`   | M3U playlist URLs (add your own here), User-Agent, limits     |
| `[web]`    | reader bookmarks, timeouts, link caps                         |

## Repository layout

```
run.py                  entry point (argparse, signals, logging)
settings.cfg            configuration
atvbridge/
  config.py             config + LAN IP detection
  certs.py              multi-SAN self-signed certificate
  dns_server.py         DNS hijack/forward/block
  xmlutil.py            ATV XML builders (validated against Apple's atv_6.0.xsd)
  youtube.py            yt-dlp search/resolve + ffmpeg remux cache
  iptv.py               M3U parsing, HLS/media proxies, ffmpeg live sessions
  sites.py              website reader + web search (Bing, DDG fallback)
  pages.py              all XML screens
  web_server.py         HTTP/HTTPS routing, proxies, client-log relay
static/js/              atvutils.js (library) + entry.js (app entry)
atvbridge.service       systemd unit template
scripts/install-service.sh
docs/SETUP.md           Apple TV setup + troubleshooting
AGENTS.md               development context for AI agents
```

## Notes & disclaimers

- The ATV3 can only decode **H.264/AAC** — YouTube resolution is capped at
  720p for fast first-play; other codecs are transcoded with ffmpeg.
- Free IPTV streams come and go and some are geo-restricted; availability is
  not guaranteed. Add your own M3U in `settings.cfg` for anything you subscribe to.
- This project is for accessing content you have the right to access on your
  own devices.
- The service binds DNS on the PC's LAN IP; only devices pointed at it are
  affected (recommended: set DNS on the Apple TV only, not router-wide).

## License

MIT — see [LICENSE](LICENSE).
