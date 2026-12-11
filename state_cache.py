#!/usr/bin/env python3
"""Persistent remote Claude state, synchronized in batches over one SSH stream.

The actor mounts a directory on the control host. This module synchronizes
that directory with the initiating machine, independently of individual FUSE
calls. Source profiles and project mounts are never rewritten.
"""
import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import queue
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib


MAX_FRAME = 128 * 1024 * 1024
MAX_JSON_BASE = 2 * 1024 * 1024
MISSING = object()


def encode_frame(value):
    payload = json.dumps(value, separators=(',', ':')).encode()
    if len(payload) > MAX_FRAME:
        raise ValueError('cache batch exceeds frame limit; split large state files before enabling caching')
    if len(payload) >= 4096:
        compressed = zlib.compress(payload)
        if len(compressed) * 4 / 3 < len(payload) * .9:
            payload = json.dumps({'zlib': base64.b64encode(compressed).decode()}, separators=(',', ':')).encode()
    return payload + b'\n'


def decode_frame(payload):
    if len(payload) > MAX_FRAME + 1:
        raise ValueError('cache response exceeds frame limit')
    value = json.loads(payload)
    if isinstance(value, dict) and set(value) == {'zlib'}:
        try:
            decoder = zlib.decompressobj()
            payload = decoder.decompress(base64.b64decode(value['zlib'], validate=True), MAX_FRAME + 1)
            if len(payload) > MAX_FRAME or decoder.unconsumed_tail:
                raise ValueError('cache response exceeds frame limit')
            if not decoder.eof or decoder.unused_data:
                raise ValueError('incomplete or trailing compressed cache data')
        except zlib.error as error:
            raise ValueError('corrupt compressed cache data') from error
        value = json.loads(payload)
    return value


class Changed(RuntimeError):
    """A file changed after it was observed; leave it for the next cycle."""


def metadata(entry):
    return None if entry is None else {k: v for k, v in entry.items() if k != 'data'}


def file_entry(data, mode=0o600):
    return dict(kind='file', mode=mode, size=len(data), hash=hashlib.sha256(data).hexdigest(),
                data=base64.b64encode(data).decode('ascii'))


