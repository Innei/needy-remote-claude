import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'connection_diagnostics.py'


class ConnectionDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.logs = self.root / 'logs'
        self.env = dict(os.environ, NEEDY_CONNECTION_LOG_DIR=str(self.logs))
        self.env['NEEDY_REMOTE_CLAUDE_CONFIG_DIR'] = str(self.root)
        (self.root/'transport.json').write_text(json.dumps({
            'ssh':['/usr/bin/ssh'], 'destination':'user@example.com', 'forward':'127.0.0.1:7400'}))
        self.env.pop('NEEDY_CONNECTION_LOG', None)
        self.env.pop('NEEDY_CONNECTION_LOG_SESSION', None)

    def run_client(self, source, payload=b'', arguments=()):
        return subprocess.run([sys.executable, str(SCRIPT), '--', sys.executable,
                               '-c', source, *arguments], input=payload,
                              capture_output=True, env=self.env, timeout=10)

    def events(self):
        return [json.loads(line) for p in self.logs.glob('*/events.jsonl')
                for line in p.read_text().splitlines()]

    def disconnected_client(self, arguments):
        client = self.root/'fake needy'
        client.write_text('#!/usr/bin/env python3\nimport sys\n'
                          'print("terminal-output")\n'
                          'print("error: h2 protocol error [connection.unavailable]",file=sys.stderr)\n'
                          'sys.exit(9)\n')
        client.chmod(0o700)
        result = subprocess.run([sys.executable,str(SCRIPT),'--',str(client),*arguments],
                                capture_output=True,env=self.env,timeout=10)
        return client, result

    def test_disconnected_actor_exec_explains_proc_attach_in_original_run(self):
        config=str(self.root/'config with spaces.yaml')
        client,result=self.disconnected_client([
            '--config',config,'run','exec','abc123','--context','remote',
            '--actor','--env','PRIVATE_TOKEN=not-for-the-hint','--cwd','/private/project',
            '--','claude','--resume','private-session'])
        self.assertEqual(result.returncode,9)
        self.assertEqual(result.stdout,b'terminal-output\n')
        footer=result.stderr.decode().splitlines()[-1]
        self.assertTrue(footer.startswith('needy: reattach:'),footer)
        commands=[shlex.split(x) for x in re.findall(r'`([^`]+)`',footer)]
        prefix=[sys.executable,str(SCRIPT),'--',str(client),'--config',config,'--context','remote']
        self.assertEqual(commands[0],[*prefix,'proc','ls','--run','abc123'])
        self.assertEqual(commands[1],[*prefix,'proc','attach','PROCESS_ID'])
        self.assertNotIn('run attach',footer)
        self.assertNotIn('PRIVATE_TOKEN',footer)
        self.assertNotIn('private-session',footer)
        self.assertNotIn('/private/project',footer)

    def test_disconnected_proc_attach_reuses_exact_process_and_selection(self):
        token_file=str(self.root/'credential file')
        client,result=self.disconnected_client([
            'proc','attach','process-123','--address','tcp://127.0.0.1:7400',
            '--credential-file',token_file,'--read-only'])
        footer=result.stderr.decode().splitlines()[-1]
        commands=[shlex.split(x) for x in re.findall(r'`([^`]+)`',footer)]
        self.assertEqual(commands,[[sys.executable,str(SCRIPT),'--',str(client),'--address','tcp://127.0.0.1:7400',
                                   '--credential-file',token_file,'proc','attach','process-123','--read-only']])

    def test_recovery_command_still_prints_hint_on_another_disconnect(self):
        client,first=self.disconnected_client(['proc','attach','process-123'])
        footer=first.stderr.decode().splitlines()[-1]
        command=shlex.split(re.findall(r'`([^`]+)`',footer)[0])
        second=subprocess.run(command,capture_output=True,env=self.env,timeout=10)
        self.assertEqual(second.returncode,9)
        self.assertTrue(second.stderr.decode().splitlines()[-1].startswith('needy: reattach:'))

    def test_disconnect_recovery_hint_does_not_depend_on_log_storage(self):
        for mode in ('disabled','unwritable'):
            with self.subTest(mode=mode):
                self.env.pop('NEEDY_CONNECTION_LOG',None)
                if mode=='disabled': self.env['NEEDY_CONNECTION_LOG']='0'
                else: self.logs.write_text('not a directory')
                _,result=self.disconnected_client(['run','exec','abc123','--actor','--','claude'])
                self.assertEqual(result.returncode,9)
                footer=result.stderr.decode().splitlines()[-1]
                self.assertTrue(footer.startswith('needy: reattach:'),footer)
                self.assertIn('proc attach PROCESS_ID',footer)
                self.assertIn('proc ls --run abc123',footer)

    def test_binary_stream_and_application_stderr_are_preserved_without_capture(self):
        payload = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\x00\xff'
        result = self.run_client(
            'import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); '
            'print("private application stderr",file=sys.stderr); sys.exit(7)',
            payload, ('private argv',))
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, payload)
        self.assertEqual(result.stderr, b'private application stderr\n')
        events = self.events()
        self.assertEqual([e['returncode'] for e in events if e['event']=='client_exit'], [7])
        raw = json.dumps(events)
        self.assertNotIn('private application', raw)
        self.assertNotIn('private argv', raw)
        self.assertNotIn('HTTP/2.0', raw)
        for path in self.logs.glob('*'):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            self.assertEqual((path/'events.jsonl').stat().st_mode & 0o777, 0o600)

    def test_h2_error_context_and_final_status_are_saved_without_retry(self):
        calls = self.root/'calls'
        error = ('error: h2 protocol error: error reading a body from connection [connection.unavailable]\n'
                 '  context: remote\n  selection_source: saved configuration\n  transport: connector\n')
        source = ('from pathlib import Path; import sys; '
                  f'Path({str(calls)!r}).open("a").write("called\\n"); '
                  f'sys.stderr.write({error!r}); sys.exit(9)')
        result = self.run_client(source)
        self.assertEqual(result.returncode, 9)
        self.assertIn(error.encode(), result.stderr)
        self.assertIn(b'connection diagnostics:', result.stderr)
        self.assertEqual(calls.read_text(), 'called\n')
        observed = '\n'.join(e.get('text','') for e in self.events())
        self.assertIn('h2 protocol error', observed)
        self.assertIn('context: remote', observed)
        self.assertIn('selection_source: saved configuration', observed)
        self.assertIn('transport: connector', observed)

    def test_connector_ssh_trace_uses_same_session_without_corrupting_protocol(self):
        stub = self.root/'ssh.py'
        stub.write_text('import pathlib,sys\na=sys.argv[1:]\n'
                        'pathlib.Path(a[a.index("-E")+1]).write_text("debug1: connection established\\n")\n'
                        'sys.stdout.buffer.write(sys.stdin.buffer.read())\n')
        config = self.root/'transport.json'
        config.write_text(json.dumps({'ssh':[sys.executable,str(stub)],
                                     'destination':'user@example.com','forward':'127.0.0.1:7400'}))
        payload = b'\x00\xffprotocol'
        result = subprocess.run([sys.executable,str(SCRIPT),'--',sys.executable,
                                 str(ROOT/'control-connection.py'),'--config',str(config)],
                                input=payload,capture_output=True,env=self.env,timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, payload)
        traces = list(self.logs.glob('*/ssh-*.log'))
        self.assertEqual(len(traces), 1)
        self.assertIn('connection established', traces[0].read_text())
        self.assertEqual(traces[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(len([e for e in self.events() if e['event']=='ssh_exec']), 1)

    def test_unwritable_log_directory_does_not_block_command(self):
        self.logs.write_text('not a directory')
        result = self.run_client('import sys; print("entry-ran"); sys.exit(7)')
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, b'entry-ran\n')

    def test_original_ssh_failure_is_visible_and_has_a_trace(self):
        stub = self.root/'failed-ssh.py'
        stub.write_text('import pathlib,sys\na=sys.argv[1:]\n'
                        'pathlib.Path(a[a.index("-E")+1]).write_text('
                        '"debug1: connecting\\nchannel 0: open failed: connect failed: Connection refused\\n")\n'
                        'sys.exit(255)\n')
        config = self.root/'transport.json'
        config.write_text(json.dumps({'ssh':[sys.executable,str(stub)],
                                     'destination':'user@example.com','forward':'127.0.0.1:1'}))
        result = subprocess.run([sys.executable,str(SCRIPT),'--',sys.executable,
                                 str(ROOT/'control-connection.py'),'--config',str(config)],
                                input=b'',capture_output=True,env=self.env,timeout=10)
        self.assertEqual(result.returncode,255)
        self.assertEqual(result.stdout,b'')
        self.assertIn(b'Connection refused',result.stderr)
        self.assertNotIn(b'debug1:',result.stderr)
        self.assertIn(b'connection diagnostics:',result.stderr)

    def test_reused_transport_error_keeps_trace_from_an_earlier_client(self):
        stub = self.root/'shared-ssh.py'
        stub.write_text('import pathlib,sys\na=sys.argv[1:]\n'
                        'pathlib.Path(a[a.index("-E")+1]).write_text("debug1: shared SSH marker\\n")\n')
        config = self.root/'transport.json'
        config.write_text(json.dumps({'ssh':[sys.executable,str(stub)],
                                     'destination':'user@example.com','forward':'127.0.0.1:7400'}))
        first = subprocess.run([sys.executable,str(SCRIPT),'--',sys.executable,
                                str(ROOT/'control-connection.py'),'--config',str(config)],
                               capture_output=True,env=self.env,timeout=10)
        self.assertEqual(first.returncode,0,first.stderr)
        second = self.run_client('import sys; print("error: disconnected [connection.unavailable]",file=sys.stderr); sys.exit(1)')
        self.assertEqual(second.returncode,1)
        snapshots=list(self.logs.glob('*/related-ssh-*.log'))
        self.assertEqual(len(snapshots),1)
        self.assertIn('shared SSH marker',snapshots[0].read_text())
        self.assertTrue(any(e['event']=='related_ssh_snapshot' for e in self.events()))

    def test_retention_removes_only_completed_owned_logs(self):
        self.logs.mkdir()
        old = self.logs/'20000101T000000Z-999999-aaaaaaaaaaaa'
        active = self.logs/f'20000101T000000Z-{os.getpid()}-bbbbbbbbbbbb'
        unrelated = self.logs/'20000101T000000Z-999998-cccccccccccc'
        for path in (old,active,unrelated):
            path.mkdir()
            (path/'keep').write_text('evidence')
        for path in (old,active):
            (path/'events.jsonl').write_text(json.dumps({
                'event':'client_start','pid':int(path.name.split('-')[1])})+'\n')
        for path in (old,active,unrelated):
            os.utime(path,(1,1))
        result=self.run_client('print("entry-ran")')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse(old.exists())
        self.assertEqual((active/'keep').read_text(),'evidence')
        self.assertEqual((unrelated/'keep').read_text(),'evidence')

    def test_term_reaches_child_and_records_signal_exit(self):
        child_file = self.root/'child-pid'
        source = ('import os,time; from pathlib import Path; '
                  f'Path({str(child_file)!r}).write_text(str(os.getpid())); '
                  'time.sleep(30)')
        process = subprocess.Popen([sys.executable,str(SCRIPT),'--',sys.executable,'-c',source],
                                   stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE,env=self.env)
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        deadline = time.monotonic()+5
        while not child_file.exists() and time.monotonic()<deadline:
            time.sleep(.02)
        self.assertTrue(child_file.exists())
        process.terminate()
        process.communicate(timeout=5)
        self.assertEqual(process.returncode, 143)
        exits = [e for e in self.events() if e['event']=='client_exit']
        self.assertEqual(exits[0]['signal'], signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(child_file.read_text()), 0)

    def test_interactive_child_keeps_terminal_and_accepts_input(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        source = ('import os,sys,tty; tty.setraw(0); '
                  'print("tty-ready:"+str(os.isatty(0) and os.isatty(1)),flush=True); '
                  'x=os.read(0,5); print("accepted:"+x.decode(),flush=True)')
        process = subprocess.Popen([sys.executable,str(SCRIPT),'--',sys.executable,'-c',source],
                                   stdin=slave,stdout=slave,stderr=slave,env=self.env)
        os.close(slave)
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        data=b''
        deadline=time.monotonic()+5
        while b'tty-ready:True' not in data and time.monotonic()<deadline:
            if select.select([master],[],[],.1)[0]: data+=os.read(master,8192)
        self.assertIn(b'tty-ready:True',data)
        os.write(master,b'/exit')
        while b'accepted:/exit' not in data and time.monotonic()<deadline:
            if select.select([master],[],[],.1)[0]:
                try: data+=os.read(master,8192)
                except OSError: break
        self.assertIn(b'accepted:/exit',data)
        self.assertEqual(process.wait(timeout=5),0)


if __name__ == '__main__':
    unittest.main()
