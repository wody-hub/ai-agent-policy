"""Rules in the repository, model assignments on the machine: joining, first installation, guidance, import, rollback. Fixtures only."""
import copy
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import unittest
from unittest import mock

from ai_policy import assignments, globalblocks as gb, routing, skills
from ai_policy.bundle import PolicyError
from ai_policy.model_policy import apply, cli, guidance, initial
from ai_policy.model_policy.store import Store
from tests import ASSIGNMENTS
from tests.test_model_policy import Base, FakeMachine, fixture_research, skill_json

ROOT=Path(__file__).resolve().parents[1]
FAMILY=re.compile(r'\b(sonnet|opus|haiku|fable|luna|terra|astra)\b|\bSol\b|claude-[a-z]+-\d|gpt-\d', re.I)
MINE='# 개인 지침\n\n내 규칙은 그대로 남아야 한다.\n'

def sample(): return json.loads(ASSIGNMENTS.read_text(encoding='utf-8'))

class RepositoryTests(unittest.TestCase):
    def test_nothing_that_is_installed_names_a_model(self):
        files=[p for p in (ROOT/'policy').rglob('*') if p.is_file()]+[p for p in (ROOT/'skills').rglob('*') if p.is_file()]+list((ROOT/'ai_policy').rglob('*.py'))
        self.assertFalse((ROOT/'policy/model-routing.json').exists())
        found={str(p.relative_to(ROOT)):FAMILY.findall(p.read_text(encoding='utf-8'))[:3] for p in files if '__pycache__' not in p.parts and FAMILY.search(p.read_text(encoding='utf-8'))}
        self.assertEqual(found, {})
    def test_documents_name_no_model(self):
        docs=[*ROOT.glob('*.md'), *(ROOT/'docs').glob('*.md')]
        self.assertEqual({p.name:FAMILY.findall(p.read_text(encoding='utf-8'))[:3] for p in docs if FAMILY.search(p.read_text(encoding='utf-8'))}, {})

class JoinTests(unittest.TestCase):
    def test_split_is_the_inverse_of_merge(self):
        rules, local=assignments.load_rules(), sample()
        config=assignments.merge(rules, local)
        self.assertEqual(assignments.split(config, rules), local)
        self.assertEqual(json.loads(assignments.dumps(local)), local)
        self.assertEqual((config['limits'], config['escalation']), (rules['limits'], rules['escalation']))
    def test_a_machine_cannot_change_rules(self):
        rules=assignments.load_rules()
        for change in (lambda l: l['levels']['4'].update(name='easy'), lambda l: l['roles'].pop('lookup'), lambda l: l['hosts'].update(paseo=['gemini']),
                       lambda l: l['hosts'].update(other=['claude']), lambda l: l['paseo_profiles'].update({'l4-critical':{'description':'x'}}), lambda l: l.pop('fallbacks')):
            local=sample(); change(local)
            with self.assertRaises(PolicyError): assignments.merge(rules, local)
        local=sample(); local['limits']={'max_parallel_workers':99}
        self.assertEqual(assignments.merge(rules, local)['limits'], rules['limits'])
    def test_missing_assignments_are_named(self):
        with mock.patch.dict(os.environ, {'AI_POLICY_ASSIGNMENTS':'/nonexistent/assignments.json'}):
            with self.assertRaisesRegex(PolicyError, 'model_assignments_missing'): routing.load_config()

class FreshBase(Base):
    """A machine with the skill but without assignments."""
    def setUp(self):
        super().setUp()
        self.policy.unlink()
        self.claude=self.home/'.claude/CLAUDE.md'; self.codex=self.home/'.codex/AGENTS.md'
        self.machine=FakeMachine(self.home)
        self.claude.write_text(MINE, encoding='utf-8')
    def call(self, *argv): return cli.run(['--home', str(self.home), *argv], env=self.machine.env())
    def research(self):
        prices={'claude-haiku-5-5':(1, 5), 'claude-sonnet-5-6':(3, 15), 'claude-opus-5-6':(5, 25), 'claude-fable-5-2':(8, 40),
                'gpt-6-luna':(1, 4), 'gpt-6.1-terra':(2, 10), 'gpt-6.2-sol':(5, 30), 'gpt-6.2-astra':(9, 60)}
        data=dict(fixture_research(), pricing=[{'model_id':m, 'input':i, 'output':o, 'sources':['s1']} for m, (i, o) in prices.items()], benchmarks=[])
        path=self.tmp/'r.json'; path.write_text(json.dumps(data)); self.call('--research', '--merge', str(path))
    def install(self):
        self.research(); self.call()
        plan=self.call('--dry-run'); self.assertEqual(plan['errors'], [])
        return self.call('--apply', '--plan-sha256', plan['plan_sha256'])

