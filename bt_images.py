#!/usr/bin/env python3
"""Royalty-free photo & video fetcher for The Biz Ticker.

Priority:
  1. Pexels Videos / Photos (if PEXELS_API_KEY is set)
  2. Pixabay Videos / Photos (if PIXABAY_API_KEY is set)
  3. Openverse / Wikimedia Commons / Wikipedia (filtered against old charts/diagrams)
"""
from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image

UA = "thebizticker-poster/3.0 (https://github.com/elvoramediainc/thebizticker-autopost)"
_CACHE: dict[str, str] = {}
_BAD_WORDS = (
    "1987", "1929", "black_monday", "crash", "s&p_500", "s&p 500",
    "coat_of_arms", "flag_of", "diagram", "svg", "icon", "logo",
    "screenshot", "chart_around", "federal_reserve_announcement",
)


def _coverr_key() -> str:
    return (os.environ.get("COVERR_API_KEY") or "").strip()


def _unsplash_key() -> str:
    return (os.environ.get("UNSPLASH_ACCESS_KEY") or "").strip()


def _pexels_key() -> str:
    return (os.environ.get("PEXELS_API_KEY") or "").strip()


def _pixabay_key() -> str:
    return (os.environ.get("PIXABAY_API_KEY") or "").strip()


def _is_bad_candidate(text: str) -> bool:
    low = (text or "").lower()
    return any(w in low for w in _BAD_WORDS)


def _fetch_bytes(url: str, timeout: int = 18, headers: dict | None = None) -> tuple[bytes, str] | None:
    try:
        hdrs = {"User-Agent": UA, "Accept": "image/*,video/*,*/*;q=0.8"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            buf = r.read()
        return buf, ct
    except Exception:
        return None


def _to_jpeg_data_uri(buf: bytes, max_w: int = 1080) -> str | None:
    try:
        with Image.open(io.BytesIO(buf)) as im:
            w, h = im.size
            if w < 360 or h < 240:
                return None
            if w > max_w:
                nh = int(round(h * (max_w / w)))
                im = im.resize((max_w, nh), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=86, optimize=True)
            return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception:
        return None


def _extract_video_frame_uri(video_url: str, headers: dict | None = None) -> str | None:
    """Download a small stock video clip and extract a crisp representative JPEG frame via ffmpeg."""
    res = _fetch_bytes(video_url, timeout=25, headers=headers)
    if not res:
        return None
    buf, _ = res
    if len(buf) < 20_000 or len(buf) > 18_000_000:
        return None
    with tempfile.TemporaryDirectory(prefix="bt-vid-") as td:
        mp4 = Path(td) / "clip.mp4"
        jpg = Path(td) / "frame.jpg"
        mp4.write_bytes(buf)
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", "1.2", "-i", str(mp4),
                    "-frames:v", "1", "-vf", "scale='min(1080,iw)':-2", "-q:v", "3", str(jpg),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
            )
        except Exception:
            return None
        if not jpg.exists():
            return None
        return _to_jpeg_data_uri(jpg.read_bytes())


