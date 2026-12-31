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
CHRISTMAS_ENGINE = HERE / "christmas_engine.html"
NEWYEAR_ENGINE = HERE / "newyear_engine.html"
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
_LOCKED_TTS_MODEL: str | None = None
_DEAD_TTS_MODELS: set[str] = set()
GEMINI_TTS_MODELS = [
    "gemini-2.5-flash-preview-tts",
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-pro-preview-tts",
]


def _extract_retry_delay(err_body: str, fallback: float) -> float:
    """Parse Gemini HTTP 429 RetryInfo / 'retry in Xs' delay if present."""
    try:
        m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', err_body)
        if m:
            return min(95.0, max(5.0, float(m.group(1)) + 3.0))
        m = re.search(r"retry in (\d+(?:\.\d+)?)s", err_body, re.I)
        if m:
            return min(95.0, max(5.0, float(m.group(1)) + 3.0))
    except Exception:
        pass
    return fallback


def _gemini_tts_request(text: str, voice_name: str, tone_key: str) -> tuple[bytes, int, str]:
    """Call Gemini TTS once and return (pcm_bytes, sample_rate, used_model) using a locked model."""
    global _LAST_GEMINI_TTS_TS, _LOCKED_TTS_MODEL
    api_key = b.ENV.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not set")
    gender = "female" if voice_name == GEMINI_FEMALE_VOICE else "male"
    if tone_key == "batch":
        style = f"Natural Indian {gender} Hindi voice:"
    elif tone_key in ("excited", "urgent"):
        style = f"Energetic Indian {gender} Hindi voice:"
    elif tone_key in ("serious", "calm"):
        style = f"Steady Indian {gender} Hindi voice:"
    else:
        style = f"Natural Indian {gender} Hindi voice:"

    candidate_models = (
        [_LOCKED_TTS_MODEL]
        if _LOCKED_TTS_MODEL
        else [m for m in GEMINI_TTS_MODELS if m not in _DEAD_TTS_MODELS]
    )
    if not candidate_models:
        raise RuntimeError("No available Gemini TTS models left")

    last_err = None
    for model in candidate_models:
        prompt_text = text if model.startswith("gemini-3.8-") else f"{style} {text}"
        payload = {
            "contents": [{"parts": [{"text": prompt_text}]}],
            "generationConfig": {
                "temperature": 0.6,
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}},
            },
        }
        body = json.dumps(payload).encode("utf-8")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        for attempt in range(4):
            elapsed = time.time() - _LAST_GEMINI_TTS_TS
            # Free-tier Gemini TTS allows ~3 RPM; keep safe spacing between separate calls.
            if _LAST_GEMINI_TTS_TS > 0 and elapsed < 21.0:
                time.sleep(21.0 - elapsed)
            _LAST_GEMINI_TTS_TS = time.time()
            req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    res = json.loads(r.read().decode("utf-8"))
                part = res["candidates"][0]["content"]["parts"][0]["inlineData"]
                pcm = base64.b64decode(part["data"])
                mime = part.get("mimeType", "audio/L16;rate=24000")
                m = re.search(r"rate=(\d+)", mime)
                sr = int(m.group(1)) if m else 24000
                _LOCKED_TTS_MODEL = model
                return pcm, sr, model
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", "replace")
                except Exception:
                    pass
                last_err = b.redact(f"{model} HTTP {e.code}")
                if e.code == 404 and _LOCKED_TTS_MODEL is None:
                    _DEAD_TTS_MODELS.add(model)
                    print(f"[gemini_tts] {last_err} — model unavailable, probing next...", file=sys.stderr, flush=True)
                    break
                if e.code == 429:
                    if re.search(r"PerDay|per\s*day|GenerateRequestsPerDay", err_body, re.I):
                        raise RuntimeError(
                            f"Gemini TTS daily quota exhausted on {model} (voice {voice_name}). "
                            "Wait for quota reset or enable billing on the Gemini API key."
                        )
                    if attempt < 3:
                        default_wait = (25.0, 62.0, 75.0)[attempt]
                        wait = _extract_retry_delay(err_body, default_wait)
                        print(f"[gemini_tts] {last_err} (rate limit) — waiting {wait:.0f}s to keep locked voice {voice_name}...", file=sys.stderr, flush=True)
                        time.sleep(wait)
                        continue
                    raise RuntimeError(f"Gemini TTS rate-limited on locked voice {voice_name}: {last_err}")
                if e.code in (500, 502, 503, 504):
                    if attempt < 3:
                        wait = 4 * (attempt + 1)
                        print(f"[gemini_tts] {last_err} — retrying {model} in {wait}s...", file=sys.stderr, flush=True)
                        time.sleep(wait)
                        continue
                    raise RuntimeError(f"Gemini TTS server error on locked voice {voice_name}: {last_err}")
                raise RuntimeError(f"Gemini TTS failed on locked voice {voice_name}: {last_err}")
            except (urllib.error.URLError, TimeoutError, KeyError, IndexError) as e:
                last_err = b.redact(f"{model}: {e}")
                if attempt < 3:
                    wait = 3 * (attempt + 1)
                    print(f"[gemini_tts] {last_err} — retrying {model} in {wait}s...", file=sys.stderr, flush=True)
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"Gemini TTS transient error on locked voice {voice_name}: {last_err}")
    raise RuntimeError(f"Gemini TTS failed on locked voice {voice_name}: {last_err}")


