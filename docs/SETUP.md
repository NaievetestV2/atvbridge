# ATVBridge — Apple TV setup guide

The Apple TV never gets software installed on it. You only change two things
on the device: **which DNS server it uses** and **one trusted certificate
profile**. Everything else runs on the PC.

## 0. Prerequisites

- ATVBridge installed and running on the PC:
  ```bash
  ./scripts/install-service.sh        # start-on-boot systemd service
  journalctl -u atvbridge -f          # watch it start
  ```
  You should see:
  ```
  dns: listening on <PC_IP>:53 (upstream 1.1.1.1)
  web: http/80 and https/443 listening
  ```
- The PC's IP on your LAN (e.g. `192.168.1.50`):
  ```bash
  ip route get 1.1.1.1 | awk '{print $7}'
  ```
  Give the PC a **static/DHCP-reserved IP** if you can — if it changes, the
  Apple TV will be pointing at the wrong machine until you restart the service.

## 1. Point the Apple TV's DNS at the PC

1. On the ATV: **Settings → Network →** select your connection
   - *Wi-Fi*: select your network → **Configure DNS → Manual**
   - *Ethernet*: **Configure DNS → Manual**
2. Enter the PC's IP as the DNS server.
3. Back out (menu) so the settings are saved; the network may re-negotiate.

> Recommended: do this **only on the Apple TV**, not router-wide. Only devices
> you point at the PC are affected by the hijack.

## 2. Install the certificate profile

The hijacked app talks HTTPS to the PC, which presents a self-signed
certificate covering all hijacked domains. The ATV must trust it once:

1. On the ATV: **Settings → General → Send Data to Apple**
2. Press the **▶ Play/Pause button** (not the touch/select button) — this
   opens the hidden profile installer.
3. Choose **Add Profile** and enter:
   ```
   http://<PC_IP>/cert
   ```
4. Confirm the install. The certificate now appears under installed profiles.

(If your firmware doesn't offer the URL prompt, the PlexConnect alternative
works too: put `cert.pem` on a USB stick / Ethernet-share per
[PlexConnect's certificate guide](https://github.com/iBaa/PlexConnect/wiki/Install-Guide-Certificate-via-Ethernet).)

## 3. Open a hijacked app

ATVBridge answers **any** of these app domains with one certificate, so just
open whichever of these apps exists on your home screen:

Trailers · Vevo · Vimeo · WSJ Video · Qello · KorTV · Crunchyroll ·
Red Bull TV · Bloomberg · Sky News · PBS · CNBC · Yahoo Screen · Weather ·
ABC News · Flickr · Netflix (broken anyway on this firmware)

> Apple has removed/repurposed some of these apps over the years (Trailers was
> removed on some firmwares). If the app you try says "unavailable" *before*
> our menus appear, try another one from the list — DNS+cert are already set
> up for all of them.

The app boots into the **ATVBridge home screen**: YouTube · Live TV ·
Websites · System.

## 4. Verify things are working

On the PC:

```bash
# DNS answers with the PC's IP
dig @<PC_IP> trailers.apple.com +short

# HTTPS serves the interface
curl -sk https://<PC_IP>/xml/home.xml | head -c 200

# ATV-side JS logs (console.log is relayed here)
tail -f ~/.local/share/atvbridge/client.log
```

## Troubleshooting

**Nothing happens / app says "cannot connect"**
- `journalctl -u atvbridge -n 50` — is the service running? Did ports bind?
- Port 53 conflict: local stub resolvers (systemd-resolved, Cloudflare WARP)
  can hold `127.x.x.x:53`. ATVBridge automatically falls back to binding the
  PC's LAN IP in that case — check the log line `dns: listening on …` shows
  your LAN IP. If it failed entirely, free port 53:
  `sudo systemctl disable --now systemd-resolved` (then point
  `/etc/resolv.conf` at `1.1.1.1`).
- Verify from another machine: `dig @<PC_IP> trailers.apple.com +short` should
  return `<PC_IP>`.

**"Untrusted certificate" / TLS error**
- The profile from step 2 isn't installed (or the cert was regenerated after
  the domain list/IP changed — re-download `http://<PC_IP>/cert`).
- Check the cert covers the domain the app uses:
  `openssl x509 -in ~/.local/share/atvbridge/cert.pem -noout -text | grep -A1 "Subject Alternative"`

**Menus load but YouTube search does nothing**
- `yt-dlp` must be on PATH for the service user: `sudo -u naievetest which yt-dlp`
- First play of a video remuxes it (seconds to a couple of minutes for large
  files) — the spinner stays up until it's ready; it is then cached.

**A channel doesn't play**
- Free IPTV streams die and some are geo-restricted. Try another channel to
  confirm; add working playlists of your own in `settings.cfg [iptv]`.
- Logs: `journalctl -u atvbridge -f` (stream errors are logged with the
  channel name).

**The ATV still reaches the real internet for hijacked domains**
- Some apps hardcode IPs or use other CDNs. Confirm DNS:
  on the ATV there's no browser, so test from a PC with the ATV's DNS:
  `dig @<PC_IP> appletv.vevo.com +short` → must be `<PC_IP>`.

**Apple TV IP changed / service stops working after a router reboot**
- Give the PC and ATV fixed IPs (DHCP reservation), then
  `sudo systemctl restart atvbridge`.

**Changing hijack domains**
- Edit `settings.cfg [hijack] domains`, then `sudo systemctl restart atvbridge`
  (the certificate is regenerated automatically to match).
