from flask import Flask, jsonify, request, render_template
import json, re, os, subprocess, threading
from pathlib import Path
from collections import Counter
from datetime import datetime, date

TEMPLATE_DIR = Path(__file__).parent / 'templates'
app = Flask(__name__, template_folder=str(TEMPLATE_DIR))

PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / 'data'
VERCEL = os.environ.get('VERCEL', '') != ''


def load_leads():
    with open(DATA_DIR / 'leads.json') as f:
        return json.load(f)


def save_leads(leads):
    if VERCEL:
        return
    with open(DATA_DIR / 'leads.json', 'w') as f:
        json.dump(leads, f, indent=2, ensure_ascii=False)


def load_engagements():
    try:
        with open(DATA_DIR / 'engagement-log.json') as f:
            return json.load(f)
    except Exception:
        return []


def save_engagements(eng):
    if VERCEL:
        return
    with open(DATA_DIR / 'engagement-log.json', 'w') as f:
        json.dump(eng, f, indent=2, ensure_ascii=False)


def load_goals():
    goals_path = DATA_DIR / 'goals.json'
    try:
        with open(goals_path) as f:
            return json.load(f)
    except Exception:
        return {}


def save_goals(goals):
    if VERCEL:
        return
    with open(DATA_DIR / 'goals.json', 'w') as f:
        json.dump(goals, f, indent=2, ensure_ascii=False)


def clean_name(s):
    return re.sub(r'[‏​ ‎]', '', s or '').strip()


def load_manual_posts():
    try:
        with open(DATA_DIR / 'manual-posts.json') as f:
            return json.load(f)
    except Exception:
        return []


def save_manual_posts(posts):
    if VERCEL:
        return
    with open(DATA_DIR / 'manual-posts.json', 'w') as f:
        json.dump(posts, f, indent=2, ensure_ascii=False)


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
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PATCH, OPTIONS'
    return response


@app.route('/')
def index():
    return render_template('index.html')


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

    STATUS_ORDER = {'priority': 0, 'warm': 1, 'engaged': 2, 'following': 3, 'new': 4, 'skipped': 5}
    if sort_by == 'status':
        filtered.sort(key=lambda l: STATUS_ORDER.get(l.get('status', 'new'), 9))
    elif sort_by == 'name':
        filtered.sort(key=lambda l: clean_name(l.get('name', '')))
    elif sort_by == 'date':
        filtered.sort(key=lambda l: l.get('date_found', ''), reverse=True)
    elif sort_by == 'tier':
        filtered.sort(key=lambda l: l.get('tier') or 99)

    total = len(filtered)
    start = (page - 1) * per_page
    page_leads = filtered[start:start + per_page]

    for l in page_leads:
        l['name'] = clean_name(l.get('name', ''))

    return jsonify({
        'leads': page_leads,
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': max(1, (total + per_page - 1) // per_page),
    })


@app.route('/api/leads/sync-sheets', methods=['POST'])
def sync_leads_from_sheets():
    if VERCEL:
        return jsonify({'error': 'Local only'}), 403

    service_account_file = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE', '')
    if not service_account_file:
        return jsonify({'error': 'GOOGLE_SERVICE_ACCOUNT_FILE not set'}), 500

    try:
        import google.auth
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
    except ImportError:
        return jsonify({'error': 'google-auth packages not installed'}), 500

    try:
        sheets_config_path = PROJECT_ROOT / 'config' / 'sheets-config.json'
        with open(sheets_config_path) as f:
            sheets_config = json.load(f)
        spreadsheet_id = sheets_config.get('spreadsheet_id') or sheets_config.get('leads_spreadsheet_id', '')
    except Exception:
        return jsonify({'error': 'Could not read sheets-config.json'}), 500

    scopes = ['https://www.googleapis.com/auth/spreadsheets.readonly']
    creds = service_account.Credentials.from_service_account_file(service_account_file, scopes=scopes)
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
    name  = clean_name(raw_name)
    lead  = next((l for l in leads if clean_name(l.get('name', '')) == name), None)
    if not lead:
        return jsonify({'error': 'Not found'}), 404
    lead = dict(lead)
    lead['name'] = clean_name(lead.get('name', ''))
    engs = load_engagements()
    lead['engagements'] = [e for e in engs if clean_name(e.get('lead_name', '')) == name]
    return jsonify(lead)


