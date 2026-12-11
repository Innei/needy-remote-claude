#!/usr/bin/env python3
"""Stage and verify one Needy build, then install it locally and over SSH."""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

import ssh_transport


BINARIES = ('needy', 'needy-linux-aarch64')


def sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(part)
    return digest.hexdigest()


def command(args):
    return subprocess.check_output(args, text=True, timeout=120).strip()


def validate_bundle(bundle):
    manifest = json.loads((bundle / 'manifest.json').read_text())
    if set(manifest['sha256']) != set(BINARIES):
        raise ValueError('bundle manifest must name exactly the native binary and Linux guest')
    for name in BINARIES:
        if sha(bundle / name) != manifest['sha256'][name]:
            raise ValueError('checksum mismatch for ' + name)
    version = command([str(bundle / 'needy'), '--version'])
    if version != 'needy ' + manifest['version']:
        raise ValueError('bundle version does not match the native binary')
    if '--actor' not in command([str(bundle / 'needy'), 'run', 'exec', '--help']):
        raise ValueError('this build lacks run exec --actor; use a bundle from the shared-actor branch')
    if 'fingerprint' not in command([str(bundle / 'needy'), 'config', 'profile', 'fingerprint', '--help']).lower():
        raise ValueError('this build lacks the profile fingerprint capability')
    try:
        multiplex = command([str(bundle / 'needy'), 'proxy-command', '--help'])
    except subprocess.CalledProcessError:
        raise ValueError('this build lacks proxy-command multiplexing; keep a build with persistent control connections') from None
    if '--socket' not in multiplex or '--idle-secs' not in multiplex:
        raise ValueError('this build lacks proxy-command multiplexing; keep a build with persistent control connections')
    return manifest


def install_pair(bundle, target, manifest, backup):
    """Activate both executables through one atomic directory pointer."""
    target.mkdir(parents=True, exist_ok=True)
    backup.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(manifest['sha256'], sort_keys=True).encode()).hexdigest()
    release = target / '.needy-builds' / key
    release.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, expected in manifest['sha256'].items():
        if sha(bundle / name) != expected:
            raise ValueError('bundle changed before activation: ' + name)
        if (target / name).exists():
            shutil.copy2(target / name, backup / name)
        if not (release / name).exists():
            shutil.copy2(bundle / name, release / name)
        (release / name).chmod(0o755)
        if sha(release / name) != expected:
            raise ValueError('staged release checksum mismatch: ' + name)
    pointer = target / '.needy-current'
    if not pointer.exists():
        pointer.symlink_to(backup, target_is_directory=True)
    with tempfile.TemporaryDirectory(prefix='.needy-activate-', dir=target) as temporary:
        for name in manifest['sha256']:
            link = Path(temporary) / name
            link.symlink_to('.needy-current/' + name)
            os.replace(link, target / name)
        link = Path(temporary) / 'current'
        link.symlink_to(release, target_is_directory=True)
        os.replace(link, pointer)
    for name, expected in manifest['sha256'].items():
        if sha(target / name) != expected:
            raise ValueError('activated checksum mismatch: ' + name)


def snapshot_bundle(source, destination):
    destination.mkdir(mode=0o700)
    for name in (*BINARIES, 'manifest.json'):
        shutil.copy2(source / name, destination / name)
    validate_bundle(destination)
    return destination


def build_bundle(source, destination):
    subprocess.run(['make', 'release'], cwd=source, check=True)
    subprocess.run(['make', 'guest'], cwd=source, check=True)
    destination.mkdir(mode=0o700)
    for name in BINARIES:
        shutil.copy2(source / 'bin' / name, destination / name)
    version = command([str(destination / 'needy'), '--version']).removeprefix('needy ')
    (destination / 'manifest.json').write_text(json.dumps(dict(version=version, sha256={n: sha(destination / n) for n in BINARIES})))
    return destination


def drain_runs(client, stop):
    runs = json.loads(client('run', 'ls', '-o', 'json'))
    live = [run for run in runs if run['state'] in ('creating', 'running', 'stopping')]
    if live and not stop:
        raise RuntimeError('active runs: ' + ', '.join(run['id'] for run in live) + '; close them or explicitly use --stop-runs')
    for run in live:
        client('run', 'stop', run['id'])


