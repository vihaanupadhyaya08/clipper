#!/usr/bin/env python3
"""
ClipForge: video in -> vertical Short with Gemini-picked scenes + Gemini voiceover.

Setup:
    pip install google-genai
    install FFmpeg (https://ffmpeg.org) and make sure `ffmpeg` works in a terminal
    get a free key at https://aistudio.google.com/apikey
    set it:  export GEMINI_API_KEY="your_key"      (Windows: set GEMINI_API_KEY=your_key)

Usage:
    python clipforge.py movie.mp4
    python clipforge.py movie.mp4 --target 45 --voice Puck --style "dramatic trailer narrator"
"""
import argparse, base64, io, json, os, re, shutil, subprocess, sys, time, wave
from pathlib import Path

from google import genai
from google.genai import types

ANALYSIS_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite"]
TTS_MODELS = ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts",
              "gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"]


def run(cmd, cwd=None):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr[-1500:])
        sys.exit(f"Command failed: {' '.join(cmd[:4])} ...")
    return r.stdout


def to_seconds(ts):
    """'MM:SS' or 'HH:MM:SS' (or a number) -> seconds."""
    if isinstance(ts, (int, float)):
        return float(ts)
    parts = [float(p) for p in str(ts).strip().split(":")]
    s = 0.0
    for p in parts:
        s = s * 60 + p
    return s


def video_duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", str(path)])
    return float(out.strip())


