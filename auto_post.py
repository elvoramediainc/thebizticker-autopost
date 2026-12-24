#!/usr/bin/env python3
"""Autonomous Feed + Story runner for The Biz Ticker using Gemini API + bt_poster.py."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import bt_poster

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

SLOTS = {
    "0900": {
        "topic": "Stock market open",
        "query": "Sensex Nifty Indian stock market stocks today",
        "backup_query": "NSE BSE Indian stock market opening today",
    },
    "1200": {
        "topic": "IPOs, startups and funding",
        "query": "India IPO listing startup funding round news",
        "backup_query": "India startup raises funding today",
    },
    "1400": {
        "topic": "Business, deals and results",
        "query": "India business companies corporate deals results",
        "backup_query": "Indian corporate earnings acquisition deal today",
    },
}


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def parse_iso(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def check_gap_and_today_used() -> tuple[bool, list[str]]:
    """Return (gap_ok, list_of_todays_titles)."""
    history = bt_poster.read_history()
    now_utc = dt.datetime.now(dt.timezone.utc)
    today_ist = now_ist().date()
    used_today: list[str] = []

    for entry in reversed(history):
        if entry.get("status") != "published":
            continue
        ts = parse_iso(entry.get("at", ""))
        if not ts:
            continue
        if entry.get("kind") == "feed" and (now_utc - ts).total_seconds() < 3600:
            return False, used_today
        if ts.astimezone(IST).date() == today_ist and entry.get("title"):
            used_today.append(entry["title"])
    return True, used_today


def call_gemini(prompt: str) -> dict:
    api_key = bt_poster.need("GEMINI_API_KEY")
    primary = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    models = list(dict.fromkeys([
        primary,
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.1-flash-lite-preview",
        "gemini-3-flash-preview",
        "gemini-3.1-pro-preview",
    ]))
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    delays = [3, 8, 15]
    last_err = None
    data = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        for attempt in range(len(delays) + 1):
            req = urllib.request.Request(
                url,
                data=body_bytes,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    data = json.loads(r.read().decode("utf-8"))
                raw_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if raw_text.startswith("```"):
                    raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I | re.S).strip()
                try:
                    return json.loads(raw_text, strict=False)
                except json.JSONDecodeError:
                    repaired = re.sub(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})', r'\\\\', raw_text)
                    return json.loads(repaired, strict=False)
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
                last_err = bt_poster.redact(f"Gemini invalid JSON ({model}): {e}")
                if attempt < len(delays):
                    wait = delays[attempt]
                    print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                print(f"[call_gemini] {model} returned invalid JSON repeatedly — falling back to next model...", file=sys.stderr)
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")
                last_err = bt_poster.redact(f"Gemini API error ({model}, {e.code}): {body[:300]}")
                if e.code == 404:
                    print(f"[call_gemini] {last_err} — trying next model...", file=sys.stderr)
                    break
                if e.code in (429, 500, 502, 503, 504):
                    if attempt < len(delays):
                        wait = delays[attempt]
                        print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr)
                        time.sleep(wait)
                        continue
                    print(f"[call_gemini] {model} exhausted retries — falling back to next model...", file=sys.stderr)
                    break
                raise RuntimeError(last_err)
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = bt_poster.redact(f"Gemini connection error ({model}): {e}")
                if attempt < len(delays):
                    wait = delays[attempt]
                    print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                print(f"[call_gemini] {model} connection failed — falling back to next model...", file=sys.stderr)
                break
    raise RuntimeError(last_err or "Gemini API failed across all models")


INDIAN_HOOK_PATTERNS = [
    (
        "Hidden Fact",
        "Most Indians don't know [fact] about [familiar brand/topic]",
        "Most Indians don't know ki aapke bank account ka yeh silent charge har saal ₹1,200 kaat raha hai!",
    ),
    (
        "Specific Rupee List",
        "[Exact count / ₹ amount] things to know before [decision]",
        "4 CIBIL galtiyan jo ₹5 lakh ke home loan par ₹2 lakh extra interest laga deti hain!",
    ),
    (
        "Cheaper Alternative",
        "[Free/cheap option] does what [expensive] charges ₹X for",
        "Direct mutual fund ka ₹0 commission vs Regular plan — 15 saal mein ₹9 lakh ka farq!",
    ),
    (
        "Pattern Interrupt",
        "Wait — [counter-intuitive claim] (first 1 second)",
        "Wait — Zomato ne profit double kiya, phir bhi share gira kyun?",
    ),
    (
        "Personal Rupee Breakdown",
        "Breaking down a ₹XX,000/month salary or real-life rupee impact",
        "₹70,000 monthly salary in Hyderabad: rent, SIP aur tax ke baad actually kya bachta hai?",
    ),
]

HOOK_SLOT_OFFSETS = {"0900": 0, "1200": 2, "1400": 4}


def _hook_patterns_block(slot_name: str) -> str:
    day_idx = now_ist().timetuple().tm_yday
    offset = HOOK_SLOT_OFFSETS.get(slot_name, 0)
    primary_name, primary_tpl, primary_ex = INDIAN_HOOK_PATTERNS[(day_idx + offset) % len(INDIAN_HOOK_PATTERNS)]
    all_lines = "\n".join(
        f"   {i + 1}. {name}: \"{tpl}\" (e.g. \"{ex}\")"
        for i, (name, tpl, ex) in enumerate(INDIAN_HOOK_PATTERNS)
    )
    return (
        f"Assigned primary Indian hook pattern for this slot ({slot_name}): **{primary_name}** — \"{primary_tpl}\" (e.g. \"{primary_ex}\").\n"
        "   Use the assigned pattern directly whenever the confirmed facts fit; otherwise pick the best fit from all 5 patterns below (NEVER use a flat news headline):\n"
        f"{all_lines}"
    )


def build_prompt(slot_cfg: dict, news_items: list[dict], used_today: list[str], slot_name: str = "0900") -> str:
    today_str = now_ist().strftime("%d %b %Y")
    return f"""You are the auto-poster for @thebizticker, an Indian business & stock market news Instagram account.
