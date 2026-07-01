#!/usr/bin/env python3
"""
discover_batch.py — Fast parallel ICP lead discovery for LinkedIn AND X.

Architecture:
  - Fires TWO Apify Google Search Scraper runs IN PARALLEL:
      Run A: all LinkedIn ICP queries  (site:linkedin.com/in)
      Run B: all X ICP queries         (site:x.com)
  - Parses both result sets separately (no cross-referencing)
  - Deduplicates against existing leads.json
  - Writes new leads to leads.json + Google Sheets

Speed: ~60-90 seconds total regardless of ICP size (vs. 85+ min sequential)

Usage:
  python3 scripts/discover_batch.py                          # uses config/icp.json
  python3 scripts/discover_batch.py --icp config/client-match-icp.json
  python3 scripts/discover_batch.py --dry-run
  python3 scripts/discover_batch.py --skip-x                # LinkedIn only
  python3 scripts/discover_batch.py --skip-linkedin         # X only
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.parse
from datetime import date

PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
LEADS_FILE   = os.path.join(PROJECT_ROOT, "data/leads.json")
SHEETS_SH    = os.path.join(PROJECT_ROOT, "scripts/sheets.sh")
APIFY_BASE   = "https://api.apify.com/v2"
GOOGLE_ACTOR = "apify~google-search-scraper"
APIFY_KEY    = os.environ.get("APIFY_API_KEY", "")
SA_FILE      = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
SHEETS_BASE  = "https://sheets.googleapis.com/v4/spreadsheets"

def _load_spreadsheet_id():
    cfg_path = os.path.join(PROJECT_ROOT, "config/sheets-config.json")
    with open(cfg_path) as f:
        return json.load(f)["spreadsheet_id"]

SPREADSHEET_ID = _load_spreadsheet_id()

SKIP_LI_PATHS  = {"company", "jobs", "school", "groups", "posts", "feed", "pulse", "search"}
SKIP_X_HANDLES = {"home","explore","notifications","messages","search","settings","i",
                  "intent","compose","hashtag","login","signup","about","privacy","tos",
                  "jobs","blog","twitter","support","help"}

TITLE_WORDS_RE = re.compile(
    r'\b(Founder|CEO|COO|CTO|CMO|CFO|VP|President|Director|Manager|Head|'
    r'Entrepreneur|Investor|Consultant|Advisor|Partner|Owner|Officer|'
    r'Operator|Freelance|Strategist|Specialist|Expert|Coach|Speaker|'
    r'Leader|Operations|Marketing|Strategy|Growth|Digital|Agency|'
    r'Building|Helping|Scaling)\b', re.IGNORECASE)


# ---------------------------------------------------------------------------
# Apify helpers
# ---------------------------------------------------------------------------

def apify_start(payload):
    """Start a Google Search Scraper run. Returns run_id."""
    url = f"{APIFY_BASE}/acts/{GOOGLE_ACTOR}/runs?token={APIFY_KEY}"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                  headers={"Content-Type": "application/json"},
                                  method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["data"]["id"]


def apify_wait(run_id, result_bucket, timeout=300):
    """Poll run until done, store dataset_id in result_bucket[run_id]."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        url = f"{APIFY_BASE}/actor-runs/{run_id}?token={APIFY_KEY}"
        with urllib.request.urlopen(url, timeout=15) as r:
            info = json.loads(r.read())["data"]
        status = info["status"]
        if status == "SUCCEEDED":
            result_bucket[run_id] = info["defaultDatasetId"]
            return
        if status in ("FAILED", "ABORTED", "TIMED-OUT"):
            result_bucket[run_id] = None
            return
        time.sleep(4)
    result_bucket[run_id] = None


def apify_fetch(dataset_id):
    url = f"{APIFY_BASE}/datasets/{dataset_id}/items?token={APIFY_KEY}&format=json&limit=9999"
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.loads(r.read())


def build_apify_payload(queries_list):
    return {
        "queries": "\n".join(queries_list),
        "maxPagesPerQuery": 1,
        "resultsPerPage": 10,
        "countryCode": "us",
        "languageCode": "en"
    }


# ---------------------------------------------------------------------------
# LinkedIn result parser
# ---------------------------------------------------------------------------

