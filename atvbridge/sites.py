"""Server-side reader for websites (the ATV3 has no HTML/webview support).

Fetches a page, extracts readable text + links with bs4, and pages.py renders
them as native ATV XML (scrollingText + link menus). Also DuckDuckGo-lite
search for the "Web Search" entry.
"""

import logging
import re
import urllib.parse

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("atvbridge.sites")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# browser-like header set - missing Sec-Fetch/Accept headers get flagged as
# "automated" by sites like Wikipedia (429 robot policy)
HEADERS = {
    "User-Agent": UA,
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Cache-Control": "max-age=0",
}

JUNK_TAGS = ["script", "style", "noscript", "nav", "header", "footer", "aside",
             "form", "iframe", "svg", "button", "select", "textarea"]
BLOCK_TAGS = ["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "pre", "td", "dd"]
SKIP_HREF = re.compile(r"^(javascript:|mailto:|tel:|#|data:)", re.I)


class SiteError(Exception):
    pass


def fetch(url, timeout=15, max_bytes=6_000_000):
    if not url.startswith(("http://", "https://")):
        raise SiteError("only http/https URLs are supported")
    r = requests.get(
        url,
        headers=HEADERS,
        timeout=timeout,
        allow_redirects=True,
    )
    r.raise_for_status()
    ctype = r.headers.get("Content-Type", "")
    body = r.content[:max_bytes]
    if "html" not in ctype and "xml" not in ctype and not body.lstrip()[:1] == b"<":
        raise SiteError(f"unsupported content type: {ctype or 'unknown'}")
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding or "utf-8"
    return r.url, body.decode(r.encoding, "replace")


def _clean(soup):
    for tag in soup(JUNK_TAGS):
        tag.decompose()


def extract(url, html, cfg):
    """-> {title, text, links:[{title,url}]}"""
    soup = BeautifulSoup(html, "lxml")
    _clean(soup)

    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    main = (
        soup.find("article")
        or soup.find("main")
        or soup.find(id=re.compile(r"(content|main|article)", re.I))
        or soup.find(class_=re.compile(r"(content|main|article|post)", re.I))
        or soup.body
        or soup
    )
    if not title:
        h1 = main.find("h1")
        title = h1.get_text(" ", strip=True) if h1 else url

    blocks, seen = [], set()
    for el in main.find_all(BLOCK_TAGS):
        text = re.sub(r"[ \t\r\f\v]+", " ", el.get_text(" ", strip=True))
        text = text.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        blocks.append(("# " if el.name.startswith("h") else "") + text)
        if sum(len(b) for b in blocks) > cfg.reader_max_chars:
            break
    text = "\n\n".join(blocks)
    if not text.strip():
        text = "(no readable text found on this page)"

    links, seen_urls = [], set()
    for a in main.find_all("a", href=True):
        href = urllib.parse.urljoin(url, a["href"].strip())
        if not href.startswith(("http://", "https://")) or SKIP_HREF.match(href):
            continue
        if href in seen_urls:
            continue
        seen_urls.add(href)
        label = re.sub(r"\s+", " ", a.get_text(" ", strip=True)) or href
        links.append({"title": label[:120], "url": href})
        if len(links) >= cfg.reader_max_links:
            break
    if len(links) < 5:  # main content had few links; look at the whole page
        for a in soup.find_all("a", href=True):
            href = urllib.parse.urljoin(url, a["href"].strip())
            if not href.startswith(("http://", "https://")) or SKIP_HREF.match(href):
                continue
            if href in seen_urls:
                continue
            seen_urls.add(href)
            label = re.sub(r"\s+", " ", a.get_text(" ", strip=True)) or href
            links.append({"title": label[:120], "url": href})
            if len(links) >= cfg.reader_max_links:
                break

    return {"title": title[:200], "text": text, "links": links, "final_url": url}


def read(url, cfg):
    final_url, html = fetch(url, timeout=cfg.reader_timeout)
    return extract(final_url, html, cfg)


def _bing_unwrap(href):
    """Bing wraps results in /ck/a?u=a1<base64url> redirect links."""
    p = urllib.parse.urlparse(href)
    if "bing.com" in p.netloc and p.path.startswith("/ck/"):
        u = urllib.parse.parse_qs(p.query).get("u", [""])[0]
        if u.startswith("a1"):
            import base64
            b = u[2:] + "=" * (-len(u[2:]) % 4)
            try:
                return base64.urlsafe_b64decode(b).decode("utf-8", "replace")
            except Exception:
                return None
    return href


def _bing_search(term, cfg):
    q = urllib.parse.urlencode({"q": term})
    final, html = fetch(f"https://www.bing.com/search?{q}",
                        timeout=cfg.reader_timeout, max_bytes=1_500_000)
    soup = BeautifulSoup(html, "lxml")
    results, seen = [], set()
    for div in soup.select("li.b_algo, .b_algo"):
        a = div.find("a", href=True)
        h2 = div.find(["h2", "h3"])
        if not a:
            continue
        href = _bing_unwrap(a["href"].strip())
        if not href or not href.startswith(("http://", "https://")):
            continue
        if urllib.parse.urlparse(href).netloc.endswith("bing.com"):
            continue
        if href in seen:
            continue
        seen.add(href)
        label = (h2.get_text(" ", strip=True) if h2 else "") or a.get_text(" ", strip=True)
        results.append({"title": label[:120], "url": href})
        if len(results) >= 30:
            break
    return results


def _ddg_search(term, cfg):
    q = urllib.parse.urlencode({"q": term})
    final, html = fetch(f"https://lite.duckduckgo.com/lite/?{q}",
                        timeout=cfg.reader_timeout, max_bytes=2_000_000)
    soup = BeautifulSoup(html, "lxml")
    _clean(soup)
    results, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        parsed = urllib.parse.urlparse(href)
        if parsed.path.startswith("/l/"):
            qs = urllib.parse.parse_qs(parsed.query)
            if "uddg" in qs:
                href = qs["uddg"][0]
        if not href.startswith(("http://", "https://")) or href in seen:
            continue
        label = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if not label or label.lower() in ("next", "more results", "settings"):
            continue
        seen.add(href)
        results.append({"title": label[:120], "url": href})
        if len(results) >= 30:
            break
    return results


def web_search(term, cfg):
    """Web search -> [{title, url}]. Bing primary, DuckDuckGo lite fallback."""
    term = (term or "").strip()
    if not term:
        return []
    for backend in (_bing_search, _ddg_search):
        try:
            results = backend(term, cfg)
            if results:
                return results
        except Exception as e:
            log.warning("web_search %s failed: %s", backend.__name__, e)
    return []
