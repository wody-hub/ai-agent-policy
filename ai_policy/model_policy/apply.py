"""Install approved assignments on this machine, and roll them back.

A change is written only with the plan hash shown by the dry run. One plan covers the assignment file and the managed blocks in the global
instruction files, so both always describe the same models. Anything that changed in between stops the write. The repository is never edited."""
import copy
from datetime import datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets

from .. import assignments
from ..bundle import PolicyError
from ..routing import check_config, load_config, route
from . import guidance as guidance_mod
from .store import iso, precise

ALLOWED=('models', 'codex_model_families', 'roles', 'levels', 'task_routes', 'fallbacks', 'paseo_profiles', 'version', 'changelog')

def sha(data): return hashlib.sha256(data).hexdigest()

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

def _removed(old, new):
    errors=[]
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
    return errors

def validate(old, new, discovery=None, replace=False):
    """(errors, warnings) for new assignments. replace: a whole new set (first installation, import), so nothing has to be kept."""
    errors, warnings=[], []
    if replace: old={'models':{}, 'fallbacks':{}}
    errors+=_removed(old, new) if not replace else []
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
    for loop in ([] if replace else sorted(cycles(new['fallbacks'])-cycles(old['fallbacks']), key=sorted)):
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

def _blocked_by_rule(config, host, r):
    """The rules themselves refuse to launch: no independent reviewer, or a review that needs a write block only Claude's plan mode gives."""
    if r['action'].startswith('blocked_no_independent'): return True
    return 'claude' not in config['hosts'][host]['tools'] and 'review_write_block_requires_claude_plan' in json.dumps(r)

def route_check(config):
    """Every role, task type and non-final level must still route to a model on every host."""
    problems=[]
    for host in config['hosts']:
        for kwargs in [{'role':r} for r in config['roles']]+[{'task_type':t} for t in config['task_types']]:
            try: r=route(config, host=host, **kwargs)
            except PolicyError as e: problems.append('%s %s: %s'%(host, kwargs, e)); continue
            if r['model'] is None and not _blocked_by_rule(config, host, r): problems.append('%s %s: no model'%(host, kwargs))
    return problems

# -- plan / apply / rollback -----------------------------------------------------

def _bump(version):
    parts=version.split('.')
    parts[-1]=str(int(parts[-1])+1)
    return '.'.join(parts)

def table(config):
    """Who does what, for the person who approves it."""
    rows=[]
    for host in config['hosts']:
        for section in ('roles', 'levels'):
            for key, entry in config[section].items():
                alt=entry.get(host+'_alternatives') or []
                rows.append({'host':host, 'for':key if section=='roles' else 'LEVEL %s'%key, 'model':config['models'][entry[host][0]]['id'], 'effort':entry[host][1],
                             'alternatives':[' '.join(x for x in e if x) for e in alt]})
    return rows

def _read(path):
    if path.is_symlink(): raise PolicyError('assignments_symlink')
    try: return path.read_bytes()
    except FileNotFoundError: return None
    except OSError: raise PolicyError('assignments_unreadable')

def _sha(raw): return None if raw is None else sha(raw)

def build_plan(proposal, discovery=None, today=None, home=None, guidance=True):
    """(plan, assignment bytes before, after, guidance plans). Reads only."""
    path=assignments.assignments_path(home)
    raw=_read(path)
    old=load_config(path, own_rules=False) if raw is not None else None
    if 'base_sha256' in proposal and proposal['base_sha256']!=_sha(raw): raise PolicyError('policy_changed_since_proposal')
    reason=str(proposal.get('reason') or '').strip()
    rules=assignments.load_rules()
    whole='assignments' in proposal
    if whole:
        if 'base_sha256' not in proposal: raise PolicyError('proposal_base_required')
        local=copy.deepcopy(proposal['assignments'])
        new=check_config(assignments.merge(rules, local))
    else:
        if old is None: raise PolicyError(assignments.MISSING)
        new=apply_operations(old, proposal.get('operations'))
        if new!=old:
            if not reason: raise PolicyError('proposal_reason_required')
            new['version']=_bump(old['version'])
            new['changelog']=[{'version':new['version'], 'date':str(today or datetime.now().date()), 'change':reason}]+old.get('changelog', [])
        local=assignments.split(new, rules)
    errors, warnings=validate(old, new, discovery, replace=whole)
    after=raw if new==old else assignments.dumps(local).encode('utf-8')
    if not errors:
        try: loaded=check_config(assignments.merge(rules, json.loads(after)))
        except PolicyError as e: errors.append('the new assignments do not load: %s'%e)
        else: errors+=route_check(loaded)
    targets, problems=guidance_mod.plan(new, home) if guidance and not errors else ([], [])
    errors+=problems
    diff=''.join(difflib.unified_diff((raw or b'').decode('utf-8').splitlines(True), after.decode('utf-8').splitlines(True), 'current/assignments.json', 'proposed/assignments.json', n=1))
    plan={'schema':1, 'assignments_path':str(path), 'base_sha256':_sha(raw), 'after_sha256':sha(after), 'errors':errors, 'warnings':warnings,
          'changed':after!=raw or any(t['changes'] for t in targets), 'first_installation':raw is None, 'version':new['version'],
          'diff':diff, 'assignments':table(new), 'guidance':[guidance_mod.public(t) for t in targets]}
    if not whole: plan['operations']=proposal.get('operations')
    plan['plan_sha256']=sha(json.dumps([plan['base_sha256'], plan['after_sha256'], [[t['target'], t['before_sha256'], t['after_sha256']] for t in targets]]).encode())
    return plan, raw, after, targets

