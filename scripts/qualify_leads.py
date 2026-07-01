#!/usr/bin/env python3
"""
qualify_leads.py — Score, prioritize, reorder Sheets, queue LinkedIn follows, suggest topics.

What it does:
  1. Scores all leads (ICP tier, industry, title, touchpoints, region, data quality)
  2. Tags top N as "priority" in data/leads.json
  3. Batch-updates Status column in Google Sheets
  4. Reorders the Leads sheet: priority leads at top (by score), then rest
  5. Saves data/linkedin-follow-queue.json for LinkedIn follows
  6. Attempts LinkedIn follow automation if LINKEDIN_LI_AT is set in env
  7. Prints 5 content topic suggestions based on lead themes

Usage:
  python3 scripts/qualify_leads.py
  python3 scripts/qualify_leads.py --top 100
  python3 scripts/qualify_leads.py --dry-run
  python3 scripts/qualify_leads.py --skip-follow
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
from collections import Counter
from datetime import date

PROJECT_ROOT   = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
LEADS_FILE     = os.path.join(PROJECT_ROOT, "data/leads.json")
SA_FILE        = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
APIFY_KEY      = os.environ.get("APIFY_API_KEY", "")
LINKEDIN_LI_AT = os.environ.get("LINKEDIN_LI_AT", "")
SHEETS_BASE    = "https://sheets.googleapis.com/v4/spreadsheets"
APIFY_BASE     = "https://api.apify.com/v2"

with open(os.path.join(PROJECT_ROOT, "config/sheets-config.json")) as _f:
    _sheets_cfg = json.load(_f)
SPREADSHEET_ID = _sheets_cfg["spreadsheet_id"]

# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

# ICP tier scores (tier field in lead, or derived from industry)
TIER_SCORES = {1: 40, 2: 20, 3: 10}
INDUSTRY_TO_TIER = {
    "DTC / Ecommerce": 1, "Marketing Agencies": 1,
    "Finance / Accounting / CPA Firms": 1, "Licensing & Consumer Products": 1,
    "Professional Services": 1, "Healthcare Admin": 1,
    "Construction & Home Services": 2, "SaaS": 2, "Cannabis": 2,
    "Legal Firms": 2, "Real Estate": 2, "Insurance Agencies": 2,
}

# Extra bonus per industry (on top of tier)
INDUSTRY_BONUS = {
    "DTC / Ecommerce": 20,
    "Marketing Agencies": 18,
    "Finance / Accounting / CPA Firms": 15,
    "Healthcare Admin": 12,
    "Professional Services": 12,
    "Legal Firms": 10,
    "SaaS": 8,
    "Construction & Home Services": 8,
}

# Title scoring — highest matched pattern wins
TITLE_SCORES = [
    (35, r'\b(Founder|Co-Founder)\b'),
    (35, r'\bCEO\b'),
    (28, r'\b(Owner|President)\b'),
    (28, r'\b(COO|CTO|CMO|CFO|CPO|CRO)\b'),
    (22, r'\b(VP|Vice.?President|Managing.?Partner|Managing.?Director|MD)\b'),
    (18, r'\b(Head of|Director)\b'),
    (15, r'\b(Partner|Principal)\b'),
    (12, r'\b(Manager|Operator|Operations)\b'),
]

REGION_SCORES = {"US": 10, "UK": 8, "AU": 6, "CA": 4, "EU": 2}


def score_lead(lead):
    score = 0

    # ICP tier
    tier = lead.get("tier")
    if not tier:
        tier = INDUSTRY_TO_TIER.get(lead.get("industry", ""), 3)
    score += TIER_SCORES.get(int(tier) if tier else 3, 10)

    # Industry bonus
    score += INDUSTRY_BONUS.get(lead.get("industry", ""), 3)

    # Title
    title = lead.get("title", "Unknown")
    title_pts = 5
    for pts, pat in TITLE_SCORES:
        if re.search(pat, title, re.IGNORECASE):
            title_pts = pts
            break
    score += title_pts

    # Touchpoints (LinkedIn + X = both channels for outreach)
    has_li = bool(lead.get("linkedin_url"))
    has_x  = bool(lead.get("x_handle"))
    if has_li and has_x:
        score += 20
    elif has_li:
        score += 10
    elif has_x:
        score += 5

    # Region preference
    score += REGION_SCORES.get(lead.get("region", ""), 1)

    # Data quality
    if lead.get("company", "Unknown") not in ("Unknown", "", None):
        score += 5
    if title not in ("Unknown", "", None):
        score += 5
    snippet = (lead.get("notes") or lead.get("google_snippet") or
               lead.get("bio_snippet") or "")
    if len(snippet) > 30:
        score += 3

    # Hiring signal from snippet text (bonus: they're actively building)
    hiring_pattern = re.compile(
        r'\b(hir|recruit|first.*hire|adding.*team|scaling.*team|grow.*team|'
        r'building.*team|staffing|headcount|talent.*search|looking.*for)\b',
        re.IGNORECASE
    )
    if hiring_pattern.search(snippet):
        score += 12

    return score


# ---------------------------------------------------------------------------
# Google Sheets auth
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


def sheets_get(token, path):
    url = f"{SHEETS_BASE}/{SPREADSHEET_ID}/{path}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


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


# ---------------------------------------------------------------------------
# Sheets operations
# ---------------------------------------------------------------------------

def read_leads_sheet(token):
    resp = sheets_get(token, "values/Leads!A:O")
    rows = resp.get("values", [])
    if not rows:
        return [], []
    return rows[0], rows[1:]  # header, data_rows


def batch_update_status(token, updates, dry_run=False):
    """updates: list of (row_number_1based, status_str)"""
    if not updates:
        return
    if dry_run:
        print(f"  [dry-run] Would update {len(updates)} rows in Status column")
        return
    today = date.today().isoformat()
    data = [
        {"range": f"Leads!L{row}:M{row}", "values": [[status, today]]}
        for row, status in updates
    ]
    sheets_post(token, "values:batchUpdate",
                {"valueInputOption": "USER_ENTERED", "data": data})


def clear_and_rewrite_sheet(token, sorted_rows, dry_run=False):
    if dry_run:
        print(f"  [dry-run] Would reorder {len(sorted_rows)} rows in Leads sheet")
        return
    # Clear all data rows (header stays at row 1)
    sheets_post(token, "values/Leads!A2:O:clear", {})
    # Write all rows back in sorted order
    sheets_post(token, "values:batchUpdate", {
        "valueInputOption": "USER_ENTERED",
        "data": [{"range": f"Leads!A2:O{1 + len(sorted_rows)}",
                  "values": sorted_rows}],
    })
    print(f"  ✓ Reordered sheet: {len(sorted_rows)} rows written (priority leads at top)")


# ---------------------------------------------------------------------------
# LinkedIn following
# ---------------------------------------------------------------------------

def run_linkedin_follows(follow_queue, dry_run=False):
    """Attempt LinkedIn follow automation via Apify. Needs LINKEDIN_LI_AT cookie."""
    if not APIFY_KEY:
        print("  APIFY_API_KEY not set — cannot run LinkedIn automation")
        return
    if dry_run:
        print(f"  [dry-run] Would follow {len(follow_queue)} profiles via Apify")
        return

    urls = [p["linkedin_url"] for p in follow_queue if p.get("linkedin_url")][:100]
    # Apify actor: LinkedIn Automation — follow profiles using li_at session cookie
    # Actor: bebity~linkedin-profile-data-scraper doesn't do follows;
    # using bibby~linkedin-automation which supports follow action with cookie auth
    actor = "bibby~linkedin-automation"
    payload = {
        "sessionCookie": LINKEDIN_LI_AT,
        "action": "follow",
        "profileUrls": urls,
    }
    url = f"{APIFY_BASE}/acts/{actor}/runs?token={APIFY_KEY}"
    try:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read())
        run_id = resp["data"]["id"]
        print(f"  ✓ LinkedIn follow run started: {run_id}")
        print(f"    Queued {len(urls)} profiles to follow")
        print(f"    Track at: https://console.apify.com/actors/runs/{run_id}")
    except Exception as e:
        print(f"  LinkedIn follow run failed: {e}")
        print(f"  Follow manually using the queue at data/linkedin-follow-queue.json")


# ---------------------------------------------------------------------------
# Topic analysis
# ---------------------------------------------------------------------------

THEME_PATTERNS = {
    "founder_scaling": r'\b(founder|bootstrap|building.*team|grow.*team|scaling.*team|team.*grow|headcount)\b',
    "operations": r'\b(operat|process|system|workflow|efficien|streamlin|scalable.*ops|ops.*team)\b',
    "hiring_pain": r'\b(hir|recruit|first.*hire|bad hire|talent|staffing|can.t find)\b',
    "remote_ops": r'\b(remote|distributed|async|time.?zone|virtual team|work from)\b',
    "agency_growth": r'\b(agency|client.*retent|growing.*agency|account.*manag|retain clients)\b',
    "dtc_ecommerce": r'\b(ecomm|shopify|dtc|direct.?to.?consumer|brand.*scal|product.*launch)\b',
    "cost_overhead": r'\b(overhead|burn rate|full.?time.*expensive|contractor.*vs|lean team|cost.*hir)\b',
    "fractional": r'\b(fractional|part.?time.*hire|fractional.*coo|fractional.*ops|outsourc)\b',
    "ai_ops": r'\b(ai.*tool|automat|doing.*more.*less|ai.*replac|ops.*ai)\b',
}

TOPIC_LIBRARY = {
    "founder_scaling": {
        "title": "The 5→20 people problem every founder hits (and almost nobody talks about)",
        "angle": "What actually breaks when you go from scrappy to structured — ops, accountability, hiring — and the specific moment you know it's time to bring in an operator",
        "platforms": ["LinkedIn post", "X thread"],
    },
    "operations": {
        "title": "The ops stack that keeps a 10-person DTC brand running without a full-time ops lead",
        "angle": "3 systems (not tools) that replace the work of a $120K ops hire at the growth stage — drawn from patterns across high-performing lean teams",
        "platforms": ["LinkedIn carousel", "X thread"],
    },
    "hiring_pain": {
        "title": "The real cost of a bad hire at a 10-person company",
        "angle": "Walk through the full math: salary + ramp time + morale cost + the 6 months it takes to unwind it — then contrast with what a fractional or staffed hire would have cost",
        "platforms": ["LinkedIn post", "X post"],
    },
    "remote_ops": {
        "title": "How remote-first brands keep their ops tight without a full-time COO",
        "angle": "Specific async practices, role structures, and check-in rhythms that work for distributed teams under 25 — not theory, actual patterns from brands doing it right",
        "platforms": ["LinkedIn post", "X post"],
    },
    "agency_growth": {
        "title": "Why agency founders are the last person to get replaced — and why that's the problem",
        "angle": "The ops bottleneck that kills agency growth at 10-15 clients: everything runs through the founder, and the team can't scale without them stepping back",
        "platforms": ["LinkedIn post", "X thread"],
    },
    "dtc_ecommerce": {
        "title": "DTC brands at $3-5M revenue all hit the same ops wall",
        "angle": "The gap between a Shopify store that works and a brand that can scale: what the ops, CS, and fulfillment functions need to look like at each revenue milestone",
        "platforms": ["LinkedIn carousel", "X thread"],
    },
    "cost_overhead": {
        "title": "You don't need a full-time [role]. You need 15 hours a week of the right one.",
        "angle": "The ROI case for fractional hiring: specific examples of roles where a part-time specialist outperforms a full-time hire at the same monthly cost",
        "platforms": ["LinkedIn post", "X post"],
    },
    "fractional": {
        "title": "The fractional hiring playbook: what's working in 2026",
        "angle": "Which roles actually work fractional (ops, finance, marketing, HR) and how to structure the engagement so it doesn't become a contractor relationship with a fancy name",
        "platforms": ["LinkedIn post", "X thread"],
    },
    "ai_ops": {
        "title": "AI is changing what you actually need from an operations hire",
        "angle": "The ops roles that AI is augmenting vs. the ones it can't replace — and how smart founders are using AI tools to stretch a small ops team across a larger org",
        "platforms": ["LinkedIn post", "X post"],
    },
}


def analyze_and_suggest_topics(leads):
    all_text = []
    for lead in leads:
        for field in ("notes", "google_snippet", "bio_snippet"):
            t = lead.get(field, "")
            if t:
                all_text.append(t)
    combined = " ".join(all_text).lower()

    theme_counts = {}
    for theme, pat in THEME_PATTERNS.items():
        theme_counts[theme] = len(re.findall(pat, combined, re.IGNORECASE))

    sorted_themes = sorted(theme_counts.items(), key=lambda x: -x[1])

    topics = []
    seen = set()
    for theme, count in sorted_themes:
        if theme in TOPIC_LIBRARY and theme not in seen:
            t = dict(TOPIC_LIBRARY[theme])
            t["based_on"] = theme
            t["signal_count"] = count
            topics.append(t)
            seen.add(theme)
        if len(topics) >= 5:
            break

    # Fill to 5 if needed
    for theme in TOPIC_LIBRARY:
        if len(topics) >= 5:
            break
        if theme not in seen:
            t = dict(TOPIC_LIBRARY[theme])
            t["based_on"] = theme
            t["signal_count"] = theme_counts.get(theme, 0)
            topics.append(t)
            seen.add(theme)

    return topics[:5], dict(sorted_themes)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--top", type=int, default=100,
                        help="Number of priority leads to tag (default: 100)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would happen without writing anything")
    parser.add_argument("--skip-sheets", action="store_true",
                        help="Skip Google Sheets updates")
    parser.add_argument("--skip-follow", action="store_true",
                        help="Skip LinkedIn follow automation")
    args = parser.parse_args()

    # ---- Load and score all leads ----
    with open(LEADS_FILE) as f:
        all_leads = json.load(f)

    print(f"Scoring {len(all_leads)} leads...")
    scored = sorted(
        [(score_lead(l), i, l) for i, l in enumerate(all_leads)],
        key=lambda x: -x[0]
    )

    top_N   = scored[:args.top]
    rest    = scored[args.top:]

    score_hi = top_N[0][0] if top_N else 0
    score_lo = top_N[-1][0] if top_N else 0
    print(f"\nTop {args.top} leads | score range: {score_lo}–{score_hi}\n")

    # Print preview
    print(f"{'#':>3}  {'Score':>5}  {'Name':<26} {'Title':<22} {'Company':<22} {'Industry':<22} {'R':<3} {'X'}")
    print("-" * 115)
    for rank, (s, _, l) in enumerate(top_N[:20], 1):
        x_flag = "✓" if l.get("x_handle") else " "
        print(f"{rank:>3}  {s:>5}  "
              f"{l.get('name','')[:25]:<26} "
              f"{l.get('title','')[:21]:<22} "
              f"{l.get('company','')[:21]:<22} "
              f"{l.get('industry','')[:21]:<22} "
              f"{l.get('region','?'):>3}  {x_flag}")
    if args.top > 20:
        print(f"     ... and {args.top - 20} more")

    # ---- Update leads.json ----
    priority_names = {l.get("name", "").strip() for _, _, l in top_N}
    if not args.dry_run:
        for lead in all_leads:
            if lead.get("name", "").strip() in priority_names:
                lead["status"] = "priority"
            elif lead.get("status") == "priority":
                # Demote previously-priority leads that didn't make the new top N
                lead["status"] = "new"
        with open(LEADS_FILE, "w") as f:
            json.dump(all_leads, f, indent=2)
        print(f"\n✓ data/leads.json: {args.top} leads tagged as 'priority'")
    else:
        print(f"\n[dry-run] Would tag {args.top} leads as 'priority' in leads.json")

    # ---- Google Sheets ----
    if not args.skip_sheets:
        print("\nUpdating Google Sheets...")
        token = get_access_token()
        header, data_rows = read_leads_sheet(token)
        print(f"  Read {len(data_rows)} rows from Leads sheet")

        # Build name → score map
        name_to_score = {l.get("name", "").strip().lower(): s for s, _, l in scored}
        priority_lower = {n.lower() for n in priority_names}

        STATUS_COL  = 11  # column L (0-indexed)
        TOUCH_COL   = 12  # column M
        today = date.today().isoformat()

        # Update status in data_rows and collect row numbers for batch update
        status_updates = []
        for row_idx, row in enumerate(data_rows):
            row_name = (row[0] if row else "").strip().lower()
            while len(row) < 15:
                row.append("")
            if row_name in priority_lower:
                row[STATUS_COL] = "priority"
                row[TOUCH_COL]  = today
                status_updates.append((row_idx + 2, "priority"))  # 1-based, +1 for header

        print(f"  Found {len(status_updates)} priority leads in sheet")

        if not args.dry_run:
            batch_update_status(token, status_updates)
            print(f"  ✓ Batch-updated {len(status_updates)} Status cells (1 API call)")

        # Sort rows: priority by score desc, then rest by score desc
        def row_sort_key(row):
            name  = (row[0] if row else "").strip().lower()
            score = name_to_score.get(name, 0)
            status = row[STATUS_COL] if len(row) > STATUS_COL else ""
            return (0 if status == "priority" else 1, -score)

        sorted_rows = sorted(data_rows, key=row_sort_key)
        clear_and_rewrite_sheet(token, sorted_rows, dry_run=args.dry_run)

    # ---- LinkedIn follow queue ----
    follow_queue = [
        {"name": l.get("name"), "linkedin_url": l.get("linkedin_url"),
         "x_handle": l.get("x_handle"), "score": s, "title": l.get("title"),
         "company": l.get("company")}
        for s, _, l in top_N
        if l.get("linkedin_url")
    ]
    follow_path = os.path.join(PROJECT_ROOT, "data/linkedin-follow-queue.json")
    if not args.dry_run:
        os.makedirs(os.path.dirname(follow_path), exist_ok=True)
        with open(follow_path, "w") as f:
            json.dump(follow_queue, f, indent=2)
        print(f"\n✓ Follow queue saved: {len(follow_queue)} profiles → data/linkedin-follow-queue.json")

    if not args.skip_follow:
        if LINKEDIN_LI_AT:
            print("\nRunning LinkedIn follows via Apify automation...")
            run_linkedin_follows(follow_queue, dry_run=args.dry_run)
        else:
            print("\nLinkedIn following (automated):")
            print("  Add LINKEDIN_LI_AT=<your li_at cookie> to .env to enable automation")
            print("  To get your li_at cookie:")
            print("    1. Log into LinkedIn in Chrome")
            print("    2. Open DevTools → Application → Cookies → linkedin.com")
            print("    3. Copy the value of the 'li_at' cookie")
            print("    4. Add to .env: LINKEDIN_LI_AT=<value>")
            print(f"  Follow queue: {len(follow_queue)} profiles in data/linkedin-follow-queue.json")

    # ---- Topic analysis ----
    print("\nAnalyzing lead signals for content topics...")
    topic_suggestions, theme_freqs = analyze_and_suggest_topics(all_leads)

    snapshot = {
        "date": date.today().isoformat(),
        "leads_analyzed": len(all_leads),
        "theme_frequencies": theme_freqs,
        "topic_suggestions": topic_suggestions,
    }
    out_path = os.path.join(PROJECT_ROOT, "data/topic-suggestions.json")
    if not args.dry_run:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w") as f:
            json.dump(snapshot, f, indent=2)

    # Print top themes
    print("\n  Lead signal breakdown:")
    for theme, count in sorted(theme_freqs.items(), key=lambda x: -x[1])[:6]:
        bar = "█" * min(count // 5, 30)
        print(f"    {theme:<22} {count:>4}  {bar}")

    print("\n" + "=" * 65)
    print("TOP 5 CONTENT TOPICS  (based on your 418 leads' signals)")
    print("=" * 65)
    for i, t in enumerate(topic_suggestions, 1):
        print(f"\n{i}. {t['title']}")
        print(f"   Angle:   {t['angle']}")
        print(f"   Format:  {', '.join(t['platforms'])}")
        print(f"   Signal:  {t['signal_count']} mentions of '{t['based_on']}' theme in lead bios")

    print(f"\n{'='*65}")
    print(f"Done.")
    print(f"  Priority leads: {args.top} tagged in leads.json + Sheets")
    print(f"  Sheet order:    priority leads at top, sorted by fit score")
    print(f"  Follow queue:   data/linkedin-follow-queue.json ({len(follow_queue)} profiles)")
    print(f"  Topic output:   data/topic-suggestions.json")


if __name__ == "__main__":
    main()
