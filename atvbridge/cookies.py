"""Fresh YouTube cookies from Firefox, extracted at yt-dlp request time.

YouTube rotates login cookies every few minutes while Firefox is open, so a
stored jar goes stale almost immediately (account feeds start returning
401 "Unauthorized"). Instead of maintaining a file, every yt-dlp run gets a
freshly built throwaway jar:

  - video extraction (search / watch pages): auth-stripped ("guest") copy.
    yt-dlp treats LOGIN_INFO + a SAPISID-family cookie as "logged in" and
    then walks its authenticated player clients (tv_samsung/web_embedded/web)
    which return no formats on this setup; unauthenticated sessions use
    visionos, which does work. Bot-check/consent cookies are kept.
  - account feeds (subscriptions/history/liked/playlists): full jar.

yt-dlp also rewrites whatever --cookies file it is given after each run, so
all jars here are temp files that are deleted afterwards - the source of
truth is always Firefox itself.

The netscape file from scripts/extract-youtube-cookies.py is only a
fallback row source for machines without Firefox.
"""

from __future__ import annotations

import glob
import os
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager

# yt-dlp "is authenticated" detection keys on LOGIN_INFO plus any of these.
GUEST_STRIP = ("LOGIN_INFO", "SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")
KEEP_DOMAINS = ("youtube.com", "google.com")
SKIP_PREFIXES = ("ST-",)   # giant per-device auth blobs we don't need
MAX_VALUE = 4096


def find_firefox_cookie_dbs() -> list[str]:
    """cookies.sqlite of every Firefox profile on the box, freshest first.
    Scans the current user, /root and /home/* so it also works when the
    service runs as root but the browser belongs to a desktop user."""
    roots = [os.path.expanduser("~"), "/root"]
    try:
        roots += [os.path.join("/home", u) for u in os.listdir("/home")]
    except OSError:
        pass
    dbs: list[str] = []
    seen = set()
    for root in roots:
        for p in glob.glob(os.path.join(root, ".mozilla", "firefox", "*",
                                        "cookies.sqlite")):
            if p not in seen:
                seen.add(p)
                dbs.append(p)
    dbs.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return dbs


def load_rows(db_path: str) -> list[dict]:
    """Read moz_cookies (plaintext) from a copy of the database - Firefox
    keeps the original WAL-locked while running."""
    with tempfile.TemporaryDirectory(prefix="atvck.") as tmp:
        for suffix in ("", "-wal", "-shm"):
            src = db_path + suffix
            if os.path.exists(src):
                shutil.copyfile(src, os.path.join(tmp, "cookies.sqlite" + suffix))
        con = sqlite3.connect(os.path.join(tmp, "cookies.sqlite"))
        try:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute(
                "SELECT host, name, value, path, expiry, isSecure "
                "FROM moz_cookies")]
        finally:
            con.close()


def rows_from_netscape(path: str) -> list[dict]:
    """Parse a cookies.txt (Netscape format) into row dicts - fallback when
    Firefox isn't available (the file written by scripts/extract-youtube-
    cookies.py)."""
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("#") or not line.strip():
                    continue
                p = line.rstrip("\n").split("\t")
                if len(p) < 7:
                    continue
                rows.append({"host": p[0], "path": p[2],
                             "isSecure": p[3] == "TRUE", "expiry": p[4],
                             "name": p[5], "value": p[6]})
    except OSError:
        pass
    return rows


def keep(row: dict) -> bool:
    host = (row.get("host") or "").lstrip(".").lower()
    if not any(host == d or host.endswith("." + d) for d in KEEP_DOMAINS):
        return False
    name = row.get("name") or ""
    if any(name.startswith(p) for p in SKIP_PREFIXES):
        return False
    if len(row.get("value") or "") > MAX_VALUE:
        return False
    return True


def fresh_rows(fallback: str = "") -> list[dict]:
    """Freshest youtube/google cookies: Firefox first, netscape file second."""
    for db in find_firefox_cookie_dbs():
        try:
            rows = [r for r in load_rows(db) if keep(r)]
        except (sqlite3.Error, OSError):
            continue
        if rows:
            return rows
    if fallback:
        rows = [r for r in rows_from_netscape(fallback) if keep(r)]
        if rows:
            return rows
    return []


def _write_netscape(rows: list[dict], out: str) -> None:
    with open(out, "w", encoding="utf-8") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for r in rows:
            host = r.get("host") or ""
            include = "TRUE" if host.startswith(".") else "FALSE"
            secure = "TRUE" if r.get("isSecure") else "FALSE"
            try:
                expiry = str(int(float(r.get("expiry") or 0)))
            except (TypeError, ValueError):
                expiry = "0"
            f.write("\t".join([host, include, r.get("path") or "/", secure,
                               expiry, r.get("name") or "",
                               r.get("value") or ""]) + "\n")


def _build_temp_jar(guest: bool, fallback: str) -> str | None:
    rows = fresh_rows(fallback)
    if not rows:
        return None
    if guest:
        rows = [r for r in rows if r.get("name") not in GUEST_STRIP]
    fd, path = tempfile.mkstemp(prefix="atvck.", suffix=".txt")
    os.close(fd)
    try:
        _write_netscape(rows, path)
        os.chmod(path, 0o600)
        return path
    except OSError:
        _silent_unlink(path)
        return None


def _silent_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


@contextmanager
def yt_cookies(guest: bool = True, fallback: str = ""):
    """Yield ['--cookies', <temp jar>] (or [] if no cookies could be built).
    The temp jar only exists for the duration of the with-block - yt-dlp
    mutates whatever file it is given, so never hand it a keeper."""
    path = None
    try:
        path = _build_temp_jar(guest, fallback)
        yield ["--cookies", path] if path else []
    finally:
        if path:
            _silent_unlink(path)


def cookie_header(host_suffix: str = "youtube.com") -> str:
    """'name=value; ...' for plain requests.get() calls (related videos
    scrape the watch page). Only cookies matching the target domain."""
    parts = []
    for r in fresh_rows():
        host = (r.get("host") or "").lstrip(".").lower()
        if host == host_suffix or host.endswith("." + host_suffix):
            parts.append(f"{r.get('name')}={r.get('value')}")
    return "; ".join(parts)