def parse_linkedin_results(items, industry, segment_id):
    seen = set()
    leads = []
    for item in items:
        for result in item.get("organicResults", []):
            url = result.get("url", "")
            # Only personal profile pages
            if not re.match(r"https?://[a-z]{0,3}\.?linkedin\.com/in/[^/?]+/?$", url):
                continue
            url = re.sub(r"https?://[a-z]+\.linkedin\.com", "https://www.linkedin.com", url).rstrip("/")
            if url in seen:
                continue
            seen.add(url)

            raw_title = result.get("title", "").strip()
            snippet   = result.get("description", "").strip()

            parts = [p.strip() for p in raw_title.split(" - ")]
            name = re.sub(r"\s*\|.*$", "", parts[0]).strip() if parts else "Unknown"

            raw_role = " - ".join(parts[1:]) if len(parts) > 1 else "Unknown"
            raw_role = re.sub(r"\s*\|.*$", "", raw_role).strip()

            company = _extract_company_from_title(raw_role, parts, snippet)
            title   = _clean_title(raw_role, company)

            leads.append({
                "name": name,
                "company": company,
                "title": title,
                "industry": industry,
                "segment": segment_id,
                "linkedin_url": url,
                "x_handle": "",
                "x_url": "",
                "company_size": "Unknown",
                "funding_stage": "Unknown",
                "source": "linkedin_discovery",
                "google_snippet": snippet[:300],
            })
    return leads


def _extract_company_from_title(raw_title, parts, snippet):
    # 1. "at Company" or "@ Company" — from title, strict cap
    m = re.search(r'\s+(?:at|@)\s+([A-Za-z][A-Za-z0-9.\-& ]{0,40}?)(?:\s*[|,\n]|$)', raw_title)
    if m:
        return m.group(1).strip().rstrip('.')
    # 2. "of ProperNoun" — skip articles
    m = re.search(r'\s+of\s+([A-Za-z][A-Za-z0-9.\-& ]{0,40}?)(?:\s*[|,.\n]|$)', raw_title)
    if m:
        cand = m.group(1).strip()
        if not re.match(r'^(?:an?\s|the\s)', cand, re.IGNORECASE):
            return cand
    # 3. Last dash-segment if short, capitalized, no title words
    if len(parts) >= 2:
        last = parts[-1].rstrip('.').strip()
        words = [w for w in last.split() if w != '...']
        if (re.search(r'[A-Z]', last) and len(words) <= 4
                and len(last) <= 40 and not TITLE_WORDS_RE.search(last)):
            return last
    # 4. Snippet "at Company"
    m = re.search(r'\s+(?:at|@)\s+([A-Za-z][A-Za-z0-9.\-& ]{1,40}?)(?:\s*[|,·\n]|$)', snippet[:200])
    if m:
        cand = m.group(1).strip().rstrip('.')
        if not TITLE_WORDS_RE.search(cand):
            return cand
    # 5. Bullet pattern "Company · Title"
    bullet_parts = [p.strip() for p in re.split(r'\s*[·•]\s*', snippet[:150])]
    for bp in bullet_parts:
        bp_clean = bp.rstrip('.')
        if (re.search(r'[A-Z]', bp_clean) and len(bp_clean.split()) <= 4
                and len(bp_clean) <= 40 and not TITLE_WORDS_RE.search(bp_clean)
                and not re.match(r'^(?:I |My |We |The |An |A )', bp_clean)):
            return bp_clean
    return "Unknown"


def _clean_title(raw_role, company):
    title = raw_role
    if company != "Unknown":
        title = re.sub(r'\s+(?:at|@|of)\s+' + re.escape(company) + r'.*$', '',
                       title, flags=re.IGNORECASE)
    return title.strip(' -,').rstrip('.').rstrip('...').strip() or "Unknown"


# ---------------------------------------------------------------------------
# X result parser
# ---------------------------------------------------------------------------

