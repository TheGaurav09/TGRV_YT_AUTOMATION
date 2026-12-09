import json
import os
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

IST = timezone(timedelta(hours=5, minutes=30))
OUT_DIR = Path("analytics")
JSON_OUT = OUT_DIR / "tgrv_channel_stats.json"
MD_OUT = OUT_DIR / "tgrv_channel_stats.md"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]


def parse_iso8601_duration(duration: str) -> int:
    """Convert YouTube ISO 8601 duration (e.g. PT58S, PT1M12S) to seconds."""
    if not duration:
        return 0
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", duration)
    if not m:
        return 0
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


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


def fetch_tgrv_youtube_stats(creds: Credentials) -> dict:
    youtube = build("youtube", "v3", credentials=creds)
    result = {
        "channel": {},
        "summary": {},
        "posting_hour_performance_ist": [],
        "analytics_last_30d": {},
        "videos": [],
        "error": None,
    }

    ch_resp = youtube.channels().list(
        mine=True, part="snippet,statistics,contentDetails"
    ).execute()
    if not ch_resp.get("items"):
        raise RuntimeError("No YouTube channel found for the configured Google account.")

    ch = ch_resp["items"][0]
    st = ch.get("statistics", {})
    result["channel"] = {
        "id": ch["id"],
        "title": ch["snippet"].get("title", ""),
        "custom_url": ch["snippet"].get("customUrl", ""),
        "published_at": ch["snippet"].get("publishedAt", ""),
        "subscribers": int(st.get("subscriberCount", 0)),
        "total_views": int(st.get("viewCount", 0)),
        "total_videos": int(st.get("videoCount", 0)),
    }

    # Paginate all uploaded video IDs from the channel's uploads playlist
    uploads_pl = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    video_ids = []
    page_token = None
    while True:
        pl_resp = youtube.playlistItems().list(
            playlistId=uploads_pl,
            part="contentDetails",
            maxResults=50,
            pageToken=page_token,
        ).execute()
        for item in pl_resp.get("items", []):
            video_ids.append(item["contentDetails"]["videoId"])
        page_token = pl_resp.get("nextPageToken")
        if not page_token:
            break

    # Fetch full metadata + stats in batches of 50
    videos = []
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        v_resp = youtube.videos().list(
            id=",".join(batch),
            part="snippet,statistics,contentDetails,status",
        ).execute()
        for v in v_resp.get("items", []):
            snip = v.get("snippet", {})
            vst = v.get("statistics", {})
            views = int(vst.get("viewCount", 0))
            likes = int(vst.get("likeCount", 0))
            comments = int(vst.get("commentCount", 0))
            like_rate = round((likes / views) * 100, 2) if views > 0 else 0.0
            comment_rate = round((comments / views) * 100, 2) if views > 0 else 0.0
            eng_rate = round(((likes + comments) / views) * 100, 2) if views > 0 else 0.0

            pub_utc = snip.get("publishedAt", "")
            pub_ist = ""
            pub_hour_ist = None
            if pub_utc:
                try:
                    dt = datetime.fromisoformat(pub_utc.replace("Z", "+00:00")).astimezone(IST)
                    pub_ist = dt.strftime("%Y-%m-%d %H:%M IST")
                    pub_hour_ist = dt.hour
                except Exception:
                    pub_ist = pub_utc

            dur_iso = v.get("contentDetails", {}).get("duration", "")
            dur_sec = parse_iso8601_duration(dur_iso)
            desc = (snip.get("description") or "").strip().replace("\n", " ")

            videos.append({
                "id": v["id"],
                "title": snip.get("title", ""),
                "published_at_ist": pub_ist,
                "publish_hour_ist": pub_hour_ist,
                "duration_iso": dur_iso,
                "duration_sec": dur_sec,
                "privacy": v.get("status", {}).get("privacyStatus", ""),
                "views": views,
                "likes": likes,
                "comments": comments,
                "like_rate_pct": like_rate,
                "comment_rate_pct": comment_rate,
                "engagement_rate_pct": eng_rate,
                "tags": snip.get("tags", []),
                "description_preview": desc[:160],
                "url": f"https://www.youtube.com/shorts/{v['id']}",
            })

    # Optional: YouTube Analytics API v2 for retention & watch time (gracefully skipped if not enabled)
    try:
        yt_analytics = build("youtubeAnalytics", "v2", credentials=creds)
        end_d = datetime.now(IST).strftime("%Y-%m-%d")
        start_30 = (datetime.now(IST) - timedelta(days=30)).strftime("%Y-%m-%d")

        ch_an = yt_analytics.reports().query(
            ids="channel==MINE",
            startDate=start_30,
            endDate=end_d,
            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,likes,comments,shares,subscribersGained,subscribersLost",
        ).execute()
        if ch_an.get("rows"):
            headers = [h["name"] for h in ch_an["columnHeaders"]]
            result["analytics_last_30d"] = dict(zip(headers, ch_an["rows"][0]))

        start_90 = (datetime.now(IST) - timedelta(days=90)).strftime("%Y-%m-%d")
        vid_an = yt_analytics.reports().query(
            ids="channel==MINE",
            startDate=start_90,
            endDate=end_d,
            dimensions="video",
            metrics="averageViewDuration,averageViewPercentage,estimatedMinutesWatched,shares,subscribersGained",
            maxResults=200,
            sort="-estimatedMinutesWatched",
        ).execute()
        an_map = {}
        if vid_an.get("rows"):
            v_headers = [h["name"] for h in vid_an["columnHeaders"]]
            for row in vid_an["rows"]:
                rec = dict(zip(v_headers, row))
                an_map[rec["video"]] = rec

        for v in videos:
            extra = an_map.get(v["id"])
            if extra:
                v["avg_view_duration_sec"] = extra.get("averageViewDuration")
                v["avg_view_pct"] = round(float(extra.get("averageViewPercentage", 0)), 1)
                v["watch_minutes_90d"] = extra.get("estimatedMinutesWatched")
                v["shares_90d"] = extra.get("shares")
                v["subs_gained_90d"] = extra.get("subscribersGained")
    except Exception as ae:
        result["analytics_last_30d"] = {
            "note": f"YouTube Analytics API skipped (optional): {str(ae)[:140]}"
        }

    # Sort videos by views descending
    videos.sort(key=lambda x: (x["views"], x["likes"]), reverse=True)
    result["videos"] = videos

    # Compute summary benchmarks & posting-hour performance for AI analysis
    if videos:
        views_list = [v["views"] for v in videos]
        total_likes = sum(v["likes"] for v in videos)
        total_comments = sum(v["comments"] for v in videos)
        total_video_views = sum(views_list)
        result["summary"] = {
            "videos_fetched": len(videos),
            "total_views_across_fetched": total_video_views,
            "total_likes_across_fetched": total_likes,
            "total_comments_across_fetched": total_comments,
            "avg_views_per_video": round(total_video_views / len(videos), 1),
            "median_views_per_video": round(float(median(views_list)), 1),
            "overall_engagement_rate_pct": round(
                ((total_likes + total_comments) / total_video_views) * 100, 2
            )
            if total_video_views > 0
            else 0.0,
        }

        hour_buckets = defaultdict(list)
        for v in videos:
            if v["publish_hour_ist"] is not None:
                hour_buckets[v["publish_hour_ist"]].append(v["views"])
        hour_perf = []
        for hr, vlist in sorted(hour_buckets.items()):
            hour_perf.append({
                "hour_ist": f"{hr:02d}:00 IST",
                "video_count": len(vlist),
                "avg_views": round(sum(vlist) / len(vlist), 1),
                "median_views": round(float(median(vlist)), 1),
            })
        hour_perf.sort(key=lambda x: x["avg_views"], reverse=True)
        result["posting_hour_performance_ist"] = hour_perf

    return result


