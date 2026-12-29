#!/usr/bin/env python3
"""The Biz Ticker poster: cloud & local auto-poster using GitHub raw media hosting.

Replaces Cloudinary with GitHub (converts rendered PNGs to JPEG, commits to media/,
pushes to origin, and passes raw.githubusercontent.com URLs to Meta Graph API v24.0).

Commands (all print JSON; tokens are never printed):
  check                                   read-only setup and token health check
  history [--limit N]                     recent publish log
  news --query Q [--limit N] [--hide-posted]
  render SPEC.json [--no-upload] [--formats both|feed|story]
  logo --company NAME [--domain x.com]    find an official company logo URL
  post SPEC.json                          render + upload to GitHub + publish feed & story
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
ASSETS_DIR = Path(os.environ.get("BT_ASSETS_DIR", REPO_ROOT / "assets"))
HISTORY_PATH = Path(os.environ.get("IG_NEWS_HISTORY", REPO_ROOT / "data" / "history.json"))
OUTPUT_DIR = Path(os.environ.get("BT_OUTPUT_DIR", REPO_ROOT / "output"))
MEDIA_DIR = Path(os.environ.get("BT_MEDIA_DIR", REPO_ROOT / "media"))
SECRETS_PATH = Path(os.environ.get("IG_NEWS_SECRETS", Path.home() / ".config" / "opencode" / "instagram-news.secrets.env"))

DEFAULT_GITHUB_REPO = "elvoramediainc/thebizticker-autopost"
DEFAULT_GITHUB_BRANCH = "main"
HISTORY_MAX = 1000
UA = "thebizticker-poster/3.0"

# ------------------------------------------------------------------ env / secrets

ENV: dict[str, str] = {}


def load_secrets() -> None:
    ENV.update({k: v for k, v in os.environ.items()})
    try:
        for raw in SECRETS_PATH.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^(?:export\s+)?([A-Z_][A-Z0-9_]*)\s*=\s*(.*)$", line)
            if not m:
                continue
            v = m.group(2).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            if v and m.group(1) not in ENV:
                ENV[m.group(1)] = v
    except FileNotFoundError:
        pass


def need(name: str) -> str:
    v = ENV.get(name)
    if not v:
        raise RuntimeError(f"Missing required setting: {name}")
    return v


def token() -> str:
    t = ENV.get("IG_ACCESS_TOKEN") or ENV.get("META_PAGE_TOKEN")
    if not t:
        raise RuntimeError("Missing access token: set META_PAGE_TOKEN or IG_ACCESS_TOKEN")
    return t


def ig_user() -> str:
    return ENV.get("IG_USER_ID") or ENV.get("IG_BUSINESS_ID") or need("IG_USER_ID")


def page_id() -> str:
    return ENV.get("FB_PAGE_ID") or ENV.get("META_PAGE_ID") or ""


def github_repo() -> str:
    return ENV.get("GITHUB_REPOSITORY") or DEFAULT_GITHUB_REPO


def github_branch() -> str:
    return ENV.get("GITHUB_BRANCH") or DEFAULT_GITHUB_BRANCH


def redact(s: str) -> str:
    out = str(s)
    for key in ("IG_ACCESS_TOKEN", "META_PAGE_TOKEN", "GEMINI_API_KEY", "GITHUB_TOKEN"):
        t = ENV.get(key)
        if t and len(t) > 8:
            out = out.replace(t, "<secret>")
    out = re.sub(r"access_token=[^&\s\"']+", "access_token=<token>", out)
    out = re.sub(r"EAA[A-Za-z0-9]{20,}", "<token>", out)
    return re.sub(r"AIza[A-Za-z0-9_-]{20,}", "<key>", out)


# ------------------------------------------------------------------ Graph API


class GraphError(Exception):
    def __init__(self, msg: str, status: int = 0, code: int | None = None, transient: bool = False):
        super().__init__(msg)
        self.status, self.code, self.transient = status, code, transient


TRANSIENT_CODES = {1, 2, 4, 17, 32, 341, 613, 9007}


def api_version() -> str:
    return ENV.get("GRAPH_API_VERSION") or "v24.0"


def graph_once(path: str, method: str = "POST", query: dict | None = None) -> dict:
    q = {k: str(v) for k, v in (query or {}).items() if v not in (None, "")}
    url = f"https://graph.facebook.com/{api_version()}/{path.lstrip('/')}"
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(q)
    else:
        data = urllib.parse.urlencode(q).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": UA, "Connection": "close"})
    status, text = 0, ""
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            status, text = r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode("utf-8", "replace")
    try:
        body = json.loads(text)
    except Exception:
        body = {"raw": text}
    if status >= 400 or (isinstance(body, dict) and body.get("error")):
        err = body.get("error", {}) if isinstance(body, dict) else {}
        msg = err.get("error_user_msg") or err.get("message") or text or f"HTTP {status}"
        code = err.get("code")
        transient = status >= 500 or err.get("is_transient") is True or (code in TRANSIENT_CODES)
        sub = f"/{err.get('error_subcode')}" if err.get("error_subcode") else ""
        raise GraphError(redact(f"Graph API error ({status}{', code ' + str(code) if code else ''}{sub}): {msg}"), status, code, transient)
    return body


def graph(path: str, method: str = "POST", query: dict | None = None, retry: bool = False) -> dict:
    """retry=True only for GETs, IG container creation and media_publish (cannot double-post).
    Facebook Page posts must use retry=False."""
    delays = [2, 6, 15] if retry else []
    attempt = 0
    while True:
        try:
            return graph_once(path, method, query)
        except GraphError as e:
            if not e.transient or attempt >= len(delays):
                raise
        except Exception as e:
            if attempt >= len(delays):
                raise RuntimeError(redact(f"Network error calling Graph API: {e}"))
        time.sleep(delays[attempt])
        attempt += 1


def wait_for_container(cid: str, tok: str, max_wait: int = 180) -> dict:
    start, delay = time.time(), 2.0
    while time.time() - start < max_wait:
        st = graph(cid, "GET", {"fields": "status_code,status", "access_token": tok}, retry=True)
        code = st.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return st
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Media container {code}: {st.get('status') or st}")
        time.sleep(delay)
        delay = min(delay * 1.5, 10)
    raise RuntimeError(f"Timed out after {max_wait}s waiting for media container {cid}")


def create_container(q: dict, tok: str) -> dict:
    return graph(f"{ig_user()}/media", "POST", {**q, "access_token": tok}, retry=True)


def publish_container(cid: str, tok: str) -> dict:
    wait_for_container(cid, tok)
    pub = graph(f"{ig_user()}/media_publish", "POST", {"creation_id": cid, "access_token": tok}, retry=True)
    try:
        pub["permalink"] = graph(pub["id"], "GET", {"fields": "permalink", "access_token": tok}).get("permalink")
    except Exception:
        pass
    return pub


def page_token_for(pid: str, tok: str) -> str:
    """If tok is a User token, exchange it in memory for the Page token; else return tok."""
    try:
        res = graph(pid, "GET", {"fields": "access_token", "access_token": tok}, retry=True)
        if res.get("access_token"):
            return res["access_token"]
    except Exception:
        pass
    return tok


def cross_post_facebook(image_url: str, caption: str | None, tok: str):
    pid = page_id()
    if not pid:
        return {"skipped": "META_PAGE_ID not set"}
    try:
        ptok = page_token_for(pid, tok)
        return graph(f"{pid}/photos", "POST", {"url": image_url, "caption": caption, "access_token": ptok})
    except Exception as e:
        return {"error": redact(str(e))}


# ------------------------------------------------------------------ history / dedupe


def normalize_title(t: str) -> str:
    t = re.sub(r"\s+[-–—|]\s+[^-–—|]{2,60}$", "", t)
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def h16(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()[:16]


def story_keys(title: str | None, link: str | None) -> list:
    keys = []
    if title and normalize_title(title):
        keys.append("t:" + h16(normalize_title(title)))
    if link:
        keys.append("l:" + h16(link.strip()))
    return keys


def read_history() -> list:
    try:
        d = json.loads(HISTORY_PATH.read_text())
        return d if isinstance(d, list) else []
    except Exception:
        return []


def append_history(entry: dict) -> None:
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    lst = read_history()
    lst.append({k: v for k, v in entry.items() if v is not None})
    lst = lst[-HISTORY_MAX:]
    tmp = HISTORY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(lst, indent=2, ensure_ascii=False))
    tmp.replace(HISTORY_PATH)


def find_published(kind: str, keys: list):
    if not keys:
        return None
    for e in reversed(read_history()):
        if e.get("status") == "published" and (kind == "any" or e.get("kind") == kind) and any(k in keys for k in e.get("keys", [])):
            return e
    return None


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def guarded_publish(tool: str, kind: str, spec: dict, run):
    keys = story_keys(spec.get("story_title"), spec.get("story_link"))
    base = {"kind": kind, "tool": tool, "keys": keys, "title": spec.get("story_title"), "link": spec.get("story_link")}
    if not spec.get("force"):
        prev = find_published(kind, keys)
        if prev:
            append_history({"at": now_iso(), "status": "skipped_duplicate", **base})
            raise RuntimeError(f"Duplicate: this story was already published as a {kind} on {prev.get('at')} {prev.get('permalink', '')}. Pick a different story.")
    try:
        out = run()
    except Exception as e:
        msg = redact(str(e))
        append_history({"at": now_iso(), "status": "failed", "error": msg, **base})
        raise RuntimeError(f"{tool} failed: {msg}")
    append_history({"at": now_iso(), "status": "published", "ig_media_id": out.get("id"), "permalink": out.get("permalink"), "facebook": out.get("facebook"), "via": "bt-poster-github", **base})
    return out


def publish_photo(image_url: str, caption: str, spec: dict) -> dict:
    def run():
        tok = token()
        c = create_container({"image_url": image_url, "caption": caption}, tok)
        pub = publish_container(c["id"], tok)
        if spec.get("share_to_facebook", True):
            pub["facebook"] = cross_post_facebook(image_url, caption, tok)
        return pub

    return guarded_publish("publish_photo", "feed", spec, run)


def publish_story(image_url: str, spec: dict) -> dict:
    def run():
        tok = token()
        c = create_container({"media_type": "STORIES", "image_url": image_url}, tok)
        return publish_container(c["id"], tok)

    return guarded_publish("publish_story", "story", spec, run)


# ------------------------------------------------------------------ news (Google News RSS)


def decode_xml(s: str) -> str:
    s = re.sub(r"<!\[CDATA\[([\s\S]*?)\]\]>", r"\1", s)
    for a, b in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'"), ("&amp;", "&")):
        s = s.replace(a, b)
    return s.strip()


def pick_tag(block: str, tag: str) -> str:
    m = re.search(rf"<{tag}[^>]*>([\s\S]*?)</{tag}>", block, re.I)
    return decode_xml(m.group(1)) if m else ""


def _fetch_rss_xml(url: str) -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
    }
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise last_err  # type: ignore[misc]


def fetch_news(query: str, limit: int = 10, hide_posted: bool = False) -> dict:
    primary = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-IN&gl=IN&ceid=IN:en"
    candidates = [
        ("google-search", primary),
        ("et-markets", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
        ("livemint-markets", "https://www.livemint.com/rss/markets"),
        ("moneycontrol-business", "https://www.moneycontrol.com/rss/business.xml"),
        ("google-business-in", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en"),
    ]
    posted = {k for e in read_history() if e.get("status") == "published" for k in e.get("keys", [])}
    items = []
    seen = set()
    used_feed = primary
    last_err = None
    for name, feed in candidates:
        try:
            xml = _fetch_rss_xml(feed)
        except Exception as e:
            last_err = e
            print(f"[fetch_news] {name} failed ({e}); trying fallback RSS...", file=sys.stderr, flush=True)
            continue
        parsed = []
        for chunk in re.split(r"<item[\s>]", xml, flags=re.I)[1:]:
            block = re.split(r"</item>", chunk, flags=re.I)[0]
            title, link = pick_tag(block, "title"), pick_tag(block, "link")
            nt = normalize_title(title)
            if not nt or nt in seen:
                continue
            seen.add(nt)
            src = pick_tag(block, "source") or name
            it = {"title": title, "link": link, "published": pick_tag(block, "pubDate"), "source": src}
            it["already_posted"] = any(k in posted for k in story_keys(title, link))
            parsed.append(it)
        if parsed:
            used_feed = feed
            items.extend(parsed)
            if len([i for i in items if not i["already_posted"]]) >= limit or name == "google-search":
                break
    if not items and last_err is not None:
        raise last_err
    if hide_posted:
        items = [i for i in items if not i["already_posted"]]
    items = items[: max(1, min(50, limit))]
    return {"feed": used_feed, "count": len(items), "items": items}


# ------------------------------------------------------------------ template (locked "Market Pulse" + big number + Tiko)

SECTOR_COLORS = {
    "banking": "#1D4ED8", "finance": "#1D4ED8", "insurance": "#0E7490",
    "it": "#7C3AED", "tech": "#7C3AED", "telecom": "#DB2777",
    "pharma": "#0F766E", "healthcare": "#0F766E",
    "auto": "#EA580C", "energy": "#CA8A04", "oil": "#CA8A04", "power": "#CA8A04",
    "metals": "#64748B", "fmcg": "#16A34A", "consumer": "#16A34A", "realty": "#B45309",
    "infra": "#B45309", "ipo": "#9333EA", "crypto": "#F59E0B", "economy": "#2563EB",
    "global": "#2563EB",
}
MOOD_COLORS = {"bullish": "#16A34A", "bearish": "#DC2626", "neutral": "#2563EB"}


def hex_to_rgb(h: str) -> list:
    h = h.replace("#", "").strip()
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        n = int(h[:6], 16)
    except ValueError:
        return [37, 99, 235]
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255]


def js_round(v: float) -> int:
    return int(math.floor(v + 0.5))


def to_hex(rgb) -> str:
    return "#" + "".join(f"{js_round(max(0, min(255, v))):02x}" for v in rgb)


def mix(a: str, b: str, t: float) -> str:
    ra, rb = hex_to_rgb(a), hex_to_rgb(b)
    return to_hex([v + (rb[i] - v) * t for i, v in enumerate(ra)])


def luminance(h: str) -> float:
    c = []
    for v in hex_to_rgb(h):
        v /= 255
        c.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def contrast(a: str, b: str) -> float:
    x, y = sorted([luminance(a), luminance(b)], reverse=True)
    return (x + 0.05) / (y + 0.05)


def make_palette(post: dict) -> dict:
    bc = str(post.get("brand_color") or "").strip()
    brand = None
    if re.fullmatch(r"#?[0-9a-fA-F]{6}", bc):
        brand = bc if bc.startswith("#") else "#" + bc
    brand = brand or SECTOR_COLORS.get(str(post.get("sector") or "").lower()) or MOOD_COLORS.get(str(post.get("mood") or "neutral").lower()) or MOOD_COLORS["neutral"]
    if luminance(brand) < 0.03:
        brand = mix(brand, "#FFFFFF", 0.35)
    ground = mix(brand, "#05070C", 0.84)
    light = mix(brand, "#FFFFFF", 0.55)
    for _ in range(6):
        if contrast(light, ground) >= 7:
            break
        light = mix(light, "#FFFFFF", 0.3)
    muted = mix("#FFFFFF", brand, 0.22)
    pill = "#FFFFFF" if contrast("#FFFFFF", brand) >= 3 else "#0C1220"
    return {"brand": brand, "ground": ground, "light": light, "muted": muted, "pillText": pill, "line": "rgba(255,255,255,0.14)", "tile": "rgba(255,255,255,0.07)"}


def esc(s) -> str:
    return str("" if s is None else s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def big_size(v) -> int:
    n = len(str(v))
    return 250 if n <= 4 else 210 if n <= 6 else 168 if n <= 8 else 132 if n <= 11 else 108


def headline_size(v, story: bool) -> int:
    n = len(str(v).encode("utf-16-le")) // 2
    s = 78 if n <= 45 else 68 if n <= 65 else 60 if n <= 85 else 54
    return s + 4 if story else s


ARROWS = {
    "bullish": '<path d="M3 17l7-7 4 4 7-7"></path><path d="M21 13V7h-6"></path>',
    "bearish": '<path d="M3 7l7 7 4-4 7 7"></path><path d="M21 11v6h-6"></path>',
    "neutral": '<path d="M4 12h16"></path><path d="M14 6l6 6-6 6"></path>',
}

TIKO = {
    "bullish": "Tiko - Market up bullish posts.png",
    "bearish": "Tiko - Market down bearish posts.png",
    "explainer": "Tiko - Explainer and beginner guide posts.png",
    "breaking": "Tiko - Breaking news and market alert posts.png",
    "intro": "Tiko - Welcome and daily news intro posts.png",
}


def pick_mascot(post: dict) -> str:
    kind = str(post.get("mascot") or "").lower().strip()
    if kind in TIKO:
        return kind
    txt = (str(post.get("tag") or "") + " " + str(post.get("headline") or "")).lower()
    if re.search(r"\b(explain|what is|guide|beginner|how to|basics)\b", txt):
        return "explainer"
    if re.search(r"\b(breaking|just in|alert|rbi|budget|live)\b", txt):
        return "breaking"
    mood = str(post.get("mood") or "neutral").lower()
    return mood if mood in ("bullish", "bearish") else "intro"


def file_data_uri(p: Path):
    try:
        return "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode()
    except Exception:
        return None


def url_data_uri(u: str):
    """Download an image (company logo) and return a data URI, or None if it is not a usable image."""
    u = str(u or "").strip()
    if not u:
        return None
    if u.startswith("data:"):
        return u
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 thebizticker-poster/3.0", "Accept": "image/*"})
        with urllib.request.urlopen(req, timeout=25) as r:
            ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            buf = r.read()
    except Exception:
        return None
    if len(buf) < 300:
        return None
    if not ct.startswith("image/"):
        head = buf[:200].lstrip().lower()
        if buf[:8] == b"\x89PNG\r\n\x1a\n":
            ct = "image/png"
        elif buf[:3] == b"\xff\xd8\xff":
            ct = "image/jpeg"
        elif buf[:4] == b"RIFF" and buf[8:12] == b"WEBP":
            ct = "image/webp"
        elif head.startswith(b"<svg") or head.startswith(b"<?xml"):
            ct = "image/svg+xml"
        else:
            return None
    return f"data:{ct};base64,{base64.b64encode(buf).decode()}"


FIT_JS = r"""
(function(){
  var post=document.getElementById('post'), foot=document.getElementById('foot'), GAP=22;
  function alphaBox(img){
    var R=img.getBoundingClientRect();
    try{
      var n=240,c=document.createElement('canvas');c.width=n;c.height=n;
      var x=c.getContext('2d');x.drawImage(img,0,0,n,n);
      var d=x.getImageData(0,0,n,n).data,l=n,t=n,r=-1,b=-1;
      for(var y=0;y<n;y++)for(var i=0;i<n;i++){if(d[(y*n+i)*4+3]>24){if(i<l)l=i;if(i>r)r=i;if(y<t)t=y;if(y>b)b=y;}}
      if(r<0)return R;
      return {left:R.left+l/n*R.width,right:R.left+(r+1)/n*R.width,top:R.top+t/n*R.height,bottom:R.top+(b+1)/n*R.height};
    }catch(e){return R;}
  }
  function obstacles(){
    var o=[],t=document.getElementById('tiko');
    if(t)o.push(alphaBox(t));
    document.querySelectorAll('.co-logo').forEach(function(e){o.push(e.getBoundingClientRect());});
    return o;
  }
  function extent(el){
    if(el.dataset.fit==='box')return el.getBoundingClientRect();
    var rg=document.createRange();rg.selectNodeContents(el);return rg.getBoundingClientRect();
  }
  function hit(a,b){return a.left<b.right+GAP&&a.right>b.left-GAP&&a.top<b.bottom+GAP&&a.bottom>b.top-GAP;}
  function fs(el,k){var m=parseFloat(el.dataset.min||'0');el.style.fontSize=Math.max(m,parseFloat(getComputedStyle(el).fontSize)*k)+'px';}
  function fit(){
    var obs=obstacles(),els=[].slice.call(document.querySelectorAll('[data-fit]'));
    var padB=parseFloat(getComputedStyle(post).paddingBottom),H=post.clientHeight,moves=[];
    for(var it=0;it<80;it++){
      var changed=false;
      els.forEach(function(el){
        var r=extent(el);
        for(var j=0;j<obs.length;j++){var o=obs[j];
          if(!hit(r,o))continue;
          changed=true;
          var left=el.getBoundingClientRect().left,avail=o.left-left-GAP-6,cur=el.getBoundingClientRect().width;
          if(el.dataset.fit==='nowrap'){fs(el,0.93);}
          else if(avail>=(el.dataset.fit==='box'?520:400)&&avail<cur-2){el.style.maxWidth=avail+'px';el.style.width=avail+'px';}
          else if(el.dataset.fit==='box'){el.style.transform='none';el.style.maxWidth=Math.max(avail,300)+'px';el.style.width=Math.max(avail,300)+'px';fs(el,0.95);}
          else{fs(el,0.94);}
          moves.push((el.dataset.name||el.tagName)+'@'+it);
          break;
        }
      });
      if(foot.getBoundingClientRect().bottom>H-padB+1){
        changed=true;
        var cand=els.filter(function(el){return el.dataset.shrink&&parseFloat(getComputedStyle(el).fontSize)>parseFloat(el.dataset.min||'0')+0.5;})
                    .sort(function(a,b){return parseFloat(a.dataset.shrink)-parseFloat(b.dataset.shrink);});
        if(cand.length){var el0=cand[0];el0.style.fontSize=Math.max(parseFloat(el0.dataset.min||'0'),parseFloat(getComputedStyle(el0).fontSize)*0.95)+'px';}
        else{var rows=document.querySelectorAll('.kp-row');if(rows.length>1){rows[rows.length-1].remove();}else break;}
        moves.push('overflow@'+it);
      }
      if(!changed)break;
    }
    document.querySelectorAll('.stat-val').forEach(function(v){
      for(var k=0;k<30&&v.scrollWidth>v.clientWidth+1;k++)fs(v,0.95);
    });
    var bad=[];obs=obstacles();
    els.forEach(function(el){obs.forEach(function(o){if(hit(extent(el),o))bad.push(el.dataset.name||el.tagName);});});
    if(foot.getBoundingClientRect().bottom>H-padB+1)bad.push('footer-overflow');
    document.title=JSON.stringify({fit_moves:moves.length,overlaps:bad});
  }
  function grow(){
    var sp=document.getElementById('spacer');if(!sp)return;
    var target=parseFloat(sp.dataset.target||'56'),els=[].slice.call(document.querySelectorAll('[data-grow]'));
    for(var k=0;k<40&&sp.getBoundingClientRect().height>target;k++){
      var any=false;
      els.forEach(function(el){var cur=parseFloat(getComputedStyle(el).fontSize),cap=parseFloat(el.dataset.grow);
        if(cur<cap){el.style.fontSize=Math.min(cap,cur*1.035)+'px';any=true;}});
      if(!any)break;
    }
  }
  function go(){(document.fonts&&document.fonts.ready?document.fonts.ready:Promise.resolve()).then(function(){setTimeout(function(){grow();fit();},50);});}
  if(document.readyState==='complete')go();else window.addEventListener('load',go);
})();
"""


def _point_html(text: str, i: int, p: dict, story: bool) -> str:
    t = str(text or "").strip()
    m = re.match(r"^([^:]{2,28}):\s+(.+)$", t)
    body = (f'<span style="color:#FFFFFF;font-weight:700">{esc(m.group(1))}:</span> {esc(m.group(2))}' if m else esc(t))
    d = 46 if story else 42
    return (f'<div class="kp-row" style="display:flex;gap:{20 if story else 18}px;align-items:flex-start">'
            f'<div style="flex:none;width:{d}px;height:{d}px;border-radius:50%;background:{p["brand"]};color:{p["pillText"]};'
            f'font-family:\'Space Grotesk\',sans-serif;font-weight:700;font-size:{24 if story else 22}px;display:flex;align-items:center;justify-content:center">{i}</div>'
            f'<div style="padding-top:{3 if story else 2}px">{body}</div></div>')


def build_post_html(post: dict, logo, mascot, company_logos: list, fmt: str) -> str:
    story = fmt == "story"
    W, H = 1080, (1920 if story else 1350)
    p = make_palette(post)
    mood = str(post.get("mood") or "").lower()
    mood = mood if mood in ("bullish", "bearish", "neutral") else "neutral"
    mood_label = post.get("mood_label") or {"bullish": "BULLISH", "bearish": "BEARISH", "neutral": "UPDATE"}[mood]
    stats = (post.get("stats") or [])[:2]
    points = [x for x in (post.get("points") or []) if str(x).strip()][:3]
    logos = [x for x in company_logos if x][:2]
    company = str(post.get("company") or "").strip()
    pad_t, pad_b = (180, 250) if story else (64, 60)
    foot_h = 56
    tiko_w = 500 if story else 450
    bt_logo = f'<img src="{logo}" alt="" style="width:84px;height:84px">' if logo else '<div style="width:84px;height:84px;border-radius:50%;background:#22C55E"></div>'

    hero = ""
    if post.get("big_number"):
        name = (f'<div data-fit="nowrap" data-name="company" style="font-family:\'Space Grotesk\',sans-serif;font-weight:700;font-size:{76 if story else 64}px;line-height:1;letter-spacing:-1.5px;color:#FFFFFF;white-space:nowrap">{esc(company)}</div>'
                if company else "")
        lbl = (f'<div data-fit="text" data-name="big_label" style="font-size:32px;font-weight:500;color:{p["muted"]};align-self:flex-start">{esc(post.get("big_label"))}</div>'
               if post.get("big_label") else "")
        hero = f"""<div style="display:flex;flex-direction:column;gap:{14 if story else 10}px;position:relative;z-index:2;align-items:flex-start">
    {name}
    <div data-fit="nowrap" data-name="big_number" data-shrink="1" data-min="{150 if story else 120}" style="font-family:'Space Grotesk',sans-serif;font-weight:700;font-size:{big_size(post['big_number'])}px;line-height:0.92;letter-spacing:-5px;color:{p['light']};white-space:nowrap">{esc(post['big_number'])}</div>
    {lbl}
  </div>"""
    elif company:
        n = len(company)
        size = (176 if n <= 8 else 150 if n <= 11 else 122 if n <= 15 else 98) + (16 if story else 0)
        hero = f"""<div style="display:flex;flex-direction:column;gap:{38 if story else 32}px;position:relative;z-index:2;align-items:flex-start">
    <div data-fit="nowrap" data-name="company" style="font-family:'Space Grotesk',sans-serif;font-weight:700;font-size:{size}px;line-height:0.9;letter-spacing:-5px;color:{p['light']};white-space:nowrap">{esc(company)}</div>
    <div style="width:{120 if story else 104}px;height:{10 if story else 9}px;border-radius:9px;background:{p['brand']}"></div>
  </div>"""

    hl = headline_size(post.get("headline", ""), story)
    if company and not post.get("big_number"):
        hl = max(50, hl - 6)
    headline = f'<h1 data-fit="text" data-name="headline" data-shrink="2" data-min="{50 if story else 44}" data-grow="{92 if story else 80}" style="margin:0;font-family:\'Space Grotesk\',sans-serif;font-weight:700;font-size:{hl}px;line-height:1.08;letter-spacing:-1px;position:relative;z-index:2;max-width:{900 if story else 860}px">{esc(post.get("headline"))}</h1>'
    sub = (f'<p data-fit="text" data-name="subhead" data-shrink="3" data-min="{28 if story else 24}" data-grow="{40 if story else 34}" style="margin:0;font-size:{34 if story else 29}px;line-height:1.45;color:{p["muted"]};position:relative;z-index:2;max-width:{900 if story else 820}px">{esc(post.get("subhead"))}</p>'
           if post.get("subhead") else "")

    tiles = ""
    for s in stats:
        val = str(s.get("value", ""))
        note = f'<div style="font-size:23px;color:{p["light"]};font-weight:600">{esc(s.get("note"))}</div>' if s.get("note") else ""
        tiles += f"""<div style="background:{p['tile']};border-radius:24px;padding:30px 32px;display:flex;flex-direction:column;gap:10px;min-width:0">
        <div style="font-size:22px;color:{p['muted']};letter-spacing:1.5px;text-transform:uppercase">{esc(s.get('label'))}</div>
        <div class="stat-val" style="font-family:'Space Grotesk',sans-serif;font-weight:700;font-size:{60 if len(val) > 7 else 72}px;line-height:1;white-space:nowrap;overflow:hidden">{esc(val)}</div>
        {note}
      </div>"""
    stat_grid = (f'<div data-fit="box" data-name="stats" style="display:grid;grid-template-columns:repeat({len(stats)},minmax(0,1fr));gap:22px;position:relative;z-index:2;width:{len(stats) * 300 + 22}px;max-width:{len(stats) * 300 + 22}px">{tiles}</div>'
                 if stats else "")

    pts = ""
    if points:
        rows = "".join(_point_html(t, i + 1, p, story) for i, t in enumerate(points))
        pts = f"""<div data-fit="box" data-name="points" data-shrink="4" data-min="{26 if story else 23}" data-grow="{36 if story else 30}" style="position:relative;z-index:2;width:{600 if story else 580}px;max-width:{600 if story else 580}px;background:linear-gradient(180deg,rgba(255,255,255,0.09),rgba(255,255,255,0.04));border:1px solid rgba(255,255,255,0.10);border-left:6px solid {p['brand']};border-radius:28px;padding:{'34px 36px' if story else '28px 32px'};display:flex;flex-direction:column;gap:{24 if story else 20}px;font-size:{31 if story else 26}px;line-height:1.35;color:{p['muted']}">
    <div style="font-size:{22 if story else 20}px;font-weight:700;letter-spacing:2.5px;color:{p['light']}">KEY POINTS</div>
    {rows}
  </div>"""

    tiko = (
        f'<img id="tiko" src="{mascot}" alt="Tiko" style="position:absolute;right:6px;bottom:{pad_b + foot_h - 6}px;width:{tiko_w}px;height:auto;'
        f'filter:drop-shadow(0 8px 6px rgba(0,0,0,0.45)) drop-shadow(0 28px 40px rgba(0,0,0,0.55));pointer-events:none;z-index:1">'
        if mascot else ""
    )
    glow = (f'<div style="position:absolute;right:{-80 if story else -60}px;bottom:{pad_b + foot_h - 40}px;width:{tiko_w + 160}px;height:{tiko_w + 60}px;border-radius:50%;'
            f'background:radial-gradient(closest-side,{p["brand"]}55,transparent);z-index:0"></div>' if mascot else "")

    card_w, card_h = (360, 168) if story else (300, 140)
    cards = "".join(
        f'<div class="co-logo" style="width:{card_w}px;height:{card_h}px;background:#FFFFFF;border-radius:26px;padding:{20 if story else 18}px {28 if story else 24}px;'
        f'box-shadow:0 12px 30px rgba(0,0,0,0.35);display:flex;align-items:center;justify-content:center">'
        f'<img src="{src}" alt="Company logo" style="width:100%;height:100%;object-fit:contain;display:block"></div>'
        for src in logos
    )
    logo_box = (f'<div style="position:absolute;right:72px;top:{pad_t + 84 + (34 if story else 26)}px;display:flex;flex-direction:column;align-items:flex-end;gap:16px;z-index:2">{cards}</div>'
                if logos else "")
    date = (" · " + esc(post.get("date"))) if post.get("date") else ""

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">
<style>
html,body{{margin:0;padding:0;background:{p['ground']}}}
*{{box-sizing:border-box}}
</style></head>
<body>
<div id="post" style="width:{W}px;height:{H}px;background:{p['ground']};color:#FFFFFF;font-family:Inter,'Helvetica Neue',Arial,sans-serif;padding:{pad_t}px 72px {pad_b}px;display:flex;flex-direction:column;gap:{44 if story else 30}px;overflow:hidden;position:relative">
  <div style="position:absolute;right:-220px;top:-220px;width:640px;height:640px;border-radius:50%;background:{p['brand']};opacity:0.16"></div>
  {glow}
  {tiko}
  {logo_box}
  <div style="display:flex;align-items:center;justify-content:space-between;position:relative;z-index:2">
    <div style="display:flex;align-items:center;gap:18px">
      {bt_logo}
      <div style="font-family:'Space Grotesk',sans-serif;font-weight:700;font-size:28px;letter-spacing:3px">THE BIZ TICKER</div>
    </div>
    <div style="display:flex;align-items:center;gap:12px;background:{p['brand']};color:{p['pillText']};padding:12px 22px;border-radius:999px;font-size:22px;font-weight:700;letter-spacing:1px">
      <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="{p['pillText']}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round">{ARROWS[mood]}</svg>
      {esc(mood_label)}
    </div>
  </div>
  <div data-fit="text" data-name="kicker" style="font-size:24px;font-weight:600;letter-spacing:2px;color:{p['muted']};text-transform:uppercase;position:relative;z-index:2;align-self:flex-start">{esc(post.get('tag'))}{date}</div>
  {hero}
  {headline}
  {sub}
  <div id="spacer" data-target="{70 if story else 48}" style="flex-grow:1;min-height:0"></div>
  {stat_grid}
  {pts}
  <div id="foot" style="display:flex;justify-content:space-between;align-items:center;font-size:22px;color:{p['muted']};padding-top:26px;border-top:2px solid {p['line']};position:relative;z-index:3;margin-top:{6 if story else 4}px">
    <div>Source: {esc(post.get('source'))}</div>
    <div style="font-weight:700;color:#22C55E">@thebizticker</div>
    <div>Not investment advice</div>
  </div>
</div>
<script>{FIT_JS}</script>
</body></html>"""


