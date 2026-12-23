"""model-policy-update command line.

With no action: scan this machine, check how fresh the research is, compare and write the report. It never changes the policy;
--apply needs a plan hash from --dry-run."""
import argparse
import json
import os
from pathlib import Path
import sys

from ..bundle import PolicyError
from ..catalogs import load_claude_catalog, load_pins, read_json
from ..routing import load_codex_model_catalog, load_config
from . import apply as apply_mod
from . import compare as compare_mod
from . import discover as discover_mod
from . import report as report_mod
from . import research as research_mod
from .store import Store, iso

SKILL='model-policy-update'

def skill_dir(explicit=None):
    """Config and references: the installed skill, or the repository's skills folder."""
    if explicit: return Path(explicit)
    here=Path(__file__).resolve()
    for parent in here.parents:
        for candidate in (parent, parent/'skills'/SKILL):
            if (candidate/'config'/'evaluation.json').is_file(): return candidate
    raise PolicyError('skill_config_not_found')

def manifest_path(home=None):
    return (Path(home) if home is not None else Path.home())/'.config'/'ai-agent-policy'/'skills'/SKILL/'installation.json'

def find_repo(explicit=None, home=None):
    """--repo, then AI_AGENT_POLICY_REPO, then the installation record, then the current directory's parents."""
    recorded=read_json(manifest_path(home))
    for source, value in (('argument', explicit), ('environment', os.environ.get('AI_AGENT_POLICY_REPO')),
                          ('installation', recorded.get('policy_repo') if isinstance(recorded, dict) else None)):
        if not value: continue
        if (Path(value)/apply_mod.POLICY).is_file(): return Path(value).resolve()
        if source in ('argument', 'environment'): raise PolicyError('policy_repo_invalid')
    for p in (Path.cwd(), *Path.cwd().parents):
        if (p/apply_mod.POLICY).is_file(): return p
    raise PolicyError('policy_repo_not_found: pass --repo')

def _config_file(root, name):
    data=read_json(root/'config'/name)
    if not isinstance(data, dict) or data.get('schema')!=1: raise PolicyError('skill_config_invalid: '+name)
    return data

