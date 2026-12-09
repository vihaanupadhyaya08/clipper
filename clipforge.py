#!/usr/bin/env python3
"""
ClipForge: long video in -> several vertical Shorts.
Gemini finds the most gripping moments, writes narration, and speaks it.

Usage:
    python clipforge.py movie.mp4
    python clipforge.py movie.mp4 --max-shorts 8 --target 45 --voice Puck
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from google import genai
from google.genai import types

ANALYSIS_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite"]
TTS_MODELS = [
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
]
# Exponential backoffs + jitter so 429/503 quota windows recover
RETRY_WAITS = [5, 15, 30, 60]

# Hard limits so a frozen network call can never hang the whole job
UPLOAD_TIMEOUT = 600   # seconds: uploading one part of the movie to Gemini
ASK_TIMEOUT = 900      # seconds: Gemini watching one part
TTS_TIMEOUT = 90       # seconds: one voice line
SMALL_TIMEOUT = 60     # seconds: tiny calls (file status, delete)

T0 = time.monotonic()


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- helpers
def with_timeout(fn, seconds, *args, **kwargs):
    """Run fn, but give up after `seconds` instead of waiting forever."""
    box = {}

    def target():
        try:
            box["value"] = fn(*args, **kwargs)
        except Exception as e:
            box["error"] = e

    th = threading.Thread(target=target, daemon=True)
    th.start()
    th.join(seconds)
    if th.is_alive():
        raise TimeoutError(f"timed out after {seconds}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def run(cmd, cwd=None, timeout_sec=300):
    try:
        r = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        log(f"Command timed out after {timeout_sec}s: {' '.join(cmd[:6])}")
        raise RuntimeError(f"Command timed out: {' '.join(cmd[:4])} ...")
    if r.returncode != 0:
        log(r.stderr[-1500:])
        raise RuntimeError(f"Command failed: {' '.join(cmd[:4])} ...")
    return r.stdout


def to_seconds(ts):
    """'MM:SS' or 'HH:MM:SS' (or a number) -> seconds."""
    if isinstance(ts, (int, float)):
        return float(ts)
    s = 0.0
    for p in str(ts).strip().split(":"):
        s = s * 60 + float(p)
    return s


def hms(t):
    t = int(t)
    return f"{t // 3600:02}:{(t % 3600) // 60:02}:{t % 60:02}"


def video_duration(path):
    out = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=nw=1:nk=1", str(path)
    ], timeout_sec=60)
    return float(out.strip())


def transient(msg):
    msg = str(msg)
    return any(k in msg for k in (
        "429", "500", "503", "504", "RESOURCE_EXHAUSTED",
        "UNAVAILABLE", "overloaded", "high demand", "DEADLINE",
        "timed out", "Timeout", "timeout"
    ))


def sleep_with_jitter(base_wait):
    delay = base_wait + random.uniform(0.5, 2.5)
    log(f"  waiting {delay:.1f}s and retrying...")
    time.sleep(delay)


def make_proxy(src, dst, start, dur):
    """Fast low-fps proxy of one part of the movie for Gemini to watch."""
    run([
        "ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
        "-vf", "scale=-2:360,fps=2", "-c:v", "libx264", "-crf", "34", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(dst)
    ], timeout_sec=600)


# ---------------------------------------------------------------- analysis
def ask(client, model, contents, lowres):
    kw = {"response_mime_type": "application/json"}
    if lowres:
        kw["media_resolution"] = types.MediaResolution.MEDIA_RESOLUTION_LOW
    resp = with_timeout(
        client.models.generate_content, ASK_TIMEOUT,
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(**kw),
    )
    return resp.text


def generate_json(client, contents):
    last, lowres = None, True
    for model in ANALYSIS_MODELS:
        for idx, wait in enumerate([0] + RETRY_WAITS):
            if wait:
                sleep_with_jitter(wait)
            try:
                return ask(client, model, contents, lowres)
            except Exception as e:
                last = e
                if lowres and "esolution" in str(e):
                    lowres = False
                    try:
                        return ask(client, model, contents, False)
                    except Exception as e2:
                        last = e2
                log(f"  {model} failed: {str(last)[:150]}")
                if not transient(last):
                    break
                if model == ANALYSIS_MODELS[0] and idx >= 2:
                    break
    raise last


def wait_for_file_active(client, file_obj, max_wait=180):
    deadline = time.monotonic() + max_wait
    poll = 2.0
    while file_obj.state.name == "PROCESSING":
        if time.monotonic() >= deadline:
            raise TimeoutError("timed out waiting for uploaded video to finish processing")
        time.sleep(poll)
        poll = min(6.0, poll * 1.25)
        file_obj = with_timeout(client.files.get, SMALL_TIMEOUT, name=file_obj.name)
    return file_obj


def analyse_chunk(client, proxy, offset, length, idx, total_chunks, per_chunk, target, style):
    log(f"Uploading part {idx}/{total_chunks} to Gemini...")
    f = with_timeout(client.files.upload, UPLOAD_TIMEOUT, file=str(proxy))
    try:
        f = wait_for_file_active(client, f)
        if f.state.name != "ACTIVE":
            log("  Gemini could not process this part - skipping it.")
            return []

        prompt = f"""You are a viral short-form video editor.
