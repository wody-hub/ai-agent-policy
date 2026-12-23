"""Rules live in this repository, model assignments live on each machine.

`policy/model-rules.json` names no model: levels, task types, escalation, review and safety rules, and the conditions a model must meet.
`~/.config/ai-agent-policy/model-policy/assignments.json` holds what the model-policy-update skill found and the user approved: models,
who takes which level, role and task, and the fallbacks. `merge` joins both into the configuration the router reads."""
import copy
import json
import os
from pathlib import Path

from .bundle import PolicyError

RULES=Path(__file__).resolve().parent.parent/'policy'/'model-rules.json'
ENV='AI_POLICY_ASSIGNMENTS'
# Whole sections that only a machine can know.
LOCAL=('version', 'changelog', 'verified_on', 'verification_scope', 'notes', 'models', 'codex_model_families', 'task_routes', 'orca_task_routes',
       'fallbacks', 'pricing_usd_per_million_tokens')
REQUIRED=('version', 'hosts', 'models', 'codex_model_families', 'roles', 'levels', 'task_routes', 'fallbacks')
MISSING='model_assignments_missing: run the model-policy-update skill (or `python3 -B -m ai_policy.model_policy --init`) and approve its proposal'
CARRIES_RULES='assignments_carry_rules: move this file away and bring its models in with model-policy-update --import FILE'

def assignments_path(home=None):
    env=os.environ.get(ENV)
    if env and home is None: return Path(env)
    return (Path(home) if home is not None else Path.home())/'.config'/'ai-agent-policy'/'model-policy'/'assignments.json'

def _unique(pairs):
    keys=[k for k, _ in pairs]
    if len(keys)!=len(set(keys)): raise ValueError('duplicate_key')
    return dict(pairs)

def read(path):
    try: data=json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_unique)
    except FileNotFoundError: raise
    except (OSError, ValueError): raise PolicyError('routing_config_invalid')
    if not isinstance(data, dict) or data.get('schema')!=1: raise PolicyError('routing_config_invalid')
    return data

def load_rules(path=None):
    try: return read(path or RULES)
    except FileNotFoundError: raise PolicyError('model_rules_missing')

def is_complete(data):
    """A single file that carries its own rules (the format before rules and assignments were split)."""
    return 'task_types' in data

def _assignment_keys(host):
    return (host, host+'_alternatives')

def merge(rules, local):
    """The full routing configuration. Only hosts this machine assigned are active, limited to the tools it has."""
    if any(k not in local for k in REQUIRED) or not isinstance(local['hosts'], dict): raise PolicyError('routing_config_invalid')
    out=copy.deepcopy(rules)
    for key in ('selection', 'purpose'): out.pop(key, None)
    out['rules_version']=out.pop('version')
    out.update({k:copy.deepcopy(local[k]) for k in LOCAL if k in local})
    hosts={}
    for name, tools in local['hosts'].items():
        if name not in rules['hosts'] or not isinstance(tools, list) or not tools or not set(tools)<=set(rules['hosts'][name]['tools']): raise PolicyError('routing_config_invalid')
        hosts[name]=dict(out['hosts'][name], tools=list(tools))
        if 'orchestrator_tools' in hosts[name]: hosts[name]['orchestrator_tools']=[t for t in hosts[name]['orchestrator_tools'] if t in tools] or list(tools)
    out['hosts']=hosts
    for section in ('roles', 'levels'):
        if not isinstance(local[section], dict) or set(local[section])!=set(out[section]): raise PolicyError('routing_config_invalid')
        for key, entry in local[section].items():
            allowed={k for h in rules['hosts'] for k in _assignment_keys(h)}|{'lateral'}
            if not isinstance(entry, dict) or not set(entry)<=allowed: raise PolicyError('routing_config_invalid')
            out[section][key].update(copy.deepcopy(entry))
    profiles=local.get('paseo_profiles', {})
    if not isinstance(profiles, dict): raise PolicyError('routing_config_invalid')
    if 'paseo' in hosts:
        for name, spec in profiles.items():
            if name in out['paseo_profiles']:
                if not isinstance(spec, dict) or set(spec)!={'expect'}: raise PolicyError('routing_config_invalid')
                out['paseo_profiles'][name]['expect']=copy.deepcopy(spec['expect'])
            else: out['paseo_profiles'][name]=copy.deepcopy(spec)
    else: out.pop('paseo_profiles', None)
    return out

def split(config, rules):
    """The machine's part of a full configuration; the inverse of merge."""
    out={'schema':1}
    out.update({k:copy.deepcopy(config[k]) for k in LOCAL if k in config})
    out['hosts']={name:list(h['tools']) for name, h in config['hosts'].items()}
    keys={k for h in config['hosts'] for k in _assignment_keys(h)}|{'lateral'}
    for section in ('roles', 'levels'):
        out[section]={name:{k:copy.deepcopy(v) for k, v in entry.items() if k in keys} for name, entry in config[section].items()}
    out['paseo_profiles']={}
    for name, spec in config.get('paseo_profiles', {}).items():
        if name not in rules['paseo_profiles']: out['paseo_profiles'][name]=copy.deepcopy(spec)
        elif 'expect' in spec: out['paseo_profiles'][name]={'expect':copy.deepcopy(spec['expect'])}
    return out

def dumps(local):
    """Readable JSON: short values stay on one line."""
    def show(value, depth):
        flat=json.dumps(value, ensure_ascii=False)
        if not isinstance(value, (dict, list)) or not value or (len(flat)<=120 and depth>0): return flat
        pad='  '*(depth+1)
        if isinstance(value, dict): body=[pad+json.dumps(k, ensure_ascii=False)+': '+show(v, depth+1) for k, v in value.items()]
        else: body=[pad+show(v, depth+1) for v in value]
        ends='{}' if isinstance(value, dict) else '[]'
        return ends[0]+'\n'+',\n'.join(body)+'\n'+'  '*depth+ends[1]
    return show(local, 0)+'\n'