def download_release(version, destination):
    if version == 'latest':
        release = json.loads(command(['gh', 'api', 'repos/needy-dev/needy/releases/latest']))
        version = release['tag_name']
    if not re.fullmatch(r'v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?', version):
        raise ValueError('invalid release version')
    tag = version if version.startswith('v') else 'v' + version
    archive = 'needy-aarch64-apple-darwin.tar.gz'
    subprocess.run(['gh', 'release', 'download', tag, '--repo', 'needy-dev/needy',
                    '--pattern', archive, '--pattern', archive + '.sha256', '--dir', str(destination)], check=True)
    expected = (destination / (archive + '.sha256')).read_text().split()[0]
    if sha(destination / archive) != expected:
        raise ValueError('release archive checksum mismatch')
    with tarfile.open(destination / archive) as package:
        for name in BINARIES:
            # Read only named regular files, never extract arbitrary archive paths.
            member = next((m for m in package.getmembers() if m.name.removeprefix('./') == name and m.isfile()), None)
            if member is None:
                raise ValueError('release archive lacks ' + name)
            with package.extractfile(member) as source, (destination / name).open('wb') as output:
                shutil.copyfileobj(source, output)
            (destination / name).chmod(0o755)
    manifest = dict(version=tag[1:], sha256={name: sha(destination / name) for name in BINARIES})
    (destination / 'manifest.json').write_text(json.dumps(manifest))
    return destination


# Executed by the remote account's Python over SSH. The tar stream carries only
# the two binaries and manifest; no credentials or shell-expanded data is sent.
REMOTE = r'''
import hashlib,json,os,platform,plistlib,re,shutil,subprocess,sys,tarfile,tempfile,time
from pathlib import Path
def sha(p):
 h=hashlib.sha256()
 with p.open('rb') as f:
  for part in iter(lambda:f.read(1048576),b''): h.update(part)
 return h.hexdigest()
cfg=json.loads(sys.argv[1]);action=sys.argv[2]
target=Path(cfg['remote_install_dir']).expanduser()
if not target.is_absolute(): target=Path.home()/target
service='gui/'+str(os.getuid())+'/'+cfg['remote_service_label']
def status():
 return subprocess.check_output(['launchctl','print',service],text=True,stderr=subprocess.DEVNULL)
plist=plistlib.loads((Path.home()/'Library/LaunchAgents'/(cfg['remote_service_label']+'.plist')).read_bytes())
launcher=Path(cfg.get('remote_launcher',str(target/'needy'))).expanduser()
if Path(plist['ProgramArguments'][0]).resolve()!=launcher.resolve(): raise RuntimeError('service executable differs from configured remote_launcher')
env=dict(os.environ);env.update(plist.get('EnvironmentVariables',{}))
for key in ('NEEDY_EXECUTION_CONTEXT','NEEDY_RUN','NEEDY_ENDPOINT','NEEDY_TOKEN'): env.pop(key,None)
def client(*args):
 return subprocess.check_output([str(launcher),args[0],'--context','local',*args[1:]],env=env,text=True,timeout=120).strip()
def drain():
 drain_runs(client,cfg.get('stop_runs',False))
if action=='probe':
 if platform.system()!='Darwin' or platform.machine() not in ('arm64','aarch64'): raise RuntimeError('remote must be Apple Silicon macOS')
 status()
 if cfg.get('preflight',True): drain()
 else: client('run','ls','-o','json')
 print(json.dumps(dict(install_dir=str(target),version=subprocess.check_output([str(target/'needy'),'--version'],text=True).strip())))
elif action=='prepare':
 target.mkdir(parents=True,exist_ok=True)
 stage=Path(tempfile.mkdtemp(prefix='.needy-update-',dir=target))
 with tarfile.open(fileobj=sys.stdin.buffer,mode='r|*') as archive:
  for member in archive:
   if member.name not in ('needy','needy-linux-aarch64','manifest.json') or not member.isfile(): raise RuntimeError('unexpected archive member')
   with archive.extractfile(member) as source,(stage/member.name).open('wb') as out: shutil.copyfileobj(source,out)
 manifest=json.loads((stage/'manifest.json').read_text())
 for name in ('needy','needy-linux-aarch64'):
  if sha(stage/name)!=manifest['sha256'][name]: raise RuntimeError('remote staged checksum mismatch: '+name)
  (stage/name).chmod(0o755)
 if subprocess.check_output([str(stage/'needy'),'--version'],text=True).strip()!='needy '+manifest['version']: raise RuntimeError('remote version mismatch')
 print(json.dumps(dict(stage=str(stage))))
elif action=='commit':
 stage=Path(sys.argv[3]);manifest=json.loads((stage/'manifest.json').read_text())
 if stage.parent!=target or not stage.name.startswith('.needy-update-'): raise RuntimeError('invalid staging directory')
 drain();old=status();backup=target/('backup-'+stage.name.removeprefix('.needy-update-'))
 # Unload the job while activating: no KeepAlive restart or new admission can
 # race the pointer swap. Holder-owned programs survive control shutdown.
 subprocess.run(['launchctl','bootout',service],check=True)
 oldpid=re.search(r'\bpid = (\d+)',old)
 try:
  install_pair(stage,target,manifest,backup)
 finally:
  subprocess.run(['launchctl','bootstrap','gui/'+str(os.getuid()),str(Path.home()/'Library/LaunchAgents'/(cfg['remote_service_label']+'.plist'))],check=True)
 subprocess.run(['launchctl','kickstart',service],check=True)
 for _ in range(600):
  current=status();pid=re.search(r'\bpid = (\d+)',current)
  if pid and (not oldpid or pid[1]!=oldpid[1]):
   executable_files=subprocess.run(['/usr/sbin/lsof','-a','-p',pid[1],'-d','txt','-Fn'],text=True,stdout=subprocess.PIPE).stdout
   if any(Path(line[1:]).resolve()==(target/'needy').resolve() for line in executable_files.splitlines() if line.startswith('n')): break
  time.sleep(.1)
 else: raise RuntimeError('daemon did not execute the installed binary; local installation is unchanged')
 print(json.dumps(dict(version=subprocess.check_output([str(target/'needy'),'--version'],text=True).strip(),sha256={n:sha(target/n) for n in ('needy','needy-linux-aarch64')},backup=str(backup),pid=int(pid[1]))))
 shutil.rmtree(stage)
'''


