"""Find installed agents, their versions, sign-in state and models. Read-only and offline apart from asking the local Paseo daemon.

Only named fields are taken from tool output: no tokens, keys, e-mail addresses, organization ids or host names are kept. No model is run."""
from datetime import timedelta
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess

from ..catalogs import claude_dir, newest_claude_cache, parse_time, read_json
from .store import iso, now

VERSION=re.compile(r'\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.]+)?')
MODEL_ID=re.compile(r'[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}')
OBSERVED_DAYS=30
PASEO_APP=Path('/Applications/Paseo.app')

class Environment:
    """Everything discovery touches, so tests can replace it."""
    def __init__(self, home=None, run=None, which=None, env=None):
        self.home=Path(home) if home is not None else None
        self.user_home=self.home or Path.home()
        self.env=os.environ if env is None else env
        self._run=run
        self.which=which or (lambda name: shutil.which(name, path=self.env.get('PATH')))

    def run(self, argv, timeout=20):
        """(exit code, stdout+stderr). A missing or hanging command is (None, '')."""
        if self._run is not None: return self._run(argv)
        try:
            p=subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError): return None, ''
        return p.returncode, (p.stdout+b'\n'+p.stderr).decode('utf-8', 'replace')[:2_000_000]

def _json_in(text):
    """The first JSON object or array printed, ignoring warnings around it."""
    decoder=json.JSONDecoder()
    for m in re.finditer(r'^\s*[\[{]', text or '', re.M):
        try: return decoder.raw_decode(text, m.end()-1)[0]
        except ValueError: continue
    return None

def _model_id(value): return value if isinstance(value, str) and MODEL_ID.fullmatch(value) else None

def _version(env, command):
    code, out=env.run([command, '--version'])
    m=VERSION.search(out) if code==0 else None
    return m.group(0) if m else None

def _auth(env, agent_id, command):
    """(status, billing): status AVAILABLE | AUTH_REQUIRED | UNVERIFIED, billing subscription | api | unknown."""
    if agent_id=='claude':
        code, out=env.run([command, 'auth', 'status'])
        data=_json_in(out)
        if not isinstance(data, dict): return 'UNVERIFIED', 'unknown'
        if data.get('loggedIn') is not True: return 'AUTH_REQUIRED', 'unknown'
        method=str(data.get('authMethod') or '')
        return 'AVAILABLE', 'subscription' if method=='claude.ai' else 'api' if 'key' in method.lower() or method=='console' else 'unknown'
    if agent_id=='codex':
        code, out=env.run([command, 'login', 'status'])
        low=out.lower()
        if 'not logged in' in low: return 'AUTH_REQUIRED', 'unknown'
        if code==0 and 'logged in' in low: return 'AVAILABLE', 'subscription' if 'chatgpt' in low else 'api' if 'api key' in low else 'unknown'
        return 'UNVERIFIED', 'unknown'
    return 'UNVERIFIED', 'unknown'

def _default_model(env, agent_id):
    """The configured default model (and effort), from the one setting each tool stores it in."""
    if agent_id=='claude':
        data=read_json(claude_dir(env.home)/'settings.json')
        data=data if isinstance(data, dict) else {}
        return {'model':_model_id(data.get('model')), 'effort':_model_id(data.get('effortLevel'))}
    if agent_id=='codex':
        custom=env.env.get('CODEX_HOME') if env.home is None else None
        path=(Path(custom) if custom else env.user_home/'.codex')/'config.toml'
        try:
            import tomllib
            data=tomllib.loads(path.read_text(encoding='utf-8'))
        except (ImportError, OSError, ValueError): return {'model':None, 'effort':None}
        return {'model':_model_id(data.get('model')), 'effort':_model_id(data.get('model_reasoning_effort'))}
    if agent_id=='gemini':
        data=read_json(env.user_home/'.gemini'/'settings.json')
        model=data.get('model') if isinstance(data, dict) else None
        return {'model':_model_id(model.get('name') if isinstance(model, dict) else model), 'effort':None}
    return {'model':None, 'effort':None}

def _claude_models(env):
    data, catalog=newest_claude_cache(env.home)
    if not catalog: return None, []
    detail={}
    if isinstance(data.get('catalog'), dict):
        for m in data['catalog']['config']['models']:
            if isinstance(m, dict) and isinstance(m.get('id'), str): detail[m['id']]=m
    out=[]
    for m in catalog['models']:
        d=detail.get(m['id'], {})
        runtime=d.get('runtime') if isinstance(d.get('runtime'), dict) else {}
        out.append({'id':m['id'], 'efforts':m['efforts'], 'superseded':d.get('section')=='overflow', 'listed':True,
                    'context_window':runtime.get('max_input_tokens'), 'max_output_tokens':runtime.get('max_output_tokens'),
                    'features':sorted(k for k, v in (d.get('capabilities') or {}).items() if v is True)})
    return catalog['fetched_at'], out

