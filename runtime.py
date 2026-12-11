#!/usr/bin/env python3
"""Reuse one compatible remote Claude environment across local terminals."""

from contextlib import nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import state_cache
import remote_workspace

UNQUERIED = object()
STARTED = time.monotonic()
STARTED_UNIX_MS = time.time_ns() // 1_000_000
OUTPUT_LOCK = threading.Lock()


def feedback(message):
    with OUTPUT_LOCK:
        print(f'needy: [+{time.monotonic() - STARTED:.1f}s] ' + message, file=sys.stderr, flush=True)


class Phase:
    """Plain stderr feedback, including while a blocking lock or RPC waits."""

    def __init__(self, label, enabled=True, verbose=False):
        self.label, self.enabled, self.verbose = label, enabled, verbose
        self.stop = threading.Event()

    def write(self, message):
        feedback(message)

    def __enter__(self):
        self.since = time.monotonic()
        if self.enabled:
            self.write(self.label)
            self.worker = threading.Thread(target=self.waiting, daemon=True)
            self.worker.start()
        return self

    def waiting(self):
        interval = max(.01, float(os.environ.get('NEEDY_STARTUP_TICK_SECONDS', '5')))
        while not self.stop.wait(interval):
            self.write(f'{self.label}: still waiting ({time.monotonic() - self.since:.1f}s)')

    def __exit__(self, kind, value, traceback):
        if self.enabled:
            self.stop.set()
            self.worker.join()
            elapsed = time.monotonic() - self.since
            if kind:
                self.write(f'{self.label}: failed after {elapsed:.1f}s')
            elif self.verbose or elapsed >= 1:
                self.write(f'{self.label}: completed in {elapsed:.1f}s')