class FirstInstallationTests(FreshBase):
    def test_without_prices_it_asks_for_research_and_writes_nothing(self):
        result=self.call()
        self.assertTrue(result['first_installation'] and result['needs'].startswith('research_needed') and result['proposal'] is None)
        self.assertFalse(self.policy.exists())
        self.assertEqual(self.claude.read_text(encoding='utf-8'), MINE)

    def test_proposal_then_approval_installs_assignments_and_guidance(self):
        self.research(); result=self.call()
        self.assertEqual({r['for']:r['model'] for r in result['assignments'] if r['host']=='claude'}['LEVEL 4'], 'claude-opus-5-6')
        self.assertFalse(self.policy.exists())                       # proposing installs nothing
        plan=self.call('--dry-run')
        self.assertEqual((plan['errors'], plan['first_installation']), ([], True))
        self.assertEqual([g['host'] for g in plan['guidance']], ['claude', 'codex'])
        self.assertFalse(self.policy.exists() or self.codex.exists()); self.assertEqual(self.claude.read_text(encoding='utf-8'), MINE)
        with self.assertRaises(PolicyError): self.call('--apply', '--plan-sha256', '0'*64)
        self.assertTrue(self.call('--apply', '--plan-sha256', plan['plan_sha256'])['applied'])
        self.assertEqual(stat.S_IMODE(self.policy.stat().st_mode), 0o600)
        text=self.claude.read_text(encoding='utf-8')
        self.assertTrue(text.startswith(MINE)); self.assertIn('| LEVEL 4 critical | Opus high |', text)
        self.assertIn('| LEVEL 4 critical | Sol high |', self.codex.read_text(encoding='utf-8'))
        config=routing.load_config(self.policy)
        self.assertEqual(apply.route_check(config), [])
        self.assertEqual(self.call('--dry-run', '--proposal', str(self.unchanged()))['changed'], False)

    def unchanged(self):
        path=self.tmp/'same.json'
        path.write_text(json.dumps({'schema':1, 'base_sha256':apply.sha(self.policy.read_bytes()), 'reason':'same', 'assignments':json.loads(self.policy.read_text())}))
        return path

    def test_rollback_of_the_first_installation_leaves_the_machine_as_it_was(self):
        self.install(); self.call('--rollback')
        self.assertFalse(self.policy.exists() or self.codex.exists())
        self.assertEqual(self.claude.read_text(encoding='utf-8'), MINE)

    def test_no_guidance_leaves_instruction_files_alone(self):
        self.research(); self.call(); plan=self.call('--dry-run', '--no-guidance'); self.assertEqual(plan['guidance'], [])
        self.call('--apply', '--no-guidance', '--plan-sha256', plan['plan_sha256'])
        self.assertTrue(self.policy.exists() and not self.codex.exists()); self.assertEqual(self.claude.read_text(encoding='utf-8'), MINE)

    def test_a_failing_guidance_file_undoes_everything(self):
        self.research(); self.call(); plan=self.call('--dry-run'); real=guidance.write
        def failing(t):
            if t['host']=='codex': raise PolicyError('injected')
            real(t)
        with mock.patch.object(guidance, 'write', failing), self.assertRaisesRegex(PolicyError, 'injected'): self.call('--apply', '--plan-sha256', plan['plan_sha256'])
        self.assertFalse(self.policy.exists() or self.codex.exists()); self.assertEqual(self.claude.read_text(encoding='utf-8'), MINE)
        self.assertEqual(apply.history(Store(self.home))[-1]['status'], 'failed')

    def test_guidance_edited_between_dry_run_and_apply_needs_a_new_approval(self):
        self.research(); self.call(); plan=self.call('--dry-run'); self.claude.write_text(MINE+'추가\n', encoding='utf-8')
        with self.assertRaisesRegex(PolicyError, 'plan_hash_mismatch'): self.call('--apply', '--plan-sha256', plan['plan_sha256'])
        self.assertFalse(self.policy.exists())

    def test_hand_edited_block_is_reported_and_not_overwritten(self):
        self.install(); text=self.claude.read_text(encoding='utf-8').replace('Opus high', 'Opus low'); self.claude.write_text(text, encoding='utf-8')
        plan=self.call('--dry-run', '--proposal', str(self.unchanged()))
        self.assertTrue(any('unrecognized_block' in e for e in plan['errors']), plan['errors'])

