#!/usr/bin/env bash
# twitter.sh — X (Twitter) integration
#
# READ operations (search, timelines, profile lookup) use Apify — no Twitter paid tier needed.
# WRITE operations (follow, like, reply, retweet) use Twitter API free tier.
#
# Requires:
#   APIFY_API_KEY                — for all read/discovery operations
#   TWITTER_API_KEY              — for write operations only
#   TWITTER_API_SECRET           — for write operations only
#   TWITTER_ACCESS_TOKEN         — for write operations only
#   TWITTER_ACCESS_SECRET        — for write operations only

set -euo pipefail

APIFY_BASE="https://api.apify.com/v2"
TWITTER_BASE="https://api.twitter.com/2"
APIFY_KEY="${APIFY_API_KEY:-}"
ACCESS_TOKEN="${TWITTER_ACCESS_TOKEN:-}"
ACCESS_SECRET="${TWITTER_ACCESS_SECRET:-}"
API_KEY="${TWITTER_API_KEY:-}"
API_SECRET="${TWITTER_API_SECRET:-}"

# ---------------------------------------------------------------------------
# apify_run <actor_id> <input_json> [timeout_seconds]
# Starts an Apify actor run, polls until done, returns dataset items as JSON.
# ---------------------------------------------------------------------------
apify_run() {
  local actor_id="$1"
  local input_json="$2"
  local timeout="${3:-120}"

  if [[ -z "$APIFY_KEY" ]]; then
    echo '{"error": "APIFY_API_KEY not set"}' >&2
    return 1
  fi

  local run_response
  run_response=$(curl -sS -X POST \
    "$APIFY_BASE/acts/$actor_id/runs?token=$APIFY_KEY" \
    -H "Content-Type: application/json" \
    -d "$input_json")

  local run_id
  run_id=$(echo "$run_response" | jq -r '.data.id // empty')
  if [[ -z "$run_id" ]]; then
    echo '{"error": "Failed to start Apify run"}' >&2
    return 1
  fi

  local status="RUNNING"
  local attempts=0
  local max_attempts=$(( timeout / 5 ))
  while [[ "$status" == "RUNNING" || "$status" == "READY" ]] && [[ $attempts -lt $max_attempts ]]; do
    sleep 5
    status=$(curl -sS "$APIFY_BASE/actor-runs/$run_id?token=$APIFY_KEY" | jq -r '.data.status')
    attempts=$((attempts + 1))
  done

  if [[ "$status" != "SUCCEEDED" ]]; then
    echo "{\"error\": \"Apify run ended with status: $status\"}" >&2
    return 1
  fi

  local dataset_id
  dataset_id=$(curl -sS "$APIFY_BASE/actor-runs/$run_id?token=$APIFY_KEY" | jq -r '.data.defaultDatasetId')
  curl -sS "$APIFY_BASE/datasets/$dataset_id/items?token=$APIFY_KEY&format=json"
}

# ---------------------------------------------------------------------------
# find_x_handle <full_name> <company>
# Finds an X profile via Google Search (apify/google-search-scraper).
# Queries: "FullName" "Company" site:x.com  (drops company if Unknown)
# Returns: {x_handle, x_url, confidence}
# ---------------------------------------------------------------------------

# Skipped X path segments that are not real user handles
_X_SKIP_HANDLES="home explore notifications messages search settings i intent compose hashtag"

_write_x_parser_py() {
  local py_file
  py_file=$(mktemp /tmp/x_parser_XXXXXX.py)
  cat > "$py_file" << 'PYEOF'
import json, sys, re

SKIP = {"home","explore","notifications","messages","search",
        "settings","i","intent","compose","hashtag"}

try:
    items = json.load(sys.stdin)
except Exception:
    items = []

for item in items:
    for result in item.get("organicResults", []):
        url = result.get("url", "")
        # Match x.com/username or twitter.com/username
        m = re.match(
            r"https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,50})/?(?:\?.*)?$",
            url
        )
        if not m:
            continue
        username = m.group(1)
        if username.lower() in SKIP:
            continue
        canonical = "https://x.com/" + username
        print(json.dumps({
            "x_handle": "@" + username,
            "x_url": canonical,
            "confidence": "high"
        }))
        sys.exit(0)

# No match found
print(json.dumps({"x_handle": "", "x_url": "", "confidence": "none"}))
PYEOF
  echo "$py_file"
}

