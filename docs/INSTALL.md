# 安装过程

这份流程面向：本机 macOS，远端为可 SSH 登录的 Apple Silicon Mac；远端运行 needy daemon 和 Linux VM Actor，本机通过 `runner: {client: true}` 提供 native executor，不需要单独 enroll 一个常驻 runner。

配置基线为 needy **0.0.37**。先保持两端版本一致；升级后重新执行 profile 检查。上游的[安装说明](https://github.com/needy-dev/needy/blob/main/docs/guides/installation.md)和 [v0.0.37 release](https://github.com/needy-dev/needy/releases/tag/v0.0.37)提供安装器及发布信息。

## 1. 准备远端 Mac

在远端 Mac 的终端运行：

```sh
brew install vfkit cloudflared
curl -fsSL https://raw.githubusercontent.com/needy-dev/needy/v0.0.37/install/install.sh \
  | NEEDY_VERSION=v0.0.37 NEEDY_NO_DAEMON=1 sh
export PATH="$HOME/.local/bin:$PATH"
needy --version
needy config set daemon.listen '[tcp://127.0.0.1:7400]'
needy daemon service install --now
needy daemon service status
```

远端需要正常的 macOS 用户会话供 launchd 启动服务；经 SSH 安装时若服务管理失败，可先在远端交互终端运行 `needy daemon serve`。已有 daemon 应检查其配置和活跃任务后再安排服务替换，不必重复安装。

daemon 只监听 loopback TCP。客户端通过 SSH 的 `-W 127.0.0.1:7400` 访问，不必向公网开放这个端口。发布包包含 VM 需要的 guest needy，`vfkit` 用来启动 `macos-vz`。

## 2. 准备本机

本机保留 Git、Node、pnpm、Xcode 等日常开发环境，确认 SSH Key 可以非交互登录远端。

```sh
brew install python cloudflared
curl -fsSL https://raw.githubusercontent.com/needy-dev/needy/v0.0.37/install/install.sh \
  | NEEDY_VERSION=v0.0.37 NEEDY_NO_DAEMON=1 sh
export PATH="$HOME/.local/bin:$PATH"
needy --version
ssh -o BatchMode=yes remote-user@remote.example.com true
```

根据实际情况修改 SSH 用户、地址和端口。先通过普通 SSH 核对主机密钥，保留系统主机密钥校验。安装器把客户端放到 `~/.local/bin/needy`，与本仓库包装器使用的路径一致。

## 3. 获取仓库并生成本机配置

全新安装：

```sh
git clone git@github.com:Innei/needy-remote-claude.git "$HOME/.config/needy-remote-claude"
cd "$HOME/.config/needy-remote-claude"
```

如果目标目录已有这套运行配置，保留原目录；本流程中的模板生成和配对步骤用于新安装，无需覆盖已有文件。

在仓库根目录执行以下命令。它会替换本机 HOME、用户名和 cloudflared 路径，且在发现任何目标配置已存在时停止：

```sh
python3 - <<'PY'
from pathlib import Path
import json
import shutil

root = Path.cwd()
home = Path.home()
cloudflared = shutil.which('cloudflared')
if not cloudflared:
    raise SystemExit('请先安装 cloudflared')
targets = {
    'config.yaml': 'config.yaml',
    'transport.json': 'transport.json',
    'claude.yaml': 'claude.yaml',
    'shell.yaml': 'shell.yaml',
    'claude-fallback.yaml': 'claude-fallback.yaml',
    'shell-fallback.yaml': 'shell-fallback.yaml',
    '.env.example': '.env',
}
existing = [name for name in targets.values() if (root / name).exists()]
if existing:
    raise SystemExit('保留已有文件，停止生成：' + ', '.join(existing))
replacements = {
    '__LOCAL_HOME__': str(home),
    '__LOCAL_USER__': home.name,
    '__CLOUDFLARED__': cloudflared,
}
for source, target in targets.items():
    content = (root / 'examples' / source).read_text()
    if target.endswith('.json'):
        # JSON 字符串按 JSON 规则转义路径。
        for key, value in replacements.items():
            content = content.replace(key, json.dumps(value)[1:-1])
    else:
        for key, value in replacements.items():
            content = content.replace(key, value)
    with (root / target).open('x') as output:
        output.write(content)
    (root / target).chmod(0o600)
for path in [
    root / 'claude',
    home / '.local/share/needy-remote-claude',
    home / '.local/share/needy-remote-claude/tmp',
]:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
print('已生成本机配置；下一步编辑 transport.json 和 .env。')
PY
```

编辑生成的 `transport.json`：

| 字段 | 填写内容 |
| --- | --- |
| `ssh` | SSH 命令和选项数组；`-p` 后填写真实 SSH 端口 |
| `destination` | `远端用户@远端地址`，也可使用已配置的 SSH alias |
| `probe_host` / `probe_port` | 能直接 TCP 连接的真实 SSH 主机和端口；不是 needy 端口，也不自动解析 SSH alias |
| `forward` | SSH 服务器视角的 daemon TCP 地址，按本流程为 `127.0.0.1:7400` |
| `cloudflared` | 本机 cloudflared 绝对路径，生成时已填写 |
| `hostname_file` | 本机备用域名缓存文件，生成时已填写 |
| `remote_log` | 远端 Quick Tunnel 日志绝对路径；使用第 7 步时填写 |

模板中 PATH 包含常见 Homebrew、Node 和 pnpm 目录，按自己的安装位置调整 `claude.yaml` / `shell.yaml` 中的两处 PATH。

## 4. 安装本机入口

在仓库根目录运行。全新安装使用以下路径；若同名入口已存在，先比较内容再安装：

```sh
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/needy-remote-claude"
install -m 0700 bin/needy-client "$HOME/.local/share/needy-remote-claude/needy"
install -m 0700 bin/needy-remote-claude "$HOME/.local/bin/needy-remote-claude"
install -m 0700 bin/needy-remote-bash "$HOME/.local/bin/needy-remote-bash"
install -m 0700 bin/needy-remote-update "$HOME/.local/bin/needy-remote-update"
export PATH="$HOME/.local/bin:$PATH"
```

将 `~/.local/bin` 加入日常 shell 的 PATH。包装器会指定独立 `config.yaml`，并把 `NEEDY_CACHE_DIR` 放到专用数据目录，不影响其他 needy 配置。

## 5. 配置 Claude 登录和持久化目录

在本机编辑仓库根目录的 `.env`，填写自己的有效 `CLAUDE_CODE_OAUTH_TOKEN`。使用 adeck / Ryugi 且需要 token 时，再填写 `RYUGI_TOKEN`。不要把实际值写进模板或 Git。

`claude/` 是本方案独立的配置和会话目录，不会自动复制原来的 `~/.claude`。可从空目录开始，在新环境安装所需插件；如需迁移原有设置、skills 或历史，先保留来源，只将需要的数据复制到这个目录。

迁移后特别检查：

- `settings.json` 中 hook、statusLine 等绝对路径是否仍指向旧目录。
- `plugins/installed_plugins.json` 中插件安装路径是否属于当前配置目录；必要时在新配置目录下重新安装插件。
- `plugins/known_marketplaces.json` 中本地 marketplace 路径是否有效。
- 指向 `~/.agents/skills` 等目录的 symlink，在 Actor 视角下是否仍可解析。

两个挂载入口分别覆盖本机绝对路径和 Actor 的 `~/.claude`；它们不能自动修复任意旧路径。已有个性化 `settings.json`、CLAUDE.md 和插件缓存不随此仓库发布。

共享 Claude 入口需要包含 `run exec --actor` 和 `config profile fingerprint` 的 Needy 构建；上面的 0.0.37 基线不包含这些能力。首次使用共享入口前，先按 README 的源码或 bundle 更新方式把本机和远端同步到兼容构建。

## 6. 配对本机和远端 daemon

在远端创建一次性邀请，默认只允许 run / process 使用：

```sh
needy client invite --name local-claude-client
```

回到本机，用专用包装器配对并按提示输入邀请 token：

```sh
client="$HOME/.local/share/needy-remote-claude/needy"
"$client" config context pair remote -- \
  /usr/bin/env python3 "$HOME/.config/needy-remote-claude/control-connection.py"
"$client" config use remote
"$client" config context check remote
```

配对会把本机专属 credential 写到忽略的 `config.yaml`，不要复制别人的 client identity。SSH 可用时不需要先配置 Cloudflare。

## 7. 可选：Cloudflare Quick Tunnel 备用入口

在远端保持以下进程运行：

```sh
mkdir -p "$HOME/.local/share/needy-remote-claude/tunnel"
cloudflared tunnel --no-autoupdate --protocol http2 \
  --url tcp://127.0.0.1:7400 \
  --logfile "$HOME/.local/share/needy-remote-claude/tunnel/quick-tunnel.log"
```

长期使用时把同一条命令交给远端服务管理器保持运行，并让 `transport.json.remote_log` 指向该日志。客户端和服务端均需能访问 Cloudflare。Quick Tunnel 不提供固定域名；这是备用方案，不代表固定域名的 Access 配置。

在本机直连正常时刷新缓存：

```sh
python3 "$HOME/.config/needy-remote-claude/control-connection.py" refresh
```

后续每次启动会自动尝试刷新。刷新只经 SSH 读取远端日志，不会在没有直连时发现新域名。备用连接仍使用原来的 needy credential 认证；域名不是凭据。

## 8. 检查安装

先做静态与认证检查，再在项目中创建会话：

```sh
cd "$HOME/.config/needy-remote-claude"
python3 -m unittest discover -s tests -v
client="$HOME/.local/share/needy-remote-claude/needy"
"$client" config profile check -f claude.yaml
"$client" config profile check -f shell.yaml
"$client" config profile check -f claude-fallback.yaml
"$client" config profile check -f shell-fallback.yaml
"$client" config context check remote
cd ~/projects/my-project
needy-remote-claude
```

首次启动需要拉取和构建 Actor 镜像。进入 Claude 后核对工作目录和本机工具，并重新启动一次检查设置、会话能否保留。备用线路应在独立的测试配置中验证，保留现有连接。

仓库整理时已检查：连接脚本行为测试、四份模板渲染后的 profile、入口参数和环境文件顺序，以及当前已配对连接。全新远端安装、模型请求和公网备用线路的真实端到端运行不作为本次仓库整理的已验证结论。
