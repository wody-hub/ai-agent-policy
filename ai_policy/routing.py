"""Config-driven model routing: pick model/effort by task level, failures and availability."""
import argparse
import json
import os
from pathlib import Path
import re

from . import assignments
from .bundle import PolicyError
from .catalogs import (CATALOG_MAX_AGE, claude_version, is_fresh, load_claude_catalog, load_paseo_snapshot, load_pins, model_family,
                       record_resolutions, snapshot_ids)

REQUIRED=('models','codex_model_families','hosts','roles','levels','task_types','escalation','fallbacks','limits')
PRESERVE={'retry','escalate','handoff_to_lead','blocked_no_available_model','blocked_no_independent_reviewer','retry_same_model_preserve_state'}

def _bad():
    raise PolicyError('routing_config_invalid')

def _pick(config, entry):
    try: alias, effort=entry
    except (TypeError, ValueError): _bad()
    m=config['models'].get(alias) if isinstance(alias, str) else None
    if m is None or not (effort is None or effort in m.get('efforts', ())): _bad()

FAMILIES=('claude','codex')

def _families(value, error):
    if value is None: return set()
    items=[value] if isinstance(value, str) else value
    try: items=list(items)
    except TypeError: raise PolicyError(error)
    if any(x not in FAMILIES+('both',) for x in items): raise PolicyError(error)
    return set(FAMILIES) if 'both' in items else set(items)

def load_config(path=None, own_rules=None):
    """The repository's rules joined with this machine's assignments. A file named by the caller may carry its own rules and is then read as
    it is; the machine's assignment file may not, or a local edit could loosen limits and review rules."""
    try: data=assignments.read(path or assignments.assignments_path())
    except FileNotFoundError: raise PolicyError(assignments.MISSING if path is None else 'routing_config_invalid')
    complete=assignments.is_complete(data)
    if complete and not (path is not None if own_rules is None else own_rules): raise PolicyError(assignments.CARRIES_RULES)
    return check_config(data if complete else assignments.merge(assignments.load_rules(), data))

def check_config(c):
    if not isinstance(c, dict) or c.get('schema')!=1 or any(not isinstance(c.get(k), dict) for k in REQUIRED): _bad()
    for m in c['models'].values():
        if not isinstance(m, dict) or not all(k in m for k in ('tool','id','tier','efforts','enabled')): _bad()
        family=m.get('codex_family')
        if family is not None and (m['tool']!='codex' or not isinstance(family, str) or not re.fullmatch(r'[a-z0-9]+', family) or c['codex_model_families'].get(family)!=m['id']): _bad()
        cfamily=m.get('claude_family')
        if cfamily is not None and (m['tool']!='claude' or (claude_version(m['id']) or (None,))[0]!=cfamily): _bad()
        if not isinstance(m.get('version_pin', False), bool): _bad()
    if any(not isinstance(k, str) or not re.fullmatch(r'[a-z0-9]+', k) or not isinstance(v, str) or not v for k,v in c['codex_model_families'].items()): _bad()
    hosts=c['hosts']
    for group in ('levels','roles'):
        for entry in c[group].values():
            if not isinstance(entry, dict): _bad()
            if group=='roles' and entry.get('level') not in (1,2,3,4): _bad()
            for h in hosts:
                if h not in entry: _bad()
                _pick(c, entry[h])
    for group in ('levels','roles'):
        for e in c[group].values():
            for key in ('orca_alternatives','paseo_alternatives'):
                alts=e.get(key, ())
                if not isinstance(alts, (list, tuple)): _bad()
                for e2 in alts: _pick(c, e2)
    for name, h in hosts.items():
        if not isinstance(h, dict) or not isinstance(h.get('tools'), list): _bad()
        ot=h.get('orchestrator_tools')
        if ot is not None and (not isinstance(ot, list) or not set(ot)<=set(h['tools'])): _bad()
    for e in c['levels'].values():
        lateral=e.get('lateral', {})
        if not isinstance(lateral, dict): _bad()
        for h, e2 in lateral.items():
            if h not in hosts: _bad()
            _pick(c, e2)
            if c['models'][e2[0]]['tier'] in c['limits'].get('premium_tiers', ()) or c['models'][e2[0]]['tool'] not in hosts[h]['tools']: _bad()
    _validate_paseo(c)
    _validate_cross_family_review(c)
    route_keys = {'orca_task_routes'} | {h['task_routes_key'] for h in hosts.values() if h.get('task_routes_key') is not None}
    if any(not isinstance(k, str) or not k for k in route_keys): _bad()
    for route_key in route_keys:
        task_routes = c.get(route_key, {})
        if not isinstance(task_routes, dict): _bad()
        if any(h.get('task_routes_key') == route_key for h in hosts.values()) and route_key not in c: _bad()
        for key, entries in task_routes.items():
            if key not in c['task_types'] or not isinstance(entries, list) or not entries: _bad()
            for entry in entries:
                _pick(c, entry)
                if c['models'][entry[0]]['tier'] in c['limits'].get('premium_tiers', ()): _bad()
    if not set(c['levels'])<={'1','2','3','4','5'} or '4' not in c['levels']: _bad()
    if any(t not in (1,2,3,4) for t in c['task_types'].values()): _bad()
    for a, fb in c['fallbacks'].items():
        if a not in c['models'] or any(x not in c['models'] for x in fb): _bad()
    if any(k not in c['escalation'] for k in ('reasoning_failures_before_escalation','counted_failure_kinds','immediate_failure_kinds','non_model_failure_kinds','handoff_fields')): _bad()
    return c

