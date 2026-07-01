#!/usr/bin/env bash
# sheets.sh — Google Sheets API v4 integration
# Requires: GOOGLE_SHEETS_API_KEY or GOOGLE_SERVICE_ACCOUNT_JSON in environment

set -euo pipefail

SHEETS_BASE="https://sheets.googleapis.com/v4/spreadsheets"
SHEETS_CONFIG="$(dirname "$0")/../config/sheets-config.json"

# Load spreadsheet ID from config
SPREADSHEET_ID=$(jq -r '.spreadsheet_id' "$SHEETS_CONFIG")
LEADS_RANGE=$(jq -r '.sheets.leads.range' "$SHEETS_CONFIG")
ENGAGEMENT_RANGE=$(jq -r '.sheets.engagement_log.range' "$SHEETS_CONFIG")

if [[ "$SPREADSHEET_ID" == "REPLACE_WITH_YOUR_SPREADSHEET_ID" ]]; then
  echo '{"error": "Spreadsheet ID not configured in config/sheets-config.json"}' >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# get_access_token
# Returns a valid Google API access token.
# Supports both API key (simple) and service account (full OAuth2).
# ---------------------------------------------------------------------------
get_access_token() {
  if [[ -n "${GOOGLE_SERVICE_ACCOUNT_FILE:-}" ]] || [[ -n "${GOOGLE_SERVICE_ACCOUNT_JSON:-}" ]]; then
    # Service account OAuth2 flow
    local sa_json
    if [[ -n "${GOOGLE_SERVICE_ACCOUNT_FILE:-}" && -f "$GOOGLE_SERVICE_ACCOUNT_FILE" ]]; then
      sa_json=$(cat "$GOOGLE_SERVICE_ACCOUNT_FILE")
    else
      sa_json="$GOOGLE_SERVICE_ACCOUNT_JSON"
    fi
    local client_email private_key scope jwt header claims signature token_response

    client_email=$(echo "$sa_json" | jq -r '.client_email')
    private_key=$(echo "$sa_json" | jq -r '.private_key')
    scope="https://www.googleapis.com/auth/spreadsheets"

    local now exp
    now=$(date +%s)
    exp=$((now + 3600))

    header=$(echo -n '{"alg":"RS256","typ":"JWT"}' | openssl base64 -A | tr '+/' '-_' | tr -d '=')
    claims=$(echo -n "{\"iss\":\"$client_email\",\"scope\":\"$scope\",\"aud\":\"https://oauth2.googleapis.com/token\",\"exp\":$exp,\"iat\":$now}" | openssl base64 -A | tr '+/' '-_' | tr -d '=')

    local signing_input="$header.$claims"
    signature=$(echo -n "$signing_input" | openssl dgst -sha256 -sign <(echo "$private_key") | openssl base64 -A | tr '+/' '-_' | tr -d '=')

    local jwt="$signing_input.$signature"

    token_response=$(curl -sS -X POST "https://oauth2.googleapis.com/token" \
      -H "Content-Type: application/x-www-form-urlencoded" \
      --data-urlencode "grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer" \
      --data-urlencode "assertion=$jwt")

    echo "$token_response" | jq -r '.access_token'
  elif [[ -n "${GOOGLE_SHEETS_API_KEY:-}" ]]; then
    # API key — less secure but simpler for read-heavy operations
    echo "key:${GOOGLE_SHEETS_API_KEY}"
  else
    echo '{"error": "No Google auth configured. Set GOOGLE_SERVICE_ACCOUNT_JSON or GOOGLE_SHEETS_API_KEY"}' >&2
    exit 1
  fi
}

# ---------------------------------------------------------------------------
# build_auth_param
# Returns the query param or header for auth depending on method.
# ---------------------------------------------------------------------------
auth_header() {
  local token
  token=$(get_access_token)
  if [[ "$token" == key:* ]]; then
    echo ""  # will use ?key= param instead
  else
    echo "Authorization: Bearer $token"
  fi
}

