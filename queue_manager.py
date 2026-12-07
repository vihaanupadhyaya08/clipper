#!/usr/bin/env python3
"""Picks the next movie to process and remembers what is done.

Sources, in order:
  1. video files inside the  queue/  folder (small files only)
  2. links listed in  queue.txt  (one per line: YouTube, Google Drive or direct links)
  3. a one-off link typed into the 'Run workflow' form (VIDEO_URL)

Usage:  python queue_manager.py pick | finish | fail | remaining
"""
import json, os, shutil, subprocess, sys
from pathlib import Path

STATE = Path("state.json")
WORK = Path("work_in")
JOB = WORK / "job.json"
EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
MAX_FAILS = 3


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
    print(f"{key}={value}")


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


def download_youtube(url):
    cmd = ["yt-dlp", "--no-playlist", "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
           "--merge-output-format", "mkv", "-o", str(WORK / "video.%(ext)s")]
    cookies = os.environ.get("YT_COOKIES", "").strip()
    cookie_file = WORK / "cookies.txt"
    if cookies:
        cookie_file.write_text(cookies)
        cmd += ["--cookies", str(cookie_file)]
    try:
        subprocess.run(cmd + [url], check=True)
    finally:
        cookie_file.unlink(missing_ok=True)
    for p in WORK.glob("video.*"):
        if p.name != "video.mp4":
            p.replace(WORK / "video.mp4")
            break


def download(kind, item):
    dest = WORK / "video.mp4"
    if kind == "file":
        shutil.copy(item, dest)
    elif "youtube.com" in item or "youtu.be" in item:
        download_youtube(item)
    elif "drive.google.com" in item or "docs.google.com" in item:
        subprocess.run(["gdown", "--fuzzy", item, "-O", str(dest)], check=True)
    else:
        subprocess.run(["curl", "-L", "--fail", "-o", str(dest), item], check=True)
    if not dest.exists() or dest.stat().st_size < 100_000:
        sys.exit("The download is not a video. For Google Drive, set sharing to 'Anyone with the link'.")


def pick():
    WORK.mkdir(exist_ok=True)
    manual = os.environ.get("VIDEO_URL", "").strip()
    if manual:
        kind, item = "manual", manual
    else:
        s = load()
        kind = item = None
        for k, i in candidates():
            if i in s["done"] or s["failed"].get(i, 0) >= MAX_FAILS:
                continue
            kind, item = k, i
            break
        if item is None:
            print("Queue is empty - nothing to do.")
            set_output("has_job", "false")
            return
    JOB.write_text(json.dumps({"kind": kind, "item": item}))
    print(f"Next video ({kind}): {item}")
    download("link" if kind == "manual" else kind, item)
    set_output("has_job", "true")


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
    s["done"].append(j["item"])
    s["failed"].pop(j["item"], None)
    save(s)
    if j["kind"] == "file":
        Path(j["item"]).unlink(missing_ok=True)
    print("Marked as done.")


def fail():
    j = job()
    if not j:
        return
    s = load()
    s["failed"][j["item"]] = s["failed"].get(j["item"], 0) + 1
    save(s)
    print(f"Marked as failed ({s['failed'][j['item']]}/{MAX_FAILS}).")


def remaining():
    s = load()
    n = sum(1 for _, i in candidates()
            if i not in s["done"] and s["failed"].get(i, 0) < MAX_FAILS)
    print(f"{n} movie(s) still waiting in the queue.")
    set_output("more", "true" if n else "false")


if __name__ == "__main__":
    {"pick": pick, "finish": finish, "fail": fail, "remaining": remaining}[sys.argv[1]]()
