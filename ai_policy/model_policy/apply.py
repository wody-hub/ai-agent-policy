"""Apply approved changes to the canonical routing policy, and roll them back.

A change is applied only with the plan hash shown by the dry run. Only model selection and assignment can change. The file keeps its hand
formatting: just the changed values are rewritten. Anything that changed in between stops the write."""
import copy
from datetime import datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from ..bundle import PolicyError
from ..routing import load_config, route
from .store import iso, stamp

POLICY='policy/model-routing.json'
ALLOWED=('models', 'codex_model_families', 'roles', 'levels', 'task_routes', 'fallbacks', 'paseo_profiles', 'version', 'changelog')

def sha(data): return hashlib.sha256(data).hexdigest()

def policy_path(repo): return Path(repo)/POLICY

# -- format preserving JSON edit -------------------------------------------------

_decoder=json.JSONDecoder()

def _skip(text, i):
    while text[i] in ' \t\r\n': i+=1
    return i

def _members(text, start):
    """{key: (value start, value end)} of the object at start, and the position of its closing brace."""
    i=_skip(text, start)
    if text[i]!='{': raise PolicyError('edit_path_not_object')
    i=_skip(text, i+1); out={}
    while text[i]!='}':
        key, i=_decoder.raw_decode(text, i)
        i=_skip(text, i)
        if text[i]!=':': raise PolicyError('edit_parse_failed')
        value=_skip(text, i+1)
        _, i=_decoder.raw_decode(text, value)
        out[key]=(value, i)
        i=_skip(text, i)
        if text[i]==',': i=_skip(text, i+1)
    return out, i

def _span(text, path):
    start=_skip(text, 0)
    for key in path:
        members, _=_members(text, start)
        start=members[key][0]
    return start

def _dump(value): return json.dumps(value, ensure_ascii=False)

def _rewrite(text, path, old, new):
    """Replace the smallest changed values under path; unchanged text stays byte for byte."""
    if old==new: return text
    if isinstance(old, dict) and isinstance(new, dict) and set(old)<=set(new):
        for key in old: text=_rewrite(text, path+[key], old[key], new[key])
        for key in [k for k in new if k not in old]:
            members, close=_members(text, _span(text, path))
            end=max((e for _, e in members.values()), default=None)
            addition='%s: %s'%(_dump(key), _dump(new[key]))
            if end is None: text=text[:close]+addition+text[close:]
            else:
                start=_span(text, path)
                if '\n' in text[start:close]:
                    first=min(v for v, _ in members.values())
                    line=text.rfind('\n', 0, first)+1
                    joiner=',\n'+re.match(r'[ \t]*', text[line:]).group(0)
                else: joiner=', '
                text=text[:end]+joiner+addition+text[end:]
        return text
    start=_span(text, path)
    _, end=_decoder.raw_decode(text, start)
    return text[:start]+_dump(new)+text[end:]

def edit(text, old, new):
    for key in old:
        if key=='changelog': continue
        text=_rewrite(text, [key], old[key], new[key])
    added=new['changelog'][:len(new['changelog'])-len(old['changelog'])]
    if added:
        start=_span(text, ['changelog'])
        i=_skip(text, start+1)
        indent=text[text.rfind('\n', 0, i)+1:i]
        text=text[:i]+''.join(_dump(entry)+',\n'+indent for entry in added)+text[i:]
    if json.loads(text)!=new: raise PolicyError('edit_result_mismatch')
    return text

# -- operations ------------------------------------------------------------------

def _need(op, *keys):
    missing=[k for k in keys if k not in op]
    if missing: raise PolicyError('operation_missing_%s'%missing[0])

def _family(model):
    return (model.get('claude_family'), r'claude-%s-\d[0-9a-z\[\]-]*') if model['tool']=='claude' else (model.get('codex_family'), r'gpt-\d+(?:\.\d+)*-%s')