auth_query_param() {
  local token
  token=$(get_access_token)
  if [[ "$token" == key:* ]]; then
    echo "key=${token#key:}"
  else
    echo ""
  fi
}

# ---------------------------------------------------------------------------
# append_lead <name> <company> <title> <industry> <linkedin_url> <x_url> <company_size> <funding_stage> <region> <source> <date_found> [x_handle] [notes]
# Appends one row to the Leads sheet.
# Column order: Name|Company|Title|Industry|LinkedIn URL|X URL|Company Size|Funding Stage|Region|Source|Date Found|Status|Last Touch|Notes|X Handle
# ---------------------------------------------------------------------------
append_lead() {
  local name="$1" company="$2" title="$3" industry="${4:-Unknown}"
  local linkedin_url="$5" x_url="${6:-}" company_size="${7:-Unknown}"
  local funding_stage="${8:-Unknown}" region="${9:-US}" source="${10:-linkedin}"
  local date_found="${11:-$(date +%Y-%m-%d)}"
  local x_handle="${12:-}" notes="${13:-}"

  local token auth_hdr query_param
  token=$(get_access_token)
  auth_hdr=$(auth_header)
  query_param=$(auth_query_param)

  local body
  body=$(jq -n \
    --arg n "$name" --arg co "$company" --arg t "$title" \
    --arg ind "$industry" \
    --arg li "$linkedin_url" --arg xu "$x_url" \
    --arg cs "$company_size" --arg fs "$funding_stage" \
    --arg reg "$region" --arg src "$source" --arg df "$date_found" \
    --arg xh "$x_handle" --arg nt "$notes" \
    '{
      "values": [[$n, $co, $t, $ind, $li, $xu, $cs, $fs, $reg, $src, $df, "new", $df, $nt, $xh]]
    }')

  local url="$SHEETS_BASE/$SPREADSHEET_ID/values/$LEADS_RANGE:append?valueInputOption=USER_ENTERED"
  [[ -n "$query_param" ]] && url="$url&$query_param"

  local curl_args=("-sS" "-X" "POST" "$url" "-H" "Content-Type: application/json" "-d" "$body")
  [[ -n "$auth_hdr" ]] && curl_args+=("-H" "$auth_hdr")

  curl "${curl_args[@]}"
}

