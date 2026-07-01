#!/usr/bin/env python3
"""
Batch X (Twitter) handle enrichment for all leads missing x_handle.

Sends all lookup queries in a small number of Apify Google Search Scraper runs
(queries are newline-separated; each result item carries its source query back).

Updates data/leads.json and Google Sheets (via sheets.sh update_lead_x).

Usage:
  python3 scripts/enrich_x_batch.py
  python3 scripts/enrich_x_batch.py --dry-run      # parse + print, no writes
  python3 scripts/enrich_x_batch.py --limit 20     # cap at 20 leads
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

APIFY_BASE = "https://api.apify.com/v2"
GOOGLE_ACTOR = "apify~google-search-scraper"
PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
LEADS_FILE = os.path.join(PROJECT_ROOT, "data/leads.json")
SHEETS_SH = os.path.join(PROJECT_ROOT, "scripts/sheets.sh")

SKIP_HANDLES = {
    "home", "explore", "notifications", "messages", "search",
    "settings", "i", "intent", "compose", "hashtag", "login",
    "signup", "about", "privacy", "tos", "jobs", "blog"
}

QUERIES_PER_RUN = 50

# Words that indicate a "company" field is actually a headline/role, not a company name
HEADLINE_WORDS_RE = re.compile(
    r'\b(Founder|CEO|COO|CTO|CMO|CFO|VP|President|Director|Manager|Head|'
    r'Entrepreneur|Investor|Consultant|Advisor|Partner|Owner|Officer|'
    r'Operator|Freelance|Strategist|Specialist|Expert|Coach|Speaker|'
    r'Leader|Operations|Marketing|Strategy|Growth|Digital|Agency|'
    r'Building|Helping|Scaling|my own)\b',
    re.IGNORECASE
)


def clean_name(name):
    """Strip parenthetical suffixes, trailing credentials, and non-ASCII chars."""
    name = re.sub(r'\s*\(.*\)$', '', name).strip()  # "(Digital Marketing Guru)"
    name = re.sub(r'\s*,\s*(MBA|CPA|PhD|MD|JD|CFA|CFP|PE|PMP)$', '', name, flags=re.IGNORECASE)
    name = re.sub(r'[^\x00-\x7F]', '', name)  # remove all non-ASCII (incl. ✓, emoji, RTL marks)
    name = re.sub(r'\s+', ' ', name).strip()
    return name


def is_real_company(company):
    """Return False if the company field looks like a LinkedIn headline, not a company."""
    if not company or company == "Unknown":
        return False
    # Too long → headline
    if len(company) > 35:
        return False
    # Contains title/role words → headline
    if HEADLINE_WORDS_RE.search(company):
        return False
    # Starts with lowercase → probably a phrase
    if company[0].islower():
        return False
    return True


def build_query(name, company):
    """Build a Google site:x.com query for this lead."""
    name = clean_name(name)
    if not name:
        return None
    if is_real_company(company) and company.lower() != name.lower():
        return f'"{name}" "{company}" site:x.com'
    return f'"{name}" site:x.com'


def apify_post(path, body, token):
    url = f"{APIFY_BASE}{path}?token={token}"
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data,
                                  headers={"Content-Type": "application/json"},
                                  method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def apify_get(path, token):
    url = f"{APIFY_BASE}{path}?token={token}"
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read())


def fetch_dataset(dataset_id, token):
    url = f"{APIFY_BASE}/datasets/{dataset_id}/items?token={token}&format=json&limit=9999"
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.loads(r.read())


def poll_run(run_id, token, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = apify_get(f"/actor-runs/{run_id}", token)
        status = info["data"]["status"]
        if status == "SUCCEEDED":
            return info["data"]["defaultDatasetId"]
        if status in ("FAILED", "ABORTED", "TIMED-OUT"):
            raise RuntimeError(f"Run {run_id} ended: {status}")
        time.sleep(8)
    raise TimeoutError(f"Run {run_id} timed out after {timeout}s")


def extract_handle(organic_results):
    for result in organic_results:
        url = result.get("url", "")
        m = re.match(
            r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,50})/?(?:\?.*)?$",
            url
        )
        if not m:
            continue
        username = m.group(1)
        if username.lower() in SKIP_HANDLES:
            continue
        return username
    return None


def run_chunk(queries, token):
    """Submit a batch of queries to Google Search Scraper. Returns {query: username}."""
    query_block = "\n".join(queries)
    payload = {
        "queries": query_block,
        "maxPagesPerQuery": 1,
        "resultsPerPage": 10,
        "countryCode": "us",
        "languageCode": "en"
    }
    resp = apify_post(f"/acts/{GOOGLE_ACTOR}/runs", payload, token)
    run_id = resp["data"]["id"]
    print(f"    run {run_id} ...", flush=True)
    dataset_id = poll_run(run_id, token)
    items = fetch_dataset(dataset_id, token)

    results = {}
    for item in items:
        sq = item.get("searchQuery", {})
        source_query = sq.get("term", "")  # field is "term", not "query"
        username = extract_handle(item.get("organicResults", []))
        if username:
            results[source_query] = username
    return results


def update_sheets(lead_name, x_url, x_handle):
    result = subprocess.run(
        ["bash", SHEETS_SH, "update_lead_x", lead_name, x_url, x_handle],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        print(f"    sheets err: {result.stderr.strip()[:120]}", file=sys.stderr)
    else:
        resp = result.stdout.strip()
        print(f"    sheet updated: {resp[:80]}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    token = os.environ.get("APIFY_API_KEY", "")
    if not token:
        sys.exit("APIFY_API_KEY not set")

    with open(LEADS_FILE) as f:
        leads = json.load(f)

    needs = [(i, l) for i, l in enumerate(leads) if not l.get("x_handle")]
    if args.limit:
        needs = needs[:args.limit]

    print(f"Leads needing X enrichment: {len(needs)} / {len(leads)}", flush=True)
    if not needs:
        print("Nothing to do.")
        return

    # Build query → lead_index map
    query_to_idx = {}
    ordered_queries = []
    skipped = 0
    for i, lead in needs:
        name = lead.get("name", "")
        company = lead.get("company", "")
        q = build_query(name, company)
        if not q:
            skipped += 1
            continue
        query_to_idx[q] = i
        ordered_queries.append(q)

    if skipped:
        print(f"Skipped {skipped} leads with unparseable names")

    # Deduplicate while preserving order
    seen = set()
    unique_queries = []
    for q in ordered_queries:
        if q not in seen:
            seen.add(q)
            unique_queries.append(q)

    chunks = [unique_queries[j:j+QUERIES_PER_RUN]
              for j in range(0, len(unique_queries), QUERIES_PER_RUN)]
    print(f"Queries: {len(unique_queries)} unique → {len(chunks)} Apify run(s) of up to {QUERIES_PER_RUN}", flush=True)

    if args.dry_run:
        print("[dry-run] sample queries:")
        for q in unique_queries[:10]:
            print(f"  {q}")
        return

    found = {}  # lead_index → username

    for chunk_num, chunk in enumerate(chunks, 1):
        print(f"\nChunk {chunk_num}/{len(chunks)} ({len(chunk)} queries):", flush=True)
        try:
            chunk_results = run_chunk(chunk, token)
            for q, username in chunk_results.items():
                idx = query_to_idx.get(q)
                if idx is not None:
                    found[idx] = username
                    print(f"  FOUND: {leads[idx].get('name')} → @{username}", flush=True)
        except Exception as e:
            print(f"  chunk {chunk_num} error: {e}", file=sys.stderr)

        if chunk_num < len(chunks):
            time.sleep(2)

    total = len(needs)
    print(f"\nResults: {len(found)}/{total} found ({len(found)/total*100:.1f}% hit rate)", flush=True)

    if not found:
        print("No new handles found.")
        return

    # Update leads.json
    for idx, username in found.items():
        leads[idx]["x_handle"] = "@" + username
        leads[idx]["x_url"] = "https://x.com/" + username

    with open(LEADS_FILE, "w") as f:
        json.dump(leads, f, indent=2)
    print(f"Updated data/leads.json", flush=True)

    # Update Google Sheets
    print("Updating Google Sheets...", flush=True)
    for idx, username in found.items():
        lead = leads[idx]
        name = lead.get("name", "")
        x_handle = "@" + username
        x_url = "https://x.com/" + username
        print(f"  {name} → {x_handle}", flush=True)
        update_sheets(name, x_url, x_handle)

    print("\nDone.", flush=True)


if __name__ == "__main__":
    main()
