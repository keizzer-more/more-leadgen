from flask import Flask, jsonify, request, render_template
import json, re, os
from pathlib import Path
from collections import Counter
from datetime import datetime

TEMPLATE_DIR = Path(__file__).parent / 'templates'
app = Flask(__name__, template_folder=str(TEMPLATE_DIR))

PROJECT_ROOT = Path(__file__).parent.parent
DATA_DIR = PROJECT_ROOT / 'data'
VERCEL = os.environ.get('VERCEL', '') != ''  # read-only on Vercel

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

def clean_name(s):
    return re.sub(r'[‏​‎ ]', '', s or '').strip()

def load_topics():
    try:
        with open(DATA_DIR / 'topic-suggestions.json') as f:
            return json.load(f)
    except Exception:
        return {}

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/leads')
def get_leads():
    leads = load_leads()
    status   = request.args.get('status', '')
    industry = request.args.get('industry', '')
    tier     = request.args.get('tier', '')
    q        = request.args.get('q', '').lower()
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
    if q:
        filtered = [l for l in filtered if q in (clean_name(l.get('name','')) + ' ' + (l.get('company','') or '')).lower()]

    STATUS_ORDER = {'priority':0,'warm':1,'engaged':2,'following':3,'new':4,'skipped':5}
    if sort_by == 'status':
        filtered.sort(key=lambda l: STATUS_ORDER.get(l.get('status','new'), 9))
    elif sort_by == 'name':
        filtered.sort(key=lambda l: clean_name(l.get('name','')))
    elif sort_by == 'date':
        filtered.sort(key=lambda l: l.get('date_found',''), reverse=True)
    elif sort_by == 'tier':
        filtered.sort(key=lambda l: l.get('tier') or 99)

    total = len(filtered)
    start = (page - 1) * per_page
    page_leads = filtered[start:start + per_page]

    # Clean names in output
    for l in page_leads:
        l['name'] = clean_name(l.get('name',''))

    return jsonify({
        'leads': page_leads,
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': max(1, (total + per_page - 1) // per_page),
    })

@app.route('/api/leads/<path:raw_name>', methods=['GET'])
def get_lead(raw_name):
    leads = load_leads()
    name  = clean_name(raw_name)
    lead  = next((l for l in leads if clean_name(l.get('name','')) == name), None)
    if not lead:
        return jsonify({'error': 'Not found'}), 404
    lead = dict(lead)
    lead['name'] = clean_name(lead.get('name',''))
    engs = load_engagements()
    lead['engagements'] = [e for e in engs if clean_name(e.get('lead_name','')) == name]
    return jsonify(lead)

@app.route('/api/leads/<path:raw_name>', methods=['PATCH'])
def update_lead(raw_name):
    leads = load_leads()
    name  = clean_name(raw_name)
    idx   = next((i for i, l in enumerate(leads) if clean_name(l.get('name','')) == name), None)
    if idx is None:
        return jsonify({'error': 'Not found'}), 404
    data = request.json or {}
    for field in ('status', 'notes', 'last_touch'):
        if field in data:
            leads[idx][field] = data[field]
    save_leads(leads)
    result = dict(leads[idx])
    result['name'] = clean_name(result.get('name',''))
    return jsonify(result)

@app.route('/api/engagements', methods=['GET'])
def get_engagements():
    engs = load_engagements()
    action_type = request.args.get('action_type', '')
    if action_type and action_type != 'all':
        engs = [e for e in engs if e.get('action_type') == action_type]
    engs = sorted(engs, key=lambda e: e.get('date',''), reverse=True)
    return jsonify(engs)