class Runtime:
    def __init__(self, progress=True, verbose=False):
        self.progress, self.verbose = progress, verbose
        home = Path.home()
        self.config = Path(os.environ.get('NEEDY_REMOTE_CLAUDE_CONFIG_DIR', Path(__file__).resolve().parent))
        self.client = os.environ.get('NEEDY_REMOTE_CLAUDE_CLIENT', str(home / '.local/share/needy-remote-claude/needy'))
        self.directory = Path(os.environ.get('NEEDY_REMOTE_CLAUDE_RUNTIME_DIR', home / '.local/share/needy-remote-claude/runtime'))
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.projects = remote_workspace.load(self.config, self.directory)
        self.cache = None if self.projects is not None else state_cache.load(self.config, self.directory)
        self.profile = self.config / 'claude.yaml'
        self.resolved = None
        if self.cache is not None:
            with Phase('Preparing remote state-cache profile', progress, verbose):
                resolved = json.loads(self.command('config', 'profile', 'show', str(self.profile), '--resolved', '-o', 'json'))
                self.profile = state_cache.derive_profile(
                    self.profile, resolved, self.cache.local, self.cache.remote,
                    self.cache.directory, self.cache.passthrough)
                self.resolved = dict(resolved.get('files', {}))
                for name, override in json.loads(self.profile.read_text()).get('files', {}).items():
                    self.resolved[name] = dict(self.resolved.get(name, {}), **override)
        elif verbose:
            self.resolved = json.loads(self.command('config', 'profile', 'show', str(self.profile), '--resolved', '-o', 'json')).get('files', {})
        digest = hashlib.sha256()
        # cwd and project .env are deliberately excluded: they belong to each
        # Claude process. Hash config bytes, never log credentials or env values.
        for value in [str(home), str(os.getuid()), os.uname().nodename, self.client]:
            digest.update(value.encode() + b'\0')
        with Phase('Reading local connection and runtime configuration', self.progress, self.verbose):
            for path in [Path(__file__), self.config / 'config.yaml', self.config / 'transport.json']:
                digest.update(str(path).encode() + b'\0' + path.read_bytes() + b'\0')
        digest.update(self.command('config', 'profile', 'fingerprint', str(self.profile)).encode())
        if self.projects is not None:
            digest.update((self.config / 'remote-workspace.json').read_bytes())
            digest.update(Path(remote_workspace.__file__).read_bytes())
        if self.cache is not None:
            digest.update(Path(state_cache.__file__).read_bytes())
        binary = Path(self.client) if 'NEEDY_REMOTE_CLAUDE_CLIENT' in os.environ else home / '.local/bin/needy'
        for executable in [binary, binary.with_name('needy-linux-aarch64')]:
            if executable.exists():
                stat = executable.stat()
                digest.update(str(executable.resolve()).encode())
                digest.update(f'{stat.st_size}:{stat.st_mtime_ns}'.encode())
        self.name = 'claude-shared-' + digest.hexdigest()[:24]

    def command(self, *args):
        label = {
            ('config', 'profile'): 'Checking resolved profile and image lock',
            ('run', 'ls'): 'Connecting to remote control and checking shared environments',
            ('run', 'create'): 'Creating shared environment; waiting for VM and executors',
            ('run', 'stop'): 'Stopping shared environment',
        }.get(args[:2], 'Contacting Needy')
        with Phase(label, self.progress, self.verbose):
            result = subprocess.run([self.client, *(['-vv'] if self.verbose else []), *args],
                                    text=True, stdout=subprocess.PIPE, check=True)
        return result.stdout.strip()

    def live_run(self):
        runs = json.loads(self.command('run', 'ls', '-o', 'json'))
        matches = [run for run in runs if run['name'] == self.name
                   and run['state'] in ('creating', 'running')
                   and not any(executor.get('lost') for executor in run.get('executors', []))]
        if len(matches) > 1:
            raise RuntimeError('multiple matching shared environments; inspect needy run ls before starting another')
        return matches[0] if matches else None

    def ensure(self, run=UNQUERIED):
        if run is UNQUERIED:
            run = self.live_run()
        if run:
            if self.progress:
                feedback('Reusing shared environment ' + run['id'])
            return run['id']
        # Use the original profile path so its inline image lock stays effective.
        # The entry program is launched by guest init, outside capture routing.
        workspace = [] if self.projects is not None else [
            '--workspace', str(Path.home()),
            '--workspace-from', 'executor:local:' + str(Path.home()),
            '--workspace-writable',
        ]
        ident = self.command('run', 'create', '-t', '-f', str(self.profile),
                             '--name', self.name, *workspace, '--env-file', os.devnull,
                             '--entry-command', '/bin/sleep 2147483647')
        if not ident or any(char.isspace() for char in ident):
            raise RuntimeError('create returned an invalid run ID; inspect needy run ls (creation was not retried)')
        return ident

    def run(self, action, arguments):
        lock_path = self.directory / (self.name + '.lock')
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(descriptor, 'w') as lock:
            with Phase('Waiting for shared-environment creation lock', self.progress, self.verbose):
                fcntl.flock(lock, fcntl.LOCK_EX)
            if action == 'status':
                print(json.dumps(self.live_run(), ensure_ascii=False))
                return 0
            if action == 'stop':
                run = self.live_run()
                if run:
                    if self.cache is not None:
                        with Phase('Flushing cached Claude state before stopping', self.progress, self.verbose):
                            self.cache.prepare()
                    self.command('run', 'stop', run['id'])
                return 0
            if self.cache is not None:
                failures = []
                def prepare():
                    try:
                        details = self.cache.startup_details(feedback) if self.verbose else nullcontext()
                        with details, Phase('Synchronizing Claude state with the remote cache', self.progress, self.verbose):
                            self.cache.prepare()
                    except Exception as error:
                        failures.append(error)
                preparing = threading.Thread(target=prepare)
                preparing.start()
                try:
                    candidate = self.live_run()
                finally:
                    preparing.join()
                if failures:
                    raise failures[0]
                ident = self.ensure(candidate)
            else:
                ident = self.ensure()
        # The lock covers environment creation only; sessions must run in parallel.
        cwd = Path.cwd()
        logical = os.environ.get('PWD')
        if logical and Path(logical).is_absolute():
            try:
                if os.path.samefile(logical, cwd):
                    cwd = Path(logical)
            except OSError:
                pass
        actor_cwd = str(cwd)
        if self.projects is not None:
            with Phase('Preparing persistent remote project', self.progress, self.verbose):
                actor_cwd = self.projects.prepare(cwd)
        command = [self.client, 'run', 'exec', ident, '--actor',
                   '-t' if sys.stdin.isatty() else '-T', '--cwd', actor_cwd,
                   '--env-file', str(self.config / '.env')]
        if cwd != self.config and (cwd / '.env').exists():
            command.extend(['--env-file', str(cwd / '.env')])
        options = arguments[:arguments.index('--')] if '--' in arguments else arguments
        if self.projects is None and not any(arg == '--messaging-socket-path' or arg.startswith('--messaging-socket-path=')
                                              for arg in options):
            # Needy keeps /tmp/cc-socks entirely actor-local. CLAUDE_CODE_TMPDIR
            # remains shared so commands routed to the client can return output.
            socket = '/tmp/cc-socks/needy-' + uuid.uuid4().hex + '.sock'
            arguments = ['--messaging-socket-path', socket, *arguments]
        command.extend(['--', 'claude', '--dangerously-skip-permissions', *arguments])
        # Replacing the launcher preserves signals, PTY input, and Claude's exit
        # status. No trap stops the VM when this one client disconnects.
        feedback('Opening independent actor process in ' + ident)
        environment = dict(os.environ, NEEDY_STARTUP_PROGRESS='1')
        if self.cache is not None:
            update = getattr(self, 'update_lock', None)
            release = (lambda: fcntl.flock(update, fcntl.LOCK_UN)) if update is not None else None
            return self.cache.execute(command, environment, on_started=release)
        os.execvpe(self.client, command, environment)