This video is part {idx} of {total_chunks} of a longer movie. It starts at {hms(offset)} of the full film.
All timestamps you give must be relative to THIS clip, in MM:SS format.

Find up to {per_chunk} of the most gripping, self-contained moments in this part
(action, conflict, emotion, twists, big reveals, funny moments). Skip slow parts, credits and filler.
If nothing in this part is interesting, return an empty list.

Each moment becomes ONE vertical Short of about {target} seconds made of 1 to 4 scenes:
- scenes are in chronological order, 4 to 20 seconds each
- the first scene must open with a strong hook
- moments must NOT overlap each other
For every scene write a narration line in the style of: {style}.
Narration is natural spoken English, punchy, no emojis, about 2.5 words per second of the scene.
Build curiosity without spoiling the ending.
Give each Short a score from 1 to 10 for how likely it is to keep viewers watching.

Return ONLY JSON: an object with key "shorts", a list of objects with keys:
  "title" (catchy, under 70 characters),
  "description" (2 short sentences plus 3 hashtags, include #shorts),
  "score" (1-10),
  "scenes" (list of objects with "start", "end" in MM:SS and "narration")."""

        text = generate_json(client, [f, prompt])
    finally:
        try:
            with_timeout(client.files.delete, SMALL_TIMEOUT, name=f.name)
        except Exception:
            pass

    try:
        data = json.loads(text)
    except Exception:
        log("  Could not read Gemini's answer for this part - skipping it.")
        return []
    items = data if isinstance(data, list) else data.get("shorts", [])

    out = []
    for sh in items:
        scenes = []
        for sc in sh.get("scenes", []):
            try:
                s = max(0.0, to_seconds(sc["start"]))
                e = min(length, to_seconds(sc["end"]))
            except Exception:
                continue
            narr = str(sc.get("narration", "")).strip()
            if e - s < 3 or not narr:
                continue
            scenes.append({"start": s + offset, "end": e + offset, "narration": narr})
        if not scenes:
            continue
        try:
            score = float(sh.get("score", 5))
        except Exception:
            score = 5.0
        out.append({
            "title": str(sh.get("title", "")).strip(),
            "description": str(sh.get("description", "")).strip(),
            "score": score,
            "scenes": scenes,
        })
    log(f"  found {len(out)} moments in part {idx}")
    return out


def overlaps(a, b):
    return any(x["start"] < y["end"] and y["start"] < x["end"] for x in a for y in b)


def select_shorts(candidates, max_shorts):
    chosen = []
    for c in sorted(candidates, key=lambda c: c["score"], reverse=True):
        if any(overlaps(c["scenes"], k["scenes"]) for k in chosen):
            continue
        chosen.append(c)
        if len(chosen) >= max_shorts:
            break
    return chosen


# ---------------------------------------------------------------- voice
def tts_new(client, model, text, voice, style):
    """Gemini 3.8 TTS models (Interactions API). Returns WAV bytes."""
    interaction = client.interactions.create(
        model=model,
        input=[{
            "type": "user_input",
            "content": [{
                "type": "text",
                "text": text,
                "annotations": [{"type": "speech_metadata", "style": style}],
            }],
        }],
        response_format={"type": "audio"},
        generation_config={"speech_config": [{"voice": voice}]},
    )
    return base64.b64decode(interaction.output_audio.data)


def tts_old(client, model, text, voice, style):
    """Older TTS models (generate_content). Returns raw 16-bit PCM, 24 kHz, mono."""
    resp = client.models.generate_content(
        model=model,
        contents=f"Say this in a {style} voice, with natural pacing and emotion: {text}",
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)
                )
            ),
        ),
    )
    return resp.candidates[0].content.parts[0].inline_data.data


def tts(client, text, voice, style, out_wav):
    msgs = []
    for model in list(TTS_MODELS):
        try:
            if "3.8" in model:
                data = with_timeout(tts_new, TTS_TIMEOUT, client, model, text, voice, style)
            else:
                data = with_timeout(tts_old, TTS_TIMEOUT, client, model, text, voice, style)

            if data[:4] == b"RIFF":
                Path(out_wav).write_bytes(data)
            else:
                with wave.open(str(out_wav), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(24000)
                    w.writeframes(data)

            with wave.open(str(out_wav), "rb") as w:
                dur = w.getnframes() / w.getframerate()

            if model in TTS_MODELS:
                TTS_MODELS.remove(model)
                TTS_MODELS.insert(0, model)
            return dur
        except Exception as e:
            msgs.append(f"{model}: {str(e)[:150]}")
            log(f"  Voice model {model} failed: {str(e)[:150]}")
            if isinstance(e, TimeoutError):
                break  # connection is frozen; retry later instead of trying every model now
    raise RuntimeError(" | ".join(msgs))


def speak(client, text, voice, style, out_wav):
    last = None
    for wait in [0] + RETRY_WAITS:
        if wait:
            sleep_with_jitter(wait)
        try:
            return tts(client, text, voice, style, out_wav)
        except Exception as e:
            last = e
            if not transient(e):
                break
    raise last


# ---------------------------------------------------------------- video
def srt_time(t):
    ms = int(round((t - int(t)) * 1000))
    t = int(t)
    return f"{t // 3600:02}:{(t % 3600) // 60:02}:{t % 60:02},{ms:03}"


def write_srt(text, duration, path, words_per_chunk=3):
    words = text.split()
    chunks = [" ".join(words[i:i + words_per_chunk]) for i in range(0, len(words), words_per_chunk)]
    if not chunks:
        Path(path).write_text("")
        return
    total = sum(len(c) for c in chunks)
    t, lines = 0.0, []
    for i, c in enumerate(chunks, 1):
        d = duration * len(c) / total
        lines.append(f"{i}\n{srt_time(t)} --> {srt_time(t + d)}\n{c.upper()}\n")
        t += d
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def build_segment(src, start, dur, wav, srt, out, work, captions, orig_volume):
    vf = "crop=ih*9/16:ih,scale=1080:1920,setsar=1"
    if captions:
        style = (
            "FontName=Arial,FontSize=11,Bold=1,PrimaryColour=&H00FFFFFF,"
            "OutlineColour=&H00000000,Outline=2,Alignment=2,MarginV=260"
        )
        vf += f",subtitles={srt.name}:force_style='{style}'"
    fc = (
        f"[0:v]{vf}[v];"
        f"[0:a]volume={orig_volume}[a0];[1:a]volume=1.4[a1];"
        f"[a0][a1]amix=inputs=2:duration=first:normalize=0[a]"
    )
    run([
        "ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
        "-i", str(wav), "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-r", "30",
        "-c:a", "aac", "-ar", "44100", "-ac", "2", "-t", f"{dur:.2f}", str(out)
    ], cwd=work, timeout_sec=300)


def process_scene(client, src, sc, n, j, work, args, total_len):
    log(f"  scene {j + 1}: {hms(sc['start'])} - {sc['narration']}")
    wav = work / f"s{n}_{j}.wav"
    srt = work / f"s{n}_{j}.srt"
    seg = work / f"seg{n}_{j}.mp4"
    if seg.exists() and seg.stat().st_size > 0:
        log(f"  scene {j + 1}: already rendered, skipping.")
        return j, seg
    time.sleep(0.5 * j)  # avoid bursting the voice quota from parallel workers
    try:
        ndur = speak(client, sc["narration"], args.voice, args.style, wav)
        start = max(0.0, sc["start"])
        end = min(total_len, sc["end"])
        dur = min(max(end - start, ndur + 0.4), total_len - start)
        write_srt(sc["narration"], ndur, srt)
        build_segment(src, start, dur, wav, srt, seg, work, not args.no_captions, args.orig_volume)
        log(f"  scene {j + 1}: done")
        return j, seg
    finally:
        wav.unlink(missing_ok=True)
        srt.unlink(missing_ok=True)


def build_short(client, src, short, n, work, out_file, args, total_len):
    rendered = {}
    max_workers = max(1, min(len(short["scenes"]), os.cpu_count() or 2, 2))
    pool = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futures = [
            pool.submit(process_scene, client, src, sc, n, j, work, args, total_len)
            for j, sc in enumerate(short["scenes"])
        ]
        for fut in as_completed(futures):
            j, seg = fut.result()
            rendered[j] = seg
    except Exception:
        pool.shutdown(wait=False, cancel_futures=True)  # do not keep working on a lost cause
        raise
    else:
        pool.shutdown(wait=True)

    ordered_segs = [rendered[j] for j in sorted(rendered)]
    list_path = work / f"list{n}.txt"
    try:
        list_path.write_text("".join(f"file '{p.name}'\n" for p in ordered_segs))
        run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path.name,
            "-c", "copy", str(out_file)
        ], cwd=work, timeout_sec=180)
    finally:
        list_path.unlink(missing_ok=True)
        for seg in ordered_segs:
            seg.unlink(missing_ok=True)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--target", type=int, default=45, help="length of each Short in seconds")
    ap.add_argument("--max-shorts", type=int, default=6, help="most Shorts to make from this movie")
    ap.add_argument("--chunk-min", type=float, default=10, help="minutes of movie Gemini watches at once")
    ap.add_argument("--voice", default="Kore",
                    help="Gemini voice: Kore, Puck, Charon, Fenrir, Aoede, Leda, Orus, Zephyr...")
    ap.add_argument("--style", default="gripping, energetic storyteller", help="narration/voice style")
    ap.add_argument("--no-captions", action="store_true")
    ap.add_argument("--orig-volume", type=float, default=0.15, help="movie audio volume under the voice")
    ap.add_argument("--time-budget-min", type=float, default=0,
                    help="stop starting new Shorts after this many minutes (0 = no limit)")
    ap.add_argument("--out-dir", default="output")
    args = ap.parse_args()

    if not os.environ.get("GEMINI_API_KEY"):
        sys.exit("Set the GEMINI_API_KEY environment variable first.")
    if not shutil.which("ffmpeg"):
        sys.exit("FFmpeg not found. Install it and try again.")

    src = Path(args.video).resolve()
    work = Path("clipper_work").resolve()
    work.mkdir(exist_ok=True)
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(exist_ok=True)
    total_len = video_duration(src)
    log(f"Movie length: {hms(total_len)}")

    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(api_version="v1beta"),
    )

    chunk_s = max(60.0, args.chunk_min * 60)
    ranges, t = [], 0.0
    while t < total_len - 1:
        dur = min(chunk_s, total_len - t)
        if dur >= 90 or not ranges:
            ranges.append((t, dur))
        t += chunk_s
    per_chunk = max(2, math.ceil(args.max_shorts * 1.5 / len(ranges)))
    log(f"Watching the movie in {len(ranges)} part(s), up to {per_chunk} moments per part.")

    candidates_cache = work / "candidates.json"
    if candidates_cache.exists():
        candidates = json.loads(candidates_cache.read_text(encoding="utf-8"))
        log(f"Loaded {len(candidates)} cached candidate moments.")
    else:
        candidates = []
        for i, (offset, length) in enumerate(ranges, 1):
            proxy = work / f"proxy{i}.mp4"
            try:
                make_proxy(src, proxy, offset, length)
                candidates += analyse_chunk(
                    client, proxy, offset, length, i, len(ranges),
                    per_chunk, args.target, args.style
                )
            except Exception as e:
                log(f"  Part {i} failed: {str(e)[:200]}")
            finally:
                proxy.unlink(missing_ok=True)
            if i < len(ranges):
                time.sleep(10)
        if candidates:
            candidates_cache.write_text(json.dumps(candidates, ensure_ascii=False, indent=2),
                                        encoding="utf-8")

    chosen = select_shorts(candidates, args.max_shorts)
    log(f"\nMaking {len(chosen)} Short(s).  (elapsed {int((time.monotonic() - T0) / 60)} min)")
    if not chosen:
        sys.exit("Gemini did not find any usable moments.")

    made = 0
    for n, short in enumerate(chosen, 1):
        if args.time_budget_min and (time.monotonic() - T0) > args.time_budget_min * 60:
            log(f"\nTime budget of {args.time_budget_min:g} min reached - stopping with {made} Short(s).")
            break
        log(f"\nShort {n}/{len(chosen)} (score {short['score']}): {short['title']}  "
            f"(elapsed {int((time.monotonic() - T0) / 60)} min)")
        out_file = out_dir / f"short_{n:02}.mp4"
        if out_file.exists() and out_file.stat().st_size > 0:
            log(f"  Short {n} already exists, skipping.")
            made += 1
            continue
        try:
            build_short(client, src, short, n, work, out_file, args, total_len)
        except Exception as e:
            log(f"  Short {n} failed and was skipped: {str(e)[:200]}")
            out_file.unlink(missing_ok=True)
            continue
        meta = {
            "title": short["title"],
            "description": short["description"],
            "score": short["score"],
            "scenes": [f"{hms(s['start'])}-{hms(s['end'])}" for s in short["scenes"]],
        }
        out_file.with_suffix(".json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        made += 1
        log(f"  Short {n} saved.")

    if not made:
        sys.exit("No Short could be finished.")
    log(f"\nDone! {made} Short(s) saved in {out_dir}")


if __name__ == "__main__":
    main()