class Updater:
    def __init__(self, config):
        self.config = config
        self.transport = json.loads((config / 'transport.json').read_text())
        self.settings = json.loads((config / 'update.json').read_text()) if (config / 'update.json').exists() else {}
        self.settings.setdefault('remote_install_dir', '~/.local/bin')
        self.settings.setdefault('remote_service_label', 'dev.needy.control')
        self.client = self.settings.get('client', str(Path.home() / '.local/share/needy-remote-claude/needy'))

    def remote(self, action, argument=None, stream=None):
        script = 'from pathlib import Path\nimport os,shutil\n' + inspect.getsource(install_pair) + '\n' + inspect.getsource(drain_runs) + '\n' + REMOTE
        argv = [self.settings.get('remote_python', '/usr/bin/python3'), '-c', script,
                json.dumps(self.settings), action]
        if argument:
            argv.append(argument)
        try:
            result = subprocess.run([*ssh_transport.command(self.transport), self.transport['destination'], shlex.join(argv)],
                                    stdin=stream, stdout=subprocess.PIPE, text=True, check=True, timeout=600)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f'remote {action} failed with exit {error.returncode}; no automatic retry or rollback') from None
        return json.loads(result.stdout)

    def install(self, bundle, stop):
        manifest = validate_bundle(bundle)
        self.settings['stop_runs'] = stop
        probe = self.remote('probe')
        self.settings['remote_install_dir'] = probe['install_dir']
        with tempfile.TemporaryFile() as stream:
            with tarfile.open(fileobj=stream, mode='w:gz') as archive:
                for name in (*BINARIES, 'manifest.json'):
                    archive.add(bundle / name, arcname=name, recursive=False)
            stream.seek(0)
            staged = self.remote('prepare', stream=stream)
        # Both hosts have validated the complete bundle before either is replaced.
        # Recheck admission after upload; never replay a failed commit or rollback
        # automatically over a possibly newer installation.
        remote = self.remote('commit', staged['stage'])
        if remote['sha256'] != manifest['sha256']:
            raise RuntimeError('remote installed checksum mismatch; local installation was not changed')
        backup = Path.home() / '.local/share/needy-remote-claude/backups' / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
        local = Path(self.settings.get('local_install_dir', str(Path.home() / '.local/bin'))).expanduser()
        install_pair(bundle, local, manifest, backup)
        if command([str(local / 'needy'), '--version']) != remote['version']:
            raise RuntimeError('installed versions differ; backups were retained')
        # A responding new control plane is part of successful installation.
        self.settings['preflight'] = False
        self.remote('probe')
        print(json.dumps(dict(version=manifest['version'], local=str(local), remote=remote, backup=str(backup)), ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config-dir', type=Path, default=Path(__file__).resolve().parent)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--version', help='Release tag or latest stable release')
    source.add_argument('--bundle', type=Path, help='Directory with native binary, Linux guest and manifest.json')
    source.add_argument('--source', type=Path, help='Build native and Linux guest from this Needy checkout')
    parser.add_argument('--stop-runs', action='store_true', help='Explicitly stop active remote runs before updating')
    args = parser.parse_args()
    if platform.system() != 'Darwin' or platform.machine() not in ('arm64', 'aarch64'):
        parser.error('this updater currently targets Apple Silicon macOS on both hosts')
    lockpath = Path.home() / '.local/share/needy-remote-claude/update.lock'
    lockpath.parent.mkdir(parents=True, exist_ok=True)
    with lockpath.open('w') as lock, tempfile.TemporaryDirectory(prefix='needy-update-') as temporary:
        fcntl.flock(lock, fcntl.LOCK_EX)
        updater = Updater(args.config_dir)
        checkout = args.source or (updater.settings.get('source_dir') if not args.version and not args.bundle else None)
        if args.bundle:
            bundle = snapshot_bundle(args.bundle.resolve(), Path(temporary) / 'bundle')
        elif checkout:
            bundle = build_bundle(Path(checkout).expanduser().resolve(), Path(temporary) / 'bundle')
        else:
            bundle = download_release(args.version or 'latest', Path(temporary))
        updater.install(bundle, args.stop_runs)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
        print('needy update failed: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
