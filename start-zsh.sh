#!/bin/sh
set -eu

# 本机模式保留 cwd；远端模式使用同一项目的持久化副本。
config_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
client="$HOME/.local/share/needy-remote-claude/needy"

profile="$config_dir/shell.yaml"

remote_cwd=$(python3 "$config_dir/remote_workspace.py")
if [ -n "$remote_cwd" ]; then
  set -- --env "NEEDY_PROJECT_CWD=$remote_cwd" "$@"
else
  set -- --workspace "$PWD" \
    --workspace-from "executor:local:$PWD" \
    --workspace-writable "$@"
fi

# 公共配置先读，项目 .env 覆盖公共配置，用户额外参数最后应用。
if [ "$PWD" != "$config_dir" ] && [ -e "$PWD/.env" ]; then
  set -- --env-file "$PWD/.env" "$@"
fi

exec "$client" run create -it \
  -f "$profile" \
  --env-file "$config_dir/.env" \
  "$@"