def _write_pcm_mp3(pcm: bytes, sr: int, out_path: Path) -> None:
    """Normalize raw s16le mono PCM to -16 LUFS and encode to MP3."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
            "-c:a", "libmp3lame", "-q:a", "2", str(out_path),
        ],
        input=pcm,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def _gemini_tts_save(text: str, voice_name: str, tone_key: str, out_path: Path) -> str:
    """Synthesize a single Hindi clip with locked Gemini voice & normalized loudness."""
    pcm, sr, model = _gemini_tts_request(text, voice_name, tone_key)
    _write_pcm_mp3(pcm, sr, out_path)
    return model


def _split_pcm_rms_valleys(pcm: bytes, sr: int, targets: list[float], total_dur: float) -> list[bytes]:
    """Guaranteed fallback: split s16le mono PCM at the quietest 20ms RMS valley near each target."""
    import array
    samples = array.array("h")
    samples.frombytes(pcm[: (len(pcm) // 2) * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    n_samples = len(samples)
    win = max(1, int(sr * 0.02))  # 20ms frame
    n_frames = max(1, n_samples // win)
    rms = []
    for f in range(n_frames):
        s0 = f * win
        s1 = s0 + win
        chunk = samples[s0:s1]
        acc = 0
        for v in chunk:
            acc += v * v
        rms.append(acc / len(chunk) if chunk else 0.0)
    # 3-frame moving average (~60ms) to pick genuine pauses instead of single zero-crossings
    smooth = [
        (rms[max(0, i - 1)] + rms[i] + rms[min(n_frames - 1, i + 1)]) / 3.0
        for i in range(n_frames)
    ]
    chosen: list[float] = []
    prev_t = 0.0
    n = len(targets) + 1
    for idx, tgt in enumerate(targets):
        remaining = n - 1 - idx
        lo_t = max(prev_t + 0.7, tgt - 2.2)
        hi_t = min(total_dur - 0.7 * remaining, tgt + 2.2)
        if lo_t >= hi_t:
            split_t = min(max(tgt, prev_t + 0.5), max(prev_t + 0.5, total_dur - 0.5 * remaining))
        else:
            lo_f = max(0, int(lo_t / 0.02))
            hi_f = min(n_frames - 1, int(hi_t / 0.02))
            best_f = min(range(lo_f, hi_f + 1), key=lambda f: smooth[f])
            split_t = (best_f + 0.5) * 0.02
        chosen.append(split_t)
        prev_t = split_t
    bounds = [0.0] + chosen + [total_dur]
    chunks = []
    for i in range(n):
        s0 = max(0, min(n_samples, int(round(bounds[i] * sr))))
        s1 = max(s0, min(n_samples, int(round(bounds[i + 1] * sr))))
        chunks.append(pcm[s0 * 2 : s1 * 2])
    return chunks


def _split_pcm_at_silences(pcm: bytes, sr: int, texts: list[str]) -> list[bytes] | None:
    """Split a single multi-scene s16le mono PCM recording into len(texts) clips at pauses."""
    n = len(texts)
    if n <= 1:
        return [pcm]
    bytes_per_sec = sr * 2
    total_dur = len(pcm) / float(bytes_per_sec)
    if total_dur < n * 1.0:
        print(f"[split_pcm] audio too short ({total_dur:.2f}s for {n} scenes)", file=sys.stderr, flush=True)
        return None
    weights = [max(1, len(t.strip())) for t in texts]
    total_w = float(sum(weights))
    targets = []
    acc = 0.0
    for w in weights[:-1]:
        acc += w
        targets.append(total_dur * (acc / total_w))

    # Stage 1: ffmpeg silencedetect (strict -> softer)
    for noise_db, min_d in [(-34, 0.45), (-32, 0.35), (-30, 0.25), (-26, 0.20), (-22, 0.14)]:
        try:
            res = subprocess.run(
                [
                    "ffmpeg", "-f", "s16le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
                    "-af", f"silencedetect=noise={noise_db}dB:d={min_d}", "-f", "null", "-",
                ],
                input=pcm,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            log = res.stderr.decode("utf-8", "replace")
        except FileNotFoundError:
            break
        starts = [float(x) for x in re.findall(r"silence_start:\s*([0-9.]+)", log)]
        ends = [float(x) for x in re.findall(r"silence_end:\s*([0-9.]+)", log)]
        mids = []
        for s_t, e_t in zip(starts, ends):
            if s_t > 0.35 and e_t < total_dur - 0.35:
                mids.append((s_t + e_t) / 2.0)
        if len(mids) < n - 1:
            continue

        # Dynamic programming: choose strictly increasing n-1 silence midpoints matching expected char positions.
        k = n - 1
        m_cnt = len(mids)
        INF = 1e18
        dp = [[INF] * m_cnt for _ in range(k)]
        prev = [[-1] * m_cnt for _ in range(k)]
        for j in range(m_cnt):
            dp[0][j] = abs(mids[j] - targets[0])
        for i in range(1, k):
            best_cost, best_idx = INF, -1
            for j in range(m_cnt):
                if j >= i and dp[i - 1][j - 1] < best_cost:
                    best_cost = dp[i - 1][j - 1]
                    best_idx = j - 1
                if best_idx >= 0 and mids[j] - mids[best_idx] >= 0.7:
                    dp[i][j] = best_cost + abs(mids[j] - targets[i])
                    prev[i][j] = best_idx
        last_j = min(range(m_cnt), key=lambda j: dp[k - 1][j])
        if dp[k - 1][last_j] >= INF:
            continue
        chosen = []
        cur = last_j
        for i in range(k - 1, -1, -1):
            chosen.append(mids[cur])
            cur = prev[i][cur]
        chosen.reverse()

        bounds = [0.0] + chosen + [total_dur]
        chunks = []
        ok = True
        for i in range(n):
            seg_dur = bounds[i + 1] - bounds[i]
            exp_dur = total_dur * (weights[i] / total_w)
            if seg_dur < 0.7 or seg_dur > max(18.0, exp_dur * 3.0 + 4.0):
                ok = False
                break
            b0 = int(round(bounds[i] * sr)) * 2
            b1 = int(round(bounds[i + 1] * sr)) * 2
            chunks.append(pcm[b0:b1])
        if ok:
            print(f"[split_pcm] silencedetect ({noise_db}dB, {min_d}s) split {total_dur:.1f}s into {n} scenes", file=sys.stderr, flush=True)
            return chunks

    # Stage 2: Guaranteed RMS energy-valley split so we NEVER throw away a valid 1-call recording
    # and never burn extra Gemini TTS quota with per-scene fallback calls.
    print(f"[split_pcm] silencedetect gaps unclear for {total_dur:.1f}s / {n} scenes — using RMS energy-valley split", file=sys.stderr, flush=True)
    return _split_pcm_rms_valleys(pcm, sr, targets, total_dur)


HI_TONES = {
    "excited": {"rate": "+10%", "pitch": "+4Hz"},
    "urgent": {"rate": "+10%", "pitch": "+3Hz"},
    "curious": {"rate": "+8%", "pitch": "+2Hz"},
    "friendly": {"rate": "+8%", "pitch": "+3Hz"},
    "serious": {"rate": "+4%", "pitch": "+0Hz"},
    "calm": {"rate": "+5%", "pitch": "+1Hz"},
}


def make_voices(spec: dict, out_dir: Path) -> list[dict]:
    """Generate voiceovers with locked Gemini voices: Male=Puck, Female=Aoede (never fall back to robotic Edge TTS)."""
    global _LOCKED_TTS_MODEL
    _LOCKED_TTS_MODEL = None
    hindi = spec.get("lang", "hi") == "hi"
    req_voice = str(spec.get("voice") or "").lower()
    is_female = req_voice in ("swara", "female", "aoede", "kore", HI_FEMALE_VOICE.lower()) or (
        not req_voice and spec.get("style") == "story"
    )
    gemini_voice = GEMINI_FEMALE_VOICE if is_female else GEMINI_MALE_VOICE
    spec["voice_used"] = f"gemini:{gemini_voice}" if hindi else EN_VOICE

    # For Hindi, synthesize ALL scenes in ONE Gemini TTS request first to avoid 3-RPM free-tier 429s
    # and guarantee identical voice/timbre across every single scene.
    voiced_indices = [i for i, sc in enumerate(spec["scenes"]) if (sc.get("voice") or "").strip()]
    batched_pcm: dict[int, tuple[bytes, int]] = {}
    if hindi and len(voiced_indices) > 1:
        texts = [hindi_clean((spec["scenes"][i].get("voice") or "").strip()) for i in voiced_indices]
        joined = "\n\n".join(texts)
        total_words = sum(len(t.split()) for t in texts)
        max_expected_s = max(14.0, total_words * 0.72 + len(voiced_indices) * 2.2)
        print(f"[make_voices] batching {len(voiced_indices)} scenes ({total_words}w, cap {max_expected_s:.0f}s) in 1 call ({spec['voice_used']})...", file=sys.stderr, flush=True)
        pcm, sr, used_model = _gemini_tts_request(joined, gemini_voice, "batch")
        audio_dur = len(pcm) / float(sr * 2)
        if audio_dur > max_expected_s:
            print(f"[make_voices] WARNING: Gemini TTS returned bloated audio ({audio_dur:.1f}s > {max_expected_s:.1f}s for {total_words} words) — retrying once...", file=sys.stderr, flush=True)
            pcm, sr, used_model = _gemini_tts_request(joined, gemini_voice, "batch")
            audio_dur = len(pcm) / float(sr * 2)
        spec["voice_used"] = f"gemini:{gemini_voice}@{used_model}"
        chunks = _split_pcm_at_silences(pcm, sr, texts)
        if chunks:
            for idx, chunk in zip(voiced_indices, chunks):
                batched_pcm[idx] = (chunk, sr)
            print(f"[make_voices] cleanly split {audio_dur:.1f}s single call into {len(chunks)} scene clips", file=sys.stderr, flush=True)
        else:
            print("[make_voices] silence split unclear — falling back to spaced per-scene calls on locked model", file=sys.stderr, flush=True)

    clips, t = [], 0.0
    for i, sc in enumerate(spec["scenes"]):
        line = (sc.get("voice") or "").strip()
        if line:
            vis = sc.get("visual")
            vis_type = vis.get("type") if isinstance(vis, dict) else str(vis or "")
            default = "friendly" if vis_type in ("outro", "question", "follow") else ("excited" if hindi else MOOD_TONE.get(spec.get("mood", "neutral"), "calm"))
            tone_key = sc.get("tone") or default
            text = hindi_clean(line) if hindi else speakable(line)
            f = out_dir / f"voice-{i + 1}.mp3"
            word_times: list[float] = []
            if hindi:
                if i in batched_pcm:
                    chunk_pcm, sr = batched_pcm[i]
                    _write_pcm_mp3(chunk_pcm, sr, f)
                else:
                    print(f"[make_voices] scene {i + 1}/{len(spec['scenes'])} ({spec['voice_used']})...", file=sys.stderr, flush=True)
                    used_model = _gemini_tts_save(text, gemini_voice, tone_key, f)
                    spec["voice_used"] = f"gemini:{gemini_voice}@{used_model}"
            else:
                print(f"[make_voices] scene {i + 1}/{len(spec['scenes'])} ({spec['voice_used']})...", file=sys.stderr, flush=True)
                tone = TONES.get(tone_key, TONES["calm"])
                word_times = asyncio.run(_tts_save(text, EN_VOICE, tone["rate"], tone["pitch"], f))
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
    santa_tiko = TIKO / "Tiko - Santa Christmas 2026.png"
    ny_tiko = TIKO / "Tiko - New Year 2027.png"
    if (spec.get("christmas") or spec.get("style") == "christmas") and santa_tiko.exists():
        santa_uri = data_uri(santa_tiko)
        s["tiko"] = santa_uri
        s["tiko_outro"] = santa_uri
    elif (spec.get("new_year") or spec.get("style") == "newyear") and ny_tiko.exists():
        ny_uri = data_uri(ny_tiko)
        s["tiko"] = ny_uri
        s["tiko_outro"] = ny_uri
    else:
        s["tiko"] = data_uri(TIKO / TIKO_BY_MOOD.get(mood, TIKO_BY_MOOD["neutral"]))
        s["tiko_outro"] = data_uri(TIKO / "Tiko - Welcome and daily news intro posts.png")

    def embed(v):
        if isinstance(v, dict):
            if v.get("logo_url") and not v.get("logo"):
                v["logo"] = b.url_data_uri(v["logo_url"]) or ""
            if v.get("logo_query") and not v.get("logo"):
                v["logo"] = bt_images.fetch_logo_data_uri(v["logo_query"]) or ""
            if v.get("person_query") and not v.get("image"):
                v["image"] = bt_images.fetch_person_data_uri(v["person_query"]) or ""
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
        if sc.get("logo_query") and not sc.get("image"):
            sc["image"] = bt_images.fetch_logo_data_uri(sc["logo_query"]) or ""
        if sc.get("person_query") and not sc.get("image"):
            sc["image"] = bt_images.fetch_person_data_uri(sc["person_query"]) or ""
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
    engine_path = (
        CHRISTMAS_ENGINE
        if (spec.get("christmas") or spec.get("style") == "christmas") and CHRISTMAS_ENGINE.exists()
        else NEWYEAR_ENGINE
        if (spec.get("new_year") or spec.get("style") == "newyear") and NEWYEAR_ENGINE.exists()
        else VIRAL_ENGINE
        if spec.get("style") == "viral"
        else ENGINE
    )
    html = engine_path.read_text().replace("/*SPEC*/{}", safe_json)
    p = out_dir / "reel.html"
    p.write_text(html)
    return p


def _cover_stars(text: str, accent: str) -> str:
    safe = b.esc(text or "")
    return re.sub(
        r"\*([^*]+)\*",
        lambda m: f'<span style="color:{accent}">{m.group(1)}</span>',
        safe,
    )


def _pick_cover_image(spec: dict) -> str:
    for sc in spec.get("scenes") or []:
        if sc.get("image"):
            return sc["image"]
        vis = sc.get("visual")
        if isinstance(vis, dict) and vis.get("image"):
            return vis["image"]
    return ""


def _build_cover_html(spec: dict) -> str:
    """Build a 1080x1920 high-CTR Reel cover with all key elements inside the 3:4 & 1:1 Explore safe zone."""
    style = spec.get("style") or ""
    mood = str(spec.get("mood") or "neutral").lower()
    scenes = spec.get("scenes") or [{}]
    s0 = scenes[0] if scenes else {}
    vis0 = s0.get("visual") if isinstance(s0.get("visual"), dict) else {}

    if spec.get("christmas") or style == "christmas":
        bg_top, bg_bot, accent, badge_bg, badge_fg = "#062118", "#24080C", "#FACC15", "#B91C1C", "#FFFFFF"
        default_badge = "🎄 CHRISTMAS 2026"
    elif spec.get("new_year") or style == "newyear":
        bg_top, bg_bot, accent, badge_bg, badge_fg = "#060D21", "#1E1404", "#FACC15", "#D97706", "#FFFFFF"
        default_badge = "🎆 NEW YEAR 2027"
    elif style == "viral":
        bg_top, bg_bot, accent, badge_bg, badge_fg = "#0B0F1A", "#111827", "#FACC15", "#FACC15", "#090D16"
        default_badge = f"PAISA SMART · DAY {spec.get('day', '')}".strip(" ·")
    elif mood == "bearish":
        bg_top, bg_bot, accent, badge_bg, badge_fg = "#160609", "#090B10", "#F87171", "#EF4444", "#FFFFFF"
        default_badge = spec.get("topic") or "MARKET ALERT"
    elif mood == "bullish":
        bg_top, bg_bot, accent, badge_bg, badge_fg = "#051910", "#070B12", "#4ADE80", "#16A34A", "#FFFFFF"
        default_badge = spec.get("topic") or "MARKET OPEN"
    else:
        bg_top, bg_bot, accent, badge_bg, badge_fg = "#071124", "#090C14", "#FACC15", "#2563EB", "#FFFFFF"
        default_badge = spec.get("topic") or "THE BIZ TICKER"

    badge = (spec.get("cover_badge") or default_badge).upper()
    badge = re.sub(r"\s*·\s*\d{2}\s+[A-Za-z]{3}\s+\d{4}$", "", badge).strip()[:28]

    raw_hl = (
        spec.get("cover_headline")
        or (vis0.get("big") if style == "viral" else None)
        or s0.get("headline")
        or spec.get("concept")
        or spec.get("story_title")
        or "BIG MARKET UPDATE"
    )
    raw_hl = re.sub(r"^(Market Open|Explainer|Paisa Smart|Viral)\s*:\s*", "", str(raw_hl), flags=re.I).strip()
    hl_words = raw_hl.split()
    if len(hl_words) > 7:
        raw_hl = " ".join(hl_words[:7])
    hl_len = len(raw_hl.replace("*", ""))
    hl_size = 114 if hl_len <= 18 else 98 if hl_len <= 28 else 84 if hl_len <= 38 else 72

    cover_stat = str(spec.get("cover_stat") or vis0.get("stat") or "").strip()
    if not cover_stat and style == "viral" and spec.get("day"):
        cover_stat = f"DAY {spec['day']}"
    if not cover_stat:
        for sc in scenes[:3]:
            v = sc.get("visual")
            if isinstance(v, dict) and v.get("stat"):
                cover_stat = str(v["stat"]).strip()
                break

    cover_sub = str(
        spec.get("cover_sub")
        or (vis0.get("sub") if style == "viral" else None)
        or vis0.get("note")
        or ""
    ).strip()
    if len(cover_sub.split()) > 10:
        cover_sub = " ".join(cover_sub.split()[:10]) + "…"

    bg_img = _pick_cover_image(spec)
    photo_layer = (
        f'<img src="{bg_img}" alt="" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;filter:contrast(1.12) saturate(1.1) brightness(0.62);">'
        if bg_img else ""
    )

    logo_path = HERE / "assets/bt-logo.png"
    logo_html = (
        f'<img src="{data_uri(logo_path)}" alt="" style="width:62px;height:62px;border-radius:14px;">'
        if logo_path.exists()
        else '<div style="width:62px;height:62px;border-radius:14px;background:#22C55E;"></div>'
    )

    santa_tiko = TIKO / "Tiko - Santa Christmas 2026.png"
    ny_tiko = TIKO / "Tiko - New Year 2027.png"
    is_xmas = bool(spec.get("christmas") or style == "christmas")
    is_ny = bool(spec.get("new_year") or style == "newyear")
    tiko_path = (
        santa_tiko if (is_xmas and santa_tiko.exists())
        else ny_tiko if (is_ny and ny_tiko.exists())
        else TIKO / TIKO_BY_MOOD.get(mood, TIKO_BY_MOOD["neutral"])
    )
    tiko_width = 270 if ((is_xmas and santa_tiko.exists()) or (is_ny and ny_tiko.exists())) else 225
    tiko_glow = "drop-shadow(0 0 28px rgba(250,204,21,0.45)) drop-shadow(0 16px 32px rgba(0,0,0,0.68))" if (is_xmas or is_ny) else "drop-shadow(0 16px 32px rgba(0,0,0,0.65))"
    tiko_html = (
        f'<img src="{data_uri(tiko_path)}" alt="" style="position:absolute;right:56px;bottom:490px;width:{tiko_width}px;height:auto;'
        f'filter:{tiko_glow};opacity:0.98;z-index:2;">'
        if tiko_path.exists()
        else ""
    )

    stat_html = (
        f'<div style="display:inline-flex;align-items:center;gap:14px;padding:16px 34px;border-radius:20px;'
        f'background:rgba(9,13,22,0.84);border:3px solid {accent};box-shadow:0 16px 40px rgba(0,0,0,0.5);">'
        f'<span style="font-family:\'Inter\',\'Helvetica Neue\',Arial,sans-serif;font-weight:900;font-size:66px;line-height:1;'
        f'letter-spacing:-2px;color:{accent};">{b.esc(cover_stat)}</span></div>'
        if cover_stat else ""
    )

    sub_html = (
        f'<div style="max-width:650px;font-family:\'Inter\',\'Helvetica Neue\',Arial,sans-serif;font-weight:700;font-size:40px;line-height:1.28;'
        f'color:#F1F5F9;text-shadow:0 4px 18px rgba(0,0,0,0.88);">{_cover_stars(cover_sub, accent)}</div>'
        if cover_sub else ""
    )

    texture_layer = (
        ""
        if bg_img
        else (
            f'<div style="position:absolute;inset:0;background-image:linear-gradient(rgba(255,255,255,0.045) 1px,transparent 1px),'
            f'linear-gradient(90deg,rgba(255,255,255,0.045) 1px,transparent 1px);background-size:68px 68px;opacity:0.7;"></div>'
            f'<div style="position:absolute;right:-160px;top:380px;width:620px;height:620px;border-radius:50%;'
            f'background:radial-gradient(closest-side,{accent}30,transparent);"></div>'
        )
    )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<style>
  html,body{{margin:0;padding:0;width:1080px;height:1920px;overflow:hidden;background:{bg_bot};font-family:'Inter','Noto Sans','Helvetica Neue',Arial,sans-serif;}}
  *{{box-sizing:border-box;}}
</style></head>
<body>
<div style="position:relative;width:1080px;height:1920px;background:linear-gradient(165deg,{bg_top} 0%,{bg_bot} 100%);overflow:hidden;">
  {photo_layer}
  {texture_layer}
  <div style="position:absolute;inset:0;background:radial-gradient(circle at 82% 28%, {accent}28 0%, transparent 48%),linear-gradient(180deg, rgba(6,9,16,0.78) 0%, rgba(6,9,16,0.58) 38%, rgba(6,9,16,0.88) 76%, rgba(6,9,16,0.96) 100%);"></div>
  <div style="position:absolute;left:0;top:290px;width:12px;height:1340px;background:linear-gradient(180deg,transparent,{accent},transparent);opacity:0.9;"></div>

  <!-- Explore / 3:4 / 1:1 SAFE ZONE: y=345..1525, x=78..1002 -->
  <div style="position:relative;z-index:3;width:100%;height:100%;padding:345px 78px 395px;display:flex;flex-direction:column;justify-content:space-between;">
    <div style="display:flex;align-items:center;justify-content:space-between;gap:20px;">
      <div style="display:flex;align-items:center;gap:16px;">
        {logo_html}
        <div style="font-weight:900;font-size:30px;letter-spacing:2.5px;color:#FFFFFF;text-shadow:0 2px 12px rgba(0,0,0,0.8);">THE BIZ TICKER</div>
      </div>
      <div style="padding:12px 24px;border-radius:999px;background:{badge_bg};color:{badge_fg};font-weight:900;font-size:25px;letter-spacing:1.5px;white-space:nowrap;box-shadow:0 10px 26px rgba(0,0,0,0.45);">
        {b.esc(badge)}
      </div>
    </div>

    <div style="display:flex;flex-direction:column;align-items:flex-start;gap:30px;margin:auto 0;">
      {stat_html}
      <h1 style="margin:0;max-width:900px;font-weight:900;font-size:{hl_size}px;line-height:0.98;letter-spacing:-3px;color:#FFFFFF;text-transform:uppercase;text-shadow:0 10px 30px rgba(0,0,0,0.88);">
        {_cover_stars(raw_hl, accent)}
      </h1>
      <div style="width:140px;height:10px;border-radius:999px;background:{accent};"></div>
      {sub_html}
    </div>

    <div style="display:flex;align-items:center;justify-content:space-between;gap:20px;">
      <div style="display:inline-flex;align-items:center;gap:12px;padding:14px 28px;border-radius:999px;background:rgba(255,255,255,0.14);border:1.5px solid rgba(255,255,255,0.3);font-weight:800;font-size:26px;color:#FFFFFF;letter-spacing:0.8px;">
        <span style="color:{accent};">▶</span> WATCH NOW
      </div>
      <div style="font-weight:800;font-size:26px;color:rgba(255,255,255,0.82);letter-spacing:1px;">
        @thebizticker
      </div>
    </div>
  </div>
  {tiko_html}
</div>
</body></html>"""


