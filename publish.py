import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from PIL import Image
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

IST = timezone(timedelta(hours=5, minutes=30))
LOG_DOC_ID = "1MMOogRfem_uP_5DH8njDqa_2DcZRSsUGIYMkqMSsLOs"
STATE_FILE = Path("posted_state.json")

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]

CREDIT_PREFIXES = (
    "credits:",
    "research:",
    "footage:",
    "visuals:",
    "archival images:",
    "representative footage:",
    "music:",
)


def get_google_credentials() -> Credentials:
    creds = Credentials(
        token=None,
        refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"].strip(),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GOOGLE_CLIENT_ID"].strip(),
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"].strip(),
        scopes=SCOPES,
    )
    creds.refresh(Request())
    return creds


def extract_drive_file_id(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"/file/d/([a-zA-Z0-9_-]+)", url)
    if m:
        return m.group(1)
    m = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", url)
    return m.group(1) if m else ""


def match_episode_heading(text: str) -> tuple[str, str] | None:
    """Match both classic 'EP38 | Title' and Daily Shorts 'TGRV-2026-12-03 | Title' headings."""
    m_ep = re.match(r"^EP(\d+)\s*\|\s*(.+)$", text, re.IGNORECASE)
    if m_ep:
        ep_num = int(m_ep.group(1))
        return f"ep{ep_num:02d}", m_ep.group(2).strip()

    m_tgrv = re.match(r"^(TGRV-[A-Za-z0-9_-]+)\s*\|\s*(.+)$", text, re.IGNORECASE)
    if m_tgrv:
        return m_tgrv.group(1).lower(), m_tgrv.group(2).strip()

    return None


def parse_tgrv_doc(docs_svc) -> list[dict]:
    doc = docs_svc.documents().get(documentId=LOG_DOC_ID).execute()
    episodes = []
    current = None

    for item in doc.get("body", {}).get("content", []):
        if "paragraph" not in item:
            continue
        end_idx = item.get("endIndex", 1)
        para = item["paragraph"]
        style_type = para.get("paragraphStyle", {}).get("namedStyleType", "")

        parts = []
        labeled_links = []
        for elem in para.get("elements", []):
            tr = elem.get("textRun")
            if not tr:
                continue
            content = tr.get("content", "")
            parts.append(content)
            url = tr.get("textStyle", {}).get("link", {}).get("url")
            if url:
                labeled_links.append((content.strip().lower(), url))

        text = "".join(parts).strip()

        # Section dividers like '# Daily Shorts' close out the previous episode cleanly
        if style_type == "HEADING_1":
            if current:
                episodes.append(current)
                current = None
            continue

        matched = match_episode_heading(text)
        if matched:
            if current:
                episodes.append(current)
            ep_key, ep_title = matched
            current = {
                "episode_key": ep_key,
                "title": ep_title,
                "description": "",
                "hashtags": "",
                "credits_lines": [],
                "video_file_id": "",
                "thumbnail_file_id": "",
                "already_posted_in_doc": False,
                "insert_index": max(1, end_idx - 1),
            }
            continue

        if not current or not text:
            continue

        current["insert_index"] = max(1, end_idx - 1)
        lower = text.lower()

        if "youtube publishing status" in lower or "social publishing status" in lower:
            current["already_posted_in_doc"] = True
            continue

        if labeled_links and ("final video" in lower or "thumbnail" in lower):
            for label, url in labeled_links:
                fid = extract_drive_file_id(url)
                if not fid:
                    continue
                if "video" in label and not current["video_file_id"]:
                    current["video_file_id"] = fid
                elif "thumbnail" in label and not current["thumbnail_file_id"]:
                    current["thumbnail_file_id"] = fid
            continue

        if text.startswith("#"):
            current["hashtags"] = text
        elif any(lower.startswith(p) for p in CREDIT_PREFIXES):
            current["credits_lines"].append(text)
        elif not current["description"]:
            current["description"] = text
        elif not current["hashtags"] and not current["credits_lines"] and not current["video_file_id"]:
            current["description"] = (current["description"] + "\n" + text).strip()

    if current:
        episodes.append(current)

    for ep in episodes:
        ep["credits"] = "\n".join(ep["credits_lines"]).strip()
    return episodes


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"posted": {}}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def fetch_recent_youtube_performance(youtube_svc) -> list[dict]:
    recent = []
    try:
        ch = youtube_svc.channels().list(mine=True, part="contentDetails").execute()
        items = ch.get("items", [])
        if items:
            uploads_pl = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
            pl_items = youtube_svc.playlistItems().list(
                playlistId=uploads_pl, part="contentDetails", maxResults=8
            ).execute()
            vids = [i["contentDetails"]["videoId"] for i in pl_items.get("items", [])]
            if vids:
                v_resp = youtube_svc.videos().list(
                    id=",".join(vids), part="snippet,statistics"
                ).execute()
                for v in v_resp.get("items", []):
                    recent.append({
                        "title": v["snippet"]["title"][:80],
                        "views": int(v["statistics"].get("viewCount", 0)),
                        "likes": int(v["statistics"].get("likeCount", 0)),
                    })
    except Exception as e:
        print(f"Warning: YouTube analytics fetch skipped: {e}")
    return recent