def make_proxy(src, dst):
    """Small low-fps copy so the upload to Gemini is fast. Timestamps stay identical."""
    run(["ffmpeg", "-y", "-i", str(src), "-vf", "scale=-2:360,fps=2",
         "-c:v", "libx264", "-crf", "34", "-preset", "veryfast",
         "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(dst)])


def pick_scenes(client, proxy_path, target, style):
    print("Uploading to Gemini...")
    f = client.files.upload(file=str(proxy_path))
    while f.state.name == "PROCESSING":
        time.sleep(5)
        f = client.files.get(name=f.name)
    if f.state.name != "ACTIVE":
        sys.exit("Gemini could not process the video.")

    prompt = f"""You are a viral short-form video editor.
Watch this video and build a ~{target} second vertical Short (YouTube Shorts/TikTok/Reels).

Pick 4 to 8 scenes that maximise viewer retention:
- Start with the strongest hook (shocking, intense or intriguing moment) within the first scene.
- Favour action, conflict, emotion, twists and funny moments. Skip slow or boring parts.
- Keep the scenes in an order that tells a clear mini-story and ends on a cliffhanger or payoff.
- Each scene should be 5 to 15 seconds long. Total scene time about {target} seconds.

For every scene write a narration line in the style of: {style}.
Narration must be natural spoken English, punchy, with no emojis, and short enough to be spoken
in roughly the scene length (about 2.5 words per second). Build curiosity without spoiling the ending.

Return ONLY JSON: an object with keys:
  "title": catchy YouTube Shorts title, under 70 characters,
  "description": 2 short sentences plus 3 hashtags (include #shorts),
  "scenes": a list of objects with keys "start", "end" (format MM:SS) and "narration"."""

    resp, last = None, None
    for model in ANALYSIS_MODELS:
        try:
            resp = client.models.generate_content(
                model=model,
                contents=[f, prompt],
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            print(f"Scene picking model: {model}")
            break
        except Exception as e:
            last = e
            print(f"Model {model} failed: {str(e)[:150]}")
    if resp is None:
        raise last
    try:
        client.files.delete(name=f.name)
    except Exception:
        pass
    data = json.loads(resp.text)
    if isinstance(data, list):
        return {}, data
    return {"title": data.get("title", ""), "description": data.get("description", "")}, data["scenes"]


def tts_new(client, model, text, voice, style):
    """Gemini 3.8 TTS models (Interactions API). Returns a WAV file as bytes."""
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
    last = None
    for model in list(TTS_MODELS):
        try:
            if "3.8" in model:
                data = tts_new(client, model, text, voice, style)
            else:
                data = tts_old(client, model, text, voice, style)
            if data[:4] == b"RIFF":  # already a WAV file
                Path(out_wav).write_bytes(data)
            else:  # raw 16-bit PCM, 24 kHz, mono
                with wave.open(str(out_wav), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(24000)
                    w.writeframes(data)
            with wave.open(str(out_wav), "rb") as w:
                dur = w.getnframes() / w.getframerate()
            TTS_MODELS.remove(model)
            TTS_MODELS.insert(0, model)  # remember the one that works
            return dur
        except Exception as e:
            last = e
            print(f"  Voice model {model} failed: {str(e)[:200]}")
    raise last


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
    # spread by character count so longer chunks get more time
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
        style = "FontName=Arial,FontSize=11,Bold=1,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Alignment=2,MarginV=260"
        vf += f",subtitles={srt.name}:force_style='{style}'"
    fc = (f"[0:v]{vf}[v];"
          f"[0:a]volume={orig_volume}[a0];[1:a]volume=1.4[a1];"
          f"[a0][a1]amix=inputs=2:duration=first:normalize=0[a]")
    run(["ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
         "-i", str(wav), "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-r", "30",
         "-c:a", "aac", "-ar", "44100", "-ac", "2", "-t", f"{dur:.2f}", str(out)],
        cwd=work)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("video")
    ap.add_argument("--target", type=int, default=45, help="target Short length in seconds")
    ap.add_argument("--voice", default="Kore",
                    help="Gemini voice: Kore, Puck, Charon, Fenrir, Aoede, Leda, Orus, Zephyr...")
    ap.add_argument("--style", default="gripping, energetic storyteller",
                    help="narration/voice style")
    ap.add_argument("--no-captions", action="store_true")
    ap.add_argument("--orig-volume", type=float, default=0.15, help="movie audio volume under the voice")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    if not os.environ.get("GEMINI_API_KEY"):
        sys.exit("Set the GEMINI_API_KEY environment variable first.")
    if not shutil.which("ffmpeg"):
        sys.exit("FFmpeg not found. Install it and try again.")

    src = Path(args.video).resolve()
    work = Path("clipper_work").resolve()
    work.mkdir(exist_ok=True)
    out = Path(args.out or f"{src.stem}_short.mp4").resolve()
    total_len = video_duration(src)
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(api_version="v1beta"),
    )

    print("Making small proxy...")
    proxy = work / "proxy.mp4"
    make_proxy(src, proxy)

    meta, scenes = pick_scenes(client, proxy, args.target, args.style)
    print(f"Gemini picked {len(scenes)} scenes.")

    parts = []
    for i, s in enumerate(scenes):
        start = max(0.0, to_seconds(s["start"]))
        end = min(total_len, to_seconds(s["end"]))
        if end - start < 2:
            continue
        text = s["narration"].strip()
        print(f"[{i + 1}/{len(scenes)}] {start:.0f}s-{end:.0f}s  {text}")

        wav = work / f"n{i}.wav"
        try:
            ndur = tts(client, text, args.voice, args.style, wav)
        except Exception as e:
            print(f"  TTS failed ({e}); waiting 20s and retrying once...")
            time.sleep(20)
            ndur = tts(client, text, args.voice, args.style, wav)

        # make the clip at least as long as the voice line
        dur = max(end - start, ndur + 0.4)
        dur = min(dur, total_len - start)
        srt = work / f"n{i}.srt"
        write_srt(text, ndur, srt)
        seg = work / f"seg{i}.mp4"
        build_segment(src, start, dur, wav, srt, seg, work, not args.no_captions, args.orig_volume)
        parts.append(seg.name)
        time.sleep(2)  # be gentle with free-tier rate limits

    if not parts:
        sys.exit("No usable scenes were produced.")

    listfile = work / "list.txt"
    listfile.write_text("".join(f"file '{p}'\n" for p in parts))
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "list.txt", "-c", "copy", str(out)], cwd=work)
    out.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nDone! -> {out}")


if __name__ == "__main__":
    main()