def build_markdown_report(report: dict) -> str:
    ch = report.get("channel", {})
    sm = report.get("summary", {})
    an30 = report.get("analytics_last_30d", {})
    videos = report.get("videos", [])
    hours = report.get("posting_hour_performance_ist", [])

    lines = [
        f"# TGRV YouTube Channel Full Stats Report",
        f"- **Generated:** {report['generated_at_ist']}",
        f"- **Channel:** {ch.get('title', 'N/A')} (`{ch.get('custom_url', '')}`)",
        f"- **Subscribers:** {ch.get('subscribers', 0):,} | **Total Views:** {ch.get('total_views', 0):,} | **Total Videos:** {ch.get('total_videos', 0):,}",
        "",
    ]

    if sm:
        lines.extend([
            "## Channel Benchmarks",
            f"- **Videos Fetched:** {sm.get('videos_fetched', 0)}",
            f"- **Average Views / Video:** {sm.get('avg_views_per_video', 0):,.1f} | **Median Views / Video:** {sm.get('median_views_per_video', 0):,.1f}",
            f"- **Total Likes:** {sm.get('total_likes_across_fetched', 0):,} | **Total Comments:** {sm.get('total_comments_across_fetched', 0):,} | **Overall Engagement Rate:** {sm.get('overall_engagement_rate_pct', 0)}%",
            "",
        ])

    if an30 and "note" not in an30:
        lines.extend([
            "## Last 30 Days Analytics (YouTube Analytics API)",
            f"- **Views:** {an30.get('views', 0):,} | **Watch Minutes:** {an30.get('estimatedMinutesWatched', 0):,}",
            f"- **Avg View Duration:** {an30.get('averageViewDuration', 0)}s | **Avg Retention:** {an30.get('averageViewPercentage', 0)}%",
            f"- **Shares:** {an30.get('shares', 0):,} | **Subs Gained:** +{an30.get('subscribersGained', 0)} | **Subs Lost:** -{an30.get('subscribersLost', 0)}",
            "",
        ])
    elif an30.get("note"):
        lines.extend([f"> Note: {an30['note']}", ""])

    if hours:
        lines.extend([
            "## Posting Time Performance (IST)",
            "| Hour (IST) | Videos | Avg Views | Median Views |",
            "|---|---:|---:|---:|",
        ])
        for h in hours:
            lines.append(
                f"| {h['hour_ist']} | {h['video_count']} | {h['avg_views']:,.1f} | {h['median_views']:,.1f} |"
            )
        lines.append("")

    has_retention = any("avg_view_pct" in v for v in videos)
    lines.append(f"## All Videos ({len(videos)} total, sorted by views)")
    if has_retention:
        lines.append(
            "| # | Title | Published (IST) | Dur (s) | Views | Likes | Comments | Eng % | Avg Ret % | Subs + | URL |"
        )
        lines.append("|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|")
    else:
        lines.append(
            "| # | Title | Published (IST) | Dur (s) | Views | Likes | Comments | Eng % | URL |"
        )
        lines.append("|---:|---|---|---:|---:|---:|---:|---:|---|")

    for idx, v in enumerate(videos, 1):
        safe_title = (v["title"] or "").replace("|", "-").strip()
        if has_retention:
            ret = v.get("avg_view_pct", "-")
            subs = v.get("subs_gained_90d", "-")
            lines.append(
                f"| {idx} | {safe_title} | {v['published_at_ist']} | {v['duration_sec']} | "
                f"{v['views']:,} | {v['likes']:,} | {v['comments']:,} | {v['engagement_rate_pct']}% | "
                f"{ret} | {subs} | {v['url']} |"
            )
        else:
            lines.append(
                f"| {idx} | {safe_title} | {v['published_at_ist']} | {v['duration_sec']} | "
                f"{v['views']:,} | {v['likes']:,} | {v['comments']:,} | {v['engagement_rate_pct']}% | "
                f"{v['url']} |"
            )

    return "\n".join(lines) + "\n"


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    creds = get_google_credentials()
    data = fetch_tgrv_youtube_stats(creds)

    report = {
        "generated_at_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M IST"),
        **data,
    }

    JSON_OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md_text = build_markdown_report(report)
    MD_OUT.write_text(md_text, encoding="utf-8")

    # Also publish to GitHub Actions Step Summary if running in Actions
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        try:
            with open(step_summary, "a", encoding="utf-8") as f:
                f.write(md_text)
        except Exception:
            pass

    ch = report["channel"]
    print(
        f"Exported TGRV YouTube stats for '{ch.get('title')}' "
        f"({len(report['videos'])} videos, {ch.get('subscribers', 0):,} subs, "
        f"{ch.get('total_views', 0):,} total views)."
    )
    print(f"Saved: {JSON_OUT} and {MD_OUT}")


if __name__ == "__main__":
    main()