def _codex_models(env):
    custom=env.env.get('CODEX_HOME') if env.home is None else None
    data=read_json((Path(custom) if custom else env.user_home/'.codex')/'models_cache.json')
    if not isinstance(data, dict) or not isinstance(data.get('models'), list): return None, []
    out=[]
    for m in data['models']:
        if not isinstance(m, dict) or not _model_id(m.get('slug')): continue
        levels=m.get('supported_reasoning_levels') or []
        out.append({'id':m['slug'], 'efforts':[x['effort'] for x in levels if isinstance(x, dict) and isinstance(x.get('effort'), str)],
                    'default_effort':m.get('default_reasoning_level'), 'listed':m.get('visibility')=='list' and m.get('supported_in_api') is True,
                    'context_window':m.get('context_window'), 'max_output_tokens':None, 'superseded':False, 'features':[]})
    return data.get('fetched_at'), out

def _observed(env, agent_id):
    """Model ids that actually answered in this machine's session logs (last 30 days). Only ids and counts are read out."""
    custom=env.env.get('CODEX_HOME') if env.home is None else None
    root, pattern={'claude':(claude_dir(env.home)/'projects', '*.jsonl'),
                   'codex':((Path(custom) if custom else env.user_home/'.codex')/'sessions', 'rollout-*.jsonl')}.get(agent_id, (None, None))
    if root is None or not root.is_dir(): return None
    cutoff=(now()-timedelta(days=OBSERVED_DAYS)).timestamp()
    wanted=b'"type":"turn_context"' if agent_id=='codex' else b'"usage"'
    counts={}
    for path in root.rglob(pattern):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime<cutoff: continue
            with open(path, 'rb') as f:
                for line in f:
                    if wanted not in line and not (agent_id=='codex' and b'"turn_context"' in line): continue
                    try: d=json.loads(line)
                    except ValueError: continue
                    if not isinstance(d, dict): continue
                    if agent_id=='claude': holder=d.get('message') if d.get('type')=='assistant' else None
                    else: holder=d.get('payload') if d.get('type')=='turn_context' else None
                    model=_model_id(holder.get('model')) if isinstance(holder, dict) else None
                    if model: counts[model]=counts.get(model, 0)+1
        except OSError: continue
    return counts

def _paseo(env):
    out={'installed':False, 'cli_version':None, 'daemon_version':None, 'daemon':'UNAVAILABLE', 'desktop_version':None, 'providers':{}, 'models':{}}
    try: out['desktop_version']=str(plistlib.loads((PASEO_APP/'Contents'/'Info.plist').read_bytes()).get('CFBundleShortVersionString') or '') or None
    except (OSError, ValueError, plistlib.InvalidFileException): pass
    command=env.which('paseo')
    if not command: return out
    out.update(installed=True, cli_version=_version(env, command))
    code, text=env.run([command, 'daemon', 'status', '--json'])
    status=_json_in(text)
    if code==0 and isinstance(status, dict):
        out['daemon_version']=_model_id(status.get('daemonVersion'))
        out['daemon']='AVAILABLE' if status.get('connectedDaemon')=='reachable' else 'UNAVAILABLE'
    code, text=env.run([command, 'provider', 'ls', '--json'])
    providers=_json_in(text)
    if code!=0 or not isinstance(providers, list): return out
    out['daemon']='AVAILABLE'
    for p in providers:
        name=_model_id(p.get('provider')) if isinstance(p, dict) else None
        if not name: continue
        usable=p.get('status')=='available' and str(p.get('enabled')).lower() in ('enabled', 'true')
        out['providers'][name]='AVAILABLE' if usable else 'UNAVAILABLE'
        if not usable: continue
        code, text=env.run([command, 'provider', 'models', name, '--json', '--thinking'])
        models=_json_in(text)
        if code!=0 or not isinstance(models, list): continue
        out['models'][name]=[{'id':m['id'], 'efforts':[x for x in m.get('thinkingOptionIds') or () if isinstance(x, str)],
                              'superseded':'previous release' in str(m.get('description', '')).lower()}
                             for m in models if isinstance(m, dict) and _model_id(m.get('id'))]
    return out

