#!/usr/bin/env python3
"""Connect to the remote needy daemon through an SSH TCP forward."""

import argparse
import json
import os
from pathlib import Path

import ssh_transport


def connect(config):
    command = [*ssh_transport.command(config), '-W', config['forward'], config['destination']]
    # Hand stdin/stdout directly to SSH without consuming or replaying requests.
    os.execvp(command[0], command)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path(__file__).with_name('transport.json'))
    parser.add_argument('action', nargs='?', choices=['connect'], default='connect')
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    connect(config)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit('needy: connection configuration failed: ' + str(error))
