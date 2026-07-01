#!/usr/bin/env bash
# slack.sh — Slack Web API integration
# Requires: SLACK_BOT_TOKEN in environment

set -euo pipefail

SLACK_BASE="https://slack.com/api"
SLACK_TOKEN="${SLACK_BOT_TOKEN:-}"
SLACK_CONFIG="$(dirname "$0")/../config/slack-config.json"
PENDING_FILE="$(dirname "$0")/../data/pending-slack-messages.json"

if [[ -z "$SLACK_TOKEN" ]]; then
  echo '{"error": "SLACK_BOT_TOKEN not set"}' >&2
  exit 1
fi

CHANNEL_ID=$(jq -r '.lead_gen_channel_id' "$SLACK_CONFIG")

# ---------------------------------------------------------------------------
# send_message <channel_id> <text>
# Sends a message to a Slack channel.
# Returns the message ts (timestamp) used for threading.
# ---------------------------------------------------------------------------
send_message() {
  local channel="${1:-$CHANNEL_ID}"
  local text="$2"

  local body
  body=$(jq -n --arg channel "$channel" --arg text "$text" \
    '{"channel": $channel, "text": $text, "mrkdwn": true}')

  local response
  response=$(curl -sS -X POST "$SLACK_BASE/chat.postMessage" \
    -H "Authorization: Bearer $SLACK_TOKEN" \
    -H "Content-Type: application/json" \
    -d "$body")

  if [[ "$(echo "$response" | jq -r '.ok')" != "true" ]]; then
    echo "{\"error\": \"Slack send failed\", \"detail\": $(echo "$response" | jq '.error')}" >&2
    return 1
  fi

  echo "$response" | jq -r '.ts'
}

# ---------------------------------------------------------------------------
# send_action_alert <action_json>
# Formats and sends a single action opportunity alert to Slack.
# Saves the resulting message ts to pending-slack-messages.json.
# Returns the ts of the sent message.
# ---------------------------------------------------------------------------
send_action_alert() {
  local action_json="$1"

  local action_id lead_name lead_company platform action_type post_snippet drafted_copy post_url rationale
  action_id=$(echo "$action_json" | jq -r '.id')
  lead_name=$(echo "$action_json" | jq -r '.lead_name')
  lead_company=$(echo "$action_json" | jq -r '.lead_company')
  platform=$(echo "$action_json" | jq -r '.platform')
  action_type=$(echo "$action_json" | jq -r '.type')
  post_snippet=$(echo "$action_json" | jq -r '.post_snippet // ""' | cut -c1-200)
  drafted_copy=$(echo "$action_json" | jq -r '.drafted_copy // ""')
  post_url=$(echo "$action_json" | jq -r '.post_url // .profile_url // ""')
  rationale=$(echo "$action_json" | jq -r '.rationale // ""')
  local tags
  tags=$(echo "$action_json" | jq -r '.pain_point_tags // [] | join(" | ")')

  local message
  case "$action_type" in
    comment)
      message="*${lead_name}* — ${lead_company}
📍 ${platform^} post
> \"${post_snippet}\"
🏷️ ${tags}

Recommended: *Comment*
Draft:
\"${drafted_copy}\"

