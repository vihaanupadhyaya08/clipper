#!/usr/bin/env python3
"""Finds horror movies and short films that are legally free to reuse, best first.

Sources (only content that carries a reuse licence):
  * YouTube videos marked "Creative Commons" (needs a free YouTube API key: secret YT_API_KEY)
  * Internet Archive films that are public domain or Creative Commons (no key needed)

Topics come from topics.txt (one per line). Results are ranked by views / downloads.
"""
import json
import os
import random
import re
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_TOPICS = [
    "SCP Foundation",
    "SCP short film",
    "found footage horror short film",
    "analog horror",
    "creepypasta short film",
    "liminal space horror",
]
UA = {"User-Agent": "ClipForge/1.0 (+https://github.com)"}
MIN_SECONDS = 300      # 5 minutes
MAX_SECONDS = 7200     # 2 hours


def _get_json(url, timeout=40):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def load_topics(path="topics.txt"):
    p = Path(path)
    topics = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                topics.append(line)
    return topics or list(DEFAULT_TOPICS)


def iso_seconds(d):
    """'PT1H2M3S' -> seconds."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", d or "")
    if not m:
        return 0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return days * 86400 + h * 3600 + mi * 60 + s


def youtube_cc(topic, key, log):
    """YouTube videos with a Creative Commons licence, most viewed first."""
    out = []
    for dur in ("long", "medium"):
        params = urllib.parse.urlencode({
            "part": "snippet", "type": "video", "q": topic, "videoLicense": "creativeCommon",
            "videoDuration": dur, "order": "viewCount", "maxResults": 15,
            "relevanceLanguage": "en", "key": key,
        })
        try:
            data = _get_json("https://www.googleapis.com/youtube/v3/search?" + params)
            ids = [it["id"]["videoId"] for it in data.get("items", [])
                   if it.get("id", {}).get("videoId")]
            if not ids:
                continue
            vparams = urllib.parse.urlencode({
                "part": "snippet,contentDetails,statistics,status", "id": ",".join(ids), "key": key})
            details = _get_json("https://www.googleapis.com/youtube/v3/videos?" + vparams)
        except Exception as e:
            log(f"  YouTube search for '{topic}' failed: {str(e)[:120]}")
            continue
        for v in details.get("items", []):
            if v.get("status", {}).get("license") != "creativeCommon":
                continue
            secs = iso_seconds(v.get("contentDetails", {}).get("duration"))
            if not (MIN_SECONDS <= secs <= MAX_SECONDS):
                continue
            sn = v.get("snippet", {})
            out.append({
                "source": "youtube",
                "url": f"https://www.youtube.com/watch?v={v['id']}",
                "page": f"https://www.youtube.com/watch?v={v['id']}",
                "title": sn.get("title", ""),
                "author": sn.get("channelTitle", ""),
                "license": "Creative Commons Attribution (CC BY)",
                "views": int(v.get("statistics", {}).get("viewCount", 0) or 0),
                "minutes": round(secs / 60),
            })
    return out


def archive_free(topic, log):
    """Internet Archive films that are public domain or Creative Commons, most downloaded first."""
    out = []
    words = re.findall(r"[A-Za-z0-9]+", topic)
    queries = []
    if words:
        queries.append("(" + " OR ".join(words) + ") AND (horror OR scary OR creepy OR ghost OR monster)")
    queries.append("horror")
    for text in queries:
        q = (f"({text}) AND mediatype:movies AND "
             "(licenseurl:*publicdomain* OR licenseurl:*creativecommons*)")
        params = urllib.parse.urlencode([
            ("q", q), ("fl[]", "identifier"), ("fl[]", "title"), ("fl[]", "downloads"),
            ("fl[]", "creator"), ("fl[]", "licenseurl"), ("rows", "12"), ("page", "1"),
            ("output", "json"), ("sort[]", "downloads desc")])
        try:
            docs = _get_json("https://archive.org/advancedsearch.php?" + params)["response"]["docs"]
        except Exception as e:
            log(f"  Internet Archive search for '{topic}' failed: {str(e)[:120]}")
            continue
        for d in docs:
            ident = d.get("identifier")
            if not ident:
                continue
            try:
                meta = _get_json(f"https://archive.org/metadata/{urllib.parse.quote(ident)}")
            except Exception:
                continue
            best = None
            for f in meta.get("files", []):
                name = f.get("name", "")
                if not name.lower().endswith((".mp4", ".mkv", ".m4v")):
                    continue
                try:
                    size = int(f.get("size", 0))
                    secs = float(f.get("length", 0) or 0)
                except Exception:
                    continue
                if size > 3_500_000_000 or size < 20_000_000:
                    continue
                if secs and not (MIN_SECONDS <= secs <= MAX_SECONDS):
                    continue
                if best is None or size > best[0]:
                    best = (size, name, secs)
            if not best:
                continue
            lic = str(d.get("licenseurl", ""))
            out.append({
                "source": "archive",
                "url": f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(best[1])}",
                "page": f"https://archive.org/details/{ident}",
                "title": d.get("title", ident),
                "author": d.get("creator", "") if isinstance(d.get("creator", ""), str) else "",
                "license": "public domain" if "publicdomain" in lic else "Creative Commons",
                "views": int(d.get("downloads", 0) or 0),
                "minutes": round(best[2] / 60) if best[2] else 0,
            })
        if out:
            break
    return out


def credit_text(c):
    if c["source"] == "youtube":
        return (f'Source: "{c["title"]}" by {c["author"]} on YouTube ({c["page"]}), '
                f'licensed under {c["license"]}. This video is an edited, narrated recap.')
    return (f'Source: "{c["title"]}" via the Internet Archive ({c["page"]}), {c["license"]}. '
            "This video is an edited, narrated recap.")


def candidates(state, log=print, max_topics=3):
    """Ranked list of movies that are free to reuse and not processed yet (best first)."""
    key = os.environ.get("YT_API_KEY", "").strip()
    topics = load_topics()
    random.shuffle(topics)
    found, seen = [], set()
    skip = set(state.get("done", [])) | {u for u, n in state.get("failed", {}).items() if n >= 3}
    for topic in topics[:max_topics]:
        log(f"Looking for free-to-use horror about: {topic}")
        batch = []
        if key:
            batch += youtube_cc(topic, key, log)
        batch += archive_free(topic, log)
        for c in batch:
            if c["url"] in seen or c["url"] in skip:
                continue
            seen.add(c["url"])
            found.append(c)
    # YouTube downloads from GitHub are often blocked unless cookies are set, so try Archive first then
    cookies = bool(os.environ.get("YT_COOKIES", "").strip())
    order = ["youtube", "archive"] if cookies else ["archive", "youtube"]
    found.sort(key=lambda c: (order.index(c["source"]), -c["views"]))
    for c in found[:8]:
        log(f"  candidate: {c['title'][:60]} | {c['source']} | {c['views']} views | {c['minutes']} min | {c['license']}")
    return found[:8]
