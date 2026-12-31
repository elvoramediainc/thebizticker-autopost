#!/usr/bin/env python3
"""Autonomous Reel & Video Story runner for @thebizticker using Gemini API + bt_reel.py."""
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

import bt_poster
import bt_reel

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

ALL_SLOTS = ["0900", "1000", "1100", "1300", "1300_vs", "1300_xmas", "1600", "1700", "1900", "2030"]
STORY_SLOTS = {"1000", "1300_xmas", "1600"}


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def parse_iso(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def history_context(is_story: bool = False) -> dict:
    history = bt_poster.read_history()
    now_utc = dt.datetime.now(dt.timezone.utc)
    today_ist = now_ist().date()
    used_today = []
    viral_count = 0
    boardroom_count = 0
    explainer_today = False
    gap_ok = True
    target_kind = "story" if is_story else "reel"

    for entry in history:
        if entry.get("status") != "published":
            continue
        title = entry.get("title") or ""
        ts = parse_iso(entry.get("at", ""))
        if title.startswith("Viral:") or title.startswith("Paisa Smart:"):
            viral_count += 1
        if title.startswith("Boardroom Buzz:"):
            boardroom_count += 1
        if not ts:
            continue
        if entry.get("kind", target_kind) == target_kind and (now_utc - ts).total_seconds() < 1800:
            gap_ok = False
        if ts.astimezone(IST).date() == today_ist:
            if title:
                used_today.append(title)
            if title.startswith("Explainer:"):
                explainer_today = True

    runs_dir = bt_poster.REPO_ROOT / "runs"
    past_explainers = []
    past_virals = []
    past_stories = []
    past_boardroom = []
    if runs_dir.exists():
        for p in sorted(runs_dir.glob("*.json")):
            try:
                d = json.loads(p.read_text())
                if d.get("style") == "explainer" or p.name.startswith("2030-"):
                    if d.get("concept"):
                        past_explainers.append(d["concept"])
                    if d.get("story_title"):
                        past_explainers.append(d["story_title"])
                elif d.get("style") == "viral" and d.get("concept"):
                    past_virals.append(d["concept"])
                elif d.get("style") == "story" and d.get("story_title"):
                    past_stories.append(d["story_title"])
                elif p.name.startswith("1300-") and d.get("story_title"):
                    past_boardroom.append(d["story_title"])
            except Exception:
                pass

    return {
        "gap_ok": gap_ok,
        "used_today": used_today,
        "explainer_today": explainer_today,
        "viral_day": viral_count + 1,
        "boardroom_ep": boardroom_count + 1,
        "past_explainers": list(dict.fromkeys(past_explainers))[-24:],
        "past_virals": past_virals[-30:],
        "past_stories": past_stories[-20:],
        "past_boardroom": past_boardroom[-24:],
    }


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
        "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"},
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    delays = [3, 8, 15]
    last_err = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        for attempt in range(len(delays) + 1):
            print(f"[call_gemini] calling {model} (attempt {attempt + 1})...", file=sys.stderr, flush=True)
            req = urllib.request.Request(url, data=body_bytes, method="POST", headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = json.loads(r.read().decode("utf-8"))
                raw_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if raw_text.startswith("```"):
                    raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I | re.S).strip()
                try:
                    return json.loads(raw_text, strict=False)
                except json.JSONDecodeError:
                    # Repair stray backslashes / malformed \uXXXX escapes often emitted in Hindi JSON
                    repaired = re.sub(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})', r'\\\\', raw_text)
                    return json.loads(repaired, strict=False)
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
                last_err = bt_poster.redact(f"Gemini invalid JSON ({model}): {e}")
                if attempt < len(delays):
                    wait = delays[attempt]
                    print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr, flush=True)
                    time.sleep(wait)
                    continue
                print(f"[call_gemini] {model} returned invalid JSON repeatedly — falling back to next model...", file=sys.stderr, flush=True)
                break
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", "replace")[:300]
                last_err = bt_poster.redact(f"Gemini API error ({model}, {e.code}): {err_body}")
                if e.code == 404:
                    print(f"[call_gemini] {last_err} — trying next model...", file=sys.stderr, flush=True)
                    break
                if e.code in (429, 500, 502, 503, 504):
                    if attempt < len(delays):
                        wait = delays[attempt]
                        print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr, flush=True)
                        time.sleep(wait)
                        continue
                    print(f"[call_gemini] {model} exhausted retries — falling back to next model...", file=sys.stderr, flush=True)
                    break
                raise RuntimeError(last_err)
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = bt_poster.redact(f"Gemini connection error ({model}): {e}")
                if attempt < len(delays):
                    wait = delays[attempt]
                    print(f"[call_gemini] {last_err} — retrying in {wait}s...", file=sys.stderr, flush=True)
                    time.sleep(wait)
                    continue
                print(f"[call_gemini] {model} connection failed — falling back to next model...", file=sys.stderr, flush=True)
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

HOOK_SLOT_OFFSETS = {
    "0900": 0,
    "1000": 1,
    "1100": 2,
    "1300": 3,
    "1300_vs": 3,
    "1600": 1,
    "1700": 4,
    "1900": 0,
    "2030": 2,
}


def pick_hook_pattern(slot: str) -> tuple[str, str, str]:
    day_idx = now_ist().timetuple().tm_yday
    offset = HOOK_SLOT_OFFSETS.get(slot, 0)
    return INDIAN_HOOK_PATTERNS[(day_idx + offset) % len(INDIAN_HOOK_PATTERNS)]


def _hook_patterns_block(slot: str) -> str:
    primary_name, primary_tpl, primary_ex = pick_hook_pattern(slot)
    all_lines = "\n".join(
        f'  {i + 1}. {name}: "{tpl}" (e.g. "{ex}")'
        for i, (name, tpl, ex) in enumerate(INDIAN_HOOK_PATTERNS)
    )
    return f"""FIVE INDIAN HOOK PATTERNS (MANDATORY FOR SCENE 1, COVER & CAPTION HOOK):
- Assigned primary hook for this slot ({slot}): **{primary_name}** — "{primary_tpl}" (example: "{primary_ex}").
- Use the assigned primary hook ONLY if it makes 100% logical sense for this exact story. NEVER force an irrelevant template (e.g. NEVER say "free aur saste vikalp" on a CEO resignation, earnings, or market-open story!). If the assigned pattern doesn't fit naturally, pick **Pattern Interrupt** or **Hidden Fact** instead:
{all_lines}
- Apply the chosen pattern to: (a) Scene 1 "voice" (first 1-2s), (b) Scene 1 "caption", (c) "cover_headline" / "cover_sub", and (d) line 1 of the Instagram "caption". Keep every rupee/number 100% grounded in confirmed facts (never invent figures)."""


def _common_reel_rules(slot: str = "1100") -> str:
    return f"""LANGUAGE, ENERGY & VOICE RULES (STRICT):
- "lang": "hi"
- Every scene's "voice" MUST sound like a natural, sharp young Indian creator speaking conversational Devanagari Hindi (10-14 words max per scene so the full reel stays crisp and NEVER needs speed-up! Use '!' and '?', write numbers as digits like 500, 75000, keep common English acronyms like IPO, RHP, EV, SIP, EMI, CIBIL, SEBI, RBI, NSE, BSE, GST, UPI in plain English letters instead of clunky Devanagari spellings like "आरएचपी" or "एसआईपी", NEVER repeat the same word twice in a row like "कल कल", and ONLY mention "The Biz Ticker" naturally in the FINAL Follow CTA scene — NEVER tack "द बिज़ टिकर पर" onto hook or middle lines!).
- SUBSTANCE OVER FILLER (STRICT): Every middle scene MUST add a new concrete fact (company name, person, rupee figure, timeline, percentage, or clear business impact from the news). NEVER write empty filler like "yeh sabse badi khabar hai aaj ki" or "dekhte hain aage kya hoga", and NEVER put a "judte rahiye / follow" CTA in Scene 2, 3, or 4 — ONLY in the final scene!
- FINAL SCENE ENGAGEMENT & FOLLOW CTA (STRICT): Ask ONE easy either/or or number opinion question viewers can answer in 1 second (e.g. "Tumhara CIBIL 750+ hai ya kam?" / "Aaj Nifty green band hoga ya red?" / "TCS ya Infosys — kiska risk zyada?"), plus a specific-person share hook ("Apne us dost ko bhejo jo...") and Follow CTA to The Biz Ticker. NEVER ask for fake DM keywords like "Comment SALARY" because there is no manual checklist sender!
- Use "tone": "excited" or "urgent" on hooks and big numbers so the delivery is loud and energetic!
- Every scene's "caption" (on-screen karaoke subtitles) MUST be an EXACT WORD-FOR-WORD Romanised Hinglish transcription of "voice", grouped into balanced 3-5 word phrase strings (e.g. ["Pehli *salary* aate hi", "ye *3 kaam* karo!"] — NEVER 1 word per array item, NEVER more than 5 words in one chunk, NEVER shorten or summarize the spoken sentence!).
- Instagram "caption" MUST be Romanised Hinglish with clean line breaks:
  1. Hook line (<=90 chars, 1 emoji, using the assigned Indian hook pattern below)
  2. 2-4 crisp Hinglish lines with searchable facts/numbers (no buy/sell advice)
  3. One easy either/or comment question ending with 👇
  4. "Follow @thebizticker 📊 | Not financial advice."
  5. "Source: <publisher>"
  6. 4-6 specific hashtags (e.g. #StockMarketIndia #Nifty50 #ShareMarketHindi #TheBizTicker)

{_hook_patterns_block(slot)}

HOOK & COVER RULES (STRICT):
- Scene 1 (0-2s) MUST open with the assigned Indian hook pattern above (sharp number, contradiction, or curiosity gap — NEVER a flat headline).
- NEVER put "Save & Share", "Save for quick reference", "Share with fellow traders", or follow CTAs on Scene 1 or the cover image. Move ALL Save / Share / Follow CTAs strictly to the FINAL scene only.
- Also include these top-level JSON fields for the dedicated high-CTR Instagram Explore cover thumbnail + first comment engagement:
  * "cover_badge": short 2-3 word label (e.g. "MARKET OPEN", "BIG MOVE", "EXPLAINER")
  * "cover_stat": ONE eye-catching number/figure (e.g. "-620 PTS", "₹50,000", "3x JUMP")
  * "cover_headline": 3-5 word MAX scroll-stopping headline in Hinglish/English with *stars* on 1-2 power words (e.g. "SENSEX *KYUN GIRA* AAJ?")
  * "cover_sub": 5-8 word curiosity-gap teaser (NEVER a "save/share" line!)
  * "first_comment": ONE short, polarizing/easy either-or Hinglish question to post immediately as our first comment (e.g. "Aaj Nifty green band hoga ya red? Green 💚 ya Red 🔴" or "Tumhara CIBIL 750+ hai ya kam? Number comment karo 👇")
- Deliver high-search-intent facts, hard official limits, or money math people actually Save and Share.

IMAGES + STOCK VIDEOS RULE (PEXELS / PIXABAY):
- Include "image_query" (2-4 clean, visual English stock-video keywords, e.g. "stock market ticker", "indian rupee cash", "mumbai skyline office", "young professional laptop", "credit card payment") on EVERY scene that shows a photo/video background — avoid obscure company names or historical crash terms.
- Use "visual": {{"type":"photo","stat":"<actual figure>","note":"<4-6 word Hinglish takeaway>","bullets":["<real fact 1>","<real fact 2>"]}} so the real stock visual and text appear balanced in the SAME frame."""