def discover(registry, env=None, observe=True):
    env=env or Environment()
    paseo=_paseo(env)
    agents=[]
    for spec in registry.get('agents', ()):
        aid=spec['id']
        command=next((c for c in (env.which(n) for n in spec.get('commands', ())) if c), None)
        app=any(Path(a).exists() for a in spec.get('apps', ()))
        row={'id':aid, 'vendor':spec.get('vendor'), 'name':spec.get('name'), 'installed':bool(command or app), 'runnable':False, 'version':None,
             'status':'UNAVAILABLE', 'auth':'UNVERIFIED', 'billing':'unknown', 'api_key_env_present':any(env.env.get(k) for k in spec.get('api_key_env', ())),
             'default':{'model':None, 'effort':None}, 'catalog_fetched_at':None, 'models':[],
             'paseo_provider':paseo['providers'].get(spec.get('paseo_provider'), 'UNVERIFIED' if paseo['daemon']!='AVAILABLE' else 'UNSUPPORTED')}
        if command:
            row['version']=_version(env, command)
            row['runnable']=row['version'] is not None
            row['auth'], row['billing']=_auth(env, aid, command)
        if row['installed']:
            row['status']='AUTH_REQUIRED' if row['auth']=='AUTH_REQUIRED' else 'AVAILABLE' if row['runnable'] and row['auth']=='AVAILABLE' else 'INSTALLED'
            row['default']=_default_model(env, aid)
            kind=spec.get('catalog')
            if kind=='claude': row['catalog_fetched_at'], models=_claude_models(env)
            elif kind=='codex': row['catalog_fetched_at'], models=_codex_models(env)
            else: models=[]
            offered={m['id']:m for m in paseo['models'].get(spec.get('paseo_provider'), ())}
            if not models:
                models=[{'id':i, 'efforts':m['efforts'], 'superseded':m['superseded'], 'listed':True, 'context_window':None, 'max_output_tokens':None,
                         'features':[]} for i, m in offered.items()]
            observed=_observed(env, aid) if observe else None
            for m in models:
                if not m.pop('listed'): m['status']='UNSUPPORTED'
                elif row['status']=='AVAILABLE': m['status']='AVAILABLE'
                elif row['status']=='AUTH_REQUIRED': m['status']='AUTH_REQUIRED'
                else: m['status']='UNVERIFIED'
                m['paseo']=None if aid not in ('claude', 'codex') and not offered else (m['id'] in offered if offered else None)
                m['ran_recently']=None if observed is None else m['id'] in observed
            row['models']=models
            row['observed_models']=sorted(observed) if observed else []
        agents.append(row)
    keys=('ANTHROPIC_BASE_URL', 'OPENAI_BASE_URL')
    return {'schema':1, 'collected_at':iso(), 'agents':agents,
            'paseo':{k: v for k, v in paseo.items() if k!='models'},
            'paseo_models':paseo['models'], 'gateway_env_present':any(env.env.get(k) for k in keys),
            'not_checked':['session resume keeps the selected model', 'new session keeps the selected model', 'effort actually applied at runtime']}

def paseo_snapshot(discovery):
    """The routing gate's input, only when Paseo actually answered."""
    if not discovery['paseo_models']: return None
    return {'schema':1, 'fetched_at':discovery['collected_at'],
            'providers':{name: [{'id':m['id'], 'efforts':m['efforts']} for m in models] for name, models in discovery['paseo_models'].items()}}

def fingerprint(discovery):
    """What must change for research and reports to be redone: versions, sign-in state and the model lists."""
    out={'paseo':[discovery['paseo'].get(k) for k in ('cli_version', 'daemon_version', 'desktop_version', 'daemon')]}
    for a in discovery['agents']:
        out[a['id']]={'version':a['version'], 'status':a['status'], 'models':sorted(m['id'] for m in a['models'])}
    return out

def changes(before, after):
    """Human readable differences between two discoveries."""
    if not before: return ['first_scan']
    a, b=fingerprint(before), fingerprint(after)
    out=[]
    if a.get('paseo')!=b.get('paseo'): out.append('paseo_version_or_daemon_changed')
    for key in sorted((set(a)|set(b))-{'paseo'}):
        x, y=a.get(key) or {}, b.get(key) or {}
        if x.get('version')!=y.get('version'): out.append('%s_version_changed:%s->%s'%(key, x.get('version'), y.get('version')))
        if x.get('status')!=y.get('status'): out.append('%s_status_changed:%s->%s'%(key, x.get('status'), y.get('status')))
        out+=['model_added:'+m for m in sorted(set(y.get('models') or ())-set(x.get('models') or ()))]
        out+=['model_removed:'+m for m in sorted(set(x.get('models') or ())-set(y.get('models') or ()))]
    return out

def mismatch(requested, observed):
    """match | mismatch | UNVERIFIED for a requested model against the ids a run actually reported. A dated id matches its undated form."""
    if not requested or not observed: return 'UNVERIFIED'
    for model in observed:
        if model==requested or re.fullmatch(re.escape(requested)+r'-\d{8}', model): return 'match'
    return 'mismatch'

def verify_run(env, tool, model, effort=None):
    """One tiny real run that spends tokens. Callers must have the user's approval."""
    if tool!='claude' or not _model_id(model): return {'result':'UNVERIFIED', 'reason':'no_runtime_model_evidence_for_this_tool'}
    command=env.which('claude')
    if not command: return {'result':'UNVERIFIED', 'reason':'claude_not_installed'}
    argv=[command, '-p', 'Reply with OK only.', '--model', model, '--output-format', 'json', '--max-turns', '1']
    if effort: argv+=['--effort', effort]
    code, out=env.run(argv)
    data=_json_in(out)
    used=sorted(data.get('modelUsage', {})) if isinstance(data, dict) and isinstance(data.get('modelUsage'), dict) else []
    used=[m for m in used if _model_id(m)]
    return {'result':mismatch(model, used) if code==0 else 'UNVERIFIED', 'requested':model, 'observed':used, 'effort_applied':'UNVERIFIED',
            'reason':None if code==0 else 'run_failed'}
