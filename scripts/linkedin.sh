#!/usr/bin/env bash
# linkedin.sh — LinkedIn lead discovery via Google Search Scraper
#
# Discovery:   apify/google-search-scraper (free, no run limits for search)
#              Parses name, title, company from Google's organic result title/snippet.
#              No profile scraper needed — Google already indexes the key fields.
#
# Posts:       get_recent_posts returns a stub (profile-based post scraping not included;
#              post monitoring happens via X handle using twitter.sh)
#
# Requires: APIFY_API_KEY

set -euo pipefail

APIFY_BASE="https://api.apify.com/v2"
APIFY_KEY="${APIFY_API_KEY:-}"
GOOGLE_ACTOR="apify~google-search-scraper"

if [[ -z "$APIFY_KEY" ]]; then
  echo '{"error": "APIFY_API_KEY not set"}' >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# apify_run <actor_id> <input_json> [timeout_seconds]
# Returns dataset items JSON array on stdout.
# ---------------------------------------------------------------------------
apify_run() {
  local actor_id="$1"
  local input_json="$2"
  local timeout="${3:-180}"

  local run_response
  run_response=$(curl -sS -X POST \
    "$APIFY_BASE/acts/$actor_id/runs?token=$APIFY_KEY" \
    -H "Content-Type: application/json" \
    -d "$input_json")

  local run_id
  run_id=$(echo "$run_response" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('data',{}).get('id',''))" 2>/dev/null || echo "")

  if [[ -z "$run_id" ]]; then
    echo "Apify start failed for $actor_id: $run_response" >&2
    echo "[]"
    return 0
  fi

  local status="RUNNING"
  local attempts=0
  local max_attempts=$(( timeout / 5 ))
  while [[ "$status" == "RUNNING" || "$status" == "READY" ]] && [[ $attempts -lt $max_attempts ]]; do
    sleep 5
    status=$(curl -sS "$APIFY_BASE/actor-runs/$run_id?token=$APIFY_KEY" | \
      python3 -c "import json,sys; print(json.load(sys.stdin)['data']['status'])" 2>/dev/null || echo "UNKNOWN")
    attempts=$((attempts + 1))
  done

  if [[ "$status" != "SUCCEEDED" ]]; then
    echo "Apify run $run_id ended with status: $status" >&2
    echo "[]"
    return 0
  fi

  local dataset_id
  dataset_id=$(curl -sS "$APIFY_BASE/actor-runs/$run_id?token=$APIFY_KEY" | \
    python3 -c "import json,sys; print(json.load(sys.stdin)['data']['defaultDatasetId'])" 2>/dev/null)

  curl -sS "$APIFY_BASE/datasets/$dataset_id/items?token=$APIFY_KEY&format=json"
}

