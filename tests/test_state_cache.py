import base64
import fcntl
import importlib.util
import json
import random
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import zlib


SCRIPT = Path(__file__).resolve().parents[1] / 'state_cache.py'


class StateCacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.local = self.root / 'local'
        self.remote = self.root / 'remote'
        self.local.mkdir()
        spec = importlib.util.spec_from_file_location('state_cache', SCRIPT)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.agent = self.module.Agent([sys.executable, str(SCRIPT), 'agent', str(self.remote)])
        self.addCleanup(self.agent.close)
        self.cache = self.module.Cache(self.local, self.root / 'metadata', self.agent)

    def write(self, root, path, data):
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)

    def test_seed_then_repeated_remote_atomic_saves_copy_only_the_final_state(self):
        self.write(self.local, '.claude.json', '{"count":0}')
        self.cache.sync()
        for n in range(1, 9):
            temp = self.remote / f'.claude.json.tmp.123.{n}'
            temp.write_text(json.dumps({'count': n}))
            temp.replace(self.remote / '.claude.json')
        result = self.cache.sync()
        self.assertEqual(json.loads((self.local / '.claude.json').read_text()), {'count': 8})
        self.assertEqual(result['downloaded'], 1)
        self.assertEqual(result['uploaded'], 0)
        self.assertEqual(self.cache.sync()['downloaded'], 0)

    def test_sync_trace_separates_lock_wait_from_transfer_and_records_no_file_contents(self):
        self.write(self.local,'private.json','{"secret":"do-not-log-this-content"}')
        metadata=self.root/'metadata'
        code='''
import sys,json
sys.path.insert(0,sys.argv[1])
import state_cache
agent=state_cache.Agent([sys.executable,sys.argv[2],'agent',sys.argv[5]])
try:print(json.dumps(state_cache.Cache(sys.argv[3],sys.argv[4],agent).sync()),flush=True)
finally:agent.close()
'''
        with (metadata/'sync.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            process=subprocess.Popen([sys.executable,'-c',code,str(SCRIPT.parent),str(SCRIPT),str(self.local),str(metadata),str(self.remote)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                deadline=time.monotonic()+2
                while time.monotonic()<deadline:
                    logs=list(metadata.glob('sync-*.jsonl'))
                    if logs and 'sync.wait_lock' in logs[0].read_text():break
                    time.sleep(.01)
                else:self.fail('lock wait was not traced before the blocking call')
                time.sleep(.1)
            finally:
                fcntl.flock(lock,fcntl.LOCK_UN)
                stdout,stderr=process.communicate(timeout=5)
        self.assertEqual(process.returncode,0,stderr)
        result=json.loads(stdout)
        self.assertGreaterEqual(result['lock_wait_s'],.08)
        text=Path(result['trace_file']).read_text()
        events=[json.loads(line) for line in text.splitlines()]
        self.assertTrue(any(e['event']=='rpc.apply' and 'private.json' in e['paths'] for e in events))
        self.assertTrue(any(e['event']=='sync.end' and e['duration_s']>=result['lock_wait_s'] for e in events))
        self.assertNotIn('do-not-log-this-content',text)
        self.assertEqual(Path(result['trace_file']).stat().st_mode&0o777,0o600)

    def test_nonoverlapping_json_edits_are_merged_in_both_directions(self):
        self.write(self.local, '.claude.json', '{"theme":"dark","sessions":1}')
        self.cache.sync()
        self.write(self.local, '.claude.json', '{"theme":"light","sessions":1}')
        self.write(self.remote, '.claude.json', '{"theme":"dark","sessions":2}')
        self.cache.sync()
        for root in [self.local, self.remote]:
            self.assertEqual(json.loads((root / '.claude.json').read_text()), {'theme': 'light', 'sessions': 2})

    def test_local_and_identical_edits_sync_without_fetching_the_unchanged_remote_body(self):
        code='''
import sys,time,types
sys.path.insert(0,sys.argv[1])
import state_cache
original=sys.stdin
class SlowReads:
    def __iter__(self):
        for line in original.buffer:
            if state_cache.decode_frame(line)['action']=='read':time.sleep(2)
            yield line
sys.stdin=types.SimpleNamespace(buffer=SlowReads())
state_cache.serve(sys.argv[2])
'''
        agent=self.module.Agent([sys.executable,'-c',code,str(SCRIPT.parent),str(self.remote)],timeout=.8)
        self.addCleanup(agent.close)
        cache=self.module.Cache(self.local,self.root/'metadata',agent)
        self.write(self.local,'settings.json','{"value":0}')
        cache.sync()
        self.write(self.local,'settings.json','{"value":1}')
        uploaded=cache.sync()
        self.assertFalse(uploaded['pending'])
        self.assertEqual((self.remote/'settings.json').read_text(),'{"value":1}')
        for root in [self.local,self.remote]:self.write(root,'settings.json','{"value":2}')
        equal=cache.sync()
        self.assertFalse(equal['pending'])
        self.assertFalse(equal['conflicts'])
        self.assertEqual(cache.sync()['uploaded'],0)

    def test_remote_edit_after_snapshot_survives_a_local_only_upload(self):
        self.write(self.local,'settings.json','{"value":0}')
        self.cache.sync()
        self.write(self.local,'settings.json','{"value":1}')
        call=self.agent.call
        def change_after_snapshot(action,**arguments):
            result=call(action,**arguments)
            if action=='snapshot':self.write(self.remote,'settings.json','{"value":2}')
            return result
        self.agent.call=change_after_snapshot
        result=self.cache.sync()
        self.assertEqual([p['path'] for p in result['pending']],['settings.json'])
        self.assertEqual((self.local/'settings.json').read_text(),'{"value":1}')
        self.assertEqual((self.remote/'settings.json').read_text(),'{"value":2}')

    def test_same_json_key_conflict_preserves_both_files_and_is_reported(self):
        self.write(self.local, 'settings.json', '{"theme":"dark"}')
        self.cache.sync()
        self.write(self.local, 'settings.json', '{"theme":"light"}')
        self.write(self.remote, 'settings.json', '{"theme":"system"}')
        result = self.cache.sync()
        self.assertEqual(result['conflicts'], ['settings.json'])
        self.assertEqual(json.loads((self.local / 'settings.json').read_text()), {'theme': 'light'})
        self.assertEqual(json.loads((self.remote / 'settings.json').read_text()), {'theme': 'system'})
        self.assertTrue(list((self.root / 'metadata' / 'conflicts').rglob('*.json')))
        self.assertEqual(self.cache.sync()['conflicts'], ['settings.json'])

    def test_deletions_and_new_directories_are_propagated_without_recreating_removed_files(self):
        self.write(self.local, 'old/file.txt', 'old')
        self.cache.sync()
        (self.remote / 'old/file.txt').unlink()
        (self.remote / 'old').rmdir()
        self.write(self.remote, 'sessions/new.json', '{"message":"hello"}')
        self.cache.sync()
        self.assertFalse((self.local / 'old').exists())
        self.assertEqual((self.local / 'sessions/new.json').read_text(), '{"message":"hello"}')
        self.assertFalse((self.remote / 'old').exists())

    def test_pending_remote_changes_survive_connection_and_client_restart(self):
        self.write(self.local, '.claude.json', '{"count":0}')
        self.cache.sync()
        self.agent.close()
        self.write(self.remote, '.claude.json', '{"count":9}')
        replacement = self.module.Agent([sys.executable, str(SCRIPT), 'agent', str(self.remote)])
        self.addCleanup(replacement.close)
        recovered = self.module.Cache(self.local, self.root / 'metadata', replacement)
        recovered.sync()
        self.assertEqual(json.loads((self.local / '.claude.json').read_text()), {'count': 9})

    def test_missing_client_baseline_does_not_overwrite_an_existing_remote_cache(self):
        self.write(self.local, 'settings.json', '{"theme":"light"}')
        self.write(self.remote, 'settings.json', '{"theme":"dark"}')
        result = self.cache.sync()
        self.assertEqual(result['conflicts'], ['settings.json'])
        self.assertEqual(json.loads((self.remote / 'settings.json').read_text()), {'theme': 'dark'})

    def test_temporary_files_and_live_directory_locks_are_never_synchronized(self):
        self.write(self.local, '.claude.json', '{}')
        self.write(self.local, '.claude.json.tmp.123.abcdef', 'incomplete')
        (self.local / '.claude.json.lock').mkdir()
        self.cache.sync()
        self.assertFalse((self.remote / '.claude.json.tmp.123.abcdef').exists())
        self.assertFalse((self.remote / '.claude.json.lock').exists())
        self.assertTrue((self.local / '.claude.json.lock').is_dir())

    def test_compare_and_swap_rejects_an_edit_after_the_snapshot(self):
        tree = self.module.Tree(self.local)
        self.write(self.local, 'settings.json', 'original')
        expected = tree.snapshot()['settings.json']
        self.write(self.local, 'settings.json', 'later edit')
        desired = self.module.file_entry(b'cached edit', 0o600)
        with self.assertRaises(self.module.Changed):
            tree.apply('settings.json', expected, desired)
        self.assertEqual((self.local / 'settings.json').read_text(), 'later edit')

    def test_symlinks_are_preserved_without_reading_or_writing_through_them(self):
        outside = self.root / 'outside'
        outside.mkdir()
        self.write(outside, 'private.txt', 'do not copy')
        (self.local / 'external').symlink_to(outside, target_is_directory=True)
        self.cache.sync()
        self.assertTrue((self.remote / 'external').is_symlink())
        with self.assertRaises(ValueError):
            self.module.Tree(self.remote).apply('external/private.txt', None, self.module.file_entry(b'overwrite', 0o600))
        self.assertEqual((outside / 'private.txt').read_text(), 'do not copy')

    def test_paths_cannot_escape_the_cache_root(self):
        tree = self.module.Tree(self.local)
        for path in ['../escape', '/escape', 'a/../../escape', 'a//b', '.']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                tree.apply(path, None, self.module.file_entry(b'bad', 0o600))

    def test_profile_override_preserves_the_original_profile_and_all_matching_aliases(self):
        source = self.root / 'claude.yaml'
        source.write_text('actor:\n  env:\n    SECRET: keep-original\n')
        lock = source.with_suffix('.yaml.lock')
        lock.write_text('version: 1\n')
        profile = {'files': {
            'canonical': {'mode': 'mount', 'from': 'executor:local:' + str(self.local), 'to': 'actor:/canonical', 'writable': True},
            'alias': {'mode': 'mount', 'from': 'executor:local:' + str(self.local) + '/', 'to': 'actor:~/.claude/', 'writable': True},
            'project': {'mode': 'mount', 'from': 'executor:local:/workspace', 'to': 'actor:/workspace'},
        }}
        target = self.module.derive_profile(source, profile, self.local, '/remote/cache', self.root / 'generated')
        generated = json.loads(target.read_text())
        self.assertEqual(generated['extends'], str(source))
        self.assertEqual(set(generated['files']), {'canonical', 'alias'})
        self.assertEqual(generated['files']['canonical']['from'], 'executor:needy_state_cache:/remote/cache')
        self.assertNotIn('actor', generated)
        self.assertEqual(source.read_text(), 'actor:\n  env:\n    SECRET: keep-original\n')
        self.assertEqual(target.with_suffix('.json.lock').read_text(), 'version: 1\n')

    def test_passthrough_directories_remain_live_mounts_and_are_not_transferred(self):
        self.agent.close()
        self.agent = self.module.Agent([sys.executable,str(SCRIPT),'agent',str(self.remote),'["plugins"]'])
        self.addCleanup(self.agent.close)
        cache = self.module.Cache(self.local,self.root/'metadata',self.agent,['plugins'])
        self.write(self.local,'plugins/package.bin','asset stays on this machine')
        self.write(self.local,'.claude.json','{}')
        cache.sync()
        self.assertFalse((self.remote/'plugins/package.bin').exists())
        self.assertEqual((self.remote/'.claude.json').read_text(),'{}')
        source=self.root/'claude.yaml';source.write_text('actor: {}\n')
        profile={'files':{'claude':{'mode':'mount','from':'executor:local:'+str(self.local),'to':'actor:~/.claude/','writable':True}}}
        target=self.module.derive_profile(source,profile,self.local,'/remote/cache',self.root/'generated',['plugins'])
        mappings=list(json.loads(target.read_text())['files'].values())
        live=next(m for m in mappings if m.get('to')=='actor:~/.claude/plugins')
        self.assertEqual(live['from'],'executor:local:'+str(self.local/'plugins'))

    def test_json_merge_treats_boolean_and_numeric_values_as_distinct(self):
        self.write(self.local,'settings.json','{"value":0}')
        self.cache.sync()
        self.write(self.local,'settings.json','{"value":true}')
        self.write(self.remote,'settings.json','{"value":1}')
        result=self.cache.sync()
        self.assertEqual(result['conflicts'],['settings.json'])

    def test_unresponsive_connection_times_out_even_when_its_input_pipe_is_full(self):
        agent=self.module.Agent([sys.executable,'-c','import time;time.sleep(.5)'],timeout=.05)
        self.addCleanup(agent.close)
        start=time.monotonic()
        with self.assertRaisesRegex(RuntimeError,'timed out'):
            agent.call('ignored',data=base64.b64encode(random.Random(0).randbytes(1000000)).decode())
        self.assertLess(time.monotonic()-start,.3)

    def test_large_text_roundtrips_within_a_slow_link_budget_in_both_directions(self):
        # Model the observed slow download below the real agent protocol. With
        # raw JSON, this 2 MB text response takes several seconds and times out.
        code='''
import sys,time
sys.path.insert(0,sys.argv[1])
import state_cache
original=sys.stdout
class SlowOutput:
    def write(self,data):
        for start in range(0,len(data),4096):
            original.buffer.write(data[start:start+4096]);original.buffer.flush();time.sleep(.005)
    def flush(self): original.buffer.flush()
class Output:
    buffer=SlowOutput()
    def write(self,text): self.buffer.write(text.encode());return len(text)
    def flush(self): self.buffer.flush()
incoming=sys.stdin
class Input:
    def __iter__(self):
        for line in incoming.buffer:
            with open(sys.argv[3],'a') as log: log.write(str(len(line))+'\\n')
            yield line
class WrappedInput:
    buffer=Input()
sys.stdout=Output();sys.stdin=WrappedInput()
state_cache.serve(sys.argv[2])
'''
        wire=self.root/'request-sizes.txt'
        agent=self.module.Agent([sys.executable,'-c',code,str(SCRIPT.parent),str(self.remote),str(wire)],timeout=.8)
        self.addCleanup(agent.close)
        data=b'Generated changelog for the slow-link regression.\n'*45000
        entry=self.module.file_entry(data)
        agent.call('apply',changes=[dict(path='changelog.md',expected=None,desired=entry)])
        response=agent.call('read',paths=['changelog.md'])
        self.assertEqual(base64.b64decode(response['changelog.md']['data']),data)
        self.assertEqual((self.remote/'changelog.md').read_bytes(),data)
        self.assertLess(max(map(int,wire.read_text().splitlines())),len(data)//4)

    def test_compressed_frame_is_rejected_if_it_expands_past_the_limit(self):
        frame=json.dumps({'zlib':base64.b64encode(zlib.compress(b'x'*10000)).decode()}).encode()
        self.module.MAX_FRAME=100
        with self.assertRaisesRegex(ValueError,'frame limit'):
            self.module.decode_frame(frame)

    def test_bad_payload_is_rejected_before_replacing_an_existing_file(self):
        self.write(self.local,'settings.json','keep this version')
        tree=self.module.Tree(self.local)
        expected=tree.snapshot()['settings.json']
        bad=self.module.file_entry(b'corrupted transmission',0o600)
        bad['hash']='0'*64
        with self.assertRaisesRegex(ValueError,'checksum'):
            tree.apply('settings.json',expected,bad)
        self.assertEqual((self.local/'settings.json').read_text(),'keep this version')

    def test_live_claude_directory_lock_defers_a_write_without_removing_the_lock(self):
        self.write(self.local,'.claude.json','{"value":0}')
        self.cache.sync()
        self.write(self.remote,'.claude.json','{"value":1}')
        lock=self.local/'.claude.json.lock';lock.mkdir()
        result=self.cache.sync()
        self.assertEqual(result['pending'][0]['path'],'.claude.json')
        self.assertTrue(lock.is_dir())
        self.assertEqual(json.loads((self.local/'.claude.json').read_text()),{'value':0})
        lock.rmdir()
        self.cache.sync()
        self.assertEqual(json.loads((self.local/'.claude.json').read_text()),{'value':1})

    @unittest.skipUnless((Path.home()/'.local/share/needy-remote-claude/needy').exists(), 'installed Needy CLI required')
    def test_generated_profile_keeps_relative_image_references_usable_by_needy(self):
        source=self.root/'claude.yaml'
        (self.root/'image.yaml').write_text('layers: []\n')
        profile={'actor':{'driver':'macos-vz','image':'./image.yaml'},
                 'executors':{'local':{'driver':'native'}},
                 'files':{'claude':{'mode':'mount','from':'executor:local:'+str(self.local),'to':'actor:~/.claude/','writable':True}}}
        source.write_text(json.dumps(profile))
        generated=self.module.derive_profile(source,profile,self.local,'/remote/cache',self.root/'runtime')
        cli=str(Path.home()/'.local/share/needy-remote-claude/needy')
        result=subprocess.run([cli,'config','profile','fingerprint',str(generated)],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)


if __name__ == '__main__':
    unittest.main()