def _search_coverr_videos(query: str) -> list[str]:
    key = _coverr_key()
    if not key:
        return []
    urls: list[str] = []
    for extra in ("filter=is_vertical:true&", ""):
        try:
            params = urllib.parse.urlencode({"query": query, "urls": "true", "api_key": key})
            req = urllib.request.Request(
                f"https://api.coverr.co/videos?{extra}{params}",
                headers={"Authorization": f"Bearer {key}", "User-Agent": UA},
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            for h in data.get("hits") or []:
                u_obj = h.get("urls") or {}
                u = u_obj.get("mp4_preview") or u_obj.get("mp4")
                if u:
                    urls.append(u)
            if urls:
                break
        except Exception:
            continue
    return urls


def _search_unsplash_photos(query: str) -> list[str]:
    key = _unsplash_key()
    if not key:
        return []
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({"query": query, "per_page": 6, "orientation": "portrait"})
        req = urllib.request.Request(
            f"https://api.unsplash.com/search/photos?{params}",
            headers={"Authorization": f"Client-ID {key}", "User-Agent": UA},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for item in data.get("results") or []:
            u = (item.get("urls") or {}).get("regular")
            if u:
                urls.append(u)
    except Exception:
        pass
    return urls


def _search_pexels_videos(query: str) -> list[str]:
    key = _pexels_key()
    if not key:
        return []
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({"query": query, "per_page": 6, "orientation": "portrait"})
        req = urllib.request.Request(
            f"https://api.pexels.com/videos/search?{params}",
            headers={"Authorization": key, "User-Agent": UA},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for v in data.get("videos") or []:
            files = sorted(
                [f for f in (v.get("video_files") or []) if f.get("file_type") == "video/mp4" and f.get("link")],
                key=lambda x: abs((x.get("height") or 0) - 960),
            )
            if files:
                urls.append(files[0]["link"])
    except Exception:
        pass
    return urls


def _search_pexels_photos(query: str) -> list[str]:
    key = _pexels_key()
    if not key:
        return []
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({"query": query, "per_page": 6, "orientation": "portrait"})
        req = urllib.request.Request(
            f"https://api.pexels.com/v1/search?{params}",
            headers={"Authorization": key, "User-Agent": UA},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for p in data.get("photos") or []:
            src = p.get("src") or {}
            u = src.get("large2x") or src.get("large") or src.get("medium")
            if u:
                urls.append(u)
    except Exception:
        pass
    return urls


def _search_pixabay_videos(query: str) -> list[str]:
    key = _pixabay_key()
    if not key:
        return []
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({"key": key, "q": query, "per_page": 6, "safesearch": "true"})
        req = urllib.request.Request(f"https://pixabay.com/api/videos/?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for h in data.get("hits") or []:
            if _is_bad_candidate(h.get("tags", "")):
                continue
            vids = h.get("videos") or {}
            chosen = (vids.get("medium") or vids.get("small") or vids.get("large") or {}).get("url")
            if chosen:
                urls.append(chosen)
    except Exception:
        pass
    return urls


def _search_pixabay_photos(query: str) -> list[str]:
    key = _pixabay_key()
    if not key:
        return []
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({
            "key": key, "q": query, "image_type": "photo", "per_page": 6, "safesearch": "true",
        })
        req = urllib.request.Request(f"https://pixabay.com/api/?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        for h in data.get("hits") or []:
            if _is_bad_candidate(h.get("tags", "")):
                continue
            u = h.get("largeImageURL") or h.get("webformatURL")
            if u:
                urls.append(u)
    except Exception:
        pass
    return urls


def _search_openverse(query: str) -> list[str]:
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({"q": query, "page_size": 8, "license_type": "commercial"})
        req = urllib.request.Request(f"https://api.openverse.org/v1/images/?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            results = json.loads(r.read()).get("results") or []
        for item in results:
            title = item.get("title") or ""
            url = item.get("url") or ""
            if _is_bad_candidate(title) or _is_bad_candidate(url):
                continue
            if (item.get("width") or 0) >= 480 and url:
                urls.append(url)
    except Exception:
        pass
    return urls


def _search_wikimedia(query: str) -> list[str]:
    urls: list[str] = []
    try:
        params = urllib.parse.urlencode({
            "action": "query",
            "generator": "search",
            "gsrsearch": f"{query} filetype:bitmap",
            "gsrnamespace": 6,
            "gsrlimit": 6,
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
            if _is_bad_candidate(p.get("title", "")):
                continue
            info = (p.get("imageinfo") or [{}])[0]
            mime = info.get("mime", "")
            if mime not in ("image/jpeg", "image/png", "image/webp"):
                continue
            if (info.get("width") or 0) < 480:
                continue
            u = info.get("thumburl") or info.get("url")
            if u and not _is_bad_candidate(u):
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
            if _is_bad_candidate(h.get("title", "")):
                continue
            slug = urllib.parse.quote(h["title"].replace(" ", "_"))
            req2 = urllib.request.Request(f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}", headers={"User-Agent": UA})
            with urllib.request.urlopen(req2, timeout=12) as r2:
                s = json.loads(r2.read())
            u = (s.get("originalimage") or {}).get("source") or (s.get("thumbnail") or {}).get("source")
            if u and not u.lower().endswith(".svg") and not _is_bad_candidate(u):
                urls.append(u)
    except Exception:
        pass
    return urls


def fetch_media_data_uri(query: str | list | None, prefer_video: bool = True) -> str | None:
    """Fetch a crisp royalty-free frame from Coverr/Pexels/Pixabay videos first, then photos, then editorial fallbacks."""
    if isinstance(query, list):
        q = next((str(x).strip() for x in query if str(x).strip()), "")
    elif isinstance(query, str):
        q = query.strip()
    else:
        q = ""
    if not q:
        return None
    cache_key = f"{'v' if prefer_video else 'p'}:{q.lower()}"
    if cache_key in _CACHE:
        return _CACHE[cache_key]

    # 1. Try Coverr / Pexels / Pixabay videos first when enabled
    if prefer_video:
        v_candidates = _search_coverr_videos(q) + _search_pexels_videos(q) + _search_pixabay_videos(q)
        for vurl in v_candidates[:5]:
            uri = _extract_video_frame_uri(vurl)
            if uri:
                _CACHE[cache_key] = uri
                return uri

    # 2. Fall back to Unsplash / Pexels / Pixabay photos, then Openverse / Wikimedia / Wikipedia (filtered)
    candidates = (
        _search_unsplash_photos(q)
        + _search_pexels_photos(q)
        + _search_pixabay_photos(q)
        + _search_openverse(q)
        + _search_wikipedia_summary(q)
        + _search_wikimedia(q)
    )
    for url in candidates[:10]:
        if _is_bad_candidate(url):
            continue
        res = _fetch_bytes(url)
        if not res:
            continue
        buf, _ = res
        uri = _to_jpeg_data_uri(buf)
        if uri:
            _CACHE[cache_key] = uri
            return uri
    return None


def _to_logo_data_uri(buf: bytes, max_w: int = 840) -> str | None:
    """Composite a transparent/dark logo cleanly onto a crisp white card backdrop."""
    try:
        with Image.open(io.BytesIO(buf)) as im:
            im = im.convert("RGBA")
            w, h = im.size
            if w < 120 or h < 60:
                return None
            if w > max_w:
                nh = int(round(h * (max_w / w)))
                im = im.resize((max_w, nh), Image.Resampling.LANCZOS)
                w, h = im.size
            pad_x, pad_y = int(w * 0.16), int(h * 0.22)
            canvas = Image.new("RGB", (w + 2 * pad_x, h + 2 * pad_y), (248, 250, 252))
            canvas.paste(im, (pad_x, pad_y), im)
            out = io.BytesIO()
            canvas.save(out, "JPEG", quality=90, optimize=True)
            return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    except Exception:
        return None


def fetch_logo_data_uri(company_name: str | list | None) -> str | None:
    """Fetch a company logo from Wikimedia Commons / Wikipedia (allows 'logo' filenames)."""
    name = next((str(x).strip() for x in company_name if str(x).strip()), "") if isinstance(company_name, list) else (company_name.strip() if isinstance(company_name, str) else "")
    if not name:
        return None
    cache_key = f"logo:{name.lower()}"
    if cache_key in _CACHE:
        return _CACHE[cache_key]
    candidates: list[str] = []
    # Wikimedia Commons bitmap logo search
    try:
        params = urllib.parse.urlencode({
            "action": "query",
            "generator": "search",
            "gsrsearch": f"{name} logo filetype:bitmap",
            "gsrnamespace": 6,
            "gsrlimit": 6,
            "prop": "imageinfo",
            "iiprop": "url|mime|size",
            "iiurlwidth": 840,
            "format": "json",
        })
        req = urllib.request.Request(f"https://commons.wikimedia.org/w/api.php?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            pages = (json.loads(r.read().decode("utf-8", "replace")).get("query") or {}).get("pages") or {}
        for p in pages.values():
            info = (p.get("imageinfo") or [{}])[0]
            if info.get("mime") in ("image/png", "image/jpeg", "image/webp") and (info.get("width") or 0) >= 160:
                u = info.get("thumburl") or info.get("url")
                if u:
                    candidates.append(u)
    except Exception:
        pass
    # Fallback: Wikipedia page summary thumbnail
    candidates.extend(_search_wikipedia_summary(name))
    for url in candidates[:8]:
        if url.lower().endswith(".svg"):
            continue
        res = _fetch_bytes(url)
        if not res:
            continue
        uri = _to_logo_data_uri(res[0])
        if uri:
            _CACHE[cache_key] = uri
            return uri
    return None


def fetch_person_data_uri(person_name: str | list | None) -> str | None:
    """Fetch a founder/CEO/executive headshot from Wikipedia REST summary or Wikimedia Commons."""
    name = next((str(x).strip() for x in person_name if str(x).strip()), "") if isinstance(person_name, list) else (person_name.strip() if isinstance(person_name, str) else "")
    if not name:
        return None
    cache_key = f"person:{name.lower()}"
    if cache_key in _CACHE:
        return _CACHE[cache_key]
    candidates = _search_wikipedia_summary(name) + _search_wikimedia(f"{name} portrait") + _search_unsplash_photos(f"{name} executive")
    for url in candidates[:8]:
        if url.lower().endswith(".svg") or _is_bad_candidate(url):
            continue
        res = _fetch_bytes(url)
        if not res:
            continue
        uri = _to_jpeg_data_uri(res[0])
        if uri:
            _CACHE[cache_key] = uri
            return uri
    return None


def fetch_image_data_uri(query: str) -> str | None:
    """Backwards-compatible wrapper that prefers royalty-free Pexels/Pixabay video frames & photos."""
    return fetch_media_data_uri(query, prefer_video=True)