find_x_handle() {
  local full_name="$1"
  local company="$2"

  # Build Google query
  local google_query
  if [[ "$company" == "Unknown" || -z "$company" ]]; then
    google_query="\"${full_name}\" site:x.com"
  else
    google_query="\"${full_name}\" \"${company}\" site:x.com"
  fi

  local google_input
  google_input=$(python3 -c "
import json, sys
print(json.dumps({
    'queries': sys.argv[1],
    'maxPagesPerQuery': 1,
    'resultsPerPage': 10,
    'countryCode': 'us',
    'languageCode': 'en'
}))
" "$google_query" 2>/dev/null) || {
    echo '{"x_handle": "", "x_url": "", "confidence": "none"}'
    return 0
  }

  local results_file parser_py
  results_file=$(mktemp /tmp/x_google_XXXXXX.json)
  parser_py=$(_write_x_parser_py)

  apify_run "apify~google-search-scraper" "$google_input" 90 > "$results_file" 2>/dev/null \
    || echo "[]" > "$results_file"

  local output
  output=$(python3 "$parser_py" < "$results_file" 2>/dev/null \
    || echo '{"x_handle": "", "x_url": "", "confidence": "none"}')

  rm -f "$results_file" "$parser_py"
  echo "$output"
}

# ---------------------------------------------------------------------------
# get_recent_tweets_apify <x_handle> [max_items]
# Fetches a user's recent tweets via Apify (no Twitter API read access needed).
# Returns JSON lines, one tweet per line.
# ---------------------------------------------------------------------------
get_recent_tweets_apify() {
  local handle="${1#@}"  # strip leading @
  local max_items="${2:-10}"

  local input
  input=$(jq -n --arg url "https://x.com/$handle" --argjson max "$max_items" '{
    "startUrls": [{"url": $url}],
    "maxItems": $max,
    "includeReplies": false
  }')

  local results
  results=$(apify_run "apidojo~tweet-scraper" "$input" 120 2>/dev/null || echo "[]")

  echo "$results" | jq -c '.[]? | {
    tweet_id: (.id // .tweetId // ""),
    post_url: ("https://x.com/" + (.author.userName // "") + "/status/" + (.id // "")),
    post_text: (.text // .fullText // ""),
    post_date: (.createdAt // ""),
    likes: (.likeCount // 0),
    retweets: (.retweetCount // 0),
    replies: (.replyCount // 0)
  } | select(.post_text != "")'
}

# ---------------------------------------------------------------------------
# oauth1_post <url> <body>
# Signs and POSTs using OAuth 1.0a for write-only Twitter API free tier.
# ---------------------------------------------------------------------------
oauth1_post() {
  local url="$1"
  local body="$2"

  for var in API_KEY API_SECRET ACCESS_TOKEN ACCESS_SECRET; do
    if [[ -z "${!var:-}" ]]; then
      echo "{\"error\": \"$var not set — required for Twitter write operations\"}" >&2
      return 1
    fi
  done

  local timestamp nonce signature_base signing_key signature oauth_header
  timestamp=$(date +%s)
  nonce=$(openssl rand -hex 16)

  local params="oauth_consumer_key=${API_KEY}&oauth_nonce=${nonce}&oauth_signature_method=HMAC-SHA1&oauth_timestamp=${timestamp}&oauth_token=${ACCESS_TOKEN}&oauth_version=1.0"
  signature_base="POST&$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1],safe=''))" "$url")&$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1],safe=''))" "$params")"
  signing_key="${API_SECRET}&${ACCESS_SECRET}"
  signature=$(echo -n "$signature_base" | openssl dgst -sha256 -hmac "$signing_key" -binary | openssl base64 | tr -d '\n')
  signature=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1],safe=''))" "$signature")

  oauth_header="OAuth oauth_consumer_key=\"${API_KEY}\", oauth_nonce=\"${nonce}\", oauth_signature=\"${signature}\", oauth_signature_method=\"HMAC-SHA1\", oauth_timestamp=\"${timestamp}\", oauth_token=\"${ACCESS_TOKEN}\", oauth_version=\"1.0\""

  curl -sS -X POST "$url" \
    -H "Authorization: $oauth_header" \
    -H "Content-Type: application/json" \
    -d "$body"
}