def apply_operations(config, operations):
    new=copy.deepcopy(config)
    if not isinstance(operations, list) or not operations: raise PolicyError('no_operations')
    for op in operations:
        if not isinstance(op, dict): raise PolicyError('invalid_operation')
        kind=op.get('op')
        if kind in ('set_model_id', 'set_fallbacks', 'set_model_enabled', 'set_model_efforts'):
            _need(op, 'alias')
            if op['alias'] not in new['models']: raise PolicyError('unknown_model_alias: %s'%op['alias'])
            model=new['models'][op['alias']]
        if kind=='set_model_id':
            _need(op, 'id')
            family, pattern=_family(model)
            if not family or not re.fullmatch(pattern%re.escape(family), str(op['id'])): raise PolicyError('unsupported_model_id: %s'%op['id'])
            if model.get('codex_family'): new['codex_model_families'][family]=op['id']
            model['id']=op['id']
        elif kind=='set_model_enabled':
            _need(op, 'enabled'); model['enabled']=bool(op['enabled'])
        elif kind=='set_model_efforts':
            _need(op, 'efforts'); model['efforts']=list(op['efforts'])
        elif kind=='set_fallbacks':
            _need(op, 'fallbacks'); new['fallbacks'][op['alias']]=list(op['fallbacks'])
        elif kind=='add_model':
            _need(op, 'alias', 'model')
            if op['alias'] in new['models']: raise PolicyError('model_alias_exists')
            new['models'][op['alias']]=dict(op['model'])
        elif kind in ('set_level', 'set_role'):
            section='levels' if kind=='set_level' else 'roles'
            selector='level' if kind=='set_level' else 'role'
            _need(op, selector, 'host', 'entry')
            key=str(op[selector])
            if key not in new[section] or op['host'] not in new['hosts'] or op['host'] not in new[section][key]:
                raise PolicyError('unknown_%s_or_host'%selector)
            new[section][key][op['host']]=list(op['entry'])
            if 'alternatives' in op:
                alt=new['hosts'][op['host']].get('alternatives_key', op['host']+'_alternatives')
                new[section][key][alt]=[list(e) for e in op['alternatives']]
        elif kind=='set_task_route':
            _need(op, 'task_type', 'entries')
            if op['task_type'] not in new['task_types']: raise PolicyError('unknown_task_type')
            if not op['entries']: raise PolicyError('empty_task_route')
            new['task_routes'][op['task_type']]=[list(e) for e in op['entries']]
        elif kind=='set_profile_expect':
            _need(op, 'profile', 'expect')
            if op['profile'] not in new.get('paseo_profiles', {}) or 'expect' not in new['paseo_profiles'][op['profile']]: raise PolicyError('unknown_profile_expect')
            new['paseo_profiles'][op['profile']]['expect']=list(op['expect'])
        else: raise PolicyError('unknown_operation: %s'%kind)
    return new

# -- validation ------------------------------------------------------------------

def _entries(config):
    for section in ('roles', 'levels'):
        for key, block in config[section].items():
            for host in config['hosts']:
                if isinstance(block.get(host), list): yield '%s.%s.%s'%(section, key, host), block[host]
                for e in block.get(host+'_alternatives', ()): yield '%s.%s.%s_alternatives'%(section, key, host), e
            for e in (block.get('lateral') or {}).values(): yield '%s.%s.lateral'%(section, key), e
    for task, entries in config.get('task_routes', {}).items():
        for e in entries: yield 'task_routes.'+task, e

def cycles(fallbacks):
    """Every distinct fallback cycle as a frozenset of aliases."""
    found=set()
    def walk(node, path):
        for nxt in fallbacks.get(node, ()):
            if nxt in path: found.add(frozenset(path[path.index(nxt):]))
            elif len(path)<12: walk(nxt, path+[nxt])
    for start in fallbacks: walk(start, [start])
    return found

