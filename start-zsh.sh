#!/bin/sh
set -eu

# 不切换项目目录：当前目录就是本机工作区。
config_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
client="$HOME/.local/share/needy-remote-claude/needy"

profile="$config_dir/shell.yaml"

# 公共配置先读，项目 .env 覆盖公共配置，用户额外参数最后应用。
if [ "$PWD" != "$config_dir" ] && [ -e "$PWD/.env" ]; then
  set -- --env-file "$PWD/.env" "$@"
fi

exec "$client" run create -it \
  -f "$profile" \
  --workspace "$PWD" \
  --workspace-from "executor:local:$PWD" \
  --workspace-writable \
  --env-file "$config_dir/.env" \
  "$@"
