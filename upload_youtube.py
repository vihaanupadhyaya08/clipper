#!/usr/bin/env python3
"""Upload ClipForge videos to YouTube and schedule them one per day at 3:00 PM IST.

Usage: python upload_youtube.py output [private|unlisted|public]

What it uploads: the full-story video first, then the top TOP_N Shorts ranked by rating.
Each one is uploaded as private with a publish date, one per day, so YouTube publishes it for you.
The next free day is remembered in state.json, so the next movie continues where this one ended.

Needs env: YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN
Optional env:
  SCHEDULE=on|off          (default on; off = publish at once with the privacy given on the command line)
  TOP_N=10                 how many Shorts to upload (best rating first)
  SCHEDULE_HOUR_IST=15     SCHEDULE_MINUTE_IST=0
  MAX_UPLOADS_PER_DAY=0    0 = no limit
"""
import datetime
import json
import os
import sys
from datetime import timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

IST = ZoneInfo("Asia/Kolkata")
target = Path(sys.argv[1])
privacy = sys.argv[2] if len(sys.argv) > 2 else "private"
SCHEDULE = os.environ.get("SCHEDULE", "on").strip().lower() == "on"
TOP_N = int(os.environ.get("TOP_N", "10"))
HOUR = int(os.environ.get("SCHEDULE_HOUR_IST", "15"))
MINUTE = int(os.environ.get("SCHEDULE_MINUTE_IST", "0"))
LIMIT = int(os.environ.get("MAX_UPLOADS_PER_DAY", "0"))

STATE = Path("state.json")
state = json.loads(STATE.read_text()) if STATE.exists() else {"done": [], "failed": {}}
today = datetime.date.today().isoformat()
uploads = state.setdefault("uploads", {})
used = uploads.get(today, 0)


def save():
    STATE.write_text(json.dumps(state, indent=2))


def read_meta(video):
    f = video.with_suffix(".json")
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def rating(video):
    try:
        return float(read_meta(video).get("score", 0))
    except Exception:
        return 0.0


def first_free_slot():
    """The next day at the chosen time (IST) that has no video scheduled yet."""
    now = datetime.datetime.now(timezone.utc)
    earliest = now + timedelta(minutes=90)
    saved = state.get("next_slot")
    if saved:
        try:
            dt = datetime.datetime.fromisoformat(saved)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= earliest:
                return dt
        except Exception:
            pass
    slot = datetime.datetime.now(IST).replace(hour=HOUR, minute=MINUTE, second=0, microsecond=0)
    while slot.astimezone(timezone.utc) < earliest:
        slot += timedelta(days=1)
    return slot.astimezone(timezone.utc)


# ---- what to upload: the full story first, then the best-rated Shorts
videos = []
story = target / "full_story.mp4"
if target.is_dir():
    if story.exists():
        videos.append(story)
    shorts = sorted(target.glob("short_*.mp4"), key=lambda p: (-rating(p), p.name))
    videos += shorts[:TOP_N]
else:
    videos = [target]
print(f"Uploading {len(videos)} video(s): " + ", ".join(v.name for v in videos), flush=True)

credit_file = Path("work_in/credit.txt")
credit = credit_file.read_text(encoding="utf-8").strip() if credit_file.exists() else ""

creds = Credentials(
    None,
    refresh_token=os.environ["YT_REFRESH_TOKEN"],
    token_uri="https://oauth2.googleapis.com/token",
    client_id=os.environ["YT_CLIENT_ID"],
    client_secret=os.environ["YT_CLIENT_SECRET"],
    scopes=["https://www.googleapis.com/auth/youtube.upload"],
)
yt = build("youtube", "v3", credentials=creds)


def send(video, body):
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(str(video), chunksize=-1, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp


slot = first_free_slot() if SCHEDULE else None
sent = 0
for video in videos:
    if LIMIT and used >= LIMIT:
        print(f"Daily upload limit ({LIMIT}) reached - the rest stay in the download.")
        break
    meta = read_meta(video)
    is_full_story = video.stem.startswith("full_story")
    title = (meta.get("title") or video.stem.replace("_", " "))[:95]
    description = meta.get("description") or ("" if is_full_story else "#shorts")
    if not is_full_story and "#shorts" not in description.lower():
        description += " #shorts"
    if credit:
        description += "\n\n" + credit
    status = {"selfDeclaredMadeForKids": False}
    if SCHEDULE:
        status["privacyStatus"] = "private"
        status["publishAt"] = slot.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        status["privacyStatus"] = privacy
    body = {"snippet": {"title": title, "description": description, "categoryId": "24"}, "status": status}
    try:
        try:
            resp = send(video, body)
        except HttpError as e:
            text = str(e)
            if SCHEDULE and "publishat" in text.lower():
                print("  YouTube refused the publish date - uploading it as private instead.", flush=True)
                body["status"].pop("publishAt", None)
                resp = send(video, body)
            else:
                raise
    except HttpError as e:
        if "quota" in str(e).lower():
            print("YouTube quota used up - the rest stay in the download.", flush=True)
            break
        print(f"Upload failed for {video.name}: {str(e)[:200]}", flush=True)
        continue
    used += 1
    sent += 1
    uploads[today] = used
    when = ""
    if SCHEDULE:
        when = "  scheduled for " + slot.astimezone(IST).strftime("%a %d %b %Y, %I:%M %p IST")
        slot += timedelta(days=1)
        state["next_slot"] = slot.isoformat()
    save()
    print(f"Uploaded: https://youtube.com/watch?v={resp['id']}  <- {video.name}{when}", flush=True)

print(f"Uploaded {sent} video(s) this run.", flush=True)
