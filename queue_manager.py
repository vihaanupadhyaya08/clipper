#!/usr/bin/env python3
"""Picks the next movie to process and remembers what is done.

Sources, in order:
  1. a one-off link typed into the 'Run workflow' form (VIDEO_URL)
  2. video files inside the  queue/  folder (small files only)
  3. links listed in  queue.txt  (YouTube, Google Drive or direct links)
  4. AUTO-DISCOVERY: when the queue is empty and fewer than BACKLOG_DAYS days of videos are
     scheduled, it finds a horror movie / short film that is free to reuse (discover.py)

Usage:  python queue_manager.py pick | finish | fail | remaining
"""
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

try:
    import discover
except Exception:  # discover.py missing: queue still works, auto-discovery is off
    discover = None

STATE = Path("state.json")
WORK = Path("work_in")
JOB = WORK / "job.json"
CREDIT = WORK / "credit.txt"
EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
MAX_FAILS = 3
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "1800"))  # seconds per download attempt


def load():
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"done": [], "failed": {}}


def save(s):
    STATE.write_text(json.dumps(s, indent=2))


def set_output(key, value):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"{key}={value}\n")
    print(f"{key}={value}", flush=True)


def candidates():
    q = Path("queue")
    if q.is_dir():
        for f in sorted(q.iterdir()):
            if f.is_file() and f.suffix.lower() in EXT:
                yield "file", str(f)
    t = Path("queue.txt")
    if t.exists():
        for line in t.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                yield "link", line


# ------------------------------------------------------------ backlog and auto-discovery
def backlog_days(s):
    """How many days of scheduled videos are already waiting on YouTube."""
    ns = s.get("next_slot")
    if not ns:
        return 0.0
    try:
        dt = datetime.fromisoformat(ns)
    except Exception:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds() / 86400)


def auto_allowed(s):
    """(True, '') if ClipForge may go and find a new movie by itself right now."""
    if discover is None:
        return False, "off (discover.py is missing from the repo)"
    if os.environ.get("AUTO_DISCOVER", "on").strip().lower() != "on":
        return False, "switched off"
    if os.environ.get("FORCE_RUN", "off").strip().lower() == "on":
        return True, ""   # you pressed Run yourself: always find a movie, whatever is already scheduled
    days = backlog_days(s)
    limit = float(os.environ.get("BACKLOG_DAYS", "7"))
    if days >= limit:
        return False, f"not needed yet ({days:.1f} days of videos are already scheduled)"
    today = date.today().isoformat()
    cap = int(os.environ.get("MAX_AUTO_PER_DAY", "2"))
    if s.get("auto_runs", {}).get(today, 0) >= cap:
        return False, f"paused for today ({cap} movies were already found today)"
    return True, ""


# ------------------------------------------------------------ downloading
def run_cmd(cmd):
    subprocess.run(
        cmd,
        check=True,
        timeout=DOWNLOAD_TIMEOUT,
        stdin=subprocess.DEVNULL,
    )


def download_youtube(url):
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--retries", "2",
        "--socket-timeout", "30",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
        "--merge-output-format", "mkv",
        "-o", str(WORK / "video.%(ext)s"),
    ]
    cookies = os.environ.get("YT_COOKIES", "").strip()
    cookie_file = WORK / "cookies.txt"
    if cookies:
        cookie_file.write_text(cookies)
        cmd += ["--cookies", str(cookie_file)]
    try:
        run_cmd(cmd + [url])
    finally:
        cookie_file.unlink(missing_ok=True)
    for p in WORK.glob("video.*"):
        # the finished file is video.<ext>; skip leftovers like video.f137.mp4 or .part files
        if p.name != "video.mp4" and p.name.count(".") == 1 and p.suffix.lower() in EXT:
            p.replace(WORK / "video.mp4")
            break


