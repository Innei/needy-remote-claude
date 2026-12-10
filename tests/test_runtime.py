import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'runtime.py'
FAKE = r'''#!/usr/bin/env python3
import fcntl,json,os,sys,time
from pathlib import Path
root=Path(os.environ['FAKE_ROOT'])
args=sys.argv[1:]
with (root/'fake.lock').open('w') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 db=root/'runs.json'
 runs=json.loads(db.read_text()) if db.exists() else []
 with (root/'calls.jsonl').open('a') as log: log.write(json.dumps(args)+'\n')
 if args[:3]==['config','profile','fingerprint']:
  import hashlib
  path=Path(args[3]);print(hashlib.sha256(path.read_bytes()).hexdigest())
 elif args[:2]==['run','ls']: print(json.dumps(runs))
 elif args[:2]==['run','create']:
  if (root/'fail-create').exists():
   print('create failed',file=sys.stderr);sys.exit(9)
  time.sleep(.1)
  ident='run-'+str(len(runs)+1)
  runs.append(dict(id=ident,name=args[args.index('--name')+1],state='running',tty=True,executors=[]))
  db.write_text(json.dumps(runs));print(ident)
 elif args[:2]==['run','stop']:
  for run in runs:
   if run['id']==args[2]: run['state']='stopped'
  db.write_text(json.dumps(runs))
 elif args[:2]==['run','exec']:
  if '--actor' not in args: sys.exit(33)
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
            self.assertEqual(args[-3:], ['claude', '--dangerously-skip-permissions', '--continue'])
        self.assertEqual(self.calls('stop'), [])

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
        self.assertEqual(args[args.index('--') + 1:], ['claude', '--dangerously-skip-permissions', '--continue'])


if __name__ == '__main__':
    unittest.main()
