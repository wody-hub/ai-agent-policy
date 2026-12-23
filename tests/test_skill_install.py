"""Install, update and removal of the model-policy-update skill, always in a temporary HOME."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from ai_policy import skills
from ai_policy.bundle import PolicyError

ROOT=Path(__file__).resolve().parents[1]

def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in Path(root).rglob('*') if p.is_file() and not p.is_symlink()}

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp()).resolve(); self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home=self.tmp/'home'
        for name in ('.claude', '.codex', '.gemini'): (self.home/name).mkdir(parents=True)
        self.claude=self.home/'.claude/skills/model-policy-update'
        self.shared=self.home/'.agents/skills/model-policy-update'
        self.source=skills.source_files()
    def plan(self, command='install', targets=('claude', 'shared'), **kw):
        kw.setdefault('source', self.source)
        return skills.plan(command, list(targets), self.home, **kw)[0]
    def run_it(self, command='install', targets=('claude', 'shared'), **kw):
        kw.setdefault('source', self.source)
        p=skills.plan(command, list(targets), self.home, **{k:v for k, v in kw.items() if k!='writer'})[0]
        return skills.execute(command, list(targets), p['plan_sha256'], self.home, **kw)

class InstallTests(Base):
    def test_auto_targets_cover_each_agent(self):
        self.assertEqual(skills.select_targets('auto', self.home, which=lambda n: None), ['claude', 'shared'])
        only_codex=self.tmp/'codex-only'; (only_codex/'.codex').mkdir(parents=True)
        self.assertEqual(skills.select_targets('auto', only_codex, which=lambda n: None), ['shared'])
        self.assertEqual(skills.select_targets('gemini,antigravity', self.home), ['shared'])
        with self.assertRaises(PolicyError): skills.select_targets('cursor', self.home)
        with self.assertRaises(PolicyError): skills.select_targets('auto', self.tmp/'empty', which=lambda n: None)

    def test_dry_run_writes_nothing(self):
        before=snapshot(self.home)
        plan=self.plan()
        self.assertTrue(any(a['action']=='create' for a in plan['actions']))
        self.assertEqual(snapshot(self.home), before)
        self.assertFalse(self.claude.exists())

    def test_wrong_hash_writes_nothing(self):
        with self.assertRaises(PolicyError): skills.execute('install', ['claude'], 'nope', self.home, source=self.source)
        self.assertFalse(self.claude.exists())

    def test_new_install_then_reinstall_is_a_no_op(self):
        self.run_it()
        for root in (self.claude, self.shared):
            self.assertEqual(snapshot(root), self.source)
            head=(root/'SKILL.md').read_text(encoding='utf-8')
            self.assertTrue(head.startswith('---\nname: model-policy-update\ndescription: '))
        again=self.run_it()
        self.assertEqual(again['changed'], 0)
        self.assertEqual(sorted(p.name for p in (self.home/'.claude/skills').iterdir()), ['model-policy-update'])
        check=skills.check(['claude', 'shared'], self.home, self.source)
        self.assertTrue(check['up_to_date'])

    def test_install_leaves_other_settings_and_the_policy_alone(self):
        (self.home/'.claude/settings.json').write_text('{"model": "x"}')
        (self.home/'.codex/config.toml').write_text('model = "y"\n')
        (self.home/'.claude/skills/other').mkdir(parents=True); (self.home/'.claude/skills/other/SKILL.md').write_text('mine')
        policy=(ROOT/'policy/model-routing.json').read_bytes()
        before=snapshot(self.home)
        self.run_it()
        after=snapshot(self.home)
        self.assertEqual({k:after[k] for k in before}, before)
        self.assertEqual((ROOT/'policy/model-routing.json').read_bytes(), policy)
        added=set(after)-set(before)
        self.assertTrue(all(k.startswith(('.claude/skills/model-policy-update/', '.agents/skills/model-policy-update/',
                                          '.config/ai-agent-policy/skills/model-policy-update/')) for k in added), added)

    def test_installed_copy_runs_without_the_source_checkout(self):
        self.run_it()
        env={'HOME':str(self.home), 'PATH':os.environ.get('PATH', '')}
        for root in (self.claude, self.shared):
            out=subprocess.run([sys.executable, '-B', str(root/'scripts/model_policy.py'), '--due', '--home', str(self.home)],
                               capture_output=True, text=True, cwd=str(self.tmp), env=env, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertFalse(json.loads(out.stdout)['scheduled'])
        self.assertEqual(list(self.home.rglob('__pycache__')), [])
        text=''.join((self.claude/p).read_text(encoding='utf-8') for p in self.source)
        self.assertNotIn(str(ROOT), text)

    def test_update_replaces_changed_files_and_drops_retired_ones(self):
        old=dict(self.source, **{'references/retired.md':b'old', 'SKILL.md':self.source['SKILL.md']+b'old line\n'})
        self.run_it(source=old)
        (self.claude/'my-notes.md').write_text('keep me')
        result=self.run_it()
        self.assertGreater(result['changed'], 0)
        self.assertEqual((self.claude/'SKILL.md').read_bytes(), self.source['SKILL.md'])
        self.assertFalse((self.claude/'references/retired.md').exists())
        self.assertEqual((self.claude/'my-notes.md').read_text(), 'keep me')
        self.assertTrue(result['backup'])

    def test_local_edits_are_never_overwritten_silently(self):
        self.run_it()
        (self.claude/'config/evaluation.json').write_text('{"mine": true}')
        newer=dict(self.source, **{'config/evaluation.json':b'{"new": true}'})
        plan=self.plan(source=newer)
        self.assertEqual(plan['conflicts'][0]['reason'], 'modified_by_user')
        with self.assertRaises(PolicyError): self.run_it(source=newer)
        self.assertEqual((self.claude/'config/evaluation.json').read_text(), '{"mine": true}')
        result=self.run_it(source=newer, overwrite=True)
        self.assertEqual((self.claude/'config/evaluation.json').read_bytes(), b'{"new": true}')
        self.assertEqual((Path(result['backup'])/'claude/config/evaluation.json').read_text(), '{"mine": true}')

    def test_foreign_skill_and_symlink_are_refused(self):
        self.claude.mkdir(parents=True); (self.claude/'SKILL.md').write_text('someone else')
        with self.assertRaises(PolicyError): self.run_it(targets=('claude',))
        self.assertEqual((self.claude/'SKILL.md').read_text(), 'someone else')
        elsewhere=self.tmp/'elsewhere'; elsewhere.mkdir()
        self.shared.parent.mkdir(parents=True); self.shared.symlink_to(elsewhere)
        with self.assertRaises(PolicyError): self.run_it(targets=('shared',))
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_change_between_plan_and_apply_stops_the_run(self):
        self.run_it()
        newer=dict(self.source, **{'SKILL.md':b'---\nname: model-policy-update\ndescription: v2\n---\n'})
        plan=self.plan(source=newer)
        (self.claude/'SKILL.md').write_text('edited while waiting for approval')
        with self.assertRaises(PolicyError): skills.execute('install', ['claude', 'shared'], plan['plan_sha256'], self.home, source=newer)
        self.assertEqual((self.claude/'SKILL.md').read_text(), 'edited while waiting for approval')

    def test_failure_midway_restores_every_file(self):
        self.run_it()
        before=snapshot(self.home/'.claude'), snapshot(self.home/'.agents'), snapshot(self.home/'.config')
        newer={k:v+b'\n# v2' for k, v in self.source.items()}
        newer['references/added.md']=b'new'
        calls=[]
        def failing(path, data, mode=0o644, **kw):
            calls.append(path)
            if len(calls)==7: raise OSError('disk full')
            skills._write(path, data, mode, **kw)
        with self.assertRaises(OSError): self.run_it(source=newer, writer=failing)
        self.assertEqual((snapshot(self.home/'.claude'), snapshot(self.home/'.agents'), snapshot(self.home/'.config')), before)

    def test_failed_first_install_leaves_no_folder(self):
        def failing(path, data, mode=0o644, **kw):
            if path.name=='SKILL.md': raise OSError('no space')
            skills._write(path, data, mode, **kw)
        with self.assertRaises(OSError): self.run_it(writer=failing)
        self.assertFalse(self.claude.exists()); self.assertFalse(self.shared.exists())
        self.assertFalse(skills.manifest_file(self.home).exists())

    def test_remove_keeps_user_files_and_edits(self):
        self.run_it()
        (self.claude/'my-notes.md').write_text('keep me')
        (self.claude/'config/tasks.json').write_text('edited')
        result=self.run_it('remove')
        self.assertEqual((self.claude/'my-notes.md').read_text(), 'keep me')
        self.assertEqual((self.claude/'config/tasks.json').read_text(), 'edited')
        self.assertEqual(sorted(snapshot(self.claude)), ['config/tasks.json', 'my-notes.md'])
        self.assertFalse(self.shared.exists())
        self.assertEqual([k['file'] for k in result['kept']], ['config/tasks.json'])
        self.assertFalse(skills.manifest_file(self.home).exists())
        self.assertTrue((self.home/'.claude').is_dir())

    def test_record_pointing_outside_the_skill_folder_is_rejected(self):
        self.run_it()
        victim=self.home/'precious.txt'; victim.write_text('keep')
        record=json.loads(skills.manifest_file(self.home).read_text())
        for bad in (str(victim), '../../../precious.txt', 'a/../../x'):
            record['targets']['claude']['files']={bad:skills.sha(b'keep')}
            skills.manifest_file(self.home).write_text(json.dumps(record))
            with self.assertRaises(PolicyError): self.plan('remove')
        record['targets']={'../elsewhere':{'path':str(self.home), 'files':{}}}
        skills.manifest_file(self.home).write_text(json.dumps(record))
        with self.assertRaises(PolicyError): self.plan('remove')
        self.assertEqual(victim.read_text(), 'keep')

    def test_edit_during_the_copy_is_kept_and_not_undone(self):
        self.run_it()
        newer={k:v+b'\n# v2' for k, v in self.source.items()}
        edited=[]
        def writer(path, data, mode=0o644, **kw):
            if path.name=='SKILL.md' and not edited:
                edited.append(path); path.write_text('user edit')
            skills._write(path, data, mode, **kw)
        with self.assertRaises(PolicyError): self.run_it(source=newer, writer=writer)
        self.assertEqual(edited[0].read_text(), 'user edit')
        others=[p for p in snapshot(self.claude) if p!='SKILL.md']
        self.assertTrue(all((self.claude/p).read_bytes()==self.source[p] for p in others))

    def test_damaged_record_stops(self):
        self.run_it()
        skills.manifest_file(self.home).write_text('{broken')
        with self.assertRaises(PolicyError): self.plan()

    def test_command_line_needs_the_hash(self):
        out, err=io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code=skills.main(['install', '--home', str(self.home)])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out.getvalue())['applied'])
        self.assertFalse(self.claude.exists())

class CheckoutTests(Base):
    def test_linked_worktree_records_its_main_checkout(self):
        main=self.tmp/'main'; (main/'.git/worktrees/feature').mkdir(parents=True)
        linked=self.tmp/'linked'; linked.mkdir()
        (linked/'.git').write_text('gitdir: %s\n'%(main/'.git/worktrees/feature'))
        self.assertEqual(skills.policy_checkout(linked), main)
        self.assertEqual(skills.policy_checkout(main), main)

if __name__=='__main__': unittest.main()
