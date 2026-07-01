#!/usr/bin/env python3
"""
Social Media Analytics — pulls Keizzer's own posts/comments from X and LinkedIn,
computes engagement metrics, and writes a dashboard to the Google Sheets "Analytics" tab.

Usage:
  python3 scripts/update_analytics_sheet.py          # full run
  python3 scripts/update_analytics_sheet.py --days 5 # past N business days (default 5)
  python3 scripts/update_analytics_sheet.py --dry-run # fetch data, print, don't write sheet

Limitations (documented):
  - X: full metrics (views, likes, retweets, replies, quotes, bookmarks) ✓
  - LinkedIn: reactions, comments, reposts ONLY — impressions are private (LinkedIn shows
    them to you in-app but they're not accessible via any API without LinkedIn Marketing API)
  - Demographics: not available on either platform without paid API access
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
import urllib.parse
from datetime import date, timedelta, datetime

PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
PROFILE_FILE = os.path.join(PROJECT_ROOT, "config/my-profile.json")
SHEETS_CONFIG = os.path.join(PROJECT_ROOT, "config/sheets-config.json")
SA_FILE = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
APIFY_BASE = "https://api.apify.com/v2"
APIFY_KEY = os.environ.get("APIFY_API_KEY", "")
TWEET_ACTOR = "61RPP7dywgiy0JPD0"       # apidojo~tweet-scraper V2
LI_POSTS_ACTOR = "A3cAPGpwBEG8RJwse"   # LinkedIn Profile Posts Scraper (No Cookies)
ANALYTICS_TAB = "Analytics"


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def last_n_business_days(n):
    """Return list of date objects for last N business days (Mon–Fri), most recent first."""
    days = []
    d = date.today()
    while len(days) < n:
        d -= timedelta(days=1)
        if d.weekday() < 5:  # 0=Mon … 4=Fri
            days.append(d)
    return days


def is_within_days(date_str, cutoff_date):
    """Return True if date_str (ISO or Twitter/LinkedIn timestamp) is on or after cutoff."""
    if not date_str:
        return False
    try:
        # Try common formats
        for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ",
                    "%a %b %d %H:%M:%S +0000 %Y", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(date_str[:25], fmt[:len(date_str[:25])])
                return dt.date() >= cutoff_date
            except ValueError:
                continue
        # Try parsing just the date prefix
        d = date.fromisoformat(date_str[:10])
        return d >= cutoff_date
    except Exception:
        return True  # include if we can't parse


# ---------------------------------------------------------------------------
# Apify helpers
# ---------------------------------------------------------------------------

def apify_post(path, body):
    url = f"{APIFY_BASE}{path}?token={APIFY_KEY}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data,
                                  headers={"Content-Type": "application/json"},
                                  method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def apify_get(path):
    url = f"{APIFY_BASE}{path}?token={APIFY_KEY}"
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read())


def poll_run(run_id, timeout=300):
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = apify_get(f"/actor-runs/{run_id}")
        status = info["data"]["status"]
        if status == "SUCCEEDED":
            return info["data"]["defaultDatasetId"]
        if status in ("FAILED", "ABORTED", "TIMED-OUT"):
            raise RuntimeError(f"Apify run {run_id} ended: {status}")
        time.sleep(6)
    raise TimeoutError(f"Run {run_id} timed out")


def fetch_dataset(dataset_id):
    url = f"{APIFY_BASE}/datasets/{dataset_id}/items?token={APIFY_KEY}&format=json&limit=200"
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read())


# ---------------------------------------------------------------------------
# X / Twitter data fetch
# ---------------------------------------------------------------------------

def fetch_x_posts(x_url, cutoff_date):
    """Fetch Keizzer's own X posts. Returns list of dicts with metrics."""
    print(f"  Fetching X posts from {x_url} ...", flush=True)
    payload = {
        "startUrls": [{"url": x_url}],
        "maxItems": 50,
        "includeReplies": True,
        "includeRetweets": False
    }
    resp = apify_post(f"/acts/{TWEET_ACTOR}/runs", payload)
    run_id = resp["data"]["id"]
    print(f"    run {run_id} ...", flush=True)
    dataset_id = poll_run(run_id)
    items = fetch_dataset(dataset_id)

    x_handle_clean = x_url.rstrip("/").split("/")[-1].lower()
    posts = []
    for item in items:
        if item.get("noResults"):
            continue
        created = item.get("createdAt", "")
        if not is_within_days(created, cutoff_date):
            continue
        author = item.get("author", {})
        # Only include posts BY Keizzer (not mentions)
        item_handle = author.get("userName", "").lower()
        if item_handle and item_handle != x_handle_clean:
            continue

        text = item.get("text", "")
        posts.append({
            "platform": "X",
            "date": created[:10] if created else "",
            "content_preview": text[:100].replace("\n", " ") if text else "",
            "url": item.get("url", ""),
            "type": "reply" if text.startswith("@") else "post",
            "views": item.get("viewCount", 0) or 0,
            "likes": item.get("likeCount", 0) or 0,
            "retweets": item.get("retweetCount", 0) or 0,
            "replies": item.get("replyCount", 0) or 0,
            "quotes": item.get("quoteCount", 0) or 0,
            "bookmarks": item.get("bookmarkCount", 0) or 0,
        })

    print(f"    {len(posts)} X posts in date range", flush=True)
    return posts