def parser():
    p=argparse.ArgumentParser(prog='model-policy-update', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action=p.add_mutually_exclusive_group()
    action.add_argument('--scan', action='store_true', help='find installed agents, versions, sign-in state and models')
    action.add_argument('--research', action='store_true', help='show what research is stale; with --merge add collected files')
    action.add_argument('--compare', action='store_true', help='compare stored research with the current policy')
    action.add_argument('--apply', action='store_true', help='apply a proposal; needs --plan-sha256 from --dry-run')
    action.add_argument('--rollback', action='store_true', help='undo the latest applied change')
    action.add_argument('--history', action='store_true', help='list applied changes')
    action.add_argument('--due', action='store_true', help='for a scheduler: print what is due; registers nothing')
    action.add_argument('--eval', action='store_true', help='print the self-evaluation plan; runs no model')
    action.add_argument('--verify', metavar='MODEL', help='run one tiny Claude request to compare requested and actual model (uses tokens)')
    p.add_argument('--dry-run', action='store_true', help='show the change and its plan hash without writing')
    p.add_argument('--full', action='store_true', help='replace stored research instead of adding to it')
    p.add_argument('--merge', nargs='+', metavar='FILE', help='research JSON files to check and store')
    p.add_argument('--proposal', help='proposal JSON; defaults to the one from the latest comparison')
    p.add_argument('--plan-sha256')
    p.add_argument('--entry', help='history entry to roll back')
    p.add_argument('--effort')
    p.add_argument('--approve-token-use', action='store_true')
    p.add_argument('--include-paid', action='store_true'); p.add_argument('--budget-usd', type=float)
    p.add_argument('--repo', help='ai-agent-policy checkout that holds the policy')
    p.add_argument('--home', help=argparse.SUPPRESS)
    p.add_argument('--state-dir')
    p.add_argument('--skill-dir')
    p.add_argument('--no-observe', action='store_true', help='do not read session logs for recently used model ids')
    return p

class Session:
    def __init__(self, a, env=None):
        self.a=a
        self.store=Store(a.home, a.state_dir)
        self.skill=skill_dir(a.skill_dir)
        self.env=env or discover_mod.Environment(home=a.home)

    def scan(self):
        previous=self.store.read('discovery/latest.json')
        found=discover_mod.discover(_config_file(self.skill, 'agents.json'), self.env, observe=not self.a.no_observe)
        changed=discover_mod.changes(previous, found)
        self.store.save_run('discovery', found)
        snapshot=discover_mod.paseo_snapshot(found)
        if snapshot: self.store.write_json('paseo-models.json', snapshot)
        return found, changed

    def research(self):
        return self.store.read('research/latest.json')

    def merge(self, files):
        parts=[]
        for name in files:
            data=read_json(Path(name))
            if data is None: raise PolicyError('research_unreadable: '+Path(name).name)
            parts.append(research_mod.require(data))
        previous=self.research()
        merged=research_mod.merge(previous, research_mod.combine(parts), full=self.a.full)
        research_mod.require(merged)
        differences=research_mod.differences(previous, merged)
        if self.a.dry_run: return merged, differences
        self.store.save_run('research', merged)
        return merged, differences

    def compare(self, repo, discovery, scan_changes):
        config=load_config(apply_mod.policy_path(repo))
        evaluation=_config_file(self.skill, 'evaluation.json')
        research=self.research() or research_mod.empty()
        pins, pins_error=load_pins(home=self.a.home)
        if pins_error: raise PolicyError(pins_error)
        comparison=compare_mod.compare(config, evaluation, _config_file(self.skill, 'tasks.json'), research, discovery, pins,
                                       claude_catalog=load_claude_catalog(home=self.a.home) or {}, model_catalog=load_codex_model_catalog(),
                                       snapshot=self.store.read('paseo-models.json'))
        ops, conflicts=compare_mod.proposals(config, comparison)
        status=research_mod.status(self.research())
        notes=self.store.read('operating-notes.json')
        text=report_mod.render(config=config, evaluation=evaluation, comparison=comparison, research=research, discovery=discovery, ops=ops,
                               conflicts=conflicts, scan_changes=scan_changes, research_status=status,
                               notes=notes if isinstance(notes, list) else (), generated_at=iso())
        report_path=self.store.write('reports/latest.md', text)
        self.store.write('reports/%s.md'%iso().replace(':', '').replace('-', ''), text)
        proposal_path=None
        if ops:
            proposal={'schema':1, 'base_sha256':apply_mod.sha(apply_mod.policy_path(repo).read_bytes()),
                      'reason':'model-policy-update comparison, research of %s: %d assignment change(s).'%(status['last_researched'], len(ops)),
                      'operations':ops}
            proposal_path=self.store.write_json('proposals/latest.json', proposal)
        else:
            stale=self.store.root/'proposals'/'latest.json'
            if stale.is_file(): stale.unlink()
        return {'report':str(report_path), 'proposal':str(proposal_path) if proposal_path else None, 'proposed_changes':len(ops),
                'conflicts':len(conflicts), 'research':status, 'policy_version':config['version']}

    def proposal(self):
        path=Path(self.a.proposal) if self.a.proposal else self.store.root/'proposals'/'latest.json'
        data=read_json(path)
        if not isinstance(data, dict): raise PolicyError('no_proposal: run a comparison first or pass --proposal')
        return data

    def latest_discovery(self):
        return self.store.read('discovery/latest.json') or self.scan()[0]

def _summary(discovery, changes):
    return {'agents':[{'id':a['id'], 'status':a['status'], 'version':a['version'], 'auth':a['auth'], 'billing':a['billing'],
                       'models':len(a['models']), 'default':a['default']} for a in discovery['agents']],
            'paseo':{k:discovery['paseo'][k] for k in ('cli_version', 'daemon_version', 'desktop_version', 'daemon')},
            'changes':changes}

def run(argv=None, env=None):
    a=parser().parse_args(argv)
    s=Session(a, env)
    if a.merge and not a.research: raise PolicyError('merge_needs_research')
    if a.scan:
        return _summary(*s.scan())
    if a.research:
        if a.merge:
            merged, differences=s.merge(a.merge)
            return {'stored':not a.dry_run, 'models':len(merged['models']), 'benchmarks':len(merged['benchmarks']),
                    'sources':len(merged['sources']), 'differences':differences}
        return dict(research_mod.status(s.research()), method=str(s.skill/'references'/'research-methodology.md'),
                    next='collect the stale sections, then run --research --merge <files>')
    if a.due:
        status=research_mod.status(s.research())
        return {'research_due':bool(status['stale_sections']), 'stale_sections':status['stale_sections'], 'last_researched':status['last_researched'],
                'scheduled':False}
    if a.eval:
        if a.include_paid and a.budget_usd is None: raise PolicyError('paid_runs_need_budget_usd')
        data=_config_file(s.skill, 'eval-scenarios.json')
        return {'scenarios':data['scenarios'], 'metrics':data['metrics'], 'paid_runs':bool(a.include_paid), 'budget_usd':a.budget_usd,
                'runs_executed':0, 'record_with':'python3 -B -m ai_policy.usage record'}
    if a.verify:
        if not a.approve_token_use: raise PolicyError('verification_uses_tokens: ask the user, then pass --approve-token-use')
        return discover_mod.verify_run(s.env, 'claude', a.verify, a.effort)
    if a.history:
        return {'history':[{k:m.get(k) for k in ('entry', 'status', 'at', 'version')} for m in apply_mod.history(s.store)]}
    if a.rollback:
        return apply_mod.rollback(find_repo(a.repo, a.home), s.store, entry=a.entry, dry_run=a.dry_run)
    if a.apply or (a.dry_run and not a.compare):
        repo=find_repo(a.repo, a.home)
        discovery=s.latest_discovery()
        if a.apply and not a.dry_run:
            if not a.plan_sha256: raise PolicyError('plan_sha256_required: run --dry-run and get the user\'s approval first')
            result=apply_mod.apply(repo, s.proposal(), a.plan_sha256, s.store, discovery=discovery, research=s.research())
            result['next']=['python3 -B -m ai_policy.paseo check   # then sync --dry-run if profiles differ', 'commit the policy change in the repository']
            return result
        plan=apply_mod.build_plan(repo, s.proposal(), discovery)[0]
        return plan
    # default and --compare
    repo=find_repo(a.repo, a.home)
    if a.compare:
        discovery, changes=s.latest_discovery(), []
    else:
        discovery, changes=s.scan()
    result=s.compare(repo, discovery, changes)
    if not a.compare: result['scan']=_summary(discovery, changes)
    result['applied']=False
    return result

def main(argv=None):
    try: result=run(argv)
    except PolicyError as e:
        print(json.dumps({'error':str(e)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get('errors') else 0
