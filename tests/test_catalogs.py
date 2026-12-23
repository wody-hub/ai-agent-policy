"""Same-family Claude resolution, user pins, Paseo support gating and the change log. Offline fixtures only."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from ai_policy import catalogs, routing
from ai_policy.bundle import PolicyError

C=routing.load_config()

def stamp(days=0): return (datetime.now(timezone.utc)-timedelta(days=days)).isoformat()

def claude(*ids, days=0, efforts=('low','medium','high','xhigh','max')):
    return {'fetched_at':stamp(days), 'models':[{'id':i, 'efforts':list(efforts)} for i in ids]}

def snap(*ids, days=0):
    return {'schema':1, 'fetched_at':stamp(days), 'providers':{'claude':[{'id':i} for i in ids]}}

NEWER=claude('claude-sonnet-6-0','claude-sonnet-5-6','claude-opus-6-1','claude-opus-5-6','claude-fable-5-2','claude-fable-5-1','claude-haiku-5-5')

def r(**kw):
    kw.setdefault('host', 'paseo')
    return routing.route(C, **kw)

class ClaudeResolutionTests(unittest.TestCase):
    def test_each_family_moves_only_within_itself_and_keeps_level_and_effort(self):
        for level, effort, written, expected in ((3,'high','claude-sonnet-5-6','claude-sonnet-6-0'), (4,'high','claude-opus-5-6','claude-opus-6-1')):
            before=r(level=level); after=r(level=level, claude_catalog=NEWER)
            self.assertEqual((before['model'], before['model_resolution']), (written, 'pinned'))
            self.assertEqual((after['model'], after['model_resolution']), (expected, 'claude_catalog'))
            for key in ('alias','effort','level','tier','action'): self.assertEqual(before[key], after[key], key)
            self.assertEqual(after['paseo_create_agent']['provider'], 'claude/'+expected)
        x=r(level=5, failures=1, claude_catalog=NEWER)
        self.assertEqual((x['alias'], x['model']), ('fable','claude-fable-5-2'))

    def test_a_newer_version_of_another_family_is_never_chosen(self):
        x=r(level=3, claude_catalog=claude('claude-opus-9-0','claude-fable-9-0'))
        self.assertEqual((x['model'], x['model_resolution']), ('claude-sonnet-5-6','pinned_fallback'))

    def test_missing_stale_unparseable_or_older_catalog_keeps_the_written_id(self):
        for catalog in ({}, claude('claude-sonnet-6-0', days=31), claude('claude-sonnet-5-5'), claude('claude-sonnet-6-0[1m]','claude-sonnet-6-0-20270101','sonnet'),
                        {'fetched_at':'garbage','models':[{'id':'claude-sonnet-6-0'}]}):
            x=r(level=3, claude_catalog=catalog)
            self.assertEqual((x['model'], x['model_resolution']), ('claude-sonnet-5-6','pinned_fallback'), catalog)

    def test_a_version_without_the_route_effort_is_skipped(self):
        catalog={'fetched_at':stamp(), 'models':[{'id':'claude-sonnet-6-0','efforts':['low']}, {'id':'claude-sonnet-5-7','efforts':['high']}]}
        self.assertEqual(r(level=3, claude_catalog=catalog)['model'], 'claude-sonnet-5-7')

    def test_versions_compare_numerically(self):
        self.assertEqual(r(level=3, claude_catalog=claude('claude-sonnet-5-10','claude-sonnet-5-9'))['model'], 'claude-sonnet-5-10')

    def test_paseo_snapshot_delays_a_model_paseo_does_not_offer_yet(self):
        x=r(level=3, claude_catalog=NEWER, paseo_snapshot=snap('claude-sonnet-5-6'))
        self.assertEqual((x['model'], x['model_resolution']), ('claude-sonnet-5-6','claude_catalog'))
        self.assertIn('paseo_support_pending:claude-sonnet-6-0', x['reasons'])
        # Other hosts do not go through Paseo, and an old snapshot no longer blocks.
        self.assertEqual(r(host='claude', level=3, claude_catalog=NEWER, paseo_snapshot=snap('claude-sonnet-5-6'))['model'], 'claude-sonnet-6-0')
        self.assertEqual(r(level=3, claude_catalog=NEWER, paseo_snapshot=snap('claude-sonnet-5-6', days=8))['model'], 'claude-sonnet-6-0')

    def test_user_pin_wins_over_catalog_and_snapshot(self):
        pins={'models':{'sonnet':'claude-sonnet-5-5'}}
        x=r(level=3, claude_catalog=NEWER, pins=pins)
        self.assertEqual((x['model'], x['model_resolution']), ('claude-sonnet-5-5','user_pin'))
        x=r(level=2, claude_catalog=NEWER, pins={'models':{'luna':'gpt-6-luna'}},
            model_catalog=[{'slug':'gpt-9-luna','visibility':'list','supported_in_api':True}])
        self.assertEqual((x['model'], x['model_resolution']), ('gpt-6-luna','user_pin'))

    def test_a_pin_cannot_move_an_alias_to_another_family_and_stops_automation(self):
        x=r(level=3, claude_catalog=NEWER, pins={'models':{'sonnet':'claude-opus-6-1'}})
        self.assertEqual((x['model'], x['model_resolution']), ('claude-sonnet-5-6','pinned_fallback'))
        self.assertIn('pins_invalid', x['reasons'])
        x=r(level=3, claude_catalog=NEWER, pins_error='pins_invalid')
        self.assertEqual(x['model'], 'claude-sonnet-5-6')

    def test_policy_version_pin_disables_resolution(self):
        config=json.loads(json.dumps(C)); config['models']['sonnet']['version_pin']=True
        self.assertEqual(routing.route(config, host='paseo', level=3, claude_catalog=NEWER)['model'], 'claude-sonnet-5-6')

    def test_policy_without_claude_family_behaves_as_before(self):
        config=json.loads(json.dumps(C))
        for m in config['models'].values(): m.pop('claude_family', None)
        x=routing.route(config, host='paseo', level=3, claude_catalog=NEWER)
        self.assertEqual((x['model'], x['model_resolution']), ('claude-sonnet-5-6','pinned'))

    def test_loader_rejects_a_family_that_does_not_match_the_id(self):
        for mutate in (lambda c: c['models']['sonnet'].update(claude_family='opus'), lambda c: c['models']['luna'].update(claude_family='luna'),
                       lambda c: c['models']['sonnet'].update(version_pin='yes')):
            data=json.loads(json.dumps(C)); mutate(data)
            with tempfile.TemporaryDirectory() as d:
                p=Path(d)/'c.json'; p.write_text(json.dumps(data))
                with self.assertRaises(PolicyError): routing.load_config(p)

class LoaderTests(unittest.TestCase):
    def test_reads_the_newest_claude_code_cache_and_never_needs_the_file_name(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'.claude'/'cache'/'model-catalog'; root.mkdir(parents=True)
            def cache(name, ms, model):
                (root/name).write_text(json.dumps({'version':2, 'fetchedAt':ms, 'catalog':{'config':{'models':[
                    {'id':model, 'thinking':{'type':'effort', 'effort_options':[{'id':'high'}]}}, {'id':'claude-haiku-4-5-20251001', 'thinking':{'type':'none'}}]}}}))
            cache('old-cc.json', 1_000_000_000_000, 'claude-opus-5-0'); cache('new-cc.json', 1_900_000_000_000, 'claude-opus-5-9')
            (root/'broken-cc.json').write_text('{')
            got=catalogs.load_claude_catalog(home=d)
            self.assertEqual(got['models'], [{'id':'claude-opus-5-9','efforts':['high']}, {'id':'claude-haiku-4-5-20251001','efforts':[]}])
            self.assertEqual(set(got), {'fetched_at','models'})

    def test_absent_and_broken_pins(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(catalogs.load_pins(home=d), ({}, None))
            p=catalogs.pins_path(d); p.parent.mkdir(parents=True)
            for text in ('{', '[]', '{"schema":2}', '{"schema":1,"models":{"opus":1}}', '{"schema":1,"routes":"x"}'):
                p.write_text(text); self.assertEqual(catalogs.load_pins(home=d), ({}, 'pins_invalid'), text)
            p.write_text('{"schema":1,"models":{"opus":"claude-opus-5-5"}}')
            self.assertEqual(catalogs.load_pins(home=d)[0]['models'], {'opus':'claude-opus-5-5'})

    def test_change_log_records_only_changes(self):
        with tempfile.TemporaryDirectory() as d:
            d=Path(d)/'state'
            same=[('paseo:sonnet:high','claude-sonnet-5-6','claude-sonnet-5-6','claude_catalog')]
            self.assertEqual(catalogs.record_resolutions(same, d), [])
            self.assertFalse(d.exists())
            moved=[('paseo:sonnet:high','claude-sonnet-5-6','claude-sonnet-6-0','claude_catalog')]
            self.assertEqual(len(catalogs.record_resolutions(moved, d)), 1)
            self.assertEqual(catalogs.record_resolutions(moved, d), [])
            back=catalogs.record_resolutions(same, d)
            self.assertEqual((back[0]['from'], back[0]['to']), ('claude-sonnet-6-0','claude-sonnet-5-6'))
            self.assertEqual(len((d/'resolution-changes.jsonl').read_text().splitlines()), 2)

    def test_record_failure_never_raises(self):
        with tempfile.TemporaryDirectory() as d:
            blocker=Path(d)/'file'; blocker.write_text('x')
            rows=[('k','a','b','claude_catalog')]
            self.assertEqual(catalogs.record_resolutions(rows, blocker/'state'), [])

class CliTests(unittest.TestCase):
    def run_cli(self, env, *args):
        b=io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(b): code=routing.main(list(args))
        return code, json.loads(b.getvalue())

    def test_task_radar_call_resolves_offline_and_records_the_change(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'claude'/'cache'/'model-catalog'; root.mkdir(parents=True)
            (root/'x-cc.json').write_text(json.dumps({'fetchedAt':int(datetime.now(timezone.utc).timestamp()*1000),
                'catalog':{'config':{'models':[{'id':'claude-sonnet-9-0','thinking':{'effort_options':[{'id':'high'}]}}]}}}))
            env={'CLAUDE_CONFIG_DIR':str(Path(d)/'claude'), 'XDG_STATE_HOME':str(Path(d)/'state'), 'CODEX_HOME':str(Path(d)/'none')}
            with mock.patch('socket.socket', side_effect=AssertionError('routing must not open a socket')):
                code, x=self.run_cli(env, '--host','paseo','--level','3','--resolved','--paseo-models','/nonexistent','--pins','/nonexistent')
            self.assertEqual((code, x['action']), (0, 'return_to_default'))
            self.assertEqual(x['paseo_create_agent'], {'provider':'claude/claude-sonnet-9-0', 'settings':{'modeId':'auto','thinkingOptionId':'high'}})
            log=Path(d)/'state'/'ai-policy'/'model-policy'/'resolution-changes.jsonl'
            self.assertEqual(json.loads(log.read_text().splitlines()[0])['to'], 'claude-sonnet-9-0')

if __name__=='__main__': unittest.main()
