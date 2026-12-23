"""Compare measured results with the current routing policy and suggest changes. Nothing here edits a file.

Only numbers with a source are scored, and only against numbers measured the same way (metric, version, harness).
What was not measured stays missing: it lowers coverage and confidence instead of being estimated."""
from ..bundle import PolicyError
from ..catalogs import claude_version, codex_version, model_family
from ..routing import route

HOST='paseo'
UNSTATED='unstated'
EFFORT_ORDER=(None, 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')

def _candidate_key(model_id, effort): return (model_id, effort or UNSTATED)

def comparable(row, evaluation):
    """An agent-level score counts only when the model ran in the agent it would actually be used with."""
    if row.get('metric') not in evaluation.get('agent_level_metrics', ()): return True
    return any(row['model_id'].startswith(prefix) and str(row.get('harness')) in agents for prefix, agents in evaluation.get('native_agents', {}).items())

def blended_prices(research, weights):
    """USD per million tokens at a stated input:output mix, only for models with both prices."""
    total=weights['input']+weights['output']
    return {p['model_id']:(weights['input']*p['input']+weights['output']*p['output'])/total
            for p in research.get('pricing', ()) if isinstance(p.get('input'), (int, float)) and isinstance(p.get('output'), (int, float))}

def scores(research, evaluation):
    """{criterion metric: {(model, effort): (normalized 0..1, confidence)}}. Each comparison group is normalized against its own best,
    and a group with a single entry says nothing about rank, so it is left out."""
    confidence_rank={'high':2, 'medium':1, 'low':0}
    agent_level=set(evaluation.get('agent_level_metrics', ()))
    out={}
    for name, spec in evaluation['metrics'].items():
        groups={}
        for b in research.get('benchmarks', ()):
            if b.get('metric') in spec['ids'] and b['value']>0 and comparable(b, evaluation):
                key=(b['metric'], str(b.get('version')), 'any' if b['metric'] in agent_level else str(b.get('harness')))
                groups.setdefault(key, {})[_candidate_key(b['model_id'], b.get('effort'))]=(b['value'], b.get('confidence', 'low'))
        found={}
        for group in groups.values():
            if len({k for k in group})<2: continue
            values=[v for v, _ in group.values()]
            best=max(values) if spec['higher_is_better'] else min(values)
            for key, (value, conf) in group.items():
                norm=value/best if spec['higher_is_better'] else best/value
                found.setdefault(key, []).append((norm, confidence_rank.get(conf, 0)))
        out[name]={k:(sum(n for n, _ in v)/len(v), min(c for _, c in v)) for k, v in found.items()}
    prices=blended_prices(research, evaluation['blended_price'])
    if len(prices)>1: out['blended_price']={(m, None):(min(prices.values())/p if p else 1.0, 2) for m, p in prices.items()}
    speeds={m['model_id']:m['output_tokens_per_sec'] for m in research.get('models', ()) if isinstance(m.get('output_tokens_per_sec'), (int, float))}
    if len(speeds)>1: out['output_tokens_per_sec']={(m, None):(v/max(speeds.values()), 1) for m, v in speeds.items()}
    return out

def cost_ratio(research, weights, new, old):
    """How many times more one (model, effort) costs than another: measured cost per task in shared groups, else API token prices."""
    groups={}
    for b in research.get('benchmarks', ()):
        if b.get('metric')=='cost_per_task' and b['value']>0:
            groups.setdefault((str(b.get('version')), str(b.get('harness'))), {})[_candidate_key(b['model_id'], b.get('effort'))]=b['value']
    ratios=[g[_candidate_key(*new)]/g[_candidate_key(*old)] for g in groups.values() if _candidate_key(*new) in g and _candidate_key(*old) in g]
    if ratios: return sum(ratios)/len(ratios), 'cost_per_task'
    prices=blended_prices(research, weights)
    if prices.get(new[0]) and prices.get(old[0]):
        # Token prices say nothing about how much a higher effort spends, so only the same or a lower effort can be judged this way.
        if EFFORT_ORDER.index(new[1])<=EFFORT_ORDER.index(old[1]): return prices[new[0]]/prices[old[0]], 'token_price'
    return None, None

def profile_score(profile, evaluation, table, model_id, effort):
    """{score, coverage, confidence, missing}; score is None below the minimum coverage."""
    weights=evaluation['roles'][profile]
    total=sum(c['weight'] for c in weights.values())
    got, acc, lowest, missing, used_fallback=0, 0.0, 2, [], []
    quality_got, quality_acc=0, 0.0
    for name, criterion in weights.items():
        metric=criterion.get('metric')
        hit=table.get(metric, {}).get(_candidate_key(model_id, effort)) if metric else None
        if hit is None and metric:
            fallback=evaluation['metrics'][metric].get('fallback')
            hit=table.get(fallback, {}).get((model_id, None)) if fallback else None
            if hit is not None: used_fallback.append('%s<-%s'%(name, fallback))
        if hit is None: missing.append(name); continue
        got+=criterion['weight']; acc+=criterion['weight']*hit[0]; lowest=min(lowest, hit[1])
        if metric not in ('cost', 'speed'): quality_got+=criterion['weight']; quality_acc+=criterion['weight']*hit[0]
    coverage=got/total if total else 0
    ranked=coverage>=evaluation['min_coverage_for_ranking']
    confidence='low' if not ranked or lowest==0 else 'high' if coverage>=0.7 and lowest==2 else 'medium'
    # Price alone is not evidence of quality: without one measured non-cost criterion there is no rank.
    quality=any(evaluation['roles'][profile][n].get('metric') not in ('cost', 'speed', None) and n not in missing for n in weights)
    return {'score':round(acc/got, 3) if ranked and quality and got else None, 'coverage':round(coverage, 2),
            'quality':round(quality_acc/quality_got, 3) if quality_got else None,
            'confidence':confidence if quality else 'low', 'missing':missing, 'fallbacks':used_fallback}

def _route(config, host, selector, value, pins, claude_catalog, model_catalog, snapshot):
    kwargs={selector:value}
    return route(config, host=host, pins=pins, claude_catalog=claude_catalog, model_catalog=model_catalog, paseo_snapshot=snapshot, **kwargs)

def usable_models(config, discovery):
    """{alias: (model id, efforts, state)} for policy models, with what this machine can actually run."""
    seen={}
    for agent in (discovery or {}).get('agents', ()):
        for m in agent['models']: seen[(agent['id'], m['id'])]=m
    out={}
    for alias, m in config['models'].items():
        version=claude_version if m['tool']=='claude' else codex_version
        family=m.get('claude_family') or m.get('codex_family')
        found=[(version(i)[1], i, x) for (tool, i), x in seen.items()
               if tool==m['tool'] and family and version(i) and version(i)[0]==family and x['status']=='AVAILABLE']
        newest=max(found, key=lambda f: f[0]) if found else None
        current=seen.get((m['tool'], m['id']))
        row=newest[2] if newest and (current is None or newest[0]>=(version(m['id']) or (None, ()))[1]) else current
        out[alias]={'id':row['id'] if row else m['id'], 'efforts':row['efforts'] if row and row['efforts'] else list(m['efforts']),
                    'status':row['status'] if row else 'UNVERIFIED'}
    return out

def states(config, research, discovery):
    """Derived, not stored: PRIMARY, SECONDARY, RESTRICTED, DEPRECATED, DISABLED for policy models, EXPERIMENTAL for unknown ones."""
    primary, secondary=set(), set()
    def take(entries):
        for i, e in enumerate(entries):
            if e: (primary if i==0 else secondary).add(e[0])
    for block in list(config['roles'].values())+list(config['levels'].values()):
        for host in config['hosts']:
            if isinstance(block.get(host), list): take([block[host]]+list(block.get(host+'_alternatives') or block.get('paseo_alternatives' if host=='paseo' else '', ())))
    for entries in config.get('task_routes', {}).values(): take(entries)
    deprecated={m['model_id'] for m in research.get('models', ()) if m.get('status') in ('deprecated', 'retired')}
    out={}
    for alias, m in config['models'].items():
        if not m.get('enabled'): state='DISABLED'
        elif m['id'] in deprecated: state='DEPRECATED'
        elif m.get('lookup_only') or m.get('tier') in config['limits'].get('premium_tiers', ()): state='RESTRICTED'
        elif alias in primary: state='PRIMARY'
        else: state='SECONDARY'
        out[alias]={'id':m['id'], 'state':state}
    known={m['id'] for m in config['models'].values()}
    families={(m['tool'], m.get('claude_family') or m.get('codex_family')) for m in config['models'].values()}
    for agent in (discovery or {}).get('agents', ()):
        for m in agent['models']:
            fam=model_family(agent['id'], m['id']) if agent['id'] in ('claude', 'codex') else None
            if m['id'] in known or m.get('superseded') or (fam and (agent['id'], fam) in families): continue
            if m['status']=='UNSUPPORTED': continue
            out[m['id']]={'id':m['id'], 'state':'DEPRECATED' if m['id'] in deprecated else 'EXPERIMENTAL'}
    return out

def compare(config, evaluation, tasks, research, discovery=None, pins=None, claude_catalog=None, model_catalog=None, snapshot=None):
    """Current assignment and the best measured alternative for every report task."""
    table=scores(research, evaluation)
    models=usable_models(config, discovery)
    pins=pins or {}
    pinned_aliases=set((pins.get('models') or {}))
    pinned_routes=set(pins.get('task_routes') or ())|set(pins.get('routes') or ())
    rows=[]
    for spec in tasks['tasks']:
        selector=next(s for s in ('role', 'level', 'task_type') if s in spec)
        value, profile=spec[selector], spec['profile']
        try:
            if selector=='level' and value>=4:
                entry=config['levels'][str(value)][HOST]
                current={'alias':entry[0], 'effort':entry[1], 'model':models[entry[0]]['id']}
                alternatives=config['levels'][str(value)].get('paseo_alternatives', [])
            else:
                r=_route(config, HOST, selector, value, pins, claude_catalog, model_catalog, snapshot)
                current={'alias':r['alias'], 'effort':r['effort'], 'model':r['model']}
                block=config['roles'][value] if selector=='role' else config['levels'][str(r['level'])]
                routed=config.get('task_routes', {}).get(value) if selector=='task_type' else None
                alternatives=routed[1:] if routed else block.get('paseo_alternatives', [])
        except PolicyError as e:
            rows.append(dict(spec, current=None, error=str(e))); continue
        orchestrator=profile=='root_orchestrator' or value=='project_coordinator'
        # A review or diagnosis route names which family looks at the other one's work; that choice is not a performance question.
        same_tool=selector=='task_type' and (value in config.get('cross_family_review', {}).get('task_types', ()) or value.startswith('diagnose_'))
        allowed=config['hosts'][HOST].get('orchestrator_tools') if orchestrator else config['hosts'][HOST]['tools']
        candidates=[]
        for alias, info in models.items():
            m=config['models'][alias]
            if not m['enabled'] or m.get('lookup_only') or m['tool'] not in (allowed or config['hosts'][HOST]['tools']): continue
            if m['tier']=='exceptional': continue                     # last resort only, never a starting choice
            if m['tier']=='premium' and not (selector=='level' and value>=4): continue   # escalation policy stays as it is
            if info['status'] not in ('AVAILABLE', 'UNVERIFIED'): continue
            if same_tool and m['tool']!=config['models'][current['alias']]['tool']: continue
            for effort in info['efforts']:
                if effort not in m['efforts']: continue
                s=profile_score(profile, evaluation, table, info['id'], effort)
                if s['score'] is not None: candidates.append(dict(s, alias=alias, model=info['id'], effort=effort, verified=info['status']=='AVAILABLE'))
        limits=evaluation['proposal_limits']
        ceiling=max(EFFORT_ORDER.index(limits['max_effort']), EFFORT_ORDER.index(current['effort']))
        for c in candidates:
            ratio, basis=cost_ratio(research, evaluation['blended_price'], (c['model'], c['effort']), (current['model'], current['effort']))
            c['cost_ratio'], c['cost_basis']=None if ratio is None else round(ratio, 2), basis
        candidates.sort(key=lambda c: (-c['score'], -c['coverage'], c['alias'], c['effort']))
        now=profile_score(profile, evaluation, table, current['model'], current['effort'])
        everything=candidates
        def within(c):
            if (c['alias'], c['effort'])==(current['alias'], current['effort']): return True
            if c['cost_ratio'] is None or c['cost_ratio']>limits['max_cost_ratio'] or EFFORT_ORDER.index(c['effort'])>ceiling: return False
            # Cheaper and faster never pays for noticeably weaker results.
            return now['quality'] is None or (c['quality'] is not None and c['quality']>=now['quality']-limits['max_quality_drop'])
        candidates=[c for c in candidates if within(c)]
        best=candidates[0] if candidates else None
        second=next((c for c in candidates[1:] if c['alias']!=best['alias']), None) if best else None
        third=next((c for c in candidates if second and c['alias'] not in (best['alias'], second['alias'])), None) if second else None
        blocked=None
        if current['alias'] in pinned_aliases or str(value) in pinned_routes: blocked='user_pinned'
        elif best is None or now['score'] is None: blocked='insufficient_data'
        elif (best['alias'], best['effort'])==(current['alias'], current['effort']): blocked='already_best'
        elif best['score']-now['score']<evaluation['min_score_gain_for_proposal']: blocked='gain_too_small'
        elif best['confidence']=='low' or now['confidence']=='low': blocked='low_confidence'
        elif not best['verified']: blocked='model_not_verified_here'
        elif str(value) in evaluation.get('quality_first_tasks', ()) and (best['quality'] is None or now['quality'] is None or best['quality']<now['quality']):
            blocked='quality_first'
        top=everything[0] if everything else None
        option=top if top and best and (top['alias'], top['effort'])!=(best['alias'], best['effort']) and top['score']-best['score']>=evaluation['min_score_gain_for_proposal'] else None
        rows.append(dict(spec, current=dict(current, **now), recommended=best, second=second, third=third, quality_option=option,
                         policy_alternatives=[list(a) for a in alternatives], change_blocked=blocked))
    return {'schema':1, 'host':HOST, 'rows':rows, 'states':states(config, research, discovery), 'models':models, 'table_sizes':{k:len(v) for k, v in table.items()}}

def proposals(config, comparison):
    """Policy operations for rows whose better choice passed every guard, one per policy selector; conflicting rows are left to a person."""
    wanted, keep={}, set()
    for row in comparison['rows']:
        if row.get('error'): continue
        selector=next(s for s in ('role', 'level', 'task_type') if s in row)
        key=(selector, row[selector])
        # Another task that shares this selector and measured the current choice as good enough blocks the change.
        if row.get('change_blocked') in ('already_best', 'gain_too_small', 'quality_first', 'user_pinned'): keep.add(key)
        if row.get('change_blocked') is None: wanted.setdefault(key, {})[(row['recommended']['alias'], row['recommended']['effort'])]=row
    ops, conflicts=[], []
    for (selector, value), choices in sorted(wanted.items(), key=str):
        if len(choices)>1 or (selector, value) in keep: conflicts.append({'selector':selector, 'value':value, 'choices':sorted(choices)}); continue
        (alias, effort), row=next(iter(choices.items()))
        previous=[row['current']['alias'], row['current']['effort']]
        entry=[alias, effort]
        if selector=='task_type':
            rest=[e for e in [previous]+list(config.get('task_routes', {}).get(value, [])[1:]) if e[0]!=alias]
            op={'op':'set_task_route', 'task_type':value, 'entries':[entry]+rest[:1]}
        else:
            op={'op':'set_role' if selector=='role' else 'set_level', selector:value, 'host':HOST, 'entry':entry}
        cost=(row['recommended']['score']-row['current']['score'])
        op['why']='%s: score %.3f -> %.3f (coverage %.2f, confidence %s)'%(row['task'], row['current']['score'], row['recommended']['score'],
                                                                      row['recommended']['coverage'], row['recommended']['confidence'])
        op['risk']='medium' if row['recommended']['confidence']!='high' or alias!=previous[0] else 'low'
        ops.append(op)
    return ops, conflicts