PROFILE_KEYS={'role','level','task_types','expect','description','provisional','mode_id'}
PROFILE_SELECTORS=('role','level','task_types')

def _entries(c, *entries):
    return {tuple(e) for e in entries if isinstance(e, (list, tuple))}

def _level_candidates(c, level):
    lv=c['levels'].get(str(level), {})
    return _entries(c, lv.get('paseo'), lv.get('lateral', {}).get('paseo'), *lv.get('paseo_alternatives', ()))

def _profile_candidates(c, spec):
    """(alias, effort) pairs a profile's selector can produce on the Paseo host."""
    if 'role' in spec:
        r=c['roles'][spec['role']]
        return _entries(c, r.get('paseo'), *r.get('paseo_alternatives', ()))
    if 'level' in spec: return _level_candidates(c, spec['level'])
    return None   # task_types: per type, see _validate_paseo

def _validate_paseo(c):
    """Optional Paseo blocks: managed profiles (paseo_profiles) and review mode."""
    profiles=c.get('paseo_profiles', {})
    if not isinstance(profiles, dict): _bad()
    if profiles and 'paseo' not in c['hosts']: _bad()
    paseo=c['hosts'].get('paseo', {})
    for name, spec in profiles.items():
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', name) or not isinstance(spec, dict) or not set(spec)<=PROFILE_KEYS: _bad()
        selectors=[k for k in PROFILE_SELECTORS if k in spec]
        if len(selectors)>1: _bad()
        if 'description' in spec and (not isinstance(spec['description'], str) or not spec['description']): _bad()
        if not isinstance(spec.get('provisional', False), bool): _bad()
        if 'mode_id' in spec and (not isinstance(spec['mode_id'], str) or not re.fullmatch(r'[a-z0-9-]+', spec['mode_id'])): _bad()
        if 'role' in spec and spec['role'] not in c['roles']: _bad()
        if 'level' in spec and (isinstance(spec['level'], bool) or not isinstance(spec['level'], int) or str(spec['level']) not in c['levels']): _bad()
        if 'task_types' in spec and (not isinstance(spec['task_types'], list) or not spec['task_types'] or any(t not in c['task_types'] for t in spec['task_types'])): _bad()
        if not selectors and not (spec.get('provisional') is True and 'expect' in spec): _bad()
        if 'task_types' in spec and 'expect' not in spec: _bad()
        if 'expect' in spec:
            _pick(c, spec['expect'])
            want=tuple(spec['expect'])
            if 'task_types' in spec:
                for t in spec['task_types']:
                    routes=c.get(paseo.get('task_routes_key') or 'orca_task_routes', {}).get(t, ())
                    if want not in _entries(c, *routes)|_level_candidates(c, c['task_types'][t]): _bad()
            elif selectors and want not in _profile_candidates(c, spec): _bad()
        alias, effort=_profile_target(c, spec)
        if 'role' in spec and c['roles'][spec['role']].get('orchestrator') is True and c['models'][alias]['tool'] not in paseo.get('orchestrator_tools', paseo.get('tools', ())): _bad()
    review=c.get('review_mode')
    if review is not None:
        if not isinstance(review, dict): _bad()
        for key in ('task_types','write_block_required_task_types'):
            if not isinstance(review.get(key, []), list) or any(t not in c['task_types'] for t in review.get(key, [])): _bad()
        if not set(review.get('write_block_required_task_types', []))<=set(review.get('task_types', [])): _bad()
        # Every tool the Paseo host can use needs a review mode; a missing entry would leave that reviewer unchecked.
        for tool in set(paseo.get('tools', ()))|{t for t in ('claude','codex') if t in review}:
            if tool not in review or not isinstance(review[tool], dict) or not isinstance(review[tool].get('modeId'), str) or not review[tool]['modeId']: _bad()