def parse_x_results(items, industry, segment_id):
    seen = set()
    leads = []
    for item in items:
        for result in item.get("organicResults", []):
            url = result.get("url", "")
            # Only profile pages: x.com/handle (no /status/ etc.)
            m = re.match(
                r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,50})/?(?:\?.*)?$",
                url
            )
            if not m:
                continue
            username = m.group(1)
            if username.lower() in SKIP_X_HANDLES:
                continue
            if username in seen:
                continue
            seen.add(username)

            raw_title = result.get("title", "").strip()
            snippet   = result.get("description", "").strip()

            # Parse display name: "Name (@handle) on X" or "Name / X" or "Name (@handle)"
            name = _parse_x_name(raw_title, username)
            company = _parse_company_from_bio(snippet)
            title   = _parse_title_from_bio(snippet)

            leads.append({
                "name": name,
                "company": company,
                "title": title,
                "industry": industry,
                "segment": segment_id,
                "linkedin_url": "",
                "x_handle": "@" + username,
                "x_url": "https://x.com/" + username,
                "company_size": "Unknown",
                "funding_stage": "Unknown",
                "source": "x_discovery",
                "bio_snippet": snippet[:300],
            })
    return leads


def _parse_x_name(title, username_fallback):
    # "Name (@handle) on X" → "Name"
    m = re.match(r"^(.+?)\s*[@(]", title)
    if m:
        name = m.group(1).strip().rstrip('/')
        # Remove trailing "/ X" suffix
        name = re.sub(r'\s*/?\s*X\s*$', '', name, flags=re.IGNORECASE).strip()
        if name and len(name) > 1:
            return name
    return username_fallback


def _parse_company_from_bio(bio):
    """Extract company from X bio text."""
    patterns = [
        r'(?:CEO|Founder|Co-Founder|Owner|President|COO|CTO|CMO|Partner|Head)\s+(?:of|@)\s+([A-Z][A-Za-z0-9.\-& ]{1,35}?)(?:\s*[|,·\n]|$)',
        r'(?:at|@)\s+([A-Z][A-Za-z0-9.\-& ]{1,35}?)(?:\s*[|,·\n]|$)',
        r'([A-Z][A-Za-z0-9.\-& ]{2,35}?)\s+(?:CEO|Founder|Co-Founder|Owner)(?:\s*[|,·\n]|$)',
    ]
    for pat in patterns:
        m = re.search(pat, bio[:250])
        if m:
            cand = m.group(1).strip().rstrip('.,')
            if not TITLE_WORDS_RE.search(cand) and len(cand.split()) <= 5:
                return cand
    return "Unknown"


def _parse_title_from_bio(bio):
    """Extract professional title from X bio."""
    patterns = [
        r'^([A-Za-z][A-Za-z &]{2,50}?)\s*(?:[@|·,\n]|$)',
        r'(CEO|Founder|Co-Founder|Owner|President|COO|CTO|CMO|MD|Managing Partner|Partner)\b',
    ]
    for pat in patterns:
        m = re.search(pat, bio[:150])
        if m:
            cand = m.group(1).strip()
            if len(cand) >= 3 and not re.match(r'^https?://', cand):
                return cand
    return "Unknown"


# ---------------------------------------------------------------------------
# Dedup
# ---------------------------------------------------------------------------

def load_existing_keys(leads):
    li_urls  = {l.get("linkedin_url", "").lower().rstrip("/") for l in leads if l.get("linkedin_url")}
    x_handles = {l.get("x_handle", "").lower() for l in leads if l.get("x_handle")}
    return li_urls, x_handles


# ---------------------------------------------------------------------------
# Google Sheets update
# ---------------------------------------------------------------------------

def _get_sheets_token():
    """JWT auth for Google Sheets API."""
    import base64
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
    jwt = f"{header}.{claims}.{sig}"
    with urllib.request.urlopen(urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt,
        }).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    ), timeout=15) as r:
        return json.loads(r.read())["access_token"]


def batch_append_to_sheets(leads):
    """Append all leads in ONE Sheets API call. Falls back to sequential shell calls on error."""
    if not SA_FILE or not os.path.exists(SA_FILE):
        return False
    try:
        token = _get_sheets_token()
        today = date.today().isoformat()
        rows = [[
            l.get("name", ""), l.get("company", ""), l.get("title", ""),
            l.get("industry", ""), l.get("linkedin_url", ""), l.get("x_url", ""),
            l.get("company_size", "Unknown"), l.get("funding_stage", "Unknown"),
            l.get("region", "US"), l.get("source", ""), today,
            "new", today, l.get("notes", "") or l.get("bio_snippet", "") or l.get("google_snippet", ""),
            l.get("x_handle", ""),
        ] for l in leads]
        url = (f"{SHEETS_BASE}/{SPREADSHEET_ID}/values/Leads!A:O:append"
               f"?valueInputOption=USER_ENTERED")
        body = json.dumps({"values": rows}).encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            json.loads(r.read())
        print(f"  ✓ Batch appended {len(leads)} rows to Sheets (1 API call)", flush=True)
        return True
    except Exception as e:
        print(f"  Batch append failed ({e}), falling back to sequential...", file=sys.stderr)
        return False