# ---------------------------------------------------------------------------
# update_lead_status <lead_name> <new_status>
# Finds the row by lead name and updates the Status column (J).
# ---------------------------------------------------------------------------
update_lead_status() {
  local lead_name="$1"
  local new_status="$2"

  local token auth_hdr query_param
  token=$(get_access_token)
  auth_hdr=$(auth_header)
  query_param=$(auth_query_param)

  # Read all leads to find the row number
  local url="$SHEETS_BASE/$SPREADSHEET_ID/values/$LEADS_RANGE"
  [[ -n "$query_param" ]] && url="$url?$query_param"

  local curl_args=("-sS" "$url")
  [[ -n "$auth_hdr" ]] && curl_args+=("-H" "$auth_hdr")

  local all_rows
  all_rows=$(curl "${curl_args[@]}")

  # Find the row index where column A matches lead_name
  local row_index
  row_index=$(echo "$all_rows" | jq --arg name "$lead_name" '
    .values | to_entries | map(select(.value[0] == $name)) | first | .key + 2
  ')

  if [[ -z "$row_index" || "$row_index" == "null" ]]; then
    echo '{"error": "Lead not found in sheet"}' >&2
    return 1
  fi

  # Update column L (Status) and M (Last Touch)
  local today
  today=$(date +%Y-%m-%d)
  local update_body
  update_body=$(jq -n --arg status "$new_status" --arg today "$today" \
    '{"values": [[$status, $today]]}')

  local update_url="$SHEETS_BASE/$SPREADSHEET_ID/values/Leads!L${row_index}:M${row_index}?valueInputOption=USER_ENTERED"
  [[ -n "$query_param" ]] && update_url="$update_url&$query_param"

  local ucurl_args=("-sS" "-X" "PUT" "$update_url" "-H" "Content-Type: application/json" "-d" "$update_body")
  [[ -n "$auth_hdr" ]] && ucurl_args+=("-H" "$auth_hdr")

  curl "${ucurl_args[@]}"
}

# ---------------------------------------------------------------------------
# append_engagement <date> <lead_name> <platform> <action_type> <post_url> <copy_used> <status> <executed> <lead_response>
# Appends one row to the Engagement Log sheet.
# ---------------------------------------------------------------------------
append_engagement() {
  local date="$1" lead_name="$2" platform="$3" action_type="$4"
  local post_url="$5" copy_used="$6" status="$7" executed="$8" lead_response="${9:-}"

  local auth_hdr query_param
  auth_hdr=$(auth_header)
  query_param=$(auth_query_param)

  local body
  body=$(jq -n \
    --arg d "$date" --arg ln "$lead_name" --arg pl "$platform" \
    --arg at "$action_type" --arg pu "$post_url" --arg cu "$copy_used" \
    --arg st "$status" --arg ex "$executed" --arg lr "$lead_response" \
    '{"values": [[$d, $ln, $pl, $at, $pu, $cu, $st, $ex, $lr]]}')

  local url="$SHEETS_BASE/$SPREADSHEET_ID/values/$ENGAGEMENT_RANGE:append?valueInputOption=USER_ENTERED"
  [[ -n "$query_param" ]] && url="$url&$query_param"

  local curl_args=("-sS" "-X" "POST" "$url" "-H" "Content-Type: application/json" "-d" "$body")
  [[ -n "$auth_hdr" ]] && curl_args+=("-H" "$auth_hdr")

  curl "${curl_args[@]}"
}

# ---------------------------------------------------------------------------
# read_leads
# Returns all rows from the Leads sheet as JSON.
# ---------------------------------------------------------------------------
read_leads() {
  local auth_hdr query_param
  auth_hdr=$(auth_header)
  query_param=$(auth_query_param)

  local url="$SHEETS_BASE/$SPREADSHEET_ID/values/$LEADS_RANGE"
  [[ -n "$query_param" ]] && url="$url?$query_param"

  local curl_args=("-sS" "$url")
  [[ -n "$auth_hdr" ]] && curl_args+=("-H" "$auth_hdr")

  curl "${curl_args[@]}"
}

# ---------------------------------------------------------------------------
# setup_headers
# Writes the header row to both Leads and Engagement Log sheets (row 1).
# Run once when setting up a new spreadsheet or after a schema change.
# ---------------------------------------------------------------------------
setup_headers() {
  local auth_hdr query_param
  auth_hdr=$(auth_header)
  query_param=$(auth_query_param)

  # Leads header
  local leads_header
  leads_header='{"values": [["Name","Company","Title","Industry","LinkedIn URL","X URL","Company Size","Funding Stage","Region","Source","Date Found","Status","Last Touch","Notes","X Handle"]]}'
  local leads_url="$SHEETS_BASE/$SPREADSHEET_ID/values/Leads!A1:O1?valueInputOption=USER_ENTERED"
  [[ -n "$query_param" ]] && leads_url="$leads_url&$query_param"
  local curl_args=("-sS" "-X" "PUT" "$leads_url" "-H" "Content-Type: application/json" "-d" "$leads_header")
  [[ -n "$auth_hdr" ]] && curl_args+=("-H" "$auth_hdr")
  curl "${curl_args[@]}" > /dev/null

  # Engagement Log header — URL-encode the space in the tab name
  local eng_header
  eng_header='{"values": [["Date","Lead Name","Platform","Action Type","Post URL","Copy Used","Status","Executed","Lead Response"]]}'
  local eng_range_encoded
  eng_range_encoded=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1], safe='!:'))" "Engagement Log!A1:I1")
  local eng_url="$SHEETS_BASE/$SPREADSHEET_ID/values/${eng_range_encoded}?valueInputOption=USER_ENTERED"
  [[ -n "$query_param" ]] && eng_url="$eng_url&$query_param"
  local curl_args2=("-sS" "-X" "PUT" "$eng_url" "-H" "Content-Type: application/json" "-d" "$eng_header")
  [[ -n "$auth_hdr" ]] && curl_args2+=("-H" "$auth_hdr")
  curl "${curl_args2[@]}" > /dev/null

  echo '{"status": "headers written"}'
}

