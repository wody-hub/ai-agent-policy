"""Local model catalogs, user pins and the resolution change log.

Offline only: nothing here calls the network, Paseo or a provider CLI. Routing reads files that the tools (Codex, Claude Code) or a
model-policy scan already wrote, so it stays fast."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets

CATALOG_MAX_AGE=timedelta(days=30)
SNAPSHOT_MAX_AGE=timedelta(days=7)
MAX_BYTES=8*1024*1024
# claude-<family>-<n>[-<n>...]; dated ids (8-digit part), "[1m]" variants, bare aliases and anything else do not parse.
CLAUDE_ID=re.compile(r'claude-([a-z]+)((?:-\d{1,3})+)')
CODEX_ID=re.compile(r'gpt-(\d+(?:\.\d+)*)-([a-z0-9]+)')

def claude_version(model_id):
    """(family, version tuple) of an exact Claude model id, else None."""
    m=CLAUDE_ID.fullmatch(model_id) if isinstance(model_id, str) else None
    return (m.group(1), tuple(int(x) for x in m.group(2).split('-')[1:])) if m else None

def codex_version(model_id):
    m=CODEX_ID.fullmatch(model_id) if isinstance(model_id, str) else None
    return (m.group(2), tuple(int(x) for x in m.group(1).split('.'))) if m else None

def model_family(tool, model_id):
    v=claude_version(model_id) if tool=='claude' else codex_version(model_id)
    return v[0] if v else None

def _home(home): return Path(home) if home is not None else Path.home()

def state_dir(home=None):
    """Per-user research, discovery and history data; never inside a repository. An explicit home ignores XDG_STATE_HOME."""
    xdg=os.environ.get('XDG_STATE_HOME')
    base=Path(xdg) if home is None and xdg and os.path.isabs(xdg) else _home(home)/'.local'/'state'
    return base/'ai-policy'/'model-policy'

def pins_path(home=None): return _home(home)/'.config'/'ai-agent-policy'/'model-policy'/'pins.json'

def snapshot_path(home=None): return state_dir(home)/'paseo-models.json'

def read_json(path):
    """Parsed JSON of a bounded regular file, else None."""
    try:
        p=Path(path)
        if not p.is_file() or p.stat().st_size>MAX_BYTES: return None
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError): return None

def parse_time(value):
    try:
        t=datetime.fromisoformat(value.replace('Z', '+00:00'))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (AttributeError, TypeError, ValueError): return None

def is_fresh(value, max_age):
    t=parse_time(value)
    if t is None: return False
    age=datetime.now(timezone.utc)-t.astimezone(timezone.utc)
    return timedelta(minutes=-5)<=age<=max_age

def _efforts(item):
    thinking=item.get('thinking')
    if isinstance(thinking, dict):
        options=thinking.get('effort_options')
        if isinstance(options, list): return [o['id'] for o in options if isinstance(o, dict) and isinstance(o.get('id'), str)]
        return []
    value=item.get('efforts')
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else None

def _claude_catalog(data):
    """Normalize Claude Code's own catalog cache, or an already normalized {fetched_at, models}."""
    if not isinstance(data, dict): return None
    if isinstance(data.get('catalog'), dict):
        ms=data.get('fetchedAt')
        config=data['catalog'].get('config')
        models=config.get('models') if isinstance(config, dict) else None
        if isinstance(ms, bool) or not isinstance(ms, (int, float)): return None
        try: fetched=datetime.fromtimestamp(ms/1000, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError): return None
    else: fetched, models=data.get('fetched_at'), data.get('models')
    if not isinstance(models, list): return None
    out=[{'id':m['id'], 'efforts':_efforts(m)} for m in models if isinstance(m, dict) and isinstance(m.get('id'), str)]
    return {'fetched_at':fetched, 'models':out}

def claude_dir(home=None):
    env=os.environ.get('CLAUDE_CONFIG_DIR')
    return Path(env) if env and home is None else _home(home)/'.claude'

def newest_claude_cache(home=None):
    """(raw data, normalized catalog) of Claude Code's newest installed model cache. The file name carries account ids and is never reported."""
    try: files=sorted((claude_dir(home)/'cache'/'model-catalog').glob('*-cc.json'))[:64]
    except OSError: return None, None
    found=[(data, _claude_catalog(data)) for data in map(read_json, files)]
    found=[x for x in found if x[1] and parse_time(x[1]['fetched_at'])]
    return max(found, key=lambda x: parse_time(x[1]['fetched_at'])) if found else (None, None)

def load_claude_catalog(path=None, home=None):
    return _claude_catalog(read_json(path)) if path is not None else newest_claude_cache(home)[1]

def load_paseo_snapshot(path=None, home=None):
    """Paseo model list written by `model-policy scan`: {schema, fetched_at, providers: {claude: [{id, efforts}], codex: [...]}}."""
    data=read_json(path if path is not None else snapshot_path(home))
    if not isinstance(data, dict) or data.get('schema')!=1 or not isinstance(data.get('providers'), dict): return None
    return data

def snapshot_ids(snapshot, tool):
    """Ids Paseo offered for a tool in a fresh snapshot, else None (unknown, so it never blocks)."""
    if not snapshot or not is_fresh(snapshot.get('fetched_at'), SNAPSHOT_MAX_AGE): return None
    items=snapshot['providers'].get(tool)
    if not isinstance(items, list): return None
    ids={x['id'] for x in items if isinstance(x, dict) and isinstance(x.get('id'), str)}
    return ids or None

def load_pins(path=None, home=None):
    """(pins, error). An absent file is no pins; a broken one is reported so that automatic resolution can stop."""
    p=Path(path) if path is not None else pins_path(home)
    try: p.lstat()
    except FileNotFoundError: return {}, None
    except OSError: return {}, 'pins_invalid'
    data=read_json(p)
    if not isinstance(data, dict) or data.get('schema')!=1: return {}, 'pins_invalid'
    models=data.get('models', {})
    routes=data.get('routes', [])
    task_routes=data.get('task_routes', [])
    if not isinstance(models, dict) or any(not isinstance(v, str) or not v for v in models.values()): return {}, 'pins_invalid'
    if any(not isinstance(x, list) or any(not isinstance(i, str) for i in x) for x in (routes, task_routes)): return {}, 'pins_invalid'
    return {'models':dict(models), 'routes':list(routes), 'task_routes':list(task_routes)}, None

def record_resolutions(rows, directory=None, now=None):
    """Remember what each alias resolved to and append a line when it changes. Best effort: routing never fails because of this.
    rows: [(key, written_id, resolved_id, resolution)]. Returns the changes written."""
    directory=Path(directory) if directory is not None else state_dir()
    path=directory/'resolution.json'
    try:
        data=read_json(path)
        last=data if isinstance(data, dict) else {}
        changes=[]
        for key, written, resolved, resolution in rows:
            before=last.get(key, written)
            if before!=resolved:
                changes.append({'at':(now or datetime.now(timezone.utc)).strftime('%Y-%m-%dT%H:%M:%SZ'), 'key':key, 'from':before, 'to':resolved,
                                'written':written, 'resolution':resolution})
        if not changes: return []
        last.update({key: resolved for key, _, resolved, _ in rows})
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(directory/'resolution-changes.jsonl', os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_NOFOLLOW, 0o600), 'a') as f:
            f.write(''.join(json.dumps(c, sort_keys=True)+'\n' for c in changes))
        tmp=directory/('.resolution.%s.tmp'%secrets.token_hex(6))
        with os.fdopen(os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600), 'w') as f: f.write(json.dumps(last, sort_keys=True))
        os.replace(tmp, path)
        return changes
    except OSError: return []