def _profile_target(c, spec):
    """(alias, effort) a profile asks for: expect, else the selector's paseo entry. Validated specs only."""
    if 'expect' in spec: return tuple(spec['expect'])
    entry=c['roles'][spec['role']]['paseo'] if 'role' in spec else c['levels'][str(spec['level'])]['paseo']
    return tuple(entry)

def paseo_profile_spec(config, profile_id, resolve=None):
    """Derived Paseo profile fields for a managed profile. model is an exact id: resolve(alias, effort) when given, else the written id."""
    spec=config['paseo_profiles'][profile_id]
    alias, effort=_profile_target(config, spec)
    m=config['models'][alias]
    mode=spec.get('mode_id')
    if mode is None:
        rm=config.get('review_mode') or {}
        types=spec.get('task_types')
        mode=rm[m['tool']]['modeId'] if types and set(types)<=set(rm.get('task_types', ())) and m['tool'] in rm else config['hosts']['paseo'].get('default_mode_id', 'auto')
    return {'provider':m['tool'],'model':resolve(alias, effort) if resolve else m['id'],'modeId':mode,'thinkingOptionId':effort,'notes':spec.get('description'),'provisional':bool(spec.get('provisional', False))}

def _validate_cross_family_review(c):
    """cross_family_review (independence) and review_mode (write-block) must cover the same review task types."""
    cfr, rm=c.get('cross_family_review'), c.get('review_mode')
    if cfr is None and rm is None: return
    if not isinstance(cfr, dict) or not isinstance(rm, dict): _bad()
    types, blocking=cfr.get('task_types', ()), cfr.get('blocking_types', ())
    if not isinstance(types, list) or not isinstance(blocking, list) or not set(blocking)<=set(types)<=set(c['task_types']): _bad()
    if set(types)!=set(rm.get('task_types', ())): _bad()

def _catalog_id(model, catalog):
    family=model.get('codex_family')
    if not family: return None
    if isinstance(catalog, dict):
        if not is_fresh(catalog.get('fetched_at'), CATALOG_MAX_AGE): return None
        catalog=catalog.get('models')
    if not isinstance(catalog, list): return None
    pattern=re.compile(r'^gpt-(\d+(?:\.\d+)*?)-'+re.escape(family)+r'$')
    candidates=[]
    for item in catalog:
        if not isinstance(item, dict) or item.get('visibility')!='list' or item.get('supported_in_api') is not True: continue
        slug=item.get('slug')
        match=pattern.fullmatch(slug) if isinstance(slug, str) else None
        if match:
            candidates.append((tuple(int(part) for part in match.group(1).split('.')), slug))
    return max(candidates)[1] if candidates else None

def load_codex_model_catalog(path=None):
    """Read Codex's installed model cache without fetching or updating it."""
    root=Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    p=Path(path) if path else root/'models_cache.json'
    try:
        if p.stat().st_size > 8*1024*1024: return None
        data=json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError): return None
    models=data.get('models') if isinstance(data, dict) else None
    return {'fetched_at':data.get('fetched_at'),'models':models} if isinstance(models, list) else None

def _claude_id(model, catalog, effort, offered):
    """Newest id of the model's own Claude family that the catalog lists with the route effort and, when known, that Paseo offers.
    Never below the written id. (id or None, note)."""
    family=model['claude_family']
    if not is_fresh((catalog or {}).get('fetched_at'), CATALOG_MAX_AGE): return None, None
    floor=claude_version(model['id'])[1]
    found={}
    for item in catalog.get('models') or ():
        v=claude_version(item.get('id')) if isinstance(item, dict) else None
        efforts=item.get('efforts') if v else None
        if v and v[0]==family and v[1]>=floor and (effort is None or efforts is None or effort in efforts): found[v[1]]=item['id']
    if not found: return None, None
    newest=found[max(found)]
    if offered is None or newest in offered: return newest, None
    supported=[v for v, i in found.items() if i in offered]
    return (found[max(supported)] if supported else None), 'paseo_support_pending:'+newest

