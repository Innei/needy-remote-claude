import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'control-connection.py'


class ControlConnectionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        stub = self.root / 'ssh stub.py'
        stub.write_text(
            'import json, os, sys\n'
            'from pathlib import Path\n'
            'with Path(os.environ["SSH_CALL"]).open("a") as output:\n'
            '    output.write(json.dumps(sys.argv[1:]) + "\\n")\n'
            'status = int(os.environ.get("SSH_EXIT", "0"))\n'
            'if status:\n'
            '    print("SSH authentication failed", file=sys.stderr)\n'
            '    sys.exit(status)\n'
            'sys.stdout.buffer.write(sys.stdin.buffer.read())\n'
        )
        self.config = self.root / 'transport.json'
        self.config.write_text(json.dumps({
            'ssh': [sys.executable, str(stub)],
            'destination': 'user@example.com',
            'forward': '127.0.0.1:7400',
            'ssh_multiplex': False,
        }))
        self.calls = self.root / 'ssh-call.jsonl'
        self.environment = dict(os.environ, SSH_CALL=str(self.calls))

    def run_connector(self, payload=b'', action=None):
        command = [sys.executable, str(SCRIPT), '--config', str(self.config)]
        if action is not None:
            command.append(action)
        return subprocess.run(
            command, input=payload, capture_output=True,
            env=self.environment, timeout=10,
        )

    def ssh_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def test_ssh_connection_preserves_protocol_without_a_tcp_probe(self):
        payload = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\x00\xff'
        for action in (None, 'connect'):
            with self.subTest(action=action):
                result = self.run_connector(payload, action)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, payload)
                self.assertEqual(result.stderr, b'')
        self.assertEqual(self.ssh_calls(), [
            ['-W', '127.0.0.1:7400', 'user@example.com'],
            ['-W', '127.0.0.1:7400', 'user@example.com'],
        ])

    def test_ssh_options_are_passed_as_separate_arguments(self):
        config = json.loads(self.config.read_text())
        config['ssh'].extend(['-p', '2222', '-o', 'IdentityFile=/keys/my key'])
        self.config.write_text(json.dumps(config))
        result = self.run_connector(b'needy-protocol')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'needy-protocol')
        self.assertEqual(self.ssh_calls(), [[
            '-p', '2222', '-o', 'IdentityFile=/keys/my key',
            '-W', '127.0.0.1:7400', 'user@example.com',
        ]])

    def test_failed_ssh_propagates_status_without_replaying_requests(self):
        self.environment['SSH_EXIT'] = '255'
        result = self.run_connector(b'unsent-protocol')
        self.assertEqual(result.returncode, 255)
        self.assertEqual(result.stdout, b'')
        self.assertIn(b'SSH authentication failed', result.stderr)
        self.assertEqual(len(self.ssh_calls()), 1)

    def test_incomplete_configuration_fails_before_opening_protocol_stream(self):
        config = json.loads(self.config.read_text())
        del config['forward']
        self.config.write_text(json.dumps(config))
        result = self.run_connector(b'unsent-protocol')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        self.assertIn(b'connection configuration failed', result.stderr)
        self.assertFalse(self.calls.exists())


if __name__ == '__main__':
    unittest.main()