def validate(old, new, discovery=None):
    """(errors, warnings) for a changed policy."""
    errors, warnings=[], []
    changed=[k for k in set(old)|set(new) if old.get(k)!=new.get(k)]
    outside=sorted(k for k in changed if k not in ALLOWED)
    if outside: errors.append('change outside model selection: %s'%', '.join(outside))
    for name, spec in new.get('paseo_profiles', {}).items():
        before=old.get('paseo_profiles', {}).get(name)
        if before is None or {k:v for k, v in spec.items() if k!='expect'}!={k:v for k, v in before.items() if k!='expect'}:
            errors.append('paseo profile %s: only expect can change'%name)
    for section in ('roles', 'levels', 'task_routes', 'fallbacks', 'models'):
        missing=sorted(set(old.get(section, {}))-set(new.get(section, {})))
        if missing: errors.append('%s removed: %s'%(section, ', '.join(missing)))
    for where, entry in _entries(new):
        alias, effort=(list(entry)+[None])[:2]
        model=new['models'].get(alias)
        if model is None: errors.append('%s: unknown model %s'%(where, alias))
        elif not model.get('enabled'): errors.append('%s: model %s is disabled'%(where, alias))
        elif effort is not None and effort not in model['efforts']: errors.append('%s: %s does not support effort %s'%(where, alias, effort))
    for alias, targets in new['fallbacks'].items():
        if alias in targets: errors.append('fallbacks.%s falls back to itself'%alias)
        for t in targets:
            if t not in new['models']: errors.append('fallbacks.%s: unknown model %s'%(alias, t))
    # Mutual pairs that already exist are intentional (the router visits each model once); only new loops are refused.
    for loop in sorted(cycles(new['fallbacks'])-cycles(old['fallbacks']), key=sorted):
        errors.append('new fallback cycle: %s'%' <-> '.join(sorted(loop)))
    available={}
    for agent in (discovery or {}).get('agents', ()):
        for m in agent['models']: available[(agent['id'], m['id'])]=m
    for alias, model in new['models'].items():
        before=old['models'].get(alias)
        if before==model: continue
        row=available.get((model['tool'], model['id']))
        if before is None or before['id']!=model['id']:
            if discovery is None: warnings.append('%s: %s was not checked on this machine'%(alias, model['id']))
            elif row is None or row['status']!='AVAILABLE': errors.append('%s: %s is not available on this machine'%(alias, model['id']))
        if row and row['efforts']:
            extra=sorted(set(model['efforts'])-set(row['efforts']))
            if extra and (before is None or set(extra)-set(before['efforts'])): errors.append('%s: unsupported effort %s'%(alias, ', '.join(extra)))
    return errors, warnings

def _load_text(text):
    fd, name=tempfile.mkstemp(suffix='.json')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f: f.write(text)
        return load_config(name)
    finally: os.unlink(name)

def route_check(config):
    """Every role, task type and non-final level must still route to a model on every host."""
    problems=[]
    for host in config['hosts']:
        for kwargs in [{'role':r} for r in config['roles']]+[{'task_type':t} for t in config['task_types']]:
            try: r=route(config, host=host, **kwargs)
            except PolicyError as e: problems.append('%s %s: %s'%(host, kwargs, e)); continue
            if r['model'] is None and not r['action'].startswith('blocked_no_independent'): problems.append('%s %s: no model'%(host, kwargs))
    return problems

# -- plan / apply / rollback -----------------------------------------------------

def _bump(version):
    parts=version.split('.')
    parts[-1]=str(int(parts[-1])+1)
    return '.'.join(parts)

def build_plan(repo, proposal, discovery=None, today=None):
    path=policy_path(repo)
    if path.is_symlink() or not path.is_file(): raise PolicyError('policy_not_found')
    raw=path.read_bytes()
    text=raw.decode('utf-8')
    old=load_config(path)
    base=proposal.get('base_sha256')
    if base and base!=sha(raw): raise PolicyError('policy_changed_since_proposal')
    new=apply_operations(old, proposal.get('operations'))
    if new!=old:
        reason=str(proposal.get('reason') or '').strip()
        if not reason: raise PolicyError('proposal_reason_required')
        new['version']=_bump(old['version'])
        new['changelog']=[{'version':new['version'], 'date':str(today or datetime.now().date()), 'change':reason}]+old['changelog']
    errors, warnings=validate(old, new, discovery)
    after=text
    if not errors and new!=old:
        after=edit(text, old, new)
        try: loaded=_load_text(after)
        except PolicyError as e: errors.append('the changed policy does not load: %s'%e)
        else: errors+=route_check(loaded)
    diff=''.join(difflib.unified_diff(text.splitlines(True), after.splitlines(True), 'current/'+POLICY, 'proposed/'+POLICY, n=1))
    plan={'schema':1, 'policy_path':str(path), 'base_sha256':sha(raw), 'after_sha256':sha(after.encode('utf-8')), 'errors':errors,
          'warnings':warnings, 'changed':new!=old, 'diff':diff, 'version':new['version'], 'operations':proposal.get('operations')}
    plan['plan_sha256']=sha(json.dumps([plan['base_sha256'], plan['after_sha256']]).encode())
    return plan, raw, after.encode('utf-8')

