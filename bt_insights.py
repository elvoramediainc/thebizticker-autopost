#!/usr/bin/env python3
"""Weekly Instagram insights report for @thebizticker (read-only).

Writes:
  - insights_reports/<date> weekly report.md
  - data/insights-latest.json
  - data/insights-log.json
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bt_poster as b  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
REPORT_DIR = HERE / "insights_reports"
LATEST = HERE / "data/insights-latest.json"
LOG = HERE / "data/insights-log.json"
SLOTS = [
    (9, 0, "09:00 Feed"),
    (11, 0, "11:00 Viral Reel"),
    (12, 0, "12:00 Feed"),
    (14, 0, "14:00 Feed"),
    (17, 0, "17:00 Explainer Reel"),
    (19, 0, "19:00 News Reel"),
]
FEED_METRICS = "reach,views,saved,shares,total_interactions,profile_visits,follows"
REEL_METRICS = "reach,views,saved,shares,total_interactions,ig_reels_avg_watch_time"
TOK = ""


def G(path: str, q: dict) -> dict:
    try:
        return b.graph(path, "GET", {**q, "access_token": TOK}, retry=True)
    except Exception as e:
        return {"error": b.redact(str(e))[:200]}


def slot_of(dt_val: datetime) -> str:
    mins = dt_val.hour * 60 + dt_val.minute
    best = min(SLOTS, key=lambda s: abs(mins - (s[0] * 60 + s[1])))
    return best[2] if abs(mins - (best[0] * 60 + best[1])) <= 60 else f"{dt_val:%H:%M} manual"


def media_since(ig: str, since: datetime) -> list:
    out, q = [], {"fields": "id,caption,timestamp,like_count,comments_count,media_product_type,permalink", "limit": "50"}
    path = f"{ig}/media"
    for _ in range(6):
        r = G(path, q)
        for m in r.get("data", []):
            t = datetime.strptime(m["timestamp"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            if t < since:
                return out
            m["dt"] = t.astimezone(IST)
            out.append(m)
        after = r.get("paging", {}).get("cursors", {}).get("after")
        if not after or not r.get("paging", {}).get("next"):
            break
        q = {**q, "after": after}
    return out


def post_stats(m: dict) -> dict:
    reel = m.get("media_product_type") == "REELS"
    ins = G(f"{m['id']}/insights", {"metric": REEL_METRICS if reel else FEED_METRICS})
    if "error" in ins:
        ins = G(f"{m['id']}/insights", {"metric": "reach,views,saved,shares,total_interactions"})
    v = {d["name"]: (d.get("values") or [{}])[0].get("value") for d in ins.get("data", [])}
    cap = (m.get("caption") or "").strip()
    return {
        "when": m["dt"].strftime("%a %d %b %H:%M"),
        "slot": slot_of(m["dt"]),
        "type": "Reel" if reel else "Post",
        "hook": cap.split("\n")[0][:80],
        "permalink": m.get("permalink"),
        "reach": v.get("reach") or 0,
        "views": v.get("views") or 0,
        "likes": m.get("like_count") or 0,
        "comments": m.get("comments_count") or 0,
        "saves": v.get("saved") or 0,
        "shares": v.get("shares") or 0,
        "follows": v.get("follows"),
        "profile_visits": v.get("profile_visits"),
        "avg_watch_s": round((v.get("ig_reels_avg_watch_time") or 0) / 1000, 1) if reel else None,
    }


def account(ig: str, days: int) -> dict:
    now = int(time.time())
    q = {"metric_type": "total_value", "period": "day", "since": str(now - days * 86400), "until": str(now)}
    acc = {}
    for met in ["reach", "views", "profile_views", "accounts_engaged", "total_interactions", "website_clicks"]:
        r = G(f"{ig}/insights", {**q, "metric": met})
        acc[met] = (r.get("data") or [{}])[0].get("total_value", {}).get("value")
    r = G(f"{ig}/insights", {**q, "metric": "reach", "breakdown": "follow_type"})
    for br in ((r.get("data") or [{}])[0].get("total_value", {}).get("breakdowns") or [{}])[0].get("results", []):
        acc["reach_" + br["dimension_values"][0].lower()] = br["value"]
    return acc


def group(rows: list, key: str) -> list:
    g: dict = {}
    for r in rows:
        x = g.setdefault(r[key], {"posts": 0, "reach": 0, "views": 0, "saves": 0, "shares": 0, "comments": 0})
        x["posts"] += 1
        for k in ("reach", "views", "saves", "shares", "comments"):
            x[k] += r[k]
    return sorted([{key: k, **v, "avg_reach": round(v["reach"] / v["posts"], 1)} for k, v in g.items()], key=lambda z: -z["avg_reach"])


def weekly(days: int = 7) -> dict:
    global TOK
    b.load_secrets()
    TOK = b.token()
    ig = b.ig_user()
    now_ist = datetime.now(IST)
    prof = G(ig, {"fields": "followers_count,media_count"})
    rows = [post_stats(m) for m in media_since(ig, datetime.now(timezone.utc) - timedelta(days=days))]
    acc = account(ig, days)

    LOG.parent.mkdir(parents=True, exist_ok=True)
    log = json.loads(LOG.read_text()) if LOG.exists() else []
    prev = log[-1] if log else None
    followers = prof.get("followers_count")
    log.append({"date": now_ist.strftime("%Y-%m-%d"), "followers": followers, "reach": acc.get("reach")})
    LOG.write_text(json.dumps(log[-104:], indent=1))
    gained = (followers - prev["followers"]) if prev and followers is not None and prev.get("followers") is not None else None

    by_reach = sorted(rows, key=lambda r: (-r["reach"], -r["views"]))
    by_slot, by_type = group(rows, "slot"), group(rows, "type")
    reels = [r for r in rows if r["type"] == "Reel"]
    tot = {k: sum(r[k] for r in rows) for k in ("saves", "shares", "comments", "likes")}

    tips = []
    if by_reach:
        tips.append(f"Best post: \"{by_reach[0]['hook']}\" ({by_reach[0]['type']}, {by_reach[0]['slot']}), reach {by_reach[0]['reach']}. Make more like it.")
    if len(by_type) > 1:
        tips.append(f"{by_type[0]['type']}s reached most on average ({by_type[0]['avg_reach']} vs {by_type[-1]['avg_reach']} for {by_type[-1]['type']}s).")
    if by_slot:
        tips.append(f"Best time slot: {by_slot[0]['slot']} (avg reach {by_slot[0]['avg_reach']}); weakest: {by_slot[-1]['slot']} (avg reach {by_slot[-1]['avg_reach']}).")
    if reels:
        w = [r["avg_watch_s"] for r in reels if r["avg_watch_s"]]
        if w:
            tips.append(f"Reels: average watch time {sum(w)/len(w):.1f}s.")
    if tot["saves"] + tot["shares"] == 0:
        tips.append("No saves or shares this week: add save-worthy formats (Paisa Smart checklists, explainers).")

    summary = {
        "generated": now_ist.strftime("%Y-%m-%d %H:%M IST"),
        "days": days,
        "followers": followers,
        "followers_gained": gained,
        "account": acc,
        "totals": tot,
        "posts": len(rows),
        "best": by_reach[:3],
        "worst": by_reach[-3:] if len(by_reach) > 3 else [],
        "by_slot": by_slot,
        "by_type": by_type,
        "takeaways": tips,
    }
    LATEST.write_text(json.dumps(summary, indent=1, ensure_ascii=False))

    def n(x):
        return "–" if x is None else x

    md = [
        f"# The Biz Ticker – weekly insights ({(now_ist - timedelta(days=days)):%d %b} – {now_ist:%d %b %Y})",
        "",
        f"_Generated {summary['generated']}. Read-only report from the Instagram API._",
        "",
        "## Account",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Followers | {n(followers)} ({'+' if (gained or 0) >= 0 else ''}{n(gained)} vs last report) |",
        f"| Accounts reached | {n(acc.get('reach'))} (followers {n(acc.get('reach_follower'))}, non-followers {n(acc.get('reach_non_follower'))}) |",
        f"| Views | {n(acc.get('views'))} |",
        f"| Profile visits | {n(acc.get('profile_views'))} |",
        f"| Accounts engaged | {n(acc.get('accounts_engaged'))} |",
        f"| Interactions | {n(acc.get('total_interactions'))} |",
        f"| Saves / shares / comments | {tot['saves']} / {tot['shares']} / {tot['comments']} |",
        f"| Bio link taps | {n(acc.get('website_clicks'))} |",
        "",
        "## What to do next",
        "",
    ] + [f"- {t}" for t in tips] + [
        "",
        "## By time slot",
        "",
        "| Slot | Posts | Avg reach | Views | Saves | Shares |",
        "|---|---|---|---|---|---|",
    ] + [
        f"| {s['slot']} | {s['posts']} | {s['avg_reach']} | {s['views']} | {s['saves']} | {s['shares']} |" for s in by_slot
    ] + [
        "",
        "## Every post (best first)",
        "",
        "| When (IST) | Type | Hook | Reach | Views | Likes | Comments | Saves | Shares | Watch |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ] + [
        f"| {r['when']} | {r['type']} | [{r['hook'].replace('|', '/')}]({r['permalink']}) | {r['reach']} | {r['views']} | {r['likes']} | {r['comments']} | {r['saves']} | {r['shares']} | {str(r['avg_watch_s']) + 's' if r['avg_watch_s'] else ''} |"
        for r in by_reach
    ]
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rep = REPORT_DIR / f"{now_ist:%Y-%m-%d} weekly report.md"
    rep.write_text("\n".join(md) + "\n")
    return {"report": str(rep), "posts": len(rows), "followers": followers, "followers_gained": gained, "reach": acc.get("reach"), "takeaways": tips}


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] != "weekly":
        print(__doc__)
        sys.exit(2)
    d = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 7
    print(json.dumps(weekly(d), indent=1, ensure_ascii=False))
