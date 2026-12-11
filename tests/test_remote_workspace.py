import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from remote_workspace import RemoteProjects, load


class RemoteWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / 'config'
        self.config.mkdir()
        self.project = self.root / 'project with spaces'
        self.project.mkdir()
        self.remote = self.root / 'remote with spaces'
        self.runtime = self.root / 'runtime'
        ssh = self.root / 'ssh'
        # Replace only SSH's byte transport; run the real remote Python and
        # rsync server against temporary directories on this machine.
        ssh.write_text('#!/bin/sh\nshift\nexec /bin/sh -c "$*"\n')
        ssh.chmod(0o700)
        (self.config / 'transport.json').write_text(json.dumps({
            'ssh': [str(ssh)], 'destination': 'example.test', 'forward': '127.0.0.1:1',
        }))
        (self.config / 'remote-workspace.json').write_text(json.dumps({
            'mode': 'remote', 'remote_directory': str(self.remote),
        }))
        self.git('init', '-q')
        self.git('config', 'user.email', 'user@example.com')
        self.git('config', 'user.name', 'Example')
        (self.project / 'tracked.txt').write_text('committed\n')
        (self.project / '.gitignore').write_text('node_modules/\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')

    def git(self, *args, cwd=None):
        return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(cwd or self.project), *args],
                              check=True, capture_output=True, text=True,
                              env=dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')).stdout

    def prepare(self, cwd=None):
        manager = load(self.config, self.runtime)
        self.assertIsInstance(manager, RemoteProjects)
        actor = manager.prepare(cwd or self.project)
        return actor, self.remote / Path(actor).relative_to('/workspace')

    def test_initial_seed_preserves_history_dirty_files_and_untracked_files(self):
        (self.project / 'tracked.txt').write_text('working change\n')
        (self.project / 'untracked.txt').write_text('new file\n')
        (self.project / 'node_modules').mkdir()
        (self.project / 'node_modules/ignored').write_text('generated\n')
        _, target = self.prepare()
        self.assertEqual((target / 'tracked.txt').read_text(), 'working change\n')
        self.assertEqual((target / 'untracked.txt').read_text(), 'new file\n')
        self.assertFalse((target / 'node_modules').exists())
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD', cwd=target))
        self.assertIn(' M tracked.txt', self.git('status', '--porcelain', cwd=target))
        self.assertIn('?? untracked.txt', self.git('status', '--porcelain', cwd=target))
        self.assertEqual((self.project / 'tracked.txt').read_text(), 'working change\n')

    def test_subdirectory_uses_the_same_remote_project(self):
        (self.project / 'nested').mkdir()
        (self.project / 'nested/file.txt').write_text('nested\n')
        actor, target = self.prepare(self.project / 'nested')
        self.assertEqual(Path(actor).name, 'nested')
        self.assertEqual((target / 'file.txt').read_text(), 'nested\n')

    def test_existing_remote_changes_are_not_overwritten_even_after_local_cache_loss(self):
        actor, target = self.prepare()
        (target / 'tracked.txt').write_text('remote work\n')
        (self.project / 'tracked.txt').write_text('later local work\n')
        manager = load(self.config, self.root / 'new runtime')
        self.assertEqual(manager.prepare(self.project), actor)
        self.assertEqual((target / 'tracked.txt').read_text(), 'remote work\n')
        self.assertEqual((self.project / 'tracked.txt').read_text(), 'later local work\n')

    def test_missing_configuration_preserves_the_existing_mode(self):
        (self.config / 'remote-workspace.json').unlink()
        self.assertIsNone(load(self.config, self.runtime))

    def test_a_new_git_project_keeps_its_git_worktree(self):
        project = self.root / 'new project'
        project.mkdir()
        self.git('init', '-q', cwd=project)
        (project / 'new.txt').write_text('new work\n')
        actor, _ = self.prepare(project)
        target = self.remote / Path(actor).relative_to('/workspace')
        self.assertEqual(self.git('rev-parse', '--is-inside-work-tree', cwd=target).strip(), 'true')
        self.assertEqual((target / 'new.txt').read_text(), 'new work\n')

    def test_ignored_user_artifacts_are_kept_while_dependencies_are_not_copied(self):
        with (self.project / '.gitignore').open('a') as output:
            output.write('.artideck/\n')
        artifacts = self.project / '.artideck/artifacts'
        artifacts.mkdir(parents=True)
        (artifacts / 'document.xml').write_text('<doc><p>user work</p></doc>')
        _, target = self.prepare()
        self.assertEqual((target / '.artideck/artifacts/document.xml').read_text(), '<doc><p>user work</p></doc>')

    def test_launching_from_home_does_not_copy_the_local_home(self):
        with patch.dict(os.environ, {'HOME': str(self.project)}):
            manager = load(self.config, self.runtime)
            self.assertEqual(manager.prepare(self.project), '/workspace')
        self.assertFalse(self.remote.exists())

    def test_launcher_project_does_not_copy_managed_state_backups(self):
        backup = self.config / 'backups/old-state/plugins'
        backup.mkdir(parents=True)
        (backup / 'native-hook').write_bytes(b'old platform executable')
        (self.config / 'runtime.py').write_text('# launcher source\n')
        _, target = self.prepare(self.config)
        self.assertEqual((target / 'runtime.py').read_text(), '# launcher source\n')
        self.assertFalse((target / 'backups').exists())

    def test_source_branch_can_match_the_remote_default_branch(self):
        self.git('branch', '-M', 'main')
        with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1',
                                     'GIT_CONFIG_KEY_0': 'init.defaultBranch',
                                     'GIT_CONFIG_VALUE_0': 'main'}):
            _, target = self.prepare()
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.git('rev-parse', 'HEAD', cwd=target))
        self.assertEqual(self.git('branch', '--show-current', cwd=target).strip(), 'main')


if __name__ == '__main__':
    unittest.main()
