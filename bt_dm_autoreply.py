#!/usr/bin/env python3
"""Automated Instagram Private Reply DM responder for @thebizticker.

Polls recent published Reels & Posts (last 7 days), checks for new comments,
and sends a creative custom DM with real tips from that post's spec + a Follow invite.

Note: Story-reply DMs require a live Instagram Messaging webhook endpoint
(GitHub Actions cron cannot poll Story replies via Graph API v24.0).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bt_poster as b  # noqa: E402

REPLIED_PATH = HERE / "data" / "dm_replied.json"
RUNS_DIR = HERE / "runs"


def _load_replied() -> set[str]:
    try:
        data = json.loads(REPLIED_PATH.read_text())
        return set(data if isinstance(data, list) else [])
    except Exception:
        return set()


def _save_replied(ids: set[str]) -> None:
    REPLIED_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REPLIED_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(sorted(ids)[-2000:], indent=2))
    tmp.replace(REPLIED_PATH)


def _find_spec_for_title(title: str) -> dict | None:
    if not title or not RUNS_DIR.exists():
        return None
    norm = b.normalize_title(title)
    for p in sorted(RUNS_DIR.glob("*.json"), reverse=True):
        try:
            d = json.loads(p.read_text())
            if b.normalize_title(d.get("story_title") or "") == norm:
                return d
        except Exception:
            continue
    return None


def _extract_tips(spec: dict | None, fallback_title: str) -> list[str]:
    if not spec:
        return [
            f"Topic recap: {fallback_title[:80]}",
            "Always verify numbers from official NSE/BSE/SEBI filings before investing.",
        ]
    tips: list[str] = []
    for sc in spec.get("scenes") or []:
        vis = sc.get("visual")
        if isinstance(vis, dict):
            for bullet in vis.get("bullets") or []:
                txt = str(bullet).strip()
                if txt and txt not in tips:
                    tips.append(txt)
            if vis.get("sub") and len(tips) < 3:
                txt = re.sub(r"\*+", "", str(vis["sub"])).strip()
                if txt and txt not in tips:
                    tips.append(txt)
        if len(tips) >= 3:
            break
    if not tips and spec.get("concept"):
        tips.append(f"Core concept: {spec['concept']}")
    if not tips:
        tips.append(f"Key takeaway from: {fallback_title[:70]}")
    return tips[:3]


def _craft_dm_message(comment_text: str, title: str, spec: dict | None) -> str:
    tips = _extract_tips(spec, title)
    tip_lines = "\n".join(f"• {t}" for t in tips)
    api_key = b.ENV.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if api_key:
        prompt = (
            "Write a short, warm, creative Instagram DM reply (max 420 chars, Hinglish, 1-2 emojis) "
            "from @thebizticker to a viewer who commented on our Reel.\n"
            f"Reel title: {title}\n"
            f"Viewer comment: {comment_text}\n"
            f"Real tips from this Reel:\n{tip_lines}\n"
            "Include 2 quick bonus/recap tips tailored to the Reel, acknowledge their comment briefly, "
            "and invite them warmly to follow @thebizticker for daily 30-sec money & market updates. "
            "No financial advice. Return plain text only."
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.65},
        }
        for model in ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash"):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.loads(r.read().decode("utf-8"))
                txt = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if 20 < len(txt) <= 950:
                    return txt
            except Exception:
                continue

    return (
        f"Hey! Thanks for commenting on our Reel — here are the quick takeaways:\n\n"
        f"{tip_lines}\n\n"
        f"Roz aise hi 30-sec market aur money rules ke liye @thebizticker ko follow kar lo 📊"
    )


def run() -> dict:
    b.load_secrets()
    tok = b.token()
    ig = b.ig_user()
    replied = _load_replied()
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)

    history = b.read_history()
    targets = []
    seen_media = set()
    for e in reversed(history):
        if e.get("status") != "published" or e.get("kind") not in ("reel", "feed"):
            continue
        mid = e.get("ig_media_id")
        if not mid or mid in seen_media:
            continue
        try:
            ts = dt.datetime.fromisoformat((e.get("at") or "").replace("Z", "+00:00"))
        except Exception:
            continue
        if ts < cutoff:
            continue
        seen_media.add(mid)
        targets.append(e)

    sent = 0
    errors: list[str] = []
    for post in targets[:15]:
        mid = post["ig_media_id"]
        title = post.get("title") or "The Biz Ticker Reel"
        spec = _find_spec_for_title(title)
        try:
            res = b.graph(
                f"{mid}/comments",
                "GET",
                {"fields": "id,text,username,timestamp", "limit": "50", "access_token": tok},
                retry=True,
            )
        except Exception as e:
            errors.append(b.redact(f"comments {mid}: {e}")[:160])
            continue

        for c in res.get("data") or []:
            cid = c.get("id")
            uname = (c.get("username") or "").lower()
            if not cid or cid in replied or uname == "thebizticker":
                continue
            dm_text = _craft_dm_message(c.get("text") or "", title, spec)
            try:
                b.graph(
                    f"{ig}/messages",
                    "POST",
                    {
                        "recipient": json.dumps({"comment_id": cid}),
                        "message": json.dumps({"text": dm_text}),
                        "access_token": tok,
                    },
                    retry=False,
                )
                replied.add(cid)
                sent += 1
                # Short public reply so others see active engagement
                try:
                    b.graph(
                        f"{cid}/replies",
                        "POST",
                        {"message": "Sent you the quick cheat sheet in DM! 📩", "access_token": tok},
                        retry=False,
                    )
                except Exception:
                    pass
            except Exception as e:
                errors.append(b.redact(f"dm {cid}: {e}")[:180])

    _save_replied(replied)
    return {"ok": True, "checked_posts": len(targets), "dms_sent": sent, "errors": errors[:5]}


if __name__ == "__main__":
    print(b.redact(json.dumps(run(), indent=2, ensure_ascii=False)))