class LaterChangeTests(FreshBase):
    def change(self):
        path=self.tmp/'p.json'
        path.write_text(json.dumps({'schema':1, 'base_sha256':apply.sha(self.policy.read_bytes()), 'reason':'try',
                                    'operations':[{'op':'set_level', 'level':1, 'host':'claude', 'entry':['sonnet', 'medium']}]}))
        plan=self.call('--dry-run', '--proposal', str(path)); self.assertEqual(plan['errors'], [])
        return self.call('--apply', '--proposal', str(path), '--plan-sha256', plan['plan_sha256'])
    def test_a_change_reaches_the_guidance_and_rollback_keeps_text_added_since(self):
        self.install(); before=self.claude.read_text(encoding='utf-8'); policy=self.policy.read_bytes()
        self.change(); self.assertIn('| LEVEL 1 simple | Sonnet medium |', self.claude.read_text(encoding='utf-8'))
        self.claude.write_text(self.claude.read_text(encoding='utf-8')+'\n나중에 쓴 메모\n', encoding='utf-8')
        self.call('--rollback')
        self.assertEqual(self.policy.read_bytes(), policy); self.assertEqual(self.claude.read_text(encoding='utf-8'), before+'\n나중에 쓴 메모\n')

class RecoveryTests(FreshBase):
    NOTE='\n나중에 쓴 메모\n'
    def note(self, path=None): path=path or self.claude; path.write_text(path.read_text(encoding='utf-8')+self.NOTE, encoding='utf-8')
    def ready(self): self.research(); self.call(); return self.call('--dry-run')['plan_sha256']
    def untouched(self):
        self.assertFalse(self.policy.exists() or self.codex.exists()); self.assertEqual(self.claude.read_text(encoding='utf-8'), MINE)
        self.assertEqual([p.name for d in (self.claude.parent, self.codex.parent) for p in d.glob('.*.tmp')], [])
    def change(self): return LaterChangeTests.change(self)
    def test_a_line_typed_above_the_seal_counts_as_an_edit(self):
        self.install(); text=self.claude.read_text(encoding='utf-8')
        self.claude.write_text(text.replace('\n\n<!-- rendered-body', '\n- 내 규칙\n<!-- rendered-body'), encoding='utf-8')
        plan=self.call('--dry-run', '--proposal', str(FirstInstallationTests.unchanged(self)))
        self.assertTrue(any('unrecognized_block' in e for e in plan['errors']), plan['errors'])
    def test_first_installation_rolls_back_around_text_added_since(self):
        for original in (MINE, '끝 줄바꿈 없음', ''):
            with self.subTest(original):
                self.claude.write_text(original, encoding='utf-8'); self.install(); self.note(); self.note(self.codex); self.call('--rollback')
                self.assertFalse(self.policy.exists())
                text=self.claude.read_text(encoding='utf-8')
                self.assertTrue(text.startswith(original) and text.endswith(self.NOTE) and 'ai-agent-policy' not in text, text)
                self.assertEqual(self.codex.read_text(encoding='utf-8'), self.NOTE); self.codex.unlink()
    def test_text_inside_a_block_stops_the_rollback_and_changes_nothing(self):
        self.install(); self.claude.write_text(self.claude.read_text(encoding='utf-8').replace('Opus high', 'Opus low'), encoding='utf-8')
        before=(self.claude.read_bytes(), self.codex.read_bytes(), self.policy.read_bytes())
        with self.assertRaisesRegex(PolicyError, 'guidance_modified_after_apply'): self.call('--rollback')
        self.assertEqual((self.claude.read_bytes(), self.codex.read_bytes(), self.policy.read_bytes()), before)
    def test_an_apply_or_rollback_that_died_midway_can_be_rolled_back(self):
        class Died(BaseException): pass
        plan=self.ready(); real=guidance.write
        def dying(t):
            if t['host']=='codex': raise Died
            real(t)
        with mock.patch.object(guidance, 'write', dying), mock.patch.object(guidance, 'put_back', side_effect=Died), self.assertRaises(Died): self.call('--apply', '--plan-sha256', plan)
        store=Store(self.home); name=apply.history(store)[-1]['entry']; meta=store.read('history/%s/meta.json'%name)
        store.write_json('history/%s/meta.json'%name, dict(meta, status='applying'))
        self.assertIn('ai-agent-policy', self.claude.read_text(encoding='utf-8'))
        self.policy.unlink(missing_ok=True)     # as after a rollback that died once the assignments were back
        self.call('--rollback'); self.untouched()
    def test_a_write_that_fails_after_it_took_effect_is_undone(self):
        plan=self.ready(); real=gb._sync_dir; calls=[]
        def once(p):
            calls.append(p)
            if len(calls)==1: raise OSError('injected')
            real(p)
        with mock.patch.object(gb, '_sync_dir', once), self.assertRaisesRegex(OSError, 'injected'): self.call('--apply', '--plan-sha256', plan)
        self.untouched()
    def test_a_new_file_that_cannot_be_written_is_not_left_behind(self):
        plan=self.ready()
        with mock.patch.object(guidance.os, 'link', side_effect=OSError('no space')), self.assertRaisesRegex(OSError, 'no space'): self.call('--apply', '--plan-sha256', plan)
        self.untouched()
    def test_a_file_the_change_never_wrote_does_not_block_its_rollback(self):
        self.install(); policy=self.policy.read_bytes(); claude=self.claude.read_bytes(); self.change()
        edited=self.codex.read_text(encoding='utf-8').replace('Sol high', 'Sol low'); self.codex.write_text(edited, encoding='utf-8')
        self.call('--rollback')
        self.assertEqual((self.policy.read_bytes(), self.claude.read_bytes()), (policy, claude)); self.assertEqual(self.codex.read_text(encoding='utf-8'), edited)
    def test_blocks_that_were_not_there_before_do_not_survive_a_rollback(self):
        self.research(); self.call(); plan=self.call('--dry-run', '--no-guidance'); self.call('--apply', '--no-guidance', '--plan-sha256', plan['plan_sha256'])
        policy=self.policy.read_bytes(); self.change(); self.note(); self.call('--rollback')
        self.assertEqual(self.policy.read_bytes(), policy); self.assertEqual(self.claude.read_text(encoding='utf-8'), MINE+self.NOTE)
    def test_the_machine_file_cannot_bring_its_own_rules(self):
        own=assignments.merge(assignments.load_rules(), sample()); own['limits']['max_parallel_workers']=99
        self.policy.write_text(json.dumps(own))
        with mock.patch.dict(os.environ, {'AI_POLICY_ASSIGNMENTS':str(self.policy)}), self.assertRaisesRegex(PolicyError, 'assignments_carry_rules'): routing.load_config()
        with self.assertRaisesRegex(PolicyError, 'assignments_carry_rules'): self.call('--compare')
        self.assertEqual(routing.load_config(self.policy)['limits']['max_parallel_workers'], 99)     # an explicitly named file, as --config

