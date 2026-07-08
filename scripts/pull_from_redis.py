#!/usr/bin/env python3
"""Pull current data from Redis into local files before a discovery run."""
import json, os, gzip, base64, urllib.request
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'

def redis_get(name):
    url = os.environ['KV_REST_API_URL']
    token = os.environ['KV_REST_API_TOKEN']
    req = urllib.request.Request(
        url,
        data=json.dumps(['GET', 'mlg:' + name]).encode(),
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        result = json.loads(r.read()).get('result')
    if result is None:
        return None
    return json.loads(gzip.decompress(base64.b64decode(result)))

for name, filename in [('leads', 'leads.json'), ('engagements', 'engagement-log.json')]:
    data = redis_get(name)
    if data is not None:
        with open(DATA_DIR / filename, 'w') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        count = len(data) if isinstance(data, list) else '(dict)'
        print(f"Pulled {count} {name} from Redis → {filename}")
    else:
        print(f"No cloud data for {name}, using committed file")
