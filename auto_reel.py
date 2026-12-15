#!/usr/bin/env python3
"""Autonomous Reel runner for @thebizticker using Gemini API + bt_reel.py."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import bt_poster
import bt_reel

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def parse_iso(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def history_context() -> dict:
    history = bt_poster.read_history()
    now_utc = dt.datetime.now(dt.timezone.utc)
    today_ist = now_ist().date()
    used_today = []
    last_viral_at = None
    viral_count = 0
    explainer_today = False
    gap_ok = True

    for entry in history:
        if entry.get("status") != "published":
            continue
        title = entry.get("title") or ""
        ts = parse_iso(entry.get("at", ""))
        if title.startswith("Viral:"):
            viral_count += 1
            if ts:
                last_viral_at = ts
        if not ts:
            continue
        if (now_utc - ts).total_seconds() < 3600:
            gap_ok = False
        if ts.astimezone(IST).date() == today_ist:
            if title:
                used_today.append(title)
            if title.startswith("Explainer:"):
                explainer_today = True

    runs_dir = bt_poster.REPO_ROOT / "runs"
    past_explainers = []
    past_virals = []
    if runs_dir.exists():
        for p in sorted(runs_dir.glob("*.json")):
            try:
                d = json.loads(p.read_text())
                if d.get("style") == "explainer" and d.get("concept"):
                    past_explainers.append(d["concept"])
                elif d.get("style") == "viral" and d.get("concept"):
                    past_virals.append(d["concept"])
            except Exception:
                pass

    return {
        "gap_ok": gap_ok,
        "used_today": used_today,
        "explainer_today": explainer_today,
        "viral_due": last_viral_at is None or (now_utc - last_viral_at).total_seconds() >= 40 * 3600,
        "viral_day": viral_count + 1,
        "past_explainers": past_explainers[-30:],
        "past_virals": past_virals[-30:],
    }


def call_gemini(prompt: str) -> dict:
    api_key = bt_poster.need("GEMINI_API_KEY")
    model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    delays = [5, 15, 30, 45]
    last_err = None
    for attempt in range(len(delays) + 1):
        req = urllib.request.Request(url, data=body_bytes, method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read().decode("utf-8"))
            return json.loads(data["candidates"][0]["content"]["parts"][0]["text"])
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", "replace")[:300]
            last_err = bt_poster.redact(f"Gemini API error ({e.code}): {err_body}")
            if e.code in (429, 500, 502, 503, 504) and attempt < len(delays):
                wait = delays[attempt]
                print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
                continue
            raise RuntimeError(last_err)
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = bt_poster.redact(f"Gemini connection error: {e}")
            if attempt < len(delays):
                wait = delays[attempt]
                print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr)
                time.sleep(wait)
                continue
            raise RuntimeError(last_err)
    raise RuntimeError(last_err or "Gemini API failed after retries")


def prompt_viral(ctx: dict) -> str:
    return f"""Create a "Paisa Smart" Viral Hinglish Checklist Reel spec for @thebizticker (Day {ctx['viral_day']}).
Past concepts (DO NOT repeat): {json.dumps(ctx['past_virals'])}

Pick one evergreen Indian personal-finance/credit/investing-basics/scam-safety checklist topic (e.g. CIBIL score rules, credit card traps, UPI scam signs, SIP vs lump sum, emergency fund rule, old vs new tax regime, term vs ULIP, IPO allotment checks).
Use ONLY accurate official RBI/SEBI/NPCI/Income Tax/credit-bureau facts. No investment advice.