class InitialTests(FreshBase):
    def propose(self, keep=('claude', 'codex'), only=None, paseo=True, research=None):
        self.research(); found=self.machine_scan()
        found['agents']=[a for a in found['agents'] if a['id'] in keep]
        if only:
            for a in found['agents']: a['models']=[m for m in a['models'] if any(f in m['id'] for f in only)]
        found['paseo']['installed']=paseo
        data=research if research is not None else Store(self.home).read('research/latest.json')
        out=initial.propose(found, data, skill_json('evaluation.json'))
        config=routing.check_config(assignments.merge(assignments.load_rules(), out['assignments']))
        self.assertEqual(apply.route_check(config), [])
        return config
    def machine_scan(self):
        from ai_policy.model_policy import discover
        return discover.discover(skill_json('agents.json'), self.machine.env())
    def test_every_kind_of_machine_gets_a_working_set(self):
        for name, kw, hosts in (('both', {}, {'claude', 'codex', 'paseo'}), ('claude', {'keep':('claude',), 'paseo':False}, {'claude'}), ('codex', {'keep':('codex',), 'paseo':False}, {'codex'}),
                                ('one tool with paseo', {'keep':('claude',)}, {'claude', 'paseo'}), ('one family', {'keep':('claude',), 'only':('sonnet',), 'paseo':False}, {'claude'}),
                                ('two families', {'keep':('claude',), 'only':('sonnet', 'opus'), 'paseo':False}, {'claude'}), ('three', {'keep':('claude',), 'only':('sonnet', 'opus', 'haiku')}, {'claude', 'paseo'})):
            with self.subTest(name): self.assertEqual(set(self.propose(**kw)['hosts']), hosts)
    def test_premium_models_never_start_ordinary_work_even_when_they_measure_best(self):
        self.research(); data=Store(self.home).read('research/latest.json')
        data['benchmarks']=[{'metric':m, 'model_id':i, 'effort':'high', 'value':v, 'version':'1', 'harness':'h', 'confidence':'high', 'sources':['b1']}
                            for m in ('artificial_analysis_intelligence', 'swe_bench_pro', 'terminal_bench', 'long_context', 'code_review_recall')
                            for i, v in (('claude-opus-5-6', 95), ('claude-fable-5-2', 99), ('claude-sonnet-5-6', 40), ('gpt-6.1-terra', 41), ('gpt-6.2-sol', 96))]
        config=self.propose(research=data)
        for level in '123':
            for host in config['hosts']: self.assertIn(config['models'][config['levels'][level][host][0]]['tier'], ('economy', 'standard'))
        for entries in config['task_routes'].values():
            for alias, _ in entries: self.assertIn(config['models'][alias]['tier'], ('economy', 'standard'))
    def test_codex_alone_with_paseo_keeps_the_security_review_block(self):
        config=self.propose(keep=('codex',))
        self.assertIsNone(routing.route(config, host='paseo', task_type='security_review')['model'])
    def test_no_agent(self):
        with self.assertRaisesRegex(PolicyError, 'no_supported_agent'): self.propose(keep=())