def _resolved_model(model, catalog, *, effort=None, claude_catalog=None, offered=None, pin=None, pins_error=None):
    """(model id, resolution, note). Order: user pin, policy version_pin, same-family catalog, written id.
    claude_catalog None means Claude resolution was not requested (the written id stays 'pinned'); {} means requested but unavailable."""
    if pin is not None: return pin, 'user_pin', None
    auto=model.get('codex_family') or (model.get('claude_family') and claude_catalog is not None)
    if not auto or model.get('version_pin'): return model['id'], 'pinned', None
    if pins_error: return model['id'], 'pinned_fallback', pins_error
    if model.get('codex_family'):
        selected=_catalog_id(model, catalog)
        if selected: return selected, 'codex_catalog', None
        return model['id'], 'pinned_fallback', None
    selected, note=_claude_id(model, claude_catalog, effort, offered)
    if selected: return selected, 'claude_catalog', note
    return model['id'], 'pinned_fallback', note

def _user_pin(config, alias, pins):
    """(pinned id or None, error). A pin stays inside the alias's own family: it chooses a version, never another model role."""
    pin=((pins or {}).get('models') or {}).get(alias)
    if pin is None: return None, None
    m=config['models'].get(alias, {})
    family=m.get('claude_family') or m.get('codex_family') or model_family(m.get('tool'), m.get('id'))
    if family is None or model_family(m.get('tool'), pin)!=family: return None, 'pins_invalid'
    return pin, None

def resolve_codex_family(config, family, *, model_catalog=None, effort=None, pins=None, pins_error=None):
    """Resolve a project-selected Codex family to its current exact model id."""
    pinned=config['codex_model_families'].get(family)
    if pinned is None: raise PolicyError('unknown_model_family')
    if effort is not None and effort not in ('low','medium','high','xhigh','max','ultra'): raise PolicyError('unknown_effort')
    pin, error=_user_pin({'models':{family:{'tool':'codex','id':pinned,'codex_family':family}}}, family, pins)
    model=dict({'id':pinned,'codex_family':family}, version_pin=bool(config['models'].get(family, {}).get('version_pin')))
    model_id, resolution, note=_resolved_model(model, model_catalog, pin=pin, pins_error=pins_error or error)
    return {'schema':1,'action':'run','alias':family,'tool':'codex','agent':'codex','model':model_id,'model_resolution':resolution,'effort':effort,
            'reasons':['model_resolution:'+resolution]+([note] if note else []),
            'orca_worker_args':['--agent','codex','--model',model_id]+(['--effort',effort] if effort else [])}

def _usable(config, host, alias, available, model_id, orchestrator=False):
    m=config['models'][alias]
    tools=config['hosts'][host]['tools']
    if orchestrator and 'orchestrator_tools' in config['hosts'][host]: tools=config['hosts'][host]['orchestrator_tools']
    return bool(m['enabled']) and m['tool'] in tools and (available is None or alias in available or model_id in available)

def _host_keys(config, host):
    """Per-host keys for alternative lists and task routes; Orca keeps its original keys implicitly."""
    h=config['hosts'][host]
    return (h.get('alternatives_key', 'orca_alternatives' if host=='orca' else None),
            h.get('task_routes_key', 'orca_task_routes' if host=='orca' else None))

def _paseo_start_config(config, tool, model_id, effort, review=None):
    """create_agent starting configuration. Profiles have no API parameter, so the Owner copies these fields."""
    settings={'modeId': config['hosts']['paseo'].get('default_mode_id', 'auto')}
    if effort: settings['thinkingOptionId']=effort
    if review is not None:
        settings['modeId']=review['modeId']
        if review.get('features'): settings['features']=dict(review['features'])
    return {'provider': tool+'/'+model_id, 'settings': settings}

def _paseo_review(config, task_type, tool):
    rm=config.get('review_mode')
    if not rm or task_type not in rm.get('task_types', ()) or tool not in rm: return None
    out=dict(rm[tool]); out['tool']=tool
    out['write_block_required']=task_type in rm.get('write_block_required_task_types', ())
    return out

def _write_block_needed(config, task_type):
    rm=config.get('review_mode')
    return bool(rm) and task_type in rm.get('write_block_required_task_types', ())