@app.route('/api/leads/<path:raw_name>', methods=['PATCH'])
def update_lead(raw_name):
    leads = load_leads()
    name  = clean_name(raw_name)
    idx   = next((i for i, l in enumerate(leads) if clean_name(l.get('name', '')) == name), None)
    if idx is None:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    for field in ('status', 'notes', 'last_touch', 'linkedin_url', 'x_url'):
        if field in data:
            leads[idx][field] = data[field]
    save_leads(leads)
    result = dict(leads[idx])
    result['name'] = clean_name(result.get('name', ''))
    return jsonify(result)


@app.route('/api/leads/<path:raw_name>', methods=['OPTIONS'])
def lead_options(raw_name):
    return '', 204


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


@app.route('/api/engagements', methods=['POST'])
def add_engagement():
    engs = load_engagements()
    data = request.json or {}
    entry = {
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
    return jsonify(entry), 201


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

    # Content performance: most recent file from data/analytics/
    content_performance = None
    analytics_dir = DATA_DIR / 'analytics'
    if analytics_dir.exists():
        json_files = sorted(analytics_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
        if json_files:
            try:
                with open(json_files[0]) as f:
                    content_performance = json.load(f)
            except Exception:
                content_performance = None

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
    data = request.json or {}
    posts = load_manual_posts()
    entry = {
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
    }
    posts.append(entry)
    save_manual_posts(posts)
    return jsonify(entry), 201


@app.route('/api/leads', methods=['POST'])
def add_lead():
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
        'region':       data.get('region', ''),
        'source':       'manual',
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


@app.route('/api/goals', methods=['GET'])
def get_goals():
    return jsonify(load_goals())


@app.route('/api/goals', methods=['PATCH'])
def update_goals():
    goals = load_goals()
    data  = request.json or {}
    goals.update(data)
    save_goals(goals)
    return jsonify(goals)


@app.route('/api/goals/complete', methods=['POST'])
def complete_goal():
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
        'last_updated':  datetime.now().strftime('%Y-%m-%d'),
        'system_status': 'partial — daily intelligence system not yet running',
    })