def render_video(page_path: Path, mp4_path: Path, cover_path: Path, cover_t: float, voices: list[dict], track: Path | None, music_vol: float, cover_html_path: Path | None = None) -> float:
    video_only = mp4_path.with_name("video_only.mp4")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": 1080, "height": 1920}, device_scale_factor=1)
        if cover_html_path and cover_html_path.exists():
            page.goto(f"file://{cover_html_path}", wait_until="load")
            page.wait_for_timeout(350)
            page.screenshot(path=str(cover_path), type="jpeg", quality=93)
        page.goto(f"file://{page_path}", wait_until="load")
        total = float(page.evaluate("window.ready()"))
        fps = 24 if total > 45 else 30
        if not (cover_html_path and cover_html_path.exists()):
            page.evaluate(f"window.render({cover_t})")
            page.screenshot(path=str(cover_path), type="jpeg", quality=92)

        # Pre-publish layout overlap QA check on non-Christmas scenes
        if "christmas_engine" not in page_path.name:
            overlaps = page.evaluate("""() => {
                const issues = [];
                const scenes = [...document.querySelectorAll('.scene')];
                let t = 0;
                const sels = ['.kicker', '.head', '.qrec', '.qbig', '.qfoot', '.photo-bullets', '.cap span'];
                scenes.forEach((sc, idx) => {
                    const dur = (window.SPEC?.scenes?.[idx]?.duration) || 3.6;
                    window.render(t + Math.min(dur * 0.65, Math.max(0.5, dur - 0.4)));
                    const els = sels.flatMap(sel => [...sc.querySelectorAll(sel)]).filter(e => {
                        const cs = getComputedStyle(e);
                        const r = e.getBoundingClientRect();
                        return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0.1 && r.width > 4 && r.height > 4 && e.textContent.trim().length > 0;
                    });
                    for (let i = 0; i < els.length; i++) {
                        for (let j = i + 1; j < els.length; j++) {
                            if (els[i].contains(els[j]) || els[j].contains(els[i])) continue;
                            const a = els[i].getBoundingClientRect();
                            const b = els[j].getBoundingClientRect();
                            const ox = Math.min(a.right, b.right) - Math.max(a.left, b.left);
                            const oy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
                            if (ox > 6 && oy > 6) {
                                issues.push(`Scene ${idx + 1}: ${els[i].className} overlaps ${els[j].className} (${Math.round(ox)}x${Math.round(oy)}px)`);
                            }
                        }
                    }
                    t += dur;
                });
                window.render(0);
                return issues;
            }""")
            if overlaps:
                raise RuntimeError("Layout overlap detected before upload: " + "; ".join(overlaps))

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
        filters.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms},volume=1.0[{lbl}]")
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
        filters.append(f"{mix_in}amix=inputs={len(audio_labels)}:duration=longest:dropout_transition=0:normalize=0,alimiter=limit=0.95,atrim=duration={total:.2f}[aout]")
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
    is_story = bool(style == "story" or spec.get("is_story"))
    min_sc, max_sc, max_s = (3, 5, 30) if is_story else (4, 16, 90) if viral else (4, 10, 90)
    if not min_sc <= len(scenes) <= max_sc:
        raise RuntimeError(f"Needs {min_sc}-{max_sc} scenes (got {len(scenes)})")

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    slug = f"{stamp}-{'story' if is_story else 'reel'}-{b.slugify(spec.get('story_title') or spec.get('topic') or 'reel')}"
    out_dir = b.OUTPUT_DIR / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    voices = make_voices(spec, out_dir)
    dur = sum(sc.get("duration", 3.6) for sc in scenes)
    if dur > max_s and voices:
        tempo = min(1.08, max(1.02, dur / (max_s - 0.5)))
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
    cover_html = None
    if not is_story:
        cover_html = out_dir / "cover.html"
        cover_spec = dict(spec)
        try:
            html_txt = page.read_text()
            m_spec = re.search(r"const\s+(?:SPEC|DATA)\s*=\s*(\{.*?\});", html_txt, re.S)
            if m_spec:
                parsed = json.loads(m_spec.group(1))
                cover_spec["scenes"] = parsed.get("scenes", cover_spec.get("scenes", []))
        except Exception:
            pass
        cover_html.write_text(_build_cover_html(cover_spec))
    cover_t = float(spec.get("cover_time", min(2.2, scenes[0].get("duration", 3.6) - 0.4)))
    track = pick_music(spec)
    music_vol = float(spec.get("music_volume", 0.11 if voices else 0.6))

    render_video(page, mp4, cover, cover_t, voices, track, music_vol, cover_html_path=cover_html)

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