Today's date (IST): {today_str}
Slot topic: {slot_cfg['topic']}

Already posted today (DO NOT pick any story about the same company or topic):
{json.dumps(used_today, indent=2, ensure_ascii=False)}

Candidate news items (India, English, not yet posted):
{json.dumps(news_items[:25], indent=2, ensure_ascii=False)}

Instructions:
1. Pick ONE India-focused story from the last 24 hours that does NOT overlap with any company or topic already posted today.
2. Fact-check strictly: use ONLY facts and numbers explicitly present in the news items above. If a number appears in only one headline or is unclear/conflicting, leave "big_number" and "stats" empty and write the headline without unverified numbers. Never invent or estimate.
3. If NO candidate is suitable or all clash with today's topics, return {{"skip": true, "reason": "..."}}.
4. Otherwise return a JSON object with these exact keys:
   - "skip": false
   - "company": short display name of main company (e.g. "Zomato"), or "" for market-wide/economy news
   - "company_names": array of 0-2 full official company names for logo lookup (e.g. ["Reliance Industries"]), empty [] for market-wide/economy news
   - "headline": factual, max 80 chars, do NOT repeat "company" at the start if "company" is set
   - "subhead": one short supporting sentence (optional, "" if using points)
   - "big_number": optional key figure (max 10 chars, e.g. "+765", "₹500 Cr", "18%"), or ""
   - "big_label": short label under big_number, or ""
   - "tag": e.g. "IPO · Fintech" or "Markets · Sensex"
   - "date": "{today_str}"
   - "mood": "bullish" | "bearish" | "neutral"
   - "mood_label": short uppercase pill like "BULLISH", "BEARISH", "IPO", "DEAL", "RESULTS", "UPDATE"
   - "brand_color": company hex color if single-company story (e.g. "#E23744"), else ""
   - "sector": one of banking, finance, insurance, it, tech, telecom, pharma, healthcare, auto, energy, oil, power, metals, fmcg, consumer, realty, infra, ipo, crypto, economy, global (or "" for whole-market)
   - "points": REQUIRED array of 2-3 beginner-friendly key points, each max 70 chars, formatted as "Label: text"
   - "stats": array of 0-2 objects {{"label": "...", "value": "...", "note": "..."}} (if both big_number and stats are used, keep points to 2)
   - "source": publisher name from the chosen news item
   - "story_title": exact "title" of the chosen news item
   - "story_link": exact "link" of the chosen news item
   - "share_to_facebook": true
   - {_hook_patterns_block(slot_name)}
   - "caption": hook-first caption with these lines in order:
       1. Hook line (<=90 chars, using the assigned Indian hook pattern above, max 1 emoji, don't start with legal company name)
       2. Blank line, then 2-3 short simple lines on what happened and what it means (no financial advice)
       3. Blank line, then one easy comment question ending with 👇
       4. Blank line, then "Follow @thebizticker for market news, explained simply 📊"
       5. "Source: <publisher>"
       6. Exactly 3-5 specific hashtags (e.g. #StockMarketIndia #Nifty50 #IPOIndia), no generic #BusinessNews or #News
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="Autonomous Gemini-powered poster for @thebizticker")
    ap.add_argument("--slot", required=True, choices=sorted(SLOTS.keys()))
    ap.add_argument("--dry-run", action="store_true", help="Render locally without pushing or posting")
    args = ap.parse_args()

    bt_poster.load_secrets()
    if args.dry_run:
        bt_poster.ENV["SKIP_GIT_PUSH"] = "1"

    gap_ok, used_today = check_gap_and_today_used()
    if not gap_ok and not args.dry_run:
        print(json.dumps({"ok": True, "skipped": True, "reason": "Less than 60 minutes since last feed post."}))
        return 0

    slot_cfg = SLOTS[args.slot]
    news = bt_poster.fetch_news(slot_cfg["query"], limit=25, hide_posted=True)
    items = news.get("items", [])
    if len(items) < 3:
        backup = bt_poster.fetch_news(slot_cfg["backup_query"], limit=25, hide_posted=True)
        items.extend(backup.get("items", []))

    if not items:
        print(json.dumps({"ok": True, "skipped": True, "reason": "No unposted news items found."}))
        return 0

    spec = call_gemini(build_prompt(slot_cfg, items, used_today, slot_name=args.slot))
    if spec.get("skip"):
        print(json.dumps({"ok": True, "skipped": True, "reason": spec.get("reason", "Skipped by model")}))
        return 0

    logo_urls = []
    for cname in (spec.get("company_names") or [])[:2]:
        res = bt_poster.find_logo(cname)
        if res.get("ok") and res.get("best_url"):
            logo_urls.append(res["best_url"])
    spec["company_logo_urls"] = logo_urls

    today_file = now_ist().strftime("%Y-%m-%d")
    runs_dir = bt_poster.REPO_ROOT / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    spec_path = runs_dir / f"{today_file}-{args.slot}.json"
    spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))

    if args.dry_run:
        out = bt_poster.render(spec, upload=False, formats="both")
        print(json.dumps({"ok": True, "dry_run": True, "spec": str(spec_path), "render": out}, indent=2, ensure_ascii=False))
        return 0

    result = bt_poster.cmd_post(spec)
    print(bt_poster.redact(json.dumps(result, indent=2, ensure_ascii=False)))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
