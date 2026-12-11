import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import ssh_transport


ROOT = Path(__file__).resolve().parents[1]


class SshTransportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, HOME=str(self.root)).start()
        self.calls = self.root / 'calls.jsonl'
        stub = self.root / 'ssh.py'
        stub.write_text(
            'import sys,json\nfrom pathlib import Path\n'
            'with Path(' + repr(str(self.calls)) + ').open("a") as f:\n'
            ' f.write(json.dumps(sys.argv[1:])+"\\n")\n'
            'sys.stdout.buffer.write(sys.stdin.buffer.read())\n')
        self.config = dict(ssh=[sys.executable, str(stub)],
                           destination='user@example.com', forward='127.0.0.1:7400')

    def test_forward_and_remote_command_use_the_same_private_control_socket(self):
        config = self.root / 'transport.json'
        config.write_text(json.dumps(self.config))
        payload = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\x00\xff'
        forwarded = subprocess.run(
            [sys.executable, str(ROOT/'control-connection.py'), '--config', str(config)],
            input=payload, capture_output=True, timeout=5)
        remote = subprocess.run(
            [*ssh_transport.command(self.config), self.config['destination'], 'remote-command'],
            input=payload, capture_output=True, timeout=5)
        self.assertEqual(forwarded.returncode, 0, forwarded.stderr)
        self.assertEqual(remote.returncode, 0, remote.stderr)
        self.assertEqual(forwarded.stdout, payload)
        self.assertEqual(remote.stdout, payload)
        first, second = [json.loads(line) for line in self.calls.read_text().splitlines()]
        sockets = [args[args.index('-S')+1] for args in [first, second]]
        self.assertEqual(sockets[0], sockets[1])
        self.assertIn('ControlMaster=auto', first)
        self.assertIn('ControlPersist=600', second)
        self.assertEqual(Path(sockets[0]).parent.stat().st_mode & 0o777, 0o700)

    def test_different_ssh_routes_and_accounts_cannot_share_authentication(self):
        commands = [ssh_transport.command(self.config)]
        commands.append(ssh_transport.command(dict(self.config, destination='other@example.com')))
        commands.append(ssh_transport.command(dict(self.config, ssh=[*self.config['ssh'], '-p', '2222'])))
        sockets = [args[args.index('-S')+1] for args in commands]
        self.assertEqual(len(set(sockets)), 3)

    def test_disabled_multiplexing_preserves_the_original_ssh_command(self):
        config = dict(self.config, ssh_multiplex=False)
        self.assertEqual(ssh_transport.command(config), config['ssh'])
        self.assertFalse((self.root/'.ssh').exists())

    def test_state_sync_and_updater_select_the_same_connection_pool(self):
        config = self.root / 'config'
        config.mkdir()
        (config/'transport.json').write_text(json.dumps(self.config))
        spec = importlib.util.spec_from_file_location('state_cache_transport_test', ROOT/'state_cache.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        import update
        state = module.Manager(config, self.root/'runtime', dict(mode='writeback'))
        self.addCleanup(state.agent.close)
        expected = ssh_transport.command(self.config)
        self.assertEqual(state.agent.command[:len(expected)], expected)
        updater = update.Updater(config)
        with patch.object(update.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout='{}')) as run:
            updater.remote('probe')
        self.assertEqual(run.call_args.args[0][:len(expected)], expected)

    def test_symlink_control_directory_is_rejected_before_connecting(self):
        directory = self.root/'.ssh'/'needy'
        directory.parent.mkdir()
        target = self.root/'shared'
        target.mkdir()
        directory.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'private directory'):
            ssh_transport.command(self.config)
        self.assertFalse(self.calls.exists())


if __name__ == '__main__':
    unittest.main()