Reply: \`approve\` · \`edit [your version]\` · \`skip\`
_${post_url}_"
      ;;
    follow)
      message="*${lead_name}* — ${lead_company}
🆕 New ${platform^} lead from ICP search
${post_url}

Recommended: *Follow*
Reason: ${rationale}

Reply: \`approve\` · \`skip\`"
      ;;
    like)
      message="*${lead_name}* — ${lead_company}
📍 ${platform^} post
> \"${post_snippet}\"
🏷️ ${tags}

Recommended: *Like* (buying signal, not strong enough for a comment)
${post_url}

Reply: \`approve\` · \`skip\`"
      ;;
    repost)
      message="*${lead_name}* — ${lead_company}
📍 ${platform^} post worth sharing
> \"${post_snippet}\"

Recommended: *Repost with context*
Draft context:
\"${drafted_copy}\"

Reply: \`approve\` · \`edit [your context]\` · \`skip\`
_${post_url}_"
      ;;
    *)
      message="*${lead_name}* — ${lead_company}
Action: ${action_type} on ${platform}
${post_url}

Reply: \`approve\` · \`skip\`"
      ;;
  esac

  local ts
  ts=$(send_message "$CHANNEL_ID" "$message")

  # Save to pending messages file for reply processing
  local pending_entry
  pending_entry=$(jq -n \
    --arg id "$action_id" --arg ts "$ts" --arg type "$action_type" \
    --arg lead "$lead_name" --arg platform "$platform" \
    --arg copy "$drafted_copy" --arg url "$post_url" \
    --arg date "$(date +%Y-%m-%d)" \
    '{action_id: $id, slack_ts: $ts, action_type: $type, lead_name: $lead, platform: $platform, drafted_copy: $copy, post_url: $url, sent_date: $date, processed: false}')

  # Append to pending file
  if [[ -f "$PENDING_FILE" ]]; then
    local existing
    existing=$(cat "$PENDING_FILE")
    echo "$existing" | jq --argjson entry "$pending_entry" '. + [$entry]' > "$PENDING_FILE"
  else
    echo "[$pending_entry]" > "$PENDING_FILE"
  fi

  echo "$ts"
}

# ---------------------------------------------------------------------------
# get_pending_replies
# Checks all unprocessed pending messages for thread replies.
# Returns JSON array of {action_id, reply_text, command, args} objects.
# ---------------------------------------------------------------------------
get_pending_replies() {
  if [[ ! -f "$PENDING_FILE" ]]; then
    echo "[]"
    return 0
  fi

  local pending
  pending=$(cat "$PENDING_FILE")
  local unprocessed
  unprocessed=$(echo "$pending" | jq '[.[] | select(.processed == false)]')
  local count
  count=$(echo "$unprocessed" | jq 'length')

  if [[ "$count" -eq 0 ]]; then
    echo "[]"
    return 0
  fi

  local replies=()

  while IFS= read -r item; do
    local ts action_id
    ts=$(echo "$item" | jq -r '.slack_ts')
    action_id=$(echo "$item" | jq -r '.action_id')

    # Fetch thread replies
    local thread_response
    thread_response=$(curl -sS \
      "$SLACK_BASE/conversations.replies?channel=$CHANNEL_ID&ts=$ts&limit=10" \
      -H "Authorization: Bearer $SLACK_TOKEN")

    # Skip the first message (original alert), look at replies
    local reply_text
    reply_text=$(echo "$thread_response" | jq -r '.messages[1:][0].text // ""')

    if [[ -n "$reply_text" ]]; then
      # Parse command
      local command args=""
      if echo "$reply_text" | grep -qi "^approve"; then
        command="approve"
      elif echo "$reply_text" | grep -qi "^skip"; then
        command="skip"
      elif echo "$reply_text" | grep -qi "^edit "; then
        command="edit"
        args=$(echo "$reply_text" | sed 's/^[Ee]dit //i')
      elif echo "$reply_text" | grep -qi "^execute"; then
        command="execute"
      elif echo "$reply_text" | grep -qi "^logged"; then
        command="logged"
      else
        command="unknown"
        args="$reply_text"
      fi

      replies+=("$(jq -n \
        --arg aid "$action_id" --arg cmd "$command" --arg args "$args" \
        --arg reply "$reply_text" \
        '{action_id: $aid, command: $cmd, args: $args, reply_text: $reply}')")

      # Mark as processed in pending file
      pending=$(echo "$pending" | jq --arg ts "$ts" \
        'map(if .slack_ts == $ts then .processed = true else . end)')
      echo "$pending" > "$PENDING_FILE"
    fi
  done < <(echo "$unprocessed" | jq -c '.[]')

  # Return array of replies
  if [[ ${#replies[@]} -eq 0 ]]; then
    echo "[]"
  else
    printf '%s\n' "${replies[@]}" | jq -s '.'
  fi
}

# ---------------------------------------------------------------------------
# send_summary <date> <n_actions> <n_comments> <n_follows> <n_likes> <market_note>
# Sends the daily summary message to Slack.
# ---------------------------------------------------------------------------
send_summary() {
  local date="$1" n_actions="$2" n_comments="$3" n_follows="$4" n_likes="$5" market_note="$6"

  local message
  message="📋 *More Lead Gen — Today's Run Complete* (${date})
Opportunities queued: ${n_actions}
Comments ready: ${n_comments} | Follows: ${n_follows} | Likes: ${n_likes}

Market note: ${market_note}

Reply to any alert above with \`approve\`, \`edit [copy]\`, or \`skip\`."

  send_message "$CHANNEL_ID" "$message"
}

# ---------------------------------------------------------------------------
# send_linkedin_manual_alert <lead_name> <copy> <post_url>
# Sends a manual action request for LinkedIn comments (no API support).
# ---------------------------------------------------------------------------
send_linkedin_manual_alert() {
  local lead_name="$1" copy="$2" post_url="$3"

  local message
  message="⚠️ *LinkedIn comment for ${lead_name} needs manual posting* (API restriction)

Copy ready:
\"${copy}\"

Post: ${post_url}

Reply \`logged\` when done."

  send_message "$CHANNEL_ID" "$message"
}

# ---------------------------------------------------------------------------
# send_weekly_report <report_text>
# send_monthly_report <report_text>
# ---------------------------------------------------------------------------
send_weekly_report()  { send_message "$CHANNEL_ID" "$1"; }
send_monthly_report() { send_message "$CHANNEL_ID" "$1"; }

# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------
case "${1:-}" in
  send_message)              send_message "${2:-$CHANNEL_ID}" "${3:-}" ;;
  send_action_alert)         send_action_alert "${2:-}" ;;
  get_pending_replies)       get_pending_replies ;;
  send_summary)              send_summary "${@:2}" ;;
  send_linkedin_manual_alert) send_linkedin_manual_alert "${2:-}" "${3:-}" "${4:-}" ;;
  send_weekly_report)        send_weekly_report "${2:-}" ;;
  send_monthly_report)       send_monthly_report "${2:-}" ;;
  *)
    echo "Usage: $0 {send_message|send_action_alert|get_pending_replies|send_summary|send_weekly_report|send_monthly_report} [args...]" >&2
    exit 1
    ;;
esac
