import json
import os
from pathlib import Path
import socket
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
        self.server = socket.socket()
        self.server.bind(('127.0.0.1', 0))
        self.addCleanup(self.server.close)
        self.cache = self.root / 'hostname'
        self.cache.write_text('cached-endpoint.trycloudflare.com\n')
        stub = self.root / 'ssh.py'
        stub.write_text(
            '#!' + sys.executable + '\n'
            'import json, os, sys\n'
            'from pathlib import Path\n'
            'Path(os.environ["SSH_CALL"]).write_text(json.dumps(sys.argv[1:]))\n'
            'if "-W" in sys.argv or "--hostname" in sys.argv:\n'
            '    sys.stdout.buffer.write(sys.stdin.buffer.read())\n'
            'else:\n'
            '    print(os.environ.get("SSH_OUTPUT", ""))\n'
            'sys.exit(int(os.environ.get("SSH_EXIT", "0")))\n'
        )
        stub.chmod(0o700)
        self.config = self.root / 'transport.json'
        self.config.write_text(json.dumps({
            'ssh': [sys.executable, str(stub)],
            'destination': 'user@example.com',
            'probe_host': '127.0.0.1',
            'probe_port': self.server.getsockname()[1],
            'forward': '127.0.0.1:7400',
            'cloudflared': str(stub),
            'hostname_file': str(self.cache),
            'remote_log': '/home/user/tunnel/quick.log',
        }))
        self.environment = dict(os.environ, SSH_CALL=str(self.root / 'ssh-call.json'))

    def run_connector(self, action='connect', payload=b''):
        return subprocess.run(
            [sys.executable, str(SCRIPT), '--config', str(self.config), action],
            input=payload, capture_output=True, env=self.environment, timeout=10,
        )

    def ssh_call(self):
        return json.loads((self.root / 'ssh-call.json').read_text())

    def test_reachable_direct_connection_preserves_protocol_bytes(self):
        self.server.listen()
        result = self.run_connector(payload=b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\x00\xff')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n\x00\xff')
        self.assertEqual(self.ssh_call(), ['-W', '127.0.0.1:7400', 'user@example.com'])

    def test_route_probe_reports_reachability_without_opening_protocol_stream(self):
        for reachable, expected in [(False, b'fallback\n'), (True, b'direct\n')]:
            with self.subTest(reachable=reachable):
                if reachable:
                    self.server.listen()
                result = self.run_connector('route', payload=b'unsent-protocol')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)
                self.assertFalse((self.root / 'ssh-call.json').exists())

    def test_unreachable_direct_connection_uses_cached_tunnel(self):
        result = self.run_connector(payload=b'needy-protocol\x00\xff')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'needy-protocol\x00\xff')
        call = self.ssh_call()
        self.assertEqual(call, [
            'access', 'tcp', '--hostname',
            'cached-endpoint.trycloudflare.com',
        ])

    def test_missing_fallback_fails_before_starting_a_protocol_stream(self):
        self.cache.unlink()
        result = self.run_connector(payload=b'unsent-protocol')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        self.assertIn(b'no cached Cloudflare', result.stderr)
        self.assertFalse((self.root / 'ssh-call.json').exists())

    def test_invalid_cached_hostname_is_rejected(self):
        self.cache.write_text('endpoint.trycloudflare.com; touch /tmp/unwanted\n')
        result = self.run_connector()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        self.assertIn(b'invalid Cloudflare hostname', result.stderr)
        self.assertFalse((self.root / 'ssh-call.json').exists())

    def test_refresh_uses_latest_remote_endpoint(self):
        self.server.listen()
        self.environment['SSH_OUTPUT'] = (
            'https://old-endpoint.trycloudflare.com\n'
            'https://new-endpoint.trycloudflare.com\n'
        )
        result = self.run_connector('refresh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'')
        self.assertEqual(self.cache.read_text(), 'new-endpoint.trycloudflare.com\n')

    def test_failed_refresh_preserves_existing_fallback(self):
        self.server.listen()
        self.environment.update(SSH_EXIT='255', SSH_OUTPUT='not a tunnel address')
        result = self.run_connector('refresh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'')
        self.assertEqual(self.cache.read_text(), 'cached-endpoint.trycloudflare.com\n')


if __name__ == '__main__':
    unittest.main()