def x_engagement_rate(post):
    views = post.get("views", 0)
    if not views:
        return 0.0
    engagements = post["likes"] + post["retweets"] + post["replies"] + post["quotes"]
    return round(engagements / views * 100, 2)


# ---------------------------------------------------------------------------
# LinkedIn data fetch
# ---------------------------------------------------------------------------

def fetch_linkedin_posts(li_url, cutoff_date):
    """Fetch Keizzer's LinkedIn posts with reaction/comment/share counts."""
    print(f"  Fetching LinkedIn posts from {li_url} ...", flush=True)
    payload = {
        "profileUrls": [li_url],
        "maxPosts": 20
    }
    resp = apify_post(f"/acts/{LI_POSTS_ACTOR}/runs", payload)
    run_id = resp["data"]["id"]
    print(f"    run {run_id} ...", flush=True)
    dataset_id = poll_run(run_id, timeout=300)
    items = fetch_dataset(dataset_id)

    posts = []
    for item in items:
        if not item or item.get("error"):
            continue
        # postedAt is a dict: {"date": "2026-06-22T12:56:54.089Z", "timestamp": ...}
        posted_at = item.get("postedAt") or {}
        if isinstance(posted_at, dict):
            created = posted_at.get("date", "") or ""
        else:
            created = str(posted_at)
        if not created:
            created = item.get("date", "") or item.get("publishedAt", "") or item.get("createdAt", "") or ""
        if created and not is_within_days(created, cutoff_date):
            continue

        text = item.get("content", "") or item.get("text", "") or ""
        engagement = item.get("engagement", {}) or {}
        reactions = engagement.get("likes", 0) or 0
        comments = engagement.get("comments", 0) or 0
        reposts = (engagement.get("reposts", 0) or engagement.get("reshares", 0)
                   or item.get("repostsCount", 0) or 0)

        posts.append({
            "platform": "LinkedIn",
            "date": str(created)[:10] if created else date.today().isoformat(),
            "content_preview": text[:100].replace("\n", " ") if text else "",
            "url": item.get("linkedinUrl", "") or item.get("url", "") or item.get("postUrl", "") or "",
            "type": "post",
            "views": 0,  # impressions not available via API
            "likes": reactions,
            "retweets": reposts,
            "replies": comments,
            "quotes": 0,
            "bookmarks": 0,
        })

    print(f"    {len(posts)} LinkedIn posts in date range", flush=True)
    return posts