def _write(path, data, expected):
    """Atomic 0600 write of the assignment file if it still is what the plan saw; data None removes it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if data is None:
        if _sha(_read(path))!=expected: raise PolicyError('policy_changed_concurrently')
        path.unlink(); return
    tmp=path.parent/('.%s.%s.tmp'%(path.name, secrets.token_hex(6)))
    fd=os.open(tmp, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f: f.write(data); f.flush(); os.fsync(f.fileno())
        # Checked last, right before the swap. An editor writing in that instant cannot be locked out, so the window is kept minimal.
        if _sha(_read(path))!=expected: raise PolicyError('policy_changed_concurrently')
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

def _install(path, before, after, targets):
    """Write the assignments and every guidance file, prove they load, or put everything back."""
    done=[]
    try:
        if after!=before:
            done.append(lambda: _sha(_read(path))==_sha(before) or _write(path, before, _sha(after))); _write(path, after, _sha(before))
        if after is not None:
            problems=route_check(load_config(path, own_rules=False))
            if problems: raise PolicyError('verification_failed: '+problems[0])
        for t in targets:
            if t['before']==t['after']: continue
            done.append(lambda t=t: guidance_mod.put_back(t)); guidance_mod.write(t)     # registered first: a write can fail after it took effect
    except BaseException as error:
        stuck=[]
        for undo in reversed(done):
            try: undo()
            except (PolicyError, OSError) as e: stuck.append(str(e))
        if stuck: raise PolicyError('%s; not everything could be put back: %s'%(error, ', '.join(stuck)))
        raise

def apply(proposal, plan_sha256, store, discovery=None, research=None, today=None, home=None, guidance=True):
    with _Lock(store):
        plan, before, after, targets=build_plan(proposal, discovery, today, home, guidance)
        if plan['errors']: raise PolicyError('proposal_invalid: '+'; '.join(plan['errors'][:5]))
        if not plan['changed']: return dict(plan, applied=False)
        if plan_sha256!=plan['plan_sha256']: raise PolicyError('plan_hash_mismatch: run the dry run again and approve its plan_sha256')
        entry='history/%s-%s'%(precise(), plan['plan_sha256'][:8])
        meta={'schema':2, 'status':'applying', 'at':iso(), 'approval':{'plan_sha256':plan_sha256}, 'assignments_path':plan['assignments_path'], 'version':plan['version'],
              'base_sha256':plan['base_sha256'], 'after_sha256':plan['after_sha256'], 'reason':proposal.get('reason'), 'warnings':plan['warnings'],
              'guidance':[guidance_mod.public(t) for t in targets]}
        # Backup and record come first: an interrupted apply can still be rolled back.
        if before is not None: store.write(entry+'/before.json', before)
        store.write(entry+'/after.json', after)
        for t in targets:
            for name in ('before', 'after'):
                if t[name] is not None: store.write('%s/guidance-%s.%s'%(entry, t['host'], name), t[name])
        if discovery is not None: store.write_json(entry+'/environment.json', discovery)
        if research is not None: store.write_json(entry+'/research.json', research)
        store.write_json(entry+'/meta.json', meta)
        try: _install(Path(plan['assignments_path']), before, after, targets)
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

def _saved(store, base, name, expected):
    if expected is None: return None
    try: data=(store.root/base/name).read_bytes()
    except OSError: raise PolicyError('backup_damaged')
    if sha(data)!=expected: raise PolicyError('backup_damaged')
    return data

def rollback(store, entry=None, dry_run=False, home=None):
    """Undo the latest applied change (or a named one) if the assignments are still what it wrote. Text the user added around the managed
    blocks in the meantime is kept."""
    with _Lock(store):
        path=assignments.assignments_path(home)
        candidates=[m for m in history(store) if m['status'] in ('applied', 'applying') and m.get('assignments_path')==str(path)]
        if entry: candidates=[m for m in candidates if m['entry']==entry]
        if not candidates: raise PolicyError('nothing_to_roll_back')
        meta=candidates[-1]
        base='history/'+meta['entry']
        before=_saved(store, base, 'before.json', meta['base_sha256'])
        current=_read(path)
        if _sha(current) not in (meta['base_sha256'], meta['after_sha256']): raise PolicyError('policy_modified_after_apply')
        targets=[]
        for g in meta['guidance']:
            if g['before_sha256']==g['after_sha256']: continue     # this apply never wrote it
            saved, written=(_saved(store, base, 'guidance-%s.%s'%(g['host'], n), g[n+'_sha256']) for n in ('before', 'after'))
            targets.append(guidance_mod.undo(g, saved, written, home))
        # Assignments already back does not end it: an interrupted rollback may have left guidance behind.
        if current==before and all(t['before']==t['after'] for t in targets): raise PolicyError('already_at_previous_version')
        result={'entry':meta['entry'], 'restores_sha256':meta['base_sha256'], 'removes_assignments':before is None, 'guidance':[guidance_mod.public(t) for t in targets], 'rolled_back':not dry_run}
        if dry_run: return result
        _install(path, current, before, targets)
        store.write_json(base+'/meta.json', dict({k:v for k, v in meta.items() if k!='entry'}, status='rolled_back', rolled_back_at=iso()))
        return result
