#!/usr/bin/env python3
"""Probe ATV-visible IPTV channels through the running server and record
dead ones in <data_dir>/iptv_health.json (read by atvbridge.iptv on load,
dead channels are hidden from the ATV lists).

Usage (server must be running):
    python3 scripts/probe-channels.py [--groups Thailand,News] [--workers 6]

Probing goes through the server's own /hls/proxy (the real ATV path), one
pass per channel the ATV can actually see (channels_in ordering + cap).
Channels that now work are removed from the dead set again.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from atvbridge.config import Config          # noqa: E402
from atvbridge.iptv import IPTV, b64e         # noqa: E402


def probe_one(base, item):
    group, ch = item
    url = ch["url"]
    kind = IPTV.classify(url)
    if kind == "live":
        return group, ch, "ffmpeg-path"
    ep = "/hls/proxy" if kind == "hls" else "/media/proxy"
    r = subprocess.run(
        ["curl", "-sk", "-m", "20", "-H", "Host: trailers.apple.com",
         f"{base}{ep}?src={b64e(url)}"],
        capture_output=True, text=True)
    body = r.stdout or ""
    if kind == "hls":
        ok = "EXTM3U" in body[:200]
    else:
        ok = r.returncode == 0 and len(body) > 1000
    return group, ch, ("OK" if ok else "FAIL")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="settings.cfg")
    ap.add_argument("--base", default="https://127.0.0.1:443")
    ap.add_argument("--groups", default="", help="comma list; default: all")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    cfg = Config(args.config)
    iptv = IPTV(cfg)
    iptv.refresh()
    groups = [g for g, _ in iptv.groups()
              if not args.groups or g in args.groups.split(",")]
    items = [(g, ch) for g in groups for ch in iptv.channels_in(g)]
    print(f"probing {len(items)} visible channels in {groups} ...", flush=True)

    health_path = os.path.join(cfg.data_dir, "iptv_health.json")
    dead = {}
    try:
        with open(health_path) as f:
            dead = (json.load(f).get("dead") or {})
    except (OSError, ValueError):
        pass

    now = time.time()
    ok = ff = fail = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for i, (group, ch, status) in enumerate(ex.map(
                lambda it: probe_one(args.base, it), items)):
            tid = (ch.get("tvg_id") or "").strip().lower()
            if status == "OK":
                ok += 1
                if tid in dead:
                    del dead[tid]
            elif status == "ffmpeg-path":
                ff += 1
                if tid in dead:
                    del dead[tid]
            else:
                fail += 1
                if tid:
                    dead[tid] = {"ts": now, "name": ch["name"],
                                 "group": group, "url": ch["url"]}
                print(f" FAIL [{group}] {ch['name']} tvg={tid}", flush=True)
            if (i + 1) % 60 == 0:
                print(f"...{i + 1}", flush=True)
    print(f"OK={ok} ffmpeg-path={ff} FAIL={fail} dead-total={len(dead)}")
    with open(health_path, "w") as f:
        json.dump({"dead": dead}, f, indent=1, sort_keys=True)
    print(f"wrote {health_path} (restart atvbridge to apply)")


if __name__ == "__main__":
    main()
