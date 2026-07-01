#!/usr/bin/env python3
"""
Select top N leads from new_leads_result.json — balanced across segments,
prioritizing leads where company is known (not 'Unknown') for better X enrichment.
"""
import json
import sys

with open(sys.argv[1]) as f:
    r = json.load(f)

all_leads = r["new_leads"]
target_per_segment = int(sys.argv[2]) if len(sys.argv) > 2 else 10

from collections import defaultdict
by_segment = defaultdict(list)
for l in all_leads:
    by_segment[l["segment"]].append(l)

selected = []
for seg, leads in by_segment.items():
    # Sort: known company first, then alphabetical by name
    leads_sorted = sorted(leads, key=lambda x: (x["company"] == "Unknown", x["name"]))
    selected.extend(leads_sorted[:target_per_segment])

print(json.dumps(selected, indent=2))
