#!/usr/bin/env python3
"""Connect over SSH or Cloudflare TCP, selecting before protocol bytes are read."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile


HOSTNAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com')


def direct_available(config):
    try:
        with socket.create_connection((config['probe_host'], config['probe_port']), timeout=3):
            return True
    except OSError:
        return False


def save_hostname(path, hostname):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(hostname + '\n')
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def refresh(config):
    # Quick Tunnel names change on restart. Keep the last known address when
    # direct SSH is down: discovering the new one also needs that direct route.
    if not direct_available(config):
        return
    command = [*config['ssh'], config['destination'], shlex.join([
        '/usr/bin/tail', '-c', '65536', config['remote_log'],
    ])]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=12)
    except (OSError, subprocess.TimeoutExpired):
        print('needy: could not refresh the Quick Tunnel address; keeping cached address', file=sys.stderr)
        return
    names = re.findall(r'https://(' + HOSTNAME.pattern + r')', result.stdout)
    if result.returncode != 0 or not names:
        print('needy: no updated Quick Tunnel address; keeping cached address', file=sys.stderr)
        return
    path = Path(config['hostname_file'])
    hostname = names[-1]
    if not path.exists() or path.read_text().strip() != hostname:
        save_hostname(path, hostname)


def connect(config):
    command = list(config['ssh'])
    if not direct_available(config):
        try:
            hostname = Path(config['hostname_file']).read_text().strip()
        except FileNotFoundError:
            raise SystemExit('needy: direct SSH is unavailable and there is no cached Cloudflare endpoint')
        if not HOSTNAME.fullmatch(hostname):
            raise SystemExit('needy: invalid Cloudflare hostname in the fallback cache')
        print('needy: direct SSH unavailable; using Cloudflare Quick Tunnel', file=sys.stderr)
        # Cloudflare forwards the daemon's TCP port; needy still authenticates
        # with the existing context credential over this byte stream.
        command = [config['cloudflared'], 'access', 'tcp', '--hostname', hostname]
    else:
        command.extend(['-W', config['forward'], config['destination']])
    # Select the route before handing over stdin. Retrying a failed stream could
    # consume or replay needy requests, including a run creation.
    os.execvp(command[0], command)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path(__file__).with_name('transport.json'))
    parser.add_argument('action', nargs='?', choices=['connect', 'refresh', 'route'], default='connect')
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    if args.action == 'refresh':
        refresh(config)
    elif args.action == 'route':
        print('direct' if direct_available(config) else 'fallback')
    else:
        connect(config)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit('needy: connection configuration failed: ' + str(error))
