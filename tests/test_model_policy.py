"""model-policy-update: discovery, research checks, comparison, report, apply and rollback.

Everything runs on fixtures: fake command output, fake caches, invented model ids and figures. No model, network or real HOME is used."""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from datetime import date, datetime, timezone
from unittest import mock

from ai_policy.bundle import PolicyError
from ai_policy.model_policy import apply, cli, compare, discover, report, research
from ai_policy.model_policy.store import Store
from ai_policy.routing import load_config, route

from tests import ASSIGNMENTS

ROOT=Path(__file__).resolve().parents[1]
SKILL=ROOT/'skills'/'model-policy-update'
NOW=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
TODAY=NOW[:10]

def skill_json(name): return json.loads((SKILL/'config'/name).read_text(encoding='utf-8'))

class FakeMachine:
    """Command output and files of an invented machine."""
    def __init__(self, home, tools=('claude', 'codex', 'paseo'), claude_login=True, daemon=True, paseo_models=True):
        self.home, self.tools, self.claude_login, self.daemon, self.paseo_models=Path(home), set(tools), claude_login, daemon, paseo_models
        self.calls=[]
        self.claude_models=['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2']
        self.write_caches()
    def write_caches(self):
        cache=self.home/'.claude/cache/model-catalog'; cache.mkdir(parents=True, exist_ok=True)
        models=[{'id':i, 'name':i, 'section':'main', 'thinking':{'effort_options':[{'id':e} for e in ('low', 'medium', 'high')]},
                 'runtime':{'max_input_tokens':1000}} for i in self.claude_models]
        (cache/'11111111-secret-account-cc.json').write_text(json.dumps({'fetchedAt':int(datetime.now(timezone.utc).timestamp()*1000),
                                                                        'catalog':{'config':{'models':models}}}))
        (self.home/'.codex').mkdir(exist_ok=True)
        (self.home/'.codex/models_cache.json').write_text(json.dumps({'fetched_at':NOW, 'models':[
            {'slug':s, 'visibility':v, 'supported_in_api':True, 'context_window':100,
             'supported_reasoning_levels':[{'effort':e} for e in ('low', 'medium', 'high', 'xhigh')]}
            for s, v in (('gpt-6-luna', 'list'), ('gpt-6.1-terra', 'list'), ('gpt-6.2-sol', 'list'), ('gpt-6.2-astra', 'list'), ('gpt-hidden', 'hide'))]}))
    def which(self, name): return '/fake/bin/'+name if name in self.tools else None
    def run(self, argv):
        self.calls.append(argv)
        name, args=Path(argv[0]).name, argv[1:]
        if args==['--version']: return 0, '%s 9.8.7 (build)'%name
        if name=='claude' and args==['auth', 'status']:
            return 0, json.dumps({'loggedIn':self.claude_login, 'authMethod':'claude.ai', 'email':'person@example.com', 'orgId':'org-123', 'orgName':'Secret Org'})
        if name=='codex' and args==['login', 'status']: return 0, 'Logged in using ChatGPT'
        if name=='paseo':
            if not self.daemon: return 1, 'Error: cannot connect to daemon'
            if args[:2]==['daemon', 'status']:
                return 0, json.dumps({'daemonVersion':'9.8.7', 'connectedDaemon':'reachable', 'hostname':'secret-host', 'serverId':'srv_secret'})
            if args[:2]==['provider', 'ls']:
                return 0, json.dumps([{'provider':'claude', 'status':'available', 'enabled':'Enabled'}, {'provider':'codex', 'status':'available', 'enabled':'Enabled'}])
            if args[:2]==['provider', 'models']:
                if not self.paseo_models: return 1, 'error'
                ids=self.claude_models[:3] if args[2]=='claude' else ['gpt-6-luna', 'gpt-6.1-terra', 'gpt-6.2-sol']
                return 0, json.dumps([{'id':i, 'thinkingOptionIds':['low', 'medium', 'high'], 'description':'Latest release'} for i in ids])
        return 1, ''
    def env(self, **extra): return discover.Environment(home=self.home, run=self.run, which=self.which, env=dict(extra))

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve(); self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home=self.tmp/'home'; self.home.mkdir()
        self.policy=self.home/'.config/ai-agent-policy/model-policy/assignments.json'; self.policy.parent.mkdir(parents=True)
        shutil.copy(ASSIGNMENTS, self.policy)
        self.original=self.policy.read_bytes()
        self.store=Store(self.home)
        patcher=mock.patch.object(discover, 'PASEO_APP', self.tmp/'no-app'); patcher.start(); self.addCleanup(patcher.stop)
    def scan(self, **kw):
        machine=FakeMachine(self.home, **kw)
        return machine, discover.discover(skill_json('agents.json'), machine.env())
    def agent(self, found, name): return next(a for a in found['agents'] if a['id']==name)

