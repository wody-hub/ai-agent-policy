"""The first assignments for a machine: what it can run, ordered by measured price into tiers, matched to the rules' conditions.

No model name is written here. A person approves the result before anything is installed."""
from datetime import datetime

from .. import assignments
from ..bundle import PolicyError
from ..catalogs import claude_version, codex_version
from ..routing import check_config
from .compare import blended_prices, cost_ratio, profile_score, scores

VERSION={'claude':claude_version, 'codex':codex_version}
FREE=('economy', 'standard')     # tiers a route may start from without a reason

def families(discovery):
    """{tool: [{alias, id, efforts}]}: the newest available version of every family of the tools that can run."""
    out={}
    for agent in discovery.get('agents', ()):
        parse=VERSION.get(agent['id'])
        if parse is None or not agent.get('installed'): continue
        newest={}
        for m in agent['models']:
            v=parse(m['id'])
            if v and m['status']=='AVAILABLE' and (v[0] not in newest or v[1]>newest[v[0]][0]): newest[v[0]]=(v[1], m)
        rows=[{'alias':name, 'id':m['id'], 'efforts':list(m['efforts'] or [])} for name, (_, m) in sorted(newest.items())]
        if rows: out[agent['id']]=rows
    return out

def tiers(rows, prices):
    """(rows with a tier, ids left out for lack of a price). Within one tool a dearer family is taken as the stronger one."""
    unpriced=[r['id'] for r in rows if r['id'] not in prices] if len(rows)>1 else []
    known=sorted((r for r in rows if r['id'] not in unpriced), key=lambda r: (prices.get(r['id'], 0), r['alias']))
    n=len(known)
    names=[] if not n else ['standard'] if n==1 else ['standard', 'premium'] if n==2 else ['economy', 'standard', 'premium'] if n==3 else \
        ['economy']+['standard']*(n-3)+['premium', 'exceptional']
    return [dict(r, tier=t) for r, t in zip(known, names)], unpriced

class _Picker:
    def __init__(self, models, evaluation, research):
        self.models, self.evaluation, self.research, self.table, self.basis=models, evaluation, research, scores(research, evaluation), {}
    def _affordable(self, new, old):
        ratio, _=cost_ratio(self.research, self.evaluation['blended_price'], (self.models[new[2]]['id'], new[3]), (self.models[old[2]]['id'], old[3]))
        return ratio is not None and ratio<=self.evaluation['proposal_limits']['max_cost_ratio']
    def pick(self, condition, tools, where=None, exclude=()):
        """[alias, effort] for a condition, or None. The first listed tier that has a model wins; a clearly better measurement may move
        it within the free tiers when the cost limit holds, never up to a premium one."""
        found=[]
        for rank, tier in enumerate(condition['tiers']):
            for tool in tools:
                for alias, m in self.models.items():
                    if m['tier']!=tier or m['tool']!=tool or alias in exclude: continue
                    efforts=[e for e in condition['efforts'] if e in m['efforts']] or ([None] if not m['efforts'] else [])
                    for i, effort in enumerate(efforts):
                        s=profile_score(condition['profile'], self.evaluation, self.table, m['id'], effort)['score'] if 'profile' in condition else None
                        found.append((rank, i, alias, effort, s))
        if not found: return None
        first=[f for f in found if f[0]==found[0][0]]
        base=max((f for f in first if f[4] is not None), key=lambda f: f[4], default=first[0])
        measured=base[4] is not None
        best=max((f for f in found if f[4] is not None and self.models[f[2]]['tier'] in FREE and self._affordable(f, base)), key=lambda f: f[4], default=None) if measured else None
        if best and self.models[base[2]]['tier'] in FREE and best[4]-base[4]>=self.evaluation['min_score_gain_for_proposal']: base=best
        if where: self.basis[where]='measured' if measured else 'price_tier_only'
        return [base[2], base[3]]

