#!/usr/bin/env python3
"""
Dedup and merge new leads from all segment JSONL files.
Maps each JSONL file to its segment_id and tier.
Outputs to stdout as JSON array of new leads.
"""

import json
import sys
import os

# Segment metadata map: file_prefix -> (segment_id, tier)
SEGMENT_MAP = {
    "seg1a": ("dtc_supplements_wellness", 1),
    "seg1b": ("dtc_supplements_wellness", 1),
    "seg1c": ("dtc_supplements_wellness", 1),
    "seg2a": ("dtc_apparel_accessories", 1),
    "seg2b": ("dtc_apparel_accessories", 1),
    "seg2c": ("dtc_apparel_accessories", 1),
    "seg3a": ("dtc_food_beverage", 1),
    "seg3b": ("dtc_food_beverage", 1),
    "seg3c": ("dtc_food_beverage", 1),
    "seg4a": ("dtc_home_decor", 1),
    "seg4b": ("dtc_home_decor", 1),
    "seg4c": ("dtc_home_decor", 1),
    "seg5a": ("ecomm_growth_agencies", 1),
    "seg5b": ("ecomm_growth_agencies", 1),
    "seg5c": ("ecomm_growth_agencies", 1),
    "seg6a": ("boutique_law_firms", 1),
    "seg6b": ("boutique_law_firms", 1),
    "seg6c": ("boutique_law_firms", 1),
    "seg7a": ("cpa_accounting_firms", 1),
    "seg7b": ("cpa_accounting_firms", 1),
    "seg7c": ("cpa_accounting_firms", 1),
    "seg8a": ("dtc_sports_outdoor", 2),
    "seg8b": ("dtc_sports_outdoor", 2),
    "seg8c": ("dtc_sports_outdoor", 2),
    "seg9a": ("dtc_beauty_personal_care", 1),
    "seg9b": ("dtc_beauty_personal_care", 1),
    "seg9c": ("dtc_beauty_personal_care", 1),
}

leads_path = sys.argv[1]
tmp_dir = sys.argv[2]

# Load existing leads for dedup
with open(leads_path) as f:
    existing_leads = json.load(f)

existing_urls = {l["linkedin_url"].rstrip("/").lower() for l in existing_leads if l.get("linkedin_url")}

new_leads = []
seen_new = set()
errors = []

for file_prefix, (segment_id, tier) in SEGMENT_MAP.items():
    fpath = os.path.join(tmp_dir, f"{file_prefix}.jsonl")
    if not os.path.exists(fpath):
        errors.append({"step": "scout", "query": file_prefix, "error": "file not found"})
        continue
    with open(fpath) as f:
        lines = f.readlines()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            lead = json.loads(line)
        except json.JSONDecodeError:
            continue
        url = lead.get("linkedin_url", "").rstrip("/").lower()
        if not url:
            continue
        if url in existing_urls or url in seen_new:
            continue
        seen_new.add(url)
        new_lead = {
            "name": lead.get("name", "Unknown"),
            "company": lead.get("company", "Unknown"),
            "title": lead.get("title", "Unknown"),
            "industry": lead.get("industry", "Unknown"),
            "linkedin_url": lead.get("linkedin_url", ""),
            "x_handle": "",
            "x_url": "",
            "company_size": lead.get("company_size", "Unknown"),
            "funding_stage": "Unknown",
            "region": "US",
            "source": "linkedin",
            "segment": segment_id,
            "date_found": "2026-06-23",
            "notes": lead.get("google_snippet", ""),
            "status": "new",
            "last_touch": "2026-06-23",
            "tier": tier,
        }
        new_leads.append(new_lead)

result = {
    "new_leads": new_leads,
    "total_new": len(new_leads),
    "errors": errors,
}
print(json.dumps(result, indent=2))