# ------------------------------------------------------------------ render + GitHub media hosting


def find_chrome() -> str:
    for c in [
        ENV.get("CHROME_PATH"),
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]:
        if c and os.path.exists(c):
            return c
    raise RuntimeError("Google Chrome / Chromium not found.")


def _chrome_flags(profile: str, w: int, h: int) -> list[str]:
    flags = [
        find_chrome(),
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        f"--user-data-dir={profile}",
        "--force-device-scale-factor=1",
        f"--window-size={w},{h}",
        "--virtual-time-budget=8000",
    ]
    if sys.platform.startswith("linux"):
        flags.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    return flags


def layout_check(html_path: Path, w: int, h: int) -> dict:
    profile = tempfile.mkdtemp(prefix="bt-chrome-")
    try:
        r = subprocess.run([*_chrome_flags(profile, w, h), "--dump-dom", f"file://{html_path}"], capture_output=True, text=True, timeout=90)
        m = re.search(r"<title>(.*?)</title>", r.stdout, re.S)
        return json.loads(m.group(1).replace("&quot;", '"')) if m else {"error": "no layout report"}
    except Exception as e:
        return {"error": str(e)}
    finally:
        subprocess.run(["pkill", "-f", profile], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(profile, ignore_errors=True)


def render_png(html_path: Path, png_path: Path, w: int, h: int) -> dict:
    profile = tempfile.mkdtemp(prefix="bt-chrome-")
    args = [*_chrome_flags(profile, w, h), f"--screenshot={png_path}", f"file://{html_path}"]
    try:
        subprocess.run(args, check=True, timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Chrome render failed: {e}")
    finally:
        subprocess.run(["pkill", "-f", profile], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(profile, ignore_errors=True)
    size_check = layout_check(html_path, w, h)
    buf = png_path.read_bytes()
    size = {"layout": size_check, "width": int.from_bytes(buf[16:20], "big"), "height": int.from_bytes(buf[20:24], "big")}
    if (size["width"], size["height"]) != (w, h):
        raise RuntimeError(f"Rendered image is {size['width']}x{size['height']}, expected {w}x{h}")
    return size


def png_to_jpeg(png_path: Path, jpg_path: Path) -> None:
    jpg_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image  # type: ignore
        with Image.open(png_path) as im:
            im.convert("RGB").save(jpg_path, "JPEG", quality=92, optimize=True)
        return
    except ImportError:
        pass
    if shutil.which("sips"):
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "92", str(png_path), "--out", str(jpg_path)], check=True, stdout=subprocess.DEVNULL)
        return
    raise RuntimeError("Install Pillow (pip install Pillow) to convert PNG to JPEG.")


def _git(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60)


def wait_for_raw_url(url: str, timeout_s: int = 45) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status == 200:
                    return
        except Exception:
            pass
        time.sleep(3)
    raise RuntimeError(f"Timed out waiting for GitHub raw URL to become reachable: {url}")


def upload_github_file(src_path: Path, rel_subdir: str, filename: str) -> dict:
    """Copy any binary (mp4/jpg) under media/<date>/<rel_subdir>/<filename>, push to GitHub, and return raw URL."""
    day = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    dest = MEDIA_DIR / day / rel_subdir / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src_path.resolve() != dest.resolve():
        shutil.copy2(src_path, dest)
    rel_path = dest.relative_to(REPO_ROOT).as_posix()

    if ENV.get("SKIP_GIT_PUSH") != "1":
        _git(["add", rel_path])
        st = _git(["status", "--porcelain", rel_path])
        if st.stdout.strip():
            commit = _git(["commit", "-m", f"media: {rel_path}"])
            if commit.returncode != 0:
                raise RuntimeError(f"git commit failed: {commit.stderr.strip()}")
            for attempt in range(3):
                push = _git(["push", "origin", github_branch()])
                if push.returncode == 0:
                    break
                _git(["pull", "--rebase", "origin", github_branch()])
                if attempt == 2:
                    raise RuntimeError(f"git push failed: {push.stderr.strip()}")

    raw_url = f"https://raw.githubusercontent.com/{github_repo()}/{github_branch()}/{urllib.parse.quote(rel_path)}"
    if ENV.get("SKIP_GIT_PUSH") != "1":
        wait_for_raw_url(raw_url)
    return {"file": str(dest), "secure_url": raw_url, "rel_path": rel_path}


def _post_first_comment(media_id: str, spec: dict, tok: str) -> dict:
    """Post a short, low-friction opinion question as the first comment to break the ice."""
    text = (spec.get("first_comment") or "").strip()
    if not text:
        style = spec.get("style") or ""
        if style == "viral":
            text = "Sachi batana — isme se kaunsa rule aap pehle se follow karte ho? Number reply karo 👇"
        elif style == "explainer":
            text = "Aapka take kya hai — yeh move overreaction hai ya real risk? Reply karo 👇"
        else:
            text = "Aaj market ka mood kya lag raha hai — Green 💚 ya Red 🔴? Comment karo!"
    try:
        return graph(f"{media_id}/comments", "POST", {"message": text, "access_token": tok}, retry=False)
    except Exception as e:
        return {"error": redact(str(e))[:200]}


def publish_reel(spec: dict, video_url: str, cover_url: str | None = None) -> dict:
    def run():
        tok = token()
        q = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": spec.get("caption", ""),
            "share_to_feed": "true" if spec.get("share_to_feed", True) else "false",
        }
        if cover_url:
            q["cover_url"] = cover_url
        c = create_container(q, tok)
        wait_for_container(c["id"], tok, max_wait=600)
        pub = publish_container(c["id"], tok)
        if pub.get("id"):
            pub["first_comment"] = _post_first_comment(pub["id"], spec, tok)
        return pub

    return guarded_publish("publish_reel", "reel", spec, run)