# ---------------------------------------------------------------------------
# parse_leads_from_google_results
# Reads Google search JSON from stdin, outputs one lead JSON per line.
# Parses name/title/company from the Google snippet — no profile scraper needed.
# ---------------------------------------------------------------------------
write_google_parser_py() {
  local py_file
  py_file=$(mktemp /tmp/li_parser_XXXXXX.py)
  cat > "$py_file" << 'PYEOF'
import json, sys, re

try:
    items = json.load(sys.stdin)
except Exception:
    items = []

seen = set()

for item in items:
    for result in item.get("organicResults", []):
        url  = result.get("url", "")
        goog_title = result.get("title", "").strip()
        snippet    = result.get("description", "").strip()

        # Only profile pages (skip company pages, jobs, posts)
        if not re.match(r"https?://[a-z]{0,3}\.?linkedin\.com/in/[^/?]+/?$", url):
            continue

        # Normalize URL to www.linkedin.com
        url = re.sub(r"https?://[a-z]+\.linkedin\.com", "https://www.linkedin.com", url)
        url = url.rstrip("/")
        if url in seen:
            continue
        seen.add(url)

        # --- Parse name and title from Google title ---
        # Typical formats:
        #   "Name - Title"
        #   "Name - Title at Company"
        #   "Name - Title - Company"
        #   "Name, Credentials - Title"
        parts = [p.strip() for p in goog_title.split(" - ")]
        name = parts[0] if parts else "Unknown"
        # Remove LinkedIn suffix from name if present
        name = re.sub(r"\s*\|.*$", "", name).strip()

        raw_title = " - ".join(parts[1:]) if len(parts) > 1 else "Unknown"
        raw_title = re.sub(r"\s*\|.*$", "", raw_title).strip()

        # --- Extract company from title or snippet ---
        company = "Unknown"
        # "at Company" or "@ Company" — from title only, strict cap
        m = re.search(r'\s+(?:at|@)\s+([A-Za-z][A-Za-z0-9.\-& ]{0,40}?)(?:\s*[|,\n]|$)', raw_title)
        if m:
            company = m.group(1).strip().rstrip('.')
        # "of ProperNoun" — from title only, skip articles
        if company == "Unknown":
            m = re.search(r'\s+of\s+([A-Za-z][A-Za-z0-9.\-& ]{0,40}?)(?:\s*[|,.\n]|$)', raw_title)
            if m:
                cand = m.group(1).strip()
                if not re.match(r'^(?:an?\s|the\s)', cand, re.IGNORECASE):
                    company = cand
        # Last dash-segment if short, capitalized, and doesn't contain title-type words
        if company == "Unknown" and len(parts) >= 2:
            last = parts[-1].rstrip('.').strip()
            title_words_re = re.compile(
                r'\b(Founder|CEO|COO|CTO|CMO|CFO|VP|President|Director|Manager|Head|'
                r'Entrepreneur|Investor|Consultant|Advisor|Partner|Owner|Officer|'
                r'Operator|Freelance|Strategist|Specialist|Expert|Coach|Speaker)\b',
                re.IGNORECASE)
            words = [w for w in last.split() if w != '...']
            if (re.search(r'[A-Z]', last) and len(words) <= 4
                    and len(last) <= 40
                    and not title_words_re.search(last)):
                company = last

        # Clean title — strip company suffix
        title = raw_title
        if company != "Unknown":
            title = re.sub(r'\s+(?:at|@|of)\s+' + re.escape(company) + r'.*$', '', title, flags=re.IGNORECASE)
        title = title.strip(' -,').rstrip('.').rstrip('...').strip() or "Unknown"

        # --- Also try to extract company from snippet (secondary pass) ---
        if company == "Unknown":
            # "at Company" in first 200 chars of snippet
            m = re.search(r'\s+(?:at|@)\s+([A-Za-z][A-Za-z0-9.\-& ]{1,40}?)(?:\s*[|,·\n]|$)', snippet[:200])
            if m:
                cand = m.group(1).strip().rstrip('.')
                if not title_words_re.search(cand):
                    company = cand
        if company == "Unknown":
            # "founder of Company" / "CEO of Company" in snippet
            m = re.search(r'(?:founder|CEO|owner|co-founder)\s+of\s+([A-Z][A-Za-z0-9.\-& ]{1,40}?)(?:\s*[|,·.\n]|$)', snippet[:200], re.IGNORECASE)
            if m:
                cand = m.group(1).strip()
                if (not re.match(r'^(?:an?\s|the\s)', cand, re.IGNORECASE)
                        and not title_words_re.search(cand)
                        and len(cand.split()) <= 5):
                    company = cand
        if company == "Unknown":
            # LinkedIn bullet pattern: "Company · Title" or "Title · Company"
            bullet_parts = [p.strip() for p in re.split(r'\s*[·•]\s*', snippet[:150])]
            for bp in bullet_parts:
                bp_clean = bp.rstrip('.')
                if (re.search(r'[A-Z]', bp_clean) and len(bp_clean.split()) <= 4
                        and len(bp_clean) <= 40
                        and not title_words_re.search(bp_clean)
                        and not re.match(r'^(?:I |My |We |The |An |A )', bp_clean)):
                    company = bp_clean
                    break

        # Infer industry from segment tag (passed via SEGMENT_INDUSTRY env or left blank)
        industry = sys.argv[1] if len(sys.argv) > 1 else "Unknown"

        print(json.dumps({
            "name": name,
            "company": company,
            "title": title,
            "industry": industry,
            "linkedin_url": url,
            "x_handle": "",
            "x_url": "",
            "company_size": "Unknown",
            "funding_stage": "Unknown",
            "source": "linkedin",
            "google_snippet": snippet[:300]
        }))
PYEOF
  echo "$py_file"
}

# ---------------------------------------------------------------------------
# search_leads <query> [title_filter] [industry]
# Discovers LinkedIn leads via Google. Returns JSON lines (one lead per line).
# ---------------------------------------------------------------------------
search_leads() {
  local query="$1"
  local title_filter="${2:-}"
  local industry="${3:-Unknown}"

  local google_query="site:linkedin.com/in ${query}"
  [[ -n "$title_filter" ]] && google_query="${google_query} (${title_filter})"

  local google_input
  google_input=$(python3 -c "
import json, sys
print(json.dumps({
    'queries': sys.argv[1],
    'maxPagesPerQuery': 2,
    'resultsPerPage': 10,
    'countryCode': 'us',
    'languageCode': 'en'
}))
" "$google_query")

  local google_results_file parser_py
  google_results_file=$(mktemp /tmp/li_google_XXXXXX.json)
  parser_py=$(write_google_parser_py)

  apify_run "$GOOGLE_ACTOR" "$google_input" 120 > "$google_results_file" 2>/dev/null || echo "[]" > "$google_results_file"

  # Pass industry as $1 to the Python parser (sys.argv[1])
  python3 "$parser_py" "$industry" < "$google_results_file"
  local exit_code=$?

  rm -f "$google_results_file" "$parser_py"
  return $exit_code
}

# ---------------------------------------------------------------------------
# get_recent_posts <linkedin_url>
# LinkedIn post scraping not implemented (requires paid actor).
# Returns a single stub entry so Scout knows to fall back to X post monitoring.
# ---------------------------------------------------------------------------
get_recent_posts() {
  local linkedin_url="$1"
  echo '{"post_url": "", "post_text": "", "post_date": "", "no_posts_available": true, "note": "LinkedIn post scraping not enabled; monitor via X handle"}'
}

# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------
case "${1:-}" in
  search_leads)     search_leads "${2:-}" "${3:-}" "${4:-Unknown}" ;;
  get_recent_posts) get_recent_posts "${2:-}" ;;
  *)
    echo "Usage: $0 {search_leads|get_recent_posts} [args...]" >&2
    exit 1
    ;;
esac
