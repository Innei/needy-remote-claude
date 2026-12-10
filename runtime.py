#!/usr/bin/env python3
"""Reuse one compatible remote Claude environment across local terminals."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import state_cache

UNQUERIED = object()


class Phase:
    """Plain stderr feedback, including while a blocking lock or RPC waits."""

    def __init__(self, label, enabled=True, verbose=False):
        self.label, self.enabled, self.verbose = label, enabled, verbose
        self.stop = threading.Event()

    def write(self, message):
        print('needy: ' + message, file=sys.stderr, flush=True)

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
        self.cache = state_cache.load(self.config, self.directory)
        self.profile = self.config / 'claude.yaml'
        if self.cache is not None:
            with Phase('Preparing remote state-cache profile', progress, verbose):
                resolved = json.loads(self.command('config', 'profile', 'show', str(self.profile), '--resolved', '-o', 'json'))
                self.profile = state_cache.derive_profile(
                    self.profile, resolved, self.cache.local, self.cache.remote,
                    self.cache.directory, self.cache.passthrough)
        digest = hashlib.sha256()
        # cwd and project .env are deliberately excluded: they belong to each
        # Claude process. Hash config bytes, never log credentials or env values.
        for value in [str(home), str(os.getuid()), os.uname().nodename, self.client]:
            digest.update(value.encode() + b'\0')
        with Phase('Reading local connection and runtime configuration', self.progress, self.verbose):
            for path in [Path(__file__), self.config / 'config.yaml', self.config / 'transport.json']:
                digest.update(str(path).encode() + b'\0' + path.read_bytes() + b'\0')
        digest.update(self.command('config', 'profile', 'fingerprint', str(self.profile)).encode())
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
            ('run', 'create'): 'Creating shared environment; waiting for VM and local executor',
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
                print('needy: Reusing shared environment ' + run['id'], file=sys.stderr, flush=True)
            return run['id']
        # Use the original profile path so its inline image lock stays effective.
        # The entry program is launched by guest init, outside capture routing.
        ident = self.command('run', 'create', '-t', '-f', str(self.profile),
                             '--name', self.name,
                             '--workspace', str(Path.home()),
                             '--workspace-from', 'executor:local:' + str(Path.home()),
                             '--workspace-writable', '--env-file', os.devnull,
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
                        with Phase('Synchronizing Claude state with the remote cache', self.progress, self.verbose):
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
        command = [self.client, *(['-vv'] if self.verbose else []), 'run', 'exec', ident, '--actor',
                   '-t' if sys.stdin.isatty() else '-T', '--cwd', str(cwd),
                   '--env-file', str(self.config / '.env')]
        if cwd != self.config and (cwd / '.env').exists():
            command.extend(['--env-file', str(cwd / '.env')])
        command.extend(['--', 'claude', '--dangerously-skip-permissions', *arguments])
        # Replacing the launcher preserves signals, PTY input, and Claude's exit
        # status. No trap stops the VM when this one client disconnects.
        print('needy: Opening independent actor process in ' + ident, file=sys.stderr, flush=True)
        environment = dict(os.environ, NEEDY_STARTUP_PROGRESS='1')
        if self.cache is not None:
            update = getattr(self, 'update_lock', None)
            release = (lambda: fcntl.flock(update, fcntl.LOCK_UN)) if update is not None else None
            return self.cache.execute(command, environment, on_started=release)
        os.execvpe(self.client, command, environment)


def main():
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
        return runtime.run(sys.argv[1], arguments)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print('needy: shared environment failed: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
