#!/usr/bin/env python3
"""Push local data files to Redis after a discovery run."""
import json, os, gzip, base64, urllib.request
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'

def redis_set(name, data):
    url = os.environ['KV_REST_API_URL']
    token = os.environ['KV_REST_API_TOKEN']
    raw = base64.b64encode(gzip.compress(json.dumps(data, ensure_ascii=False).encode())).decode()
    req = urllib.request.Request(
        url,
        data=json.dumps(['SET', 'mlg:' + name, raw]).encode(),
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())

for name, filename in [('leads', 'leads.json'), ('engagements', 'engagement-log.json')]:
    try:
        with open(DATA_DIR / filename) as f:
            data = json.load(f)
        redis_set(name, data)
        count = len(data) if isinstance(data, list) else '(dict)'
        print(f"Pushed {count} {name} to Redis ✓")
    except FileNotFoundError:
        print(f"No {filename}, skipping")
