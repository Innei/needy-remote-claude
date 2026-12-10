# needy-remote-claude

让 **Claude Code 在远端运行，项目和开发工具继续留在本机**。

这是一套基于 [needy](https://github.com/needy-dev/needy) 的个人配置，包含启动脚本、脱敏模板、安装过程和排障记录。当前配置面向本机 macOS + 远端 Apple Silicon Mac，整理时两端使用 **needy 0.0.37**。

## 解决了什么问题

直接 SSH 到远端运行 Claude，通常也需要把项目、依赖、SSH Key 和开发工具搬过去。这套配置把 Claude 主进程与开发环境分开：Claude 使用远端的运行环境和网络出口，文件读写及默认开发命令仍落到本机。

| 问题 | 这套配置的处理方式 |
| --- | --- |
| 希望 Claude 使用远端网络，同时保留本机开发环境 | 远端 Linux Actor 运行 Claude；`native` executor 在本机运行 Git、Node、包管理器、Xcode 等命令 |
| 两端目录不同，绝对路径、`cd` 或工具引用出错 | 工作区、cwd 和 host filesystem 使用 identity 映射，保留本机绝对路径 |
| 每次新建 Actor 都要重新设置，退出异常后丢失状态 | Claude 配置目录实时挂载到本机，保存设置、会话、信任记录和插件数据 |
| 插件登记路径指向 macOS，Actor 却使用 Linux HOME | 同一份 Claude 配置同时挂载到本机绝对路径和 Actor 的 `~/.claude`；旧插件登记路径仍需按安装文档检查 |
| adeck / Ryugi hook 缺少会话环境，或继承错误的 HOME/PATH | 匹配的 hook 路由到本机，只转发指定上下文变量，并设置本机 HOME/PATH |
| 临时 socket 与 Bash 任务输出对目录的需求不同 | `TMPDIR=/tmp` 配合 hybrid `/tmp`；`CLAUDE_CODE_TMPDIR` 使用两端可见的本机目录 |
| SSH 直连不通时无法启动 | 启动前探测 SSH TCP 端口，不通时使用缓存的 Cloudflare Quick Tunnel 地址 |
| Quick Tunnel 重启后域名变化 | 直连可用时，从远端日志刷新备用域名；刷新失败保留旧缓存 |
| 公网备用通道读取大量全局 skill 文件较慢 | fallback profile 额外挂载只读 skill 视图，使用 needy 默认元数据缓存；更新后新建会话刷新 |
| Claude 内置子命令或 Feature 启动复制被错误转发 | `claude **` 和已知 Feature 内部复制命令显式留在 Actor |

这里记录的是配置所针对的问题及其处理方式，当前仓库的验证范围见[安装检查](docs/INSTALL.md#8-检查安装)。

## 怎么工作

```mermaid
flowchart TB
    terminal[本机终端：任意项目目录] --> launcher[start.sh / start-zsh.sh]
    launcher --> probe{SSH TCP 端口可达？}
    probe -->|是| ssh[SSH 转发到远端 daemon]
    probe -->|否| tunnel[缓存域名 + Cloudflare TCP]
    ssh --> daemon[远端 needy daemon]
    tunnel --> daemon
    daemon --> actor[远端 Linux Actor：Claude Code]
    actor -->|模型请求| network[远端网络出口]
    actor -->|开发命令 / 指定插件 hook| executor[本机 native executor]
    actor <-->|实时挂载 / 相同绝对路径| files[本机项目 + 独立 Claude 状态目录]
    executor --> files
```

Claude profile 默认把捕获到的开发命令交给本机 executor。调试 shell profile 默认在 Actor 中执行命令，用来检查 Linux 环境；虽然历史文件名是 `start-zsh.sh`，它实际启动的是 **Bash**。

## 安装与使用

首次配置按[安装文档](docs/INSTALL.md)完成远端 daemon、客户端、模板生成和配对。遇到路径、认证或连接问题看[故障排查](docs/TROUBLESHOOTING.md)。

安装后，在项目目录运行：

```sh
cd ~/projects/my-project
needy-remote-claude
needy-remote-claude --continue
needy-remote-bash
```

Claude 参数会放到 needy 的 `--` 后透传。环境变量按“公共 `.env` → 当前项目 `.env`”合并，同名项由项目覆盖。`needy-remote-bash` 的额外参数属于 needy `run create`，可用 `--entry-command` 调整入口。

### 共享 Claude 运行环境

`needy-remote-claude` 按本机、远端连接、解析后的 profile、recipe 和镜像锁定复用常驻 VM。每次启动都创建独立 Claude 进程和终端，并单独传入项目目录、环境变量和参数。退出 Claude 不会停止 VM；多个 Claude 可以使用同一 guest 内的 Unix socket 或 loopback 服务。开发命令和插件 hook 继续按 profile 路由到本机，guest 与本机仍是不同的进程空间。

需要包含 `run exec --actor` 和 `config profile fingerprint` 的 needy 构建。本项目保留原始 `claude.yaml` 及其镜像 lock，不会为复用切换镜像来源。

```sh
python3 ~/.config/needy-remote-claude/runtime.py status
python3 ~/.config/needy-remote-claude/runtime.py stop
```

`stop` 会结束当前兼容环境及其中的会话；先退出其中的 Claude。配置或客户端构建改变后，新启动会选择新环境，已有环境不会被自动结束。

### 启动进度与 Needy 诊断日志

普通启动默认在 stderr 显示当前阶段：等待更新锁、读取配置和 profile、等待创建锁、查询或创建共享 VM、连接控制端、请求独立进程、等待远端启动确认及首段输出。某个阶段超过 5 秒会持续显示该阶段的等待耗时，收到进程输出后停止进度提示。

需要详细诊断时，使用 `needy-remote-claude --needy-verbose`；入口会把 Needy 的 `-vv` 用于各次查询和执行，并记录阶段耗时。`--needy-verbose` 由入口消费，其余参数继续透传。进度不输出 `.env` 的内容，状态命令的 JSON 和进程 stdout 保持原样。

### 同步更新本机与远端

安装 `bin/needy-remote-update` 到 `~/.local/bin`，参照 `examples/update.json` 创建私有的根目录 `update.json`。自定义 launchd wrapper 需填写 `remote_launcher`，与远端 plist 的入口一致。

```sh
needy-remote-update --version latest
needy-remote-update --version v0.0.44
needy-remote-update --source /path/to/needy
needy-remote-update --bundle /path/to/verified-build
```

`--source` 调用仓库的 `make release` 和 `make guest`，需要 Rust、Docker 和 Make。`--bundle` 目录包含 native `needy`、`needy-linux-aarch64` 和记录版本及两个 SHA256 的 `manifest.json`。release 模式使用已登录的 GitHub CLI 下载同一个版本，并校验发布包 checksum。缺少共享运行环境能力的旧构建会在安装前被拒绝，避免覆盖本机的复用功能。私有 `update.json` 可以设置 `source_dir`，使无参数命令重建该源码并同步安装；否则默认选择最新正式 release。

更新器先在两端验证完整构建，再通过单个目录指针激活 native 和 guest，保留旧文件；它在 SSH 目标服务上检查 run，并临时卸载该 launchd job 完成更新，然后重新启动并确认实际运行的 executable。活跃 run 默认阻止更新；确实需要结束它们时显式传 `--stop-runs`。两台机器不能原子提交；若某一端提交失败，命令报错并保留备份，不自动回滚覆盖文件。

## 仓库内容

| 路径 | 用途 |
| --- | --- |
| `start.sh` | 启动 Claude，刷新备用地址并选择直连 / fallback profile |
| `start-zsh.sh` | 启动远端 Bash 调试入口 |
| `control-connection.py` | 探测、刷新域名、建立协议字节流；不在连接失败后重放请求 |
| `examples/` | 不含凭据的配置模板；安装时生成根目录的本机配置 |
| `bin/` | 专用 needy 包装器和终端入口 |
| `tests/test_control_connection.py` | 直连、备用、字节保持和缓存更新的行为测试 |
| `docs/` | 安装过程、配置说明和故障排查 |

运行测试：

```sh
python3 -m unittest discover -s tests -v
```

## 适用范围与限制

- 本机仍需在线并运行启动它的客户端；这不是可以关掉电脑后继续操作本机项目的远端任务系统。
- 当前模板使用 `macos-vz`。Linux 远端需要另选 Actor driver 并补齐对应依赖，不能原样使用。
- 配置开启可写文件映射、广泛的本机根目录访问和 `--dangerously-skip-permissions`。本机 executor 使用当前用户权限；Actor 的隔离不覆盖路由到本机的命令。请在使用前检查模板中的 `host_fs`、`commands` 和 `actor.command`。
- SSH TCP 端口探测成功不代表 SSH 认证和转发一定成功。建流后不自动切换线路，以免重复提交创建 run 等请求。
- Quick Tunnel 是备用入口。域名变化而 SSH 又不可达时，无法自动发现新域名，需要手动更新缓存；优先考虑有稳定域名的长期方案。
- 只读 skill 视图用于减少备用线路上的元数据请求；本仓库没有给出公网延迟或性能提升的量化承诺。

真实 `config.yaml`、`.env`、`transport.json`、会话、缓存、备份和插件副本均不纳入版本控制。根目录采用默认忽略、显式允许源码的 `.gitignore`，避免误提交运行数据。

上游安装与平台说明：[Installation](https://github.com/needy-dev/needy/blob/main/docs/guides/installation.md)、[Multi-machine](https://github.com/needy-dev/needy/blob/main/docs/guides/multi-machine.md)。

## 可选的 Claude 状态缓存

频繁保存配置时，可以启用远端持久化目录和后台批量回写，减少每次加锁、同步和改名跨网访问本机的等待。新建 `state-cache.json` 并设置 `"mode": "writeback"` 即可使用；不配置时沿用原实时挂载。项目文件继续实时共享，默认也让插件和历史会话等大目录继续使用原挂载。

配置模板见 [examples/state-cache.json](examples/state-cache.json)，启停、同步状态、冲突处理和恢复说明见 [docs/STATE_CACHE.md](docs/STATE_CACHE.md)。
