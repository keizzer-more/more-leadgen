# More Lead Gen — Setup Guide

This system runs a daily LinkedIn + X lead gen operation for More using a 3-agent Claude Code team. One-time setup takes about 30–45 minutes.

---

## Prerequisites

- Claude Code CLI installed and authenticated
- `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` set in `.claude/settings.local.json` (already done in this project)
- `jq` installed: `brew install jq`
- `openssl` installed (usually pre-installed on macOS)
- `python3` installed (for URL encoding in Twitter script)

---

## Step 1: Configure API Keys

Copy the example env file and fill in your credentials:

```bash
cp setup/.env.example .env
```

Edit `.env` with your actual values. See each section below for where to get credentials.

Load the env vars before running the agent team:
```bash
source .env
```

To make this permanent, add `source /path/to/more-leadgen/.env` to your `~/.zshrc` or `~/.bash_profile`.

### 1a. Apify (LinkedIn scraping)
1. Sign up at https://console.apify.com
2. Go to **Settings → Integrations → API tokens**
3. Create a token and paste into `APIFY_API_KEY`
4. Note: Apify charges per actor run. LinkedIn scraping is approximately $0.50–$2 per 50 leads. Budget ~$30/month for daily runs.

### 1b. Twitter / X API v2
1. Apply for a developer account at https://developer.twitter.com
2. Create a Project + App
3. Under **User authentication settings**, enable OAuth 1.0a with Read+Write permissions
4. Copy Bearer Token, API Key, API Secret, Access Token, Access Token Secret into `.env`
5. The free tier allows 1,500 tweets/month and basic read access. If you need more, upgrade to Basic ($100/month).

### 1c. Google Sheets
**Recommended: Service Account**
1. Go to https://console.cloud.google.com
2. Create a new project (or use existing)
3. Enable the Google Sheets API
4. Go to **IAM & Admin → Service Accounts**
5. Create a service account, download the JSON key
6. Paste the entire JSON as `GOOGLE_SERVICE_ACCOUNT_JSON` in `.env`
7. In your Google Sheet, click **Share** and add the service account email (e.g., `name@project.iam.gserviceaccount.com`) with **Editor** access

**Simpler: API Key** (if the sheet is accessible with link sharing)
1. Go to https://console.cloud.google.com → APIs & Services → Credentials
2. Create an API Key, restrict it to Google Sheets API
3. Paste into `GOOGLE_SHEETS_API_KEY`

### 1d. Slack Bot
1. Go to https://api.slack.com/apps and click **Create New App**
2. Choose **From scratch**, give it a name like "More Lead Gen"
3. Under **OAuth & Permissions**, add these Bot Token Scopes:
   - `chat:write` — send messages
   - `channels:history` — read replies for command processing
   - `channels:read` — list channels
4. Install the app to your workspace
5. Copy the **Bot User OAuth Token** (`xoxb-...`) into `SLACK_BOT_TOKEN`
6. Invite the bot to your lead gen channel: `/invite @More Lead Gen`
7. Get the Channel ID: right-click the channel in Slack → **View channel details** → scroll to bottom for the ID
8. Paste channel ID into `config/slack-config.json`
9. Get your own Slack User ID: click your profile → **Profile** → the three-dot menu → **Copy member ID**
10. Paste into `config/slack-config.json` under `keizzer_user_id`

---

## Step 2: Set Up Google Sheets

1. Create a new Google Sheet at https://sheets.google.com
2. Rename "Sheet1" to `Leads`
3. Add a second tab named `Engagement Log`
4. Paste the header rows (from `schemas/leads-sheet.md`)
5. Copy the spreadsheet ID from the URL — it's the long string between `/d/` and `/edit`
6. Paste into `config/sheets-config.json` under `spreadsheet_id`

---

## Step 3: Make Scripts Executable

```bash
chmod +x scripts/*.sh
```