@app.route('/api/engagements', methods=['POST'])
def add_engagement():
    engs = load_engagements()
    data = request.json or {}
    entry = {
        'date': data.get('date', datetime.now().strftime('%Y-%m-%d')),
        'lead_name': data.get('lead_name',''),
        'platform': data.get('platform','linkedin'),
        'action_type': data.get('action_type','note'),
        'post_url': data.get('post_url',''),
        'copy_used': data.get('copy_used',''),
        'status': data.get('status','completed'),
        'executed': data.get('executed', True),
        'lead_response': data.get('lead_response',''),
    }
    engs.append(entry)
    save_engagements(engs)
    return jsonify(entry), 201

@app.route('/api/analytics')
def get_analytics():
    leads = load_leads()
    engs  = load_engagements()

    status_counts   = Counter(l.get('status','unknown') for l in leads)
    industry_counts = Counter(l.get('industry','Unknown') for l in leads if l.get('industry'))
    tier_counts     = Counter(l.get('tier') for l in leads)
    source_counts   = Counter(l.get('source','unknown') for l in leads)
    date_counts     = Counter(l.get('date_found','') for l in leads if l.get('date_found'))

    priority_leads       = [l for l in leads if l.get('status') == 'priority']
    priority_by_industry = Counter(l.get('industry','Unknown') for l in priority_leads)

    eng_by_type = Counter(e.get('action_type') for e in engs)
    eng_by_date = Counter(e.get('date') for e in engs if e.get('date'))
    recent      = sorted(engs, key=lambda e: e.get('date',''), reverse=True)[:15]
    for r in recent:
        r['lead_name'] = clean_name(r.get('lead_name',''))

    return jsonify({
        'totals': {
            'total':            len(leads),
            'priority':         status_counts.get('priority',0),
            'new':              status_counts.get('new',0),
            'engaged':          status_counts.get('engaged',0),
            'warm':             status_counts.get('warm',0),
            'converted':        status_counts.get('converted',0),
            'following':        status_counts.get('following',0),
            'skipped':          status_counts.get('skipped',0),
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

@app.route('/api/topics')
def get_topics():
    return jsonify(load_topics())

@app.route('/api/intel')
def get_intel():
    leads = load_leads()
    engs  = load_engagements()
    all_notes = ' '.join((l.get('notes','') or '') for l in leads).lower()
    industry_counts = Counter(l.get('industry','Unknown') for l in leads if l.get('industry'))
    priority_leads  = [l for l in leads if l.get('status') == 'priority']
    priority_by_ind = Counter(l.get('industry','Unknown') for l in priority_leads)

    def kw(words):
        return sum(all_notes.count(w) for w in words)

    return jsonify({
        'industry_opportunity': {
            'lead_volume_by_industry': dict(industry_counts.most_common(8)),
            'priority_focus': dict(priority_by_ind.most_common()),
            'hiring_signal_count': kw(['hiring','recruit','talent','headcount','growing team','building team']),
            'scaling_signal_count': kw(['scaling','growing','scale','growth','expand']),
            'tier1_count': len([l for l in leads if l.get('tier') == 1]),
        },
        'icp_psychology': {
            'hiring_pain_mentions': kw(['hard to find','can\'t find','bad hire','wrong hire','took too long','turnover']),
            'cost_concern_mentions': kw(['expensive','overhead','burn rate','full-time','contractor','cost']),
            'remote_mentions': kw(['remote','distributed','offshore','outsource','virtual','async']),
            'ai_transition_mentions': kw(['ai','automation','replace','efficiency','productivity']),
        },
        'data_coverage': {
            'leads_with_notes': len([l for l in leads if l.get('notes')]),
            'leads_with_linkedin': len([l for l in leads if l.get('linkedin_url')]),
            'leads_with_x': len([l for l in leads if l.get('x_url') or l.get('x_handle')]),
            'total_engagements': len(engs),
        },
        'last_updated': datetime.now().strftime('%Y-%m-%d'),
        'system_status': 'partial — daily intelligence system not yet running',
    })

if __name__ == '__main__':
    print('\n  MORE. Lead Intelligence')
    print('  Running at → http://localhost:8080\n')
    app.run(debug=False, port=8080, host='0.0.0.0')
