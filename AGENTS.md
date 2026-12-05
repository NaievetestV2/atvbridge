# AGENTS.md — ATVBridge

## What this project is

**ATVBridge** — a PlexConnect-style "translation layer" that runs on this PC and lets a
**non-jailbroken Apple TV 3rd generation (AppleTV3,2, firmware 8.9.x)** watch YouTube,
live TV (IPTV), and browse websites. Published at **github.com/NaievetestV2/atvbridge (public)**.

It works by:
1. A local **DNS server** (UDP 53) that answers hijacked app domains with this PC's IP
   (everything else is forwarded upstream to 1.1.1.1).
2. A local **HTTPS/HTTP server** (443/80) presenting a **self-signed cert with SANs for all
   hijacked domains** (installed once as a profile on the ATV).
3. When the user opens any hijacked app on the ATV home screen, the app boots into *our*
   JavaScript + XML menus instead of the real backend.

## Decisions already made with the user (do not re-ask)

- **Multi-app hijack**: cert + DNS cover a list of candidate domains (Trailers, Vevo, Vimeo,
  WSJ, Qello, KorTV, Crunchyroll, Red Bull TV, Bloomberg, Sky News, PBS, CNBC, Yahoo Screen,
  Weather, ABC News, Flickr, Netflix API). User opens whichever app exists on their home screen.
- **IPTV**: free public sources (iptv-org playlists) **plus Thai sources**. User's mother wants
  **Channel 3 = TV3 Thailand ("3 HD"/HD33, DTT channel 33)**. **Thairath TV is channel 32** —
  do not confuse them. Verify CH3 is present in `countries/th.m3u` and that the stream works.
- **GitHub**: public repo named `atvbridge`, created with `gh` (logged in as NaievetestV2,
  token has repo scope). Create with: `gh repo create atvbridge --public --source=. --push`.
- User is comfortable with all forms of technicality/jailbreak talk; no hand-holding needed.
- Language: Python (3.12, stdlib-heavy). External binaries: `yt-dlp`, `ffmpeg` (both installed).

## Environment facts (this PC)

- OS: Linux (Ubuntu-ish), user `naievetest`, in `sudo` group but **sudo needs a password**
  (no passwordless sudo; `sudo -n true` fails). Service install script must be run by the user.
- Available: `python3` 3.12, `gh` (authed), `git`, `ffmpeg` 6.1, `yt-dlp` 2026.11.23,
  `cryptography` 41, `aiohttp`, `requests`, `bs4` 4.14, `lxml`, `openssl`.
- systemd is running; use a **system** unit with `AmbientCapabilities=CAP_NET_BIND_SERVICE`
  so ports 53/80/443 work without root (see `atvbridge.service` + `scripts/install-service.sh`).
- Working dir `/home/naievetest/Documents/projs/atv` = project root = git repo root.

## Apple TV 3 platform knowledge (hard-won, don't rediscover)

- **No HTML/webview API** in the ATV3 XML/JS framework (verified against atv_6.0.xsd).
  "Websites" are therefore rendered **server-side reader-style** as native ATV XML
  (`scrollingText` for article text, `listWithPreview` menus for links). There is no way to
  display arbitrary HTML — do not try to invent one.
- **Video playback** is native XML: `<videoPlayer>` containing either
  `<httpFileVideoAsset><mediaURL>` (progressive MP4) or
  `<httpLiveStreamingVideoAsset indefiniteDuration="true|false"><mediaURL>` (HLS m3u8).
  Both play perfectly (H.264/AAC progressive + HLS are native). VP9/AV1 do NOT play — always
  prefer `avc1`/mp4 formats or transcode with ffmpeg.
- **Client entry**: app fetches its `application.js` from the hijacked domain; our server
  answers **any unmatched path** with our JS (entry paths differ per app, e.g. Trailers uses
  `/appletv/us/js/application.js`, Vevo `/appletv/js/application.js`). JS must set
  `atv.config = { doesJavaScriptLoadRoot: true }` and `atv.onAppEntry` loads `/xml/home.xml`.
  Serve a `bag.plist` for any `*.plist` request too (harmless, some apps request it).
- **Navigation helpers**: `atvutils.loadURL(url)` pattern = `new atv.ProxyDocument` (spinner),
  XHR GET → `responseXML` → `proxy.loadXML(xml, cb)`; `atv.loadXML` for immediate swap;
  error dialogs via parsed XML `<dialog>`. Reference implementations cloned at
  `/tmp/opencode/ref-sampleatv` (wahlmanj/sample-aTV) and `/tmp/opencode/ref-plexconnect`.
- **Input**: native `<search>` element with `<baseURL>...?searchTerm=</baseURL>` gives the
  on-screen keyboard + results page (`<searchResults>`). `atv.TextEntry` exists (type values
  uncertain — try `'url'`, fall back to `'emailAddress'`).