Test each script:
```bash
# Test Slack connection
bash scripts/slack.sh send_message "CHANNEL_ID" "More Lead Gen system online. Test message."

# Test Sheets connection
bash scripts/sheets.sh read_leads

# Test Twitter search (read-only, no write credentials needed)
bash scripts/twitter.sh search_users "saas founder hiring"
```

---

## Step 4: Run Your First Daily Cycle

From inside the `more-leadgen/` directory, open Claude Code:

```bash
cd /path/to/more-leadgen
claude
```

Then paste the prompt from `prompts/daily-spawn.md`.

The three agents will spawn and run sequentially:
1. Scout discovers leads and monitors signals (~10–15 min)
2. Strategist drafts copy and builds the queue (~5 min)
3. Operator sends Slack alerts and processes replies (~5 min)

---

## Step 5: Daily Operation Workflow

**Every morning:**
1. Open Slack — you'll see individual alerts for each opportunity
2. Reply to each:
   - `approve` — execute the action as-is
   - `edit [your version]` — use your version instead and execute
   - `skip` — skip this one
3. LinkedIn comments can't be automated. Operator will send a separate message with the copy to paste manually.

**Weekly (Fridays):** Automatic Slack report in the channel.

**Monthly (1st of month):** Automatic pipeline report in the channel.

---

## Automation (Optional): Daily Cron

To run automatically every weekday morning:

```bash
# Open crontab
crontab -e

# Add this line (runs at 7am Mon-Fri)
0 7 * * 1-5 cd /path/to/more-leadgen && source .env && claude --print "$(cat prompts/daily-spawn.md)" >> logs/daily-run.log 2>&1
```

Create the logs directory first:
```bash
mkdir -p logs
```

Note: `claude --print` runs non-interactively. Review `logs/daily-run.log` to see what the team did.

---

## File Reference

```
more-leadgen/
├── CLAUDE.md                     Shared context — all agents read this
├── .claude/
│   ├── agents/
│   │   ├── scout.md              Scout agent definition
│   │   ├── strategist.md         Strategist agent definition
│   │   └── operator.md           Operator agent definition
│   └── settings.local.json       Agent teams enabled, script permissions
├── config/
│   ├── icp.json                  ICP segments and buying signal keywords
│   ├── keizzer-voice.md          Copy voice guide
│   ├── sheets-config.json        Google Sheets IDs (FILL IN)
│   └── slack-config.json         Slack channel/user config (FILL IN)
├── data/
│   ├── leads.json                Local lead cache (dedup)
│   ├── action-queue.json         Today's prioritized action queue
│   ├── engagement-log.json       All actions ever taken
│   ├── pending-slack-messages.json  Awaiting Keizzer's replies
│   └── briefings/                Daily Scout→Strategist briefings
├── scripts/
│   ├── linkedin.sh               Apify LinkedIn API
│   ├── twitter.sh                X API v2
│   ├── sheets.sh                 Google Sheets API
│   └── slack.sh                  Slack Web API
├── prompts/
│   └── daily-spawn.md            Copy-paste to launch daily team
├── schemas/
│   └── leads-sheet.md            Google Sheets setup instructions
└── setup/
    ├── README.md                 This file
    └── .env.example              Environment variable template
```

---

## Troubleshooting

**Slack messages not sending:** Check that the bot is invited to the channel (`/invite @More Lead Gen`). Verify `SLACK_BOT_TOKEN` is loaded.

**LinkedIn search returning 0 results:** Apify actors may need 2–5 minutes per run. If consistently empty, check your `APIFY_API_KEY` and the actor name in `scripts/linkedin.sh`.

**Twitter write operations failing:** Confirm your app has Read+Write OAuth 1.0a permissions enabled in the developer portal. Regenerate tokens after changing permissions.

**Sheets append failing with 403:** The service account email isn't added as an Editor on your spreadsheet. Share the sheet with it.

**Agents not spawning:** Confirm `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` is in `.claude/settings.local.json` and you're running Claude Code v2.1.178+.