# ---------------------------------------------------------------------------
# get_user_id_apify <username_or_x_url>
# Extracts or returns the username from a given handle or x.com URL.
# The "user ID" in this context is the @username (handle), which is what
# downstream callers (follow_user, like_tweet) need to build API URLs.
# tweet-scraper is not used — it does not reliably return numeric IDs.
# ---------------------------------------------------------------------------
get_user_id_apify() {
  local input="${1#@}"   # strip leading @ if present

  # If a full URL was passed, extract the username path segment
  local username
  username=$(python3 -c "
import sys, re
raw = sys.argv[1]
m = re.match(r'https?://(?:www\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,50})', raw)
if m:
    print(m.group(1))
else:
    print(raw)
" "$input" 2>/dev/null || echo "$input")

  echo "$username"
}

# ---------------------------------------------------------------------------
# WRITE OPERATIONS — use Twitter API free tier
# ---------------------------------------------------------------------------

post_reply() {
  local tweet_id="$1"
  local reply_text="$2"
  local body
  body=$(jq -n --arg text "$reply_text" --arg tid "$tweet_id" \
    '{"text": $text, "reply": {"in_reply_to_tweet_id": $tid}}')
  oauth1_post "$TWITTER_BASE/tweets" "$body"
}

follow_user() {
  local username="${1#@}"
  # Get auth user id via API (free tier allows /users/me)
  local auth_user_id
  auth_user_id=$(curl -sS "$TWITTER_BASE/users/me" \
    -H "Authorization: Bearer ${TWITTER_BEARER_TOKEN:-}" 2>/dev/null | jq -r '.data.id // empty')

  # Fall back to Apify lookup if bearer isn't set
  [[ -z "$auth_user_id" ]] && auth_user_id=$(get_user_id_apify "$username")

  local target_id
  target_id=$(get_user_id_apify "$username")

  [[ -z "$target_id" ]] && { echo '{"error": "Target user not found"}' >&2; return 1; }

  local body
  body=$(jq -n --arg tid "$target_id" '{"target_user_id": $tid}')
  oauth1_post "$TWITTER_BASE/users/$auth_user_id/following" "$body"
}

like_tweet() {
  local tweet_id="$1"
  local auth_user_id
  auth_user_id=$(curl -sS "$TWITTER_BASE/users/me" \
    -H "Authorization: Bearer ${TWITTER_BEARER_TOKEN:-}" 2>/dev/null | jq -r '.data.id // empty')

  [[ -z "$auth_user_id" ]] && { echo '{"error": "Could not determine auth user ID"}' >&2; return 1; }

  local body
  body=$(jq -n --arg tid "$tweet_id" '{"tweet_id": $tid}')
  oauth1_post "$TWITTER_BASE/users/$auth_user_id/likes" "$body"
}

retweet_with_comment() {
  local tweet_id="$1"
  local comment_text="$2"
  local full_text="$comment_text https://x.com/i/web/status/$tweet_id"
  local body
  body=$(jq -n --arg text "$full_text" '{"text": $text}')
  oauth1_post "$TWITTER_BASE/tweets" "$body"
}

# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------
case "${1:-}" in
  find_x_handle)             find_x_handle "${2:-}" "${3:-}" ;;
  get_recent_tweets_apify)   get_recent_tweets_apify "${2:-}" "${3:-10}" ;;
  post_reply)                post_reply "${2:-}" "${3:-}" ;;
  follow_user)               follow_user "${2:-}" ;;
  like_tweet)                like_tweet "${2:-}" ;;
  retweet_with_comment)      retweet_with_comment "${2:-}" "${3:-}" ;;
  *)
    echo "Usage: $0 {find_x_handle|get_recent_tweets_apify|post_reply|follow_user|like_tweet|retweet_with_comment} [args...]" >&2
    exit 1
    ;;
esac