# ---------------------------------------------------------------------------
# Google Sheets auth
# ---------------------------------------------------------------------------

def get_access_token():
    """JWT-based service account auth. Returns bearer token."""
    import base64, time as t
    with open(SA_FILE) as f:
        sa = json.load(f)

    now = int(t.time())
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "RS256", "typ": "JWT"}).encode()
    ).rstrip(b"=").decode()
    claims = base64.urlsafe_b64encode(json.dumps({
        "iss": sa["client_email"],
        "scope": "https://www.googleapis.com/auth/spreadsheets",
        "aud": "https://oauth2.googleapis.com/token",
        "exp": now + 3600,
        "iat": now
    }).encode()).rstrip(b"=").decode()

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.backends import default_backend
    key = serialization.load_pem_private_key(
        sa["private_key"].encode(), password=None, backend=default_backend()
    )
    sig = base64.urlsafe_b64encode(
        key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    ).rstrip(b"=").decode()

    jwt = f"{header}.{claims}.{sig}"
    resp = urllib.request.urlopen(urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt
        }).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"}
    ))
    return json.loads(resp.read())["access_token"]


def sheets_request(method, path, body=None, token=None):
    url = f"https://sheets.googleapis.com/v4/spreadsheets{path}"
    data = json.dumps(body).encode() if body else None
    headers = {"Authorization": f"Bearer {token}"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def ensure_analytics_tab(spreadsheet_id, token):
    """Create Analytics tab if it doesn't exist. Returns True if created."""
    info = sheets_request("GET", f"/{spreadsheet_id}?fields=sheets.properties", token=token)
    existing = [s["properties"]["title"] for s in info.get("sheets", [])]
    if ANALYTICS_TAB not in existing:
        body = {"requests": [{"addSheet": {"properties": {"title": ANALYTICS_TAB}}}]}
        sheets_request("POST", f"/{spreadsheet_id}:batchUpdate", body=body, token=token)
        print(f"  Created '{ANALYTICS_TAB}' tab", flush=True)
        return True
    return False


def clear_and_write_analytics(spreadsheet_id, token, rows):
    """Clear Analytics tab and write all rows."""
    range_spec = f"{ANALYTICS_TAB}!A1:Z500"
    # Clear
    sheets_request("POST", f"/{spreadsheet_id}/values/{urllib.parse.quote(range_spec)}:clear",
                   body={}, token=token)
    # Write
    body = {"values": rows, "majorDimension": "ROWS"}
    sheets_request("PUT",
                   f"/{spreadsheet_id}/values/{urllib.parse.quote(range_spec)}?valueInputOption=USER_ENTERED",
                   body=body, token=token)


# ---------------------------------------------------------------------------
# Build dashboard rows
# ---------------------------------------------------------------------------

def build_dashboard(x_posts, li_posts, business_days, now_str):
    rows = []

    date_range = f"{business_days[-1].isoformat()} – {business_days[0].isoformat()}"

    # === HEADER ===
    rows.append(["📊 MORE SOCIAL MEDIA ANALYTICS DASHBOARD"])
    rows.append([f"Last updated: {now_str}   |   Period: {date_range} (last 5 business days)"])
    rows.append(["Note: LinkedIn impressions are private (not accessible via any API). X views are public."])
    rows.append([])

    # === PLATFORM SUMMARY ===
    rows.append(["PLATFORM SUMMARY"])
    rows.append(["Platform", "Posts/Comments", "Total Views", "Total Likes",
                 "Total Reposts", "Total Replies", "Total Quotes", "Avg Engagement Rate"])

    def summarize(posts, label):
        if not posts:
            return [label, 0, "N/A" if label == "LinkedIn" else 0, 0, 0, 0, 0, "N/A"]
        total_views = sum(p["views"] for p in posts)
        total_likes = sum(p["likes"] for p in posts)
        total_rt = sum(p["retweets"] for p in posts)
        total_rep = sum(p["replies"] for p in posts)
        total_qt = sum(p["quotes"] for p in posts)
        if label == "X":
            rates = [x_engagement_rate(p) for p in posts if p["views"] > 0]
            avg_rate = f"{sum(rates)/len(rates):.2f}%" if rates else "N/A"
            views_display = total_views
        else:
            avg_rate = "N/A (impressions private)"
            views_display = "N/A"
        return [label, len(posts), views_display, total_likes, total_rt, total_rep, total_qt, avg_rate]

    rows.append(summarize(x_posts, "X"))
    rows.append(summarize(li_posts, "LinkedIn"))

    # Combined totals (X only for views since LinkedIn N/A)
    all_posts = x_posts + li_posts
    if all_posts:
        tv = sum(p["views"] for p in all_posts)
        tl = sum(p["likes"] for p in all_posts)
        tr = sum(p["retweets"] for p in all_posts)
        trep = sum(p["replies"] for p in all_posts)
        tq = sum(p["quotes"] for p in all_posts)
        rows.append(["TOTAL", len(all_posts), tv, tl, tr, trep, tq, "—"])
    rows.append([])

    # === DAY-BY-DAY BREAKDOWN ===
    rows.append(["DAY-BY-DAY BREAKDOWN"])
    rows.append(["Date", "Platform", "Posts/Comments", "Views", "Likes", "Reposts", "Replies"])
    for d in business_days:
        ds = d.isoformat()
        day_x = [p for p in x_posts if p["date"] == ds]
        day_li = [p for p in li_posts if p["date"] == ds]
        if day_x:
            rows.append([ds, "X", len(day_x),
                         sum(p["views"] for p in day_x),
                         sum(p["likes"] for p in day_x),
                         sum(p["retweets"] for p in day_x),
                         sum(p["replies"] for p in day_x)])
        if day_li:
            rows.append([ds, "LinkedIn", len(day_li), "N/A",
                         sum(p["likes"] for p in day_li),
                         sum(p["retweets"] for p in day_li),
                         sum(p["replies"] for p in day_li)])
        if not day_x and not day_li:
            rows.append([ds, "—", 0, "—", "—", "—", "—"])
    rows.append([])

    # === X POST DETAIL ===
    rows.append(["X POSTS & COMMENTS — DETAIL"])
    rows.append(["Date", "Type", "Content Preview", "Views", "Likes", "Retweets",
                 "Replies", "Quotes", "Bookmarks", "Engagement Rate", "URL"])
    if x_posts:
        for p in sorted(x_posts, key=lambda x: x["date"], reverse=True):
            rate = x_engagement_rate(p)
            rows.append([
                p["date"], p["type"], p["content_preview"],
                p["views"], p["likes"], p["retweets"], p["replies"],
                p["quotes"], p["bookmarks"],
                f"{rate}%" if rate > 0 else "—",
                p["url"]
            ])
    else:
        rows.append(["No X posts found in date range", "", "", "", "", "", "", "", "", "", ""])
    rows.append([])

    # === LINKEDIN POST DETAIL ===
    rows.append(["LINKEDIN POSTS — DETAIL"])
    rows.append(["Date", "Type", "Content Preview", "Reactions", "Comments", "Reposts",
                 "Engagement Rate", "URL",
                 "⚠ Impressions not accessible via API — check LinkedIn directly"])
    if li_posts:
        for p in sorted(li_posts, key=lambda x: x["date"], reverse=True):
            rows.append([
                p["date"], p["type"], p["content_preview"],
                p["likes"], p["replies"], p["retweets"],
                "N/A (impressions private)", p["url"], ""
            ])
    else:
        rows.append(["No LinkedIn posts found in date range", "", "", "", "", "", "", "", ""])
    rows.append([])

    # === NOTES ===
    rows.append(["NOTES & LIMITATIONS"])
    rows.append(["❌ Demographics: not available without paid API on X or LinkedIn"])
    rows.append(["❌ LinkedIn impressions: private — only you can see them in the LinkedIn mobile/web app"])
    rows.append(["✓  X views/likes/retweets/replies: fully tracked (public data, no paid API needed)"])
    rows.append(["✓  LinkedIn reactions/comments/reposts: tracked for your own posts"])
    rows.append(["This dashboard auto-updates daily when the analytics agent runs."])

    return rows


# ---------------------------------------------------------------------------
# Save snapshot to data/analytics/
# ---------------------------------------------------------------------------

def save_snapshot(x_posts, li_posts, today_str):
    out = {
        "date": today_str,
        "x": x_posts,
        "linkedin": li_posts,
        "summary": {
            "x_posts": len(x_posts),
            "li_posts": len(li_posts),
            "x_total_views": sum(p["views"] for p in x_posts),
            "x_total_likes": sum(p["likes"] for p in x_posts),
            "x_total_retweets": sum(p["retweets"] for p in x_posts),
            "x_total_replies": sum(p["replies"] for p in x_posts),
            "li_total_reactions": sum(p["likes"] for p in li_posts),
            "li_total_comments": sum(p["replies"] for p in li_posts),
            "li_total_reposts": sum(p["retweets"] for p in li_posts),
        }
    }
    path = os.path.join(PROJECT_ROOT, f"data/analytics/{today_str}.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print(f"  Snapshot saved: {path}", flush=True)
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not APIFY_KEY:
        sys.exit("APIFY_API_KEY not set")
    if not args.dry_run and not SA_FILE:
        sys.exit("GOOGLE_SERVICE_ACCOUNT_FILE not set")

    with open(PROFILE_FILE) as f:
        profile = json.load(f)

    x_url = profile["x_url"]
    li_url = profile["linkedin_url"]

    business_days = last_n_business_days(args.days)
    cutoff = business_days[-1]  # oldest date we care about
    today_str = date.today().isoformat()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")

    print(f"\n=== Social Media Analytics ({business_days[0]} to {cutoff}) ===\n", flush=True)

    # --- Fetch X posts ---
    x_posts = []
    try:
        x_posts = fetch_x_posts(x_url, cutoff)
    except Exception as e:
        print(f"  X fetch failed: {e}", file=sys.stderr)

    # --- Fetch LinkedIn posts ---
    li_posts = []
    try:
        li_posts = fetch_linkedin_posts(li_url, cutoff)
    except Exception as e:
        print(f"  LinkedIn fetch failed: {e}", file=sys.stderr)

    # --- Save snapshot ---
    snapshot = save_snapshot(x_posts, li_posts, today_str)
    print(f"\n  Summary: {snapshot['summary']}", flush=True)

    if args.dry_run:
        print("\n[dry-run] X posts:")
        for p in x_posts:
            print(f"  {p['date']} | {p['type']} | views:{p['views']} likes:{p['likes']} | {p['content_preview'][:60]}")
        print("\n[dry-run] LinkedIn posts:")
        for p in li_posts:
            print(f"  {p['date']} | {p['likes']} reactions, {p['replies']} comments | {p['content_preview'][:60]}")
        return

    # --- Build dashboard rows ---
    rows = build_dashboard(x_posts, li_posts, business_days, now_str)

    # --- Write to Google Sheets ---
    with open(SHEETS_CONFIG) as f:
        spreadsheet_id = json.load(f)["spreadsheet_id"]

    print("\nWriting to Google Sheets...", flush=True)
    token = get_access_token()
    ensure_analytics_tab(spreadsheet_id, token)
    clear_and_write_analytics(spreadsheet_id, token, rows)
    print("  Analytics tab updated.", flush=True)
    print(f"\nDone. View at: https://docs.google.com/spreadsheets/d/{spreadsheet_id}", flush=True)


if __name__ == "__main__":
    main()