def download(kind, item):
    dest = WORK / "video.mp4"
    dest.unlink(missing_ok=True)
    if kind == "file":
        shutil.copy(item, dest)
    elif "youtube.com" in item or "youtu.be" in item:
        download_youtube(item)
    elif "drive.google.com" in item or "docs.google.com" in item:
        run_cmd(["gdown", item, "-O", str(dest)])
    else:
        run_cmd(["curl", "-L", "--fail", "--max-time", str(DOWNLOAD_TIMEOUT), "-o", str(dest), item])
    if not dest.exists() or dest.stat().st_size < 100_000:
        dest.unlink(missing_ok=True)
        raise RuntimeError(
            "The download is not a valid video. For Google Drive, set sharing to 'Anyone with the link'."
        )


def try_download(kind, item):
    """Two attempts. Returns True on success."""
    for attempt in (1, 2):
        try:
            download("link" if kind == "manual" else kind, item)
            return True
        except Exception as exc:
            print(f"Download attempt {attempt} failed: {exc}", flush=True)
            if attempt == 1:
                time.sleep(10)
    return False


def pick():
    WORK.mkdir(exist_ok=True)
    s = load()
    manual = os.environ.get("VIDEO_URL", "").strip()
    attempts = []   # (kind, item, credit)
    if manual:
        attempts = [("manual", manual, "")]
    else:
        for k, i in candidates():
            if i in s["done"] or s["failed"].get(i, 0) >= MAX_FAILS:
                continue
            attempts = [(k, i, "")]
            break
    discovered = False
    if not attempts:
        ok, why = auto_allowed(s)
        if not ok:
            print(f"Nothing to do: the queue is empty and auto-discovery is {why}.", flush=True)
            set_output("has_job", "false")
            return
        found = discover.candidates(s, log=lambda m: print(m, flush=True))
        attempts = [("link", c["url"], discover.credit_text(c)) for c in found[:3]]
        discovered = True
        if not attempts:
            print("Auto-discovery found nothing new this time.", flush=True)
            set_output("has_job", "false")
            return

    for kind, item, credit in attempts:
        JOB.write_text(json.dumps({"kind": kind, "item": item}))
        print(f"Next video ({kind}{', found automatically' if discovered else ''}): {item}", flush=True)
        if try_download(kind, item):
            if credit:
                CREDIT.write_text(credit, encoding="utf-8")
            if discovered:
                s = load()
                today = date.today().isoformat()
                s.setdefault("auto_runs", {})
                s["auto_runs"][today] = s["auto_runs"].get(today, 0) + 1
                s.setdefault("discovered", []).append(item)
                save(s)
            set_output("has_job", "true")
            return
        fail()  # counts once per video, after both attempts
        if not discovered:
            break
    sys.exit("Could not download this video - the run stops here so you can see why.")


def job():
    if not JOB.exists():
        return None
    j = json.loads(JOB.read_text())
    return None if j["kind"] == "manual" else j


def finish():
    j = job()
    if not j:
        return
    s = load()
    if j["item"] not in s["done"]:
        s["done"].append(j["item"])
    s["failed"].pop(j["item"], None)
    save(s)
    if j["kind"] == "file":
        Path(j["item"]).unlink(missing_ok=True)
    print("Marked as done.", flush=True)


def fail():
    j = job()
    if not j:
        return
    s = load()
    s["failed"][j["item"]] = s["failed"].get(j["item"], 0) + 1
    save(s)
    print(f"Marked as failed ({s['failed'][j['item']]}/{MAX_FAILS}).", flush=True)


def remaining():
    s = load()
    n = sum(
        1 for _, i in candidates()
        if i not in s["done"] and s["failed"].get(i, 0) < MAX_FAILS
    )
    more = n > 0
    if not more:
        more, _ = auto_allowed(s)
    print(f"{n} movie(s) waiting in the queue. Start another run: {more}", flush=True)
    set_output("more", "true" if more else "false")


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in {"pick", "finish", "fail", "remaining"}:
        sys.exit("Usage: python queue_manager.py pick | finish | fail | remaining")
    {"pick": pick, "finish": finish, "fail": fail, "remaining": remaining}[sys.argv[1]]()