def propose(discovery, research, evaluation, today=None):
    """{assignments, basis, left_out}. Raises research_needed when prices are missing, because tiers cannot be told apart without them."""
    rules=assignments.load_rules(); sel=rules['selection']
    offered=families(discovery)
    if not offered: raise PolicyError('no_supported_agent: neither Claude Code nor Codex offers a model on this machine')
    prices=blended_prices(research, evaluation['blended_price'])
    models, left_out={}, []
    for tool, rows in offered.items():
        ranked, unpriced=tiers(rows, prices)
        left_out+=unpriced
        if not ranked: raise PolicyError('research_needed: no price for %s'%', '.join(unpriced))
        for r in ranked:
            if r['alias'] in models: raise PolicyError('model_alias_exists')
            models[r['alias']]={'tool':tool, 'agent':tool, 'id':r['id'], tool+'_family':r['alias'], 'tier':r['tier'], 'efforts':r['efforts'], 'enabled':True}
    have=list(offered)
    hosts={t:[t] for t in have}
    paseo=discovery.get('paseo') or {}
    if paseo.get('installed'): hosts['paseo']=[t for t in rules['hosts']['paseo']['tools'] if t in have]
    p=_Picker(models, evaluation, research)
    out={'schema':1, 'version':'1.0.0', 'changelog':[{'version':'1.0.0', 'date':str(today or datetime.now().date()), 'change':'First assignments, proposed from the models found on this machine.'}],
         'hosts':hosts, 'models':models, 'codex_model_families':{a:m['id'] for a, m in models.items() if m['tool']=='codex'},
         'roles':{k:{} for k in rules['roles']}, 'levels':{k:{} for k in rules['levels']}, 'task_routes':{}, 'fallbacks':{}, 'paseo_profiles':{}}
    for host, tools in hosts.items():
        for section in ('roles', 'levels'):
            for key, entry in out[section].items():
                allowed=[t for t in rules['hosts'][host].get('orchestrator_tools', tools) if t in tools] or tools if rules[section][key].get('orchestrator') else tools
                chosen=p.pick(sel[section][key], allowed, '%s.%s.%s'%(section, key, host))
                if chosen is None: raise PolicyError('no_model_for: %s %s on %s'%(section, key, host))
                entry[host]=chosen
                if len(tools)>1:
                    other=p.pick(sel[section][key], [t for t in allowed if t!=models[chosen[0]]['tool']])
                    entry[host+'_alternatives']=[other] if other else []
        level2=out['levels']['2']
        side=p.pick(sel['lateral'], tools, exclude=(level2[host][0],))
        if side: level2.setdefault('lateral', {})[host]=side
    if 'paseo' in hosts:
        tools=hosts['paseo']
        for task, condition in sel['task_routes'].items():
            wanted=condition.get('tool')
            if wanted and wanted not in tools: continue
            first=condition.get('first_tool')     # the only tool whose review mode the rules accept as a write block
            chosen=p.pick(condition, [wanted] if wanted else [first] if first in tools else tools, 'task_routes.'+task)
            if chosen is None: continue
            other=None if wanted else p.pick(condition, [t for t in tools if t!=models[chosen[0]]['tool']])
            out['task_routes'][task]=[chosen]+([other] if other else [])
        for name, spec in rules['paseo_profiles'].items():
            if 'task_types' in spec:
                task=spec['task_types'][0]
                out['paseo_profiles'][name]={'expect':out['task_routes'].get(task, [out['levels'][str(rules['task_types'][task])]['paseo']])[0]}
    for alias, m in models.items():
        peers=[a for a, x in models.items() if a!=alias and (x['tier'] in FREE)==(m['tier'] in FREE)]
        # Another tool's model of the same tier first; a premium model never falls back within its own tool.
        near=sorted((a for a in peers if models[a]['tool']!=m['tool'] or m['tier'] in FREE), key=lambda a: (models[a]['tier']!=m['tier'], models[a]['tool']==m['tool'], a))
        out['fallbacks'][alias]=near[:2 if m['tier'] in FREE else 1]
    check_config(assignments.merge(rules, out))
    return {'assignments':out, 'basis':p.basis, 'left_out':left_out}
