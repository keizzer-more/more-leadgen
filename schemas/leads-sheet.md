# Google Sheets Schema

## Sheet 1: "Leads"

Create this sheet in your Google Spreadsheet before running the system. First row is a header row.

| Column | Header | Type | Notes |
|--------|--------|------|-------|
| A | Name | Text | Full name of the lead |
| B | Company | Text | Company name |
| C | Title | Text | Current title/role |
| D | LinkedIn URL | URL | Full LinkedIn profile URL |
| E | X Handle | Text | @handle format, e.g. @keizzer |
| F | Company Size | Text | e.g. "10-50", "50-200", "Unknown" |
| G | Funding Stage | Text | Seed, Series A, Series B, Bootstrapped, Unknown |
| H | Source | Text | "linkedin" or "x" |
| I | Date Found | Date | YYYY-MM-DD |
| J | Status | Text | new / warm / hot / converted / inactive |
| K | Last Touch | Date | YYYY-MM-DD — last time any action was taken |
| L | Notes | Text | Free-form notes on the lead |

**Status definitions:**
- `new` — discovered, not yet engaged
- `warm` — 3+ touches but no reply
- `hot` — replied to a comment or engaged back
- `converted` — became a More client or booked a call
- `inactive` — went cold after 10+ touches with no response

---

## Sheet 2: "Engagement Log"

Create as a second tab in the same spreadsheet. First row is a header row.

| Column | Header | Type | Notes |
|--------|--------|------|-------|
| A | Date | Date | YYYY-MM-DD |
| B | Lead Name | Text | Matches Name column in Leads sheet |
| C | Platform | Text | "linkedin" or "x" |
| D | Action Type | Text | comment / follow / like / repost |
| E | Post URL | URL | URL of the post actioned on (if applicable) |
| F | Copy Used | Text | Final copy used (may differ from draft if edited) |
| G | Status | Text | sent_to_slack / approved / edited / skipped / executed / failed |
| H | Executed | Text | "yes" or "no" |
| I | Lead Response | Text | Free-form note if the lead replied or engaged back |

---

## Setting Up the Spreadsheet

1. Create a new Google Sheet at https://sheets.google.com
2. Rename "Sheet1" to "Leads"
3. Add a second tab named "Engagement Log"
4. Add the header rows to both tabs
5. Copy the spreadsheet ID from the URL (between `/d/` and `/edit`)
6. Paste it into `config/sheets-config.json` under `spreadsheet_id`

### Leads Header Row (paste into row 1 of Leads tab)
```
Name	Company	Title	LinkedIn URL	X Handle	Company Size	Funding Stage	Source	Date Found	Status	Last Touch	Notes
```

### Engagement Log Header Row (paste into row 1 of Engagement Log tab)
```
Date	Lead Name	Platform	Action Type	Post URL	Copy Used	Status	Executed	Lead Response
```

---

## Optional: Conditional Formatting Suggestions

For the Leads sheet:
- Color `Status = hot` rows green
- Color `Status = warm` rows yellow
- Color `Status = new` rows white (default)

For the Engagement Log:
- Color `Status = executed` rows with light blue
- Color `Status = skipped` rows with light gray
