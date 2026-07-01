# Daily Spawn Prompt

Copy and paste this into Claude Code from inside the `more-leadgen/` directory.

---

```
Run the More lead gen daily cycle using the agent team.

Spawn five teammates named "scout", "strategist", "operator", "analytics", and "crm" using claude-sonnet-4-6.

Each agent has a full definition in .claude/agents/ and should read CLAUDE.md before starting.

Scout runs first:
- Discover new leads from BOTH LinkedIn and X in parallel via scripts/discover_batch.py --icp config/icp.json (fires two simultaneous Apify batch runs, completes in ~60-90s)
- LinkedIn leads (source: linkedin_discovery) and X leads (source: x_discovery) are separate pools — do not cross-reference them
- discover_batch.py handles all dedup, Sheets logging, and data/leads.json writes automatically
- Monitor existing leads' X posts for buying signals (scripts/twitter.sh get_recent_tweets_apify)
- Identify the top 3 trending pain point topics across collected posts
- Write today's briefing to data/briefings/[today's date].json
- Message strategist when done with the lead count, flagged post count, and top trending topic

Strategist waits for scout's message, then:
- Read the briefing from data/briefings/[today's date].json
- Draft one comment per flagged post in Keizzer's voice (config/keizzer-voice.md) — no pitching, no em dashes, direct and warm
- Draft 3 LinkedIn post ideas and 3 X posts based on trending topics
- Build a prioritized action queue in data/action-queue.json
- Include a one-sentence market note on what the ICP is talking about today
- Message operator when done

Operator waits for strategist's message, then:
- Check data/pending-slack-messages.json for any replies from previous days and process them first
- Read data/action-queue.json
- Send individual Slack alerts for each action opportunity with drafted copy
- Log everything to data/engagement-log.json and Google Sheets
- Send weekly Slack report if today is Friday
- Send monthly pipeline report if today is the 1st of the month
- Message analytics when done

Analytics runs after operator messages it:
- Fetch Keizzer's own LinkedIn and X posts for the past 5 business days
- Update the Analytics tab in Google Sheets with the full dashboard
- Post a brief summary to Slack
- Message crm when done

CRM runs last (after analytics messages it):
- Read CLAUDE.md then .claude/agents/crm.md
- Deduplicate data/leads.json (same LinkedIn URL = duplicate)
- Normalize all name/title/company fields (strip invisible Unicode, standardize industry names, fill missing tiers)
- Sync last_touch dates from engagement-log.json into leads.json
- Flag priority leads with no activity in 7+ days
- Write data/crm-health-report.json
- Post CRM health summary to Slack
```

---

## Variations

**If you only want Scout to run (discovery only, no copy):**
```
Run Scout only for today's lead discovery. Use the scout agent definition in .claude/agents/scout.md. Do not spawn Strategist or Operator.
```

**If you want to reprocess yesterday's Slack replies and execute approved actions:**
```
Run Operator only. Check data/pending-slack-messages.json for pending replies, process all approved/edited actions, update the engagement log, and log to Sheets. Use the operator agent definition in .claude/agents/operator.md.
```

**If you want to regenerate copy for a specific lead:**
```
Run Strategist for a one-off task: draft a comment for [LEAD NAME]'s post at [URL]. Use Keizzer's voice from config/keizzer-voice.md. Output the draft to the console, don't write to queue.
```

**If you only want to refresh the Analytics dashboard:**
```
Run Analytics only. Update the social media analytics dashboard in Google Sheets with the latest 5 business days of data. Use the analytics agent definition in .claude/agents/analytics.md.
```