def prompt_market_open(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    return f"""Create a 09:00 AM Stock Market Open Reel spec for @thebizticker.
Today: {today}
Already posted today (DO NOT repeat): {json.dumps(ctx['used_today'])}
Recent India market news: {json.dumps(news_items[:20], ensure_ascii=False)}

Pick the biggest Sensex/Nifty market-open drivers today (levels, FII/DII flows, GIFT Nifty, global cues, key sectors/stocks in focus). Use ONLY confirmed numbers from the news items.

{_common_reel_rules("0900")}

Return JSON with:
- "skip": false
- "lang": "hi"
- "voice": "male"
- "story_title": exact title of chosen main news item (or "Market Open: <short summary> ({today})")
- "story_link": exact link of chosen main news item
- "topic": "Market Open · {today}"
- "source_line": "Source: <publisher>"
- "mood": "bullish" | "bearish" | "neutral"
- "sector": "economy"
- "share_to_feed": true
- "caption": Hinglish caption
- "scenes": 5-6 scenes (35-50s total). Each scene has: "kicker", "headline" (<=7 words, *stars* for highlight), "tone" (excited/serious/urgent/calm/friendly), "min_duration": 3.5, "voice" (Devanagari Hindi), "caption" (2 Roman Hinglish chunks), optional "image_query", and "visual" (JSON object, NEVER string), choosing from:
  - {{"type":"photo","stat":"78,500","note":"Sensex opening cue","bullets":["Key driver 1","Key driver 2"]}}
  - {{"type":"counter","to":26000,"prefix":"","suffix":"","label":"Nifty 50 level"}}
  - {{"type":"bars","items":[{{"label":"A","value":100,"prefix":"₹","suffix":" Cr"}},{{"label":"B","value":40,"prefix":"₹","suffix":" Cr"}}]}}
  - {{"type":"list","items":[{{"icon":"📈","text":"Point 1"}},{{"icon":"💡","text":"Point 2"}},{{"icon":"🔥","text":"Point 3"}}]}}
  - {{"type":"outro","cta":"Save, Share & Follow @thebizticker"}} (final scene)
"""


def prompt_news_reel(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    return f"""Create an 11:00 AM Daily Number-Heavy Business News Reel spec for @thebizticker.
Today: {today}
Already posted today (DO NOT repeat): {json.dumps(ctx['used_today'])}
Recent India news: {json.dumps(news_items[:20], ensure_ascii=False)}

Pick ONE number-heavy India business/corporate/economy story from the last 24h not already posted today. Use ONLY confirmed numbers.

{_common_reel_rules("1100")}

Return JSON with:
- "skip": false
- "lang": "hi"
- "voice": "male"
- "story_title": exact title of chosen news item
- "story_link": exact link of chosen news item
- "topic": "Daily News · {today}"
- "source_line": "Source: <publisher>"
- "mood": "bullish" | "bearish" | "neutral"
- "sector": sector key
- "share_to_feed": true
- "caption": Hinglish caption
- "scenes": 5-6 scenes (35-50s total). Prefer "photo" (with "image_query"), "counter", and "bars" over plain "list" so every scene has strong graphics! Each scene has: "kicker", "headline" (<=7 words, *stars*), "tone" ("excited" or "urgent"), "min_duration": 3.5, "voice" (high-energy Devanagari Hindi), "caption" (exact word-for-word Roman Hinglish chunks), optional "image_query", and "visual" (JSON object, NEVER string), choosing from:
  - {{"type":"photo","stat":"₹500 Cr","note":"Short Hinglish note","bullets":["Point 1","Point 2"]}}
  - {{"type":"counter","to":500,"prefix":"₹","suffix":" Cr","label":"Key metric"}}
  - {{"type":"bars","items":[{{"label":"A","value":100,"prefix":"₹","suffix":" Cr"}},{{"label":"B","value":40,"prefix":"₹","suffix":" Cr"}}]}}
  - {{"type":"list","items":[{{"icon":"📈","text":"Point 1"}},{{"icon":"💡","text":"Point 2"}},{{"icon":"🔥","text":"Point 3"}}]}}
  - {{"type":"outro","cta":"Save, Share & Follow @thebizticker"}} (final scene)
"""


def prompt_viral(ctx: dict) -> str:
    plan_path = bt_poster.REPO_ROOT / "data" / "financially_smart_100.json"
    plan = json.loads(plan_path.read_text()) if plan_path.exists() else []
    day_num = ctx["viral_day"]
    ep = plan[(day_num - 1) % len(plan)] if plan else {"day": day_num, "pillar": "Personal Finance", "title": "Smart Money Checklist", "hook": "Ye 5 money rules har Indian youth ko pata hone chahiye!", "keyword": "SMART", "sources": "RBI / SEBI"}
    nxt = plan[day_num % len(plan)] if plan else {"day": day_num + 1, "title": "Next Money Tip", "hook": "Agle video mein ek aur smart money hack!"}
    return f"""Create Day {day_num} of our 100-Day "Paisa Smart" Viral Hindi Series Reel for @thebizticker (5:00 PM IST, Devanagari Hindi audio + Romanised Hinglish on-screen captions).
TODAY'S ASSIGNED EPISODE (DAY {day_num} OF 100):
- Pillar: {ep['pillar']}
- Title: {ep['title']}
- Hook idea: {ep['hook']}
- Comment keyword: {ep['keyword']}
- Sources: {ep['sources']}
TOMORROW'S EPISODE (FOR THE FINAL 'next' CLIFFHANGER SCENE):
- Day {day_num + 1}: {nxt['title']} — "{nxt['hook']}"

Use ONLY accurate official Indian rules/numbers ({ep['sources']}). No investment advice.

Return JSON with:
- "skip": false
- "style": "viral"
- "lang": "hi"
- "voice": "male"
- "series": "PAISA SMART"
- "day": {day_num}
- "concept": "{ep['title']}"
- "cover_badge": "PAISA SMART · DAY {day_num}"
- "cover_stat": "<1 big number/hook e.g. ₹50,000 or 9 SIMs>"
- "cover_headline": "<3-5 word scroll-stopping hook with *stars* on power word>"
- "cover_sub": "<5-8 word curiosity-gap teaser, NO save/share text>"
- "topic": "PAISA SMART · DAY {day_num}"
- "story_title": "Paisa Smart: Day {day_num} — {ep['title']}"
- "story_link": "https://thebizticker.local/paisa-smart/day-{day_num}"
- "source_line": "Sources: {ep['sources']}"
- "mood": "neutral"
- "caption": Hinglish caption with clean line breaks (Hook + 👇, 01-05 crisp checklist, one easy either/or opinion question for comments — NEVER fake "Comment KEYWORD" prompts, "Paisa Smart • Day {day_num}/100 | Education only, not financial advice.", 6-8 hashtags including #PaisaSmart #Day{day_num} #TheBizTicker #FinanceInHindi)
- "scenes": 9-10 punchy scenes (45-60s total). Never repeat the same "bg" twice in a row (choose from yellow, red, dark, paper, purple, green, blue, orange).
  Each scene has:
  - "bg": color
  - "tone": "excited" or "urgent"
  - "voice": STRICTLY DEVANAGARI HINDI SCRIPT ONLY (e.g. "तुम्हारे नाम पे कोई फेक सिम या लोन तो नहीं चल रहा?") — NEVER write "voice" in Romanised Hinglish or English letters! High-energy, punchy conversational Hindi with '!' and '?', write numbers as digits like 300, 750, and say "The Biz Ticker" instead of '@'.
  - "caption": array of balanced 3-5 word Romanised Hinglish phrase strings (e.g. ["Pehli *salary* aate hi", "ye *3 kaam* karo!"] — NEVER 1 word per array item!)
  - "image_query": optional 2-4 clean visual English stock-video keywords (e.g. "indian rupee cash", "young professional laptop", "mumbai skyline") on key scenes
  - "visual": JSON object using viral_engine.html animated graphic types ONLY (title, number, gauge, hbars, bars, stack, chips, flow, site, check, follow, next) — crisp bold vector graphics & animated charts matching the viral reference style!
  {_hook_patterns_block("1700")}
  REQUIRED SCENE FLOW (FAST INTRO -> STRAIGHT INTO POINT #1 -> REAL OPINION QUESTION -> CLIFFHANGER):
  - Scene 1: "title" ({{"type":"title","badge":"DAY {day_num}","big":"3-4 WORDS MAX","size":170,"color":"yel","sub":"<5-7 word sharp Hindi hook with number/curiosity>","card":"yel"}}) — combine the DAY {day_num} badge and sharp hook into this SINGLE fast intro scene, then jump IMMEDIATELY to Point #1! Do NOT add separate "day", "tiko_intro", or "save" intro filler scenes.
  - Scenes 2 to 6: 4-5 crisp animated points using ONLY these exact JSON schemas:
    * number: {{"type":"number","n":"9","label":"MAX SIMs PER USER","sub":"DoT official limit"}}
    * hbars: {{"type":"hbars","title":"Title","rows":[{{"label":"A","value":80,"text":"80%","color":"grn"}},{{"label":"B","value":20,"text":"20%","color":"red"}}]}}
    * bars: {{"type":"bars","title":"Title","cols":[{{"label":"A","value":80,"text":"80","color":"blu"}},{{"label":"B","value":40,"text":"40","color":"red"}}]}}
    * gauge: {{"type":"gauge","title":"Title","min":300,"max":900,"value":750,"min_label":"300","max_label":"900","pills":[{{"text":"750+ Safe","color":"grn"}}]}}
    * flow: {{"type":"flow","label":"STEP 1","label_color":"blu","from":"📱","to":"🛡️","sub":"Short explanation"}}
    * chips: {{"type":"chips","label":"PORTAL","label_color":"blu","items":[{{"text":"Point 1","color":"grn"}},{{"text":"Point 2","color":"pur"}}]}}
    * site: {{"type":"site","url":"sancharsaathi.gov.in","title":"TAFCOP","value":"FREE","note":"Check active SIMs"}}
    * stack: {{"type":"stack","big":"3 STEPS","size":150,"color":"yel","items":["Item 1","Item 2","Item 3"]}}
    * check: {{"type":"check","sub":"Short summary","cross":false}}
  - Second-last: "follow" ({{"type":"follow","button":"Following","sub":"<Easy either/or question for comments! e.g. Tumhara split kya hai: A ya B?>"}}) — ask a REAL opinion question viewers can reply to in 1 second! NEVER ask for fake "Comment SALARY" or keyword DMs!
  - Last: "next" ({{"type":"next","badge":"DAY {day_num + 1} TOMORROW","icon":"🔥","sub":"{nxt['hook']}"}}) — strong cliffhanger teasing tomorrow's Day {day_num + 1}!
"""


def prompt_ipo_startup(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    return f"""Create a 07:00 PM IPOs, Startups & Funding Reel spec for @thebizticker.
Today: {today}
Already posted today (DO NOT repeat): {json.dumps(ctx['used_today'])}
Recent India IPO/startup news: {json.dumps(news_items[:20], ensure_ascii=False)}

Pick ONE high-interest Indian IPO, startup funding, or valuation story from the last 24h (include searchable details: issue size / funding amount, price band / valuation, investors, business model). Use ONLY confirmed numbers.

{_common_reel_rules("1900")}

Return JSON with:
- "skip": false
- "lang": "hi"
- "voice": "male"
- "story_title": exact title of chosen news item
- "story_link": exact link of chosen news item
- "topic": "IPO & Startups · {today}"
- "source_line": "Source: <publisher>"
- "mood": "bullish" | "bearish" | "neutral"
- "sector": "ipo"
- "share_to_feed": true
- "caption": Hinglish caption
- "scenes": 5-6 scenes (35-50s total). Prefer "photo" (with "image_query"), "counter", and "bars" over plain "list" so every scene has strong graphics! Each scene has: "kicker", "headline" (<=7 words, *stars*), "tone" ("excited" or "urgent"), "min_duration": 3.5, "voice" (high-energy Devanagari Hindi), "caption" (exact word-for-word Roman Hinglish chunks), optional "image_query", and "visual" (JSON object, NEVER string) using:
  - {{"type":"photo","stat":"₹500 Cr","note":"Short Hinglish note","bullets":["Point 1","Point 2"]}}
  - {{"type":"counter","to":500,"prefix":"₹","suffix":" Cr","label":"Issue size / Funding"}}
  - {{"type":"bars","items":[{{"label":"A","value":100,"prefix":"₹","suffix":" Cr"}},{{"label":"B","value":40,"prefix":"₹","suffix":" Cr"}}]}}
  - {{"type":"list","items":[{{"icon":"🚀","text":"Point 1"}},{{"icon":"💰","text":"Point 2"}},{{"icon":"📊","text":"Point 3"}}]}}
  - {{"type":"outro","cta":"Save, Share & Follow @thebizticker"}} (final scene)
"""


BOARDROOM_ANGLES = [
    "new leadership hires, CEO/CXO appointments, OR exits/transitions",
    "revenue/profit jumps, earnings surprises, OR big funding rounds & valuations",
    "major product launches, business pivots, M&A/acquisitions, OR strategic partnerships",
]


def prompt_boardroom(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    ep_num = ctx.get("boardroom_ep", 1)
    angle = BOARDROOM_ANGLES[(ep_num - 1) % len(BOARDROOM_ANGLES)]
    return f"""Create Episode {ep_num} of our twice-weekly "Boardroom Buzz" Reel series (Wed & Sun 13:00 IST) for @thebizticker.
Today: {today}
ROTATING FOCUS FOR THIS EPISODE: {angle}
Scope: BIG & MEDIUM-SIZED Indian or India-relevant companies — cover BOTH new leadership additions/hires AND exits, revenue/profit swings, new funding rounds, major product launches, acquisitions, partnerships, and expansion bets people actually watch.
Already posted today (DO NOT repeat): {json.dumps(ctx['used_today'])}
Past Boardroom Buzz episodes (DO NOT repeat): {json.dumps(ctx.get('past_boardroom', []))}
Recent news: {json.dumps(news_items[:25], ensure_ascii=False)}

Use ONLY confirmed numbers, names, and companies from the news items above. No buy/sell advice.

{_common_reel_rules("1300")}

MANDATORY VISUAL MIX (REQUIRED):
- Scene 1 (0-2s hook): Surprising number/question hook + MUST include "logo_query": "<Exact Company Name>" so the official company logo shows cleanly!
- Scene 2 or 3: MUST include "person_query": "<Exact CEO / Founder / Executive Name>" when a real leader is named in the story (otherwise a clean "image_query" for their HQ/product).
- Remaining scenes: Include "image_query" (2-4 clean visual English stock-video keywords for Coverr/Unsplash B-roll matching the sector/product/office).

Return JSON with:
- "skip": false
- "style": "boardroom"
- "series": "BOARDROOM BUZZ"
- "ep": {ep_num}
- "lang": "hi"
- "voice": "male"
- "story_title": "Boardroom Buzz: Ep {ep_num} — <Company & crisp move> ({today})"
- "story_link": exact link of chosen news item
- "topic": "BOARDROOM BUZZ · EP {ep_num}"
- "cover_badge": "BOARDROOM BUZZ · EP {ep_num}"
- "source_line": "Source: <publisher>"
- "mood": "bullish" | "bearish" | "neutral"
- "sector": sector key
- "share_to_feed": true
- "caption": Hinglish caption (Hook + 👇, 2-4 crisp facts with revenue/funding/leadership numbers, 1 easy opinion question, Follow @thebizticker, Source, 4-6 hashtags including #BoardroomBuzz #IndianBusiness #TheBizTicker)
- "scenes": 5-6 tight scenes (35-48s total). Each scene has: "kicker", "headline" (<=7 words, *stars* for highlight), "tone" ("excited"/"urgent"/"curious"), "min_duration": 3.5, "voice" (high-energy Devanagari Hindi), "caption" (balanced 3-5 word Roman Hinglish phrase chunks), optional "logo_query" / "person_query" / "image_query", and "visual" (JSON object, NEVER string), choosing from:
  - {{"type":"photo","stat":"<big figure e.g. ₹2,500 Cr or NEW CEO>","note":"<4-6 word Hinglish note>","bullets":["<real fact 1>","<real fact 2>"]}}
  - {{"type":"counter","to":500,"prefix":"₹","suffix":" Cr","label":"Funding / Revenue / Deal"}}
  - {{"type":"bars","items":[{{"label":"A","value":100,"prefix":"₹","suffix":" Cr"}},{{"label":"B","value":40,"prefix":"₹","suffix":" Cr"}}]}}
  - {{"type":"outro","cta":"Follow @thebizticker"}} (final scene)
"""


EXPLAINER_TOPICS = [
    "OFS vs Fresh Issue in IPOs",
    "Repo Rate & Home Loan EMI impact",
    "FII vs DII Flows — who really moves Nifty",
    "Stock Split vs Bonus Shares",
    "Share Buyback Mechanics & Tax",
    "Promoter Pledging Red Flag",
    "EBITDA vs Net Profit Reality Check",
    "P/E Ratio vs PEG Ratio",
    "Rupee Fall — why IT & Pharma gain",
    "Dividend Yield Trap explained",
    "Market Cap vs Enterprise Value",
    "Free Cash Flow vs Accounting Profit",
]

IPO_GYAN_TOPICS = [
    ("OFS vs Fresh Issue", "Explain why 100% OFS means company gets zero cash vs Fresh Issue funding growth."),
    ("QIB vs NII vs Retail Subscription", "Explain why QIB (institutional) bidding on Day 3 matters more than Day 1 hype."),
    ("Cut-Off Price & Lot Size", "Explain why retail investors applying at lower band often miss allotment."),
    ("Anchor Lock-In Expiry", "Explain the 30-day and 90-day anchor selling pressure after listing."),
    ("ASBA & UPI Mandate Blocking", "Explain how money stays in your bank earning interest until allotment."),
    ("RHP Red Flags", "Explain 3 quick checks in RHP: debt, pending litigation, promoter pledge."),
    ("1-Lot Allotment Rule", "Explain why applying 5 lots from 1 PAN in an oversubscribed IPO rarely beats 1 lot."),
    ("Mainboard vs SME IPO Risk", "Explain higher lot size, low liquidity, and wild swings in SME IPOs."),
    ("Listing Gains vs Long-Term Hold", "Explain how to decide using Day-1 valuation vs peer P/E."),
    ("Price Band & Peer Valuation", "Explain how to check if an IPO is priced higher than listed rivals."),
    ("Shareholder Quota & Employee Discount", "Explain the legal extra-chance quota if you hold 1 parent share before RHP."),
    ("GMP Reality Check", "Explain why unofficial grey market premiums are unregulated and often reverse."),
]


def prompt_explainer(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    chosen_concept = EXPLAINER_TOPICS[now_ist().timetuple().tm_yday % len(EXPLAINER_TOPICS)]
    return f"""Create an 08:30 PM Daily Explainer Reel spec ("style": "explainer") for @thebizticker.
Today: {today}
TODAY'S ASSIGNED CONCEPT (USE THIS EXACT CONCEPT — DO NOT switch to 'profit jump vs share price fall'): {chosen_concept}
Already posted today (DO NOT repeat): {json.dumps(ctx['used_today'])}
Past explainers (STRICTLY BANNED — DO NOT repeat or paraphrase): {json.dumps(ctx['past_explainers'])}
Recent India news (tie the concept to a relevant hook if one fits): {json.dumps(news_items[:20], ensure_ascii=False)}

Use ONLY confirmed numbers from the news items or clearly labeled illustrative examples (e.g. '₹100 Cr example'). No buy/sell advice.

{_common_reel_rules("2030")}

Return JSON with:
- "skip": false
- "style": "explainer"
- "lang": "hi"
- "voice": "male"
- "concept": "{chosen_concept}"
- "story_title": "Explainer: <short unique title> ({today})"
- "story_link": exact link of the chosen news item or "https://thebizticker.local/explainer/{now_ist().strftime('%Y-%m-%d')}"
- "topic": "Explainer · <Category>"
- "source_line": "Sources: <sources> · {today}"
- "mood": "bullish" | "bearish" | "neutral"
- "sector": sector key
- "share_to_feed": true
- "caption": Hinglish caption
- "scenes": 6 or 7 scenes (45-58s total). First and last scenes MUST have "bg": "black".
  Each scene has: "bg" (black/paper/blue), "kicker", "headline" (<=7 words, *stars* for highlight), "source", "tone" ("excited"/"curious"/"urgent"), "min_duration": 5.0, "voice" (high-energy Devanagari Hindi), "caption" (exact word-for-word Roman Hinglish chunks, 4-6 words each), optional "image_query", and "visual" MUST be a JSON object (NEVER a string), one of:
  - {{"type":"photo","stat":"₹100 Cr","note":"Hinglish note","bullets":["Point 1","Point 2"]}}
  - {{"type":"versus","left":{{"name":"A","label":"Metric","value":"₹100 Cr","color":"yel"}},"right":{{"name":"B","label":"Metric","value":"₹50 Cr","color":"dark"}}}}
  - {{"type":"formula","parts":["Price","Shares","Value"],"ops":["×","="],"result":"₹100 Cr","result_label":"Market value","note":"optional note"}}
  - {{"type":"bars","items":[{{"label":"A","value":100,"prefix":"₹","suffix":" Cr"}},{{"label":"B","value":20,"prefix":"₹","suffix":" Cr"}}]}}
  - {{"type":"strike","not":"Wrong idea","but":"Real reason","highlight":1,"reveal_at":2.2}}
  - {{"type":"question","text":"Open *Hinglish question* here?","recap":["Point 1","Point 2"],"disclaimer":"Not investment advice."}} (final scene)
"""


def prompt_video_story(slot: str, ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    date_slug = now_ist().strftime("%Y-%m-%d")
    is_breaking = slot == "1000"
    story_link_hint = "exact link of news item" if is_breaking else f"https://thebizticker.local/ipo-gyan/{date_slug}"
    if is_breaking:
        focus = "Pick ONE small, punchy breaking India business/market news item from the last few hours."
    else:
        topic_name, topic_angle = IPO_GYAN_TOPICS[now_ist().timetuple().tm_yday % len(IPO_GYAN_TOPICS)]
        focus = (
            f"TODAY'S ASSIGNED IPO GYAN TOPIC (USE THIS EXACT TOPIC — DO NOT switch to GMP unless it is today's assigned topic):\n"
            f"- Topic: {topic_name}\n- Angle: {topic_angle}"
        )
    return f"""Create a 20-SECOND Instagram Video Story spec ("style": "story") for @thebizticker.
Today: {today}
Already posted today (DO NOT repeat): {json.dumps(ctx['used_today'])}
Past stories (DO NOT repeat): {json.dumps(ctx.get('past_stories', []))}
Recent India news: {json.dumps(news_items[:15], ensure_ascii=False)}

{focus}
{_hook_patterns_block(slot)}

STRICT STRUCTURE (EXACTLY 3 SCENES, TOTAL DURATION MUST BE ~18-20 SECONDS):
- Scene 1 (~5s): Hook (stop-scroll Hindi hook + ask to watch till end / save)
- Scene 2 (~10s): The core {'breaking news' if is_breaking else 'IPO gyan'} with a real internet photo ("image_query") + 2 crisp bullets in the SAME frame
- Scene 3 (~5s): Punchy, benefit-driven Follow CTA ("Aise hi tez market aur IPO updates roz paane ke liye abhi The Biz Ticker ko Follow karo aur share karo!" — never put '@' in "voice")

LANGUAGE, ENERGY & VOICE (STRICT):
- "lang": "hi"
- "voice": "female"
- "voice" in each scene: NATURAL, PUNCHY, SHORT conversational Devanagari Hindi with '!' and '?' (10-14 words max for Scene 1 & 3, 18-24 words max across 2 short sentences for Scene 2 so total audio lands naturally around 16-22s with zero rush! Keep acronyms like IPO, RHP, DRHP, SEBI, NSE, BSE, UPI in plain English letters instead of clunky Devanagari like "आरएचपी", and ONLY say "The Biz Ticker" in Scene 3's Follow CTA!).
- "caption" in each scene: EXACT WORD-FOR-WORD Romanised Hinglish transcription of "voice" split into 2-3 short chunks of 4-6 words each (*starred* key words)—NEVER shorten or summarize!

Return JSON with:
- "skip": false
- "style": "story"
- "lang": "hi"
- "voice": "female"
- "story_title": "{'Breaking Story' if is_breaking else 'IPO Gyan Story'}: <short title> ({today})"
- "story_link": "{story_link_hint}"
- "topic": "{'BREAKING NEWS' if is_breaking else 'IPO GYAN'} · {today}"
- "source_line": "Source: {'<publisher>' if is_breaking else 'SEBI / NSE / BSE'}"
- "mood": "neutral"
- "sector": "ipo" if not is_breaking else "economy"
- "scenes": EXACTLY 3 scenes:
  1. {{"kicker":"{'BREAKING' if is_breaking else 'IPO GYAN'}","headline":"<4-5 words>","tone":"urgent","min_duration":4.5,"voice":"...","caption":["...","..."],"image_query":"<2-4 words>","visual":{{"type":"photo","stat":"<key stat>","note":"<short note>"}}}}
  2. {{"kicker":"FULL UPDATE","headline":"<4-5 words>","tone":"curious","min_duration":8.0,"voice":"...","caption":["...","..."],"image_query":"<2-4 words>","visual":{{"type":"photo","bullets":["Point 1","Point 2"]}}}}
  3. {{"kicker":"FOLLOW","headline":"SAVE & *SHARE* KARO","tone":"friendly","min_duration":4.0,"voice":"...","caption":["...","..."],"visual":{{"type":"outro","cta":"Follow @thebizticker"}}}}
"""


_PLACEHOLDER_PATTERNS = [
    r"(?i)urgent question hook\??",
    r"(?i)short hinglish note",
    r"(?i)<[^>]{1,40}>",
    r"(?i)\bkey driver \d+\b",
    r"(?i)\bpoint \d+\b",
]

_MIXED_SCRIPT_FIXES = {
    "Pैसे": "पैसे",
    "pैसे": "पैसे",
    "Bैंक": "बैंक",
    "Kर": "कर",
}

_COVER_CTA_RE = re.compile(
    r"(?i)\b(save\s*(?:&|and)?\s*share|save\s+for\s+(?:quick\s+reference|later(?:\s+learning)?)|share\s+with\s+(?:fellow\s+traders|trader\s+friends|friends))\b"
)


def _dedupe_stutters(text: str) -> str:
    """Remove immediate repeated words (e.g., 'कल कल' -> 'कल', 'the the' -> 'the')."""
    if not isinstance(text, str):
        return text
    out = re.sub(r"\b([^\s.,!?]+)\s+\1\b", r"\1", text, flags=re.I)
    return re.sub(r"\s{2,}", " ", out).strip()


def _clean_text_glitches(text: str) -> str:
    if not isinstance(text, str):
        return text
    out = text
    for bad, good in _MIXED_SCRIPT_FIXES.items():
        if bad in out:
            out = out.replace(bad, good)
    for pat in _PLACEHOLDER_PATTERNS:
        out = re.sub(pat, "", out)
    out = _dedupe_stutters(out)
    out = re.sub(r"\s{2,}", " ", out).strip(" -·|,;:")
    return out


def _chunk_caption_items(captions, max_words: int = 5) -> list[str]:
    """Flatten 1-word arrays AND split overly long strings into balanced 3-5 word phrase chunks."""
    if isinstance(captions, str):
        items = [captions]
    elif isinstance(captions, list):
        items = [str(c).strip() for c in captions if str(c).strip()]
    else:
        return []
    words: list[str] = []
    for item in items:
        cleaned = _clean_text_glitches(item)
        if cleaned:
            words.extend(cleaned.split())
    if not words:
        return []
    chunk_size = 4 if len(words) > 6 else min(max_words, len(words))
    out: list[str] = []
    i = 0
    while i < len(words):
        rem = len(words) - i
        if rem <= max_words:
            out.append(" ".join(words[i:]))
            break
        if rem == 6:
            out.append(" ".join(words[i:i + 3]))
            out.append(" ".join(words[i + 3:]))
            break
        out.append(" ".join(words[i:i + chunk_size]))
        i += chunk_size
    return out


def _qa_and_sanitize(spec: dict, is_story: bool = False) -> dict:
    """Strip leaked placeholders, repair mixed-script glitches, and enforce short subtitle chunks."""
    if spec.get("caption"):
        spec["caption"] = _clean_text_glitches(spec["caption"])
    if spec.get("story_title"):
        spec["story_title"] = _clean_text_glitches(spec["story_title"])
    for cf in ("cover_badge", "cover_stat", "cover_headline", "cover_sub"):
        if spec.get(cf):
            val = _clean_text_glitches(str(spec[cf]))
            if _COVER_CTA_RE.search(val):
                val = _COVER_CTA_RE.sub("", val).strip(" !,.-·|")
            spec[cf] = val

    scenes = spec.get("scenes") or []
    # Drop leaked filler intro scenes (tiko_intro / save / day) on Paisa Smart viral reels
    if spec.get("style") == "viral" and len(scenes) > 6:
        scenes = [
            sc for sc in scenes
            if not (isinstance(sc.get("visual"), dict) and sc["visual"].get("type") in {"tiko_intro", "save", "day"})
        ]
        spec["scenes"] = scenes

    for idx, sc in enumerate(scenes):
        for qf in ("image_query", "logo_query", "person_query"):
            if isinstance(sc.get(qf), list):
                sc[qf] = next((str(x).strip() for x in sc[qf] if str(x).strip()), "")
            elif sc.get(qf) is not None and not isinstance(sc.get(qf), str):
                sc[qf] = str(sc[qf]).strip()
        for field in ("kicker", "headline", "voice", "source"):
            if sc.get(field):
                cleaned = _clean_text_glitches(sc[field])
                if field == "voice" and idx < len(scenes) - 1:
                    cleaned = re.sub(r"\s*(?:द\s*बि(?:ज़|ज\u093c?)\s*टिकर|The\s+Biz\s+Ticker)\s*पर\s*([!?.।]?)$", r"\1", cleaned, flags=re.I).strip()
                if idx == 0 and not is_story and field == "headline" and _COVER_CTA_RE.search(cleaned):
                    cleaned = _COVER_CTA_RE.sub("", cleaned).strip(" !,.-·|")
                sc[field] = cleaned

        if "caption" in sc:
            sc["caption"] = _chunk_caption_items(sc["caption"], max_words=5)

        vis = sc.get("visual")
        if isinstance(vis, dict):
            for vf in ("sub", "note", "stat", "label", "big", "title"):
                if isinstance(vis.get(vf), str):
                    val = _clean_text_glitches(vis[vf])
                    if idx == 0 and not is_story and _COVER_CTA_RE.search(val):
                        val = _COVER_CTA_RE.sub("", val).strip(" !,.-·|")
                    vis[vf] = val
            if isinstance(vis.get("bullets"), list):
                cleaned_bullets = []
                for b in vis["bullets"]:
                    cb = _clean_text_glitches(str(b))
                    if not cb:
                        continue
                    if idx == 0 and not is_story and _COVER_CTA_RE.search(cb):
                        continue
                    cleaned_bullets.append(cb)
                vis["bullets"] = cleaned_bullets
    return spec


def _ensure_devanagari_voice(spec: dict) -> dict:
    scenes = spec.get("scenes") or []
    for sc in scenes:
        if sc.get("voice"):
            sc["voice"] = _dedupe_stutters(sc["voice"])
    for attempt in range(2):
        missing = [
            i for i, sc in enumerate(scenes)
            if (sc.get("voice") or "").strip() and not re.search(r"[\u0900-\u097F]", sc["voice"])
        ]
        if not missing:
            return spec
        voices_in = {str(i): scenes[i]["voice"] for i in missing}
        fix_prompt = (
            "Convert each Hinglish/English voiceover line below into natural, high-energy conversational DEVANAGARI HINDI "
            "(keep 'The Biz Ticker' and digits like 300, 750 as-is, never use '@', never repeat a word twice, and preserve the exact meaning and punchiness). "
            f"Return a JSON object mapping the same string keys to Devanagari Hindi strings: {json.dumps(voices_in, ensure_ascii=False)}"
        )
        try:
            fixed = call_gemini(fix_prompt)
            for i in missing:
                val = fixed.get(str(i))
                if isinstance(val, str) and re.search(r"[\u0900-\u097F]", val):
                    scenes[i]["voice"] = _dedupe_stutters(val.strip())
        except Exception as e:
            print(f"[warn] Devanagari voice repair attempt {attempt + 1} failed: {e}", file=sys.stderr, flush=True)
    still_missing = [i for i, sc in enumerate(scenes) if (sc.get("voice") or "").strip() and not re.search(r"[\u0900-\u097F]", sc["voice"])]
    if still_missing:
        print(f"[warn] Scenes still lacking Devanagari after retries: {still_missing}", file=sys.stderr, flush=True)
    return spec


def xmas_story_24dec() -> dict:
    """One-time Christmas Eve Video Story (Thu 24 Dec 2026, 13:00 IST)."""
    return {
        "skip": False,
        "style": "story",
        "christmas": True,
        "lang": "hi",
        "voice": "female",
        "story_title": "Christmas Eve Special: Santa's Secret = Compounding (24 Dec 2026)",
        "story_link": "https://thebizticker.local/christmas-eve-2026",
        "topic": "🎄 CHRISTMAS EVE · 24 DEC",
        "source_line": "The Biz Ticker Festive Special",
        "mood": "bullish",
        "sector": "economy",
        "scenes": [
            {
                "kicker": "🎄 CHRISTMAS EVE",
                "headline": "SANTA KA *ASLI SECRET* KYA?",
                "tone": "excited",
                "min_duration": 4.8,
                "voice": "सांता एक रात में दुनिया घूम लेता है, पर वेल्थ का असली जादू एक रात में नहीं होता!",
                "caption": [
                    "Santa ek raat mein ghoome,",
                    "par *wealth* ek raat mein",
                    "kabhi nahi banti!",
                ],
                "image_query": "christmas tree lights",
                "visual": {
                    "type": "photo",
                    "stat": "1% DAILY",
                    "note": "Compounding ka festive magic",
                },
            },
            {
                "kicker": "COMPOUNDING GIFT",
                "headline": "CHHOTI *SIP*, BADA GIFT",
                "tone": "curious",
                "min_duration": 8.2,
                "voice": "जैसे जिंगल बेल्स की एक धुन बड़ा माहौल बनाती है, वैसे ही रोज़ का छोटा निवेश समय के साथ कम्पाउंड होकर बड़ा गिफ्ट बनता है!",
                "caption": [
                    "Jingle bells ki tarah,",
                    "chhoti *SIP* time ke saath",
                    "*compound* hokar bada gift",
                    "ban jaati hai!",
                ],
                "image_query": "santa claus gifts",
                "visual": {
                    "type": "photo",
                    "bullets": [
                        "Time beats timing",
                        "Consistency = best gift",
                    ],
                },
            },
            {
                "kicker": "THE BIZ TICKER",
                "headline": "MERRY *CHRISTMAS EVE*!",
                "tone": "friendly",
                "min_duration": 4.5,
                "voice": "इस क्रिसमस ईव पर स्मार्ट मनी हैबिट चुनिए, अभी The Biz Ticker को फॉलो और शेयर कीजिए!",
                "caption": [
                    "Is Christmas Eve par",
                    "*smart money* habit chuno,",
                    "*The Biz Ticker* follow karo!",
                ],
                "image_query": "golden jingle bells christmas",
                "visual": {"type": "outro", "cta": "Follow @thebizticker 🎄"},
            },
        ],
    }


def xmas_story_25dec() -> dict:
    """One-time Christmas Morning Video Story (Fri 25 Dec 2026, 10:00 IST)."""
    return {
        "skip": False,
        "style": "story",
        "christmas": True,
        "lang": "hi",
        "voice": "female",
        "story_title": "Christmas Morning Special: 3 Smart Money Gifts for 2027 (25 Dec 2026)",
        "story_link": "https://thebizticker.local/christmas-morning-2026",
        "topic": "🎅 MERRY CHRISTMAS · 25 DEC",
        "source_line": "The Biz Ticker Festive Special",
        "mood": "bullish",
        "sector": "economy",
        "scenes": [
            {
                "kicker": "🎅 MERRY CHRISTMAS",
                "headline": "2027 KE *3 MONEY GIFTS*",
                "tone": "excited",
                "min_duration": 4.8,
                "voice": "मेरी क्रिसमस! सांता आए या ना आए, खुद को 2027 के लिए ये तीन मनी गिफ्ट ज़रूर देना!",
                "caption": [
                    "Merry Christmas! *2027* ke liye",
                    "khud ko ye *3 money*",
                    "*gifts* zaroor dena!",
                ],
                "image_query": "christmas gift box gold",
                "visual": {
                    "type": "photo",
                    "stat": "3 GIFTS",
                    "note": "Aaj hi resolution lock karo",
                },
            },
            {
                "kicker": "MONEY CHECKLIST",
                "headline": "PEACE, *PROTECTION* & GROWTH",
                "tone": "curious",
                "min_duration": 8.5,
                "voice": "पहला, 6 महीने का इमरजेंसी फंड! दूसरा, सही हेल्थ और टर्म इंश्योरेंस! और तीसरा, सैलरी आते ही ऑटोमेटेड एसआईपी!",
                "caption": [
                    "1. *6-month* emergency fund",
                    "2. Health & term *cover*",
                    "3. Salary day *auto-SIP*!",
                ],
                "image_query": "christmas tree lights",
                "visual": {
                    "type": "photo",
                    "bullets": [
                        "6-month emergency buffer",
                        "Auto-SIP on salary day",
                    ],
                },
            },
            {
                "kicker": "THE BIZ TICKER",
                "headline": "SAVE & *SHARE* KARO!",
                "tone": "friendly",
                "min_duration": 4.5,
                "voice": "ये स्टोरी सेव कर लो और दोस्तों को भेजो, और ऐसे ही अपडेट्स के लिए The Biz Ticker को फॉलो करो!",
                "caption": [
                    "Ye story *save* karo,",
                    "doston ko bhejo &",
                    "*The Biz Ticker* follow karo!",
                ],
                "image_query": "festive winter city lights",
                "visual": {"type": "outro", "cta": "Follow @thebizticker 🎅"},
            },
        ],
    }


def xmas_reel_25dec() -> dict:
    """One-time Christmas Wishes Reel (Fri 25 Dec 2026, 09:00 IST) with strong brand integration."""
    return {
        "skip": False,
        "style": "christmas",
        "christmas": True,
        "lang": "hi",
        "voice": "male",
        "series": "FESTIVE SPECIAL",
        "story_title": "Merry Christmas 2026 from The Biz Ticker",
        "story_link": "https://thebizticker.local/merry-christmas-2026",
        "topic": "🎄 MERRY CHRISTMAS 2026",
        "cover_badge": "🎄 CHRISTMAS 2026",
        "cover_stat": "MARKET BAND",
        "cover_headline": "AAPKI *GROWTH* BAND NAHI!",
        "cover_sub": "Merry Christmas wishes from The Biz Ticker",
        "source_line": "The Biz Ticker · Festive Special 2026",
        "mood": "bullish",
        "sector": "economy",
        "share_to_feed": True,
        "first_comment": "2027 ke liye aapka #1 money goal kya hai? Emergency Fund 🛡️ ya SIP Step-Up 📈? Comment karo 👇🎄",
        "caption": (
            "Aaj market band hai, par aapki growth nahi! 🎄\n\n"
            "Merry Christmas from The Biz Ticker family to yours. 🎅✨\n"
            "Is tyohaar par Santa ki wishlist ke 3 golden finance wishes:\n"
            "1. Clear headlines, zero market noise\n"
            "2. Disciplined compounding over panic trades\n"
            "3. A calmer, smarter 2027 for your wallet\n\n"
            "2027 ke liye aapka #1 money goal kya hai — Emergency Fund 🛡️ ya SIP Step-Up 📈? Comment karo 👇\n\n"
            "Follow @thebizticker 📊 | Education only, not financial advice.\n"
            "#MerryChristmas #Christmas2026 #TheBizTicker #StockMarketIndia #PersonalFinanceIndia"
        ),
        "scenes": [
            {
                "kicker": "🎄 CHRISTMAS 2026",
                "headline": "MARKET BAND, *GROWTH* NAHI!",
                "tone": "excited",
                "min_duration": 4.5,
                "voice": "आज क्रिसमस पर मार्केट बंद है, पर आपकी फाइनेंशियल ग्रोथ नहीं! The Biz Ticker की तरफ से मेरी क्रिसमस!",
                "caption": [
                    "Aaj Christmas par market band,",
                    "par aapki *growth* nahi!",
                    "Merry Christmas from *The Biz Ticker*!",
                ],
                "image_query": "christmas tree lights",
                "visual": {
                    "type": "photo",
                    "stat": "25 DEC",
                    "note": "Market holiday, smarter mindset",
                },
            },
            {
                "kicker": "🎅 SANTA'S WISH #1",
                "headline": "NOISE NAHI, *CLEAR* NEWS",
                "tone": "curious",
                "min_duration": 5.0,
                "voice": "इस क्रिसमस हमारी पहली विश है — हर सुबह कन्फ्यूज़न नहीं, सिर्फ क्रिस्प और क्लियर बिजनेस न्यूज़!",
                "caption": [
                    "Pehli wish: har subah",
                    "confusion nahi, sirf *crisp*",
                    "aur *clear* business news!",
                ],
                "image_query": "golden jingle bells christmas",
                "visual": {
                    "type": "photo",
                    "stat": "ZERO NOISE",
                    "bullets": ["Daily 60-sec briefings", "Verified numbers only"],
                },
            },
            {
                "kicker": "🎁 SANTA'S WISH #2",
                "headline": "PANIC SE *COMPOUNDING*",
                "tone": "excited",
                "min_duration": 5.0,
                "voice": "दूसरी विश — पैनिक ट्रेडिंग छोड़कर पेशेंस और कम्पाउंडिंग की पावर, ताकि आपका पोर्टफोलियो सच में बढ़े!",
                "caption": [
                    "Doosri wish: panic chhodo,",
                    "*patience* aur *compounding* se",
                    "wealth ko grow karo!",
                ],
                "image_query": "santa claus gifts",
                "visual": {
                    "type": "photo",
                    "stat": "LONG TERM",
                    "note": "Discipline beats holiday hype",
                },
            },
            {
                "kicker": "✨ 2027 PROMISE",
                "headline": "HAR *RUPAYE* KA SMART MOVE",
                "tone": "friendly",
                "min_duration": 5.0,
                "voice": "2027 में हम और भी तेज़, आसान और काम की स्टोरीज लाएंगे — ताकि आपका हर रुपया स्मार्टली काम करे!",
                "caption": [
                    "*2027* mein aur bhi tez,",
                    "aasaan aur kaam ki stories —",
                    "har rupaye ka *smart move*!",
                ],
                "image_query": "festive winter city lights",
                "visual": {
                    "type": "photo",
                    "stat": "2027 READY",
                    "note": "Business news, minus confusion",
                },
            },
            {
                "kicker": "THE BIZ TICKER",
                "headline": "MERRY *CHRISTMAS* FAMILY!",
                "tone": "excited",
                "min_duration": 5.0,
                "voice": "2027 के लिए आपका नंबर वन मनी गोल क्या है — इमरजेंसी फंड या एसआईपी स्टेप अप? कमेंट में बताओ और The Biz Ticker को फॉलो करो!",
                "caption": [
                    "2027 ka #1 *money goal*?",
                    "Emergency Fund ya *SIP Step-Up*?",
                    "Follow *The Biz Ticker*! 🎄",
                ],
                "image_query": "christmas gift box gold",
                "visual": {"type": "outro", "cta": "Merry Christmas · @thebizticker"},
            },
        ],
    }


VERSUS_PAIRS = [
    ("Zomato", "Swiggy", "Food delivery & quick commerce"),
    ("Blinkit", "Zepto", "10-minute delivery battle"),
    ("TCS", "Infosys", "IT services giants"),
    ("HDFC Bank", "ICICI Bank", "Private banking titans"),
    ("Jio", "Airtel", "Telecom empire battle"),
    ("Tata Motors", "Mahindra", "Indian auto & EV race"),
    ("Asian Paints", "Birla Opus", "Paint market war"),
    ("DMart", "Reliance Retail", "Indian retail dominance"),
    ("IndiGo", "Air India", "Aviation sky battle"),
    ("Bajaj Finance", "Jio Financial", "NBFC & lending war"),
    ("PhonePe", "Paytm", "UPI fintech showdown"),
    ("Nykaa", "Tira", "Beauty & lifestyle retail"),
]


def prompt_versus(ctx: dict, news_items: list[dict]) -> str:
    today = now_ist().strftime("%d %b %Y")
    week_num = now_ist().isocalendar()[1]
    a, b_co, arena = VERSUS_PAIRS[(week_num - 1) % len(VERSUS_PAIRS)]
    return f"""Create a high-energy, 28-36 SECOND "Company vs Company" Debate Reel spec for @thebizticker (Saturday 1:00 PM IST "FACE-OFF" series).
Today: {today}
TODAY'S ASSIGNED RIVALRY (USE THIS EXACT PAIR): {a} vs {b_co} ({arena})
Recent news context (use confirmed latest numbers where available; otherwise use accurate widely reported FY25/FY26 figures and label clearly e.g. 'FY25'): {json.dumps(news_items[:20], ensure_ascii=False)}

STRICT DEBATE & RETENTION RULES:
- Total length MUST stay tight: 28-36 seconds (EXACTLY 5 punchy scenes, 9-13 words per scene in "voice"!).
- Compare **EXACTLY 3 crisp head-to-head numbers** (e.g., #1 Revenue/Scale, #2 Profit/Growth/Valuation, #3 Decisive Moat like Market Share / Stores / Users / Margin).
- Neutral, balanced comparison — NEVER give buy/sell stock advice!
- Scene 1 (0-3s hook): Shocking rivalry hook naming both companies + MUST include "logo_query": "{a}".
- Scene 2 (Metric #1): Side-by-side "versus" card comparing {a} vs {b_co}.
- Scene 3 (Metric #2): Side-by-side "bars" OR "versus" card + MUST include "logo_query": "{b_co}".
- Scene 4 (Metric #3): Decisive tie-breaker metric using "photo" (with "image_query") OR "versus".
- Scene 5 (Tribal Debate CTA): Ask ONE super-easy 1-second comment battle: "Team {a} ya Team {b_co}? Comment mein sirf apna team naam likho!" + "Apne investor dost ko bhejo!" + Follow The Biz Ticker.

{_common_reel_rules("1300_vs")}

Return JSON with:
- "skip": false
- "style": "versus"
- "series": "FACE-OFF"
- "lang": "hi"
- "voice": "male"
- "story_title": "Face-Off: {a} vs {b_co} ({today})"
- "story_link": "https://thebizticker.local/face-off/{now_ist().strftime('%Y-%m-%d')}"
- "topic": "⚔️ FACE-OFF · {a.upper()} VS {b_co.upper()}"
- "cover_badge": "⚔️ FACE-OFF"
- "cover_stat": "{a.upper()} VS {b_co.upper()}"
- "cover_headline": "ASLI *KING* KAUN HAI?"
- "cover_sub": "3 numbers that decide {a} vs {b_co}"
- "first_comment": "Honest vote — Team {a} 🔥 ya Team {b_co} ⚡? Sirf naam comment karo 👇"
- "source_line": "Sources: Company filings / Public reports"
- "mood": "neutral"
- "sector": "economy"
- "share_to_feed": true
- "caption": Hinglish caption (Hook + 👇, 3 numbered head-to-head stats for {a} vs {b_co}, "Team {a} ya Team {b_co}? Comment karo 👇", "Follow @thebizticker 📊 | Education only, not financial advice.", 5-6 hashtags including #FaceOff #{a.replace(' ', '')} #{b_co.replace(' ', '')} #TheBizTicker)
- "scenes": EXACTLY 5 scenes:
  1. {{"kicker":"⚔️ FACE-OFF","headline":"{a.upper()} *VS* {b_co.upper()}!","tone":"excited","min_duration":3.8,"voice":"...","caption":["...","..."],"logo_query":"{a}","visual":{{"type":"photo","stat":"3 NUMBERS","note":"Asli winner kaun?"}}}}
  2. {{"kicker":"NUMBER 1 · SCALE","headline":"<4-6 words>","tone":"urgent","min_duration":5.0,"voice":"...","caption":["...","..."],"visual":{{"type":"versus","left":{{"name":"{a}","label":"<metric>","value":"<val>","color":"yel"}},"right":{{"name":"{b_co}","label":"<metric>","value":"<val>","color":"dark"}}}}}}
  3. {{"kicker":"NUMBER 2 · PROFIT","headline":"<4-6 words>","tone":"excited","min_duration":5.0,"voice":"...","caption":["...","..."],"logo_query":"{b_co}","visual":{{"type":"bars","items":[{{"label":"{a}","value":100,"prefix":"₹","suffix":" Cr"}},{{"label":"{b_co}","value":60,"prefix":"₹","suffix":" Cr"}}]}}}}
  4. {{"kicker":"NUMBER 3 · MOAT","headline":"<4-6 words>","tone":"curious","min_duration":5.0,"voice":"...","caption":["...","..."],"image_query":"<2-4 clean English visual words for {arena}>","visual":{{"type":"photo","stat":"<decisive stat>","note":"<short comparison>"}}}}
  5. {{"kicker":"YOUR VOTE","headline":"TEAM *{a.upper()}* YA *{b_co.upper()}*?","tone":"excited","min_duration":4.5,"voice":"...","caption":["...","..."],"visual":{{"type":"outro","cta":"Comment your team · @thebizticker"}}}}
"""




def _ny_override_spec(slot: str, today_date: dt.date) -> dict | None:
    """One-time New Year 2026->2027 lineup (strictly 31 Dec 2026 & 1 Jan 2027 only)."""
    if today_date == dt.date(2026, 12, 31):
        if slot == "1000":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "female",
                "story_title": "NYE Money Check: 3 Silent Checks Before 31 Dec (31 Dec 2026)",
                "story_link": "https://thebizticker.local/nye-checks-2026",
                "topic": "🎆 NYE CHECK · 31 DEC",
                "cover_badge": "🎆 31 DEC CHECK",
                "source_line": "The Biz Ticker New Year Special",
                "mood": "neutral",
                "sector": "economy",
                "scenes": [
                    {
                        "kicker": "🎆 31 DEC CHECKLIST",
                        "headline": "2026 SE PEHLE *3 CHECKS*",
                        "tone": "urgent",
                        "min_duration": 4.2,
                        "voice": "31 दिसंबर से पहले यह 3 छोटे मनी चेक जरूर कर लो!",
                        "caption": ["31 Dec se pehle", "yeh *3 chhote money*", "checks zaroor karo!"],
                        "image_query": "new year fireworks night",
                        "visual": {"type": "photo", "stat": "3 CHECKS", "note": "5 minute mein saal clear"},
                    },
                    {
                        "kicker": "QUICK AUDIT",
                        "headline": "LEAKS *STOP* KARO",
                        "tone": "curious",
                        "min_duration": 6.5,
                        "voice": "पहला, बेकार ऑटो-पे सब्सक्रिप्शन बंद करो! दूसरा, बैंक अलर्ट चेक करो! तीसरा, नॉमिनी डिटेल्स अपडेट रखो!",
                        "caption": ["1. Unused *auto-pay* band", "2. Bank alerts check", "3. *Nominee* update rakho!"],
                        "image_query": "smartphone banking app",
                        "visual": {"type": "photo", "bullets": ["Cancel unused auto-pay", "Verify bank & nominee"]},
                    },
                    {
                        "kicker": "THE BIZ TICKER",
                        "headline": "READY FOR *2027*!",
                        "tone": "friendly",
                        "min_duration": 4.2,
                        "voice": "ऐसे ही स्मार्ट अपडेट्स के लिए The Biz Ticker को फॉलो करो और शेयर करो!",
                        "caption": ["Smart updates ke liye", "*The Biz Ticker* follow", "aur share karo!"],
                        "image_query": "gold confetti celebration",
                        "visual": {"type": "outro", "cta": "Follow @thebizticker 🎆"},
                    },
                ],
            }
        if slot == "1600":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "female",
                "story_title": "NYE IPO Gyan: Biggest IPO Lesson of 2026 (31 Dec 2026)",
                "story_link": "https://thebizticker.local/nye-ipo-2026",
                "topic": "📊 2026 IPO RECAP",
                "cover_badge": "📊 IPO LESSON",
                "source_line": "SEBI / NSE / BSE",
                "mood": "neutral",
                "sector": "ipo",
                "scenes": [
                    {
                        "kicker": "HIDDEN FACT",
                        "headline": "2026 KA *IPO* LESSON",
                        "tone": "urgent",
                        "min_duration": 4.2,
                        "voice": "ज्यादातर लोग नहीं जानते कि 2026 के IPO ने एक बड़ा सबक सिखाया!",
                        "caption": ["Most Indians missed this", "2026 *IPO* reality", "check lesson!"],
                        "image_query": "stock market chart screen",
                        "visual": {"type": "photo", "stat": "GMP ≠ VALUE", "note": "Hype se pehle numbers"},
                    },
                    {
                        "kicker": "RECAP",
                        "headline": "VALUATION *DEKHO*, HYPE NAHI",
                        "tone": "curious",
                        "min_duration": 6.5,
                        "voice": "लिस्टिंग के बाद GMP का जोश ठंडा पड़ता है! असली फर्क हमेशा वैल्यूएशन और बिजनेस प्रॉफिट से पड़ता है!",
                        "caption": ["Listing ke baad *GMP*", "hype thanda padta hai —", "*valuation* hi jeetta hai!"],
                        "image_query": "financial newspaper desk",
                        "visual": {"type": "photo", "bullets": ["Check peer P/E ratio", "Prefer Fresh Issue growth"]},
                    },
                    {
                        "kicker": "THE BIZ TICKER",
                        "headline": "SMART *2027* IPOs",
                        "tone": "friendly",
                        "min_duration": 4.2,
                        "voice": "2027 के हर बड़े IPO अपडेट के लिए The Biz Ticker को फॉलो करो!",
                        "caption": ["2027 ke har IPO", "update ke liye", "*The Biz Ticker* follow karo!"],
                        "image_query": "mumbai skyline night",
                        "visual": {"type": "outro", "cta": "Follow @thebizticker 📊"},
                    },
                ],
            }
        if slot == "1700":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "male",
                "series": "PAISA SMART NYE",
                "story_title": "NYE Special: 5 Money Leaks to Cut Before 2027 (31 Dec 2026)",
                "story_link": "https://thebizticker.local/nye-leaks-2026",
                "topic": "🎆 NYE · 5 MONEY LEAKS",
                "cover_badge": "🎆 YEAR-END SPECIAL",
                "cover_stat": "5 LEAKS",
                "cover_headline": "2027 SE PEHLE *BAND* KARO!",
                "cover_sub": "Silent charges draining your wallet yearly",
                "source_line": "The Biz Ticker New Year Special",
                "mood": "bullish",
                "sector": "economy",
                "share_to_feed": True,
                "first_comment": "Aapka sabse bada money leak kaunsa hai — Subscriptions 📱 ya Impulse Orders 🍔? Comment karo 👇",
                "caption": (
                    "2026 khatam hone se pehle yeh 5 money leaks band karo! 🎆\n\n"
                    "1. Unused OTT & app auto-pay\n"
                    "2. Regular mutual fund commissions (Direct = 0%)\n"
                    "3. Credit card minimum due interest trap\n"
                    "4. Idle cash sitting in low-yield savings\n"
                    "5. Unplanned late-night food & impulse orders\n\n"
                    "Sabse bada leak kaunsa hai — Subscriptions 📱 ya Impulse Orders 🍔? Comment karo 👇\n\n"
                    "Follow @thebizticker 📊 | Education only, not financial advice.\n"
                    "#NewYear2027 #PersonalFinanceIndia #MoneyTips #TheBizTicker #PaisaSmart"
                ),
                "scenes": [
                    {
                        "kicker": "CHEAPER ALTERNATIVE",
                        "headline": "5 *MONEY LEAKS* BAND KARO",
                        "tone": "excited",
                        "min_duration": 4.2,
                        "voice": "2026 खत्म होने से पहले यह 5 शांत मनी लीक तुरंत बंद करो!",
                        "caption": ["2026 khatam hone se", "pehle yeh *5 money*", "leaks band karo!"],
                        "image_query": "wallet money coins",
                        "visual": {"type": "photo", "stat": "5 LEAKS", "note": "Chhote leaks, bada nuksan"},
                    },
                    {
                        "kicker": "LEAK 1 & 2",
                        "headline": "AUTO-PAY & *COMMISSION*",
                        "tone": "urgent",
                        "min_duration": 5.0,
                        "voice": "पहला, बेकार OTT सब्सक्रिप्शन हटाओ! दूसरा, Regular MF के बजाय Direct प्लान चुनो!",
                        "caption": ["1. Unused *OTT* hatao", "2. Regular nahi, *Direct MF*", "zero commission chuno!"],
                        "image_query": "credit card smartphone",
                        "visual": {"type": "photo", "bullets": ["Cancel unused OTT apps", "Direct MF saves commission"]},
                    },
                    {
                        "kicker": "LEAK 3 & 4",
                        "headline": "CARD TRAP & *IDLE CASH*",
                        "tone": "urgent",
                        "min_duration": 5.0,
                        "voice": "तीसरा, क्रेडिट कार्ड का मिनिमम ड्यू मत भरो! चौथा, एक्स्ट्रा कैश खाली मत छोड़ो!",
                        "caption": ["3. Card *minimum due*", "kabhi mat bharo!", "4. Idle cash invest karo"],
                        "image_query": "indian rupee notes",
                        "visual": {"type": "photo", "bullets": ["Always pay full card bill", "Put idle cash to work"]},
                    },
                    {
                        "kicker": "LEAK 5",
                        "headline": "IMPULSE *ORDERS* CHECK",
                        "tone": "curious",
                        "min_duration": 4.5,
                        "voice": "पांचवां, देर रात वाले छोटे ऑर्डर महीने के अंत में बड़ा बिल बनाते हैं!",
                        "caption": ["5. Late-night *impulse* orders", "mahine ke end mein", "bada bill banate hain!"],
                        "image_query": "online shopping phone",
                        "visual": {"type": "photo", "stat": "RULE #5", "note": "24-hour pause before buying"},
                    },
                    {
                        "kicker": "YOUR PICK",
                        "headline": "2027 *CLEAN* START",
                        "tone": "friendly",
                        "min_duration": 4.5,
                        "voice": "आपका सबसे बड़ा लीक क्या है? कमेंट करो और The Biz Ticker को फॉलो करो!",
                        "caption": ["Aapka sabse bada leak?", "Comment karo aur *The Biz*", "*Ticker* ko follow karo!"],
                        "image_query": "gold confetti celebration",
                        "visual": {"type": "outro", "cta": "Save & Follow @thebizticker 🎆"},
                    },
                ],
            }
        if slot == "2030":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "male",
                "series": "NEW YEAR RESET",
                "story_title": "NYE Explainer: 2027 Wealth Reset & Step-Up SIP (31 Dec 2026)",
                "story_link": "https://thebizticker.local/nye-reset-2026",
                "topic": "🎆 2027 WEALTH RESET",
                "cover_badge": "🎆 2027 BLUEPRINT",
                "cover_stat": "+10% STEP-UP",
                "cover_headline": "2027 *WEALTH* RESET RULE",
                "cover_sub": "Salary badhe to SIP bhi badhao",
                "source_line": "The Biz Ticker · Illustrative math",
                "mood": "bullish",
                "sector": "economy",
                "share_to_feed": True,
                "first_comment": "2027 ka #1 money goal kya hai — Emergency Fund 🛡️ ya SIP Step-Up 📈? Comment karo 👇",
                "caption": (
                    "2027 mein salary ke saath wealth kaise badhao? 1 simple rule! 🎆\n\n"
                    "Har saal apni SIP ko sirf 10% step-up karo — bina lifestyle squeeze kiye.\n"
                    "Example: ₹5,000/month SIP par har saal 10% badhane se long-term corpus kaafi bada banta hai (illustrative, returns not guaranteed).\n\n"
                    "2027 ka #1 goal: Emergency Fund 🛡️ ya SIP Step-Up 📈? Comment karo 👇\n\n"
                    "Follow @thebizticker 📊 | Education only, not financial advice.\n"
                    "#NewYear2027 #SIP #Compounding #PersonalFinanceIndia #TheBizTicker"
                ),
                "scenes": [
                    {
                        "kicker": "PERSONAL RUPEE RULE",
                        "headline": "2027 *WEALTH* RESET",
                        "tone": "excited",
                        "min_duration": 4.2,
                        "voice": "2027 में सैलरी के साथ वेल्थ बढ़ाने का सबसे आसान एक रूल जान लो!",
                        "caption": ["2027 mein salary ke saath", "wealth badhane ka", "sabse *aasaan rule*!"],
                        "image_query": "new year fireworks city",
                        "visual": {"type": "photo", "stat": "10% STEP-UP", "note": "Chhota boost, bada asar"},
                    },
                    {
                        "kicker": "WHY FLAT SIP LAGS",
                        "headline": "INFLATION *SE* AAGE NIKLO",
                        "tone": "curious",
                        "min_duration": 4.8,
                        "voice": "हर साल महंगाई बढ़ती है, पर ज्यादातर लोग अपनी SIP वही पुरानी रखते हैं!",
                        "caption": ["Mehangai har saal badhti", "hai, par *SIP* wahi", "purani reh jaati hai!"],
                        "image_query": "rising graph finance",
                        "visual": {"type": "photo", "bullets": ["Inflation eats flat savings", "Upgrade SIP with hikes"]},
                    },
                    {
                        "kicker": "THE SIMPLE MOVE",
                        "headline": "HIKE KE SAATH *STEP-UP*",
                        "tone": "excited",
                        "min_duration": 4.8,
                        "voice": "जब सैलरी इंक्रीमेंट मिले, अपनी SIP सिर्फ 10 प्रतिशत बढ़ा दो! टेंशन जीरो!",
                        "caption": ["Salary increment mile to", "SIP sirf *10% badhao*!", "Zero lifestyle tension!"],
                        "image_query": "calculator money planning",
                        "visual": {"type": "photo", "stat": "10% YEARLY", "note": "Illustrative compounding habit"},
                    },
                    {
                        "kicker": "YOUR 2027 GOAL",
                        "headline": "EMERGENCY YA *SIP*?",
                        "tone": "friendly",
                        "min_duration": 4.5,
                        "voice": "2027 का पहला गोल क्या है? कमेंट करो और The Biz Ticker को फॉलो करो!",
                        "caption": ["Emergency Fund ya *SIP*?", "Comment karo aur *The Biz*", "*Ticker* follow karo!"],
                        "image_query": "golden sparkler celebration",
                        "visual": {"type": "outro", "cta": "Comment your 2027 goal · @thebizticker"},
                    },
                ],
            }

    if today_date == dt.date(2027, 1, 1):
        if slot == "0900":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "male",
                "series": "NEW YEAR 2027",
                "story_title": "Happy New Year 2027 from The Biz Ticker (1 Jan 2027)",
                "story_link": "https://thebizticker.local/happy-new-year-2027",
                "topic": "🎆 HAPPY NEW YEAR 2027",
                "cover_badge": "🎆 HAPPY 2027",
                "cover_stat": "2027 READY",
                "cover_headline": "NAYA SAAL, *SMART* PAISA!",
                "cover_sub": "Happy New Year wishes from The Biz Ticker",
                "source_line": "The Biz Ticker · New Year Special 2027",
                "mood": "bullish",
                "sector": "economy",
                "share_to_feed": True,
                "first_comment": "2027 ke liye aapka #1 resolution kya hai? Save More 💰 ya Learn Investing 📈? Comment karo 👇🎆",
                "caption": (
                    "Happy New Year 2027 from The Biz Ticker! 🎆✨\n\n"
                    "Naya saal, naya mindset — 2027 mein hamare 3 promises:\n"
                    "1. Clear business news, zero noise\n"
                    "2. Sharp numbers you can actually use\n"
                    "3. Smarter personal finance habits every week\n\n"
                    "2027 ka #1 resolution: Save More 💰 ya Learn Investing 📈? Comment karo 👇\n\n"
                    "Follow @thebizticker 📊 | Education only, not financial advice.\n"
                    "#HappyNewYear2027 #NewYear2027 #TheBizTicker #StockMarketIndia #PersonalFinanceIndia"
                ),
                "scenes": [
                    {
                        "kicker": "🎆 HAPPY NEW YEAR 2027",
                        "headline": "NAYA SAAL, *SMART* PAISA!",
                        "tone": "excited",
                        "min_duration": 4.2,
                        "voice": "हैप्पी न्यू ईयर 2027! यह नया साल आपके हर रुपये को स्मार्ट बनाए!",
                        "caption": ["Happy New Year *2027*!", "Naya saal aapke har", "rupaye ko smart banaye!"],
                        "image_query": "new year 2027 fireworks",
                        "visual": {"type": "photo", "stat": "2027", "note": "Naya saal, clear mindset"},
                    },
                    {
                        "kicker": "PROMISE #1",
                        "headline": "NOISE NAHI, *CLEAR* NEWS",
                        "tone": "curious",
                        "min_duration": 4.5,
                        "voice": "2027 में शोर नहीं, सिर्फ काम की बिजनेस न्यूज और सही नंबर मिलेंगे!",
                        "caption": ["2027 mein shor nahi,", "sirf kaam ki *news*", "aur asli numbers!"],
                        "image_query": "mumbai skyline sunrise",
                        "visual": {"type": "photo", "stat": "ZERO NOISE", "bullets": ["Fast Indian business updates", "Verified data first"]},
                    },
                    {
                        "kicker": "PROMISE #2",
                        "headline": "CALM *COMPOUNDING*",
                        "tone": "excited",
                        "min_duration": 4.5,
                        "voice": "पैनिक और FOMO छोड़कर शांति और डिसिप्लिन से वेल्थ ग्रो करने का साल!",
                        "caption": ["Panic aur *FOMO* chhodo,", "discipline se *wealth*", "grow karne ka saal!"],
                        "image_query": "golden sunrise horizon",
                        "visual": {"type": "photo", "stat": "DISCIPLINE", "note": "Consistency beats hype"},
                    },
                    {
                        "kicker": "THE BIZ TICKER",
                        "headline": "CHEERS TO *2027*!",
                        "tone": "friendly",
                        "min_duration": 4.5,
                        "voice": "2027 का आपका पहला गोल क्या है? कमेंट करो और The Biz Ticker को फॉलो करो!",
                        "caption": ["2027 ka #1 *goal*?", "Comment karo aur *The Biz*", "*Ticker* follow karo! 🎆"],
                        "image_query": "gold confetti celebration",
                        "visual": {"type": "outro", "cta": "Happy New Year · @thebizticker"},
                    },
                ],
            }
        if slot == "1000":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "female",
                "story_title": "New Year Morning: 3 Small Money Habits for 2027 (1 Jan 2027)",
                "story_link": "https://thebizticker.local/ny-habits-2027",
                "topic": "🎆 DAY 1 · 2027",
                "cover_badge": "🎆 2027 HABITS",
                "source_line": "The Biz Ticker New Year Special",
                "mood": "bullish",
                "sector": "economy",
                "scenes": [
                    {
                        "kicker": "🎆 HAPPY 2027",
                        "headline": "DAY 1 KE *3 HABITS*",
                        "tone": "excited",
                        "min_duration": 4.2,
                        "voice": "हैप्पी न्यू ईयर! आज 1 जनवरी से बस यह 3 छोटी आदतें शुरू करो!",
                        "caption": ["Happy New Year! Aaj se", "bas yeh *3 chhoti*", "habits shuru karo!"],
                        "image_query": "new year morning sunrise",
                        "visual": {"type": "photo", "stat": "DAY 1 / 365", "note": "Chhoti shuruaat, bada fark"},
                    },
                    {
                        "kicker": "2027 CHECKLIST",
                        "headline": "PAY *YOURSELF* FIRST",
                        "tone": "curious",
                        "min_duration": 6.2,
                        "voice": "पहला, सैलरी आते ही सेविंग पहले निकालो! दूसरा, एक खर्च लीक ट्रैक करो! तीसरा, टिप्स से दूर रहो!",
                        "caption": ["1. Save *first* on payday", "2. Track 1 expense leak", "3. Ignore hype tips!"],
                        "image_query": "notebook coffee morning",
                        "visual": {"type": "photo", "bullets": ["Automate saving first", "Track 1 weekly leak"]},
                    },
                    {
                        "kicker": "THE BIZ TICKER",
                        "headline": "WIN *2027*!",
                        "tone": "friendly",
                        "min_duration": 4.2,
                        "voice": "रोज़ स्मार्ट रहने के लिए अभी The Biz Ticker को फॉलो करो और शेयर करो!",
                        "caption": ["Roz smart rehne ke liye", "*The Biz Ticker* follow", "aur share karo!"],
                        "image_query": "gold confetti celebration",
                        "visual": {"type": "outro", "cta": "Follow @thebizticker 🎆"},
                    },
                ],
            }
        if slot == "1600":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "female",
                "story_title": "2027 IPO Checklist: 2 Numbers to Check First (1 Jan 2027)",
                "story_link": "https://thebizticker.local/ipo-checklist-2027",
                "topic": "📊 2027 IPO GUIDE",
                "cover_badge": "📊 2027 IPOs",
                "source_line": "SEBI / NSE / BSE",
                "mood": "neutral",
                "sector": "ipo",
                "scenes": [
                    {
                        "kicker": "SPECIFIC LIST",
                        "headline": "2027 IPO *2 CHECKS*",
                        "tone": "urgent",
                        "min_duration": 4.2,
                        "voice": "2027 में किसी भी IPO में अप्लाई करने से पहले यह 2 नंबर देखो!",
                        "caption": ["2027 IPO apply se", "pehle bas yeh *2 numbers*", "zaroor dekho!"],
                        "image_query": "stock exchange building",
                        "visual": {"type": "photo", "stat": "2 NUMBERS", "note": "Zero guesswork checklist"},
                    },
                    {
                        "kicker": "SMART CHECK",
                        "headline": "OFS VS *FRESH* & P/E",
                        "tone": "curious",
                        "min_duration": 6.2,
                        "voice": "पहला, पैसा Fresh Issue से कंपनी में जा रहा है या OFS से बाहर? दूसरा, P/E rivals से सस्ता है?",
                        "caption": ["1. *Fresh Issue* vs OFS", "2. Peer *P/E* valuation", "fair hai ya mehnga?"],
                        "image_query": "financial data screen",
                        "visual": {"type": "photo", "bullets": ["Fresh Issue = growth cash", "Compare peer P/E ratio"]},
                    },
                    {
                        "kicker": "THE BIZ TICKER",
                        "headline": "SAVE FOR *2027*",
                        "tone": "friendly",
                        "min_duration": 4.2,
                        "voice": "आसान IPO अपडेट्स के लिए The Biz Ticker को फॉलो करो और शेयर करो!",
                        "caption": ["Aasaan IPO updates ke", "liye *The Biz Ticker*", "follow aur share karo!"],
                        "image_query": "gold confetti celebration",
                        "visual": {"type": "outro", "cta": "Follow @thebizticker 📊"},
                    },
                ],
            }
        if slot == "1700":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "male",
                "series": "PAISA SMART 2027",
                "story_title": "New Year Blueprint: First ₹1 Lakh in 2027 (1 Jan 2027)",
                "story_link": "https://thebizticker.local/first-lakh-2027",
                "topic": "💰 FIRST ₹1 LAKH IN 2027",
                "cover_badge": "💰 2027 GOAL",
                "cover_stat": "₹1,00,000",
                "cover_headline": "2027 KA *PEHLA LAKH*!",
                "cover_sub": "Simple monthly saving math for 12 months",
                "source_line": "The Biz Ticker · Simple saving math",
                "mood": "bullish",
                "sector": "economy",
                "share_to_feed": True,
                "first_comment": "2027 mein aapka target ₹1 Lakh hai ya ₹5 Lakh? Comment karo 👇",
                "caption": (
                    "2027 mein pehla ₹1 Lakh kaise banayein? Simple math! 💰\n\n"
                    "₹1,00,000 ÷ 12 months = ₹8,334/month (~₹278/day).\n"
                    "Separate account + payday auto-transfer = consistency bina willpower ke.\n\n"
                    "2027 target: ₹1 Lakh ya ₹5 Lakh? Comment karo 👇\n\n"
                    "Follow @thebizticker 📊 | Education only, not financial advice.\n"
                    "#FirstLakh #NewYear2027 #SavingGoals #PersonalFinanceIndia #TheBizTicker"
                ),
                "scenes": [
                    {
                        "kicker": "PERSONAL RUPEE BREAKDOWN",
                        "headline": "2027 MEIN *₹1 LAKH*",
                        "tone": "excited",
                        "min_duration": 4.2,
                        "voice": "2027 में अपना पहला 1 लाख रुपये कैसे बनाएं? आसान गणित देखो!",
                        "caption": ["2027 mein apna pehla", "*₹1 Lakh* kaise banayein?", "Simple math dekho!"],
                        "image_query": "indian rupee bundle",
                        "visual": {"type": "photo", "stat": "₹1,00,000", "note": "12-month simple breakdown"},
                    },
                    {
                        "kicker": "MONTHLY MATH",
                        "headline": "SIRF *₹278* ROZ",
                        "tone": "curious",
                        "min_duration": 4.8,
                        "voice": "1 लाख को 12 से बांटो! मतलब हर महीने 8334 रुपये, यानी रोज़ सिर्फ 278!",
                        "caption": ["₹8,334 every month =", "sirf *₹278* roz", "bina returns jode bhi!"],
                        "image_query": "piggy bank savings",
                        "visual": {"type": "photo", "stat": "₹278 / DAY", "note": "Principal-only math"},
                    },
                    {
                        "kicker": "AUTO SYSTEM",
                        "headline": "ALAG *ACCOUNT* RAKHO",
                        "tone": "excited",
                        "min_duration": 4.5,
                        "voice": "सैलरी आते ही एक अलग सेविंग अकाउंट में ऑटो-ट्रांसफर लगा दो! काम खत्म!",
                        "caption": ["Salary aate hi alag", "account mein *auto-transfer*", "laga do — sorted!"],
                        "image_query": "smartphone banking transfer",
                        "visual": {"type": "photo", "bullets": ["Separate goal account", "Auto-transfer on payday"]},
                    },
                    {
                        "kicker": "YOUR 2027 TARGET",
                        "headline": "₹1 LAKH YA *₹5 LAKH*?",
                        "tone": "friendly",
                        "min_duration": 4.5,
                        "voice": "आपका 2027 टारगेट क्या है? कमेंट करो और The Biz Ticker को फॉलो करो!",
                        "caption": ["2027 target ₹1 Lakh", "ya ₹5 Lakh? *The Biz*", "*Ticker* follow karo!"],
                        "image_query": "gold confetti celebration",
                        "visual": {"type": "outro", "cta": "Save & Follow @thebizticker 💰"},
                    },
                ],
            }
        if slot == "2030":
            return {
                "skip": False,
                "style": "newyear",
                "new_year": True,
                "lang": "hi",
                "voice": "male",
                "series": "NEW YEAR EXPLAINER",
                "story_title": "New Year Explainer: Why to Avoid FOMO Trading in 2027 (1 Jan 2027)",
                "story_link": "https://thebizticker.local/avoid-fomo-2027",
                "topic": "🧠 2027 INVESTOR MINDSET",
                "cover_badge": "🧠 2027 LESSON",
                "cover_stat": "NO FOMO",
                "cover_headline": "FOMO *TRADING* CHHODO!",
                "cover_sub": "Why calm plans beat viral stock tips",
                "source_line": "The Biz Ticker · Investor psychology",
                "mood": "neutral",
                "sector": "economy",
                "share_to_feed": True,
                "first_comment": "Aapko zyada loss kis wajah se hua — FOMO Entry ⚡ ya Late Exit ⏳? Comment karo 👇",
                "caption": (
                    "Wait — 2027 mein FOMO trading kyun chhodni chahiye? 🧠\n\n"
                    "Jab koi stock viral ho raha hota hai, smart money pehle hi position le chuka hota hai.\n"
                    "Top par buy karke emotional panic selling karne se capital khatam hota hai.\n\n"
                    "Zyada nuksan kisne diya — FOMO Entry ⚡ ya Late Exit ⏳? Comment karo 👇\n\n"
                    "Follow @thebizticker 📊 | Education only, not financial advice.\n"
                    "#FOMO #StockMarketIndia #NewYear2027 #InvestingMindset #TheBizTicker"
                ),
                "scenes": [
                    {
                        "kicker": "PATTERN INTERRUPT",
                        "headline": "2027 MEIN *FOMO* CHHODO",
                        "tone": "urgent",
                        "min_duration": 4.2,
                        "voice": "रुको! 2027 में वायरल स्टॉक टिप्स और FOMO ट्रेडिंग से क्यों बचना चाहिए?",
                        "caption": ["Ruko! 2027 mein viral", "tips aur *FOMO trading*", "se kyun bachna chahiye?"],
                        "image_query": "stock trader screen red",
                        "visual": {"type": "photo", "stat": "NO FOMO", "note": "Hype peak = highest risk"},
                    },
                    {
                        "kicker": "HOW TRAPS WORK",
                        "headline": "VIRAL HONE *PAR* LATE",
                        "tone": "curious",
                        "min_duration": 4.8,
                        "voice": "जब कोई शेयर हर जगह वायरल हो, अक्सर बड़ा मुनाफा पहले ही बन चुका होता है!",
                        "caption": ["Share viral hone tak", "bada move *pehle hi*", "ho chuka hota hai!"],
                        "image_query": "candlestick chart laptop",
                        "visual": {"type": "photo", "bullets": ["Hype draws late buyers", "Small dips trigger panic"]},
                    },
                    {
                        "kicker": "2027 RULE",
                        "headline": "PLAN *BANAO*, NOISE NAHI",
                        "tone": "excited",
                        "min_duration": 4.5,
                        "voice": "इस साल टिप्स के बजाय अपने बजट और रिस्क लिमिट पर टिके रहो!",
                        "caption": ["Is saal tips nahi,", "apne *plan* aur risk", "limit par tike raho!"],
                        "image_query": "calm desk workspace",
                        "visual": {"type": "photo", "stat": "PLAN > TIPS", "note": "Process protects capital"},
                    },
                    {
                        "kicker": "YOUR EXPERIENCE",
                        "headline": "FOMO YA *LATE EXIT*?",
                        "tone": "friendly",
                        "min_duration": 4.5,
                        "voice": "आपको ज्यादा नुकसान किससे हुआ? कमेंट करो और The Biz Ticker को फॉलो करो!",
                        "caption": ["FOMO entry ya late exit?", "Comment karo aur *The Biz*", "*Ticker* follow karo!"],
                        "image_query": "gold confetti celebration",
                        "visual": {"type": "outro", "cta": "Share & Follow @thebizticker 🧠"},
                    },
                ],
            }
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Autonomous Reel & Video Story runner for @thebizticker")
    ap.add_argument("--slot", required=True, choices=ALL_SLOTS)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--ignore-gap", action="store_true")
    args = ap.parse_args()

    bt_poster.load_secrets()
    if args.dry_run:
        bt_poster.ENV["SKIP_GIT_PUSH"] = "1"

    is_story = args.slot in STORY_SLOTS
    today_date = now_ist().date()

    # One-time guard: Christmas Eve Story only fires on Thu 24 Dec 2026
    if args.slot == "1300_xmas" and today_date != dt.date(2026, 12, 24) and not args.dry_run:
        print(json.dumps({"ok": True, "skipped": True, "reason": f"One-time 24 Dec 2026 Christmas Eve slot (today is {today_date})."}))
        return 0

    ctx = history_context(is_story=is_story)
    if not ctx["gap_ok"] and not args.dry_run and not args.ignore_gap:
        print(json.dumps({"ok": True, "skipped": True, "reason": "Within minimum post gap."}))
        return 0

    ny_spec = _ny_override_spec(args.slot, today_date)
    if ny_spec is not None:
        spec = ny_spec
    elif args.slot == "1300_xmas":
        spec = xmas_story_24dec()
    elif args.slot == "0900":
        if today_date == dt.date(2026, 12, 25):
            spec = xmas_reel_25dec()
        elif today_date == dt.date(2026, 12, 31):
            news = bt_poster.fetch_news("Sensex Nifty Indian stock market year end 2026 today", limit=25, hide_posted=True)
            spec = call_gemini(
                prompt_market_open(ctx, news.get("items", []))
                + "\nNEW YEAR'S EVE SPECIAL (31 DEC 2026): Frame this as '2026 ka aakhri trading day' — Sensex/Nifty snapshot + 1 biggest sector lesson of 2026, ending with '2026 mein market ne sabse bada sabak kya sikhaya?'"
            )
        else:
            news = bt_poster.fetch_news("Sensex Nifty Indian stock market opening today", limit=25, hide_posted=True)
            spec = call_gemini(prompt_market_open(ctx, news.get("items", [])))
    elif args.slot == "1100":
        news = bt_poster.fetch_news("India stock market business corporate results deal today", limit=25, hide_posted=True)
        spec = call_gemini(prompt_news_reel(ctx, news.get("items", [])))
    elif args.slot == "1300":
        news = bt_poster.fetch_news(
            "India company CEO appointed resigns revenue profit funding round acquisition product launch",
            limit=25,
            hide_posted=True,
        )
        spec = call_gemini(prompt_boardroom(ctx, news.get("items", [])))
    elif args.slot == "1300_vs":
        week_num = now_ist().isocalendar()[1]
        a, b_co, _ = VERSUS_PAIRS[(week_num - 1) % len(VERSUS_PAIRS)]
        news = bt_poster.fetch_news(f"{a} {b_co} revenue profit market share India", limit=25, hide_posted=False)
        spec = call_gemini(prompt_versus(ctx, news.get("items", [])))
    elif args.slot == "1700":
        spec = call_gemini(prompt_viral(ctx))
    elif args.slot == "1900":
        news = bt_poster.fetch_news("India IPO listing startup funding round today", limit=25, hide_posted=True)
        spec = call_gemini(prompt_ipo_startup(ctx, news.get("items", [])))
    elif args.slot == "2030":
        if ctx["explainer_today"] and not args.dry_run:
            print(json.dumps({"ok": True, "skipped": True, "reason": "Explainer already posted today."}))
            return 0
        news = bt_poster.fetch_news("India business IPO market economy company results", limit=25, hide_posted=True)
        spec = call_gemini(prompt_explainer(ctx, news.get("items", [])))
    elif args.slot == "1000":
        if today_date == dt.date(2026, 12, 25):
            spec = xmas_story_25dec()
        else:
            news = bt_poster.fetch_news("India business stock market breaking news today", limit=20, hide_posted=True)
            spec = call_gemini(prompt_video_story("1000", ctx, news.get("items", [])))
    else:  # 1600
        news = bt_poster.fetch_news("India IPO allotment listing SEBI DRHP RHP", limit=15, hide_posted=True)
        spec = call_gemini(prompt_video_story("1600", ctx, news.get("items", [])))

    if spec.get("skip"):
        print(json.dumps({"ok": True, "skipped": True, "reason": spec.get("reason", "Skipped")}))
        return 0

    # Enforce deterministic voice, Devanagari audio script, QA sanitization & language rules
    spec = _ensure_devanagari_voice(spec)
    spec = _qa_and_sanitize(spec, is_story=is_story)
    spec["lang"] = "hi"
    if is_story:
        spec["voice"] = "female"
        spec["is_story"] = True
    else:
        spec["voice"] = "male"
    if is_story and not spec.get("new_year"):
        spec["style"] = "story"

    today_file = now_ist().strftime("%Y-%m-%d")
    runs_dir = bt_poster.REPO_ROOT / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    spec_path = runs_dir / f"{args.slot}-{today_file}.json"
    spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False))

    if args.dry_run:
        r = bt_reel.render(spec, upload=False)
        print(json.dumps({"ok": True, "dry_run": True, "slot": args.slot, "spec": str(spec_path), "render": r}, indent=2, ensure_ascii=False))
        return 0

    r = bt_reel.render(spec, upload=True)
    if is_story:
        r["publish"] = bt_poster.publish_video_story(spec, r["video_url"])
    else:
        r["publish"] = bt_poster.publish_reel(spec, r["video_url"], r.get("cover_url"))
        fc = (r["publish"] or {}).get("first_comment") or {}
        if fc.get("error"):
            print(f"[warn] first_comment failed: {bt_poster.redact(str(fc['error']))}", file=sys.stderr, flush=True)
    print(bt_poster.redact(json.dumps(r, indent=2, ensure_ascii=False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