def _replace(path, data, expected=None):
    mode=os.stat(path).st_mode & 0o777
    tmp=path.parent/('.%s.%s.tmp'%(path.name, secrets.token_hex(6)))
    fd=os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), mode); f.write(data); f.flush(); os.fsync(f.fileno())
        # Checked last, right before the swap. An editor writing in that instant cannot be locked out, so the window is kept minimal.
        if expected is not None and sha(path.read_bytes())!=expected: raise PolicyError('policy_changed_concurrently')
        os.replace(tmp, path); tmp=None
    finally:
        if tmp is not None:
            try: os.unlink(tmp)
            except OSError: pass

class _Lock:
    def __init__(self, store): self.path=store.directory()/'apply.lock'
    def __enter__(self):
        try: os.close(os.open(self.path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600))
        except FileExistsError: raise PolicyError('apply_in_progress: remove %s if no other run is active'%self.path)
    def __exit__(self, *exc):
        try: os.unlink(self.path)
        except OSError: pass

def _write_checked(path, expected_sha, data, restore):
    """Replace only if the file still has the expected content, then prove it loads; otherwise put the old bytes back."""
    if sha(path.read_bytes())!=expected_sha: raise PolicyError('policy_changed_concurrently')
    _replace(path, data, expected_sha)
    try:
        if path.read_bytes()!=data: raise PolicyError('write_verification_failed')
        problems=route_check(load_config(path))
        if problems: raise PolicyError('verification_failed: '+problems[0])
    except Exception:
        if path.read_bytes()==data: _replace(path, restore)
        raise

def apply(repo, proposal, plan_sha256, store, discovery=None, research=None, today=None):
    with _Lock(store):
        plan, before, after=build_plan(repo, proposal, discovery, today)
        if plan['errors']: raise PolicyError('proposal_invalid: '+'; '.join(plan['errors'][:5]))
        if not plan['changed']: return dict(plan, applied=False)
        if plan_sha256!=plan['plan_sha256']: raise PolicyError('plan_hash_mismatch: run the dry run again and approve its plan_sha256')
        entry='history/%s-%s'%(stamp(), plan['plan_sha256'][:8])
        meta={'schema':1, 'status':'applying', 'at':iso(), 'approval':{'plan_sha256':plan_sha256}, 'repo':str(repo), 'version':plan['version'],
              'base_sha256':plan['base_sha256'], 'after_sha256':plan['after_sha256'], 'proposal':proposal, 'warnings':plan['warnings']}
        # Backup and record come first: an interrupted apply can still be rolled back.
        store.write(entry+'/before.json', before); store.write(entry+'/after.json', after)
        if discovery is not None: store.write_json(entry+'/environment.json', discovery)
        if research is not None: store.write_json(entry+'/research.json', research)
        store.write_json(entry+'/meta.json', meta)
        try: _write_checked(policy_path(repo), plan['base_sha256'], after, before)
        except Exception as e:
            store.write_json(entry+'/meta.json', dict(meta, status='failed', error=type(e).__name__+': '+str(e)[:200]))
            raise
        store.write_json(entry+'/meta.json', dict(meta, status='applied'))
        return dict(plan, applied=True, history=entry)

def history(store):
    out=[]
    try: names=sorted(p.name for p in (store.root/'history').iterdir())
    except OSError: return []
    for name in names:
        meta=store.read('history/%s/meta.json'%name)
        if meta: out.append(dict(meta, entry=name))
    return out

def rollback(repo, store, entry=None, dry_run=False):
    """Undo the latest applied change (or a named one) if nobody has edited the policy since."""
    with _Lock(store):
        candidates=[m for m in history(store) if m['status'] in ('applied', 'applying') and Path(m['repo'])==Path(repo)]
        if entry: candidates=[m for m in candidates if m['entry']==entry]
        if not candidates: raise PolicyError('nothing_to_roll_back')
        meta=candidates[-1]
        base='history/'+meta['entry']
        before=(store.root/base/'before.json').read_bytes()
        if sha(before)!=meta['base_sha256']: raise PolicyError('backup_damaged')
        path=policy_path(repo)
        current=sha(path.read_bytes())
        if current==meta['base_sha256']: raise PolicyError('already_at_previous_version')
        if current!=meta['after_sha256']: raise PolicyError('policy_modified_after_apply: edit it by hand or revert the commit')
        result={'entry':meta['entry'], 'restores_sha256':meta['base_sha256'], 'rolled_back':not dry_run}
        if dry_run: return result
        _write_checked(path, meta['after_sha256'], before, path.read_bytes())
        store.write_json(base+'/meta.json', dict({k:v for k, v in meta.items() if k!='entry'}, status='rolled_back', rolled_back_at=iso()))
        return result
