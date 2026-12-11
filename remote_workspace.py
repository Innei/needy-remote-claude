"""Seed projects once, then keep remote work authoritative without local mounts."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile


REMOTE = r'''
from pathlib import Path
import hashlib,json,os,shutil,subprocess
root=Path(spec['root']).expanduser()
root.mkdir(mode=0o700,parents=True,exist_ok=True)
key=spec['key']
assert key and all(c.isalnum() or c in '-_' for c in key)
target=root/key
records=root/'.projects';records.mkdir(mode=0o700,exist_ok=True)
marker=records/(key+'.json')
if spec['action']=='prepare':
 if marker.exists() and target.is_dir():
  print(json.dumps({'ready':True}));raise SystemExit()
 if target.exists():raise RuntimeError('remote project exists without a seed record; preserving it')
 stage=root/('.seed-'+key+'-'+spec['nonce']);stage.mkdir(mode=0o700)
 print(json.dumps({'ready':False,'stage':str(stage),'bundle':str(root/('.bundle-'+spec['nonce']))}))
else:
 stage=Path(spec['stage']);bundle=Path(spec['bundle'])
 assert stage.parent==root and stage.name.startswith('.seed-'+key+'-')
 assert bundle.parent==root and bundle.name.startswith('.bundle-')
 if spec['action']=='abort':
  shutil.rmtree(stage,ignore_errors=True);bundle.unlink(missing_ok=True)
 else:
  for item in spec['manifest']:
   relative=Path(item['path'])
   assert not relative.is_absolute() and '..' not in relative.parts
   file=stage/relative
   actual=os.readlink(file) if item['kind']=='link' else hashlib.sha256(file.read_bytes()).hexdigest()
   if actual!=item['value']:raise RuntimeError('seed content changed or failed verification: '+item['path'])
  if spec['is_git']:
   def git(*args):
    result=subprocess.run(['git','-c','core.hooksPath=/dev/null','-C',str(stage),*args],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if result.returncode:raise RuntimeError(result.stderr.decode(errors='replace'))
    return result
   git('init','-q')
   # Only this fresh staging repository is affected; preserve its copied
   # working files while allowing the source branch to match init's HEAD.
   if spec['head']:git('fetch','-q','--update-head-ok',str(bundle),'+refs/*:refs/*')
   if spec['branch']:git('symbolic-ref','HEAD','refs/heads/'+spec['branch'])
   if spec['head']:
    git('update-ref','--no-deref' if not spec['branch'] else '--create-reflog','HEAD',spec['head'])
    git('read-tree',spec['head'])
   if spec['origin']:git('remote','add','origin',spec['origin'])
  if target.exists():raise RuntimeError('remote project appeared during seeding; preserving both copies')
  stage.rename(target)
  marker.write_text(json.dumps({'source':spec['source'],'files':len(spec['manifest']),'head':spec['head']}))
  bundle.unlink(missing_ok=True)
  print(json.dumps({'ready':True,'files':len(spec['manifest'])}))
'''


def load(config, runtime):
    path = config / 'remote-workspace.json'
    if not path.exists():
        return None
    settings = json.loads(path.read_text())
    mode = settings.get('mode', 'off')
    if mode == 'off':
        return None
    if mode != 'remote':
        raise ValueError('remote-workspace mode must be off or remote')
    return RemoteProjects(config, runtime, settings)


class RemoteProjects:
    def __init__(self, config, runtime, settings):
        self.config = config.resolve()
        self.transport = json.loads((config / 'transport.json').read_text())
        self.root = settings.get('remote_directory', '~/.local/share/needy-remote-claude/remote-linux/projects')
        self.timeout = settings.get('timeout_seconds', 180)
        namespace = hashlib.sha256(json.dumps([self.transport, self.root], sort_keys=True).encode()).hexdigest()[:16]
        self.cache = runtime / 'remote-projects' / namespace
        self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)

    def git(self, root, *args, check=True):
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True, check=check)

    def rpc(self, action, key, **values):
        spec = dict(root=self.root, key=key, action=action, **values)
        script = 'import json\nspec=json.loads(' + repr(json.dumps(spec)) + ')\n' + REMOTE
        result = subprocess.run([*self.transport['ssh'], self.transport['destination'], 'python3 -'],
                                input=script, text=True, capture_output=True, timeout=self.timeout)
        if result.returncode:
            raise RuntimeError('remote project operation failed: ' + result.stderr.strip())
        return json.loads(result.stdout) if result.stdout.strip() else None

    def copy(self, source, destination, files=None):
        args = ['/usr/bin/rsync', '-az', '-e', shlex.join(self.transport['ssh'])]
        if files is not None:
            args += ['--from0', '--files-from=-']
        args += [str(source), self.transport['destination'] + ':' + shlex.quote(destination)]
        result = subprocess.run(args, input=files, capture_output=True, timeout=self.timeout)
        if result.returncode:
            raise RuntimeError('project transfer failed: ' + result.stderr.decode(errors='replace').strip())

    def manifest(self, root, files):
        result = []
        for name in files:
            file = root / name
            if file.is_symlink():
                result.append(dict(path=name, kind='link', value=os.readlink(file)))
            elif file.is_file():
                result.append(dict(path=name, kind='file', value=hashlib.sha256(file.read_bytes()).hexdigest()))
        return result

    def files(self, root):
        # Git ignores also cover user work such as artifacts and .env files.
        # Exclude generated platform dependencies explicitly instead of
        # dropping everything outside Git's index.
        excluded = {'.git', 'node_modules', 'target', '.venv', 'venv', '__pycache__', '.DS_Store'}
        managed = {'claude', 'backups', 'cache', 'config', 'profiles', 'state'}
        for directory, dirs, names in os.walk(root, followlinks=False):
            base = Path(directory)
            dirs[:] = [name for name in dirs if name not in excluded
                       and not (base == self.config and name in managed)
                       and not (base.name == '.artideck' and name == '.state')]
            for name in dirs[:] + names:
                file = base / name
                if base == self.config and (name.startswith('.needy-cached-') or name == '.claude.json'):
                    continue
                if name not in excluded and (file.is_file() or file.is_symlink()):
                    yield str(file.relative_to(root))

    def prepare(self, cwd):
        cwd = cwd.resolve()
        if cwd in (Path.home().resolve(), Path('/')):
            # A shell opened from HOME has no selected project. Never turn
            # that into a recursive copy of personal files or the whole disk.
            return '/workspace'
        top = self.git(cwd, 'rev-parse', '--show-toplevel', check=False)
        root = Path(top.stdout.decode().strip()).resolve() if top.returncode == 0 else cwd
        slug = re.sub(r'[^a-zA-Z0-9_-]+', '-', root.name).strip('-') or 'project'
        key = slug + '-' + hashlib.sha256((os.uname().nodename + '\0' + str(root)).encode()).hexdigest()[:12]
        result = str(Path('/workspace') / key / cwd.relative_to(root))
        marker = self.cache / (key + '.json')
        with (self.cache / (key + '.lock')).open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if marker.exists():
                return result
            self.seed(root, key, top.returncode == 0)
            marker.write_text(json.dumps(dict(source=str(root), actor=result)))
        return result

    def seed(self, root, key, is_git):
        import uuid
        stage = self.rpc('prepare', key, nonce=uuid.uuid4().hex)
        if stage['ready']:
            return
        try:
            if is_git:
                head = self.git(root, 'rev-parse', '--verify', 'HEAD', check=False).stdout.decode().strip()
                branch = self.git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD', check=False).stdout.decode().strip()
                origin = self.git(root, 'remote', 'get-url', 'origin', check=False).stdout.decode().strip()
            else:
                head = branch = origin = ''
            manifest = self.manifest(root, sorted(self.files(root)))
            selected = b''.join(item['path'].encode() + b'\0' for item in manifest)
            self.copy(str(root) + '/', stage['stage'] + '/', selected)
            if head:
                with tempfile.TemporaryDirectory(prefix='remote-seed-', dir=self.cache) as temporary:
                    bundle = Path(temporary) / 'history.bundle'
                    self.git(root, 'bundle', 'create', str(bundle), '--all')
                    self.copy(bundle, stage['bundle'])
            if self.manifest(root, [item['path'] for item in manifest]) != manifest:
                raise RuntimeError('local files changed during project seeding; remote project was not activated')
            self.rpc('commit', key, stage=stage['stage'], bundle=stage['bundle'], manifest=manifest,
                     head=head, branch=branch, origin=origin, source=str(root), is_git=is_git)
        except BaseException:
            try:
                self.rpc('abort', key, stage=stage['stage'], bundle=stage['bundle'])
            except Exception:
                pass  # Preserve the original transfer error if SSH also failed.
            raise


if __name__ == '__main__':
    config = Path(os.environ.get('NEEDY_REMOTE_CLAUDE_CONFIG_DIR', Path(__file__).resolve().parent))
    runtime = Path(os.environ.get('NEEDY_REMOTE_CLAUDE_RUNTIME_DIR', Path.home() / '.local/share/needy-remote-claude/runtime'))
    manager = load(config, runtime)
    if manager is not None:
        print(manager.prepare(Path.cwd()))
