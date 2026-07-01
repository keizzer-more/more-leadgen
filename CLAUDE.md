# More Lead Gen — Shared Agent Context

## Company
**More** (morestaffing.co) — Keizzer Alvarez, Founder  
We help founders and operators at growing companies build high-performing teams through staffing and fractional talent solutions. We solve the overhead, recruiting friction, and risk that comes with scaling a team, especially in a remote-first world.

## What This System Does
Runs a continuous LinkedIn + X lead gen operation for More. Three agents work in sequence each day:
1. **Scout** discovers and logs new ICP leads, monitors existing leads for buying signals
2. **Strategist** drafts engagement copy and builds a prioritized action queue
3. **Operator** delivers everything to Keizzer via Slack, executes approved actions, and keeps all logs current

## Keizzer's ICP (Ideal Customer Profile)
Defined in `config/icp.json`. Regions in order of preference: US → UK → AU → CA → EU.

**Tier 1 (Primary):** DTC / Ecommerce, Marketing Agencies, Finance / Accounting / CPA Firms, Licensing & Consumer Products, Professional Services, Healthcare Admin

**Tier 2 (Secondary):** Construction & Home Services, SaaS, Cannabis, Legal Firms, Real Estate, Insurance Agencies

**Tier 3 (Opportunistic):** AI Agencies / AI Consulting, Manufacturing, Logistics & Supply Chain, Education / Training Companies, Travel & Hospitality

The COO / Heads of Operations persona is always in scope across all industries — they are the direct buyer.

## Buying Signal Keywords
Monitor any lead's posts for these pain point themes:
- Hiring struggles ("can't find good people", "interviews taking forever", "bad hire")
- Team scaling ("growing the team", "adding headcount", "first X hire")
- Remote ops ("remote team", "distributed team", "async culture", "time zone")
- Overhead costs ("burn rate", "full-time too expensive", "contractor vs employee")
- AI + talent ("AI replacing", "AI tools for team", "doing more with less")

## Keizzer's Voice (for all copy)
Full guide in `config/keizzer-voice.md`. Key rules:
- Direct and warm. Founder-to-founder register.
- No em dashes. No corporate language.
- No pitching. Comments add a real perspective or ask a real question.
- Short. Punchy. Sounds like a person wrote it in 90 seconds.

## File Locations

| File | Purpose |
|------|---------|
| `data/leads.json` | Local cache of all known leads (used for dedup) |
| `data/briefings/YYYY-MM-DD.json` | Scout's daily briefing for Strategist |
| `data/action-queue.json` | Strategist's prioritized queue for Operator |
| `data/engagement-log.json` | All actions taken (approved, skipped, executed) |
| `config/icp.json` | Primary ICP (13 segments across all Tier 1/2/3 industries) |
| `config/client-match-icp.json` | Client-match ICP (9 segments derived from More's existing ~200 clients) |
| `config/my-profile.json` | Keizzer's LinkedIn and X profile URLs (used by analytics script) |
| `config/keizzer-voice.md` | Voice and copy guidelines |
| `config/sheets-config.json` | Google Sheets spreadsheet IDs and ranges |
| `config/slack-config.json` | Slack channel IDs and bot config |
| `schemas/leads-sheet.md` | Google Sheets column definitions |

## Scripts (Bash helpers agents invoke)
All scripts are in `scripts/`. Make them executable before running: `chmod +x scripts/*.sh`

| Script | What it does |
|--------|-------------|
| `scripts/discover_batch.py` | **Primary discovery** — fires two parallel Apify batch runs (LinkedIn + X simultaneously) for all ICP segments; handles dedup, Sheets logging, leads.json writes. Use `--icp config/icp.json` or `--icp config/client-match-icp.json`. Runs in ~60–90s total. |
| `scripts/enrich_x_batch.py` | Secondary X enrichment — finds X handles for existing leads that were discovered via LinkedIn and have no X data. Optional; run only when needed. |
| `scripts/update_analytics_sheet.py` | Fetches Keizzer's own LinkedIn + X posts and updates the Analytics tab in Google Sheets |
| `scripts/linkedin.sh` | Apify-based LinkedIn profile scraping (individual profile lookups and post fetching) |
| `scripts/twitter.sh` | X Apify scraper — fetch timelines, execute write actions (follow, like, reply, repost) |
| `scripts/sheets.sh` | Google Sheets API v4 — read leads, append rows, update cells |
| `scripts/slack.sh` | Slack Web API — send messages, read channel replies, send DMs |

## Lead Discovery Architecture
Scout runs **two independent, parallel lead discovery pipelines** — not cross-referenced:

1. **LinkedIn discovery** (`source: "linkedin_discovery"`) — Google `site:linkedin.com/in` queries, returns LinkedIn profile URLs. No X data.
2. **X discovery** (`source: "x_discovery"`) — Google `site:x.com` bio-matching queries, returns X handles and profile URLs. No LinkedIn URL.

Both pipelines are batched into a single `discover_batch.py` call that fires two Apify runs simultaneously via Python threading (~60–90s total). Dedup is handled against existing LinkedIn URLs and X handles in `data/leads.json`.

X **post monitoring** and **write operations** (follow, like, reply, repost) use a separate Apify tweet scraper and the Twitter API free tier respectively. No paid Twitter API required for any step.

## Environment Variables Required
All secrets are loaded from environment. See `setup/.env.example` for full list.
Key vars: `APIFY_API_KEY` (covers both LinkedIn and X scraping), `TWITTER_API_KEY`, `TWITTER_API_SECRET`, `TWITTER_ACCESS_TOKEN`, `TWITTER_ACCESS_SECRET` (write-only, free tier), `GOOGLE_SERVICE_ACCOUNT_FILE`, `SLACK_BOT_TOKEN`.

## Agent Handoff Protocol
Agents hand off via two mechanisms:
1. **File write**: writing the output file before messaging
2. **SendMessage**: messaging the next agent by name after the file is ready

Scout → Strategist: Scout writes `data/briefings/YYYY-MM-DD.json`, then sends message to "strategist"  
Strategist → Operator: Strategist writes `data/action-queue.json`, then sends message to "operator"

## Google Sheets Structure
Two sheets in the same spreadsheet:

**Sheet "Leads"** — one row per lead  
Columns: Name | Company | Title | Industry | LinkedIn URL | X URL | Company Size | Funding Stage | Region | Source | Date Found | Status | Last Touch | Notes | X Handle

Status values: `new`, `engaged`, `following`, `warm`, `skipped`, `converted`  
Last Touch: date of the most recent engagement action (comment, follow, like) Operator logged against this lead.

**Sheet "Engagement Log"** — one row per action  
Columns: Date | Lead Name | Platform | Action Type | Post URL | Copy Used | Status | Executed | Lead Response

Full column definitions in `schemas/leads-sheet.md`.

## Slack Message Formats
Defined in `operator.md`. Each opportunity is posted as a single Slack message with action buttons phrased as reply keywords: `approve`, `edit [revised copy]`, `skip`.

## Weekly and Monthly Reports
Operator checks the date each run:
- **Friday**: generate and post weekly report to Slack
- **1st of month**: generate and post monthly pipeline report to Slack

## Important Constraints
- Never pitch More directly in any drafted copy. Zero selling in comments.
- Do not follow/connect with the same person twice. Check `data/leads.json` before any follow action.
- Log every action — approved, skipped, or executed — in `data/engagement-log.json` and the Sheets Engagement Log tab.
- All three agents should read this file before starting their tasks.