# ---------------------------------------------------------------------------
# update_lead_x <lead_name> <x_url> <x_handle>
# Finds the row by lead name and updates X URL (col F) and X Handle (col O).
# ---------------------------------------------------------------------------
update_lead_x() {
  local lead_name="$1"
  local x_url="$2"
  local x_handle="$3"

  local token auth_hdr query_param
  token=$(get_access_token)
  auth_hdr=$(auth_header)
  query_param=$(auth_query_param)

  local url="$SHEETS_BASE/$SPREADSHEET_ID/values/$LEADS_RANGE"
  [[ -n "$query_param" ]] && url="$url?$query_param"

  local curl_args=("-sS" "$url")
  [[ -n "$auth_hdr" ]] && curl_args+=("-H" "$auth_hdr")

  local all_rows
  all_rows=$(curl "${curl_args[@]}")

  local row_index
  row_index=$(echo "$all_rows" | jq --arg name "$lead_name" '
    .values | to_entries | map(select(.value[0] == $name)) | first | .key + 2
  ')

  if [[ -z "$row_index" || "$row_index" == "null" ]]; then
    echo "{\"error\": \"Lead not found: $lead_name\"}" >&2
    return 1
  fi

  # Update F (X URL) — single cell
  local xu_body
  xu_body=$(jq -n --arg v "$x_url" '{"values": [[$v]]}')
  local xu_url="$SHEETS_BASE/$SPREADSHEET_ID/values/Leads!F${row_index}:F${row_index}?valueInputOption=USER_ENTERED"
  [[ -n "$query_param" ]] && xu_url="$xu_url&$query_param"
  local xu_args=("-sS" "-X" "PUT" "$xu_url" "-H" "Content-Type: application/json" "-d" "$xu_body")
  [[ -n "$auth_hdr" ]] && xu_args+=("-H" "$auth_hdr")
  curl "${xu_args[@]}" > /dev/null

  # Update O (X Handle) — single cell
  local xh_body
  xh_body=$(jq -n --arg v "$x_handle" '{"values": [[$v]]}')
  local xh_url="$SHEETS_BASE/$SPREADSHEET_ID/values/Leads!O${row_index}:O${row_index}?valueInputOption=USER_ENTERED"
  [[ -n "$query_param" ]] && xh_url="$xh_url&$query_param"
  local xh_args=("-sS" "-X" "PUT" "$xh_url" "-H" "Content-Type: application/json" "-d" "$xh_body")
  [[ -n "$auth_hdr" ]] && xh_args+=("-H" "$auth_hdr")
  curl "${xh_args[@]}" > /dev/null

  echo "{\"status\": \"updated\", \"row\": $row_index, \"x_handle\": \"$x_handle\"}"
}

# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------
case "${1:-}" in
  append_lead)          append_lead "${@:2}" ;;
  update_lead_status)   update_lead_status "${2:-}" "${3:-}" ;;
  update_lead_x)        update_lead_x "${2:-}" "${3:-}" "${4:-}" ;;
  append_engagement)    append_engagement "${@:2}" ;;
  read_leads)           read_leads ;;
  setup_headers)        setup_headers ;;
  *)
    echo "Usage: $0 {append_lead|update_lead_status|update_lead_x|append_engagement|read_leads|setup_headers} [args...]" >&2
    exit 1
    ;;
esac