class ImportTests(FreshBase):
    def test_an_old_single_file_policy_becomes_assignments_with_the_same_routes(self):
        old=assignments.merge(assignments.load_rules(), sample()); old.pop('rules_version')
        path=self.tmp/'old.json'; path.write_text(json.dumps(old))
        self.call('--import', str(path)); self.assertFalse(self.policy.exists())
        # The invented machine offers every model of the sample except the newer last resort.
        self.machine.claude_models=['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2']
        proposal=json.loads((Store(self.home).root/'proposals/latest.json').read_text())
        new=assignments.merge(assignments.load_rules(), proposal['assignments'])
        for task in old['task_types']:
            for host in old['hosts']:
                self.assertEqual([routing.route(c, host=host, task_type=task)[k] for c in (new,) for k in ('alias', 'effort')],
                                 [routing.route(old, host=host, task_type=task)[k] for k in ('alias', 'effort')])
    def test_other_files_are_refused(self):
        with self.assertRaisesRegex(PolicyError, 'import_not_a_single_file_policy'): self.call('--import', str(ASSIGNMENTS))
        with self.assertRaisesRegex(PolicyError, 'import_file_missing'): self.call('--import', str(self.tmp/'none.json'))

class InstalledSkillTests(FreshBase):
    def test_the_installed_copy_does_the_first_installation_without_the_repository(self):
        self.research()
        plan=skills.plan('install', ['claude'], self.home)[0]; skills.execute('install', ['claude'], plan['plan_sha256'], self.home)
        fake=self.tmp/'bin'; fake.mkdir()
        (fake/'claude').write_text('#!/bin/sh\n[ "$1" = --version ] && echo "9.9.9 (x)" && exit 0\necho \'{"loggedIn": true, "authMethod": "claude.ai"}\'\n'); (fake/'claude').chmod(0o755)
        env={'HOME':str(self.home), 'PATH':'%s:/usr/bin:/bin'%fake}
        def run(*argv):
            out=subprocess.run([sys.executable, '-B', str(self.home/'.claude/skills/model-policy-update/scripts/model_policy.py'), *argv], cwd=self.tmp, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr+out.stdout); return json.loads(out.stdout)
        run('--init'); plan=run('--dry-run'); self.assertTrue(run('--apply', '--plan-sha256', plan['plan_sha256'])['applied'])
        self.assertIn('LEVEL 1 simple | ', self.claude.read_text(encoding='utf-8'))
        self.assertTrue(self.policy.exists())

if __name__=='__main__': unittest.main()
