#!/usr/bin/env python3
"""Upload a video to YouTube. Usage: python upload_youtube.py video.mp4 [private|unlisted|public]
Reads title/description from video.json (written by clipforge.py) if present.
Needs env: YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN"""
import json, os, sys
from pathlib import Path
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

video = Path(sys.argv[1])
privacy = sys.argv[2] if len(sys.argv) > 2 else "private"

meta_file = video.with_suffix(".json")
meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
title = (meta.get("title") or video.stem.replace("_", " "))[:95]
description = meta.get("description") or "#shorts"
if "#shorts" not in description.lower():
    description += " #shorts"

creds = Credentials(
    None,
    refresh_token=os.environ["YT_REFRESH_TOKEN"],
    token_uri="https://oauth2.googleapis.com/token",
    client_id=os.environ["YT_CLIENT_ID"],
    client_secret=os.environ["YT_CLIENT_SECRET"],
    scopes=["https://www.googleapis.com/auth/youtube.upload"],
)
yt = build("youtube", "v3", credentials=creds)
body = {
    "snippet": {"title": title, "description": description, "categoryId": "24"},
    "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
}
req = yt.videos().insert(part="snippet,status", body=body,
                         media_body=MediaFileUpload(str(video), chunksize=-1, resumable=True))
resp = None
while resp is None:
    _, resp = req.next_chunk()
print(f"Uploaded ({privacy}): https://youtube.com/shorts/{resp['id']}")
