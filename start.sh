#!/bin/sh
set -eu

# 不切换项目目录：当前目录就是本机工作区。
config_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$config_dir/runtime.py" start -- "$@"