Return JSON with:
- "skip": false
- "style": "viral"
- "lang": "hi"
- "series": "PAISA SMART"
- "day": {ctx['viral_day']}
- "concept": short concept name
- "topic": "PAISA SMART · DAY {ctx['viral_day']}"
- "story_title": "Viral: <short title> ({now_ist().strftime('%d %b %Y')})"
- "story_link": "https://thebizticker.local/viral/{now_ist().strftime('%Y-%m-%d')}"
- "source_line": "Sources: RBI / SEBI / Official guidelines"
- "mood": "neutral"
- "caption": Hinglish caption (Hook + 👇, 01-05 checklist, Save/Share/Comment CTA, "Paisa Smart • Day {ctx['viral_day']} | Education only, not financial advice.", 6-8 hashtags including #PaisaSmart #TheBizTicker #FinanceInHindi)
- "scenes": 11-13 scenes (55-85s total). Never repeat the same "bg" twice in a row (choose from yellow, red, purple, green, blue, orange, paper, dark).
  Each scene has:
  - "bg": color
  - "voice": Devanagari Hindi, 1-2 short punchy sentences (write numbers as digits like 300, 750)
  - "caption": array of 2 Roman Hinglish chunks (<=40 chars each, *starred* key words)
  - "visual": one of title, save, number, gauge, hbars, bars, stack, chips, flow, site, check, comment, follow
  Follow viral_engine.html schema:
  - Scene 1: title (big, size 230, color "yel", sub, card "yel", icon, badge, badge_red)
  - Scene 2: save (sub, tiko: true)
  - Numbered beats: number (n "01", label, sub) followed by proof visual (bars/hbars/gauge/chips/stack)
  - Second-last: comment (word, list {{title, items}})
  - Last: follow (button "Following", sub)
"""


def prompt_explainer(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    return f"""Create a Daily Explainer Reel spec ("style": "explainer") for @thebizticker.
Today: {today}
Already posted today (DO NOT use these companies/topics): {json.dumps(ctx['used_today'])}
Past concepts last 30 days (DO NOT repeat): {json.dumps(ctx['past_explainers'])}
Recent India news: {json.dumps(news_items[:20], ensure_ascii=False)}

Pick ONE money/business concept (e.g. market value vs profit, offer for sale vs fresh issue, P/E ratio, repo rate & EMI, buyback, stock split, promoter pledging, FII vs DII, EBITDA vs profit) tied to a real story above that passes the puzzle test (a surprising true contradiction).
Use ONLY confirmed numbers from the news items. No buy/sell advice.

Return JSON with:
- "skip": false
- "style": "explainer"
- "concept": concept name
- "story_title": "Explainer: <short title> ({today})"
- "story_link": exact link of the chosen news item
- "topic": "Explainer · <Category>"
- "source_line": "Sources: <sources> · {today}"
- "mood": "bullish" | "bearish" | "neutral"
- "sector": sector key
- "share_to_feed": true
- "caption": Puzzle hook (<=90 chars, 1 emoji), 2-3 lines explaining the concept, open question 👇, "Follow @thebizticker for money explained simply 📊", "Not financial advice.", "Source: <name>", 3-5 hashtags including #Explained
- "scenes": 6 or 7 scenes (45-58s total). First and last scenes MUST have "bg": "black".
  Each scene has: "bg" (black/paper/blue), "kicker", "headline" (<=7 words, *stars* for highlight), "source", "tone" (curious/calm/serious/friendly), "min_duration": 5.0, "voice" (2 short plain-English sentences, no commas in numbers), "caption" (2-3 chunks <=32 chars each), and "visual" MUST be a JSON object (NEVER a string), one of:
  - {{"type":"versus","left":{{"name":"A","label":"Metric","value":"₹100 Cr","color":"yel"}},"right":{{"name":"B","label":"Metric","value":"₹50 Cr","color":"dark"}}}}
  - {{"type":"formula","parts":["Price","Shares","Value"],"ops":["×","="],"result":"₹100 Cr","result_label":"Market value","note":"optional note"}}
  - {{"type":"bars","items":[{{"label":"A","value":100,"text":"₹100 Cr"}},{{"label":"B","value":20,"text":"₹20 Cr"}}]}}
  - {{"type":"strike","not":"Wrong idea","but":"Real reason","highlight":1,"reveal_at":2.2}}
  - {{"type":"grid","icon":"📍","count":10,"label":"10 cities","sub":"short note"}}
  - {{"type":"question","text":"Open *question* here?","recap":["Point 1","Point 2"],"disclaimer":"Not investment advice."}} (final scene)
"""


def prompt_news_reel(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    return f"""Create a Daily News Reel spec for @thebizticker.
Today: {today}
Already posted today (DO NOT use these companies/topics): {json.dumps(ctx['used_today'])}
Recent India news: {json.dumps(news_items[:20], ensure_ascii=False)}

Pick ONE number-heavy India business/market story from the last 24h not already posted today.
Use ONLY confirmed numbers from the news items. No buy/sell advice.

Return JSON with:
- "skip": false
- "story_title": exact title of chosen news item
- "story_link": exact link of chosen news item
- "topic": "<Category> · {today}"
- "source_line": "Source: <publisher>"
- "mood": "bullish" | "bearish" | "neutral"
- "sector": sector key
- "share_to_feed": true
- "caption": Hook-first caption (<=90 chars hook, 2-3 plain lines, comment question 👇, "Follow @thebizticker for market news, explained simply 📊", "Source: <publisher>", 3-5 specific hashtags)
- "scenes": 5-6 scenes (25-45s total). Each scene has: "kicker", "headline" (<=7 words, *stars* for highlight), "tone" (excited/serious/urgent/calm/friendly), "min_duration": 3.5, "voice" (1-2 short plain-English sentences, no commas in numbers), "caption" (2 short chunks), and "visual" MUST be a JSON object (NEVER a string), one of:
  - {{"type":"hook","number":"+765","label":"Sensex points"}}
  - {{"type":"counter","value":"₹500 Cr","label":"Deal size","sub":"short note"}}
  - {{"type":"bars","items":[{{"label":"A","value":100,"text":"₹100 Cr"}},{{"label":"B","value":40,"text":"₹40 Cr"}}]}}
  - {{"type":"list","items":["Point 1","Point 2","Point 3"]}}
  - {{"type":"outro","cta":"Follow @thebizticker"}} (final scene)
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="Autonomous Reel runner for @thebizticker")
    ap.add_argument("--slot", required=True, choices=["1100", "1700", "1900"])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    bt_poster.load_secrets()
    if args.dry_run:
        bt_poster.ENV["SKIP_GIT_PUSH"] = "1"

    ctx = history_context()
    if not ctx["gap_ok"] and not args.dry_run:
        print(json.dumps({"ok": True, "skipped": True, "reason": "Within 60-minute post gap."}))
        return 0

    if args.slot == "1100":
        if not ctx["viral_due"] and not args.dry_run:
            print(json.dumps({"ok": True, "skipped": True, "reason": "Viral Reel runs every 2 days."}))
            return 0
        spec = call_gemini(prompt_viral(ctx))
    elif args.slot == "1700":
        if ctx["explainer_today"] and not args.dry_run:
            print(json.dumps({"ok": True, "skipped": True, "reason": "Explainer already posted today."}))
            return 0
        news = bt_poster.fetch_news("India business IPO market economy company results", limit=25, hide_posted=True)
        spec = call_gemini(prompt_explainer(ctx, news.get("items", [])))
    else:
        news = bt_poster.fetch_news("India stock market business corporate results deal today", limit=25, hide_posted=True)
        spec = call_gemini(prompt_news_reel(ctx, news.get("items", [])))

    if spec.get("skip"):
        print(json.dumps({"ok": True, "skipped": True, "reason": spec.get("reason", "Skipped")}))
        return 0

    today_file = now_ist().strftime("%Y-%m-%d")
    runs_dir = bt_poster.REPO_ROOT / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    prefix = "viral" if args.slot == "1100" else "explainer" if args.slot == "1700" else "reel"
    spec_path = runs_dir / f"{prefix}-{today_file}.json"
    spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))

    if args.dry_run:
        r = bt_reel.render(spec, upload=False)
        print(json.dumps({"ok": True, "dry_run": True, "spec": str(spec_path), "render": r}, indent=2, ensure_ascii=False))
        return 0

    r = bt_reel.render(spec, upload=True)
    r["publish"] = bt_poster.publish_reel(spec, r["video_url"], r.get("cover_url"))
    print(bt_poster.redact(json.dumps(r, indent=2, ensure_ascii=False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