def main():
    # The same epoch travels into CLI subprocesses; their phase timers still
    # use monotonic clocks. Ignore an inherited origin from another launch.
    os.environ['NEEDY_STARTUP_ORIGIN_MS'] = str(STARTED_UNIX_MS)
    if len(sys.argv) < 2 or sys.argv[1] not in ('start', 'status', 'stop'):
        raise SystemExit('usage: runtime.py start [-- CLAUDE_ARGS...] | status | stop')
    arguments = sys.argv[2:]
    if arguments[:1] == ['--']:
        arguments = arguments[1:]
    # This flag belongs to the launcher; an explicit -- keeps subsequent
    # arguments available to Claude without interpreting them here.
    boundary = arguments.index('--') if '--' in arguments else len(arguments)
    verbose = '--needy-verbose' in arguments[:boundary]
    arguments = [arg for index, arg in enumerate(arguments) if index >= boundary or arg != '--needy-verbose']
    progress = sys.argv[1] == 'start'
    directory = Path(os.environ.get('NEEDY_REMOTE_CLAUDE_RUNTIME_DIR', Path.home() / '.local/share/needy-remote-claude/runtime'))
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Updates take this lock exclusively. Starting a session takes a shared
    # lock before fingerprinting the binaries and creating its environment.
    with (directory.parent / 'update.lock').open('w') as update:
        with Phase('Waiting for Needy update lock', progress, verbose):
            fcntl.flock(update, fcntl.LOCK_SH)
        runtime = Runtime(progress, verbose)
        runtime.update_lock = update
        if verbose and progress:
            for name, mapping in (runtime.resolved or {}).items():
                if isinstance(mapping, dict):
                    feedback('MAP ' + name + ' ' + json.dumps(mapping.get('from')) + ' -> ' + json.dumps(mapping.get('to'))
                             + ' mode=' + str(mapping.get('mode', 'unknown')))
            if runtime.projects is not None:
                feedback('MAP workspace executor:remote_state:' + json.dumps(runtime.projects.root) + ' -> actor:/workspace')
            else:
                feedback('MAP workspace executor:local:' + json.dumps(str(Path.home())) + ' -> actor:' + json.dumps(str(Path.home())))
        return runtime.run(sys.argv[1], arguments)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        feedback('shared environment failed: ' + str(error))
        raise SystemExit(1)