def publish_video_story(spec: dict, video_url: str) -> dict:
    def run():
        tok = token()
        c = create_container({"media_type": "STORIES", "video_url": video_url}, tok)
        wait_for_container(c["id"], tok, max_wait=600)
        return publish_container(c["id"], tok)

    return guarded_publish("publish_video_story", "story", spec, run)


def upload_github(png_path: Path, rel_subdir: str, fmt: str) -> dict:
    """Convert PNG -> JPEG, save under media/<date>/<slug>-<fmt>.jpg, push to GitHub, and return raw URL."""
    day = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    dest_dir = MEDIA_DIR / day
    jpg_name = f"{rel_subdir}-{fmt}.jpg"
    jpg_path = dest_dir / jpg_name
    png_to_jpeg(png_path, jpg_path)
    rel_path = jpg_path.relative_to(REPO_ROOT).as_posix()

    if ENV.get("SKIP_GIT_PUSH") != "1":
        _git(["add", rel_path])
        st = _git(["status", "--porcelain", rel_path])
        if st.stdout.strip():
            commit = _git(["commit", "-m", f"media: {rel_path}"])
            if commit.returncode != 0:
                raise RuntimeError(f"git commit failed: {commit.stderr.strip()}")
            for attempt in range(3):
                push = _git(["push", "origin", github_branch()])
                if push.returncode == 0:
                    break
                _git(["pull", "--rebase", "origin", github_branch()])
                if attempt == 2:
                    raise RuntimeError(f"git push failed: {push.stderr.strip()}")

    raw_url = f"https://raw.githubusercontent.com/{github_repo()}/{github_branch()}/{urllib.parse.quote(rel_path)}"
    if ENV.get("SKIP_GIT_PUSH") != "1":
        wait_for_raw_url(raw_url)
    return {"jpeg_file": str(jpg_path), "secure_url": raw_url, "jpeg_url": raw_url, "rel_path": rel_path}