- **`body` element is a single-choice** — one root element per page. `scrollingText`
  supports up to 3 `actionButton`s (`onSelect` required) — used for reader links navigation.
- **Cert install on ATV**: Settings → General → *Send Data to Apple* → press **Play** (not
  Select) → "Add Profile" → enter URL `http://<PC_IP>/cert`. ATV then trusts our self-signed
  cert. Also DNS: ATV Settings → Network → manual DNS = PC IP (recommend ATV-only DNS, not
  router-wide, so only the ATV is affected).
- **PlexConnect-era interceptable app list** (host → icon): see
  `https://github.com/iBaa/PlexConnect/wiki/Intercepting-another-App`. Trailers app was
  removed by Apple at some point on some firmwares; multi-hijack covers this.
- ATV3 is an old WebKit (Safari ~7/8 era) but we never render web content client-side anyway.

## Architecture / file map

```
run.py                     entry point (argparse: --config, port overrides for testing)
settings.cfg               INI config (host ip auto, hijack domains, iptv sources, bookmarks)
atvbridge/
  config.py                config loading + LAN IP auto-detect
  certs.py                 self-signed multi-SAN cert generation (cryptography)
  dns_server.py            UDP DNS: hijack A→PC IP, AAAA→empty NOERROR, else forward;
                           optional Apple-update blocking (mesu.apple.com etc → 127.0.0.1)
  xmlutil.py               ATV XML helpers (esc, doc, menus, dialogs, itemDetail…)
  youtube.py               yt-dlp wrapper: search (flat), resolve (JSON format pick:
                           avc1/mp4 → direct URL or ffmpeg remux to cache; live → HLS),
                           LRU disk cache with size cap; resolve_any_url() for try-play
  iptv.py                  m3u parse/cache, stream classify, HLS proxy (UA/referer,
                           URI rewrite incl. EXT-X-KEY/MAP), media proxy with Range,
                           ffmpeg live-HLS sessions for .ts/.mpd/no-ext streams
  sites.py                 reader: bs4/lxml fetch → article text + links; DDG-lite search
  pages.py                 all XML pages (home, yt search/detail/play, tv groups/channels/
                           play, sites, reader, tryplay, about) — URLs built per-request
                          from the Host header so any hijacked domain works
  web_server.py            ThreadingHTTPServer ×2 (80 plain, 443 TLS), routing, /log,
                           /img proxy, /cert, static, catch-all → application.js
static/js/application.js   ATV client JS (atvutils, console→/log, onAppEntry→home)
atvbridge.service          systemd system unit (CAP_NET_BIND_SERVICE)
scripts/install-service.sh sudo installer for the unit
docs/SETUP.md              ATV-side setup (DNS + profile install), troubleshooting
README.md, LICENSE (MIT), requirements.txt
```

## Test commands (dev, high ports — no root needed)

```bash
python3 run.py --dns-port 5353 --http-port 8080 --https-port 8443 --host 127.0.0.1
dig @127.0.0.1 -p 5353 trailers.apple.com +short          # expect 127.0.0.1
curl -sk -H 'Host: trailers.apple.com' https://127.0.0.1:8443/xml/home.xml
curl -sk -H 'Host: trailers.apple.com' https://127.0.0.1:8443/appletv/us/js/application.js
curl -sk https://127.0.0.1:8443/cert -o /tmp/cert.der && openssl x509 -inform der -in /tmp/cert.der -noout -text
```

## Gotchas / lessons

- AAAA queries for hijacked domains must get **empty NOERROR**, not a forwarded real answer,
  or the ATV may prefer IPv6 and bypass us.
- yt-dlp googlevideo URLs expire (~6 h) → never cache resolved URLs, cache the **remuxed file**.
- Remux = `-c copy -movflags +faststart`; transcode fallback only when codec isn't avc1
  (`libx264 -preset veryfast`). Long videos: remux is seconds, transcode can be minutes.
- IPTV streams often require a specific User-Agent or block unknown clients → **always proxy**
  HLS through our server with configured UA (default a SmartTV-ish UA) rather than handing the
  raw URL to the ATV.
- Some IPTV URLs are raw MPEG-TS or DASH → ffmpeg session remuxes to HLS on demand
  (`/hls/live/<key>/index.m3u8`), idle-killed after 3 min, max ~6 concurrent.
- XML must escape `&`, `<`, `>` in titles/URLs; inline `onSelect` JS strings need careful
  quoting (build with single quotes in JS, XML-escape the attribute).
- YouTube search results meta cached in-memory (video id → title/thumb) because re-running
  `yt-dlp -j` for details is slow.
- Don't hijack router-wide DNS without telling the user; docs recommend ATV-only DNS.
- The service runs as user `naievetest`; cache/certs under `~/.local/share/atvbridge`.
