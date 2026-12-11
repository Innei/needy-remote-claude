import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('needy_update', Path(__file__).resolve().parents[1] / 'update.py')
update = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(update)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.bundle = self.root / 'bundle'
        self.bundle.mkdir()
        (self.bundle / 'needy').write_text(
            '#!/bin/sh\nif [ "$1" = --version ]; then echo "needy 0.0.44"; '
            'elif [ "$1" = proxy-command ]; then echo --socket --idle-secs; '
            'else echo --actor fingerprint; fi\n')
        (self.bundle / 'needy').chmod(0o755)
        (self.bundle / 'needy-linux-aarch64').write_bytes(b'\x7fELFguest-fixture')
        self.manifest()

    def manifest(self):
        (self.bundle / 'manifest.json').write_text(json.dumps({
            'version': '0.0.44',
            'sha256': {name: hashlib.sha256((self.bundle / name).read_bytes()).hexdigest() for name in update.BINARIES},
        }))

    def test_bundle_rejects_a_tampered_guest_before_installing_either_machine(self):
        (self.bundle / 'needy-linux-aarch64').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            update.validate_bundle(self.bundle)

    def test_bundle_requires_the_same_declared_version_and_actor_support(self):
        self.assertEqual(update.validate_bundle(self.bundle)['version'], '0.0.44')
        data = json.loads((self.bundle / 'manifest.json').read_text())
        data['version'] = '0.0.45'
        (self.bundle / 'manifest.json').write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'version'):
            update.validate_bundle(self.bundle)

    def test_actor_build_without_connection_multiplexing_is_rejected(self):
        binary = self.bundle / 'needy'
        binary.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = --version ]; then echo "needy 0.0.44"; '
            'elif [ "$1" = proxy-command ]; then exit 2; '
            'else echo --actor fingerprint; fi\n')
        self.manifest()
        with self.assertRaisesRegex(ValueError, 'multiplex'):
            update.validate_bundle(self.bundle)

    def test_install_keeps_a_backup_and_verifies_installed_bytes(self):
        target = self.root / 'local' / 'needy'
        target.parent.mkdir()
        target.write_text('old binary')
        backup = self.root / 'backups'
        manifest = update.validate_bundle(self.bundle)
        update.install_pair(self.bundle, target.parent, manifest, backup)
        self.assertEqual(target.read_bytes(), (self.bundle / 'needy').read_bytes())
        self.assertEqual((backup / 'needy').read_text(), 'old binary')
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        self.assertEqual((target.parent / 'needy-linux-aarch64').read_bytes(), b'\x7fELFguest-fixture')
        self.assertTrue((target.parent / '.needy-current').is_symlink())

    def test_install_uses_a_private_snapshot_when_the_source_bundle_changes(self):
        snapshot = update.snapshot_bundle(self.bundle, self.root / 'snapshot')
        (self.bundle / 'needy').write_text('rebuilt concurrently')
        self.assertEqual(update.validate_bundle(snapshot)['version'], '0.0.44')

    def test_activation_failure_keeps_the_previous_native_and_guest_together(self):
        target = self.root / 'installed'
        target.mkdir()
        (target / 'needy').write_bytes(b'old native')
        (target / 'needy-linux-aarch64').write_bytes(b'old guest')
        replace = update.os.replace
        def fail_pointer(source, destination):
            if Path(destination).name == '.needy-current':
                raise OSError('activation failed')
            return replace(source, destination)
        with patch.object(update.os, 'replace', side_effect=fail_pointer):
            with self.assertRaisesRegex(OSError, 'activation failed'):
                update.install_pair(self.bundle, target, update.validate_bundle(self.bundle), self.root / 'backup')
        self.assertEqual((target / 'needy').read_bytes(), b'old native')
        self.assertEqual((target / 'needy-linux-aarch64').read_bytes(), b'old guest')

    def test_active_runs_are_refused_without_restarting_or_stopping_them(self):
        calls = []
        def client(*args):
            calls.append(args)
            return json.dumps([dict(id='active', state='running')])
        with self.assertRaisesRegex(RuntimeError, 'active'):
            update.drain_runs(client, False)
        self.assertEqual(calls, [('run', 'ls', '-o', 'json')])

    def test_explicit_drain_stops_only_live_runs(self):
        calls = []
        def client(*args):
            calls.append(args)
            return json.dumps([dict(id='active', state='running'), dict(id='old', state='finished')])
        update.drain_runs(client, True)
        self.assertEqual(calls[1:], [('run', 'stop', 'active')])


if __name__ == '__main__':
    unittest.main()
