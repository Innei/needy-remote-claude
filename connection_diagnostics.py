#!/usr/bin/env python3
"""Keep connection diagnostics without logging the protocol or program output."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid


SESSION = 'NEEDY_CONNECTION_LOG_SESSION'


def transport_key(config):
    selected = {k: config[k] for k in ('ssh', 'destination', 'forward')}
    return hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()[:24]


def configured_key():
    try:
        config = Path(os.environ.get('NEEDY_REMOTE_CLAUDE_CONFIG_DIR', Path(__file__).parent))
        return transport_key(json.loads((config / 'transport.json').read_text()))
    except (OSError, ValueError, KeyError):
        return None


def event(directory, kind, **fields):
    if directory is None:
        return
    try:
        record = dict(at=datetime.now(timezone.utc).isoformat(), event=kind,
                      pid=os.getpid(), **fields)
        fd = os.open(directory / 'events.jsonl', os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(record, ensure_ascii=True) + '\n').encode())
        finally:
            os.close(fd)
    except OSError:
        pass  # Optional diagnostics must not prevent a connection.


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def session():
    if os.environ.get('NEEDY_CONNECTION_LOG') == '0':
        return None
    try:
        root = Path(os.environ.get('NEEDY_CONNECTION_LOG_DIR',
                    Path.home() / '.local/share/needy-remote-claude/diagnostics/connections'))
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Only collect our own completed session directories. Live SSH children
        # can outlast their CLI (e.g. an executor holder), so check their PIDs too.
        previous = sorted((p for p in root.iterdir()
                           if re.fullmatch(r'\d{8}T\d{6}Z-\d+-[0-9a-f]{12}', p.name)
                           and p.is_dir() and not p.is_symlink()), reverse=True)
        for index, path in enumerate(previous):
            if index < 99 and time.time() - path.stat().st_mtime < 7 * 86400:
                continue
            pids = [int(path.name.split('-')[1])]
            try:
                with (path / 'events.jsonl').open() as records:
                    first = json.loads(records.readline(16384))
                if first.get('event') != 'client_start' or first.get('pid') != pids[0]:
                    continue
            except (OSError, ValueError):
                continue
            pids.extend(int(f.name.split('-')[1]) for f in path.glob('ssh-*.log')
                        if re.fullmatch(r'ssh-\d+-[0-9a-f]{12}\.log', f.name))
            if not any(alive(pid) for pid in pids):
                shutil.rmtree(path)
        name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        directory = root / f'{name}-{os.getpid()}-{uuid.uuid4().hex[:12]}'
        directory.mkdir(mode=0o700)
        return directory
    except OSError:
        return None


def ssh_command(config):
    command = list(config['ssh'])
    directory = os.environ.get(SESSION)
    if directory:
        directory = Path(directory)
        try:
            log = directory / f'ssh-{os.getpid()}-{uuid.uuid4().hex[:12]}.log'
            fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            # OpenSSH logs its own handshake, forward and close observations.
            # Keep exec below: supervising SSH here could orphan it when the
            # native client kills its connector process on channel teardown.
            command.extend(['-v', '-E', str(log)])
            event(directory, 'ssh_exec', destination=config['destination'],
                  forward=config['forward'], log=log.name, transport_key=transport_key(config))
        except OSError:
            pass
    return [*command, '-W', config['forward'], config['destination']]


def ssh_errors(directory):
    errors = []
    for log in directory.glob('ssh-*.log'):
        try:
            with log.open('rb') as source:
                source.seek(max(0, log.stat().st_size - 65536))
                lines = source.read(65536).decode(errors='replace').splitlines()
            errors.extend(line for line in lines if line and not line.startswith((
                'debug1:', 'debug2:', 'debug3:', 'OpenSSH_', 'Authenticated to ',
                'Transferred:', 'Bytes per second:')))
        except OSError:
            pass
    return errors[-20:]


def related_traces(directory, key):
    # A native HTTP/2 mux can keep an SSH connection from an earlier CLI alive.
    # Retain same-transport candidates on failure instead of forcing new SSH
    # connections (which would undo startup reuse).
    if key is None:
        return
    candidates = []
    try:
        for path in directory.parent.iterdir():
            if not re.fullmatch(r'\d{8}T\d{6}Z-\d+-[0-9a-f]{12}', path.name) or path.is_symlink():
                continue
            try:
                with (path / 'events.jsonl').open() as records:
                    for line in records.read(131072).splitlines():
                        record = json.loads(line)
                        if record.get('event') == 'ssh_exec' and record.get('transport_key') == key:
                            name = record.get('log', '')
                            if re.fullmatch(r'ssh-\d+-[0-9a-f]{12}\.log', name):
                                candidates.append((record['at'], path / name))
            except (OSError, ValueError, KeyError):
                continue
        for _, source in sorted(candidates, reverse=True)[:8]:
            if source.parent == directory:
                continue
            try:
                with source.open('rb') as raw:
                    size = source.stat().st_size
                    raw.seek(max(0, size - 65536))
                    data = raw.read(65536)
                target = directory / ('related-' + source.name)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as output:
                    output.write(data)
                event(directory, 'related_ssh_snapshot', source=str(source),
                      log=target.name, truncated=size > len(data))
            except OSError:
                continue
    except OSError:
        pass


def reattach_hint(command):
    # Parse only the CLI portion. Never repeat the child command, environment
    # arguments or prompts, and never suggest Start again after an unknown exit.
    args = command[1:]
    args = args[:args.index('--')] if '--' in args else args
    selection = []
    positional = []
    read_only = False
    detach = None
    references = {'--config', '--context', '--address', '--credential-file'}
    with_value = references | {'--env', '-e', '--env-file', '--cwd', '--executor',
                               '--runner', '--detach-keys', '--output', '-o',
                               '--clipboard', '--file', '-f', '--name', '-c'}
    index = 0
    while index < len(args):
        arg = args[index]
        option, equals, value = arg.partition('=')
        if option in with_value:
            if not equals:
                index += 1
                if index >= len(args):
                    break
                value = args[index]
            if option in references:
                selection.extend([option, value])
            elif option == '--detach-keys':
                detach = value
        elif arg == '--read-only':
            read_only = True
        elif not arg.startswith('-'):
            positional.append(arg)
        index += 1
    home = Path.home()
    wrapper = home / '.local/share/needy-remote-claude/needy'
    config = str(home / '.config/needy-remote-claude/config.yaml')
    # Recovery must keep this diagnostic entry point too, so a second loss
    # receives the same hint instead of bypassing it through the bare binary.
    if (command[0] == str(home / '.local/bin/needy') and wrapper.is_file()
            and ['--config', config] == selection[:2]):
        prefix = [str(wrapper), *selection[2:]]
    else:
        prefix = [sys.executable, str(Path(__file__).resolve()), '--', command[0], *selection]
    family, action = (positional + ['', ''])[:2]
    target = positional[2] if len(positional) > 2 else None
    if family in ('run', 'proc') and action == 'attach' and target:
        attach = [*prefix, family, 'attach', target]
        if read_only:
            attach.append('--read-only')
        if detach is not None:
            attach.extend(['--detach-keys', detach])
        return 'needy: reattach: after the connection recovers, run `' + shlex.join(attach) + '` if the process is still running.'
    listing = [*prefix, 'proc', 'ls']
    if family == 'run' and action == 'exec' and target:
        listing.extend(['--run', target])
    attach = [*prefix, 'proc', 'attach', 'PROCESS_ID']
    return ('needy: reattach: after the connection recovers, run `' + shlex.join(listing)
            + '`, then `' + shlex.join(attach) + '` using the running process ID.')


def run(command):
    directory = session()
    environment = dict(os.environ)
    environment.pop(SESSION, None)
    if directory is not None:
        environment[SESSION] = str(directory)
    started = time.monotonic()
    # Do not store argv: it can contain credentials, prompts or environment values.
    operation = next((command[i] + '.' + command[i+1] for i in range(1, len(command)-1)
                      if command[i] in ('run', 'config', 'image')
                      and command[i+1] in ('exec', 'get', 'create', 'stop', 'ls',
                                           'context', 'profile', 'prune')), None)
    key = configured_key()
    event(directory, 'client_start', program=Path(command[0]).name,
          operation=operation, configured_transport_key=key)
    try:
        child = subprocess.Popen(command, env=environment, stderr=subprocess.PIPE)
    except OSError as error:
        event(directory, 'client_start_failed', error=str(error))
        print('needy: cannot start client: ' + str(error), file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126
    event(directory, 'client_spawned', child_pid=child.pid)
    previous = {}
    for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
        previous[sig] = signal.getsignal(sig)

        def forward(received, _frame):
            event(directory, 'client_signal', signal=received)
            # A terminal sends INT/QUIT to the whole foreground group already.
            if received in (signal.SIGTERM, signal.SIGHUP) or not sys.stdin.isatty():
                try:
                    child.send_signal(received)
                except ProcessLookupError:
                    pass

        signal.signal(sig, forward)
    pending = b''
    candidate = None
    infrastructure = False
    disconnected = False
    captured = 0

    def observe(line):
        nonlocal candidate, infrastructure, disconnected, captured
        text = line.decode(errors='replace').rstrip('\r\n')
        # Capture only Needy's structured infrastructure error block. Application
        # stderr remains visible but is never copied into the diagnostic files.
        if text.startswith('error: '):
            candidate = text
            disconnected = disconnected or 'h2 protocol error' in text or 'stream ended before' in text
            if re.search(r'\[(?:connection|connector|executor|process)\.[a-z_.]+\]', text):
                infrastructure = True
        elif text.startswith('  context: ') and candidate:
            infrastructure = True
        elif not text.startswith(('  context: ', '  selection_source: ', '  transport: ', '  Check: ', '  reason: ')):
            candidate = None
            return
        if infrastructure and captured < 65536:
            if candidate and candidate != text:
                event(directory, 'client_diagnostic', text=candidate)
                captured += len(candidate)
            event(directory, 'client_diagnostic', text=text)
            captured += len(text)
            candidate = None

    try:
        while True:
            chunk = os.read(child.stderr.fileno(), 8192)
            if not chunk:
                break
            try:
                sys.stderr.buffer.write(chunk)
                sys.stderr.buffer.flush()
            except (BrokenPipeError, OSError):
                pass  # Still drain and reap the child if the terminal closes.
            pending += chunk
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                if len(line) <= 16384:
                    observe(line)
            if len(pending) > 16384:
                pending = b''
                candidate = None
        if pending:
            observe(pending)
        status = child.wait()
    finally:
        child.stderr.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    event(directory, 'client_exit', returncode=status,
          signal=-status if status < 0 else None,
          elapsed_ms=round((time.monotonic() - started) * 1000, 3))
    errors = ssh_errors(directory) if status and directory is not None else []
    if errors:
        # -E keeps verbose SSH chatter off the terminal; retain its original
        # error messages when the command fails, without copying protocol bytes.
        print('\n'.join(errors), file=sys.stderr)
    if status and (infrastructure or errors or disconnected):
        if directory is not None:
            related_traces(directory, key)
            print('needy: connection diagnostics: ' + str(directory), file=sys.stderr)
        # Keep recovery as the final line, after both the error and log location.
        print(reattach_hint(command), file=sys.stderr)
    return status if status >= 0 else 128 - status


if __name__ == '__main__':
    arguments = sys.argv[1:]
    if arguments[:1] == ['--']:
        arguments = arguments[1:]
    if not arguments:
        raise SystemExit('usage: connection_diagnostics.py -- CLIENT [ARGS...]')
    raise SystemExit(run(arguments))
