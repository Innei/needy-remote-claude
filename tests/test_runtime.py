import json
import re
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY


SCRIPT = Path(__file__).resolve().parents[1] / 'runtime.py'
FAKE = r'''#!/usr/bin/env python3
import fcntl,json,os,sys,time
from pathlib import Path
root=Path(os.environ['FAKE_ROOT'])
args=sys.argv[1:]
verbose=args[:1]==['-vv']
if verbose: args=args[1:]
with (root/'fake.lock').open('w') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 db=root/'runs.json'
 runs=json.loads(db.read_text()) if db.exists() else []
 with (root/'calls.jsonl').open('a') as log: log.write(json.dumps((['-vv'] if verbose else [])+args)+'\n')
 if args[:3]==['config','profile','fingerprint']:
  import hashlib
  path=Path(args[3]);print(hashlib.sha256(path.read_bytes()).hexdigest())
 elif args[:3]==['config','profile','show']:
  print((root/'resolved.json').read_text())
 elif args[:2]==['run','ls']:
  if (root/'reject-list').exists():
   print('history inventory unavailable',file=sys.stderr);sys.exit(8)
  (root/'query-started').touch()
  if (root/'delay-list').exists(): time.sleep(.5)
  print(json.dumps(runs))
 elif args[:2]==['run','get']:
  (root/'query-started').touch()
  if (root/'delay-list').exists(): time.sleep(.5)
  if (root/'deny-get').exists():
   print('lookup permission denied',file=sys.stderr);sys.exit(8)
  matches=[run for run in runs if run['name']==args[2] or run['id']==args[2]]
  live=[run for run in matches if run['state'] in ('creating','running')]
  if len(live)>1:
   print('shared name is ambiguous',file=sys.stderr);sys.exit(8)
  print(json.dumps(next(iter(live or matches),None)))
 elif args[:2]==['run','create']:
  if (root/'fail-create').exists():
   print('create failed',file=sys.stderr);sys.exit(9)
  time.sleep(.1)
  ident='run-'+str(len(runs)+1)
  name=args[args.index('--name')+1] if '--name' in args else ident
  runs.append(dict(id=ident,name=name,state='running',tty=True,executors=[],profile=args[args.index('-f')+1]))
  db.write_text(json.dumps(runs));print(ident)
 elif args[:2]==['run','stop']:
  for run in runs:
   if run['id']==args[2]: run['state']='stopped'
  db.write_text(json.dumps(runs))
 elif args[:2]==['run','exec']:
  if '--actor' not in args: sys.exit(33)
  if 'startup-cache' in args:
   if (root/'no-startup-cache').exists(): sys.exit(2)
   if (root/'transient-startup-cache').exists(): sys.exit(1)
   print('{"startup_cache":1}');sys.exit(0)
  (root/'exec-environment.json').write_text(json.dumps({'origin':os.environ.get('NEEDY_STARTUP_ORIGIN_MS')}))
  if 'save-cached' in args or 'save-conflict' in args:
   selected=next(r for r in runs if r['id']==args[2])
   generated=json.loads(Path(selected['profile']).read_text())
   prefix='executor:needy_state_cache:'
   remote=Path(next(m['from'][len(prefix):] for m in generated['files'].values() if m['from'].startswith(prefix)))
   (remote/'.claude.json').write_text('{"value":1}')
   if 'save-conflict' in args: (root/'config/claude/.claude.json').write_text('{"value":2}')
   if 'wait-cached' in args:
    print('remote update ready',flush=True)
    if 'wait-until-release' in args:
     deadline=time.monotonic()+8
     while not (root/'release-exec').exists():
      if time.monotonic()>deadline:sys.exit(99)
      time.sleep(.02)
    else:time.sleep(1.5)
   if 'exit-sigterm' in args:
    import signal
    os.kill(os.getpid(),signal.SIGTERM)
  sys.exit(7 if 'exit-seven' in args else 0)
 else: sys.exit(34)
'''


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / 'config'
        self.config.mkdir()
        (self.config / 'claude.yaml').write_text('actor:\n  driver: macos-vz\n')
        (self.config / 'config.yaml').write_text('current_context: remote\n')
        (self.config / 'transport.json').write_text('{}')
        (self.root / 'resolved.json').write_text('{"files":{}}')
        (self.config / '.env').write_text('SHARED=value\n')
        self.client = self.root / 'needy'
        self.client.write_text(FAKE)
        self.client.chmod(0o700)
        self.env = dict(os.environ, FAKE_ROOT=str(self.root),
                        NEEDY_REMOTE_CLAUDE_CONFIG_DIR=str(self.config),
                        NEEDY_REMOTE_CLAUDE_CLIENT=str(self.client),
                        NEEDY_REMOTE_CLAUDE_RUNTIME_DIR=str(self.root / 'runtime'))
        self.project = self.root / 'project one'
        self.project.mkdir()

    def command(self, *args, cwd=None):
        return [sys.executable, str(SCRIPT), *args], dict(
            env=self.env, cwd=cwd or self.project,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def run_cli(self, *args, cwd=None):
        command, kwargs = self.command(*args, cwd=cwd)
        return subprocess.run(command, timeout=15, **kwargs)

    def calls(self, verb):
        path = self.root / 'calls.jsonl'
        return [args for args in map(json.loads, path.read_text().splitlines()) if args[:2] == ['run', verb]]

    def test_shared_vm_reuse_does_not_depend_on_history_inventory(self):
        self.assertEqual(self.run_cli('start').returncode, 0)
        (self.root / 'reject-list').touch()
        result = self.run_cli('start', '--', '--continue')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual([args[2] for args in self.calls('exec')], ['run-1', 'run-1'])

    def test_missing_shared_vm_can_be_created_without_history_inventory(self):
        (self.root / 'reject-list').touch()
        result = self.run_cli('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('create')), 1)

    def test_failed_direct_lookup_does_not_create_a_duplicate_shared_vm(self):
        self.assertEqual(self.run_cli('start').returncode, 0)
        (self.root / 'deny-get').touch()
        result = self.run_cli('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual(len(self.calls('exec')), 1)
        self.assertIn('lookup permission denied', result.stderr)

    def test_duplicate_live_names_fail_before_starting_another_session(self):
        self.assertEqual(self.run_cli('start').returncode, 0)
        path = self.root / 'runs.json'
        runs = json.loads(path.read_text())
        runs.append(dict(runs[0], id='run-other'))
        path.write_text(json.dumps(runs))
        result = self.run_cli('start')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual(len(self.calls('exec')), 1)

    def test_launcher_edits_do_not_create_another_vm(self):
        import shutil
        code = self.root / 'launcher'
        code.mkdir()
        for name in ('runtime.py', 'state_cache.py', 'startup_cache.py'):
            shutil.copy2(SCRIPT.parent / name, code / name)
        def start():
            command, kwargs = self.command('start')
            command[1] = str(code / 'runtime.py')
            return subprocess.run(command, timeout=15, **kwargs)
        self.assertEqual(start().returncode, 0)
        with (code / 'runtime.py').open('a') as stream:
            stream.write('\n# A launcher-only progress change.\n')
        result = start()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual(len(self.calls('exec')), 2)

    def test_environment_alias_reuses_a_verified_existing_vm(self):
        self.assertEqual(self.run_cli('start').returncode, 0)
        created = self.calls('create')[0]
        canonical = created[created.index('--name') + 1]
        old = 'claude-shared-' + 'a' * 24
        records = self.root / 'runs.json'
        runs = json.loads(records.read_text())
        runs[0]['name'] = old
        records.write_text(json.dumps(runs))
        (self.root / 'runtime' / (canonical + '.alias')).write_text(old)
        result = self.run_cli('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual(self.calls('exec')[-1][2], runs[0]['id'])

    def test_startup_cache_is_opt_in_and_preserves_local_project(self):
        settings = {"command_cache": {"enabled": True, "preexecute": True,
                    "queries": [["/usr/bin/git", "-C", "{cwd}", "remote", "get-url", "origin"]]},
                    "metadata": {"enabled": True, "paths": [".git/HEAD"]}}
        (self.config / 'startup-cache.json').write_text(json.dumps(settings))
        result = self.run_cli('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls('exec')
        self.assertEqual(len(calls), 2)
        self.assertIn('startup-cache', calls[0])
        actual = calls[1]
        payload = next(arg.split('=', 1)[1] for arg in actual if arg.startswith('NEEDY_STARTUP_WARMUP='))
        payload = json.loads(payload)
        self.assertEqual(payload['query_cache']['queries'][0][2], str(self.project))
        self.assertTrue(payload['preexecute'])
        self.assertEqual(actual[actual.index('--cwd') + 1], str(self.project))
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual(self.run_cli('start').returncode, 0)
        self.assertEqual(sum('startup-cache' in call for call in self.calls('exec')), 1)

    def test_unsupported_guest_warns_and_invalid_cache_settings_fail_before_claude(self):
        (self.config / 'startup-cache.json').write_text(json.dumps({"command_cache": {
            "enabled": True, "queries": [["/usr/bin/git", "remote", "get-url", "origin"]]}}))
        (self.root / 'no-startup-cache').touch()
        result = self.run_cli('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('continuing without', result.stderr.lower())
        self.assertTrue(any('claude' in call for call in self.calls('exec')))
        self.assertFalse(any(any(arg.startswith('NEEDY_STARTUP_WARMUP=') for arg in call) for call in self.calls('exec')))
        self.assertEqual(self.run_cli('start').returncode, 0)
        self.assertEqual(sum('startup-cache' in call for call in self.calls('exec')), 1)
        (self.config / 'startup-cache.json').write_text('{"command_cache":{"enabled":true,"ttl_ms":9000}}')
        previous = len(self.calls('exec'))
        self.assertNotEqual(self.run_cli('start').returncode, 0)
        self.assertEqual(len(self.calls('exec')), previous)

    def test_temporary_capability_failure_is_retried_after_connection_recovers(self):
        (self.config / 'startup-cache.json').write_text(json.dumps({"command_cache": {
            "enabled": True, "queries": [["/usr/bin/git", "--version"]]}}))
        (self.root / 'transient-startup-cache').touch()
        self.assertEqual(self.run_cli('start').returncode, 0)
        (self.root / 'transient-startup-cache').unlink()
        result = self.run_cli('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(arg.startswith('NEEDY_STARTUP_WARMUP=') for arg in self.calls('exec')[-1]))
        self.assertEqual(self.run_cli('start').returncode, 0)
        self.assertEqual(sum('startup-cache' in call for call in self.calls('exec')), 2)

    def test_capability_memoization_failure_does_not_prevent_claude(self):
        (self.config / 'startup-cache.json').write_text(json.dumps({"command_cache": {
            "enabled": True, "queries": [["/usr/bin/git", "--version"]]}}))
        path = self.root / 'runtime' / 'run-1.startup-cache-capability'
        path.mkdir(parents=True)
        result = self.run_cli('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(arg.startswith('NEEDY_STARTUP_WARMUP=') for arg in self.calls('exec')[-1]))
        self.assertTrue(path.is_dir())

    def test_remote_state_keeps_projects_mounted_from_the_client_without_import(self):
        self.env['HOME'] = str(self.root)
        (self.config / 'remote-state.json').write_text('{"mode":"remote"}')
        (self.config / 'remote-workspace.json').write_text('{"mode":"remote"}')
        (self.project / 'note.txt').write_text('local work\n')
        result = self.run_cli('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        created = self.calls('create')[0]
        executed = self.calls('exec')[0]
        self.assertEqual(created[created.index('--workspace-from') + 1], 'executor:local:' + str(self.root))
        self.assertEqual(created[created.index('--workspace') + 1], str(self.root))
        self.assertEqual(executed[executed.index('--cwd') + 1], str(self.project))
        self.assertEqual((self.project / 'note.txt').read_text(), 'local work\n')
        self.assertNotIn('Preparing persistent remote project', result.stderr)
        child = executed[executed.index('--') + 1:]
        self.assertIn('--messaging-socket-path', child)
        self.assertEqual(Path(child[child.index('--messaging-socket-path') + 1]).parent, Path('/tmp/cc-socks'))

    def test_remote_state_projects_reuse_one_vm_and_skip_local_state_writeback(self):
        local = self.enable_cache()
        self.env['HOME'] = str(self.root)
        (self.config / 'remote-state.json').write_text('{"mode":"remote"}')
        other = self.root / 'project two'
        other.mkdir()
        for cwd in [self.project, other]:
            result = self.run_cli('start', cwd=cwd)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual([args[args.index('--cwd') + 1] for args in self.calls('exec')],
                         [str(self.project), str(other)])
        self.assertFalse((self.root / 'remote-cache').exists())
        self.assertEqual(json.loads((local / '.claude.json').read_text()), {'value': 0})

    def test_remote_state_shell_mounts_the_current_local_project(self):
        self.env['HOME'] = str(self.root)
        (self.config / 'remote-state.json').write_text('{"mode":"remote"}')
        (self.config / 'remote-workspace.json').write_text('{"mode":"remote"}')
        client = self.root / '.local/share/needy-remote-claude/needy'
        client.parent.mkdir(parents=True)
        client.write_text(FAKE)
        client.chmod(0o700)
        result = subprocess.run(['sh', str(SCRIPT.with_name('start-zsh.sh'))],
                                env=self.env, cwd=self.project, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        created = self.calls('create')[0]
        self.assertEqual(created[created.index('--workspace') + 1], str(self.project))
        self.assertEqual(created[created.index('--workspace-from') + 1], 'executor:local:' + str(self.project))

    def test_concurrent_starts_create_one_vm_and_independent_commands(self):
        command, kwargs = self.command('start', '--', '--continue')
        processes = [subprocess.Popen(command, **kwargs) for _ in range(3)]
        results = [(process, process.communicate(timeout=15)) for process in processes]
        for process, (stdout, stderr) in results:
            self.assertEqual(process.returncode, 0, stderr + stdout)
        self.assertEqual(len(self.calls('create')), 1)
        commands = self.calls('exec')
        self.assertEqual(len(commands), 3)
        self.assertEqual({args[2] for args in commands}, {'run-1'})
        for args in commands:
            self.assertEqual(args[args.index('--') + 1:],
                             ['claude', '--dangerously-skip-permissions',
                              '--messaging-socket-path', ANY, '--continue'])
        self.assertEqual(self.calls('stop'), [])

    def test_parallel_sessions_receive_distinct_actor_local_messaging_sockets(self):
        command, kwargs = self.command('start', '--', '--continue')
        processes = [subprocess.Popen(command, **kwargs) for _ in range(3)]
        for process in processes:
            stdout, stderr = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, stderr + stdout)
        sockets = []
        for args in self.calls('exec'):
            child = args[args.index('--') + 1:]
            self.assertIn('--messaging-socket-path', child)
            path = child[child.index('--messaging-socket-path') + 1]
            self.assertEqual(Path(path).parent, Path('/tmp/cc-socks'))
            self.assertTrue(path.endswith('.sock'))
            self.assertLess(len(path.encode()), 108)
            sockets.append(path)
        self.assertEqual(len(set(sockets)), 3)

    def test_explicit_messaging_socket_is_preserved(self):
        path = '/tmp/custom-claude.sock'
        for options in [['--messaging-socket-path', path], ['--messaging-socket-path=' + path]]:
            with self.subTest(options=options):
                result = self.run_cli('start', '--', *options, '--continue')
                self.assertEqual(result.returncode, 0, result.stderr)
                args = self.calls('exec')[-1]
                self.assertEqual(args[args.index('--') + 1:],
                                 ['claude', '--dangerously-skip-permissions', *options, '--continue'])

    def test_prompt_after_option_separator_does_not_override_messaging_socket(self):
        result = self.run_cli('start', '--', '--', '--messaging-socket-path')
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.calls('exec')[-1]
        child = args[args.index('--') + 1:]
        before_prompt = child[:child.index('--')]
        self.assertIn('--messaging-socket-path', before_prompt)
        self.assertEqual(child[-2:], ['--', '--messaging-socket-path'])

    def test_projects_share_vm_but_receive_their_own_cwd_and_env_files(self):
        (self.project / '.env').write_text('PROJECT=one\n')
        other = self.root / 'project two'
        other.mkdir()
        (other / '.env').write_text('PROJECT=two\n')
        for cwd in [self.project, other]:
            result = self.run_cli('start', '--', cwd=cwd)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls('create')), 1)
        for args, cwd in zip(self.calls('exec'), [self.project, other]):
            self.assertEqual(args[args.index('--cwd') + 1], str(cwd))
            paths = [args[i + 1] for i, arg in enumerate(args) if arg == '--env-file']
            self.assertEqual(paths, [str(self.config / '.env'), str(cwd / '.env')])
        create = self.calls('create')[0]
        self.assertNotIn(str(self.project), create)
        self.assertNotIn(str(other), create)
        self.assertEqual(create[create.index('--env-file') + 1], os.devnull)

    def test_exit_code_is_preserved_without_stopping_shared_environment(self):
        result = self.run_cli('start', '--', 'exit-seven')
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(self.calls('stop'), [])

    def test_stopped_vm_is_recreated_and_profile_change_uses_a_new_vm(self):
        self.assertEqual(self.run_cli('start', '--').returncode, 0)
        self.assertEqual(self.run_cli('stop').returncode, 0)
        self.assertEqual(self.run_cli('start', '--').returncode, 0)
        with (self.config / 'claude.yaml').open('a') as file:
            file.write('# profile changed\n')
        self.assertEqual(self.run_cli('start', '--').returncode, 0)
        self.assertEqual(len(self.calls('create')), 3)
        self.assertEqual([args[2] for args in self.calls('exec')], ['run-1', 'run-2', 'run-3'])

    def test_create_failure_does_not_replay_or_execute_a_command(self):
        (self.root / 'fail-create').touch()
        result = self.run_cli('start', '--')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls('create')), 1)
        self.assertEqual(self.calls('exec'), [])

    def test_terminal_entrypoint_preserves_claude_arguments(self):
        result = subprocess.run(['sh', str(SCRIPT.with_name('start.sh')), '--continue'],
                                env=self.env, cwd=self.project, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.calls('exec')[0]
        self.assertEqual(args[args.index('--') + 1:],
                         ['claude', '--dangerously-skip-permissions',
                          '--messaging-socket-path', ANY, '--continue'])

    def test_normal_launch_reports_reuse_without_logging_environment_values(self):
        (self.config / '.env').write_text('TOKEN=private-env-value\n')
        self.assertEqual(self.run_cli('start', '--').returncode, 0)
        result = self.run_cli('start', '--', '--continue')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('profile', result.stderr.lower())
        self.assertIn('reus', result.stderr.lower())
        self.assertIn('run-1', result.stderr)
        self.assertNotIn('private-env-value', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_a_slow_query_reports_its_phase_before_it_finishes(self):
        import select
        (self.root / 'delay-list').touch()
        self.env['NEEDY_STARTUP_TICK_SECONDS'] = '.05'
        command, kwargs = self.command('start', '--')
        process = subprocess.Popen(command, **kwargs)
        try:
            lines = []
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if select.select([process.stderr], [], [], .2)[0]:
                    line = process.stderr.readline()
                    lines.append(line)
                    if 'still waiting' in line.lower() and 'shared' in line.lower():
                        self.assertIsNone(process.poll())
                        break
            else:
                self.fail('no live waiting feedback: ' + ''.join(lines))
            self.assertIn('shared', ''.join(lines).lower())
            self.assertEqual(process.wait(timeout=5), 0)
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=5)

    def test_needy_verbose_stops_debug_output_before_starting_claude(self):
        result = self.run_cli('start', '--', '--needy-verbose', '--continue')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = list(map(json.loads, (self.root / 'calls.jsonl').read_text().splitlines()))
        command = next(args for args in calls if 'exec' in args)
        self.assertNotIn('-vv', command)
        self.assertTrue(any(args[:3] == ['-vv', 'config', 'profile'] for args in calls))
        self.assertEqual(command[command.index('--') + 1:],
                         ['claude', '--dangerously-skip-permissions',
                          '--messaging-socket-path', ANY, '--continue'])
        self.assertNotIn('--needy-verbose', command)

    def test_startup_timestamps_share_one_origin_across_phases_and_child(self):
        (self.root / 'delay-list').touch()
        self.env['NEEDY_STARTUP_TICK_SECONDS'] = '.05'
        self.env['NEEDY_STARTUP_ORIGIN_MS'] = '1'
        before = time.time()
        result = self.run_cli('start', '--')
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line for line in result.stderr.splitlines() if line.startswith('needy:')]
        values = []
        for line in lines:
            match = re.match(r'needy: \[\+(\d+\.\d+)s\] ', line)
            self.assertIsNotNone(match, line)
            values.append(float(match.group(1)))
        self.assertEqual(values, sorted(values))
        self.assertLess(values[0], .2)
        self.assertGreaterEqual(values[-1], .5)
        origin = int(json.loads((self.root/'exec-environment.json').read_text())['origin']) / 1000
        self.assertGreaterEqual(origin, before - .01)
        self.assertLessEqual(origin, time.time())

    def test_verbose_preflight_lists_mapping_directions_and_each_file_without_payloads(self):
        local = self.enable_cache()
        (local/'upload.txt').write_text('private-upload-content')
        remote = self.root/'remote-cache'
        remote.mkdir()
        (remote/'download.txt').write_text('private-download-content')
        result = self.run_cli('start', '--', '--needy-verbose', 'save-cached')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('MAP', result.stderr)
        self.assertIn('actor:~/.claude/', result.stderr)
        self.assertIn('local -> remote', result.stderr)
        self.assertIn('remote -> local', result.stderr)
        self.assertIn(str(local/'upload.txt'), result.stderr)
        self.assertIn(str(remote/'download.txt'), result.stderr)
        self.assertRegex(result.stderr, r'READ .*duration=[0-9.]+ms')
        self.assertRegex(result.stderr, r'WRITE .*duration=[0-9.]+ms')
        self.assertNotIn('private-upload-content', result.stderr)
        self.assertNotIn('private-download-content', result.stderr)
        before_exec, after_exec = result.stderr.split('Opening independent actor process', 1)
        self.assertIn('READ ', before_exec)
        self.assertNotIn('READ ', after_exec)
        self.assertNotIn('WRITE ', after_exec)
        self.assertEqual((local/'download.txt').read_text(), 'private-download-content')
        self.assertEqual((remote/'upload.txt').read_text(), 'private-upload-content')

    def test_waiting_for_an_update_lock_reports_progress_before_running_a_client(self):
        import fcntl
        import select
        self.env['NEEDY_STARTUP_TICK_SECONDS'] = '.03'
        with (self.root / 'update.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            command, kwargs = self.command('start', '--')
            process = subprocess.Popen(command, **kwargs)
            try:
                lines = []
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if select.select([process.stderr], [], [], .2)[0]:
                        line = process.stderr.readline()
                        lines.append(line)
                        if 'still waiting' in line.lower():
                            break
                else:
                    self.fail('no live lock feedback: ' + ''.join(lines))
                self.assertIn('update lock', ''.join(lines).lower())
                self.assertFalse((self.root / 'calls.jsonl').exists())
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                if process.poll() is None:
                    process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0)

    def test_failed_creation_identifies_the_failed_stage_without_retry(self):
        (self.root / 'fail-create').touch()
        result = self.run_cli('start', '--')
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr.lower(), r'creat[^\n]*failed')
        self.assertEqual(len(self.calls('create')), 1)

    def enable_cache(self):
        local = self.config / 'claude'
        local.mkdir()
        (local / '.claude.json').write_text('{"value":0}')
        fake_ssh = self.root / 'ssh'
        fake_ssh.write_text('#!/usr/bin/env python3\nimport os,shlex,sys\nargs=shlex.split(sys.argv[-1]);os.execv(args[0],args)\n')
        fake_ssh.chmod(0o700)
        (self.config / 'transport.json').write_text(json.dumps({'ssh':[str(fake_ssh)], 'destination':'example.com'}))
        (self.config / 'state-cache.json').write_text(json.dumps({
            'mode':'writeback', 'remote_directory':str(self.root / 'remote-cache'),
            'remote_python':sys.executable, 'interval_seconds':.25, 'pass_through':[],
        }))
        (self.root / 'resolved.json').write_text(json.dumps({'files':{
            'claude':{'mode':'mount','from':'executor:local:'+str(local),'to':'actor:~/.claude/','writable':True},
        }}))
        return local

    def test_cached_launch_flushes_remote_state_and_uses_an_inherited_profile(self):
        local = self.enable_cache()
        result = self.run_cli('start','--','save-cached')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads((local/'.claude.json').read_text()),{'value':1})
        created = self.calls('create')[0]
        profile = Path(created[created.index('-f')+1])
        self.assertEqual(json.loads(profile.read_text())['extends'],str(self.config/'claude.yaml'))
        self.assertEqual(self.calls('stop'),[])

    def test_cached_launch_keeps_the_claude_exit_code(self):
        self.enable_cache()
        result = self.run_cli('start','--','exit-seven')
        self.assertEqual(result.returncode,7,result.stderr)

    def test_cached_launch_syncs_while_the_claude_process_is_running(self):
        import select
        local = self.enable_cache()
        command,kwargs=self.command('start','--','save-cached','wait-cached')
        process=subprocess.Popen(command,**kwargs)
        try:
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                if json.loads((local/'.claude.json').read_text())=={'value':1}:
                    self.assertIsNone(process.poll())
                    break
                time.sleep(.03)
            else:self.fail('background state synchronization did not happen')
            stdout,stderr=process.communicate(timeout=10)
            self.assertEqual(process.returncode,0,stderr)
        finally:
            if process.poll() is None:process.terminate()
            process.communicate(timeout=5)

    def test_cached_launch_returns_pending_status_without_overwriting_a_conflict(self):
        local=self.enable_cache()
        result=self.run_cli('start','--','save-conflict')
        self.assertEqual(result.returncode,75,result.stderr)
        self.assertEqual(json.loads((local/'.claude.json').read_text()),{'value':2})
        self.assertEqual(json.loads((self.root/'remote-cache/.claude.json').read_text()),{'value':1})
        self.assertIn('retained',result.stderr)

    def test_background_sync_records_a_conflict_without_printing_into_the_live_terminal(self):
        local=self.enable_cache()
        secret='private-value-must-not-appear-in-sync-trace'
        (local/'private.json').write_text(json.dumps({'secret':secret}))
        result=self.run_cli('start','--','save-conflict','wait-cached')
        self.assertEqual(result.returncode,75,result.stderr)
        active,separator,shutdown=result.stderr.partition('needy: Flushing remote Claude state')
        self.assertTrue(separator,result.stderr)
        self.assertNotIn('Claude state sync has conflicts',active)
        self.assertNotIn('Claude state sync pending',active)
        self.assertNotIn('synchronization resumed',active)
        traces=list((self.root/'runtime/state-cache').glob('*/sync-*.jsonl'))
        self.assertTrue(traces,'background diagnostics were not recorded')
        text='\n'.join(p.read_text() for p in traces)
        events=[json.loads(line) for line in text.splitlines()]
        self.assertTrue(any(e['event']=='sync.pending' for e in events))
        self.assertNotIn(secret,text)
        self.assertIn('retained',shutdown)

    def test_background_sync_recovery_stays_out_of_the_terminal(self):
        local=self.enable_cache()
        command,kwargs=self.command('start','--','save-conflict','wait-cached','wait-until-release')
        process=subprocess.Popen(command,**kwargs)
        def events():
            return [json.loads(line) for p in (self.root/'runtime/state-cache').glob('*/sync-*.jsonl') for line in p.read_text().splitlines()]
        def wait_for(event):
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                if any(e['event']==event for e in events()):
                    self.assertIsNone(process.poll())
                    return
                time.sleep(.02)
            self.fail('no diagnostic event: '+event)
        try:
            wait_for('sync.pending')
            (local/'.claude.json').write_text('{"value":1}')
            wait_for('sync.resumed')
        finally:
            (self.root/'release-exec').touch()
            stdout,stderr=process.communicate(timeout=10)
        self.assertEqual(process.returncode,0,stderr)
        active,separator,_=stderr.partition('needy: Flushing remote Claude state')
        self.assertTrue(separator,stderr)
        self.assertNotIn('Claude state sync',active)
        self.assertNotIn('synchronization resumed',active)

    def test_cached_connection_preparation_does_not_block_the_independent_run_query(self):
        self.enable_cache()
        ssh=self.root/'ssh'
        ssh.write_text('''#!/usr/bin/env python3
import os,shlex,sys,time
from pathlib import Path
root=Path(os.environ['FAKE_ROOT'])
deadline=time.monotonic()+2
while not (root/'query-started').exists():
 if time.monotonic()>deadline:sys.exit(88)
 time.sleep(.01)
args=shlex.split(sys.argv[-1]);os.execv(args[0],args)
''')
        result=self.run_cli('start','--')
        self.assertEqual(result.returncode,0,result.stderr)

    def test_cached_launch_preserves_signal_exit_when_a_final_sync_has_a_conflict(self):
        self.enable_cache()
        result=self.run_cli('start','--','save-conflict','exit-sigterm')
        self.assertEqual(result.returncode,143,result.stderr)


if __name__ == '__main__':
    unittest.main()
