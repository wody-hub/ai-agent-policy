"""Check and merge research files. The agent following the skill gathers facts from the web; this module only accepts
what carries a source, keeps what an incremental run did not look at again, and says what is stale."""
from datetime import date, datetime
import re

from ..bundle import PolicyError

SCHEMA=1
SECTIONS=('sources', 'models', 'pricing', 'subscriptions', 'benchmarks', 'reliability', 'changes', 'gaps')
KINDS={'official':1, 'pricing':2, 'release_notes':3, 'system_card':3, 'cli_docs':4, 'independent_benchmark':5,
       'agent_vendor_eval':6, 'github':7, 'community':8}
CONFIDENCE=('high', 'medium', 'low')
# A figure is measured (scored) or a bounded statement; community impressions never become numbers.
MEASURED_KINDS={'official', 'pricing', 'release_notes', 'system_card', 'cli_docs', 'independent_benchmark', 'agent_vendor_eval'}
RATINGS=('strong', 'adequate', 'weak', 'mixed', 'unknown')
EFFORTS=(None, 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent')
FRESH_DAYS={'pricing':14, 'models':14, 'subscriptions':30, 'benchmarks':30, 'reliability':45}
KEYS={'sources':('id',), 'models':('provider', 'model_id'), 'pricing':('model_id',), 'subscriptions':('provider', 'plan'),
      'benchmarks':('metric', 'model_id', 'effort', 'version', 'harness'), 'reliability':('model_id', 'effort', 'dimension'),
      'changes':('provider', 'model_id', 'change', 'date'), 'gaps':('item',)}
URL=re.compile(r'https?://[^\s]+')
EMAIL=re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}')
HOME_PATH=re.compile(r'(/Users/|/home/|[A-Za-z]:\\Users\\)[^/\\\s]+')
URL_CREDENTIAL=re.compile(r'https?://[^/\s]*@|[?&](token|access_token|api_key|apikey|key|secret|sig|signature|auth|password|session)=', re.I)
SECRET=re.compile(r'(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abp]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}|Bearer\s+[A-Za-z0-9._-]{20,})')

def _number(v): return isinstance(v, (int, float)) and not isinstance(v, bool)

def _day(v):
    try: return date.fromisoformat(str(v)[:10])
    except ValueError: return None

def empty(collected_at=None):
    out={'schema':SCHEMA, 'collected_at':collected_at}
    out.update({s:[] for s in SECTIONS})
    return out

def _strings(value):
    if isinstance(value, str): yield value
    elif isinstance(value, dict):
        for v in value.values(): yield from _strings(v)
    elif isinstance(value, list):
        for v in value: yield from _strings(v)

def validate(data):
    """List of problems; empty means the file can be used."""
    if not isinstance(data, dict) or data.get('schema')!=SCHEMA: return ['schema must be 1']
    errors=[]
    if _day(data.get('collected_at')) is None: errors.append('collected_at must be an ISO date or time')
    for section in SECTIONS:
        rows=data.get(section, [])
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows): errors.append('%s must be a list of objects'%section)
    if errors: return errors
    extra=set(data)-set(SECTIONS)-{'schema', 'collected_at'}
    if extra: errors.append('unknown sections: %s'%', '.join(sorted(map(str, extra))))
    text=list(_strings(data))
    if any(SECRET.search(s) or URL_CREDENTIAL.search(s) for s in text): errors.append('a value looks like a credential')
    if any(EMAIL.search(s) or HOME_PATH.search(s) for s in text): errors.append('a value contains an e-mail address or a local path')
    kinds={}
    for i, s in enumerate(data.get('sources', [])):
        where='sources[%d]'%i
        sid=s.get('id')
        if not isinstance(sid, str) or not sid or sid in kinds: errors.append(where+': id missing or duplicated'); continue
        kinds[sid]=s.get('kind')
        if not isinstance(s.get('url'), str) or not URL.fullmatch(s['url']): errors.append(where+': url must be http(s)')
        if s.get('kind') not in KINDS: errors.append(where+': unknown kind')
        if _day(s.get('accessed')) is None: errors.append(where+': accessed date required')
    def cited(where, row):
        refs=row.get('sources') or ([row['source']] if row.get('source') else [])
        if not isinstance(refs, list) or not refs or any(r not in kinds for r in refs):
            errors.append(where+': needs source ids listed in sources'); return []
        return refs
    for section in ('models', 'pricing', 'subscriptions', 'changes'):
        for i, row in enumerate(data.get(section, [])):
            where='%s[%d]'%(section, i)
            cited(where, row)
            if section in ('models', 'pricing') and not isinstance(row.get('model_id'), str): errors.append(where+': model_id required')
    for i, row in enumerate(data.get('pricing', [])):
        for key in ('input', 'output', 'cache_read', 'cache_write'):
            if row.get(key) is not None and not (_number(row[key]) and row[key]>=0): errors.append('pricing[%d]: %s must be a number or null'%(i, key))
    for i, row in enumerate(data.get('benchmarks', [])):
        where='benchmarks[%d]'%i
        refs=cited(where, row)
        if not isinstance(row.get('metric'), str) or not isinstance(row.get('model_id'), str): errors.append(where+': metric and model_id required')
        if row.get('effort') not in EFFORTS: errors.append(where+': unknown effort')
        if not _number(row.get('value')): errors.append(where+': value must be a number (leave unmeasured items out)')
        if row.get('confidence') not in CONFIDENCE: errors.append(where+': confidence must be high, medium or low')
        if not row.get('version'): errors.append(where+': metric version required')
        if refs and not any(kinds[r] in MEASURED_KINDS for r in refs): errors.append(where+': community sources cannot carry a score')
    for i, row in enumerate(data.get('reliability', [])):
        where='reliability[%d]'%i
        cited(where, row)
        if row.get('rating') not in RATINGS: errors.append(where+': rating must be one of %s'%'/'.join(RATINGS))
        if row.get('confidence') not in CONFIDENCE: errors.append(where+': confidence must be high, medium or low')
        if not isinstance(row.get('model_id'), str) or not isinstance(row.get('dimension'), str): errors.append(where+': model_id and dimension required')
    return errors

