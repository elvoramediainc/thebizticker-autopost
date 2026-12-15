#!/usr/bin/env python3
"""Free editorial image fetcher for The Biz Ticker (Wikimedia Commons, Openverse, Wikipedia)."""
from __future__ import annotations

import base64
import io
import json
import urllib.parse
import urllib.request

from PIL import Image

UA = "thebizticker-poster/3.0 (https://github.com/elvoramediainc/thebizticker-autopost)"
_CACHE: dict[str, str] = {}


def _fetch_bytes(url: str, timeout: int = 15) -> tuple[bytes, str] | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*,*/*;q=0.8"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            buf = r.read()
        return buf, ct
    except Exception:
        return None


def _to_jpeg_data_uri(buf: bytes, max_w: int = 960) -> str | None:
    try:
        with Image.open(io.BytesIO(buf)) as im:
            w, h = im.size
            if w < 320 or h < 200:
                return None
            if w > max_w:
                nh = int(round(h * (max_w / w)))
                im = im.resize((max_w, nh), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=86, optimize=True)
            return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception:
        return None


def _search_wikimedia(query: str) -> list[str]:
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({
            "action": "query",
            "generator": "search",
            "gsrsearch": f"{query} filetype:bitmap",
            "gsrnamespace": 6,
            "gsrlimit": 5,
            "prop": "imageinfo",
            "iiprop": "url|mime|size",
            "iiurlwidth": 960,
            "format": "json",
        })
        req = urllib.request.Request(f"https://commons.wikimedia.org/w/api.php?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        pages = (data.get("query") or {}).get("pages") or {}
        for p in pages.values():
            info = (p.get("imageinfo") or [{}])[0]
            mime = info.get("mime", "")
            if mime not in ("image/jpeg", "image/png", "image/webp"):
                continue
            if (info.get("width") or 0) < 400:
                continue
            u = info.get("thumburl") or info.get("url")
            if u:
                urls.append(u)
    except Exception:
        pass
    return urls


def _search_wikipedia_summary(query: str) -> list[str]:
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({"action": "query", "list": "search", "srsearch": query, "srlimit": 3, "format": "json"})
        req = urllib.request.Request(f"https://en.wikipedia.org/w/api.php?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            hits = (json.loads(r.read()).get("query") or {}).get("search") or []
        for h in hits[:2]:
            slug = urllib.parse.quote(h["title"].replace(" ", "_"))
            req2 = urllib.request.Request(f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}", headers={"User-Agent": UA})
            with urllib.request.urlopen(req2, timeout=12) as r2:
                s = json.loads(r2.read())
            u = (s.get("originalimage") or {}).get("source") or (s.get("thumbnail") or {}).get("source")
            if u and not u.lower().endswith(".svg"):
                urls.append(u)
    except Exception:
        pass
    return urls


def _search_openverse(query: str) -> list[str]:
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({"q": query, "page_size": 5})
        req = urllib.request.Request(f"https://api.openverse.org/v1/images/?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            results = json.loads(r.read()).get("results") or []
        for item in results:
            if (item.get("width") or 0) >= 400 and item.get("url"):
                urls.append(item["url"])
    except Exception:
        pass
    return urls


def fetch_image_data_uri(query: str) -> str | None:
    """Search free internet image sources for `query` and return a JPEG data URI."""
    q = (query or "").strip()
    if not q:
        return None
    if q in _CACHE:
        return _CACHE[q]

    candidates = _search_wikipedia_summary(q) + _search_openverse(q) + _search_wikimedia(q)
    for url in candidates[:8]:
        res = _fetch_bytes(url)
        if not res:
            continue
        buf, _ = res
        uri = _to_jpeg_data_uri(buf)
        if uri:
            _CACHE[q] = uri
            return uri
    return None