def select_episode_with_gemini(candidates: list[dict], recent_perf: list[dict]) -> tuple[dict, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    now_ist = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST (%A)")

    compact = [
        {
            "key": c["episode_key"],
            "title": c["title"],
            "hashtags": c["hashtags"],
            "description": c["description"][:160],
        }
        for c in candidates
    ]

    if api_key:
        prompt = (
            "You are the YouTube Shorts programming director for TGRV LABS (short science, "
            "engineering, business, and history documentaries).\n"
            f"Current slot: {now_ist}\n"
            f"Recent channel uploads: {json.dumps(recent_perf)}\n"
            f"Unposted verified episodes: {json.dumps(compact)}\n\n"
            "Pick the SINGLE best episode key for this time slot. Prioritize strong curiosity hooks, "
            "keep topic variety from recent uploads, and lean toward themes performing well.\n"
            'Return ONLY valid JSON: {"chosen_key": "<key>", "reason": "<1 concise sentence>"}'
        )
        try:
            resp = None
            for model_name in ("gemini-3.8-flash", "gemini-3.5-flash"):
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}",
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3},
                    },
                    timeout=90,
                )
                if r.ok:
                    resp = r
                    break
                print(f"Gemini {model_name} HTTP {r.status_code}: {r.text[:180]}")

            if resp and resp.ok:
                raw_text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                choice = json.loads(raw_text)
                chosen_key = choice.get("chosen_key")
                for c in candidates:
                    if c["episode_key"] == chosen_key:
                        return c, choice.get("reason", "Selected by Gemini AI")
        except Exception as e:
            print(f"Gemini AI selection fallback triggered: {e}")

    return candidates[0], "Deterministic queue order fallback"


def download_drive_file(drive_svc, file_id: str, dest_path: Path) -> Path:
    req = drive_svc.files().get_media(fileId=file_id, supportsAllDrives=True)
    with open(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, req)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return dest_path


def ensure_jpeg_thumbnail(thumb_path: Path | None) -> Path | None:
    if not thumb_path or not thumb_path.exists():
        return None
    jpg_path = thumb_path.with_suffix(".jpg")
    with Image.open(thumb_path) as img:
        img.convert("RGB").save(jpg_path, format="JPEG", quality=92, optimize=True)
    return jpg_path


def build_description(ep: dict) -> str:
    blocks = [ep["description"]]
    if ep["hashtags"]:
        blocks.append(ep["hashtags"])
    if ep["credits"]:
        blocks.append(ep["credits"])
    return "\n\n".join(b for b in blocks if b).strip()[:4900]