def _paseo_profile(config, role, level, task_type, effort, model_id, mode_id, resolve=None):
    """Managed, non-provisional profile whose derived start values equal the routed ones (model id, mode, thinking); otherwise None."""
    for name, spec in config.get('paseo_profiles', {}).items():
        if spec.get('provisional'): continue
        if 'task_types' in spec: hit=task_type in spec['task_types']
        elif 'role' in spec: hit=level is None and role==spec['role']
        elif 'level' in spec: hit=level is not None and level==spec['level']
        else: hit=False
        if not hit: continue
        d=paseo_profile_spec(config, name, resolve)
        if (d['model'], d['modeId'], d['thinkingOptionId'])==(model_id, mode_id, effort): return name
    return None

def _effort(m, want):
    ef=m['efforts']
    if not ef: return None
    if want in ef: return want
    return 'medium' if 'medium' in ef else ef[len(ef)//2]

def model_resolver(config, *, model_catalog=None, claude_catalog=None, paseo_snapshot=None, pins=None, pins_error=None):
    """resolve(alias, effort) -> (model id, resolution, note) with the same order routing uses."""
    offered=snapshot_ids(paseo_snapshot, 'claude')
    def resolve(alias, effort):
        pin, error=_user_pin(config, alias, pins)
        return _resolved_model(config['models'][alias], model_catalog, effort=effort, claude_catalog=claude_catalog, offered=offered,
                               pin=pin, pins_error=pins_error or error)
    return resolve

def route(config, *, host, level=None, task_type=None, role=None, failures=0, failure_kind=None, available=None, resolved=False, model_catalog=None,
          failed_family=None, failed_models=(), implementer_family=None, claude_catalog=None, paseo_snapshot=None, pins=None, pins_error=None):
    """LEVEL 5 (exceptional tier) is reachable only by escalation from LEVEL 4, never as a starting level."""
    if host not in config['hosts']: raise PolicyError('unknown_host')
    if (role is not None)==(task_type is not None or level is not None): raise PolicyError('invalid_selector')
    esc, high_risk, reasons=config['escalation'], False, []
    resolve=model_resolver(config, model_catalog=model_catalog, claude_catalog=claude_catalog, paseo_snapshot=paseo_snapshot if host=='paseo' else None,
                           pins=pins, pins_error=pins_error)
    if available is not None: available=set(available)
    failed_families=_families(failed_family, 'unknown_failed_family')
    if implementer_family is not None and implementer_family not in FAMILIES: raise PolicyError('unknown_implementer_family')
    failed_models=set([failed_models] if isinstance(failed_models, str) else failed_models or ())
    kinds=set(esc['counted_failure_kinds'])|set(esc['immediate_failure_kinds'])|set(esc['non_model_failure_kinds'])
    if failure_kind is not None and failure_kind not in kinds: raise PolicyError('unknown_failure_kind')
    base=None
    if role is not None:
        if role not in config['roles']: raise PolicyError('unknown_role')
        reasons.append('role:'+role)
    else:
        risky=config.get('high_risk_types', [])
        if task_type is not None and task_type not in config['task_types'] and task_type not in risky: raise PolicyError('unknown_task_type')
        top=max(int(k) for k in config['levels'])
        if level is not None and not 1<=level<=top: raise PolicyError('invalid_level')
        # The last-resort level is only reachable by escalation; it may be passed back to report its own failures.
        if level is not None and level>4 and (resolved or (failures==0 and failure_kind is None)): raise PolicyError('last_resort_requires_escalation')
        if task_type is not None: reasons.append('task_type:'+task_type)
        if level is not None:
            base=level
            reasons.append('explicit_level_overrides_task_type' if task_type is not None else 'explicit_level')
        else: base=config['task_types'].get(task_type, 4)
        if task_type in risky:
            base, high_risk=4, True
            reasons.append('high_risk_type')
    cur, action, escalated, lateral=base, 'run', False, None
    top=max(int(k) for k in config['levels'])
    def up(target):
        nonlocal cur, action, escalated
        if cur and (cur>=target or cur==top): action='handoff_to_lead'; reasons.append('already_max_level')
        else: cur, action, escalated=target, 'escalate', True
    alt_key, routes_key = _host_keys(config, host)
    def task_route():
        """The task route that applies at the current level (None when the level or role default is used)."""
        if routes_key and cur is not None and cur == base and not high_risk and cur < 4 and (level is None or level == config['task_types'].get(task_type)):
            return config.get(routes_key, {}).get(task_type, ()) or None
    if resolved:
        action=('return_to_default'); reasons.append('resolved')
    elif failure_kind in esc['non_model_failure_kinds']:
        # Execution failures (tool/environment/worker) never escalate the model; after the run-attempt cap a person decides.
        if failures>=config['limits'].get('max_run_attempts_non_model', 3):
            action='handoff_to_lead'; reasons.append('run_attempts_exhausted')
        else: action='retry_same_model_preserve_state'; reasons.append('non_model_failure')
    elif failure_kind in esc['immediate_failure_kinds']:
        reasons.append('immediate_failure:'+failure_kind); up(4)
    elif failure_kind is not None or failures>0:
        if failures>=esc['reasoning_failures_before_escalation']:
            reasons.append('failure_threshold_reached'); up(min((cur or config['roles'][role]['level'])+1, top))
        else:
            action='retry'; reasons.append('below_failure_threshold')
            # The last allowed attempt at a level with a lateral model goes to that standard-tier model; it has no fallbacks.
            # Roles and non-model failures never take the lateral step; the lateral model is a worker, never an orchestrator.
            # It keeps the tool of the model the first attempt really used (task route entry, else the level value) and never applies to
            # cross-family review types, so a review or diagnosis route is retried as routed.
            entry_lateral=config['levels'].get(str(cur), {}).get('lateral', {}).get(host) if role is None and cur and failures==esc['reasoning_failures_before_escalation']-1 else None
            first=((task_route() or [None])[0] or config['levels'][str(cur)][host]) if entry_lateral else None
            if entry_lateral and failure_kind in (None, *esc['counted_failure_kinds']) and task_type not in config.get('cross_family_review', {}).get('task_types', ()) \
                    and entry_lateral[0]!=first[0] and config['models'][entry_lateral[0]]['tool']==config['models'][first[0]]['tool']:
                model_id=resolve(*entry_lateral)[0]
                if _usable(config, host, entry_lateral[0], available, model_id, False): lateral=tuple(entry_lateral); reasons.append('lateral_step')
                else: reasons.append('lateral_unavailable:'+entry_lateral[0]); up(cur+1)
    lv=config['levels'][str(cur)] if cur else None
    task_choices = (task_route() or ()) if lateral is None else ()
    selected = lv if lv else config['roles'][role]
    orchestrator = lv is None and selected.get('orchestrator') is True
    entry = task_choices[0] if task_choices else selected[host]
    alternatives = task_choices[1:] if task_choices else selected.get(alt_key) if alt_key else None
    if lateral is not None: entry, alternatives, orchestrator=lateral, (), False
    palias, peffort=entry
    fallback_used=False
    if cur==top and top>4: reasons.append('last_resort')
    cands=[(palias, peffort)]
    if alternatives is not None:
        cands.extend(tuple(x) for x in alternatives)
    else:
        cands.extend((a, peffort) for a in config['fallbacks'].get(palias, ()))
    if cur==top and top>4 and len(failed_families)==1:
        # LEVEL 5 prefers the family that did not fail last at LEVEL 4 (soft preference; both/unknown keeps the host default).
        cands.sort(key=lambda c: config['models'][c[0]]['tool'] in failed_families)
        if cands[0][0]!=palias: reasons.append('l5_opposite_family:'+cands[0][0])
        palias, peffort=cands[0]
        if not any(config['models'][a]['tool'] not in failed_families and _usable(config, host, a, available, resolve(a, e)[0], False) for a, e in cands):
            reasons.append('l5_opposite_family_unavailable')
    def select(cs):
        seen=set()
        for a, e in cs:
            if a in seen or (config['models'][a]['tier']=='exceptional' and cur!=top): continue
            seen.add(a)
            model_id, model_resolution, note=resolve(a, e)
            # A failed model may be named by alias, pinned id or the catalog-resolved id the router printed.
            if cur==4 and failed_models&{a, config['models'][a]['id'], model_id}:
                reasons.append('excluded_failed_model:'+a); continue
            if _usable(config, host, a, available, model_id, orchestrator):
                if a!=palias and alternatives is None:
                    # A fallback takes the effort that model is assigned at this level on another host, if any.
                    same=[x[1] for x in (lv or {}).values() if isinstance(x, list) and x and x[0]==a]
                    e=same[0] if same and (same[0] is None or same[0] in config['models'][a]['efforts']) else _effort(config['models'][a], e)
                    model_id, model_resolution, note=resolve(a, e)
                if note and note not in reasons: reasons.append(note)
                return (a, e, model_id, model_resolution)
            if a==palias: reasons.append('model_unavailable:'+a)
    degraded=False
    cfr=config.get('cross_family_review', {})
    if implementer_family is not None and role is None and task_type in cfr.get('task_types', ()):
        # Independent review: the reviewer family must differ from the implementer's; the fallback is flagged, or blocked for security/high-risk reviews.
        chosen=select([c for c in cands if config['models'][c[0]]['tool']!=implementer_family])
        if chosen is None and (high_risk or task_type in cfr.get('blocking_types', ())):
            action='blocked_no_independent_reviewer'; reasons.append('independent_reviewer_required')
        elif chosen is None:
            chosen=select([c for c in cands if config['models'][c[0]]['tool']==implementer_family])
            if chosen: degraded=True; reasons.append('degraded_independence')
    else: chosen=select(cands)
    if chosen and chosen[0]!=palias: fallback_used=True
    out={'schema':1,'host':host,'level':cur,'level_name':lv['name'] if lv else None,'task_type':task_type,'role':role,
         'alias':None,'tool':None,'agent':None,'model':None,'model_resolution':None,'effort':None,'tier':None,'action':action,'escalated':escalated,
         'fallback_used':fallback_used,'high_risk':high_risk,'human_gate':high_risk,'premium':False,'premium_requires_reason':False,'lateral':lateral is not None,'degraded_independence':degraded,'preserve_state':False,
         'attempts_reset':bool(esc.get('attempt_count_resets_on_model_change', False)),'reasons':reasons,'handoff_fields':[],'orca_worker_args':[]}
    if chosen is None:
        if action!='blocked_no_independent_reviewer': action='blocked_no_available_model'; reasons.append('no_available_model')
        out['action']=action
    else:
        a, e, model_id, model_resolution=chosen; m=config['models'][a]
        out.update(alias=a, tool=m['tool'], agent=m['agent'], model=model_id, model_resolution=model_resolution, effort=e, tier=m['tier'],
                   premium=m['tier'] in config['limits'].get('premium_tiers', ()),
                   orca_worker_args=['--agent', m['agent'], '--model', model_id]+(['--effort', e] if e else []))
        out['premium_requires_reason']=out['premium'] and bool(config['limits'].get('premium_requires_reason', True))
    if host=='paseo':
        # Paseo has no worker-start arguments; the start configuration is create_agent fields.
        out['orca_worker_args']=[]
        out.update(paseo_create_agent=None, paseo_profile=None, paseo_review=None)
        needs_wb=_write_block_needed(config, task_type)   # fail closed: judged from the type list, not from a reviewer entry that might be missing
        if chosen is None and action=='blocked_no_independent_reviewer' and needs_wb \
                and not any(config['models'][a]['tool']=='claude' and _usable(config, host, a, available, resolve(a, e)[0], False) for a, e in cands):
            # Independence failed and the write-block (Claude plan-mode reviewer) cannot be met either: record both reasons.
            reasons.append('review_write_block_requires_claude_plan')
        if chosen is not None and action!='handoff_to_lead':
            a, e, model_id, _=chosen; tool=config['models'][a]['tool']
            review=_paseo_review(config, task_type, tool)
            out['paseo_review']=review
            if needs_wb and (tool!='claude' or review is None):
                # A write-blocking review needs a Claude plan-mode reviewer; Codex plan_mode is not enforced. Block instead of returning a runnable config.
                # With an implementer_family the same block is reported as the independence block; the Claude reviewer would also fail independence.
                out['action']=action='blocked_no_independent_reviewer' if implementer_family is not None else 'blocked_no_available_model'
                reasons.append('review_write_block_requires_claude_plan')
                if implementer_family is not None: reasons.append('independent_reviewer_required')
                for k in ('alias','tool','agent','model','model_resolution','effort','tier'): out[k]=None
                out['premium']=out['premium_requires_reason']=out['degraded_independence']=False
            else:
                out['paseo_create_agent']=_paseo_start_config(config, tool, model_id, e, review)
                profile=_paseo_profile(config, role, cur, task_type, e, model_id, out['paseo_create_agent']['settings']['modeId'],
                                       lambda a, x: resolve(a, x)[0])
                out['paseo_profile']=profile
                reasons.append('paseo_profile:'+(profile or 'none_configure_directly'))
    if action=='handoff_to_lead': out['orca_worker_args']=[]  # stop: nothing further to launch automatically
    out['preserve_state']=action in PRESERVE
    if action in ('escalate','handoff_to_lead'): out['handoff_fields']=list(esc['handoff_fields'])
    return out

def _record(config, host, result):
    alias, model_id=result.get('alias'), result.get('model')
    if not model_id: return
    written=config['models'].get(alias, {}).get('id') or config['codex_model_families'].get(alias)
    record_resolutions([('%s:%s:%s'%(host, alias, result.get('effort')), written, model_id, result.get('model_resolution'))])

def main(argv=None):
    p=argparse.ArgumentParser(prog='ai_policy.routing')
    p.add_argument('--host', required=True)
    p.add_argument('--task-type'); p.add_argument('--level', type=int); p.add_argument('--role')
    p.add_argument('--failures', type=int, default=0); p.add_argument('--failure-kind')
    p.add_argument('--available'); p.add_argument('--resolved', action='store_true')
    p.add_argument('--failed-family', help='Comma-separated families (claude, codex, both) that failed at LEVEL 4; order is ignored: exactly one family prefers the opposite family at LEVEL 5, two families or both keep the host default')
    p.add_argument('--failed-model', help='Comma-separated aliases or ids that already failed on this root problem')
    p.add_argument('--implementer-family', help='claude or codex: reviewer must be the other family')
    p.add_argument('--model-catalog', help='Codex model cache JSON; defaults to CODEX_HOME/models_cache.json')
    p.add_argument('--resolve-family', help='Resolve a project-selected Codex family without changing its tier or effort')
    p.add_argument('--effort', choices=('low','medium','high','xhigh','max','ultra'))
    p.add_argument('--config', help='assignments JSON; defaults to ~/.config/ai-agent-policy/model-policy/assignments.json')
    p.add_argument('--claude-catalog', help='Claude model catalog JSON; defaults to the newest Claude Code model cache')
    p.add_argument('--paseo-models', help='Paseo model snapshot JSON; defaults to the one written by model-policy scan')
    p.add_argument('--pins', help='User version pins JSON; defaults to ~/.config/ai-agent-policy/model-policy/pins.json')
    p.add_argument('--no-record', action='store_true', help='do not record resolution changes')
    a=p.parse_args(argv)
    try:
        config=load_config(a.config)
        model_catalog=load_codex_model_catalog(a.model_catalog)
        pins, pins_error=load_pins(a.pins)
        if a.resolve_family:
            if any((a.task_type,a.level,a.role,a.failures,a.failure_kind,a.resolved,a.available)):
                raise PolicyError('invalid_selector')
            if a.host not in config['hosts']: raise PolicyError('unknown_host')
            if 'codex' not in config['hosts'][a.host]['tools']: raise PolicyError('unsupported_host')
            result=resolve_codex_family(config,a.resolve_family,model_catalog=model_catalog,effort=a.effort,pins=pins,pins_error=pins_error)
            if a.host=='paseo':
                result['orca_worker_args']=[]
                result['paseo_create_agent']=_paseo_start_config(config,'codex',result['model'],a.effort)
            if not a.no_record: _record(config, a.host, result)
            print(json.dumps(result, sort_keys=True)); return 0
        if a.effort is not None: raise PolicyError('invalid_selector')
        r=route(config, host=a.host, level=a.level, task_type=a.task_type, role=a.role, failures=a.failures,
                failure_kind=a.failure_kind, available=[x for x in a.available.split(',') if x] if a.available is not None else None,
                resolved=a.resolved, model_catalog=model_catalog,
                failed_family=[x for x in a.failed_family.split(',') if x] if a.failed_family is not None else None,
                failed_models=[x for x in a.failed_model.split(',') if x] if a.failed_model is not None else (),
                implementer_family=a.implementer_family, claude_catalog=load_claude_catalog(a.claude_catalog) or {},
                paseo_snapshot=load_paseo_snapshot(a.paseo_models), pins=pins, pins_error=pins_error)
    except PolicyError as e:
        print(json.dumps({'schema':1,'error':str(e)}, sort_keys=True)); return 30
    if not a.no_record: _record(config, a.host, r)
    print(json.dumps(r, sort_keys=True))
    return {'blocked_no_available_model':40,'blocked_no_independent_reviewer':40,'handoff_to_lead':41}.get(r['action'], 0)

if __name__=='__main__': raise SystemExit(main())
