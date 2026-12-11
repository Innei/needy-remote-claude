"""One SSH transport shared by control streams and remote helper commands."""

import hashlib
import json
import os
from pathlib import Path
import stat


def command(config):
    argv = list(config['ssh'])
    enabled = config.get('ssh_multiplex', True)
    if not isinstance(enabled, bool):
        raise ValueError('ssh_multiplex must be true or false')
    if not enabled:
        return argv

    # Authentication and route options belong to the pool identity. The
    # forwarded TCP port does not: helpers and -W channels share this SSH host.
    identity = json.dumps([argv, config['destination']], separators=(',', ':'))
    key = hashlib.sha256(identity.encode()).hexdigest()[:24]
    directory = Path.home() / '.ssh' / 'needy'
    socket = directory / ('ctl-' + key)
    # macOS sockaddr_un has 104 bytes including NUL. Long HOME paths must not
    # silently disable reuse; use a private, ownership-checked short directory.
    if len(os.fsencode(socket)) > 96:
        directory = Path('/tmp') / ('needy-ssh-' + str(os.getuid()))
        socket = directory / ('ctl-' + key)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('SSH control directory must be a private directory owned by the current user')
    return [*argv, '-o', 'ControlMaster=auto', '-o', 'ControlPersist=600', '-S', str(socket)]