def publish_youtube(youtube_svc, ep: dict, video_path: Path, thumb_path: Path | None) -> dict:
    title = ep["title"][:100]
    desc = build_description(ep)
    body = {
        "snippet": {
            "title": title,
            "description": desc,
            "categoryId": "27",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": False,
            "hasPaidProductPlacement": False,
        },
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = youtube_svc.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()

    yt_id = resp["id"]

    # Wait for YouTube Shorts processing to finish before setting custom thumbnail
    for attempt in range(18):
        v_check = youtube_svc.videos().list(part="processingDetails,status", id=yt_id).execute()
        v_item = v_check["items"][0]
        proc = v_item.get("processingDetails", {}).get("processingStatus", "")
        print(f"YouTube processing poll #{attempt + 1}: {proc}")
        if proc in ("succeeded", "failed", "terminated"):
            break
        time.sleep(10)

    thumb_set = False
    jpg_thumb = ensure_jpeg_thumbnail(thumb_path)
    if jpg_thumb and jpg_thumb.exists():
        try:
            youtube_svc.thumbnails().set(
                videoId=yt_id,
                media_body=MediaFileUpload(str(jpg_thumb), mimetype="image/jpeg"),
            ).execute()
            thumb_set = True
            print(f"YouTube custom thumbnail SET for {yt_id}")
        except Exception as te:
            print(f"Warning: YouTube thumbnail upload failed: {te}")

    verify = youtube_svc.videos().list(part="status,snippet", id=yt_id).execute()
    v_item = verify["items"][0]
    status_info = v_item["status"]
    if status_info.get("privacyStatus") != "public" or status_info.get("madeForKids") is True:
        raise RuntimeError(f"YouTube verification mismatch: {status_info}")

    return {
        "status": "LIVE",
        "id": yt_id,
        "url": f"https://www.youtube.com/shorts/{yt_id}",
        "thumbnail_set": thumb_set,
    }


def append_status_to_doc(docs_svc, ep: dict, yt_res: dict, ai_reason: str, now_str: str):
    thumb_note = "Custom Thumbnail SET" if yt_res.get("thumbnail_set") else "Default Thumbnail"
    block_text = (
        f"\nYouTube Publishing Status ({now_str})\n"
        f"- AI Selection Note: {ai_reason}\n"
        f"- YouTube Shorts: LIVE (Verified, {thumb_note}) | ID: {yt_res['id']} | URL: {yt_res['url']}\n"
    )
    docs_svc.documents().batchUpdate(
        documentId=LOG_DOC_ID,
        body={
            "requests": [
                {
                    "insertText": {
                        "location": {"index": ep["insert_index"]},
                        "text": block_text,
                    }
                }
            ]
        },
    ).execute()


def main():
    dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
    creds = get_google_credentials()
    drive_svc = build("drive", "v3", credentials=creds)
    docs_svc = build("docs", "v1", credentials=creds)
    youtube_svc = build("youtube", "v3", credentials=creds)

    all_eps = parse_tgrv_doc(docs_svc)
    state = load_state()

    posted_video_ids = {
        v.get("video_file_id")
        for v in state["posted"].values()
        if v.get("youtube", {}).get("status") == "LIVE"
    }

    candidates = []
    for ep in all_eps:
        if not ep["video_file_id"]:
            continue
        if ep["already_posted_in_doc"]:
            continue
        if state["posted"].get(ep["episode_key"], {}).get("youtube", {}).get("status") == "LIVE":
            continue
        if ep["video_file_id"] in posted_video_ids:
            continue
        candidates.append(ep)

    print(f"Found {len(candidates)} unposted verified episode(s) in TGRV LABS Publishing Log.")
    if not candidates:
        print("No unposted episodes available. Exiting cleanly.")
        return

    recent_perf = fetch_recent_youtube_performance(youtube_svc)
    chosen, ai_reason = select_episode_with_gemini(candidates, recent_perf)
    print(f"Chosen episode: {chosen['episode_key']} — {chosen['title']}")
    print(f"Video ID: {chosen['video_file_id']} | Thumbnail ID: {chosen['thumbnail_file_id']}")
    print(f"AI Reason: {ai_reason}")

    if dry_run:
        print("DRY_RUN=true — skipping upload and doc update.")
        return

    tmp_dir = Path("/tmp/tgrv_publish")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    video_path = download_drive_file(drive_svc, chosen["video_file_id"], tmp_dir / f"{chosen['episode_key']}.mp4")
    thumb_path = None
    if chosen["thumbnail_file_id"]:
        thumb_path = download_drive_file(drive_svc, chosen["thumbnail_file_id"], tmp_dir / f"{chosen['episode_key']}_thumb.png")

    yt_res = publish_youtube(youtube_svc, chosen, video_path, thumb_path)
    print(f"YouTube LIVE: {yt_res['url']}")

    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    state["posted"][chosen["episode_key"]] = {
        "title": chosen["title"],
        "video_file_id": chosen["video_file_id"],
        "thumbnail_file_id": chosen["thumbnail_file_id"],
        "posted_at_ist": now_str,
        "ai_reason": ai_reason,
        "youtube": yt_res,
    }
    save_state(state)
    append_status_to_doc(docs_svc, chosen, yt_res, ai_reason, now_str)
    print("TGRV LABS Publishing Log updated with YouTube Publishing Status.")


if __name__ == "__main__":
    main()
