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


if __name__ == '__main__':
    print('\n  MORE. Lead Intelligence')
    print('  Running at -> http://localhost:8080\n')
    app.run(debug=False, port=8080, host='0.0.0.0')
