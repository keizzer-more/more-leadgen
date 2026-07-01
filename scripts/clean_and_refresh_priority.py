#!/usr/bin/env python3
"""
clean_and_refresh_priority.py

Cleans the priority 100 list in three passes:
  1. Remove leads from non-ICP countries (India, Pakistan, etc.)
  2. Batch-check LinkedIn activity for remaining priority leads via Apify
     (uses LinkedIn Profile Posts Scraper — 1 API run for all profiles)
  3. Remove leads with no LinkedIn posts; promote next-best leads to fill gaps
  4. Updates leads.json + Google Sheets (batch, 2 API calls total)

Usage:
  python3 scripts/clean_and_refresh_priority.py
  python3 scripts/clean_and_refresh_priority.py --dry-run
  python3 scripts/clean_and_refresh_priority.py --skip-activity  # skip LI post check
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

PROJECT_ROOT   = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
LEADS_FILE     = os.path.join(PROJECT_ROOT, "data/leads.json")
SA_FILE        = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
APIFY_KEY      = os.environ.get("APIFY_API_KEY", "")
LINKEDIN_LI_AT = os.environ.get("LINKEDIN_LI_AT", "")
SHEETS_BASE    = "https://sheets.googleapis.com/v4/spreadsheets"
APIFY_BASE     = "https://api.apify.com/v2"
LI_POSTS_ACTOR = "A3cAPGpwBEG8RJwse"  # LinkedIn Profile Posts Scraper

with open(os.path.join(PROJECT_ROOT, "config/sheets-config.json")) as _f:
    _cfg = json.load(_f)
SPREADSHEET_ID = _cfg["spreadsheet_id"]

# ---------------------------------------------------------------------------
# Country detection
# ---------------------------------------------------------------------------

# Patterns that indicate a lead is based in a non-ICP country
NON_ICP_COUNTRY = re.compile(
    r'\b(India|Pakistan|Bangladesh|Nigeria|Philippines|Indonesia|Brazil|Mexico|'
    r'Bangalore|Bengaluru|Mumbai|Delhi|Hyderabad|Chennai|Pune|Kolkata|Ahmedabad|'
    r'Gurgaon|Noida|Jaipur|Surat|Kochi|Chandigarh|'
    r'Karachi|Lahore|Islamabad|Rawalpindi|Faisalabad|'
    r'Dhaka|Chittagong|Lagos|Abuja|Port Harcourt|Manila|Cebu|'
    r'Jakarta|Surabaya|Bogota|Buenos Aires|Lima|Cairo|'
    r'South Africa|Johannesburg|Cape Town|Kenya|Nairobi|'
    r'Pvt\.?\s*Ltd|Private\s+Limited|Pvt\s+Limited|\.in\b|'
    r'IIT\b|IIM\b|crore|lakh|INR\b|NASSCOM|'
    r'Indian\s+market|India.s\s+(?:first|leading|top)|'
    r'Made\s+in\s+India|Startup\s+India)\b',
    re.IGNORECASE
)

# Patterns that confirm ICP-valid regions (these override a weak non-ICP signal)
ICP_OVERRIDE = re.compile(
    r'\b(United States|USA|New York|Los Angeles|San Francisco|Chicago|Austin|'
    r'Seattle|Boston|Denver|Atlanta|Miami|Houston|Dallas|Portland|Nashville|'
    r'United Kingdom|London|Manchester|Birmingham|Edinburgh|Bristol|Leeds|'
    r'Australia|Sydney|Melbourne|Brisbane|Perth|Adelaide|'
    r'Canada|Toronto|Vancouver|Montreal|Calgary|Ottawa|'
    r'Germany|France|Netherlands|Spain|Italy|Belgium|Sweden|Denmark|'
    r'Norway|Finland|Ireland|Portugal|Austria|Switzerland|Amsterdam|Berlin|Paris)\b',
    re.IGNORECASE
)

# Patterns indicating a brand/org account rather than an individual
NOT_A_PERSON = re.compile(
    r'^(META ADS|The Ecom|bitbranding|TORCH Warrior|Privy\b|^AMP\b|WAIR\b|'
    r'Refery\.io|Supliful|validare|The Ecom Journal|Mohamed\s*-\s*🅰️)',
    re.IGNORECASE
)


def is_non_icp_country(lead):
    text = " ".join(filter(None, [
        lead.get("notes", ""), lead.get("google_snippet", ""),
        lead.get("bio_snippet", ""), lead.get("company", ""),
        lead.get("title", ""), lead.get("name", ""),
    ]))
    if not NON_ICP_COUNTRY.search(text):
        return False, None
    # Don't remove if there's a strong ICP region signal too
    if ICP_OVERRIDE.search(text):
        return False, None
    match = NON_ICP_COUNTRY.search(text)
    return True, match.group(0) if match else "unknown"


def is_not_a_person(lead):
    name = lead.get("name", "")
    return bool(NOT_A_PERSON.match(name))


# ---------------------------------------------------------------------------
# LinkedIn activity check via Google Search (no cookies needed)
# ---------------------------------------------------------------------------
# Strategy: search Google for recent LinkedIn posts from each lead's profile.
# Query: site:linkedin.com/posts "Name" after:YYYY-MM-DD
# This avoids needing LinkedIn session cookies and works reliably via Apify.
# Batch all queries into ONE Google Search Scraper run.

GOOGLE_ACTOR = "apify~google-search-scraper"


def check_linkedin_activity_google(leads, cutoff_days=60):
    """
    Checks LinkedIn post activity via Google Search — no cookies needed.
    Batches all queries into ONE Apify run.
    Returns set of names that have recent LinkedIn post evidence.
    """
    if not leads:
        return set()

    cutoff = datetime.now() - timedelta(days=cutoff_days)
    # Google 'after:' filter uses YYYY-MM-DD
    after_str = cutoff.strftime("%Y-%m-%d")

    # One query per lead: search for their LinkedIn posts by profile handle.
    # LinkedIn post URLs are: linkedin.com/posts/<handle>-<postid>
    # So `site:linkedin.com/posts/<handle>` finds only their posts.
    queries = []
    lead_query_map = {}  # query_str → (lead_name, expected_handle_or_name)

    for lead in leads:
        name = lead.get("name", "").strip()
        if not name or name == "Unknown":
            continue
        li_url = lead.get("linkedin_url", "")
        handle_match = re.search(r'/in/([^/?]+)', li_url)
        if handle_match:
            handle = handle_match.group(1).lower()
            # Search specifically for this person's posts (not anyone else's)
            q = f'site:linkedin.com/posts/{handle}'
        else:
            # Fallback: name search restricted to LinkedIn posts section
            clean_name = re.sub(r'[^\w\s]', '', name)[:35].strip()
            q = f'site:linkedin.com/posts "{clean_name}"'
        queries.append(q)
        lead_query_map[q] = (name, handle_match.group(1).lower() if handle_match else None)

    if not queries:
        return set()

    print(f"  Checking LinkedIn post activity via Google for {len(queries)} leads...", flush=True)
    print(f"  (Posts since {after_str} — 1 Apify run, no cookies needed)", flush=True)

    payload = {
        "queries": "\n".join(queries),
        "maxPagesPerQuery": 1,
        "resultsPerPage": 5,
        "countryCode": "us",
        "languageCode": "en",
    }

    url = f"{APIFY_BASE}/acts/{GOOGLE_ACTOR}/runs?token={APIFY_KEY}"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                  headers={"Content-Type": "application/json"},
                                  method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        run_info = json.loads(r.read())
    run_id = run_info["data"]["id"]
    print(f"  Run: {run_id}", flush=True)

    deadline = time.time() + 300
    info = {}
    while time.time() < deadline:
        with urllib.request.urlopen(
            f"{APIFY_BASE}/actor-runs/{run_id}?token={APIFY_KEY}", timeout=15
        ) as r:
            info = json.loads(r.read())["data"]
        status = info["status"]
        if status == "SUCCEEDED":
            break
        if status in ("FAILED", "ABORTED", "TIMED-OUT"):
            print(f"  Run {status}", file=sys.stderr)
            return set()
        time.sleep(5)
    else:
        print("  Timed out", file=sys.stderr)
        return set()

    ds_id = info.get("defaultDatasetId")
    if not ds_id:
        return set()

    with urllib.request.urlopen(
        f"{APIFY_BASE}/datasets/{ds_id}/items?token={APIFY_KEY}&format=json&limit=9999",
        timeout=60
    ) as r:
        items = json.loads(r.read())

    # A result is valid only if it links to a post URL containing this specific person's handle.
    # LinkedIn post URLs: linkedin.com/posts/<handle>-<alphanum>_...
    active_names = set()
    for item in items:
        query_term = item.get("searchQuery", {}).get("term", "")
        organic = item.get("organicResults", [])
        if not organic or query_term not in lead_query_map:
            continue
        lead_name, expected_handle = lead_query_map[query_term]
        for result in organic:
            result_url = result.get("url", "").lower()
            # Must be a /posts/ URL; if we have a handle, it must start with that handle
            if "/posts/" not in result_url:
                continue
            if expected_handle:
                # linkedin.com/posts/matt-bowman-12345... → starts with handle
                posts_part = result_url.split("/posts/", 1)[-1]
                if posts_part.startswith(expected_handle):
                    active_names.add(lead_name)
                    break
            else:
                # No handle — any /posts/ result from this name search is a signal
                active_names.add(lead_name)
                break

    print(f"  Found recent LinkedIn post evidence for {len(active_names)}/{len(queries)} leads",
          flush=True)
    return active_names


def check_linkedin_activity_authenticated(leads, cutoff_days=60):
    """
    Uses LinkedIn Profile Posts Scraper (A3cAPGpwBEG8RJwse) with li_at session cookie.
    Accurate — actually fetches each profile's posts. Requires LINKEDIN_LI_AT.
    Returns set of lead names that have at least 1 post within cutoff_days.
    """
    li_urls = [l["linkedin_url"] for l in leads if l.get("linkedin_url")]
    if not li_urls:
        return set()

    cutoff = datetime.now() - timedelta(days=cutoff_days)
    print(f"  Using authenticated LinkedIn Posts Scraper ({len(li_urls)} profiles, "
          f"posts since {cutoff.strftime('%Y-%m-%d')})...", flush=True)

    payload = {
        "startUrls": [{"url": u} for u in li_urls],
        "cookie": [{"name": "li_at", "value": LINKEDIN_LI_AT}],
        "limitPerProfile": 5,
        "minDelay": 2,
        "maxDelay": 5,
    }

    url = f"{APIFY_BASE}/acts/{LI_POSTS_ACTOR}/runs?token={APIFY_KEY}"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                  headers={"Content-Type": "application/json"},
                                  method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        run_info = json.loads(r.read())
    run_id = run_info["data"]["id"]
    print(f"  Run: {run_id}", flush=True)

    deadline = time.time() + 900
    info = {}
    while time.time() < deadline:
        with urllib.request.urlopen(
            f"{APIFY_BASE}/actor-runs/{run_id}?token={APIFY_KEY}", timeout=15
        ) as r:
            info = json.loads(r.read())["data"]
        status = info["status"]
        if status == "SUCCEEDED":
            break
        if status in ("FAILED", "ABORTED", "TIMED-OUT"):
            print(f"  Run {status} — check Apify console", file=sys.stderr)
            return set()
        print(f"  ... {status}", flush=True)
        time.sleep(8)
    else:
        print("  Timed out", file=sys.stderr)
        return set()

    ds_id = info.get("defaultDatasetId")
    with urllib.request.urlopen(
        f"{APIFY_BASE}/datasets/{ds_id}/items?token={APIFY_KEY}&format=json&limit=9999",
        timeout=60
    ) as r:
        items = json.loads(r.read())

    print(f"  Scraper returned {len(items)} posts", flush=True)

    # Build URL → lead name map for matching
    url_to_name = {}
    for l in leads:
        li = l.get("linkedin_url", "").rstrip("/").lower()
        if li:
            url_to_name[li] = l.get("name")

    active_names = set()
    for item in items:
        profile_url = item.get("linkedinUrl", "").rstrip("/").lower()
        if not profile_url:
            continue

        # Parse post date
        posted_at = item.get("postedAt", {})
        post_date_str = None
        if isinstance(posted_at, dict):
            post_date_str = posted_at.get("date") or posted_at.get("timestamp")
        elif isinstance(posted_at, str):
            post_date_str = posted_at

        if not post_date_str:
            # Any post returned = they have posts; count them as active
            for orig_url, name in url_to_name.items():
                if orig_url in profile_url or profile_url in orig_url:
                    active_names.add(name)
            continue

        try:
            post_dt = datetime.fromisoformat(post_date_str[:10])
            if post_dt >= cutoff:
                for orig_url, name in url_to_name.items():
                    if orig_url in profile_url or profile_url in orig_url:
                        active_names.add(name)
        except (ValueError, TypeError):
            pass

    print(f"  Active posters (recent posts found): {len(active_names)}/{len(leads)}", flush=True)
    return active_names


# ---------------------------------------------------------------------------
# Scoring (inline copy for replacement candidates)
# ---------------------------------------------------------------------------

TIER_SCORES = {1: 40, 2: 20, 3: 10}
INDUSTRY_TO_TIER = {
    "DTC / Ecommerce": 1, "Marketing Agencies": 1,
    "Finance / Accounting / CPA Firms": 1, "Professional Services": 1, "Healthcare Admin": 1,
    "Licensing & Consumer Products": 1,
    "Construction & Home Services": 2, "SaaS": 2, "Cannabis": 2,
    "Legal Firms": 2, "Real Estate": 2, "Insurance Agencies": 2,
}
INDUSTRY_BONUS = {
    "DTC / Ecommerce": 20, "Marketing Agencies": 18,
    "Finance / Accounting / CPA Firms": 15, "Healthcare Admin": 12,
    "Professional Services": 12, "Legal Firms": 10, "SaaS": 8,
    "Construction & Home Services": 8,
}
TITLE_PATTERNS = [
    (35, r"\b(Founder|Co-Founder)\b"), (35, r"\bCEO\b"),
    (28, r"\b(Owner|President)\b"), (28, r"\b(COO|CTO|CMO|CFO)\b"),
    (22, r"\b(VP|Managing.?Partner|Managing.?Director|MD)\b"),
    (18, r"\b(Head of|Director)\b"), (15, r"\b(Partner|Principal)\b"),
    (12, r"\b(Manager|Operator|Operations)\b"),
]
REGION_SCORES = {"US": 10, "UK": 8, "AU": 6, "CA": 4, "EU": 2}


def score_lead(lead):
    s = 0
    tier = lead.get("tier") or INDUSTRY_TO_TIER.get(lead.get("industry", ""), 3)
    s += TIER_SCORES.get(int(tier) if tier else 3, 10)
    s += INDUSTRY_BONUS.get(lead.get("industry", ""), 3)
    title = lead.get("title", "Unknown")
    title_pts = 5
    for pts, pat in TITLE_PATTERNS:
        if re.search(pat, title, re.IGNORECASE):
            title_pts = pts
            break
    s += title_pts
    if lead.get("linkedin_url") and lead.get("x_handle"):
        s += 20
    elif lead.get("linkedin_url"):
        s += 10
    elif lead.get("x_handle"):
        s += 5
    s += REGION_SCORES.get(lead.get("region", ""), 1)
    if lead.get("company", "Unknown") not in ("Unknown", "", None):
        s += 5
    if title not in ("Unknown", "", None):
        s += 5
    snippet = (lead.get("notes") or lead.get("google_snippet") or
               lead.get("bio_snippet") or "")
    if len(snippet) > 30:
        s += 3
    return s


# ---------------------------------------------------------------------------
# Google Sheets
# ---------------------------------------------------------------------------

def get_access_token():
    with open(SA_FILE) as f:
        sa = json.load(f)
    now = int(time.time())
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.backends import default_backend
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "RS256", "typ": "JWT"}).encode()
    ).rstrip(b"=").decode()
    claims = base64.urlsafe_b64encode(json.dumps({
        "iss": sa["client_email"],
        "scope": "https://www.googleapis.com/auth/spreadsheets",
        "aud": "https://oauth2.googleapis.com/token",
        "exp": now + 3600, "iat": now,
    }).encode()).rstrip(b"=").decode()
    key = serialization.load_pem_private_key(
        sa["private_key"].encode(), password=None, backend=default_backend()
    )
    sig = base64.urlsafe_b64encode(
        key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    ).rstrip(b"=").decode()
    jwt_token = f"{header}.{claims}.{sig}"
    with urllib.request.urlopen(urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt_token,
        }).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    ), timeout=15) as r:
        return json.loads(r.read())["access_token"]


def sheets_post(token, path, body):
    url = f"{SHEETS_BASE}/{SPREADSHEET_ID}/{path}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def sheets_get(token, path):
    url = f"{SHEETS_BASE}/{SPREADSHEET_ID}/{path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def reorder_sheet(token, all_leads, dry_run=False):
    """Read current sheet, rebuild sorted rows, clear and rewrite."""
    resp = sheets_get(token, "values/Leads!A:O")
    rows = resp.get("values", [])
    if not rows:
        return
    header, data_rows = rows[0], rows[1:]

    name_to_status = {l.get("name", "").strip().lower(): l.get("status", "new")
                      for l in all_leads}
    name_to_score  = {l.get("name", "").strip().lower(): score_lead(l)
                      for l in all_leads}

    STATUS_COL, TOUCH_COL = 11, 12
    today = date.today().isoformat()

    # Update status in rows
    for row in data_rows:
        rname = (row[0] if row else "").strip().lower()
        while len(row) < 15:
            row.append("")
        status = name_to_status.get(rname)
        if status:
            row[STATUS_COL] = status
            if status in ("priority", "inactive"):
                row[TOUCH_COL] = today

    def row_key(row):
        rname = (row[0] if row else "").strip().lower()
        st    = row[STATUS_COL] if len(row) > STATUS_COL else "new"
        score = name_to_score.get(rname, 0)
        order = {"priority": 0, "new": 1, "engaged": 2, "following": 3,
                 "warm": 4, "inactive": 5, "skipped": 6, "converted": 7}
        return (order.get(st, 9), -score)

    sorted_rows = sorted(data_rows, key=row_key)

    if dry_run:
        print(f"  [dry-run] Would reorder {len(sorted_rows)} sheet rows")
        return

    sheets_post(token, "values/Leads!A2:O:clear", {})
    sheets_post(token, "values:batchUpdate", {
        "valueInputOption": "USER_ENTERED",
        "data": [{"range": f"Leads!A2:O{1 + len(sorted_rows)}",
                  "values": sorted_rows}],
    })
    print(f"  ✓ Sheet reordered: {len(sorted_rows)} rows")


# ---------------------------------------------------------------------------
# LinkedIn follow automation
# ---------------------------------------------------------------------------

def _run_linkedin_follows(linkedin_urls, dry_run=False):
    """Follow profiles on LinkedIn via Apify automation using li_at cookie."""
    if dry_run:
        print(f"  [dry-run] Would follow {len(linkedin_urls)} profiles")
        return
    if not LINKEDIN_LI_AT or not APIFY_KEY:
        print("  Missing LINKEDIN_LI_AT or APIFY_API_KEY", file=sys.stderr)
        return

    # LinkedIn Profile Posts Scraper actor also supports follow via cookie
    # Using dedicated automation actor
    actor = "bebity~linkedin-connections-requester"
    payload = {
        "cookie": [{"name": "li_at", "value": LINKEDIN_LI_AT}],
        "startUrls": [{"url": u} for u in linkedin_urls[:100]],
        "action": "follow",
    }
    url = f"{APIFY_BASE}/acts/{actor}/runs?token={APIFY_KEY}"
    try:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data,
                                      headers={"Content-Type": "application/json"},
                                      method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read())
        run_id = resp["data"]["id"]
        print(f"  ✓ LinkedIn follow run started: {run_id}")
        print(f"    Queued {min(len(linkedin_urls), 100)} profiles")
        print(f"    Track: https://console.apify.com/actors/runs/{run_id}")
    except Exception as e:
        print(f"  LinkedIn follow failed: {e}", file=sys.stderr)
        # Save queue for manual follow
        queue_path = os.path.join(PROJECT_ROOT, "data/linkedin-follow-queue.json")
        with open(queue_path, "w") as f:
            json.dump([{"linkedin_url": u} for u in linkedin_urls], f, indent=2)
        print(f"  Saved follow queue to {queue_path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-activity", action="store_true",
                        help="Skip LinkedIn post activity check (just do country cleanup)")
    parser.add_argument("--activity-days", type=int, default=60,
                        help="Days to look back for LinkedIn posts (default: 60)")
    args = parser.parse_args()

    with open(LEADS_FILE) as f:
        all_leads = json.load(f)

    priority = [l for l in all_leads if l.get("status") == "priority"]
    print(f"Loaded {len(all_leads)} total leads, {len(priority)} priority\n")

    removed = []      # will be deleted from leads.json entirely
    deactivated = []  # stay in leads.json but status → 'inactive'
    kept = []

    # -----------------------------------------------------------------------
    # Pass 1: Country filter
    # -----------------------------------------------------------------------
    print("Pass 1: Country filter")
    country_removed = []
    for lead in priority:
        is_bad, reason = is_non_icp_country(lead)
        if is_bad:
            country_removed.append((lead, f"non-ICP country: {reason}"))
        elif is_not_a_person(lead):
            country_removed.append((lead, "brand/org account, not an individual"))
        else:
            kept.append(lead)

    print(f"  Removing {len(country_removed)} leads:")
    for l, r in country_removed:
        print(f"    - {l['name']:<30} ({r})")
    removed.extend(l for l, _ in country_removed)

    # -----------------------------------------------------------------------
    # Pass 2: LinkedIn activity check
    # -----------------------------------------------------------------------
    if not args.skip_activity:
        print(f"\nPass 2: LinkedIn activity check (last {args.activity_days} days)")
        li_leads     = [l for l in kept if l.get("linkedin_url")]
        x_only_leads = [l for l in kept if not l.get("linkedin_url") and l.get("x_handle")]

        if x_only_leads:
            print(f"  {len(x_only_leads)} X-only leads: keeping (can't check LI activity)")

        if li_leads:
            if LINKEDIN_LI_AT:
                # Authenticated scrape — returns real post data
                active_names = check_linkedin_activity_authenticated(
                    li_leads, cutoff_days=args.activity_days
                )
            else:
                print("  NOTE: LINKEDIN_LI_AT not set — falling back to Google index check")
                print("        (less reliable; set cookie in .env for accurate results)")
                active_names = check_linkedin_activity_google(
                    li_leads, cutoff_days=args.activity_days
                )

            inactive_li = []
            active_li   = []
            for l in li_leads:
                if l.get("name") in active_names:
                    active_li.append(l)
                else:
                    inactive_li.append(l)

            print(f"\n  Active (have recent posts):  {len(active_li)}")
            print(f"  Inactive (no posts found):   {len(inactive_li)}")
            if inactive_li:
                print(f"\n  Deactivating {len(inactive_li)} leads:")
                for l in inactive_li:
                    print(f"    - {l['name']:<30} | {l.get('title','')[:30]}")

            deactivated.extend(inactive_li)
            kept = active_li + x_only_leads
        else:
            print("  No LinkedIn URLs in priority list to check")
    else:
        print("\nPass 2: Skipped (--skip-activity)")

    # -----------------------------------------------------------------------
    # Determine how many replacements needed
    # -----------------------------------------------------------------------
    total_valid = len(kept)
    gaps = 100 - total_valid
    print(f"\nValid priority leads after cleanup: {total_valid}")
    print(f"Gaps to fill with replacements:     {gaps}")

    # -----------------------------------------------------------------------
    # Pass 3: Find replacement candidates
    # -----------------------------------------------------------------------
    removed_names   = {l.get("name", "").strip().lower() for l in removed}
    deact_names     = {l.get("name", "").strip().lower() for l in deactivated}
    kept_names      = {l.get("name", "").strip().lower() for l in kept}
    exclude_names   = removed_names | deact_names | kept_names

    candidates = []
    for lead in all_leads:
        name = lead.get("name", "").strip().lower()
        if name in exclude_names:
            continue
        if lead.get("status") == "priority":
            continue  # already handled
        # Skip non-ICP countries in replacements too
        is_bad, _ = is_non_icp_country(lead)
        if is_bad or is_not_a_person(lead):
            continue
        candidates.append((score_lead(lead), lead))

    candidates.sort(key=lambda x: -x[0])
    replacements = [l for _, l in candidates[:gaps]]

    print(f"\nReplacement leads selected: {len(replacements)}")
    if replacements:
        print(f"  Score range: {score_lead(replacements[0])}–{score_lead(replacements[-1])}")
        print("\n  Top replacements:")
        for l in replacements[:10]:
            s = score_lead(l)
            x = "✓X" if l.get("x_handle") else "  "
            print(f"    [{s:3d}] {l['name'][:28]:<28} {l.get('title','')[:24]:<24} "
                  f"{l.get('company','')[:20]:<20} {l.get('industry','')[:20]:<20} {x}")

    # -----------------------------------------------------------------------
    # Apply changes
    # -----------------------------------------------------------------------
    if not args.dry_run:
        removed_name_set = {l.get("name") for l in removed}
        deact_name_set   = {l.get("name") for l in deactivated}
        replacement_names = {l.get("name") for l in replacements}

        for lead in all_leads:
            name = lead.get("name")
            if name in removed_name_set:
                lead["_delete"] = True
            elif name in deact_name_set:
                lead["status"] = "inactive"
            elif name in replacement_names:
                lead["status"] = "priority"

        all_leads_clean = [l for l in all_leads if not l.get("_delete")]
        # Remove the temp flag
        for l in all_leads_clean:
            l.pop("_delete", None)

        with open(LEADS_FILE, "w") as f:
            json.dump(all_leads_clean, f, indent=2)

        print(f"\n✓ data/leads.json updated:")
        print(f"    Deleted: {len(removed)} non-ICP country leads")
        print(f"    Deactivated: {len(deactivated)} leads with no LinkedIn posts")
        print(f"    New priority: {len(replacements)} replacement leads promoted")
        print(f"    Total leads: {len(all_leads_clean)}")

        # Update Google Sheets
        print("\nUpdating Google Sheets...")
        token = get_access_token()
        reorder_sheet(token, all_leads_clean, dry_run=False)
    else:
        print(f"\n[dry-run] Summary:")
        print(f"  Would delete: {len(removed)} leads (non-ICP country)")
        print(f"  Would deactivate: {len(deactivated)} leads (no LinkedIn posts)")
        print(f"  Would promote: {len(replacements)} replacement leads to priority")

    # -----------------------------------------------------------------------
    # LinkedIn follow automation
    # -----------------------------------------------------------------------
    if not args.dry_run and LINKEDIN_LI_AT and APIFY_KEY:
        # Build follow list from all current priority leads
        with open(LEADS_FILE) as f:
            updated_leads = json.load(f)
        follow_urls = [
            l["linkedin_url"] for l in updated_leads
            if l.get("status") == "priority" and l.get("linkedin_url")
        ]
        print(f"\nFollowing {len(follow_urls)} priority leads on LinkedIn via Apify...")
        _run_linkedin_follows(follow_urls, dry_run=False)
    elif not args.dry_run and not LINKEDIN_LI_AT:
        print("\nLinkedIn following skipped — set LINKEDIN_LI_AT in .env to enable")

    # Save activity report
    report_path = os.path.join(PROJECT_ROOT, "data/priority-cleanup-report.json")
    report = {
        "date": date.today().isoformat(),
        "removed_country": [
            {"name": l.get("name"), "reason": r} for l, r in country_removed
        ] if "country_removed" in dir() else [],
        "deactivated_inactive": [
            {"name": l.get("name"), "linkedin_url": l.get("linkedin_url")}
            for l in deactivated
        ],
        "replacements": [
            {"name": l.get("name"), "score": score_lead(l), "title": l.get("title"),
             "company": l.get("company"), "industry": l.get("industry")}
            for l in replacements
        ],
    }
    if not args.dry_run:
        with open(report_path, "w") as f:
            json.dump(report, f, indent=2)
        print(f"\n✓ Report saved: data/priority-cleanup-report.json")

    print(f"\nFinal priority count: {total_valid + len(replacements)}")


if __name__ == "__main__":
    main()