SOCIAL_TOPIC_BANK = [
    # ── PAIN MIRROR ──────────────────────────────────────────────────────
    {
        "id": "pm1", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "The Interview Loop Nobody Ends",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "I've watched founders run 6-round interview processes for roles they needed filled 3 months ago. Not because they're indecisive. Because every round reveals a new concern nobody named upfront. The real problem isn't the candidate — it's the absence of a defined bar.",
        "angle": "Normalize the shared frustration of endless hiring loops without making founders feel blamed.",
        "seed": "A defined hiring bar = a system. That's what a managed staffing model provides before the first interview happens.",
        "industries": ["all"], "pain_tags": ["hiring struggles"],
    },
    {
        "id": "pm2", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "Urgent Hires Are Almost Always Wrong Hires",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "The ops hire made under pressure — because someone quit, or the team is drowning — is almost never the right ops hire. Urgency kills discernment. The candidate who 'seems fine' in a 45-minute call under pressure is rarely fine at month three.",
        "angle": "This is a felt truth for anyone who's made a reactive hire. Naming it positions you as someone who's been in the trenches.",
        "seed": "The fix is a pre-built talent bench, not faster interviewing. Sets up the idea of proactive pipeline before the pressure hits.",
        "industries": ["all"], "pain_tags": ["hiring struggles", "overhead costs"],
    },
    {
        "id": "pm3", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "Every Growing Company Breaks at the Same Place",
        "platform": "x", "platform_label": "X", "content_type": "post",
        "hook": "Every company breaks at the same place: ~15-40 employees. Revenue is up. Chaos is up faster. And the founder is doing three jobs they hired other people to do. It's not a people problem. It's a structure problem.",
        "angle": "Name the exact stage your ICP is in. When someone reads this and thinks 'that's us right now' — you've earned attention.",
        "seed": "Structure = ops layer. Plants the idea that a dedicated ops hire is the lever, not just working harder.",
        "industries": ["all"], "pain_tags": ["team scaling", "overhead costs"],
    },
    {
        "id": "pm4", "archetype": "pain_mirror", "archetype_label": "Pain Mirror",
        "title": "The 'Culture Fit' Filter That Keeps the Best Candidates Out",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "I've heard 'they just didn't feel like a culture fit' knock out technically excellent candidates more times than I can count. Sometimes that instinct is right. More often, 'culture fit' is a placeholder for 'I don't know what I actually need.' Specificity beats vibes.",
        "angle": "Challenges a rarely-examined hiring shortcut. Shows intellectual honesty about founder blind spots without being preachy.",
        "seed": "Specificity about what you need = a defined role profile — step one of how MORE. approaches every search.",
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
        "industries": ["all"], "pain_tags": ["overhead costs", "hiring struggles"],
    },
    {
        "id": "ins2", "archetype": "insight", "archetype_label": "Insight",
        "title": "Operators and Managers Are Different Hires. Make Them in the Right Order.",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Early-stage companies don't have an ops problem. They have a 'confusing an operator with a manager' problem. Operators run systems. Managers run people. Hire the operator first. Build the system. Then hire the manager to run the team within it. Flip the order and you hire a manager before there's anything to manage.",
        "angle": "A non-obvious distinction that makes founders rethink which hire they actually need next.",
        "seed": "MORE. places both operator and manager talent — but it starts with a diagnostic conversation about what you actually need.",
        "industries": ["DTC / Ecommerce", "Marketing Agencies", "SaaS", "Professional Services"], "pain_tags": ["hiring struggles", "team scaling"],
    },
    {
        "id": "ins3", "archetype": "insight", "archetype_label": "Insight",
        "title": "Remote Teams Don't Fail From Distance",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Remote teams don't fail because of time zones. They fail because nobody defined who owns what. I've watched 4-person remote teams outperform 30-person in-office teams — not because they're smarter, but because accountability was specific and visible. Distance doesn't create ambiguity. It amplifies the ambiguity that already exists.",
        "angle": "Reframes the most common objection to remote hiring. Shows you understand the real variable (ownership clarity, not location).",
        "seed": "A managed remote hire with clear role definition from day one is the product. 'We don't just find them, we set them up to succeed.'",
        "industries": ["all"], "pain_tags": ["remote ops", "hiring struggles"],
    },
    {
        "id": "ins4", "archetype": "insight", "archetype_label": "Insight",
        "title": "Why Your Best People Are Always 'Slammed'",
        "platform": "x", "platform_label": "X", "content_type": "post",
        "hook": "If your best people are always overwhelmed, it's almost never a workload problem. It's a delegation problem. Specifically: the roles below them don't exist yet, or they exist but the person in them doesn't have real authority. Great people stay slammed when hiring catches up to revenue but not to accountability.",
        "angle": "Pins a real felt experience to a structural cause. Makes leaders who care about their teams want to share this.",
        "seed": "The fix is building the accountability layer — which means hiring the right ops talent at the right level.",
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
        "industries": ["all"], "pain_tags": ["hiring struggles", "team scaling"],
    },
    {
        "id": "seed2", "archetype": "seed", "archetype_label": "Seed",
        "title": "The Operational Layer Nobody Builds",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Most growing companies invest in software to automate processes. Almost none invest in the operational layer that makes those tools actually work. The returns on a great ops hire — someone who owns the systems, not just uses them — almost always exceed the next SaaS tool on the wishlist.",
        "angle": "Positions ops talent as an under-appreciated, high-ROI lever that smart operators already know about.",
        "seed": "Directly surfaces the value of fractional ops staffing without naming it. A founder who agrees is already convinced of the category.",
        "industries": ["DTC / Ecommerce", "Marketing Agencies", "SaaS", "Finance / Accounting / CPA Firms"], "pain_tags": ["overhead costs", "team scaling"],
    },
    {
        "id": "seed3", "archetype": "seed", "archetype_label": "Seed",
        "title": "Geography Is Not the Decision",
        "platform": "x", "platform_label": "X", "content_type": "post",
        "hook": "The best founders I've seen aren't asking 'should we hire offshore?' They're asking: 'What's the best talent for this role, and where do they happen to live?' Geography isn't the decision — fit, role clarity, and support structure are. The geography question is just a shortcut for not having defined the role well enough yet.",
        "angle": "Reframe the offshore question away from cost and toward quality. Shows sophistication about what remote work actually requires.",
        "seed": "Fit + clarity + support structure is MORE.'s actual differentiator. Lets your ICP arrive at that conclusion independently.",
        "industries": ["all"], "pain_tags": ["remote ops", "overhead costs"],
    },
    {
        "id": "seed4", "archetype": "seed", "archetype_label": "Seed",
        "title": "The First Hire That Changes Everything",
        "platform": "linkedin", "platform_label": "LinkedIn", "content_type": "post",
        "hook": "Every founder who makes it past 20 people can usually point to one hire that changed everything. It's rarely the most impressive resume. It's usually someone who said 'I'll take that off your plate' — and meant it. Not just the work. The ownership. The accountability. The follow-through.",
        "angle": "Emotional, specific, and true. Invites founders to recall their own version of this moment and engage.",
        "seed": "What you're actually selling is the ability to hand something off and trust it. That's a human + system play. That's MORE.",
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


if __name__ == '__main__':
    print('\n  MORE. Lead Intelligence')
    print('  Running at -> http://localhost:8080\n')
    app.run(debug=False, port=8080, host='0.0.0.0')
