#!/bin/sh
set -eu

# 不切换项目目录：当前目录就是本机工作区。
config_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
client="$HOME/.local/share/needy-remote-claude/needy"

# 直连可用时刷新 Quick Tunnel 地址，断网时保留缓存作为备用入口。
python3 "$config_dir/control-connection.py" refresh
transport_route=$(python3 "$config_dir/control-connection.py" route)
profile="$config_dir/claude.yaml"
if [ "$transport_route" = fallback ]; then
  profile="$config_dir/claude-fallback.yaml"
fi

# Claude 参数放在 -- 后原样透传，避免被 needy 解析。
set -- -- "$@"

# 公共配置先读，项目 .env 覆盖公共配置。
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
