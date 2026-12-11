# needy-remote-claude

让 **Claude Code 在远端运行，项目和开发命令继续使用本机**。

Claude 状态、plugins 和 skills 可以单独放在远端，减少启动时跨网读写本机状态文件；项目始终实时挂载，不导入远端。配置和 Linux 插件更新说明见 [远端状态](docs/REMOTE_STATE.md)。下文的原始模板保留本机 Claude 状态挂载，也可按该文档切换。

启动预热和短期只读命令缓存可独立配置，默认关闭，见 [启动缓存](docs/STARTUP_CACHE.md)。

这是一套基于 [needy](https://github.com/needy-dev/needy) 的个人配置，包含启动脚本、脱敏模板、安装过程和排障记录。当前配置面向本机 macOS + 远端 Apple Silicon Mac，整理时两端使用 **needy 0.0.37**。

## 解决了什么问题

直接 SSH 到远端运行 Claude，通常也需要把项目、依赖、SSH Key 和开发工具搬过去。这套配置把 Claude 主进程与开发环境分开：Claude 使用远端的运行环境和网络出口，文件读写及默认开发命令仍落到本机。

| 问题 | 这套配置的处理方式 |
| --- | --- |
| 希望 Claude 使用远端网络，同时保留本机开发环境 | 远端 Linux Actor 运行 Claude；`native` executor 在本机运行 Git、Node、包管理器、Xcode 等命令 |
| 两端目录不同，绝对路径、`cd` 或工具引用出错 | 工作区、cwd 和 host filesystem 使用 identity 映射，保留本机绝对路径 |
| 每次新建 Actor 都要重新设置，退出异常后丢失状态 | Claude 配置目录持久化；可使用原本机挂载，或切换到远端状态模式 |
| 插件登记路径指向 macOS，Actor 却使用 Linux HOME | 同一份 Claude 配置同时挂载到本机绝对路径和 Actor 的 `~/.claude`；旧插件登记路径仍需按安装文档检查 |
| adeck / Ryugi hook 缺少会话环境，或继承错误的 HOME/PATH | 匹配的 hook 路由到本机，只转发指定上下文变量，并设置本机 HOME/PATH |
| 临时 socket 与 Bash 任务输出对目录的需求不同 | `TMPDIR=/tmp` 配合 hybrid `/tmp`；`CLAUDE_CODE_TMPDIR` 使用两端可见的本机目录 |
| daemon 只监听远端 loopback TCP | 统一通过 SSH `-W` 转发，使用现有 SSH Key 和 needy credential 认证 |
| Claude 内置子命令或 Feature 启动复制被错误转发 | `claude **` 和已知 Feature 内部复制命令显式留在 Actor |

这里记录的是配置所针对的问题及其处理方式，当前仓库的验证范围见[安装检查](docs/INSTALL.md#7-检查安装)。

## 怎么工作

```mermaid
flowchart TB
    terminal[本机终端：任意项目目录] --> launcher[start.sh / start-zsh.sh]
    launcher --> ssh[SSH -W 转发到远端 loopback TCP]
    ssh --> daemon[远端 needy daemon]
    daemon --> actor[远端 Linux Actor：Claude Code]
    actor -->|模型请求| network[远端网络出口]
    actor -->|开发命令 / 指定插件 hook| executor[本机 native executor]
    actor <-->|实时挂载 / 相同绝对路径| files[本机项目]
    actor <-->|按配置选择存储位置| state[持久化 Claude 状态、plugins、skills]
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

`needy-remote-claude` 按本机、远端连接、解析后的 profile、recipe 和镜像锁定复用常驻 VM。每次启动都创建独立 Claude 进程和终端，并单独传入本机项目目录、环境变量和参数。退出 Claude 不会停止 VM；多个 Claude 可以使用同一 guest 内的 Unix socket 或 loopback 服务。开发命令继续按 profile 路由到本机；远端状态模式的插件 hook 留在 Linux Actor。guest 与本机仍是不同的进程空间。

需要包含 `run exec --actor`、`config profile fingerprint` 和 `run get --live-only --missing-ok` 的 needy 构建。启动器按共享环境名称直接查询；独立进程收到完整 ID 后也直接查询该实例，复用路径不再两次拉取历史列表。本项目保留原始 `claude.yaml` 及其镜像 lock，不会为复用切换镜像来源。

```sh
python3 ~/.config/needy-remote-claude/runtime.py status
python3 ~/.config/needy-remote-claude/runtime.py stop
```

`stop` 会结束当前兼容环境及其中的会话；先退出其中的 Claude。配置或客户端构建改变后，新启动会选择新环境，已有环境不会被自动结束。

### 启动进度与 Needy 诊断日志

普通启动默认在 stderr 显示当前阶段：等待更新锁、读取配置和 profile、等待创建锁、查询或创建共享 VM、连接控制端、请求独立进程、等待远端启动确认及首段输出。某个阶段超过 5 秒会持续显示该阶段的等待耗时，收到进程输出后停止进度提示。

需要详细诊断时，使用 `needy-remote-claude --needy-verbose`；入口会把 Needy 的 `-vv` 用于各次查询和执行，并记录阶段耗时。`--needy-verbose` 由入口消费，其余参数继续透传。进度不输出 `.env` 的内容，状态命令的 JSON 和进程 stdout 保持原样。

连接诊断默认保存到 `~/.local/share/needy-remote-claude/diagnostics/connections/`。每次客户端调用单独记录 UTC 时间、连接调用阶段、Needy 基础设施错误及客户端退出码；同目录的 `ssh-*.log` 保留 OpenSSH 握手、转发和断开细节。失败时会显示日志目录。不会记录协议流、stdout、应用 stderr 或完整命令参数；详情见[连接日志](docs/TROUBLESHOOTING.md#断连日志)。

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

所有连接统一使用 `transport.json` 中的 SSH 命令、目标和转发地址。SSH 连接失败时直接返回错误；不切换线路或重放协议请求。

## 仓库内容

| 路径 | 用途 |
| --- | --- |
| `start.sh` | 使用主 profile 启动 Claude |
| `start-zsh.sh` | 启动远端 Bash 调试入口 |
| `control-connection.py` | 通过 SSH `-W` 建立协议字节流，保留 SSH 的错误与退出码 |
| `connection_diagnostics.py` | 关联客户端错误、退出状态与 SSH 连接日志 |
| `examples/` | 不含凭据的配置模板；安装时生成根目录的本机配置 |
| `bin/` | 专用 needy 包装器和终端入口 |
| `tests/test_control_connection.py` | SSH 字节保持、参数传递和连接失败的行为测试 |
| `docs/` | 安装过程、配置说明和故障排查 |

运行测试：

```sh
python3 -m unittest discover -s tests -v
```

## 适用范围与限制

- 本机仍需在线并运行启动它的客户端；这不是可以关掉电脑后继续操作本机项目的远端任务系统。
- 当前模板使用 `macos-vz`。Linux 远端需要另选 Actor driver 并补齐对应依赖，不能原样使用。
- 配置开启可写文件映射、广泛的本机根目录访问和 `--dangerously-skip-permissions`。本机 executor 使用当前用户权限；Actor 的隔离不覆盖路由到本机的命令。请在使用前检查模板中的 `host_fs`、`commands` 和 `actor.command`。
- SSH 需要非交互认证和 TCP 转发权限。SSH 不可达或认证失败时，连接直接失败，不自动重放请求。

真实 `config.yaml`、`.env`、`transport.json`、会话、缓存、备份和插件副本均不纳入版本控制。根目录采用默认忽略、显式允许源码的 `.gitignore`，避免误提交运行数据。

上游安装与平台说明：[Installation](https://github.com/needy-dev/needy/blob/main/docs/guides/installation.md)、[Multi-machine](https://github.com/needy-dev/needy/blob/main/docs/guides/multi-machine.md)。

## 可选的 Claude 状态缓存

频繁保存配置时，可以启用远端持久化目录和后台批量回写，减少每次加锁、同步和改名跨网访问本机的等待。新建 `state-cache.json` 并设置 `"mode": "writeback"` 即可使用；不配置时沿用原实时挂载。项目文件继续实时共享，默认也让插件和历史会话等大目录继续使用原挂载。

配置模板见 [examples/state-cache.json](examples/state-cache.json)，启停、同步状态、冲突处理和恢复说明见 [docs/STATE_CACHE.md](docs/STATE_CACHE.md)。