def transient(path):
    return any(part.startswith('.needy-cache-') or '.tmp.' in part
               or part in ('.claude.json.lock', 'settings.json.lock')
               for part in PurePosixPath(path).parts)


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.needy-cache-', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=True, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Tree:
    def __init__(self, root, passthrough=()):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.hashes = {}
        self.observer = None
        self.passthrough = tuple(passthrough)
        for relative in self.passthrough:
            self.path(relative).mkdir(mode=0o700, parents=True, exist_ok=True)

    def excluded(self, path):
        return transient(path) or any(path == p or path.startswith(p + '/') for p in self.passthrough)

    def path(self, relative):
        parsed = PurePosixPath(relative)
        if (not relative or parsed.is_absolute() or str(parsed) != relative
                or any(p in ('.', '..') for p in parsed.parts) or relative == '.'):
            raise ValueError('invalid relative cache path')
        path = self.root
        for component in parsed.parts[:-1]:
            path = path / component
            if path.is_symlink():
                raise ValueError('cache path traverses a symlink')
        return self.root / relative

    @contextmanager
    def operation(self, operation, relative):
        if self.observer is None:
            yield
            return
        started_at, start = time.time(), time.monotonic()
        ok = False
        try:
            yield
            ok = True
        finally:
            self.observer(dict(operation=operation, path=str(self.root / relative),
                               relative=relative, started_at=started_at,
                               duration_ms=round((time.monotonic()-start)*1000, 3), ok=ok))

    def read(self, relative, payload=True):
        with self.operation('READ' if payload else 'INSPECT', relative):
            return self._read(relative, payload)

    def _read(self, relative, payload=True):
        path = self.path(relative)
        try:
            before = path.lstat()
        except FileNotFoundError:
            return None
        mode = stat.S_IMODE(before.st_mode)
        if stat.S_ISLNK(before.st_mode):
            return dict(kind='link', target=os.readlink(path))
        if stat.S_ISDIR(before.st_mode):
            return dict(kind='dir', mode=mode)
        if not stat.S_ISREG(before.st_mode):
            return None
        signature = (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, mode)
        cached = self.hashes.get(relative)
        if not payload and cached and cached[0] == signature:
            return dict(cached[1])
        # O_NOFOLLOW prevents an exchanged final symlink from reading outside.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            digest = hashlib.sha256()
            chunks = []
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
                if payload:
                    chunks.append(chunk)
            after = os.fstat(stream.fileno())
        if ((opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                != (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                or (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (before.st_size, before.st_mtime_ns, before.st_ctime_ns)):
            raise Changed('file changed while reading: ' + relative)
        entry = dict(kind='file', mode=mode, size=before.st_size, hash=digest.hexdigest())
        self.hashes[relative] = (signature, entry)
        if payload:
            entry = dict(entry, data=base64.b64encode(b''.join(chunks)).decode('ascii'))
        return entry

    def snapshot(self):
        result = {}
        for directory, names, files in os.walk(self.root, followlinks=False):
            prefix = Path(directory).relative_to(self.root)
            names[:] = [n for n in names if not self.excluded((prefix / n).as_posix())]
            for name in sorted(names + files):
                relative = (prefix / name).as_posix()
                if not self.excluded(relative):
                    entry = self.read(relative, payload=False)
                    if entry is not None:
                        result[relative] = entry
        return result

    @contextmanager
    def config_lock(self, relative):
        # Claude uses a directory lock beside .claude.json. Cooperate with the
        # real writer instead of taking only a synchronizer-private mutex.
        if Path(relative).name != '.claude.json':
            yield
            return
        lock = self.path(relative + '.lock')
        deadline = time.monotonic() + 2
        while True:
            try:
                lock.mkdir(mode=0o700)
                inode = lock.stat().st_ino
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise Changed('configuration lock is busy: ' + relative)
                time.sleep(.025)
        try:
            yield
        finally:
            try:
                if lock.lstat().st_ino == inode:
                    lock.rmdir()
            except FileNotFoundError:
                pass

    def apply(self, relative, expected, desired):
        with self.operation('DELETE' if desired is None else 'WRITE', relative):
            return self._apply(relative, expected, desired)

    def _apply(self, relative, expected, desired):
        path = self.path(relative)
        data = None
        if desired is not None:
            if desired.get('kind') not in ('file', 'link', 'dir'):
                raise ValueError('unsupported cache entry')
            if desired['kind'] == 'file':
                data = base64.b64decode(desired['data'], validate=True)
                if hashlib.sha256(data).hexdigest() != desired['hash'] or len(data) != desired['size']:
                    raise ValueError('cache payload checksum mismatch')
            if desired['kind'] == 'link' and (not isinstance(desired.get('target'), str) or '\0' in desired['target']):
                raise ValueError('invalid cache symlink')
        with self.config_lock(relative):
            current = self.read(relative, payload=False)
            if current != expected:
                raise Changed('file changed before writing: ' + relative)
            if current == metadata(desired):
                return
            if desired is None:
                if current is not None:
                    path.rmdir() if current['kind'] == 'dir' else path.unlink()
                return
            if current is not None and current['kind'] != desired['kind']:
                path.rmdir() if current['kind'] == 'dir' else path.unlink()
                current = None
            if desired['kind'] == 'dir':
                path.mkdir(mode=desired['mode'], exist_ok=True)
                path.chmod(desired['mode'])
                return
            temporary = None
            try:
                if desired['kind'] == 'link':
                    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.needy-cache-')
                    os.close(fd)
                    temporary = Path(name)
                    temporary.unlink()
                    temporary.symlink_to(desired['target'])
                elif desired['kind'] == 'file':
                    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.needy-cache-', delete=False) as stream:
                        temporary = Path(stream.name)
                        stream.write(data)
                        stream.flush()
                        os.fchmod(stream.fileno(), desired['mode'])
                        os.fsync(stream.fileno())
                else:
                    raise ValueError('unsupported cache entry')
                # Recheck after preparing the replacement. The .claude.json
                # directory lock serializes compliant writers; other files use
                # best-effort CAS and retain conflicts for uncoordinated edits.
                if self.read(relative, payload=False) != current:
                    raise Changed('file changed during preparation: ' + relative)
                os.replace(temporary, path)
                self.hashes.pop(relative, None)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)


def change_order(change):
    path = change['path']
    desired = change['desired']
    if desired is not None:
        return (0 if desired['kind'] == 'dir' else 1, path.count('/'), path)
    return (3 if (change['expected'] or {}).get('kind') == 'dir' else 2, -path.count('/'), path)


def serve(root, passthrough=()):
    tree = Tree(root, passthrough)
    for line in sys.stdin.buffer:
        request = {}
        observations = []
        tree.observer = None
        try:
            if len(line) > MAX_FRAME:
                raise ValueError('cache request exceeds frame limit')
            request = decode_frame(line)
            tree.observer = observations.append if request.get('diagnostics') else None
            action = request['action']
            if action == 'snapshot':
                value = dict(root=str(tree.root), entries=tree.snapshot())
            elif action == 'read':
                value = {p: tree.read(p) for p in request['paths']}
            elif action == 'apply':
                value = {}
                for change in sorted(request['changes'], key=change_order):
                    try:
                        tree.apply(change['path'], change['expected'], change['desired'])
                        value[change['path']] = None
                    except (OSError, ValueError, Changed) as error:
                        value[change['path']] = str(error)
            else:
                raise ValueError('unknown cache operation')
            response = dict(id=request['id'], ok=True, value=value)
        except Exception as error:
            response = dict(id=request.get('id'), ok=False, error=str(error))
        if tree.observer is not None:
            response['observations'] = observations
        sys.stdout.buffer.write(encode_frame(response))
        sys.stdout.buffer.flush()


class Agent:
    def __init__(self, command, timeout=60):
        self.command, self.timeout = command, timeout
        self.process = None
        self.serial = 0
        self.stderr = None
        self.observer = None

    def close(self, abort=False):
        if self.process is not None:
            process, self.process = self.process, None
            try:
                if abort and process.poll() is None:
                    process.kill()
                process.stdin.close()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait(timeout=2)
            finally:
                process.stdout.close()
                self.stderr.close()

    def start(self):
        self.close()
        self.stderr = tempfile.TemporaryFile()
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.stderr)
        replies = self.replies = queue.Queue()
        stream = self.process.stdout
        def read():
            try:
                while True:
                    line = stream.readline(MAX_FRAME + 1)
                    if not line or len(line) > MAX_FRAME:
                        replies.put(None)
                        return
                    replies.put(line)
            except (OSError, ValueError):
                replies.put(None)
        threading.Thread(target=read, daemon=True).start()

    def call(self, action, **arguments):
        if self.process is None:
            self.start()
        self.serial += 1
        frame = encode_frame(dict(id=self.serial, action=action, **arguments))
        try:
            deadline = time.monotonic() + self.timeout
            sent = queue.Queue()
            stream = self.process.stdin
            def write():
                try:
                    stream.write(frame)
                    stream.flush()
                    sent.put(None)
                except (OSError, ValueError) as error:
                    sent.put(error)
            threading.Thread(target=write, daemon=True).start()
            error = sent.get(timeout=max(.001, deadline-time.monotonic()))
            if error is not None:
                raise error
            response = self.replies.get(timeout=max(.001, deadline-time.monotonic()))
            if response is None:
                raise RuntimeError('remote state-cache connection closed')
            response = decode_frame(response)
            if response['id'] != self.serial:
                raise RuntimeError('state-cache response ID mismatch')
            if self.observer is not None:
                for observation in response.get('observations', []):
                    self.observer(observation)
            if not response['ok']:
                raise RuntimeError('remote state-cache: ' + response['error'])
            return response['value']
        except (OSError, ValueError, RuntimeError, queue.Empty) as error:
            self.close(abort=True)
            if isinstance(error, queue.Empty):
                raise RuntimeError('state-cache request timed out; remote changes are retained') from None
            raise


def equal_value(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(equal_value(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(equal_value(a, b) for a, b in zip(left, right))
    return left == right


def merge_value(base, local, remote):
    if equal_value(local, remote):
        return local
    if equal_value(local, base):
        return remote
    if equal_value(remote, base):
        return local
    if isinstance(base, dict) and isinstance(local, dict) and isinstance(remote, dict):
        result = {}
        for key in base.keys() | local.keys() | remote.keys():
            value = merge_value(base.get(key, MISSING), local.get(key, MISSING), remote.get(key, MISSING))
            if value is not MISSING:
                result[key] = value
        return result
    raise Changed('both sides changed the same value')


def merge_entry(base, local, remote):
    if not all(e is not None and e['kind'] == 'file' and 'data' in e for e in (base, local, remote)):
        raise Changed('both sides changed the same file')
    modes = merge_value(base['mode'], local['mode'], remote['mode'])
    try:
        values = [json.loads(base64.b64decode(e['data'])) for e in (base, local, remote)]
        merged = merge_value(*values)
    except (ValueError, UnicodeError):
        raise Changed('both sides changed a non-JSON file') from None
    return file_entry(json.dumps(merged, ensure_ascii=False, indent=2).encode(), modes)


class Cache:
    def __init__(self, local, directory, agent, passthrough=()):
        self.tree = Tree(local, passthrough)
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.agent = agent
        self.trace_lock = threading.Lock()
        self.observer = None

    @property
    def trace_file(self):
        return self.directory / ('sync-' + str(os.getpid()) + '.jsonl')

    def record(self, event, **fields):
        # Diagnostics belong to this launcher, never to Claude's terminal.
        # Only explicitly selected metadata is recorded, never RPC bodies.
        row = dict(time=time.time(), pid=os.getpid(), event=event, **fields)
        line = json.dumps(row, separators=(',', ':')).encode() + b'\n'
        try:
            with self.trace_lock:
                path = self.trace_file
                if path.exists() and path.stat().st_size >= 4 * 1024 * 1024:
                    os.replace(path, path.with_name(path.name + '.1'))
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
                try:
                    os.write(fd, line)
                finally:
                    os.close(fd)
        except OSError:
            # A diagnostics failure must not interrupt state synchronization
            # or fall back to printing into the interactive terminal.
            pass
        if self.observer is not None:
            self.observer(row)

    def measured(self, event, action, **fields):
        started_at, start = time.time(), time.monotonic()
        try:
            value = action()
        except Exception as error:
            self.record(event, started_at=started_at, duration_s=round(time.monotonic()-start, 6),
                        ok=False, error=str(error), **fields)
            raise
        self.record(event, started_at=started_at, duration_s=round(time.monotonic()-start, 6),
                    ok=True, **fields)
        return value

    def remote_call(self, action, **arguments):
        if self.observer is not None:
            arguments['diagnostics'] = True
        fields = {}
        if action == 'read':
            fields['paths'] = arguments['paths']
        elif action == 'apply':
            fields['paths'] = [c['path'] for c in arguments['changes']]
            fields['file_bytes'] = sum((c['desired'] or {}).get('size', 0) for c in arguments['changes'])
        return self.measured('rpc.' + action, lambda: self.agent.call(action, **arguments), **fields)

    def sync(self):
        started_at, start = time.time(), time.monotonic()
        self.record('sync.wait_lock')
        with (self.directory / 'sync.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            waited = time.monotonic() - start
            self.record('sync.lock_acquired', started_at=started_at, duration_s=round(waited, 6))
            try:
                result = self._sync(waited)
            except Exception as error:
                self.record('sync.failed', started_at=started_at, duration_s=round(time.monotonic()-start, 6), error=str(error))
                raise
            self.record('sync.end', started_at=started_at, duration_s=round(time.monotonic()-start, 6),
                        uploaded=result['uploaded'], downloaded=result['downloaded'],
                        conflicts=result['conflicts'], pending=result['pending'])
            return result

    def _sync(self, lock_wait_s=0):
        start = time.monotonic()
        state_path = self.directory / 'baseline.json'
        state = json.loads(state_path.read_text()) if state_path.exists() else dict(entries={}, json={})
        base = state['entries']
        local = self.measured('snapshot.local', self.tree.snapshot)
        remote = self.remote_call('snapshot')['entries']
        paths = sorted(p for p in base.keys() | local.keys() | remote.keys()
                       if local.get(p) != base.get(p) or remote.get(p) != base.get(p))
        def needs_remote_body(path):
            observed = remote.get(path)
            return observed is not None and observed != local.get(path) and observed != base.get(path)
        payloads = {}
        # Bound each batch rather than putting an entire plugin tree in one frame.
        wanted, estimated = [], 0
        for path in paths:
            if not needs_remote_body(path):
                continue
            size = remote[path].get('size', 0)
            if wanted and (len(wanted) >= 64 or estimated + size > 6 * 1024 * 1024):
                payloads.update(self.remote_call('read', paths=wanted))
                wanted, estimated = [], 0
            wanted.append(path)
            estimated += size
        if wanted:
            payloads.update(self.remote_call('read', paths=wanted))
        goals, conflicts, pending = {}, [], []
        for path in paths:
            try:
                l = self.measured('file.read_local', lambda: self.tree.read(path), path=path)
                r = payloads.get(path)
                if metadata(l) != local.get(path) or (needs_remote_body(path) and metadata(r) != remote.get(path)):
                    raise Changed('file changed after snapshot')
                if local.get(path) == remote.get(path):
                    goal = l
                elif local.get(path) == base.get(path):
                    goal = r
                elif remote.get(path) == base.get(path):
                    goal = l
                else:
                    try:
                        if not path.endswith('.json'):
                            raise Changed('concurrent file edits')
                        goal = merge_entry(state['json'].get(path), l, r)
                    except Changed:
                        conflicts.append(path)
                        atomic_json(self.directory / 'conflicts' / (hashlib.sha256(path.encode()).hexdigest() + '.json'),
                                    dict(path=path, local=l, remote=r, base=state['json'].get(path)))
                        continue
                goals[path] = goal
            except (OSError, Changed) as error:
                pending.append(dict(path=path, error=str(error)))
        remote_changes = [dict(path=p, expected=remote.get(p), desired=g) for p, g in goals.items() if remote.get(p) != metadata(g)]
        outcomes = {}
        # Limit transferred payload bytes, including the base64 expansion.
        batch, size = [], 0
        for change in sorted(remote_changes, key=change_order):
            length = len(json.dumps(change))
            if batch and (len(batch) >= 64 or size + length > 8 * 1024 * 1024):
                outcomes.update(self.remote_call('apply', changes=batch))
                batch, size = [], 0
            batch.append(change)
            size += length
        if batch:
            outcomes.update(self.remote_call('apply', changes=batch))
        uploaded, downloaded = 0, 0
        for path, goal in sorted(goals.items(), key=lambda item: change_order(dict(path=item[0], expected=local.get(item[0]), desired=item[1]))):
            if outcomes.get(path):
                pending.append(dict(path=path, error=outcomes[path]))
                continue
            try:
                if local.get(path) != metadata(goal):
                    self.measured('file.apply_local', lambda: self.tree.apply(path, local.get(path), goal), path=path)
                    downloaded += int((goal or local.get(path) or {}).get('kind') != 'dir')
                if remote.get(path) != metadata(goal):
                    uploaded += int((goal or remote.get(path) or {}).get('kind') != 'dir')
                if goal is None:
                    base.pop(path, None)
                    state['json'].pop(path, None)
                else:
                    base[path] = metadata(goal)
                    if path.endswith('.json') and goal['kind'] == 'file' and len(goal['data']) <= MAX_JSON_BASE:
                        state['json'][path] = goal
                    else:
                        state['json'].pop(path, None)
            except (OSError, Changed) as error:
                pending.append(dict(path=path, error=str(error)))
        atomic_json(state_path, state)
        result = dict(uploaded=uploaded, downloaded=downloaded, conflicts=conflicts, pending=pending,
                      elapsed_s=round(time.monotonic()-start, 3), updated_at=time.time(),
                      lock_wait_s=round(lock_wait_s, 6), trace_file=str(self.trace_file))
        atomic_json(self.directory / 'status.json', result)
        return result


def derive_profile(source, resolved, local, remote, directory, passthrough=()):
    source, local, directory = Path(source).resolve(), Path(local).resolve(), Path(directory)
    if 'needy_state_cache' in resolved.get('executors', {}):
        raise ValueError('profile already defines reserved executor needy_state_cache')
    overrides = {}
    for name, mapping in resolved.get('files', {}).items():
        if not isinstance(mapping, dict) or mapping.get('mode') != 'mount':
            continue
        origin = mapping.get('from', '')
        path = Path(origin[len('executor:local:'):]).expanduser() if origin.startswith('executor:local:') else None
        if path is not None and not path.is_absolute():
            path = source.parent / path
        if path is not None and path.resolve() == local:
            # An absent runner places a native executor on the control host.
            # FileMode::Mount consumes executor-to-actor mappings; `host:` is
            # reserved for transfer/sync mappings and is ignored by mounts.
            overrides[name] = {'from': 'executor:needy_state_cache:' + remote}
            for index, relative in enumerate(passthrough):
                overrides['state_cache_' + name + '_' + str(index)] = dict(
                    mode='mount', **{'from': 'executor:local:' + str(local / relative),
                                     'to': mapping['to'].rstrip('/') + '/' + relative},
                    writable=mapping.get('writable', False))
    if not overrides:
        raise ValueError('state cache requires a mount from executor:local for its local_directory')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Needy resolves relative references in an extends chain from the child
    # document's directory. Keep the generated child beside its source so a
    # relative image/recipe/file reference keeps its original meaning.
    identity = hashlib.sha256(str(directory.resolve()).encode()).hexdigest()[:16]
    target = source.parent / ('.needy-cached-' + identity + '.json')
    desired = dict(extends=str(source), files=overrides, executors={'needy_state_cache': {'driver': 'native'}})
    if not target.exists() or json.loads(target.read_text()) != desired:
        atomic_json(target, desired)
    source_lock = Path(str(source) + '.lock')
    target_lock = Path(str(target) + '.lock')
    if source_lock.exists():
        content = source_lock.read_bytes()
        if not target_lock.exists() or target_lock.read_bytes() != content:
            # This is our generated companion, never the source lock.
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.needy-cache-', delete=False) as stream:
                temp = Path(stream.name)
                stream.write(content)
            os.replace(temp, target_lock)
    elif target_lock.exists():
        target_lock.unlink()
    return target


class Manager:
    def __init__(self, config, runtime, settings):
        # The agent runs this file's source remotely without local helper
        # modules. Only the initiating machine constructs an SSH connection.
        import ssh_transport

        self.config = Path(config).expanduser().resolve()
        self.settings = settings
        self.interval = float(settings.get('interval_seconds', 2))
        if not math.isfinite(self.interval) or not .25 <= self.interval <= 3600:
            raise ValueError('state-cache interval_seconds must be between 0.25 and 3600')
        local = Path(settings.get('local_directory', self.config / 'claude')).expanduser()
        self.local = (local if local.is_absolute() else self.config / local).resolve()
        self.passthrough = settings.get('pass_through', ['plugins', 'projects', 'file-history', 'skills'])
        if not isinstance(self.passthrough, list) or not all(isinstance(p, str) for p in self.passthrough):
            raise ValueError('state-cache pass_through must be a list of relative directory paths')
        transport = json.loads((self.config / 'transport.json').read_text())
        key = hashlib.sha256(json.dumps([str(self.local), transport, settings.get('remote_directory'), self.passthrough], sort_keys=True).encode()).hexdigest()[:24]
        self.remote = settings.get('remote_directory', '~/.local/share/needy-remote-claude/state-cache/' + key + '/files')
        if not isinstance(self.remote, str) or not self.remote.startswith(('/', '~/')):
            raise ValueError('state-cache remote_directory must be absolute or start with ~/')
        self.directory = Path(runtime) / 'state-cache' / key
        remote_python = settings.get('remote_python', '/usr/bin/python3')
        source = Path(__file__).read_text()
        command = [*ssh_transport.command(transport), transport['destination'], shlex.join([remote_python, '-u', '-c', source, 'agent', self.remote, json.dumps(self.passthrough)])]
        self.agent = Agent(command, timeout=float(settings.get('timeout_seconds', 60)))
        self.cache = Cache(self.local, self.directory, self.agent, self.passthrough)

    @contextmanager
    def startup_details(self, feedback):
        """Detailed sync output is scoped to preflight, before a child owns TTY."""
        def display(row):
            event = row['event']
            if event == 'file.operation':
                feedback(f"{row['operation']} {row['side']} {json.dumps(row['path'], ensure_ascii=False)} "
                         f"duration={row['duration_ms']:.3f}ms {'ok' if row['ok'] else 'failed'} (filesystem operation)")
            elif event.startswith('rpc.'):
                direction = 'remote -> local' if event in ('rpc.read', 'rpc.snapshot') else 'local -> remote'
                paths = json.dumps(row.get('paths', []), ensure_ascii=False)
                feedback(f"RPC {event[4:].upper()} {direction} paths={paths} "
                         f"duration={row['duration_s']*1000:.3f}ms (whole batch round trip)")
        self.cache.observer = display
        self.cache.tree.observer = lambda row: self.cache.record('file.operation', side='local', **row)
        self.agent.observer = lambda row: self.cache.record('file.operation', side='remote', **row)
        feedback('MAP local ' + json.dumps(str(self.local)) + ' <-> remote cache ' + json.dumps(self.remote))
        feedback('Startup file details: ' + str(self.cache.trace_file))
        try:
            yield
        finally:
            self.cache.observer = None
            self.cache.tree.observer = None
            self.agent.observer = None

    def prepare(self):
        result = self.cache.sync()
        if result['conflicts'] or result['pending']:
            raise RuntimeError('state-cache has conflicts or pending changes; originals retained; inspect ' + str(self.directory / 'status.json'))
        return result

    def execute(self, command, environment, on_started=None):
        stop = threading.Event()
        def worker():
            failed = False
            while not stop.wait(self.interval):
                try:
                    result = self.cache.sync()
                    if result['conflicts'] or result['pending']:
                        if not failed:
                            self.cache.record('sync.pending', conflicts=result['conflicts'], pending=result['pending'])
                        failed = True
                        continue
                    if failed:
                        self.cache.record('sync.resumed')
                    failed = False
                except Exception as error:
                    atomic_json(self.directory / 'status.json', dict(error=str(error), updated_at=time.time(), pending=True))
                    if not failed:
                        self.cache.record('sync.error', error=str(error))
                    failed = True
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        process = None
        previous = {}
        try:
            process = subprocess.Popen(command, env=environment)
            if on_started is not None:
                on_started()
            for sig in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
                previous[sig] = signal.getsignal(sig)
                def forward(received, frame):
                    # Interactive interrupts already reach the child in the
                    # foreground process group. Explicit TERM/HUP must forward.
                    if (received in (signal.SIGTERM, signal.SIGHUP) or not sys.stdin.isatty()) and process.poll() is None:
                        process.send_signal(received)
                signal.signal(sig, forward)
            code = process.wait()
            if code < 0:
                code = 128 - code
        finally:
            stop.set()
            thread.join()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        try:
            print('needy: Flushing remote Claude state to this machine', file=sys.stderr, flush=True)
            self.prepare()
        except Exception as error:
            print('needy: ' + str(error) + '; remote state retained for the next sync', file=sys.stderr, flush=True)
            return code if code else 75
        finally:
            self.agent.close()
        return code if code >= 0 else 128 - code


def load(config, runtime):
    path = Path(config) / 'state-cache.json'
    settings = json.loads(path.read_text()) if path.exists() else {}
    mode = os.environ.get('NEEDY_REMOTE_CLAUDE_STATE_MODE', settings.get('mode', 'off'))
    if mode not in ('off', 'writeback'):
        raise ValueError('state-cache mode must be off or writeback')
    if mode == 'off':
        return None
    allowed = {'mode', 'local_directory', 'remote_directory', 'interval_seconds', 'remote_python', 'timeout_seconds', 'pass_through'}
    if set(settings) - allowed:
        raise ValueError('unknown state-cache settings: ' + ', '.join(sorted(set(settings)-allowed)))
    return Manager(config, runtime, settings)


def main():
    if len(sys.argv) in (3, 4) and sys.argv[1] == 'agent':
        serve(sys.argv[2], json.loads(sys.argv[3]) if len(sys.argv) == 4 else ())
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['sync', 'status'])
    parser.add_argument('--config-dir', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--runtime-dir', type=Path, default=Path.home() / '.local/share/needy-remote-claude/runtime')
    args = parser.parse_args()
    manager = load(args.config_dir, args.runtime_dir)
    if manager is None:
        print(json.dumps(dict(mode='off')))
        return 0
    try:
        if args.action == 'sync':
            print(json.dumps(manager.prepare()))
        else:
            status = manager.directory / 'status.json'
            print(status.read_text() if status.exists() else json.dumps(dict(mode='writeback', initialized=False)))
    finally:
        manager.agent.close()
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as error:
        print('needy: state-cache: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