def append_to_sheets(lead):
    today = date.today().isoformat()
    args = [
        "bash", SHEETS_SH, "append_lead",
        lead.get("name", ""), lead.get("company", ""), lead.get("title", ""),
        lead.get("industry", ""), lead.get("linkedin_url", ""), lead.get("x_url", ""),
        lead.get("company_size", "Unknown"), lead.get("funding_stage", "Unknown"),
        lead.get("region", "US"), lead.get("source", ""), today,
        lead.get("x_handle", ""), lead.get("notes", ""),
    ]
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"    sheets err: {result.stderr.strip()[:100]}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--icp", default=os.path.join(PROJECT_ROOT, "config/icp.json"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-x", action="store_true")
    parser.add_argument("--skip-linkedin", action="store_true")
    parser.add_argument("--no-sheets", action="store_true")
    parser.add_argument("--limit-segments", type=int, default=0,
                        help="Only process first N segments (for testing)")
    args = parser.parse_args()

    if not APIFY_KEY:
        sys.exit("APIFY_API_KEY not set")

    with open(args.icp) as f:
        icp = json.load(f)

    segments = icp.get("segments", [])
    if args.limit_segments:
        segments = segments[:args.limit_segments]

    with open(LEADS_FILE) as f:
        existing_leads = json.load(f)
    existing_li, existing_x = load_existing_keys(existing_leads)
    print(f"Existing leads: {len(existing_leads)} (dedup targets: {len(existing_li)} li, {len(existing_x)} x)")

    # --- Build query lists ---
    li_queries  = []  # (query_string, industry, segment_id)
    x_queries   = []

    for seg in segments:
        seg_id   = seg.get("id", "unknown")
        industry = seg.get("industry", "Unknown")

        for q in seg.get("linkedin_search_queries", []):
            full_q = f"site:linkedin.com/in {q}"
            li_queries.append((full_q, industry, seg_id))

        for q in seg.get("x_search_queries", []):
            # Append site:x.com if not already there
            full_q = q if "site:x.com" in q else f"{q} site:x.com"
            x_queries.append((full_q, industry, seg_id))

    print(f"\nQueries: {len(li_queries)} LinkedIn, {len(x_queries)} X")
    if args.dry_run:
        print("\n[dry-run] LinkedIn sample queries:")
        for q, ind, sid in li_queries[:5]:
            print(f"  [{sid}] {q}")
        print("\n[dry-run] X sample queries:")
        for q, ind, sid in x_queries[:5]:
            print(f"  [{sid}] {q}")
        return

    # --- Fire both Apify runs in parallel ---
    result_bucket = {}

    threads = []
    run_ids = {}

    if not args.skip_linkedin and li_queries:
        li_payload = build_apify_payload([q for q, _, _ in li_queries])
        print("\nStarting LinkedIn discovery run...", flush=True)
        li_run_id = apify_start(li_payload)
        run_ids["linkedin"] = li_run_id
        print(f"  LinkedIn run: {li_run_id}", flush=True)
        t = threading.Thread(target=apify_wait, args=(li_run_id, result_bucket))
        t.start()
        threads.append(t)

    if not args.skip_x and x_queries:
        x_payload = build_apify_payload([q for q, _, _ in x_queries])
        print("Starting X discovery run...", flush=True)
        x_run_id = apify_start(x_payload)
        run_ids["x"] = x_run_id
        print(f"  X run: {x_run_id}", flush=True)
        t = threading.Thread(target=apify_wait, args=(x_run_id, result_bucket))
        t.start()
        threads.append(t)

    if not threads:
        print("Nothing to run.")
        return

    # --- Wait for both (in parallel) ---
    start_time = time.time()
    print("\nWaiting for runs to complete (both running in parallel)...", flush=True)
    for t in threads:
        t.join()
    elapsed = time.time() - start_time
    print(f"Both runs done in {elapsed:.0f}s", flush=True)

    # --- Fetch and parse LinkedIn results ---
    li_leads_raw = []
    if "linkedin" in run_ids:
        ds_id = result_bucket.get(run_ids["linkedin"])
        if ds_id:
            items = apify_fetch(ds_id)
            print(f"\nParsing {len(items)} LinkedIn result pages...", flush=True)
            # Build query → (industry, segment_id) map
            q_map = {q: (ind, sid) for q, ind, sid in li_queries}
            for item in items:
                sq = item.get("searchQuery", {}).get("term", "")
                ind, sid = q_map.get(sq, ("Unknown", "unknown"))
                li_leads_raw.extend(parse_linkedin_results([item], ind, sid))
        else:
            print("  LinkedIn run failed", file=sys.stderr)

    # --- Fetch and parse X results ---
    x_leads_raw = []
    if "x" in run_ids:
        ds_id = result_bucket.get(run_ids["x"])
        if ds_id:
            items = apify_fetch(ds_id)
            print(f"Parsing {len(items)} X result pages...", flush=True)
            q_map = {q: (ind, sid) for q, ind, sid in x_queries}
            for item in items:
                sq = item.get("searchQuery", {}).get("term", "")
                ind, sid = q_map.get(sq, ("Unknown", "unknown"))
                x_leads_raw.extend(parse_x_results([item], ind, sid))
        else:
            print("  X run failed", file=sys.stderr)

    print(f"\nRaw discovered: {len(li_leads_raw)} LinkedIn, {len(x_leads_raw)} X", flush=True)

    # --- Dedup ---
    today = date.today().isoformat()
    new_li_leads = []
    new_x_leads  = []

    seen_this_run = {"li": set(), "x": set()}

    for lead in li_leads_raw:
        key = lead["linkedin_url"].lower().rstrip("/")
        if key and key not in existing_li and key not in seen_this_run["li"]:
            seen_this_run["li"].add(key)
            lead["date_found"] = today
            lead["status"]     = "new"
            lead["region"]     = "US"
            new_li_leads.append(lead)

    for lead in x_leads_raw:
        key = lead["x_handle"].lower()
        if key and key not in existing_x and key not in seen_this_run["x"]:
            seen_this_run["x"].add(key)
            lead["date_found"] = today
            lead["status"]     = "new"
            lead["region"]     = "US"
            new_x_leads.append(lead)

    print(f"After dedup: {len(new_li_leads)} new LinkedIn, {len(new_x_leads)} new X leads", flush=True)

    all_new = new_li_leads + new_x_leads
    if not all_new:
        print("\nNo new leads found.")
        return

    # --- Write to leads.json ---
    existing_leads.extend(all_new)
    with open(LEADS_FILE, "w") as f:
        json.dump(existing_leads, f, indent=2)
    print(f"Updated data/leads.json → {len(existing_leads)} total leads", flush=True)

    # --- Write to Google Sheets (batch: 1 API call instead of N) ---
    if not args.no_sheets:
        print(f"\nAppending {len(all_new)} leads to Google Sheets...", flush=True)
        if not batch_append_to_sheets(all_new):
            # fallback: sequential shell calls
            for lead in all_new:
                append_to_sheets(lead)
                print(f"  ✓ {lead['name']} ({lead['source']})", flush=True)

    # --- Summary ---
    print(f"\n{'='*50}", flush=True)
    print(f"Discovery complete:", flush=True)
    print(f"  LinkedIn: {len(new_li_leads)} new leads", flush=True)
    print(f"  X:        {len(new_x_leads)} new leads", flush=True)
    print(f"  Total:    {len(all_new)} new leads in {elapsed:.0f}s", flush=True)

    # Segment breakdown
    seg_counts = {}
    for l in all_new:
        k = (l.get("segment","?"), l.get("source","?"))
        seg_counts[k] = seg_counts.get(k, 0) + 1
    print("\nBreakdown by segment:")
    for (seg, src), cnt in sorted(seg_counts.items()):
        print(f"  {seg:35} [{src:18}]: {cnt}")

    return all_new


if __name__ == "__main__":
    main()
