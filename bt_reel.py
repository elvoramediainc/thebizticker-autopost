#!/usr/bin/env python3
"""The Biz Ticker – cloud Reel renderer & publisher (Playwright + ffmpeg + edge-tts + GitHub).

Commands:
  python3 bt_reel.py render SPEC.json [--no-upload]
  python3 bt_reel.py publish SPEC.json
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import edge_tts
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bt_images  # noqa: E402
import bt_poster as b  # noqa: E402

ENGINE = HERE / "reel_engine.html"
VIRAL_ENGINE = HERE / "viral_engine.html"
TIKO = HERE / "assets/tiko"
MUSIC = HERE / "assets/music"
MUSIC_LOG = HERE / "data/music-log.json"

MOOD_MUSIC = {
    "bullish": ["06_Motivational_Corporate", "02_Energetic_Workout", "01_Upbeat_Happy"],
    "bearish": ["07_Cinematic_Dramatic", "03_HipHop_Beats", "05_Electronic_EDM"],
    "neutral": ["03_HipHop_Beats", "09_Funk_Groovy", "05_Electronic_EDM"],
}
TIKO_BY_MOOD = {
    "bullish": "Tiko - Market up bullish posts.png",
    "bearish": "Tiko - Market down bearish posts.png",
    "neutral": "Tiko - Explainer and beginner guide posts.png",
}

EN_VOICE = "en-IN-NeerjaNeural"
HI_MALE_VOICE = "hi-IN-MadhurNeural"
HI_FEMALE_VOICE = "hi-IN-SwaraNeural"
HI_VOICE = HI_FEMALE_VOICE
GEMINI_MALE_VOICE = "Puck"
GEMINI_FEMALE_VOICE = "Aoede"

TONES = {
    "excited": {"rate": "+12%", "pitch": "+4Hz"},
    "serious": {"rate": "-4%", "pitch": "-3Hz"},
    "urgent": {"rate": "+8%", "pitch": "+0Hz"},
    "curious": {"rate": "+2%", "pitch": "+2Hz"},
    "calm": {"rate": "+0%", "pitch": "+0Hz"},
    "friendly": {"rate": "+6%", "pitch": "+3Hz"},
}
MOOD_TONE = {"bullish": "excited", "bearish": "serious", "neutral": "curious"}

ACRONYMS = ["AI", "IPO", "OTP", "RBI", "GDP", "UPI", "EV", "GST", "SEBI", "PIN", "CEO", "IT", "FD", "EMI", "NSE", "BSE"]
SPOKEN = {
    "AI": "Ae Eye",
    "OTP": "one time password",
    "RBI": "the Reserve Bank",
    "SEBI": "SEBI, the market regulator,",
    "GDP": "the economy's G D P",
    "EMI": "monthly loan instalment",
    "FD": "fixed deposit",
    "GST": "G S T",
    "UPI": "U P I",
}


def data_uri(p: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode()


def audio_seconds(p: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(p)],
        capture_output=True,
        text=True,
    ).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def pick_music(spec: dict) -> Path | None:
    if spec.get("music"):
        p = Path(spec["music"]).expanduser()
        return p if p.exists() else None
    if not MUSIC.exists():
        return None
    log = json.loads(MUSIC_LOG.read_text()) if MUSIC_LOG.exists() else []
    recent = set(log[-8:])
    folders = (
        ["04_LoFi_Chill", "10_Acoustic_Calm"]
        if spec.get("style") == "explainer"
        else ["01_Upbeat_Happy", "09_Funk_Groovy"]
        if spec.get("style") == "viral"
        else MOOD_MUSIC.get(spec.get("mood", "neutral"), MOOD_MUSIC["neutral"])
    )
    tracks = [t for f in folders for t in sorted((MUSIC / f).glob("*.mp3"))]
    fresh = [t for t in tracks if str(t) not in recent] or tracks
    if not fresh:
        return None
    h = int(hashlib.md5((spec.get("topic", "") + time.strftime("%Y-%m-%d")).encode()).hexdigest(), 16)
    return fresh[h % len(fresh)]


def speakable(line: str) -> str:
    line = re.sub(r"@thebizticker\b", "The Biz Ticker", line, flags=re.I)
    line = re.sub(r"@([A-Za-z0-9_.]+)", r"\1", line)
    for a in ACRONYMS:
        line = re.sub(r"\b" + r"\.\s*".join(list(a)) + r"\.(?!\.)(?=\s+[a-z])", a, line)
        line = re.sub(r"\b" + r"\.\s*".join(list(a)) + r"(?=\.)", a, line)
        line = re.sub(r"\b" + r"\s+".join(list(a)) + r"\b", a, line)
    for a, said in SPOKEN.items():
        line = re.sub(rf"\b{a}s\b", said + "s", line)
        line = re.sub(rf"\b{a}\b", said, line)
    line = re.sub(r"\bthe the\b", "the", line, flags=re.I)
    line = re.sub(r"\b([Aa])n (?=one time|monthly|fixed)", r"\1 ", line)
    line = re.sub(r"(?<=\d),(?=\d)", "", line)
    line = re.sub(r"(?<=\d)-(?=\d)", " to ", line)
    return line


def hindi_clean(line: str) -> str:
    line = re.sub(r"@thebizticker\b", "The Biz Ticker", line, flags=re.I)
    line = re.sub(r"@([A-Za-z0-9_.]+)", r"\1", line)
    line = re.sub(r"(?<=\d),(?=\d)", "", line)
    return re.sub(r"(?<=\d)-(?=\d)", " से ", line)


async def _tts_save(text: str, voice: str, rate: str, pitch: str, out_path: Path) -> list[float]:
    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
    word_times: list[float] = []
    with open(out_path, "wb") as fp:
        async for chunk in comm.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                fp.write(chunk["data"])
            elif ctype == "WordBoundary":
                word_times.append(round(chunk["offset"] / 10_000_000.0, 3))
    return word_times


_LAST_GEMINI_TTS_TS = 0.0
_DEAD_TTS_MODELS: set[str] = set()


def _gemini_tts_save(text: str, voice_name: str, tone_key: str, out_path: Path) -> None:
    global _LAST_GEMINI_TTS_TS
    api_key = b.ENV.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not set")
    gender = "female" if voice_name == GEMINI_FEMALE_VOICE else "male"
    if tone_key in ("excited", "urgent"):
        style = (
            f"Speak in a natural, energetic, expressive young Indian {gender} Hindi YouTuber voice with punchy pacing:"
        )
    elif tone_key in ("serious", "calm"):
        style = f"Speak in a crisp, clear, expressive young Indian {gender} Hindi creator voice:"
    else:
        style = f"Speak in a warm, lively, expressive young Indian {gender} Hindi creator voice:"
    tts_models = [
        "gemini-2.5-flash-preview-tts",
        "gemini-3.8-flash-tts",
        "gemini-3.8-flash-lite-tts",
        "gemini-3.1-flash-tts-preview",
        "gemini-2.5-pro-preview-tts",
    ]
    last_err = None
    for model in tts_models:
        if model in _DEAD_TTS_MODELS:
            continue
        prompt_text = text if model.startswith("gemini-3.8-") else f"{style} {text}"
        payload = {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {
                "temperature": 0.75,
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}},
            },
        }
        body = json.dumps(payload).encode("utf-8")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        for attempt in range(2):
            elapsed = time.time() - _LAST_GEMINI_TTS_TS
            if _LAST_GEMINI_TTS_TS > 0 and elapsed < 6.2:
                time.sleep(6.2 - elapsed)
            _LAST_GEMINI_TTS_TS = time.time()
            req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    res = json.loads(r.read().decode("utf-8"))
                part = res["candidates"][0]["content"]["parts"][0]["inlineData"]
                pcm = base64.b64decode(part["data"])
                mime = part.get("mimeType", "audio/L16;rate=24000")
                m = re.search(r"rate=(\d+)", mime)
                sr = m.group(1) if m else "24000"
                subprocess.run(
                    ["ffmpeg", "-y", "-f", "s16le", "-ar", sr, "-ac", "1", "-i", "pipe:0", "-c:a", "libmp3lame", "-q:a", "2", str(out_path)],
                    input=pcm,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                return
            except urllib.error.HTTPError as e:
                last_err = b.redact(f"{model} HTTP {e.code}")
                if e.code == 429:
                    if attempt == 0 and model == tts_models[0]:
                        print(f"[gemini_tts] {last_err} (rate limit) — waiting 6s...", file=sys.stderr, flush=True)
                        time.sleep(6)
                        continue
                    _DEAD_TTS_MODELS.add(model)
                    print(f"[gemini_tts] {last_err} — skipping...", file=sys.stderr, flush=True)
                    break
                if e.code == 404:
                    _DEAD_TTS_MODELS.add(model)
                    print(f"[gemini_tts] {last_err} — trying next TTS model...", file=sys.stderr, flush=True)
                    break
                if e.code in (500, 502, 503, 504):
                    print(f"[gemini_tts] {last_err} — trying next TTS model...", file=sys.stderr, flush=True)
                    break
                raise RuntimeError(f"Gemini TTS failed: {last_err}")
            except (urllib.error.URLError, TimeoutError, KeyError, IndexError) as e:
                last_err = b.redact(f"{model}: {e}")
                if attempt == 0:
                    print(f"[gemini_tts] {last_err} — retrying in 2s...", file=sys.stderr, flush=True)
                    time.sleep(2)
                    continue
                break
    raise RuntimeError(f"Gemini TTS failed: {last_err}")


HI_TONES = {
    "excited": {"rate": "+10%", "pitch": "+4Hz"},
    "urgent": {"rate": "+10%", "pitch": "+3Hz"},
    "curious": {"rate": "+8%", "pitch": "+2Hz"},
    "friendly": {"rate": "+8%", "pitch": "+3Hz"},
    "serious": {"rate": "+4%", "pitch": "+0Hz"},
    "calm": {"rate": "+5%", "pitch": "+1Hz"},
}


def make_voices(spec: dict, out_dir: Path) -> list[dict]:
    hindi = spec.get("lang", "hi") == "hi"
    req_voice = str(spec.get("voice") or "").lower()
    is_female = req_voice in ("swara", "female", "aoede", "kore", HI_FEMALE_VOICE.lower()) or (
        not req_voice and spec.get("style") == "story"
    )
    edge_voice = (HI_FEMALE_VOICE if is_female else HI_MALE_VOICE) if hindi else EN_VOICE
    gemini_voice = GEMINI_FEMALE_VOICE if is_female else GEMINI_MALE_VOICE
    spec["voice_used"] = f"gemini:{gemini_voice}" if hindi else edge_voice
    gemini_tts_ok = hindi
    clips, t = [], 0.0
    for i, sc in enumerate(spec["scenes"]):
        line = (sc.get("voice") or "").strip()
        if line:
            print(f"[make_voices] scene {i + 1}/{len(spec['scenes'])}...", file=sys.stderr, flush=True)
            vis = sc.get("visual")
            vis_type = vis.get("type") if isinstance(vis, dict) else str(vis or "")
            default = "friendly" if vis_type in ("outro", "question", "follow") else ("excited" if hindi else MOOD_TONE.get(spec.get("mood", "neutral"), "calm"))
            tone_key = sc.get("tone") or default
            text = hindi_clean(line) if hindi else speakable(line)
            f = out_dir / f"voice-{i + 1}.mp3"
            word_times: list[float] = []
            used_gemini = False
            if gemini_tts_ok:
                try:
                    _gemini_tts_save(text, gemini_voice, tone_key, f)
                    used_gemini = True
                except Exception as e:
                    if "429" in str(e):
                        print(f"[make_voices] Gemini TTS hit 429 ({e}); waiting 65s for RPM reset and retrying {gemini_voice}...", file=sys.stderr, flush=True)
                        _DEAD_TTS_MODELS.clear()
                        time.sleep(65)
                        try:
                            _gemini_tts_save(text, gemini_voice, tone_key, f)
                            used_gemini = True
                        except Exception as e2:
                            print(f"[make_voices] Gemini TTS still 429 after 65s ({e2}); falling back to {edge_voice} so post still publishes.", file=sys.stderr, flush=True)
                            gemini_tts_ok = False
                            spec["voice_used"] = edge_voice
                    else:
                        print(f"[make_voices] Gemini TTS error ({e}); falling back to {edge_voice}.", file=sys.stderr, flush=True)
            if not used_gemini:
                if hindi:
                    ht = HI_TONES.get(tone_key, HI_TONES["excited"])
                    rate, pitch = ht["rate"], ht["pitch"]
                else:
                    tone = TONES.get(tone_key, TONES["calm"])
                    rate, pitch = tone["rate"], tone["pitch"]
                word_times = asyncio.run(_tts_save(text, edge_voice, rate, pitch, f))
            secs = audio_seconds(f)
            sc["voice_at"], sc["voice_dur"] = 0.25, round(secs, 2)
            if word_times:
                sc["word_times"] = word_times
            tail = 0.35
            sc["duration"] = round(max(sc.get("min_duration", 2.8), 0.25 + secs + tail), 2)
            clips.append({"file": str(f), "start": round(t + 0.25, 3)})
        t += sc.get("duration", 3.6)
    return clips


def build_html(spec: dict, out_dir: Path) -> Path:
    mood = spec.get("mood", "neutral")
    s = dict(spec)
    s["tiko"] = data_uri(TIKO / TIKO_BY_MOOD.get(mood, TIKO_BY_MOOD["neutral"]))
    s["tiko_outro"] = data_uri(TIKO / "Tiko - Welcome and daily news intro posts.png")

    def embed(v):
        if isinstance(v, dict):
            if v.get("logo_url") and not v.get("logo"):
                v["logo"] = b.url_data_uri(v["logo_url"]) or ""
            if v.get("image_query") and not v.get("image"):
                v["image"] = bt_images.fetch_image_data_uri(v["image_query"]) or ""
            for x in v.values():
                embed(x)

    for sc in s.get("scenes", []):
        if isinstance(sc.get("caption"), str):
            sc["caption"] = [sc["caption"]]
        elif not isinstance(sc.get("caption"), list):
            sc["caption"] = []
        if isinstance(sc.get("visual"), str):
            sc["visual"] = {"type": "text", "sub": sc["visual"]}
        if sc.get("image_query") and not sc.get("image"):
            sc["image"] = bt_images.fetch_image_data_uri(sc["image_query"]) or ""
        embed(sc.get("visual") or {})
    pal = b.make_palette({"mood": mood, "sector": spec.get("sector"), "brand_color": spec.get("brand_color")})
    s["theme"] = {
        "bg": pal["ground"],
        "brand": pal["brand"],
        "muted": pal["muted"],
        "pilltext": pal["pillText"],
        "accent": b.mix(pal["brand"], "#000000", 0.25),
    }
    logo = HERE / "assets/bt-logo.png"
    if logo.exists():
        s["bt_logo"] = data_uri(logo)
    safe_json = json.dumps(s, ensure_ascii=False).replace("</", "<\\/")
    html = (VIRAL_ENGINE if spec.get("style") == "viral" else ENGINE).read_text().replace("/*SPEC*/{}", safe_json)
    p = out_dir / "reel.html"
    p.write_text(html)
    return p


def render_video(page_path: Path, mp4_path: Path, cover_path: Path, cover_t: float, voices: list[dict], track: Path | None, music_vol: float) -> float:
    video_only = mp4_path.with_name("video_only.mp4")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
        page.goto(f"file://{page_path}", wait_until="load")
        total = float(page.evaluate("window.ready()"))
        fps = 24 if total > 45 else 30
        page.evaluate(f"window.render({cover_t})")
        page.screenshot(path=str(cover_path), type="jpeg", quality=92)

        total_frames = max(1, int(round(total * fps)))
        print(f"[render_video] {total:.1f}s @ {fps}fps = {total_frames} frames", file=sys.stderr, flush=True)
        ff_cmd = [
            "ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(fps), "-i", "-",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "22", "-r", str(fps), str(video_only),
        ]
        proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        assert proc.stdin is not None
        for f_idx in range(total_frames):
            t = f_idx / fps
            page.evaluate(f"window.render({t:.4f})")
            jpg = page.screenshot(type="jpeg", quality=82)
            proc.stdin.write(jpg)
            if (f_idx + 1) % 200 == 0 or f_idx + 1 == total_frames:
                print(f"[render_video] {f_idx + 1}/{total_frames} frames", file=sys.stderr, flush=True)
        proc.stdin.close()
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        if proc.wait() != 0:
            raise RuntimeError(f"ffmpeg video encode failed: {stderr[-400:]}")
        browser.close()

    # Mix voice clips + optional background music
    inputs = ["-i", str(video_only)]
    filters = []
    audio_labels = []
    idx = 1

    for c in voices:
        inputs += ["-i", c["file"]]
        delay_ms = int(round(c["start"] * 1000))
        lbl = f"v{idx}"
        filters.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms},volume=1.65[{lbl}]")
        audio_labels.append(f"[{lbl}]")
        idx += 1

    if track and track.exists():
        inputs += ["-stream_loop", "-1", "-i", str(track)]
        lbl = f"m{idx}"
        fade_out_start = max(0.0, total - 1.5)
        filters.append(
            f"[{idx}:a]atrim=start=12:duration={total + 1:.2f},asetpts=PTS-STARTPTS,"
            f"volume={music_vol},afade=t=out:st={fade_out_start:.2f}:d=1.5[{lbl}]"
        )
        audio_labels.append(f"[{lbl}]")
        idx += 1

    if audio_labels:
        mix_in = "".join(audio_labels)
        filters.append(f"{mix_in}amix=inputs={len(audio_labels)}:duration=longest:dropout_transition=0:normalize=0,atrim=duration={total:.2f}[aout]")
        cmd = [
            "ffmpeg", "-y", *inputs, "-filter_complex", ";".join(filters),
            "-map", "0:v", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-shortest", "-movflags", "+faststart", str(mp4_path),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    else:
        subprocess.run(["ffmpeg", "-y", "-i", str(video_only), "-c:v", "copy", "-movflags", "+faststart", str(mp4_path)], check=True)

    video_only.unlink(missing_ok=True)
    return total


def render(spec: dict, upload: bool = True) -> dict:
    scenes = spec.get("scenes") or []
    style = spec.get("style")
    viral = style == "viral"
    is_story = style == "story"
    min_sc, max_sc, max_s = (3, 5, 25) if is_story else (4, 16, 90) if viral else (4, 10, 90)
    if not min_sc <= len(scenes) <= max_sc:
        raise RuntimeError(f"Needs {min_sc}-{max_sc} scenes (got {len(scenes)})")

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    slug = f"{stamp}-{'story' if is_story else 'reel'}-{b.slugify(spec.get('story_title') or spec.get('topic') or 'reel')}"
    out_dir = b.OUTPUT_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    voices = make_voices(spec, out_dir)
    dur = sum(sc.get("duration", 3.6) for sc in scenes)
    if dur > max_s and voices:
        tempo = min(1.35, max(1.05, dur / (max_s - 1.0)))
        print(f"[render] Total {dur:.1f}s > {max_s}s — speeding up voiceover by {tempo:.2f}x", file=sys.stderr, flush=True)
        clip_by_idx = {}
        for c in voices:
            p = Path(c["file"])
            fast_p = p.with_name(p.stem + "-fast.mp3")
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(p), "-filter:a", f"atempo={tempo:.3f}", "-c:a", "libmp3lame", "-q:a", "2", str(fast_p)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            fast_p.replace(p)
            idx_num = int(p.stem.split("-")[1]) - 1
            clip_by_idx[idx_num] = str(p)
        t = 0.0
        new_clips = []
        for i, sc in enumerate(scenes):
            if i in clip_by_idx:
                secs = audio_seconds(Path(clip_by_idx[i]))
                sc["voice_dur"] = round(secs, 2)
                if sc.get("word_times"):
                    sc["word_times"] = [round(wt / tempo, 3) for wt in sc["word_times"]]
                sc["duration"] = round(max(2.0, 0.25 + secs + 0.3), 2)
                new_clips.append({"file": clip_by_idx[i], "start": round(t + 0.25, 3)})
            t += sc.get("duration", 3.6)
        voices = new_clips
        dur = sum(sc.get("duration", 3.6) for sc in scenes)
    if dur > max_s:
        raise RuntimeError(f"With voice the video is {dur:.1f}s – keep under {max_s}s")
    if dur < 10:
        raise RuntimeError(f"Video length {dur:.1f}s – keep 10-{max_s}s")

    page = build_html(spec, out_dir)
    mp4, cover = out_dir / "reel.mp4", out_dir / "cover.jpg"
    cover_t = float(spec.get("cover_time", min(2.2, scenes[0].get("duration", 3.6) - 0.4)))
    track = pick_music(spec)
    music_vol = float(spec.get("music_volume", 0.16 if voices else 0.6))

    render_video(page, mp4, cover, cover_t, voices, track, music_vol)

    out = {
        "ok": True,
        "video": str(mp4),
        "cover": str(cover),
        "seconds": round(dur, 1),
        "music": track.name if track else None,
        "voice": spec.get("voice_used"),
        "size_mb": round(mp4.stat().st_size / 1e6, 2),
    }

    if upload:
        v_up = b.upload_github_file(mp4, slug, "reel.mp4")
        c_up = b.upload_github_file(cover, slug, "cover.jpg")
        out["video_url"] = v_up["secure_url"]
        out["cover_url"] = c_up["secure_url"]

    if track:
        MUSIC_LOG.parent.mkdir(parents=True, exist_ok=True)
        log = json.loads(MUSIC_LOG.read_text()) if MUSIC_LOG.exists() else []
        MUSIC_LOG.write_text(json.dumps((log + [str(track)])[-40:], indent=1))
    return out


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[1] not in ("render", "publish"):
        print(__doc__)
        sys.exit(2)
    b.load_secrets()
    spec = json.loads(Path(sys.argv[2]).read_text())
    if sys.argv[1] == "render":
        print(json.dumps(render(spec, upload="--no-upload" not in sys.argv), indent=1, ensure_ascii=False))
    else:
        r = render(spec, upload=True)
        r["publish"] = b.publish_reel(spec, r["video_url"], r.get("cover_url"))
        print(json.dumps(r, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