def require(data):
    errors=validate(data)
    if errors: raise PolicyError('research_invalid: '+'; '.join(errors[:8]))
    return data

def combine(parts):
    """Several research files (official, evaluation, ...) as one. Source ids are renamed apart when two files reuse one."""
    out=empty()
    seen={}
    for n, part in enumerate(parts):
        rename={}
        for s in part.get('sources', []):
            sid=s['id']
            if sid in seen and seen[sid].get('url')!=s.get('url'): rename[sid]='%s~%d'%(sid, n)
            new=dict(s, id=rename.get(sid, sid))
            if new['id'] not in seen: seen[new['id']]=new; out['sources'].append(new)
        for section in SECTIONS[1:]:
            for row in part.get(section, []):
                row=dict(row)
                if row.get('sources'): row['sources']=[rename.get(r, r) for r in row['sources']]
                if row.get('source'): row['source']=rename.get(row['source'], row['source'])
                out[section].append(row)
        stamps=[x for x in (out['collected_at'], part.get('collected_at')) if x]
        out['collected_at']=max(stamps) if stamps else None
    return out

def _key(section, row): return tuple(str(row.get(k)) for k in KEYS[section])

def merge(previous, update, full=False):
    """Newer rows replace older ones with the same key; an incremental update keeps the rest with the date it was checked."""
    day=str(update.get('collected_at'))[:10]
    out=empty(update.get('collected_at'))
    base=None if full else previous
    for section in SECTIONS:
        rows={}
        if base:
            for row in base.get(section, []):
                if section!='gaps': rows[_key(section, row)]=dict(row, checked_at=row.get('checked_at') or str(base.get('collected_at'))[:10])
                elif not update.get('gaps'): rows[_key(section, row)]=row
        for row in update.get(section, []):
            rows[_key(section, row)]=dict(row) if section in ('gaps', 'sources') else dict(row, checked_at=row.get('checked_at') or day)
        out[section]=list(rows.values())
    used={r for s in SECTIONS[1:] for row in out[s] for r in (row.get('sources') or []) if isinstance(r, str)}|{row.get('source') for s in SECTIONS[1:] for row in out[s]}
    out['sources']=[s for s in out['sources'] if s['id'] in used or s['id'] in {x.get('id') for x in update.get('sources', [])}]
    return out

def differences(before, after):
    """What the newest research changed: new models, price changes, deprecations, changed scores."""
    before=before or empty()
    out=[]
    old={_key('models', m):m for m in before['models']}
    for m in after['models']:
        prev=old.get(_key('models', m))
        if prev is None: out.append({'type':'new_model', 'model_id':m['model_id']})
        elif prev.get('status')!=m.get('status'): out.append({'type':'status_changed', 'model_id':m['model_id'], 'from':prev.get('status'), 'to':m.get('status')})
    prices={_key('pricing', p):p for p in before['pricing']}
    for p in after['pricing']:
        prev=prices.get(_key('pricing', p))
        changed=[k for k in ('input', 'output', 'cache_read', 'cache_write') if prev is not None and prev.get(k)!=p.get(k)]
        if changed: out.append({'type':'price_changed', 'model_id':p['model_id'], 'fields':changed})
    scores={_key('benchmarks', b):b for b in before['benchmarks']}
    for b in after['benchmarks']:
        prev=scores.get(_key('benchmarks', b))
        if prev is not None and prev.get('value')!=b.get('value'):
            out.append({'type':'score_changed', 'model_id':b['model_id'], 'metric':b['metric'], 'from':prev.get('value'), 'to':b.get('value')})
    return out

def status(data, today=None):
    """Which sections have to be looked up again."""
    today=today or datetime.now().date()
    if not data: return {'last_researched':None, 'stale_sections':list(FRESH_DAYS), 'missing':True}
    stale=[]
    for section, days in FRESH_DAYS.items():
        dates=[_day(r.get('checked_at') or data.get('collected_at')) for r in data.get(section, [])]
        dates=[d for d in dates if d]
        if not dates or (today-max(dates)).days>days: stale.append(section)
    return {'last_researched':str(data.get('collected_at'))[:10], 'stale_sections':stale, 'missing':False}