def slugify(s: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "-", str(s or "post").lower()).strip("-")[:50]) or "post"


def render(spec: dict, upload: bool = True, formats: str = "both") -> dict:
    for f in ("headline", "source"):
        if not spec.get(f):
            raise RuntimeError(f"Spec is missing '{f}'")
    logo = file_data_uri(ASSETS_DIR / "bt-logo.png")
    kind = "none" if spec.get("mascot") == "none" else pick_mascot(spec)
    mascot = None if kind == "none" else file_data_uri(ASSETS_DIR / "tiko" / TIKO[kind])
    urls = list(spec.get("company_logo_urls") or []) + ([spec["company_logo_url"]] if spec.get("company_logo_url") else [])
    comp = [d for d in (url_data_uri(u) for u in urls[:2]) if d]
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    slug = f"{stamp}-{slugify(spec['headline'])}"
    out_dir = OUTPUT_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    wanted = {"feed": ["feed"], "story": ["story"]}.get(formats, ["feed", "story"])
    out = {"folder": str(out_dir), "palette": make_palette(spec), "mascot": kind, "company_logos_loaded": len(comp)}
    for f in wanted:
        html_path, png_path = out_dir / f"{f}.html", out_dir / f"{f}.png"
        html_path.write_text(build_post_html(spec, logo, mascot, comp, f))
        entry = {"file": str(png_path), **render_png(html_path, png_path, 1080, 1920 if f == "story" else 1350)}
        if upload:
            entry.update(upload_github(png_path, slug, f))
        out[f] = entry
    return out


