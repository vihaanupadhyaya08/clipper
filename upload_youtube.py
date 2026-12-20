#!/usr/bin/env python3
"""Upload Shorts to YouTube, respecting a daily limit.
Usage: python upload_youtube.py output [private|unlisted|public]
Needs env: YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN
Optional env: MAX_UPLOADS_PER_DAY (default 5; YouTube's free API quota allows about 6)"""
import datetime, json, os, sys
from pathlib import Path
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

target = Path(sys.argv[1])
privacy = sys.argv[2] if len(sys.argv) > 2 else "private"
limit = int(os.environ.get("MAX_UPLOADS_PER_DAY", "5"))

STATE = Path("state.json")
state = json.loads(STATE.read_text()) if STATE.exists() else {"done": [], "failed": {}}
today = datetime.date.today().isoformat()
uploads = state.setdefault("uploads", {})
for day in list(uploads):          # forget old days
    if day < (datetime.date.today() - datetime.timedelta(days=7)).isoformat():
        del uploads[day]
used = uploads.get(today, 0)

videos = sorted(target.glob("*.mp4")) if target.is_dir() else [target]

creds = Credentials(
    None,
    refresh_token=os.environ["YT_REFRESH_TOKEN"],
    token_uri="https://oauth2.googleapis.com/token",
    client_id=os.environ["YT_CLIENT_ID"],
    client_secret=os.environ["YT_CLIENT_SECRET"],
    scopes=["https://www.googleapis.com/auth/youtube.upload"],
)
yt = build("youtube", "v3", credentials=creds)

sent = 0
for video in videos:
    if used >= limit:
        print(f"Daily upload limit ({limit}) reached - the rest stay in the download.")
        break
    meta_file = video.with_suffix(".json")
    meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
    is_full_story = video.stem.startswith("full_story")
    title = (meta.get("title") or video.stem.replace("_", " "))[:95]
    description = meta.get("description") or ("" if is_full_story else "#shorts")
    if not is_full_story and "#shorts" not in description.lower():
        description += " #shorts"
    body = {
        "snippet": {"title": title, "description": description, "categoryId": "24"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    try:
        req = yt.videos().insert(part="snippet,status", body=body,
                                 media_body=MediaFileUpload(str(video), chunksize=-1, resumable=True))
        resp = None
        while resp is None:
            _, resp = req.next_chunk()
    except HttpError as e:
        if "quota" in str(e).lower():
            print("YouTube quota used up for today - the rest stay in the download.")
            break
        print(f"Upload failed for {video.name}: {str(e)[:200]}")
        continue
    used += 1
    sent += 1
    uploads[today] = used
    STATE.write_text(json.dumps(state, indent=2))
    print(f"Uploaded ({privacy}): https://youtube.com/shorts/{resp['id']}  <- {video.name}")

print(f"Uploaded {sent} Short(s) this run, {used} today.")
