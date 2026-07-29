from flask import Flask, jsonify, request, render_template
import json, re, os, subprocess, threading, uuid
from urllib.parse import unquote
from pathlib import Path
from collections import Counter
from datetime import datetime, date

TEMPLATE_DIR = Path(__file__).parent / 'templates'
app = Flask(__name__, template_folder=str(TEMPLATE_DIR))

PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / 'data'
VERCEL = os.environ.get('VERCEL', '') != ''


# ── Storage layer ────────────────────────────────────────────────────────
# Local default: JSON files in data/. When Upstash Redis is configured
# (Vercel dashboard → Storage → Upstash Redis, free tier), the cloud copy
# becomes the shared source of truth so the DEPLOYED site can save too.
# JSON is gzipped+base64'd per key, so even 5x the current pipeline fits
# comfortably in the free tier.

def _dotenv(name):
    val = os.environ.get(name, '')
    if val:
        return val
    try:
        with open(PROJECT_ROOT / '.env') as f:
            for line in f:
                line = line.strip()
                if line.startswith(name + '='):
                    return line.split('=', 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ''


REDIS_URL   = _dotenv('KV_REST_API_URL') or _dotenv('UPSTASH_REDIS_REST_URL')
REDIS_TOKEN = _dotenv('KV_REST_API_TOKEN') or _dotenv('UPSTASH_REDIS_REST_TOKEN')
CLOUD = bool(REDIS_URL and REDIS_TOKEN)

STORE_FILES = {
    'leads':         ('leads.json', 'list'),
    'engagements':   ('engagement-log.json', 'list'),
    'goals':         ('goals.json', 'dict'),
    'manual_posts':  ('manual-posts.json', 'list'),
    'liked_posts':   ('liked-posts.json', 'list'),
    'intel_answers': ('intel-answers.json', 'dict'),
    'insight_log':   ('insight-log.json', 'list'),
    'trash_leads':   ('trash-leads.json', 'list'),
    'trash_posts':   ('trash-posts.json', 'list'),
}


def _redis(command):
    import urllib.request
    req = urllib.request.Request(
        REDIS_URL,
        data=json.dumps(command).encode(),
        headers={'Authorization': 'Bearer ' + REDIS_TOKEN, 'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read()).get('result')


def _cloud_get(name):
    import gzip, base64
    raw = _redis(['GET', 'mlg:' + name])
    if raw is None:
        return None
    return json.loads(gzip.decompress(base64.b64decode(raw)))


def _cloud_set(name, data):
    import gzip, base64
    raw = base64.b64encode(gzip.compress(json.dumps(data, ensure_ascii=False).encode())).decode()
    _redis(['SET', 'mlg:' + name, raw])


def _file_load(name):
    fname, kind = STORE_FILES[name]
    try:
        with open(DATA_DIR / fname) as f:
            return json.load(f)
    except Exception:
        return [] if kind == 'list' else {}


def _file_save(name, data):
    fname, _ = STORE_FILES[name]
    with open(DATA_DIR / fname, 'w') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_store(name):
    if CLOUD:
        try:
            data = _cloud_get(name)
            if data is not None:
                return data
        except Exception:
            return _file_load(name)  # cloud unreachable → serve file snapshot
        data = _file_load(name)
        try:
            _cloud_set(name, data)   # first read: seed cloud from files
        except Exception:
            pass
        return data
    return _file_load(name)


def save_store(name, data):
    cloud_err = None
    if CLOUD:
        try:
            _cloud_set(name, data)
        except Exception as e:
            cloud_err = e
    if not VERCEL:
        _file_save(name, data)   # local file save always succeeds; sync reconciles cloud later
    elif cloud_err:
        raise cloud_err          # on Vercel there is no file fallback — surface the failure


def load_leads():           return load_store('leads')
def save_leads(x):          save_store('leads', x)
def load_engagements():     return load_store('engagements')
def save_engagements(x):    save_store('engagements', x)
def load_goals():           return load_store('goals')
def save_goals(x):          save_store('goals', x)
def load_trash_leads():     return load_store('trash_leads')
def save_trash_leads(x):    save_store('trash_leads', x)
def load_trash_posts():     return load_store('trash_posts')
def save_trash_posts(x):    save_store('trash_posts', x)


def clean_name(s):
    return re.sub(r'[‏​ ‎]', '', s or '').strip()


def norm_name(s):
    """URL-decode then clean -- handles both decoded and raw URL params."""
    return clean_name(unquote(s or ''))


STATUS_ORDER = {
    'booked': 0, 'hot': 0, 'priority': 0,
    'warm': 1, 'engaging': 2, 'engaged': 2,
    'following': 3, 'cold': 4, 'new': 4,
    'converted': 5, 'lost': 6, 'skipped': 6,
}


def days_since(lead, today=None):
    today = today or date.today()
    ref = lead.get('last_touch') or lead.get('date_found') or ''
    try:
        return (today - date.fromisoformat(ref[:10])).days
    except Exception:
        return None


def load_manual_posts():  return load_store('manual_posts')
def save_manual_posts(x): save_store('manual_posts', x)


def load_topics():
    try:
        with open(DATA_DIR / 'topic-suggestions.json') as f:
            return json.load(f)
    except Exception:
        return {}


@app.after_request
def add_cors(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PATCH, DELETE, OPTIONS'
    return response


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/config')
def get_config():
    groq_key = _dotenv('GROQ_API_KEY')
    return jsonify({
        'vercel':         VERCEL,
        'cloud':          CLOUD,
        'writes_enabled': (not VERCEL) or CLOUD,
        'groq_key_set':   bool(groq_key),
        'groq_key_prefix': groq_key[:10] + '...' if groq_key else '',
        'groq_key_len':   len(groq_key),
    })


@app.route('/api/sync/agent-data', methods=['POST'])
def sync_agent_data():
    """Merge agent-written local JSON files into the cloud store (local only).
    Cloud wins for fields edited in the UI; file-only leads get added; logs union."""
    if VERCEL:
        return jsonify({'error': 'Local only'}), 403
    if not CLOUD:
        return jsonify({'synced': False, 'reason': 'cloud storage not configured'})

    def lead_key(l):
        li = (l.get('linkedin_url') or '').strip().lower()
        if li:
            return 'li:' + li
        x = (l.get('x_handle') or l.get('x_url') or '').strip().lower()
        if x:
            return 'x:' + x
        return 'name:' + clean_name(l.get('name', '')).lower()

    try:
        cloud_leads = _cloud_get('leads')
        cloud_engs  = _cloud_get('engagements')
        cloud_posts = _cloud_get('manual_posts')
    except Exception:
        return jsonify({'synced': False, 'reason': 'cloud unreachable'}), 502

    file_leads = _file_load('leads')
    file_engs  = _file_load('engagements')
    file_posts = _file_load('manual_posts')

    # Leads: files contribute new discoveries, cloud wins on shared leads (UI edits)
    merged = {}
    for l in file_leads:
        merged[lead_key(l)] = dict(l)
    file_keys = set(merged.keys())
    for l in (cloud_leads or []):
        k = lead_key(l)
        if k in merged:
            merged[k].update({kk: vv for kk, vv in l.items() if kk != 'days_since_touch'})
        else:
            merged[k] = {kk: vv for kk, vv in l.items() if kk != 'days_since_touch'}
    merged_leads = list(merged.values())
    new_from_files = len(file_keys - {lead_key(l) for l in (cloud_leads or [])})

    # Engagements + manual posts: union, cloud order first
    def union(cloud_list, file_list, keyfn):
        seen, out = set(), []
        for item in (cloud_list or []) + (file_list or []):
            k = keyfn(item)
            if k in seen:
                continue
            seen.add(k)
            out.append(item)
        return out

    merged_engs = union(cloud_engs, file_engs,
        lambda e: (e.get('date'), clean_name(e.get('lead_name', '')), e.get('action_type'), e.get('platform'), e.get('copy_used')))
    merged_posts = union(cloud_posts, file_posts,
        lambda p: (p.get('date'), p.get('_platform'), p.get('content_preview')))

    try:
        _cloud_set('leads', merged_leads)
        _cloud_set('engagements', merged_engs)
        _cloud_set('manual_posts', merged_posts)
    except Exception:
        return jsonify({'synced': False, 'reason': 'cloud write failed'}), 502
    _file_save('leads', merged_leads)
    _file_save('engagements', merged_engs)
    _file_save('manual_posts', merged_posts)

    return jsonify({
        'synced': True,
        'leads_total': len(merged_leads),
        'new_leads_from_files': new_from_files,
        'engagements_total': len(merged_engs),
    })


@app.route('/api/leads/batches')
def get_lead_batches():
    leads = load_leads()
    date_counts = Counter(l.get('date_found', '') for l in leads if l.get('date_found'))
    result = sorted(
        [{'date': d, 'count': c} for d, c in date_counts.items()],
        key=lambda x: x['date'],
        reverse=True,
    )
    return jsonify(result)


@app.route('/api/leads', methods=['GET'])
def get_leads():
    leads = load_leads()
    status   = request.args.get('status', '')
    industry = request.args.get('industry', '')
    tier     = request.args.get('tier', '')
    q        = request.args.get('q', '').lower()
    batch    = request.args.get('batch', '')
    page     = int(request.args.get('page', 1))
    per_page = int(request.args.get('per_page', 50))
    sort_by  = request.args.get('sort', 'status')

    filtered = leads
    if status and status != 'all':
        if ',' in status:
            allowed = status.split(',')
            filtered = [l for l in filtered if l.get('status') in allowed]
        else:
            filtered = [l for l in filtered if l.get('status') == status]
    if industry and industry != 'all':
        filtered = [l for l in filtered if l.get('industry') == industry]
    if tier and tier != 'all':
        filtered = [l for l in filtered if str(l.get('tier', '')) == tier]
    if batch:
        filtered = [l for l in filtered if l.get('date_found', '') == batch]
    if q:
        filtered = [
            l for l in filtered
            if q in (clean_name(l.get('name', '')) + ' ' + (l.get('company', '') or '')).lower()
        ]

    if sort_by == 'status':
        filtered.sort(key=lambda l: STATUS_ORDER.get(l.get('status', 'new'), 9))
    elif sort_by == 'name':
        filtered.sort(key=lambda l: clean_name(l.get('name', '')))
    elif sort_by == 'date':
        filtered.sort(key=lambda l: l.get('date_found', ''), reverse=True)
    elif sort_by == 'tier':
        filtered.sort(key=lambda l: l.get('tier') or 99)
    elif sort_by == 'stale':
        filtered.sort(key=lambda l: -(days_since(l) if days_since(l) is not None else -1))

    total = len(filtered)
    start = (page - 1) * per_page
    page_leads = filtered[start:start + per_page]

    today = date.today()
    for l in page_leads:
        l['name'] = clean_name(l.get('name', ''))
        l['days_since_touch'] = days_since(l, today)

    return jsonify({
        'leads': page_leads,
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': max(1, (total + per_page - 1) // per_page),
    })


@app.route('/api/leads/sync-sheets', methods=['POST'])
def sync_leads_from_sheets():
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
    except ImportError:
        return jsonify({'error': 'google-auth packages not installed'}), 500

    scopes = ['https://www.googleapis.com/auth/spreadsheets.readonly']

    # Prefer JSON blob from env (works on Vercel), fall back to file path (local)
    sa_json = _dotenv('GOOGLE_SERVICE_ACCOUNT_JSON')
    sa_file = _dotenv('GOOGLE_SERVICE_ACCOUNT_FILE')
    if sa_json:
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as tmp:
            tmp.write(sa_json)
            tmp_path = tmp.name
        creds = service_account.Credentials.from_service_account_file(tmp_path, scopes=scopes)
        os.unlink(tmp_path)
    elif sa_file:
        creds = service_account.Credentials.from_service_account_file(sa_file, scopes=scopes)
    else:
        return jsonify({'error': 'No Google credentials — set GOOGLE_SERVICE_ACCOUNT_JSON in Vercel env vars'}), 500

    spreadsheet_id = '1lmKI0lBSugx55oMherybjUlr_v_DpQ1Yaa-9CXYw3lE'
    service = build('sheets', 'v4', credentials=creds)

    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range='Leads!A:O'
    ).execute()
    rows = result.get('values', [])

    if not rows:
        return jsonify({'added': 0, 'updated': 0, 'total': 0})

    headers = [h.strip().lower().replace(' ', '_') for h in rows[0]]
    sheet_leads = []
    for row in rows[1:]:
        padded = row + [''] * (len(headers) - len(row))
        sheet_leads.append(dict(zip(headers, padded)))

    leads = load_leads()
    existing_linkedin = {(l.get('linkedin_url') or '').strip().lower() for l in leads}

    FIELD_MAP = {
        'name': 'name',
        'company': 'company',
        'title': 'title',
        'industry': 'industry',
        'linkedin_url': 'linkedin_url',
        'x_url': 'x_url',
        'company_size': 'company_size',
        'funding_stage': 'funding_stage',
        'region': 'region',
        'source': 'source',
        'date_found': 'date_found',
        'status': 'status',
        'last_touch': 'last_touch',
        'notes': 'notes',
        'x_handle': 'x_handle',
    }

    added = 0
    updated = 0
    for sl in sheet_leads:
        li_url = (sl.get('linkedin_url') or '').strip().lower()
        if not li_url:
            continue
        if li_url not in existing_linkedin:
            new_lead = {FIELD_MAP.get(k, k): v for k, v in sl.items() if k in FIELD_MAP}
            if not new_lead.get('status'):
                new_lead['status'] = 'new'
            leads.append(new_lead)
            existing_linkedin.add(li_url)
            added += 1
        else:
            idx = next((i for i, l in enumerate(leads) if (l.get('linkedin_url') or '').strip().lower() == li_url), None)
            if idx is not None:
                for k, v in sl.items():
                    mapped = FIELD_MAP.get(k)
                    if mapped and v and not leads[idx].get(mapped):
                        leads[idx][mapped] = v
                updated += 1

    save_leads(leads)
    return jsonify({'added': added, 'updated': updated, 'total': len(leads)})


@app.route('/api/leads/<path:raw_name>', methods=['GET'])
def get_lead(raw_name):
    leads = load_leads()
    name  = norm_name(raw_name)
    lead  = next((l for l in leads if norm_name(l.get('name', '')) == name), None)
    if not lead:
        return jsonify({'error': 'Not found'}), 404
    lead = dict(lead)
    lead['name'] = clean_name(lead.get('name', ''))
    engs = load_engagements()
    lead['engagements'] = [e for e in engs if norm_name(e.get('lead_name', '')) == name]
    return jsonify(lead)


@app.route('/api/leads/<path:raw_name>', methods=['PATCH'])
def update_lead(raw_name):
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    leads = load_leads()
    name  = norm_name(raw_name)
    idx   = next((i for i, l in enumerate(leads) if norm_name(l.get('name', '')) == name), None)
    if idx is None:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    prev_status = leads[idx].get('status', 'new')
    for field in ('status', 'notes', 'last_touch', 'linkedin_url', 'x_url', 'email'):
        if field in data:
            leads[idx][field] = data[field]
    save_leads(leads)

    # Scoreboard integrity: booking via status change logs a call_booked engagement
    # so week_scoreboard.calls_booked stays honest whichever path books the call.
    if data.get('status') == 'booked' and prev_status != 'booked':
        leads[idx]['last_touch'] = datetime.now().strftime('%Y-%m-%d')
        save_leads(leads)
        engs = load_engagements()
        engs.append({
            'id':            _new_engagement_id(),
            'date':          datetime.now().strftime('%Y-%m-%d'),
            'lead_name':     clean_name(leads[idx].get('name', '')),
            'platform':      'linkedin',
            'action_type':   'call_booked',
            'post_url':      '',
            'copy_used':     '',
            'status':        'completed',
            'executed':      True,
            'lead_response': '',
        })
        save_engagements(engs)

    result = dict(leads[idx])
    result['name'] = clean_name(result.get('name', ''))
    return jsonify(result)


@app.route('/api/leads/<path:raw_name>', methods=['DELETE'])
def delete_lead(raw_name):
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    leads = load_leads()
    name  = norm_name(raw_name)
    trash = load_trash_leads()
    deleted = [l for l in leads if norm_name(l.get('name', '')) == name]
    if not deleted:
        return jsonify({'error': 'Not found'}), 404
    # Soft-delete: move to trash with timestamp
    for d in deleted:
        d['_deleted_at'] = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    trash.extend(deleted)
    save_trash_leads(trash)
    leads = [l for l in leads if norm_name(l.get('name', '')) != name]
    save_leads(leads)
    engs = load_engagements()
    engs = [e for e in engs if norm_name(e.get('lead_name', '')) != name]
    save_engagements(engs)
    return jsonify({'deleted': True, 'removed': len(deleted), 'total': len(leads)})


@app.route('/api/leads/<path:raw_name>/enrich', methods=['POST'])
def enrich_lead_bio(raw_name):
    """Re-scrape and expand a truncated lead bio using LLM synthesis."""
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    leads = load_leads()
    name  = norm_name(raw_name)
    idx   = next((i for i, l in enumerate(leads) if norm_name(l.get('name', '')) == name), None)
    if idx is None:
        return jsonify({'error': 'Not found'}), 404

    lead = leads[idx]
    person_name = clean_name(lead.get('name', ''))
    company     = lead.get('company', '')
    title       = lead.get('title', '')
    linkedin_url = lead.get('linkedin_url', '')

    snippets = []
    try:
        query = f'"{person_name}" {company} site:linkedin.com/in' if linkedin_url else f'"{person_name}" {company} {title}'
        results = _apify_google_search(query, timeout=60)
        for r in results[:5]:
            desc = (r.get('description') or '').strip()
            if desc and person_name.split()[0].lower() in desc.lower():
                snippets.append(desc)
    except Exception:
        pass  # enrichment best-effort

    if not snippets:
        return jsonify({'notes': lead.get('notes', ''), 'enriched': False})

    existing = lead.get('notes', '')
    prompt = (
        f"Write a complete 2-4 sentence professional bio for {person_name}, {title} at {company}. "
        f"Use only the information in these search snippets — do not invent facts:\n\n"
        + '\n'.join(f'- {s}' for s in snippets)
        + '\n\nExisting partial bio (may be truncated): ' + existing
        + '\n\nReturn ONLY the bio text, no quotes, no labels.'
    )
    try:
        bio = llm_call(prompt, max_tokens=300)
        bio = bio.strip().strip('"').strip()
        if bio:
            leads[idx]['notes'] = bio
            save_leads(leads)
            return jsonify({'notes': bio, 'enriched': True})
    except Exception:
        pass

    return jsonify({'notes': existing, 'enriched': False})


@app.route('/api/leads/<path:raw_name>', methods=['OPTIONS'])
def lead_options(raw_name):
    return '', 204


@app.route('/api/trash', methods=['GET'])
def get_trash():
    return jsonify({
        'leads': load_trash_leads(),
        'posts': load_trash_posts(),
    })


@app.route('/api/trash/leads/<path:raw_name>/restore', methods=['POST'])
def restore_trash_lead(raw_name):
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    name  = norm_name(raw_name)
    trash = load_trash_leads()
    to_restore = [l for l in trash if norm_name(l.get('name', '')) == name]
    if not to_restore:
        return jsonify({'error': 'Not found in trash'}), 404
    trash = [l for l in trash if norm_name(l.get('name', '')) != name]
    save_trash_leads(trash)
    leads = load_leads()
    for l in to_restore:
        l.pop('_deleted_at', None)
    leads.extend(to_restore)
    save_leads(leads)
    return jsonify({'restored': len(to_restore)})


@app.route('/api/trash/leads/<path:raw_name>', methods=['DELETE'])
def purge_trash_lead(raw_name):
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    name  = norm_name(raw_name)
    trash = load_trash_leads()
    before = len(trash)
    trash = [l for l in trash if norm_name(l.get('name', '')) != name]
    save_trash_leads(trash)
    return jsonify({'purged': before - len(trash)})


@app.route('/api/trash/posts/<path:post_id>/restore', methods=['POST'])
def restore_trash_post(post_id):
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    trash = load_trash_posts()
    idx = next((i for i, p in enumerate(trash) if p.get('_id') == post_id), None)
    if idx is None:
        return jsonify({'error': 'Not found in trash'}), 404
    post = trash.pop(idx)
    save_trash_posts(trash)
    post.pop('_deleted_at', None)
    posts = load_manual_posts()
    posts.append(post)
    save_manual_posts(posts)
    return jsonify({'restored': True})


@app.route('/api/trash/posts/<path:post_id>', methods=['DELETE'])
def purge_trash_post(post_id):
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    trash = load_trash_posts()
    before = len(trash)
    trash = [p for p in trash if p.get('_id') != post_id]
    save_trash_posts(trash)
    return jsonify({'purged': before - len(trash)})


@app.route('/api/engagements', methods=['GET'])
def get_engagements():
    engs = load_engagements()
    action_type = request.args.get('action_type', '')
    lead_name   = request.args.get('lead_name', '')
    if action_type and action_type != 'all':
        engs = [e for e in engs if e.get('action_type') == action_type]
    if lead_name:
        cleaned = clean_name(lead_name)
        engs = [e for e in engs if clean_name(e.get('lead_name', '')) == cleaned]
    engs = sorted(engs, key=lambda e: e.get('date', ''), reverse=True)
    return jsonify(engs)


READ_ONLY_ERROR = {'error': 'Read-only on Vercel. Run the app locally to save changes.'}


def _new_engagement_id():
    return datetime.now().strftime('%Y%m%d%H%M%S') + '-' + uuid.uuid4().hex[:6]


@app.route('/api/engagements', methods=['POST'])
def add_engagement():
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    engs = load_engagements()
    data = request.json or {}
    entry = {
        'id':            _new_engagement_id(),
        'date':          data.get('date', datetime.now().strftime('%Y-%m-%d')),
        'lead_name':     data.get('lead_name', ''),
        'platform':      data.get('platform', 'linkedin'),
        'action_type':   data.get('action_type', 'note'),
        'post_url':      data.get('post_url', ''),
        'copy_used':     data.get('copy_used', ''),
        'status':        data.get('status', 'completed'),
        'executed':      data.get('executed', True),
        'lead_response': data.get('lead_response', ''),
    }
    engs.append(entry)
    save_engagements(engs)

    # Auto-maintain the lead record: last_touch always, status bump if still 'new'
    updated_status = None
    lead_name = clean_name(entry['lead_name'])
    if lead_name:
        leads = load_leads()
        idx = next((i for i, l in enumerate(leads) if clean_name(l.get('name', '')) == lead_name), None)
        if idx is not None:
            leads[idx]['last_touch'] = entry['date']
            action = entry['action_type']
            cur = leads[idx].get('status', 'new')
            # Funnel auto-bump: logging the action moves the lead forward
            if action == 'call_booked' and cur != 'converted':
                leads[idx]['status'] = 'booked'
                updated_status = 'booked'
            elif action == 'dm' and cur in ('new', 'cold', 'priority', 'engaging', 'engaged', 'following'):
                # Warmth is earned by responses, not by us sending a DM (Gabriel's rule)
                resp_count = sum(1 for e in engs
                                 if clean_name(e.get('lead_name', '')) == lead_name
                                 and (e.get('lead_response') or '').strip())
                if resp_count >= 2:
                    leads[idx]['status'] = 'warm'
                    updated_status = 'warm'
            elif cur in ('new', 'cold'):
                if action in ('comment', 'reply', 'linkedin_connect'):
                    leads[idx]['status'] = 'engaged'
                    updated_status = 'engaged'
                elif action in ('follow', 'like'):
                    leads[idx]['status'] = 'following'
                    updated_status = 'following'
            save_leads(leads)

    result = dict(entry)
    if updated_status:
        result['lead_status_updated'] = updated_status
    return jsonify(result), 201


@app.route('/api/engagements/<path:eng_id>', methods=['PATCH', 'OPTIONS'])
def update_engagement(eng_id):
    """Record a lead's reply on an engagement. 2+ replies auto-bumps the lead to warm."""
    if request.method == 'OPTIONS':
        return '', 204
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    engs = load_engagements()
    # Old engagements may have no id — only match entries that carry one
    idx = next((i for i, e in enumerate(engs) if e.get('id') and e.get('id') == eng_id), None)
    if idx is None:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    if 'lead_response' in data:
        engs[idx]['lead_response'] = data['lead_response']
    save_engagements(engs)
    result = dict(engs[idx])

    # Warmth rule (Gabriel): 2+ replies back = warm enough for a personalized DM
    lead_name = clean_name(engs[idx].get('lead_name', ''))
    if lead_name:
        responses = sum(
            1 for e in engs
            if clean_name(e.get('lead_name', '')) == lead_name and (e.get('lead_response') or '').strip()
        )
        if responses >= 2:
            leads = load_leads()
            lidx = next((i for i, l in enumerate(leads) if clean_name(l.get('name', '')) == lead_name), None)
            if lidx is not None and leads[lidx].get('status', 'new') in ('new', 'cold', 'engaging', 'engaged', 'following', 'priority'):
                leads[lidx]['status'] = 'warm'
                leads[lidx]['last_touch'] = datetime.now().strftime('%Y-%m-%d')
                save_leads(leads)
                result['lead_status_updated'] = 'warm'
    return jsonify(result)


@app.route('/api/focus')
def get_focus():
    """Today's Focus: the leads most worth touching right now.
    Active-pipeline leads (warm > priority > engaged > following) ranked by staleness,
    plus a few untouched Tier 1 'new' leads to keep top of funnel moving."""
    leads = load_leads()
    today = date.today()
    FOCUS_ORDER = {'hot': 0, 'warm': 1, 'priority': 2, 'engaging': 3, 'engaged': 3, 'following': 4}

    # Warmth per lead (Gabriel's rule: 2-3 interactions with a response = DM-ready)
    engs = load_engagements()
    touches, responses = Counter(), Counter()
    for e in engs:
        n = clean_name(e.get('lead_name', ''))
        if not n:
            continue
        touches[n] += 1
        if (e.get('lead_response') or '').strip():
            responses[n] += 1

    active = []
    for l in leads:
        if l.get('status') in FOCUS_ORDER:
            d = days_since(l, today)
            if d is None or d >= 3:  # untouched in 3+ days (or unknown)
                item = dict(l)
                item['name'] = clean_name(item.get('name', ''))
                item['days_since_touch'] = d if d is not None else 999
                item['touches'] = touches.get(item['name'], 0)
                item['responses'] = responses.get(item['name'], 0)
                item['dm_ready'] = responses.get(item['name'], 0) >= 2
                active.append(item)

    active.sort(key=lambda l: (FOCUS_ORDER.get(l['status'], 9), -l['days_since_touch'], -(2 - min(l.get('tier') or 3, 3))))
    queue = active[:8]

    # Fresh Tier 1 leads never touched — keep discovery flowing
    fresh = []
    for l in leads:
        if l.get('status') == 'new' and (l.get('tier') or 3) == 1 and l.get('linkedin_url'):
            item = dict(l)
            item['name'] = clean_name(item.get('name', ''))
            item['days_since_touch'] = days_since(l, today)
            fresh.append(item)
    fresh.sort(key=lambda l: l.get('date_found', ''), reverse=True)

    return jsonify({
        'queue': queue,
        'fresh': fresh[:4],
        'stale_count': len(active),
    })


@app.route('/api/analytics')
def get_analytics():
    leads = load_leads()
    engs  = load_engagements()

    status_counts   = Counter(l.get('status', 'unknown') for l in leads)
    industry_counts = Counter(l.get('industry', 'Unknown') for l in leads if l.get('industry'))
    tier_counts     = Counter(l.get('tier') for l in leads)
    source_counts   = Counter(l.get('source', 'unknown') for l in leads)
    date_counts     = Counter(l.get('date_found', '') for l in leads if l.get('date_found'))

    priority_leads       = [l for l in leads if l.get('status') == 'priority']
    priority_by_industry = Counter(l.get('industry', 'Unknown') for l in priority_leads)

    eng_by_type = Counter(e.get('action_type') for e in engs)
    eng_by_date = Counter(e.get('date') for e in engs if e.get('date'))
    recent      = sorted(engs, key=lambda e: e.get('date', ''), reverse=True)[:15]
    for r in recent:
        r['lead_name'] = clean_name(r.get('lead_name', ''))

    # Real week-over-week numbers
    from datetime import timedelta
    week_ago = (date.today() - timedelta(days=7)).isoformat()
    found_this_week = sum(c for d, c in date_counts.items() if d >= week_ago)
    engs_this_week  = sum(c for d, c in eng_by_date.items() if d and d >= week_ago)

    # This week's scoreboard: the actions that actually move leads toward a call
    week_actions = [e for e in engs if (e.get('date') or '') >= week_ago]
    week_scoreboard = {
        'comments':     sum(1 for e in week_actions if e.get('action_type') in ('comment', 'reply')),
        'connects':     sum(1 for e in week_actions if e.get('action_type') == 'linkedin_connect'),
        'follows':      sum(1 for e in week_actions if e.get('action_type') == 'follow'),
        'dms':          sum(1 for e in week_actions if e.get('action_type') == 'dm'),
        'calls_booked': sum(1 for e in week_actions if e.get('action_type') == 'call_booked'),
        'responses':    sum(1 for e in week_actions if (e.get('lead_response') or '').strip()),
    }

    return jsonify({
        'week_scoreboard': week_scoreboard,
        'by_status': dict(status_counts),
        'totals': {
            'found_this_week':   found_this_week,
            'engs_this_week':    engs_this_week,
            'total':             len(leads),
            'priority':          status_counts.get('priority', 0),
            'new':               status_counts.get('new', 0),
            'engaged':           status_counts.get('engaged', 0),
            'warm':              status_counts.get('warm', 0),
            'converted':         status_counts.get('converted', 0),
            'following':         status_counts.get('following', 0),
            'skipped':           status_counts.get('skipped', 0),
            'total_engagements': len(engs),
        },
        'by_industry':          dict(industry_counts.most_common(10)),
        'by_tier':              {str(k): v for k, v in tier_counts.most_common()},
        'by_source':            dict(source_counts.most_common()),
        'priority_by_industry': dict(priority_by_industry.most_common()),
        'leads_by_date':        dict(sorted(date_counts.items())),
        'engagements_by_type':  dict(eng_by_type),
        'engagements_by_date':  dict(sorted(eng_by_date.items())),
        'recent_activity':      recent,
    })


@app.route('/api/analytics/detailed')
def get_analytics_detailed():
    leads = load_leads()
    engs  = load_engagements()

    status_counts   = Counter(l.get('status', 'unknown') for l in leads)
    industry_counts = Counter(l.get('industry', 'Unknown') for l in leads if l.get('industry'))
    tier_counts     = Counter(str(l.get('tier', '')) for l in leads if l.get('tier') is not None)
    source_counts   = Counter(l.get('source', 'unknown') for l in leads)
    date_counts     = Counter(l.get('date_found', '') for l in leads if l.get('date_found'))
    eng_by_date     = Counter(e.get('date') for e in engs if e.get('date'))
    eng_by_type     = Counter(e.get('action_type') for e in engs)

    # Engagement velocity: last 14 days
    from datetime import timedelta
    today = date.today()
    velocity = []
    for i in range(13, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        velocity.append({'date': d, 'count': eng_by_date.get(d, 0)})

    # KPI trend: last 7 days leads found + engagements
    kpi_trend = []
    for i in range(6, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        kpi_trend.append({
            'date':        d,
            'leads_found': date_counts.get(d, 0),
            'engagements': eng_by_date.get(d, 0),
        })

    # Industry detailed
    priority_leads = [l for l in leads if l.get('status') == 'priority']
    priority_by_ind = Counter(l.get('industry', 'Unknown') for l in priority_leads)

    industry_tier_map = {}
    for l in leads:
        ind = l.get('industry', 'Unknown') or 'Unknown'
        if ind not in industry_tier_map:
            industry_tier_map[ind] = Counter()
        industry_tier_map[ind][str(l.get('tier', ''))] += 1

    industry_detailed = []
    for ind, total in industry_counts.most_common():
        tier_dist = industry_tier_map.get(ind, Counter())
        industry_detailed.append({
            'industry': ind,
            'total':    total,
            'priority': priority_by_ind.get(ind, 0),
            'tier':     dict(tier_dist),
        })

    # Content performance: flatten posts from analytics files + manual posts into one table
    content_performance = []
    seen_urls = set()
    analytics_dir = DATA_DIR / 'analytics'
    if analytics_dir.exists():
        for jf in sorted(analytics_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                with open(jf) as f:
                    raw = json.load(f)
                for platform in ('linkedin', 'x'):
                    for p in raw.get(platform, []):
                        url = p.get('url', '')
                        if url and url in seen_urls:
                            continue
                        if url:
                            seen_urls.add(url)
                        content_performance.append({
                            'date':            p.get('date', ''),
                            'platform':        platform,
                            'content_preview': p.get('content_preview', '') or p.get('content', ''),
                            'reactions':       (p.get('likes', 0) or 0) + (p.get('replies', 0) or 0) + (p.get('retweets', 0) or 0),
                            'url':             url,
                        })
            except Exception:
                pass
    for p in load_manual_posts():
        url = p.get('url', '')
        if url and url in seen_urls:
            continue
        content_performance.append({
            'date':            p.get('date', ''),
            'platform':        p.get('_platform', 'linkedin'),
            'content_preview': p.get('content_preview', ''),
            'reactions':       (p.get('likes', 0) or 0) + (p.get('replies', 0) or 0) + (p.get('retweets', 0) or 0),
            'url':             url,
        })
    content_performance.sort(key=lambda p: p.get('date', ''), reverse=True)
    content_performance = content_performance[:25]

    # Data quality: % of key fields filled across all leads
    QUALITY_FIELDS = ('company', 'title', 'industry', 'linkedin_url', 'region', 'notes', 'tier')
    if leads:
        filled = sum(
            sum(1 for f in QUALITY_FIELDS if l.get(f) and str(l.get(f)).strip() and str(l.get(f)) != 'Unknown')
            for l in leads
        )
        data_quality_score = round(filled / (len(leads) * len(QUALITY_FIELDS)) * 100)
    else:
        data_quality_score = 0

    # Source and tier breakdowns
    source_breakdown = dict(source_counts.most_common())
    tier_breakdown   = dict(tier_counts.most_common())

    return jsonify({
        'totals': {
            'total':             len(leads),
            'priority':          status_counts.get('priority', 0),
            'new':               status_counts.get('new', 0),
            'engaged':           status_counts.get('engaged', 0),
            'warm':              status_counts.get('warm', 0),
            'converted':         status_counts.get('converted', 0),
            'following':         status_counts.get('following', 0),
            'skipped':           status_counts.get('skipped', 0),
            'total_engagements': len(engs),
        },
        'data_quality_score':  data_quality_score,
        'engagement_velocity': velocity,
        'source_breakdown':    source_breakdown,
        'tier_breakdown':      tier_breakdown,
        'industry_detailed':   industry_detailed,
        'content_performance': content_performance,
        'kpi_trend':           kpi_trend,
        'engagements_by_type': dict(eng_by_type),
        'leads_by_date':       dict(sorted(date_counts.items())),
        'engagements_by_date': dict(sorted(eng_by_date.items())),
    })


@app.route('/api/leads/search')
def search_leads():
    q = request.args.get('q', '').lower().strip()
    if not q:
        return jsonify([])
    leads = load_leads()
    results = [
        {'name': l.get('name', ''), 'company': l.get('company', ''), 'title': l.get('title', '')}
        for l in leads
        if q in (l.get('name', '') or '').lower() or q in (l.get('company', '') or '').lower()
    ]
    return jsonify(results[:10])


@app.route('/api/my-activity', methods=['GET'])
def get_my_activity():
    analytics_dir = DATA_DIR / 'analytics'
    all_posts = []
    seen_urls = set()
    summary_totals = {
        'li_posts': 0, 'x_posts': 0,
        'li_likes': 0, 'li_comments': 0, 'li_reposts': 0, 'li_views': 0,
        'x_likes': 0, 'x_views': 0, 'x_replies': 0, 'x_reposts': 0,
    }
    # Agent-scraped posts
    if analytics_dir.exists():
        for f in sorted(analytics_dir.glob('*.json'), reverse=True):
            try:
                with open(f) as fh:
                    data = json.load(fh)
                for post in data.get('linkedin', []):
                    url = post.get('url', '')
                    if url and url in seen_urls:
                        continue
                    if url:
                        seen_urls.add(url)
                    post['_platform'] = 'linkedin'
                    post['_manual'] = False
                    all_posts.append(post)
                for post in data.get('x', []):
                    url = post.get('url', '')
                    if url and url in seen_urls:
                        continue
                    if url:
                        seen_urls.add(url)
                    post['_platform'] = 'x'
                    post['_manual'] = False
                    all_posts.append(post)
            except Exception:
                pass
    # Manual posts
    for post in load_manual_posts():
        all_posts.append(post)
    all_posts.sort(key=lambda p: p.get('date', ''), reverse=True)
    # Compute totals
    for p in all_posts:
        if p.get('_platform') == 'linkedin':
            summary_totals['li_posts'] += 1
            summary_totals['li_likes']    += p.get('likes', 0) or 0
            summary_totals['li_comments'] += p.get('replies', 0) or 0
            summary_totals['li_reposts']  += p.get('retweets', 0) or 0
            summary_totals['li_views']    += p.get('views', 0) or 0
        elif p.get('_platform') == 'x':
            summary_totals['x_posts']   += 1
            summary_totals['x_likes']   += p.get('likes', 0) or 0
            summary_totals['x_views']   += p.get('views', 0) or 0
            summary_totals['x_replies'] += p.get('replies', 0) or 0
            summary_totals['x_reposts'] += p.get('retweets', 0) or 0
    return jsonify({'posts': all_posts, 'totals': summary_totals})


@app.route('/api/my-activity', methods=['POST'])
def add_my_activity():
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    data = request.json or {}
    posts = load_manual_posts()
    entry = {
        '_id':              str(uuid.uuid4()),
        '_platform':        data.get('platform', 'linkedin'),
        '_manual':          True,
        'date':             data.get('date', datetime.now().strftime('%Y-%m-%d')),
        'content_preview':  data.get('content_preview', ''),
        'url':              data.get('url', ''),
        'type':             data.get('type', 'post'),
        'views':            int(data.get('views', 0) or 0),
        'likes':            int(data.get('likes', 0) or 0),
        'replies':          int(data.get('replies', 0) or 0),
        'retweets':         int(data.get('retweets', 0) or 0),
        'associated_lead':  data.get('associated_lead', ''),
        'topic':            data.get('topic', ''),
        'pain_point':       data.get('pain_point', ''),
    }
    posts.append(entry)
    save_manual_posts(posts)
    return jsonify(entry), 201


@app.route('/api/my-activity/<path:post_id>', methods=['PATCH', 'DELETE', 'OPTIONS'])
def manage_activity_post(post_id):
    if request.method == 'OPTIONS':
        return '', 204
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    posts = load_manual_posts()
    idx = next((i for i, p in enumerate(posts) if p.get('_id') == post_id), None)
    if request.method == 'DELETE':
        if idx is None:
            return jsonify({'error': 'Not found'}), 404
        post = posts.pop(idx)
        save_manual_posts(posts)
        # Soft-delete: move to trash
        post['_deleted_at'] = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
        trash = load_trash_posts()
        trash.append(post)
        save_trash_posts(trash)
        return jsonify({'deleted': True})
    # PATCH
    if idx is None:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    for field in ('content_preview', 'url', 'views', 'likes', 'replies', 'retweets',
                  'topic', 'pain_point', 'date', 'type', '_platform', 'associated_lead'):
        if field in data:
            posts[idx][field] = data[field]
    for num_field in ('views', 'likes', 'replies', 'retweets'):
        if num_field in posts[idx]:
            try:
                posts[idx][num_field] = int(posts[idx][num_field] or 0)
            except (ValueError, TypeError):
                posts[idx][num_field] = 0
    save_manual_posts(posts)
    return jsonify(posts[idx])


@app.route('/api/leads', methods=['POST'])
def add_lead():
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    leads = load_leads()
    data = request.json or {}
    entry = {
        'name':         data.get('name', '').strip(),
        'company':      data.get('company', '').strip(),
        'title':        data.get('title', '').strip(),
        'industry':     data.get('industry', ''),
        'tier':         data.get('tier', ''),
        'linkedin_url': data.get('linkedin_url', '').strip(),
        'x_url':        data.get('x_url', '').strip(),
        'email':        data.get('email', '').strip(),
        'region':       data.get('region', ''),
        'source':       data.get('source', '').strip() or 'manual',
        'date_found':   datetime.now().strftime('%Y-%m-%d'),
        'status':       'new',
        'notes':        data.get('notes', '').strip(),
        'last_touch':   '',
    }
    if not entry['name']:
        return jsonify({'error': 'Name is required'}), 400
    leads.append(entry)
    save_leads(leads)
    return jsonify(entry), 201


INDUSTRY_LIST = [
    'DTC / Ecommerce', 'Marketing Agencies', 'Finance / Accounting / CPA Firms',
    'Licensing & Consumer Products', 'Professional Services', 'Healthcare Admin',
    'Construction & Home Services', 'SaaS', 'Cannabis', 'Legal Firms',
    'Real Estate', 'Insurance Agencies', 'AI Agencies / AI Consulting',
    'Manufacturing', 'Logistics & Supply Chain', 'Education / Training Companies',
    'Travel & Hospitality',
]
TIER_MAP_PY = {i: 1 for i in INDUSTRY_LIST[:6]}
TIER_MAP_PY.update({i: 2 for i in INDUSTRY_LIST[6:12]})


def _apify_google_search(query, timeout=90):
    """Run apify google-search-scraper for one query, return organicResults list."""
    import urllib.request, time as _time
    apify_key = _dotenv('APIFY_API_KEY')
    if not apify_key:
        raise RuntimeError('APIFY_API_KEY not set')
    base = 'https://api.apify.com/v2'
    payload = json.dumps({'queries': query, 'resultsPerPage': 10, 'maxPagesPerQuery': 1}).encode()
    req = urllib.request.Request(
        f'{base}/acts/apify~google-search-scraper/runs?token={apify_key}',
        data=payload, headers={'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(req, timeout=30) as r:
        run = json.loads(r.read())['data']
    run_id = run['id']
    deadline = _time.time() + timeout
    dataset_id = None
    while _time.time() < deadline:
        _time.sleep(4)
        with urllib.request.urlopen(f'{base}/actor-runs/{run_id}?token={apify_key}', timeout=15) as r:
            info = json.loads(r.read())['data']
        if info['status'] == 'SUCCEEDED':
            dataset_id = info['defaultDatasetId']
            break
        if info['status'] in ('FAILED', 'ABORTED', 'TIMED-OUT'):
            raise RuntimeError('Apify run ' + info['status'])
    if not dataset_id:
        raise RuntimeError('Apify run timed out')
    with urllib.request.urlopen(f'{base}/datasets/{dataset_id}/items?token={apify_key}&format=json', timeout=30) as r:
        items = json.loads(r.read())
    results = []
    for item in items:
        results.extend(item.get('organicResults', []))
    return results


def _classify_lead(name, title, company, bio):
    """Optional: classify industry/tier/region with a quick LLM call. Fails silently."""
    prompt = (
        'Classify this professional into an industry category. Person: ' + name
        + ' | Title: ' + title + ' | Company: ' + company + ' | Bio: ' + bio[:500]
        + '\n\nPick industry from EXACTLY this list (or "Unknown"): ' + ', '.join(INDUSTRY_LIST)
        + '\nGuess region from any location hints: US, UK, AU, CA, EU, or "" if unclear.'
        + '\nReturn ONLY JSON: {"industry": "...", "region": "..."}'
    )
    try:
        return _extract_json(llm_call(prompt, max_tokens=200))
    except Exception:
        return {}


@app.route('/api/leads/from-linkedin', methods=['POST'])
def lead_from_linkedin():
    """Paste a LinkedIn profile URL → scrape via Google → auto-save as lead."""
    if VERCEL:
        return jsonify({'error': 'LinkedIn import runs on your Mac (uses Apify). Open the app locally.'}), 403

    data = request.json or {}
    url = (data.get('url') or '').strip().split('?')[0].rstrip('/')
    if 'linkedin.com/in/' not in url.lower():
        return jsonify({'error': 'That does not look like a LinkedIn profile URL (needs linkedin.com/in/...).'}), 400

    # Dedup first
    leads = load_leads()
    norm = url.lower().replace('https://', '').replace('http://', '').replace('www.', '')
    for l in leads:
        existing = (l.get('linkedin_url') or '').lower().replace('https://', '').replace('http://', '').replace('www.', '').rstrip('/')
        if existing and existing == norm:
            result = dict(l)
            result['name'] = clean_name(result.get('name', ''))
            return jsonify({'duplicate': True, 'lead': result})

    slug = url.rstrip('/').split('/in/')[-1].split('/')[0]
    try:
        results = _apify_google_search('"linkedin.com/in/' + slug + '"')
    except Exception as e:
        return jsonify({'error': 'Scrape failed: ' + str(e)}), 502

    # Find the result matching this profile
    hit = None
    for r in results:
        if slug.lower() in (r.get('url') or '').lower():
            hit = r
            break
    if hit is None and results:
        hit = results[0]

    name, title, company, bio = '', '', '', ''
    if hit:
        raw_title = (hit.get('title') or '').replace(' | LinkedIn', '').replace('| LinkedIn', '')
        parts = [p.strip() for p in re.split(r'\s[-–—]\s', raw_title) if p.strip()]
        if parts:
            name = parts[0]
        if len(parts) == 2:
            title = parts[1]
        elif len(parts) >= 3:
            title, company = parts[1], parts[2]
        bio = (hit.get('description') or '').strip()

    if not name:
        name = slug.replace('-', ' ').title()

    extra = _classify_lead(name, title, company, bio)
    industry = extra.get('industry', '') if extra.get('industry') != 'Unknown' else ''
    tier = TIER_MAP_PY.get(industry, 3 if industry else '')

    entry = {
        'name':         name,
        'company':      company,
        'title':        title,
        'industry':     industry or 'Unknown',
        'tier':         tier,
        'linkedin_url': url,
        'x_url':        '',
        'email':        '',
        'region':       extra.get('region', ''),
        'source':       'linkedin_import',
        'date_found':   datetime.now().strftime('%Y-%m-%d'),
        'status':       'new',
        'notes':        bio,
        'last_touch':   '',
    }
    leads.append(entry)
    save_leads(leads)
    return jsonify({'duplicate': False, 'lead': entry}), 201


@app.route('/api/goals', methods=['GET'])
def get_goals():
    return jsonify(load_goals())


@app.route('/api/goals', methods=['PATCH'])
def update_goals():
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    goals = load_goals()
    data  = request.json or {}
    goals.update(data)
    save_goals(goals)
    return jsonify(goals)


@app.route('/api/goals/complete', methods=['POST'])
def complete_goal():
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    data     = request.json or {}
    key      = data.get('key', '')
    value    = data.get('value')
    if not key:
        return jsonify({'error': 'key required'}), 400

    goals     = load_goals()
    today_str = date.today().isoformat()

    if 'completions' not in goals:
        goals['completions'] = {}
    if today_str not in goals['completions']:
        goals['completions'][today_str] = {}

    goals['completions'][today_str][key] = value
    save_goals(goals)
    return jsonify({'ok': True, 'date': today_str, 'key': key, 'value': value})


@app.route('/api/goals/today', methods=['GET'])
def get_goals_today():
    goals     = load_goals()
    today_str = date.today().isoformat()
    completions = goals.get('completions', {})
    return jsonify(completions.get(today_str, {}))


@app.route('/api/trigger-discovery', methods=['POST'])
def trigger_discovery():
    token = _dotenv('GITHUB_PAT')
    repo  = _dotenv('GITHUB_REPO')
    if not token or not repo:
        return jsonify({'error': 'GITHUB_PAT and GITHUB_REPO not set in env vars'}), 500

    data       = request.json or {}
    mode       = data.get('mode', 'icp')
    platform   = data.get('platform', 'both')
    industries = data.get('industries', '')
    countries  = data.get('countries', 'us')
    roles      = data.get('roles', '')

    payload = {
        'ref': 'main',
        'inputs': {
            'mode':       mode,
            'platform':   platform,
            'industries': industries,
            'countries':  countries,
            'roles':      roles,
        },
    }
    import urllib.request as ur
    req = ur.Request(
        f'https://api.github.com/repos/{repo}/actions/workflows/discover.yml/dispatches',
        data=json.dumps(payload).encode(),
        headers={
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with ur.urlopen(req, timeout=10):
            pass  # 204 No Content on success
        return jsonify({'triggered': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/discovery-status')
def discovery_status():
    token = _dotenv('GITHUB_PAT')
    repo  = _dotenv('GITHUB_REPO')
    if not token or not repo:
        return jsonify({'configured': False})

    import urllib.request as ur
    req = ur.Request(
        f'https://api.github.com/repos/{repo}/actions/workflows/discover.yml/runs?per_page=1',
        headers={
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
        },
    )
    try:
        with ur.urlopen(req, timeout=10) as r:
            runs = json.loads(r.read()).get('workflow_runs', [])
        if not runs:
            return jsonify({'configured': True, 'status': 'never_run'})
        run = runs[0]
        return jsonify({
            'configured': True,
            'status':     run['status'],
            'conclusion': run.get('conclusion'),
            'created_at': run['created_at'],
            'run_url':    run['html_url'],
        })
    except Exception as e:
        return jsonify({'configured': True, 'error': str(e)}), 500


@app.route('/api/generate', methods=['POST'])
def generate_leads():
    if VERCEL:
        return jsonify({'error': 'Local only'}), 403

    data      = request.json or {}
    platform  = data.get('platform', 'both')
    count     = data.get('count', 20)
    tier      = data.get('tier', 'all')
    dry_run   = data.get('dry_run', False)

    icp_file = str(PROJECT_ROOT / 'config' / 'icp.json')

    cmd = [
        'bash', '-c',
        f'cd {str(PROJECT_ROOT)} && source .env 2>/dev/null; '
        f'python3 scripts/discover_batch.py --icp {icp_file}'
        + (f' --platform {platform}' if platform != 'both' else '')
        + (f' --count {count}')
        + (f' --tier {tier}' if tier != 'all' else '')
        + (' --dry-run' if dry_run else '')
    ]

    def run_in_bg():
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(PROJECT_ROOT),
        )

    t = threading.Thread(target=run_in_bg, daemon=True)
    t.start()

    return jsonify({
        'status':  'started',
        'message': 'Discovery running in background. Check back in 90 seconds.',
    })


@app.route('/api/topics')
def get_topics():
    return jsonify(load_topics())


@app.route('/api/intel')
def get_intel():
    leads = load_leads()
    engs  = load_engagements()
    all_notes = ' '.join((l.get('notes', '') or '') for l in leads).lower()
    industry_counts = Counter(l.get('industry', 'Unknown') for l in leads if l.get('industry'))
    priority_leads  = [l for l in leads if l.get('status') == 'priority']
    priority_by_ind = Counter(l.get('industry', 'Unknown') for l in priority_leads)

    def kw(words):
        return sum(all_notes.count(w) for w in words)

    return jsonify({
        'industry_opportunity': {
            'lead_volume_by_industry': dict(industry_counts.most_common(8)),
            'priority_focus':          dict(priority_by_ind.most_common()),
            'hiring_signal_count':     kw(['hiring', 'recruit', 'talent', 'headcount', 'growing team', 'building team']),
            'scaling_signal_count':    kw(['scaling', 'growing', 'scale', 'growth', 'expand']),
            'tier1_count':             len([l for l in leads if l.get('tier') == 1]),
        },
        'icp_psychology': {
            'hiring_pain_mentions':   kw(["can't find", 'bad hire', 'wrong hire', 'took too long', 'turnover']),
            'cost_concern_mentions':  kw(['expensive', 'overhead', 'burn rate', 'full-time', 'contractor', 'cost']),
            'remote_mentions':        kw(['remote', 'distributed', 'offshore', 'outsource', 'virtual', 'async']),
            'ai_transition_mentions': kw(['ai', 'automation', 'replace', 'efficiency', 'productivity']),
        },
        'data_coverage': {
            'leads_with_notes':    len([l for l in leads if l.get('notes')]),
            'leads_with_linkedin': len([l for l in leads if l.get('linkedin_url')]),
            'leads_with_x':        len([l for l in leads if l.get('x_url') or l.get('x_handle')]),
            'total_engagements':   len(engs),
        },
        'stored_answers': load_store('intel_answers'),
        'last_updated':  datetime.now().strftime('%Y-%m-%d'),
        'system_status': 'partial — daily intelligence system not yet running',
    })


@app.route('/api/insights', methods=['GET'])
def get_insight_log():
    from datetime import timedelta
    try:
        days = int(request.args.get('days', 30))
    except Exception:
        days = 30
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    log = load_store('insight_log')
    recent = [e for e in log if e.get('date', '') >= cutoff]
    recent.sort(key=lambda e: e.get('date', ''), reverse=True)
    return jsonify(recent)


@app.route('/api/insights', methods=['POST'])
def save_insight_entry():
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    data = request.json or {}
    question = (data.get('question') or '').strip()
    answer = (data.get('answer') or '').strip()
    if not question or not answer:
        return jsonify({'error': 'question and answer required'}), 400
    log = load_store('insight_log')
    today_str = date.today().isoformat()
    existing = next((e for e in log if e.get('date') == today_str and e.get('question') == question), None)
    if existing:
        existing['answer'] = answer
    else:
        log.append({'date': today_str, 'question': question, 'answer': answer})
    save_store('insight_log', log)
    return jsonify({'ok': True, 'total': len(log)})


@app.route('/api/intel/run', methods=['POST'])
def run_intel_search():
    """Live market research: Claude + web search answers a category's questions."""
    data = request.json or {}
    category = data.get('category', '')
    questions = data.get('questions', [])
    if not category or not questions:
        return jsonify({'error': 'category and questions required'}), 400

    leads = load_leads()
    industry_counts = Counter(l.get('industry', '') for l in leads if l.get('industry') and l.get('industry') != 'Unknown')
    top_inds = ', '.join(f'{k} ({v})' for k, v in industry_counts.most_common(6))

    # Keizzer's own field notes make the research sharper
    notes = load_store('insight_log')[-15:]
    field_notes = '\n'.join(f"- [{e.get('date','')}] {e.get('question','')} → {e.get('answer','')}" for e in notes)

    prompt = (
        "You are a sharp market research analyst for More (morestaffing.co), a staffing company placing global/offshore "
        "talent with founders and COOs at growing companies (15-40 employees). Tier 1 industries: DTC/Ecommerce, Marketing "
        "Agencies, Finance/Accounting/CPA firms, Licensing & Consumer Products, Professional Services, Healthcare Admin.\n"
        "Current lead pipeline by industry: " + (top_inds or 'n/a') + ".\n"
        + ("Keizzer's own recent field observations from engaging his ICP:\n" + field_notes + "\n" if field_notes else "")
        + "\nAnswer each research question below with current, specific, actionable intelligence. Search the web for anything "
        "requiring market data, trends, or competitor info. 2-4 sentences per answer. Concrete numbers and named examples "
        "beat generalities. No fluff, no hedging.\n\nQuestions:\n"
        + '\n'.join(f'{i+1}. {q}' for i, q in enumerate(questions))
        + '\n\nReturn ONLY valid JSON, no markdown fences: {"answers": [{"question": "...", "answer": "..."}]} '
        'with one entry per question, same order.'
    )

    try:
        result = _extract_json(llm_call(prompt, max_tokens=4000, search=True))
        answers = result.get('answers', [])
        if not answers:
            return jsonify({'error': 'No answers returned — try again.'}), 500
        store = load_store('intel_answers')
        store[category] = {'date': datetime.now().strftime('%Y-%m-%d'), 'answers': answers}
        save_store('intel_answers', store)
        return jsonify({'category': category, 'date': store[category]['date'], 'answers': answers})
    except Exception as e:
        return jsonify({'error': 'Research run failed: ' + str(e)}), 500


SOCIAL_TOPIC_BANK = [
    # ── PAIN MIRROR ──────────────────────────────────────────────────────
    {
        "id": "pm1", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "The Interview Loop Nobody Ends",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "I've watched founders run 6-round interview processes for roles they needed filled 3 months ago. Not because they're indecisive. Because every round reveals a new concern nobody named upfront. The real problem isn't the candidate — it's the absence of a defined bar.",
        "angle": "Normalize the shared frustration of endless hiring loops without making founders feel blamed.",
        "seed": "A defined hiring bar = a system. That's what a managed staffing model provides before the first interview happens.",
        "li_post": "Watched a founder run a 6-round interview process for a role he needed filled 3 months ago.\n\nNot because he's indecisive. Because every round revealed a new concern nobody named upfront.\n\nRound 2 surfaced doubts about seniority. Round 4 raised comp questions that should have been settled on day one. Round 6 was a culture check nobody could define.\n\nThe candidate wasn't the problem. The absence of a defined bar was.\n\nBefore the next search, write down what a yes looks like. One page. Skills, level, comp range, who decides. Every interview after that is just checking against the page.\n\nHow many rounds does your current process actually need?",
        "x_posts": [
            "6 interview rounds isn't rigor. It's an undefined hiring bar wearing a process costume.",
            "If every interview round reveals a new concern, the problem isn't the candidates. Nobody wrote down what a yes looks like.",
            "Most hiring delays aren't a talent shortage. They're a decision shortage.",
        ],
        "industries": ["all"], "pain_tags": ["hiring struggles"],
    },
    {
        "id": "pm2", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "Urgent Hires Are Almost Always Wrong Hires",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "The ops hire made under pressure — because someone quit, or the team is drowning — is almost never the right ops hire. Urgency kills discernment. The candidate who 'seems fine' in a 45-minute call under pressure is rarely fine at month three.",
        "angle": "This is a felt truth for anyone who's made a reactive hire. Naming it positions you as someone who's been in the trenches.",
        "seed": "The fix is a pre-built talent bench, not faster interviewing. Sets up the idea of proactive pipeline before the pressure hits.",
        "li_post": "The ops hire made under pressure is almost never the right ops hire.\n\nSomeone quits. The team is drowning. So the next candidate who 'seems fine' in a 45-minute call gets the offer.\n\nMonth three tells the truth. The role was never defined, the bar was urgency, and now you're managing a mismatch on top of the original gap.\n\nUrgency kills discernment. Every time.\n\nThe fix isn't interviewing faster. It's building the bench before the pressure hits. Knowing who you'd call before you need to call them.\n\nWhat's your plan for the day your best ops person resigns?",
        "x_posts": [
            "Urgent hires are almost always wrong hires. Urgency kills discernment.",
            "The candidate who 'seems fine' in a 45-minute call under pressure is rarely fine at month three.",
            "You don't need faster interviews. You need a bench built before someone quits.",
        ],
        "industries": ["all"], "pain_tags": ["hiring struggles", "overhead costs"],
    },
    {
        "id": "pm3", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "Every Growing Company Breaks at the Same Place",
        "platform": "x", "platform_label": "X", "content_type": "post",
        "hook": "Every company breaks at the same place: ~15-40 employees. Revenue is up. Chaos is up faster. And the founder is doing three jobs they hired other people to do. It's not a people problem. It's a structure problem.",
        "angle": "Name the exact stage your ICP is in. When someone reads this and thinks 'that's us right now' — you've earned attention.",
        "seed": "Structure = ops layer. Plants the idea that a dedicated ops hire is the lever, not just working harder.",
        "li_post": "Every company breaks at the same place. Somewhere between 15 and 40 people.\n\nRevenue is up. Chaos is up faster. The founder is doing three jobs they hired other people to do, and every process lives in someone's head.\n\nIt's not a people problem. It's a structure problem.\n\nAt that stage the highest-return hire isn't another seller or another builder. It's the person who owns the systems, the handoffs, the accountability. The ops layer.\n\nMost founders wait a year too long to build it because it doesn't feel like growth.\n\nWhere did things start breaking for you?",
        "x_posts": [
            "Every company breaks at the same place: 15 to 40 employees. Revenue up, chaos up faster.",
            "If you're doing three jobs you hired other people to do, you don't have a people problem. You have a structure problem.",
            "The hire that fixes chaos isn't another builder or seller. It's the one who owns the handoffs.",
        ],
        "industries": ["all"], "pain_tags": ["team scaling", "overhead costs"],
    },
    {
        "id": "pm4", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "The 'Culture Fit' Filter That Keeps the Best Candidates Out",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "I've heard 'they just didn't feel like a culture fit' knock out technically excellent candidates more times than I can count. Sometimes that instinct is right. More often, 'culture fit' is a placeholder for 'I don't know what I actually need.' Specificity beats vibes.",
        "angle": "Challenges a rarely-examined hiring shortcut. Shows intellectual honesty about founder blind spots without being preachy.",
        "seed": "Specificity about what you need = a defined role profile — step one of how MORE. approaches every search.",
        "li_post": "'They just didn't feel like a culture fit.'\n\nHeard that line kill more technically excellent candidates than any skills gap ever did.\n\nSometimes the instinct is right. More often, culture fit is a placeholder for 'I don't know what I actually need from this role.'\n\nVibes feel like judgment. They're usually the absence of it.\n\nTry this on the next search: before any interview, write down three behaviors that make someone succeed on your team. Not values. Behaviors. Then interview for those.\n\nSpecificity beats vibes. What would your three be?",
        "x_posts": [
            "'Not a culture fit' usually means 'I never defined what I need.' Specificity beats vibes.",
            "Culture fit rejections say more about the interviewer's clarity than the candidate's fit.",
            "Write down 3 behaviors that predict success on your team. Interview for those. Everything else is vibes.",
        ],
        "industries": ["all"], "pain_tags": ["hiring struggles"],
    },
    # ── INSIGHT ──────────────────────────────────────────────────────────
    {
        "id": "ins1", "archetype": "insight", "archetype_label": "Insight",
        "title": "The Real Cost of Keeping a Role Open",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Most founders benchmark their hiring cost against the salary. The actual cost is usually 2-3x that: productivity drag on whoever's covering the gap, compounding decisions being deferred, and the hidden tax on every meeting that should be delegated. A 6-week open role isn't free — it's very expensive and invisible.",
        "angle": "Data-backed financial reframe. Shifts the 'hiring is expensive' objection to 'NOT hiring costs more.'",
        "seed": "Speed-to-hire becomes a financial priority. Makes a managed pipeline (faster closes) look like an ROI play.",
        "li_post": "Most founders benchmark hiring cost against the salary. Wrong number.\n\nThe real cost of an open role is usually 2 to 3x that. Productivity drag on whoever's covering the gap. Decisions deferred because nobody owns them. The hidden tax on every meeting that should have been delegated.\n\nA 6-week vacancy isn't free. It's one of the most expensive line items you'll never see on a P&L.\n\nSpeed to hire isn't a recruiting metric. It's a financial one.\n\nWhat's the longest you've let a critical role sit open?",
        "x_posts": [
            "An open role isn't free. It's the most expensive line item that never shows up on your P&L.",
            "Salary is not the cost of hiring. The 6 weeks the role sits empty is.",
            "Speed to hire is a financial metric, not a recruiting one.",
        ],
        "industries": ["all"], "pain_tags": ["overhead costs", "hiring struggles"],
    },
    {
        "id": "ins2", "archetype": "insight", "archetype_label": "Insight",
        "title": "Operators and Managers Are Different Hires. Make Them in the Right Order.",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Early-stage companies don't have an ops problem. They have a 'confusing an operator with a manager' problem. Operators run systems. Managers run people. Hire the operator first. Build the system. Then hire the manager to run the team within it. Flip the order and you hire a manager before there's anything to manage.",
        "angle": "A non-obvious distinction that makes founders rethink which hire they actually need next.",
        "seed": "MORE. places both operator and manager talent — but it starts with a diagnostic conversation about what you actually need.",
        "li_post": "Early-stage companies don't have an ops problem. They have a 'confusing an operator with a manager' problem.\n\nOperators run systems. Managers run people.\n\nHire the operator first. Let them build the machine. The processes, the handoffs, the reporting. Then hire the manager to run the team inside it.\n\nFlip the order and you get a manager with nothing to manage, inventing meetings to feel useful while the founder still owns every system.\n\nWhich one does your next hire actually need to be?",
        "x_posts": [
            "Operators run systems. Managers run people. Hire the operator first or the manager has nothing to manage.",
            "Most 'we need a COO' conversations are actually 'we need one great operator' conversations.",
            "A manager hired before the systems exist will invent meetings to feel useful.",
        ],
        "industries": ["DTC / Ecommerce", "Marketing Agencies", "SaaS", "Professional Services"], "pain_tags": ["hiring struggles", "team scaling"],
    },
    {
        "id": "ins3", "archetype": "insight", "archetype_label": "Insight",
        "title": "Remote Teams Don't Fail From Distance",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Remote teams don't fail because of time zones. They fail because nobody defined who owns what. I've watched 4-person remote teams outperform 30-person in-office teams — not because they're smarter, but because accountability was specific and visible. Distance doesn't create ambiguity. It amplifies the ambiguity that already exists.",
        "angle": "Reframes the most common objection to remote hiring. Shows you understand the real variable (ownership clarity, not location).",
        "seed": "A managed remote hire with clear role definition from day one is the product. 'We don't just find them, we set them up to succeed.'",
        "li_post": "Remote teams don't fail because of time zones.\n\nThey fail because nobody defined who owns what.\n\nSeen 4-person remote teams outperform 30-person offices. Not because they're smarter. Because accountability was specific and visible. Everyone knew what they owned and everyone could see it.\n\nDistance doesn't create ambiguity. It amplifies the ambiguity that already exists.\n\nIf your remote setup feels shaky, the fix probably isn't more standups. It's clearer ownership.\n\nIs your team's ownership map written down, or living in someone's head?",
        "x_posts": [
            "Remote teams don't fail from distance. They fail from undefined ownership.",
            "Distance doesn't create ambiguity. It amplifies the ambiguity that was already there.",
            "A 4-person remote team with clear ownership beats a 30-person office without it.",
        ],
        "industries": ["all"], "pain_tags": ["remote ops", "hiring struggles"],
    },
    {
        "id": "ins4", "archetype": "insight", "archetype_label": "Insight",
        "title": "Why Your Best People Are Always 'Slammed'",
        "platform": "x", "platform_label": "X", "content_type": "post",
        "hook": "If your best people are always overwhelmed, it's almost never a workload problem. It's a delegation problem. Specifically: the roles below them don't exist yet, or they exist but the person in them doesn't have real authority. Great people stay slammed when hiring catches up to revenue but not to accountability.",
        "angle": "Pins a real felt experience to a structural cause. Makes leaders who care about their teams want to share this.",
        "seed": "The fix is building the accountability layer — which means hiring the right ops talent at the right level.",
        "li_post": "If your best people are always slammed, it's almost never a workload problem.\n\nIt's a delegation problem. The roles below them don't exist yet, or they exist but carry no real authority.\n\nGreat people stay overwhelmed when hiring catches up to revenue but not to accountability. They absorb everything that has no owner.\n\nThe fix isn't telling them to protect their time. It's building the layer underneath them.\n\nWho on your team is carrying work that should be a role?",
        "x_posts": [
            "Your best people aren't overwhelmed by workload. They're absorbing every task that has no owner.",
            "Hiring catches up to revenue fast. Accountability doesn't. That gap is why your stars are slammed.",
            "If your best person quit tomorrow, how many invisible jobs would you discover they were doing?",
        ],
        "industries": ["all"], "pain_tags": ["team scaling", "hiring struggles"],
    },
    # ── SEED ─────────────────────────────────────────────────────────────
    {
        "id": "seed1", "archetype": "seed", "archetype_label": "Seed",
        "title": "What If Hiring Was Just… Boring?",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "What if the goal wasn't to find a unicorn hire? What if the goal was to make hiring boring — predictable, repeatable, low-drama. The companies that scale well treat hiring like a supply chain problem. Not a talent hunt. There's a systems version of every role you're trying to fill. You just have to define it before you post.",
        "angle": "Aspirational reframe. Boring = reliable = freedom. Founders who hate hiring will immediately want this version.",
        "seed": "A managed, systematic hiring process is exactly what this sounds like. The idea sells itself — MORE. just delivers it.",
        "li_post": "What if hiring was just boring?\n\nNot a unicorn hunt. Not a 3-month emotional rollercoaster. Just predictable, repeatable, low drama.\n\nThe companies that scale well treat hiring like a supply chain problem. Defined roles, a steady bench, a clear bar, a decision process with a deadline.\n\nThere's a systems version of every role you're trying to fill. You just have to define it before you post the job.\n\nBoring means reliable. Reliable means freedom.\n\nWhat would your hiring look like if it had to run without you?",
        "x_posts": [
            "The goal isn't a unicorn hire. The goal is hiring so boring it's predictable.",
            "Companies that scale treat hiring like a supply chain, not a talent hunt.",
            "Boring hiring is reliable hiring. Reliable hiring is a founder who sleeps.",
        ],
        "industries": ["all"], "pain_tags": ["hiring struggles", "team scaling"],
    },
    {
        "id": "seed2", "archetype": "seed", "archetype_label": "Seed",
        "title": "The Operational Layer Nobody Builds",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Most growing companies invest in software to automate processes. Almost none invest in the operational layer that makes those tools actually work. The returns on a great ops hire — someone who owns the systems, not just uses them — almost always exceed the next SaaS tool on the wishlist.",
        "angle": "Positions ops talent as an under-appreciated, high-ROI lever that smart operators already know about.",
        "seed": "Directly surfaces the value of fractional ops staffing without naming it. A founder who agrees is already convinced of the category.",
        "li_post": "Most growing companies buy software to automate processes.\n\nAlmost none invest in the operational layer that makes those tools actually work.\n\nThe dashboard nobody maintains. The automation nobody owns. The CRM that's 60% accurate because updating it is nobody's job.\n\nA great ops hire, someone who owns the systems instead of just using them, almost always outperforms the next SaaS tool on the wishlist.\n\nTools don't run themselves. What's sitting in your stack right now that nobody truly owns?",
        "x_posts": [
            "Your problem isn't missing tools. It's that nobody owns the tools you already have.",
            "A great ops hire beats the next SaaS subscription. Every time.",
            "Software automates processes. People own outcomes. Don't confuse the two purchases.",
        ],
        "industries": ["DTC / Ecommerce", "Marketing Agencies", "SaaS", "Finance / Accounting / CPA Firms"], "pain_tags": ["overhead costs", "team scaling"],
    },
    {
        "id": "seed3", "archetype": "seed", "archetype_label": "Seed",
        "title": "Geography Is Not the Decision",
        "platform": "x", "platform_label": "X", "content_type": "post",
        "hook": "The best founders I've seen aren't asking 'should we hire offshore?' They're asking: 'What's the best talent for this role, and where do they happen to live?' Geography isn't the decision — fit, role clarity, and support structure are. The geography question is just a shortcut for not having defined the role well enough yet.",
        "angle": "Reframe the offshore question away from cost and toward quality. Shows sophistication about what remote work actually requires.",
        "seed": "Fit + clarity + support structure is MORE.'s actual differentiator. Lets your ICP arrive at that conclusion independently.",
        "li_post": "The best founders aren't asking 'should we hire offshore?'\n\nThey're asking 'what's the best talent for this role, and where do they happen to live?'\n\nGeography isn't the decision. Fit, role clarity, and support structure are. The offshore question is usually a shortcut for not having defined the role well enough yet.\n\nDefine the role tightly and the location question mostly answers itself.\n\nWhat matters more in your next hire, the zip code or the ownership?",
        "x_posts": [
            "Geography isn't a hiring decision. Role clarity is.",
            "'Should we hire offshore' is usually code for 'we haven't defined this role yet.'",
            "Best talent for the role, wherever they live. That's the whole framework.",
        ],
        "industries": ["all"], "pain_tags": ["remote ops", "overhead costs"],
    },
    {
        "id": "seed4", "archetype": "seed", "archetype_label": "Seed",
        "title": "The First Hire That Changes Everything",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Every founder who makes it past 20 people can usually point to one hire that changed everything. It's rarely the most impressive resume. It's usually someone who said 'I'll take that off your plate' — and meant it. Not just the work. The ownership. The accountability. The follow-through.",
        "angle": "Emotional, specific, and true. Invites founders to recall their own version of this moment and engage.",
        "seed": "What you're actually selling is the ability to hand something off and trust it. That's a human + system play. That's MORE.",
        "li_post": "Every founder who makes it past 20 people can point to one hire that changed everything.\n\nIt's rarely the most impressive resume.\n\nIt's usually the person who said 'I'll take that off your plate' and meant it. Not just the tasks. The ownership. The follow-through. The 2am worry.\n\nThat's the real product of a great hire. Not the work. The trust.\n\nWho was that hire for you?",
        "x_posts": [
            "The hire that changes everything is rarely the best resume. It's the one who actually takes things off your plate.",
            "What founders actually buy with a great hire isn't output. It's the ability to stop thinking about something.",
            "'I'll take that off your plate,' said and meant, is worth more than any credential.",
        ],
        "industries": ["all"], "pain_tags": ["team scaling", "hiring struggles"],
    },
]


@app.route('/api/social/topics')
def get_social_topics():
    leads = load_leads()
    industry_counts = Counter(l.get('industry', '') for l in leads if l.get('industry'))
    top_industries = [ind for ind, _ in industry_counts.most_common(3)]

    try:
        refresh_offset = int(request.args.get('refresh', '0')) * 7
    except Exception:
        refresh_offset = 0
    day_seed = int(datetime.now().strftime('%j'))
    seed = (day_seed + refresh_offset) % 100

    def score(t):
        if "all" in t.get("industries", []):
            return 0
        return 1 if any(ind in t.get("industries", []) for ind in top_industries) else -1

    pain_mirrors = sorted([t for t in SOCIAL_TOPIC_BANK if t['archetype'] == 'pain_mirror'], key=score, reverse=True)
    insights     = sorted([t for t in SOCIAL_TOPIC_BANK if t['archetype'] == 'insight'],     key=score, reverse=True)
    seeds        = sorted([t for t in SOCIAL_TOPIC_BANK if t['archetype'] == 'seed'],        key=score, reverse=True)

    selected = [
        pain_mirrors[seed % len(pain_mirrors)],
        insights[(seed + 3) % len(insights)],
        seeds[(seed + 6) % len(seeds)],
    ]

    return jsonify({
        'topics': selected,
        'context': {
            'top_industries': top_industries,
            'lead_count': len(leads),
        }
    })


def get_anthropic_key():
    return _dotenv('ANTHROPIC_API_KEY')


NO_KEY_ERROR = (
    'No AI key configured. Free fix: get a key at console.groq.com/keys (free, no card), '
    'then add GROQ_API_KEY=gsk_... to your .env locally AND to Vercel → Settings → Environment Variables, then redeploy.'
)


def _extract_json(text):
    text = (text or '').strip()
    if text.startswith('```'):
        text = re.sub(r'^```(json)?\s*|\s*```$', '', text).strip()
    start = text.find('{')
    end = text.rfind('}')
    if start < 0 or end <= start:
        raise ValueError('No JSON in model response')
    return json.loads(text[start:end + 1])


def llm_call(prompt, max_tokens=1500, search=False):
    """Provider chain: Groq (free tier) first, Anthropic as fallback.
    search=True uses groq/compound (built-in web search) or Anthropic's web_search tool."""
    import urllib.request
    groq_key = _dotenv('GROQ_API_KEY')
    anthropic_key = _dotenv('ANTHROPIC_API_KEY')

    if groq_key:
        # Try compound-beta (web search) first; fall back to standard model if unavailable
        models = ['compound-beta', 'llama-3.3-70b-versatile'] if search else ['llama-3.3-70b-versatile']
        last_err = None
        for model in models:
            payload = {
                'model': model,
                'max_tokens': min(max_tokens, 8192),
                'messages': [{'role': 'user', 'content': prompt}],
            }
            req = urllib.request.Request(
                'https://api.groq.com/openai/v1/chat/completions',
                data=json.dumps(payload).encode(),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + groq_key},
            )
            try:
                with urllib.request.urlopen(req, timeout=300) as resp:
                    body = json.loads(resp.read())
                return body['choices'][0]['message'].get('content') or ''
            except Exception as e:
                last_err = e
                continue  # try next model
        if last_err:
            raise last_err

    if anthropic_key:
        payload = {
            'model': 'claude-sonnet-4-5',
            'max_tokens': max_tokens,
            'messages': [{'role': 'user', 'content': prompt}],
        }
        if search:
            payload['tools'] = [{'type': 'web_search_20250305', 'name': 'web_search', 'max_uses': 6}]
        req = urllib.request.Request(
            'https://api.anthropic.com/v1/messages',
            data=json.dumps(payload).encode(),
            headers={'Content-Type': 'application/json', 'x-api-key': anthropic_key,
                     'anthropic-version': '2023-06-01'},
        )
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = json.loads(resp.read())
        return ''.join(b.get('text', '') for b in body.get('content', []) if b.get('type') == 'text')

    raise RuntimeError(NO_KEY_ERROR)


VOICE_RULES = """You write social posts as Keizzer Alvarez, founder of More (a staffing company). Voice rules, non-negotiable:
- Direct and warm. Founder-to-founder. States opinions plainly, no hedging ("I believe", "it seems").
- NO em dashes. Ever. Use commas or short sentences.
- Never start a post or sentence with "I".
- No corporate language: leverage, synergies, bandwidth, utilize, game changer, move the needle, deep dive, best practices, thought leader, at the end of the day, in today's world.
- No hashtags. No emojis. No fake inspiration ("so powerful", "love this").
- ZERO pitching. Never mention More, staffing services, or anything salesy. The post seeds ideas, it never sells.
- LinkedIn post structure: open with a specific observation or moment (never "Today I want to talk about"), short paragraphs of 1-3 lines, the non-obvious thing about it, end with a real question that earns a reply.
- Keep LinkedIn posts SHORT. Under 150 words. Long posts read as AI slop and perform worse.
- The post must sound like a real practitioner's firsthand experience, never generic advice. Keizzer has a front-row seat to founders' hiring pain; write from that seat.
- X posts: single punch. One sharp idea each. 1-3 sentences, under 250 characters. Formats: hot take ("Most X are wrong about Y. The real thing."), observation ("What I keep seeing. Short conclusion."), or question ("Setup. Uncomfortable question.").
Audience: founders and COOs at growing companies (15-40 people) dealing with hiring struggles, team scaling, remote ops, overhead costs."""


@app.route('/api/social/liked', methods=['GET'])
def get_liked_posts():
    return jsonify(load_store('liked_posts'))


@app.route('/api/social/like', methods=['POST'])
def toggle_like_post():
    if VERCEL and not CLOUD:
        return jsonify(READ_ONLY_ERROR), 403
    data = request.json or {}
    content = (data.get('content') or '').strip()
    if not content:
        return jsonify({'error': 'content required'}), 400
    liked = load_store('liked_posts')
    existing = next((i for i, p in enumerate(liked) if p.get('content') == content), None)
    if existing is not None:
        liked.pop(existing)
        save_store('liked_posts', liked)
        return jsonify({'liked': False, 'total': len(liked)})
    liked.append({
        'date':     datetime.now().strftime('%Y-%m-%d'),
        'platform': data.get('platform', 'linkedin'),
        'content':  content,
    })
    save_store('liked_posts', liked)
    return jsonify({'liked': True, 'total': len(liked)})


def _liked_style_block():
    """Style examples from hearted posts — teaches the generator what Keizzer likes."""
    liked = load_store('liked_posts')
    if not liked:
        return ''
    examples = [p.get('content', '') for p in liked[-8:] if p.get('content')]
    if not examples:
        return ''
    return (
        "\n\nPosts Keizzer has hearted. Study them: sentence rhythm, structure, energy, how they open and close. "
        "Match this style closely:\n\"\"\"\n" + "\n---\n".join(examples) + "\n\"\"\""
    )


POSITIONING_BRIEF = """More Staffing positioning (this is your WORLDVIEW and LENS — never the message of a comment):
- Category: offshore staffing PARTNER, the opposite of transactional place-and-leave staffing.
- Core belief: most offshore staffing fails because the provider places a hire and moves on; the person is left alone, disengages, and churns. Care and career support drive retention; retention builds teams that grow with the business. "Great teams are built, not placed."
- Boundary: the client owns the work, results, KPIs, and the person's growth in the role. More owns the people-side (engagement, community, career support).
- The audience (People-First Operators, $10-20M+ founders and department heads): margins squeezed, teams stretched, burned by freelancers or cheap offshore attempts, afraid of being the bottleneck. Their words: "reliable", "I don't want to babysit", "my team is stretched", "I tried offshore before and it was a headache". Words that land: reliable, competent, handled, partner, stability. Words that repel: cheap, low-cost, budget.
- Relevant firsthand truths Keizzer can draw on: retention beats replacement; isolation is why remote hires quit; vetting rigor beats posting-and-praying; transparent pricing means the talent is paid fairly; the first weeks after placement decide everything; Philippines talent depth in ops/CS/finance/creative roles."""

COMMENT_RULES = """You write LinkedIn/X COMMENTS as Keizzer Alvarez, founder-side operator at More (offshore staffing partner). Hard rules:
- ZERO pitching. Never mention More, staffing services, or offer help. A comment that smells like selling is a failure. The positioning below is your lens for WHAT PERSPECTIVE to bring, never the content of the comment.
- Add something real: a firsthand observation, a non-obvious distinction, or a question that earns a reply. Never "Great post!", never empty agreement, never summarize their post back to them.
- No em dashes. Never start with "I". No hashtags. No @mentioning the poster. No "As a [title]".
- Sound like a person wrote it in 90 seconds. Direct, warm, founder-to-founder.
- LinkedIn: 2-4 sentences max. X: 1-2 sentences, under 250 characters.
- Exception on hiring posts: adding useful info about talent (e.g. "Manila has a deep pool of designers worth tapping") is allowed because it helps them, but still no mention of More.
- Questions must be specific enough that the poster can answer in one sentence."""


@app.route('/api/social/comment', methods=['POST'])
def generate_comment():
    data = request.json or {}
    post_text = (data.get('post_text') or '').strip()
    direction = (data.get('direction') or '').strip()
    platform  = data.get('platform', 'linkedin')
    if not post_text:
        return jsonify({'error': 'Paste the post you want to comment on first.'}), 400

    prompt = (
        COMMENT_RULES
        + '\n\n' + POSITIONING_BRIEF
        + '\n\nThe prospect\'s ' + ('LinkedIn' if platform == 'linkedin' else 'X') + ' post:\n"""\n' + post_text[:3000] + '\n"""\n'
        + ('\nKeizzer\'s direction for this comment: ' + direction + '\n' if direction else '')
        + '\nWrite 3 DIFFERENT comment options for this post. Vary the approach across the three: one perspective/observation, '
        'one that relates a firsthand pattern, one that ends with a reply-earning question (adapt if the direction demands otherwise). '
        'Each must follow every rule above.\n\n'
        'Return ONLY valid JSON, no markdown fences: '
        '{"comments": ["comment 1", "comment 2", "comment 3"], '
        '"angle_note": "one sentence on which option is strongest for this post and why"}'
    )

    try:
        result = _extract_json(llm_call(prompt, max_tokens=900))
        comments = [c for c in result.get('comments', []) if c and isinstance(c, str)]
        if not comments:
            return jsonify({'error': 'No comments returned — try again.'}), 500
        return jsonify({'comments': comments[:3], 'angle_note': result.get('angle_note', '')})
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': 'Comment generation failed: ' + str(e)}), 500


@app.route('/api/social/generate', methods=['POST'])
def generate_social_posts():
    data = request.json or {}
    thought = (data.get('thought') or '').strip()
    if not thought:
        return jsonify({'error': 'Share a thought first.'}), 400

    prompt = (
        VOICE_RULES
        + _liked_style_block()
        + "\n\nKeizzer's raw thought:\n\"\"\"\n" + thought + "\n\"\"\"\n\n"
        + "Turn this thought into publishable posts. Keep his core idea and any specific details he gave. Sharpen, don't sanitize.\n\n"
        + "Return ONLY valid JSON, no markdown fences, exactly this shape:\n"
        + '{"title": "short internal label for this idea", "angle": "1-2 sentences on why this angle works for his audience", '
        + '"seed": "1 sentence on how this quietly seeds demand for managed staffing without pitching", '
        + '"li_post": "full LinkedIn post with \\n\\n between paragraphs", '
        + '"x_posts": ["x post 1", "x post 2", "x post 3"]}'
    )

    try:
        result = _extract_json(llm_call(prompt, max_tokens=1500))
        result['id'] = 'gen-' + datetime.now().strftime('%H%M%S')
        result['archetype'] = 'generated'
        result['archetype_label'] = 'Your Idea'
        return jsonify(result)
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': 'Generation failed: ' + str(e)}), 500


if __name__ == '__main__':
    print('\n  MORE. Lead Intelligence')
    print('  Running at -> http://localhost:8080\n')
    app.run(debug=False, port=8080, host='0.0.0.0')