class DiscoveryTests(Base):
    def test_reads_versions_sign_in_and_models(self):
        _, found=self.scan()
        claude=self.agent(found, 'claude')
        self.assertEqual((claude['status'], claude['auth'], claude['billing'], claude['version']), ('AVAILABLE', 'AVAILABLE', 'subscription', '9.8.7'))
        self.assertEqual([m['id'] for m in claude['models']], ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2'])
        self.assertEqual(claude['models'][0]['efforts'], ['low', 'medium', 'high'])
        self.assertFalse(claude['models'][3]['paseo'])          # announced locally, Paseo does not offer it yet
        codex=self.agent(found, 'codex')
        self.assertEqual({m['id']:m['status'] for m in codex['models']}['gpt-hidden'], 'UNSUPPORTED')
        self.assertEqual(found['paseo']['daemon'], 'AVAILABLE')

    def test_no_secret_or_identity_is_kept(self):
        _, found=self.scan()
        text=json.dumps(found)
        for secret in ('person@example.com', 'org-123', 'Secret Org', 'secret-host', 'srv_secret', 'secret-account', str(self.home)):
            self.assertNotIn(secret, text)

    def test_no_model_is_run(self):
        machine, _=self.scan()
        self.assertFalse([c for c in machine.calls if '-p' in c or 'exec' in c])

    def test_missing_provider_expired_sign_in_and_dead_daemon(self):
        _, found=self.scan(tools=('claude', 'paseo'), claude_login=False, daemon=False)
        self.assertEqual(self.agent(found, 'codex')['status'], 'UNAVAILABLE')
        self.assertEqual(self.agent(found, 'gemini')['status'], 'UNAVAILABLE')
        claude=self.agent(found, 'claude')
        self.assertEqual(claude['status'], 'AUTH_REQUIRED')
        self.assertTrue(all(m['status']=='AUTH_REQUIRED' for m in claude['models']))
        self.assertEqual(found['paseo']['daemon'], 'UNAVAILABLE')
        self.assertIsNone(discover.paseo_snapshot(found))

    def test_new_models_and_version_changes_are_noticed(self):
        _, before=self.scan()
        machine=FakeMachine(self.home); machine.claude_models=machine.claude_models+['claude-opus-6']; machine.write_caches()
        after=discover.discover(skill_json('agents.json'), machine.env())
        self.assertIn('model_added:claude-opus-6', discover.changes(before, after))
        self.assertEqual(discover.changes(after, after), [])

    def test_requested_and_actual_model_mismatch(self):
        self.assertEqual(discover.mismatch('claude-opus-5-6', ['claude-opus-5-6-20261221']), 'match')
        self.assertEqual(discover.mismatch('claude-opus-5-6', ['claude-opus-5-5']), 'mismatch')
        self.assertEqual(discover.mismatch('claude-opus-5-6', []), 'UNVERIFIED')
        env=discover.Environment(home=self.home, which=lambda n: '/fake/claude', env={},
                                 run=lambda argv: (0, json.dumps({'result':'OK', 'modelUsage':{'claude-opus-5-5':{}}})))
        self.assertEqual(discover.verify_run(env, 'claude', 'claude-opus-5-6')['result'], 'mismatch')
        self.assertEqual(discover.verify_run(env, 'codex', 'gpt-6-luna')['result'], 'UNVERIFIED')

    def test_recent_model_ids_come_from_session_logs_only_as_ids(self):
        machine=FakeMachine(self.home)
        logs=self.home/'.claude/projects/p'; logs.mkdir(parents=True)
        (logs/'s.jsonl').write_text(json.dumps({'type':'assistant', 'message':{'model':'claude-sonnet-5-6', 'usage':{}, 'content':'private text'}})+'\n')
        found=discover.discover(skill_json('agents.json'), machine.env())
        self.assertEqual(self.agent(found, 'claude')['observed_models'], ['claude-sonnet-5-6'])
        self.assertNotIn('private text', json.dumps(found))

def fixture_research(**extra):
    data={'schema':1, 'collected_at':NOW,
          'sources':[{'id':'s1', 'url':'https://example.com/official', 'kind':'official', 'accessed':TODAY},
                     {'id':'b1', 'url':'https://example.com/bench', 'kind':'independent_benchmark', 'accessed':TODAY},
                     {'id':'c1', 'url':'https://example.com/forum', 'kind':'community', 'accessed':TODAY}],
          'models':[{'provider':'anthropic', 'model_id':'claude-sonnet-5-6', 'status':'ga', 'sources':['s1']}],
          'pricing':[{'model_id':m, 'input':i, 'output':o, 'cache_read':None, 'cache_write':None, 'sources':['s1']}
                     for m, i, o in (('claude-sonnet-5-6', 2, 10), ('gpt-6-luna', 0.1, 0.5), ('gpt-6.1-terra', 1, 5))],
          'benchmarks':[], 'subscriptions':[], 'reliability':[], 'changes':[], 'gaps':[]}
    data.update(extra)
    return data

def bench(model, metric, value, effort='high', version='v1'):
    return {'metric':metric, 'model_id':model, 'effort':effort, 'value':value, 'version':version, 'harness':'h', 'confidence':'high', 'sources':['b1']}

def measured(sonnet, luna, terra=50, sonnet_cost=1.5):
    rows=[bench(m, 'cost_per_task', v) for m, v in (('claude-sonnet-5-6', sonnet_cost), ('gpt-6-luna', 1.0), ('gpt-6.1-terra', 1.2))]
    for metric in ('artificial_analysis_intelligence', 'artificial_analysis_coding', 'terminal_bench'):
        rows+=[bench('claude-sonnet-5-6', metric, sonnet), bench('gpt-6-luna', metric, luna), bench('gpt-6.1-terra', metric, terra)]
    return fixture_research(benchmarks=rows)

class ResearchTests(Base):
    def test_fixture_is_valid_and_problems_are_named(self):
        self.assertEqual(research.validate(fixture_research()), [])
        broken=fixture_research(benchmarks=[dict(bench('m', 'x', 1), sources=['missing']), dict(bench('m', 'x', 1), sources=['c1']),
                                            dict(bench('m', 'x', 1), value='high')])
        text=' | '.join(research.validate(broken))
        for expected in ('needs source ids', 'community sources cannot carry a score', 'value must be a number'): self.assertIn(expected, text)
        leaked=fixture_research(gaps=[{'item':'k', 'reason':'sk-'+'a'*30, 'action':'-'}])
        self.assertIn('credential', ' '.join(research.validate(leaked)))

    def test_identities_and_credentials_in_research_are_refused(self):
        for bad in ('https://user:pw@example.com/x', 'https://example.com/x?access_token=abc', 'ask person@example.com', 'see /Users/someone/notes'):
            with self.subTest(bad):
                self.assertTrue(research.validate(fixture_research(gaps=[{'item':'x', 'reason':bad, 'action':'-'}])))

    def test_agent_level_scores_count_only_in_the_native_agent(self):
        evaluation=skill_json('evaluation.json')
        rows=[dict(bench('claude-sonnet-5-6', 'artificial_analysis_coding_agent', 50), harness='Claude Code'),
              dict(bench('gpt-6-luna', 'artificial_analysis_coding_agent', 40), harness='Codex'),
              dict(bench('gpt-6.1-terra', 'artificial_analysis_coding_agent', 99), harness='Claude Code')]
        table=compare.scores(fixture_research(benchmarks=rows), evaluation)
        self.assertEqual(set(table['coding']), {('claude-sonnet-5-6', 'high'), ('gpt-6-luna', 'high')})

    def test_incremental_merge_keeps_old_rows_and_reports_changes(self):
        old=fixture_research(collected_at='2026-01-01')
        new=fixture_research(pricing=[{'model_id':'gpt-6-luna', 'input':0.2, 'output':0.5, 'sources':['s1']}],
                             models=[{'provider':'openai', 'model_id':'gpt-7-luna', 'status':'ga', 'sources':['s1']}])
        merged=research.merge(old, new)
        self.assertEqual(len(merged['pricing']), 3)
        self.assertEqual(research.validate(merged), [])
        kinds={d['type'] for d in research.differences(old, merged)}
        self.assertEqual(kinds, {'new_model', 'price_changed'})
        self.assertEqual(len(research.merge(old, new, full=True)['pricing']), 1)
        self.assertEqual(research.differences(merged, merged), [])

    def test_stale_and_missing_research(self):
        self.assertTrue(research.status(None)['missing'])
        state=research.status(fixture_research(collected_at='2026-01-01'), today=date(2026, 3, 1))
        self.assertEqual(state['last_researched'], '2026-01-01')
        self.assertIn('pricing', state['stale_sections'])

class CompareTests(Base):
    def run_compare(self, data, pins=None, discovery=None):
        if discovery is None: _, discovery=self.scan()
        config=load_config(self.policy)
        result=compare.compare(config, skill_json('evaluation.json'), skill_json('tasks.json'), data, discovery, pins,
                               claude_catalog={}, model_catalog={}, snapshot=None)
        return config, result, compare.proposals(config, result)

    def test_new_version_of_a_policy_family_is_not_called_a_pilot(self):
        _, found=self.scan()
        data=fixture_research(changes=[{'provider':'anthropic', 'model_id':m, 'change':'new', 'date':TODAY, 'sources':['s1']}
                                       for m in ('claude-sonnet-9', 'gemini-9-nova')])
        config, result, _=self.run_compare(data, discovery=found)
        text=report.render(config=config, evaluation=skill_json('evaluation.json'), comparison=result, research=data)
        rows={l.split('|')[2].strip():l for l in text.splitlines() if l.startswith('| anthropic | ')}
        self.assertIn('자동 해석', rows['claude-sonnet-9']); self.assertIn('EXPERIMENTAL', rows['gemini-9-nova'])
        self.assertIn('시범 운영 대상: gemini-9-nova', text)

    def test_every_task_maps_to_the_policy(self):
        config=load_config(self.policy)
        for spec in skill_json('tasks.json')['tasks']:
            key=next(s for s in ('role', 'level', 'task_type') if s in spec)
            known={'role':config['roles'], 'level':{int(k) for k in config['levels']}, 'task_type':config['task_types']}[key]
            self.assertIn(spec[key], known, spec['task'])

    def test_no_measurements_means_no_proposal(self):
        _, result, (ops, _)=self.run_compare(fixture_research())
        self.assertEqual(ops, [])
        self.assertTrue(all(r['change_blocked']=='insufficient_data' for r in result['rows']))

    def test_better_measured_model_is_proposed(self):
        _, result, (ops, _)=self.run_compare(measured(sonnet=90, luna=40))
        bugfix=next(op for op in ops if op.get('task_type')=='bugfix')
        self.assertEqual(bugfix['entries'][0], ['sonnet', 'high'])
        self.assertIn('coverage', bugfix['why'])

    def test_much_costlier_choice_is_shown_but_not_proposed(self):
        config, result, (ops, _)=self.run_compare(measured(sonnet=90, luna=40, terra=41, sonnet_cost=9))
        self.assertFalse([op for op in ops if (op.get('entry') or op['entries'][0])[0]=='sonnet' and op.get('task_type')=='bugfix'])
        row=next(r for r in result['rows'] if r.get('task_type')=='bugfix')
        self.assertEqual((row['quality_option']['alias'], row['quality_option']['cost_ratio']), ('sonnet', 9.0))
        text=report.render(config=config, evaluation=skill_json('evaluation.json'), comparison=result, research=measured(90, 40), ops=ops)
        self.assertIn('품질 대안', text)

    def test_cheaper_but_much_weaker_choice_is_not_proposed(self):
        data=measured(sonnet=90, luna=20, terra=20, sonnet_cost=50)
        for b in data['benchmarks']:
            if b['metric']=='cost_per_task': b['value']={'claude-sonnet-5-6':50.0, 'gpt-6-luna':0.1, 'gpt-6.1-terra':0.1}[b['model_id']]
        _, _, (ops, _)=self.run_compare(data)
        self.assertFalse([op for op in ops if op.get('task_type')=='requirements'])

    def test_review_routes_keep_the_reviewing_family(self):
        _, result, _=self.run_compare(measured(sonnet=100, luna=40, sonnet_cost=1.0))
        for row in result['rows']:
            if row.get('task_type') in ('code_review_claude', 'security_review') and row['recommended']:
                tool=load_config(self.policy)['models'][row['current']['alias']]['tool']
                self.assertEqual(load_config(self.policy)['models'][row['recommended']['alias']]['tool'], tool)

    def test_shared_route_with_a_task_that_keeps_it_is_left_alone(self):
        config=load_config(self.policy)
        rows=[{'task':'a', 'task_type':'docs', 'change_blocked':None, 'current':{'alias':'luna', 'effort':'medium', 'score':0.1},
               'recommended':{'alias':'sonnet', 'effort':'low', 'score':0.9, 'coverage':1, 'confidence':'high'}},
              {'task':'b', 'task_type':'docs', 'change_blocked':'already_best', 'current':{}, 'recommended':None}]
        ops, conflicts=compare.proposals(config, {'rows':rows})
        self.assertEqual(ops, [])
        self.assertEqual(conflicts[0]['value'], 'docs')

    def test_premium_last_resort_and_unverified_models_are_never_proposed(self):
        data=measured(sonnet=50, luna=50)
        for metric in ('artificial_analysis_intelligence', 'artificial_analysis_coding', 'terminal_bench'):
            data['benchmarks']+=[bench('claude-opus-5-6', metric, 100), bench('claude-fable-5-2', metric, 100)]
        _, _, (ops, _)=self.run_compare(data)
        chosen={(op.get('entry') or op['entries'][0])[0] for op in ops}
        self.assertFalse(chosen & {'opus', 'fable', 'astra'})

    def test_pins_are_respected(self):
        pins={'models':{}, 'routes':[], 'task_routes':['bugfix']}
        _, result, (ops, _)=self.run_compare(measured(sonnet=90, luna=40), pins=pins)
        self.assertFalse([op for op in ops if op.get('task_type')=='bugfix'])
        self.assertEqual(next(r for r in result['rows'] if r.get('task_type')=='bugfix')['change_blocked'], 'user_pinned')

    def test_orchestrators_stay_on_claude(self):
        _, result, _=self.run_compare(measured(sonnet=10, luna=100, terra=100))
        root=next(r for r in result['rows'] if r.get('role')=='root_orchestrator')
        self.assertTrue(root['recommended'] is None or root['recommended']['alias'] in ('sonnet', 'opus'))

    def test_new_local_model_is_experimental_not_adopted(self):
        machine=FakeMachine(self.home); machine.claude_models+=['claude-nova-1']; machine.write_caches()
        found=discover.discover(skill_json('agents.json'), machine.env())
        _, result, (ops, _)=self.run_compare(fixture_research(), discovery=found)
        self.assertEqual(result['states']['claude-nova-1']['state'], 'EXPERIMENTAL')
        self.assertEqual(ops, [])

    def test_report_has_nine_tables_and_no_invented_values(self):
        _, found=self.scan()
        data=fixture_research()
        config, result, (ops, conflicts)=self.run_compare(data, discovery=found)
        text=report.render(config=config, evaluation=skill_json('evaluation.json'), comparison=result, research=data, discovery=found,
                           ops=ops, conflicts=conflicts, research_status=research.status(data),
                           notes=[{'subject':'example', 'note':'remember this', 'action':'check'}])
        for n in range(1, 10): self.assertIn('## %d. '%n, text)
        for title in ('## 요약', '## 출처', '자료 부족', '변경 제안 없음', '운영 이력: example'): self.assertIn(title, text)

class ApplyTests(Base):
    def proposal(self, *ops, reason='test change'):
        return {'schema':1, 'base_sha256':apply.sha(self.policy.read_bytes()), 'reason':reason, 'operations':list(ops)}
    ROUTE={'op':'set_task_route', 'task_type':'bugfix', 'entries':[['sonnet', 'high'], ['luna', 'high']]}
    def plan(self, *ops, **kw): return apply.build_plan(self.proposal(*ops, **kw), home=self.home)[0]
    def do(self, *ops, discovery=None):
        proposal=self.proposal(*ops)
        digest=apply.build_plan(proposal, discovery, home=self.home)[0]['plan_sha256']
        return apply.apply(proposal, digest, self.store, discovery=discovery, home=self.home)

    def test_dry_run_changes_nothing_and_shows_only_the_changed_lines(self):
        plan=self.plan(self.ROUTE)
        self.assertEqual(plan['errors'], [])
        self.assertEqual(self.policy.read_bytes(), self.original)
        changed=[l for l in plan['diff'].splitlines() if l[:1] in '+-' and l[:3] not in ('+++', '---')]
        self.assertEqual(len(changed), 5)

    def test_apply_needs_the_approved_hash(self):
        with self.assertRaises(PolicyError): apply.apply(self.proposal(self.ROUTE), 'guess', self.store, home=self.home)
        self.assertEqual(self.policy.read_bytes(), self.original)

    def test_apply_persists_bumps_version_and_routes(self):
        result=self.do(self.ROUTE)
        self.assertTrue(result['applied'])
        config=load_config(self.policy)
        self.assertEqual(route(config, host='paseo', task_type='bugfix')['alias'], 'sonnet')
        self.assertEqual(config['version'].split('.')[-1], str(int(json.loads(self.original)['version'].split('.')[-1])+1))
        self.assertEqual(config['changelog'][0]['change'], 'test change')
        before, after=json.loads(self.original), json.loads(self.policy.read_bytes())
        self.assertEqual(set(before), set(after))
        self.assertEqual({k for k in before if before[k]!=after[k]}, {'version', 'changelog', 'task_routes'})
        meta=apply.history(self.store)[-1]
        self.assertEqual((meta['status'], meta['approval']['plan_sha256']), ('applied', result['plan_sha256']))

    def test_unsupported_model_effort_and_missing_route_are_refused(self):
        cases={'unsupported_model_id':{'op':'set_model_id', 'alias':'opus', 'id':'claude-sonnet-9'},
               'no_operations':None,
               'does not support effort':{'op':'set_task_route', 'task_type':'bugfix', 'entries':[['sonnet', 'ultra']]},
               'unknown model':{'op':'set_task_route', 'task_type':'bugfix', 'entries':[['nova', 'high']]},
               'is disabled':{'op':'set_model_enabled', 'alias':'sonnet', 'enabled':False},
               'falls back to itself':{'op':'set_fallbacks', 'alias':'sonnet', 'fallbacks':['sonnet']},
               'new fallback cycle':{'op':'set_fallbacks', 'alias':'sol', 'fallbacks':['opus', 'terra']}}
        for expected, op in cases.items():
            with self.subTest(expected):
                if expected=='new fallback cycle':
                    errors=apply.build_plan(self.proposal(op, {'op':'set_fallbacks', 'alias':'terra', 'fallbacks':['sol']}), home=self.home)[0]['errors']
                    self.assertTrue(any(expected in e for e in errors), errors)
                    continue
                try: errors=self.plan(*([op] if op else []))['errors']
                except PolicyError as e: errors=[str(e)]
                self.assertTrue(any(expected in e for e in errors), errors)
        self.assertEqual(self.policy.read_bytes(), self.original)

    def test_model_missing_on_this_machine_is_refused(self):
        _, found=self.scan()
        plan=apply.build_plan(self.proposal({'op':'set_model_id', 'alias':'sonnet', 'id':'claude-sonnet-9-9'}), found, home=self.home)[0]
        self.assertTrue(any('not available on this machine' in e for e in plan['errors']), plan['errors'])

    def test_only_model_selection_can_change(self):
        old=load_config(self.policy)
        for key, value in (('limits', {}), ('escalation', {}), ('hosts', {}), ('review_mode', {})):
            new=dict(old, **{key:value})
            errors, _=apply.validate(old, new)
            self.assertTrue(any('change outside model selection' in e for e in errors), key)
        with self.assertRaises(PolicyError): self.plan({'op':'set_limits', 'value':1})

    def test_concurrent_edit_stops_the_apply(self):
        proposal=self.proposal(self.ROUTE)
        digest=apply.build_plan(proposal, home=self.home)[0]['plan_sha256']
        edited=self.original.replace(b'"schema": 1,', b'"schema": 1, ', 1)
        self.policy.write_bytes(edited)
        with self.assertRaises(PolicyError): apply.apply(proposal, digest, self.store, home=self.home)
        self.assertEqual(self.policy.read_bytes(), edited)

    def test_edit_during_the_write_is_not_overwritten(self):
        proposal=self.proposal(self.ROUTE)
        digest=apply.build_plan(proposal, home=self.home)[0]['plan_sha256']
        real=apply.build_plan
        def plan_then_edit(*a, **kw):
            out=real(*a, **kw); self.policy.write_bytes(self.original+b'\n'); return out
        with mock.patch.object(apply, 'build_plan', plan_then_edit):
            with self.assertRaises(PolicyError): apply.apply(proposal, digest, self.store, home=self.home)
        self.assertEqual(self.policy.read_bytes(), self.original+b'\n')
        self.assertEqual(apply.history(self.store)[-1]['status'], 'failed')

    def test_failed_verification_restores_the_old_file(self):
        proposal=self.proposal(self.ROUTE)
        digest=apply.build_plan(proposal, home=self.home)[0]['plan_sha256']
        real=apply.route_check
        calls=[]
        def broken(config):
            calls.append(1)
            return real(config) if len(calls)==1 else ['injected failure']
        with mock.patch.object(apply, 'route_check', broken):
            with self.assertRaises(PolicyError): apply.apply(proposal, digest, self.store, home=self.home)
        self.assertEqual(self.policy.read_bytes(), self.original)

    def test_rollback_restores_bytes_and_refuses_after_user_edits(self):
        self.do(self.ROUTE)
        applied=self.policy.read_bytes()
        self.assertFalse(apply.rollback(self.store, dry_run=True, home=self.home)['rolled_back'])
        self.assertEqual(self.policy.read_bytes(), applied)
        self.policy.write_bytes(applied+b'\n')
        with self.assertRaises(PolicyError): apply.rollback(self.store, home=self.home)
        self.policy.write_bytes(applied)
        self.assertTrue(apply.rollback(self.store, home=self.home)['rolled_back'])
        self.assertEqual(self.policy.read_bytes(), self.original)
        with self.assertRaises(PolicyError): apply.rollback(self.store, home=self.home)

    def test_history_is_private(self):
        self.do(self.ROUTE)
        self.assertEqual(os.stat(self.store.root).st_mode & 0o077, 0)
        for p in self.store.root.rglob('*.json'): self.assertEqual(os.stat(p).st_mode & 0o077, 0, p)

class CliTests(Base):
    def call(self, *argv, machine=None):
        machine=machine or FakeMachine(self.home)
        return cli.run(['--home', str(self.home), *argv], env=machine.env())

    def test_default_run_reports_without_changing_anything(self):
        result=self.call()
        self.assertFalse(result['applied'])
        self.assertTrue(Path(result['report']).is_file())
        self.assertEqual(result['research']['missing'], True)
        self.assertEqual(self.policy.read_bytes(), self.original)
        self.assertEqual(self.call()['scan']['changes'], [])

    def test_merge_compare_dry_run_apply_rollback(self):
        data=self.tmp/'research.json'; data.write_text(json.dumps(measured(sonnet=90, luna=40)))
        self.assertFalse(self.call('--research', '--merge', str(data), '--dry-run')['stored'])
        self.assertIsNone(Store(self.home).read('research/latest.json'))
        self.call('--research', '--merge', str(data))
        self.call('--scan')
        self.assertGreater(self.call('--compare')['proposed_changes'], 0)
        plan=self.call('--dry-run')
        self.assertEqual(plan['errors'], [])
        self.assertEqual(self.policy.read_bytes(), self.original)
        with self.assertRaises(PolicyError): self.call('--apply')
        self.assertTrue(self.call('--apply', '--plan-sha256', plan['plan_sha256'])['applied'])
        self.assertNotEqual(self.policy.read_bytes(), self.original)
        self.call('--rollback')
        self.assertEqual(self.policy.read_bytes(), self.original)

    def test_token_using_actions_need_explicit_approval(self):
        with self.assertRaises(PolicyError): self.call('--verify', 'claude-opus-5-6')
        with self.assertRaises(PolicyError): self.call('--eval', '--include-paid')
        self.assertEqual(self.call('--eval')['runs_executed'], 0)
        self.assertFalse(self.call('--due')['scheduled'])

    def test_bad_research(self):
        bad=self.tmp/'bad.json'; bad.write_text('{"schema": 2}')
        with self.assertRaises(PolicyError): self.call('--research', '--merge', str(bad))

if __name__=='__main__': unittest.main()