# ------------------------------------------------------------------ company logos


def _wiki_json(params: dict) -> dict:
    url = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode({**params, "format": "json", "redirects": 1})
    req = urllib.request.Request(url, headers={"User-Agent": "thebizticker-poster/3.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read())


def find_logo(company: str, domain: str = "") -> dict:
    out = {"company": company, "candidates": []}
    try:
        hits = _wiki_json({"action": "query", "list": "search", "srsearch": company + " company", "srlimit": 3}).get("query", {}).get("search", [])
        titles = [company] + [h["title"] for h in hits]
        for title in titles:
            try:
                wt = _wiki_json({"action": "parse", "page": title, "prop": "wikitext", "section": 0})["parse"]["wikitext"]["*"]
            except Exception:
                continue
            m = re.search(r"\|\s*logo\s*=\s*(?:\[\[)?(?:File:|Image:)?([^|\]\n{}]+\.(?:svg|png|jpg|jpeg|gif|webp))", wt, re.I)
            if not m:
                continue
            fname = m.group(1).strip()
            pages = _wiki_json({"action": "query", "titles": "File:" + fname, "prop": "imageinfo", "iiprop": "url", "iiurlwidth": 600})["query"]["pages"]
            info = (list(pages.values())[0].get("imageinfo") or [{}])[0]
            url = info.get("thumburl") or info.get("url")
            if url:
                out["candidates"].append({"source": f"wikipedia:{title}", "file": fname, "url": url})
                break
    except Exception as e:
        out["wikipedia_error"] = str(e)
    if domain:
        out["candidates"].append({"source": "site-icon", "url": f"https://www.google.com/s2/favicons?domain={urllib.parse.quote(domain)}&sz=256"})
    for c in out["candidates"]:
        d = url_data_uri(c["url"])
        c["loads"] = bool(d)
        c["bytes"] = len(d) * 3 // 4 if d else 0
    good = [c for c in out["candidates"] if c["loads"]]
    out["best_url"] = good[0]["url"] if good else None
    out["ok"] = bool(good)
    return out


# ------------------------------------------------------------------ commands


def cmd_check() -> dict:
    tok = ENV.get("IG_ACCESS_TOKEN") or ENV.get("META_PAGE_TOKEN") or ""
    rep = {
        "graph_api_version": api_version(),
        "github_repo": github_repo(),
        "github_branch": github_branch(),
        "env": {
            "token_set": bool(tok),
            "token_looks_valid": tok.startswith("EAA") and len(tok) > 100,
            "IG_USER_ID": ENV.get("IG_USER_ID", "MISSING"),
            "META_PAGE_ID": page_id() or "MISSING",
            "GEMINI_API_KEY": "set" if ENV.get("GEMINI_API_KEY") else "MISSING",
            "chrome": find_chrome(),
        },
    }
    if not tok:
        return {"ok": False, **rep}

    def chk(label, path, q):
        try:
            rep[label] = graph(path, "GET", {**q, "access_token": tok}, retry=True)
        except Exception as e:
            rep[label] = {"error": redact(str(e))}

    chk("token_owner", "me", {"fields": "id,name"})
    chk("instagram_account", ig_user(), {"fields": "id,username"})
    if page_id():
        chk("facebook_page", page_id(), {"fields": "id,name,instagram_business_account"})
    chk("publishing_quota_24h", f"{ig_user()}/content_publishing_limit", {"fields": "config,quota_usage"})
    chk("token_debug", "debug_token", {"input_token": tok})
    d = (rep.get("token_debug") or {}).get("data")
    if d:
        rep["token_debug"] = {
            "is_valid": d.get("is_valid"),
            "type": d.get("type"),
            "expires": "never" if d.get("expires_at") == 0 else d.get("expires_at"),
            "data_access_expires": dt.datetime.fromtimestamp(d["data_access_expires_at"], dt.timezone.utc).isoformat() if d.get("data_access_expires_at") else None,
            "scopes": d.get("scopes"),
        }
    rep["ok"] = bool((rep.get("instagram_account") or {}).get("username")) and "error" not in (rep.get("token_owner") or {})
    return rep


def cmd_history(limit: int) -> dict:
    lst = read_history()
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)

    def ts(e):
        try:
            return dt.datetime.fromisoformat(e["at"].replace("Z", "+00:00"))
        except Exception:
            return dt.datetime.min.replace(tzinfo=dt.timezone.utc)

    last = [e for e in lst if ts(e) >= since]
    recent = [{k: v for k, v in e.items() if k not in ("keys", "facebook")} for e in lst[-limit:]][::-1]
    return {
        "file": str(HISTORY_PATH),
        "last_24h": {
            "published": sum(e.get("status") == "published" for e in last),
            "failed": sum(e.get("status") == "failed" for e in last),
        },
        "entries": recent,
    }


def cmd_post(spec: dict) -> dict:
    for f in ("caption", "story_title", "story_link"):
        if not spec.get(f):
            raise RuntimeError(f"Spec is missing '{f}' (needed to publish)")
    keys = story_keys(spec["story_title"], spec["story_link"])
    if not spec.get("force") and find_published("feed", keys):
        raise RuntimeError("Duplicate: this story was already published as a feed post. Pick a different story.")
    r = render(spec, upload=True)
    result = {"render_folder": r["folder"], "mascot": r["mascot"], "feed_url": r["feed"]["jpeg_url"], "story_url": r["story"]["jpeg_url"]}
    feed = publish_photo(r["feed"]["jpeg_url"], spec["caption"], spec)
    result["feed"] = {"id": feed.get("id"), "permalink": feed.get("permalink"), "facebook": feed.get("facebook")}
    try:
        st = publish_story(r["story"]["jpeg_url"], spec)
        result["story"] = {"id": st.get("id"), "permalink": st.get("permalink")}
    except Exception as e:
        result["story"] = {"error": redact(str(e))}
    result["ok"] = "error" not in result["story"]
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="The Biz Ticker poster")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    h = sub.add_parser("history")
    h.add_argument("--limit", type=int, default=20)
    n = sub.add_parser("news")
    n.add_argument("--query", required=True)
    n.add_argument("--limit", type=int, default=10)
    n.add_argument("--hide-posted", action="store_true")
    r = sub.add_parser("render")
    r.add_argument("spec")
    r.add_argument("--no-upload", action="store_true")
    r.add_argument("--formats", default="both", choices=["both", "feed", "story"])
    lg = sub.add_parser("logo")
    lg.add_argument("--company", required=True)
    lg.add_argument("--domain", default="")
    p = sub.add_parser("post")
    p.add_argument("spec")
    a = ap.parse_args()
    load_secrets()
    try:
        if a.cmd == "check":
            out = cmd_check()
        elif a.cmd == "history":
            out = cmd_history(max(1, min(200, a.limit)))
        elif a.cmd == "news":
            out = fetch_news(a.query, a.limit, a.hide_posted)
        elif a.cmd == "render":
            out = {"ok": True, **render(json.loads(Path(a.spec).read_text()), upload=not a.no_upload, formats=a.formats)}
        elif a.cmd == "logo":
            out = find_logo(a.company, a.domain)
        else:
            out = cmd_post(json.loads(Path(a.spec).read_text()))
    except Exception as e:
        print(json.dumps({"ok": False, "error": redact(str(e))}, indent=2, ensure_ascii=False))
        return 1
    print(redact(json.dumps(out, indent=2, ensure_ascii=False)))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
