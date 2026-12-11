# 远端工作区

`remote-workspace.json` 的 `mode: remote` 让 `runtime.py` 和 Bash 入口把本机 cwd 转成持久化的远端项目路径。没有这个文件或设置 `mode: off` 时沿用原有模式。启用前必须同时配置匹配的 Claude / shell profile；单独打开开关不会自动迁移插件、安装 Linux 工具或重写 profile。

```mermaid
flowchart TB
    terminal[本机终端] --> launcher[项目定位与首次导入]
    launcher --> actor[Linux Actor：Claude、Bash、开发命令]
    actor <-->|同一远端主机上的文件服务| storage[远端持久目录：项目、Claude 状态、插件、skills、Linux 工具]
```

## 项目首次导入

入口定位 Git 根目录，把 cwd 的子目录关系保留在 `/workspace/<project-key>/` 下。非 Git 目录作为独立项目。直接从 HOME 或 `/` 启动只进入 `/workspace`，避免递归复制整个用户目录或磁盘。

首次导入保留普通文件、符号链接、Git 分支和历史，包括未提交、未跟踪和被 Git 忽略的用户文件。每个文件校验 SHA256，传输期间本机文件有变化则报错并放弃激活。依赖和构建目录 `.git`、`node_modules`、`target`、`.venv`、`venv`、`__pycache__` 与 `.DS_Store` 不传输；Git 历史单独用 bundle 导入。`.artideck/.state` 属于本机服务状态，不复制。本配置仓库额外排除托管状态目录 `claude`、`backups`、`cache`、`config`、`profiles`、`state` 与生成的配置缓存；Claude 状态通过专门的迁移处理。

远端导入成功后，本机和远端各自的修改保留，后续启动不再把本机文件覆盖到远端。即使本机导入记录丢失，也会检查远端记录。远端目标已存在却没有导入记录时直接报错，保留现有内容。暂存和未暂存的区别不迁移，工作区内容保留；依赖需要在 Linux 环境重新安装。

本机 `.env` 仍按公共配置、项目配置的顺序传入新进程。远端副本中的 `.env` 也会保留，但之后修改远端文件不会自动改变入口传入的本机环境变量。项目路径改为 `/workspace/<project-key>`，Claude 按路径关联的会话记录可能需要显式恢复。

## Profile 配置

复制现有 profile，保留 image 的内联锁定，再调整以下边界：

- `host_fs: false`；删除 client runner 和本机目录映射。
- `executors.remote_state.driver: native`，不设置 `runner.client`。它使用 daemon 所在远端 Mac 的文件服务。
- Actor workspace `/workspace` 来自 `executor:remote_state:~/.local/share/needy-remote-claude/remote-linux/projects/`，可写。
- 设置 `commands: []`、`unknown: actor`，删除 `default_executor`。所有命令自然留在 Linux Actor，无需拦截并往返控制端。`match: '**', to: actor` 仍会捕获每次 exec，旧 guest 的 proxy 会破坏无 shebang 脚本的 shell fallback，导致 adeck 的跨平台 `run-hook.cmd` 报 `Exec format error`；没有本机命令路由时不应开启这种通配捕获。
- 将远端 `claude/` 同时映射到 Actor 的 `~/.claude/` 和原 `CLAUDE_CONFIG_DIR` 绝对路径，保留插件登记路径；移除原本机 plugins、skills 子挂载。
- `runtime/` 映射到 `/opt/needy-runtime/`，`cache/` 映射到 `~/.cache/`，`artideck/` 映射到 `~/.artideck/`。以上源目录全部位于远端 `remote-linux/`。
- `TMPDIR=/tmp`、`CLAUDE_CODE_TMPDIR=/tmp/claude`；不再经本机共享任务输出。独立 Claude 进程使用自己的默认 messaging socket。

shell profile 使用 `[/bin/bash, --rcfile, /opt/needy-runtime/shell-init.bash, -i]`。先把仓库的 `bin/remote-shell-init.bash` 上传为远端 `runtime/shell-init.bash`；入口通过 `NEEDY_PROJECT_CWD` 切换到相同项目。

共享 Claude 入口需要支持 `run get --live-only --missing-ok` 的客户端。它按配置指纹对应的名称直接查找实例；执行端拿到完整 ID 后使用 GetRun，正常复用不读取全部历史。仅在同名历史导致 GetRun 返回名称歧义时，客户端会读取历史列表以区分“都已结束”和“有多个活跃实例”；查询失败不会被当成不存在来创建重复 VM。更新器会拒绝缺少这些能力的构建。

检查两个 profile 后，最后才从 `examples/remote-workspace.json` 创建开关文件。现有 VM 不会被自动停止；新的配置指纹会选择新的共享环境。`runtime.py stop` 会结束当前匹配环境，须先退出其中的会话。

## Linux 工具与 adeck 更新

Actor 的操作系统与存储目录所在 Mac 不同。Node、Python 和插件原生二进制必须使用 Linux 架构。Apple Silicon 上的 Actor 是 Linux arm64，可把官方 `node-<version>-linux-arm64` 放到远端 `runtime/` 并加入 PATH。不要复制本机 `node_modules`、`~/.cache/ryugi`、`~/.artideck/hook` 或 `~/.artideck/dev.json`。

Node 24 支持 `NODE_USE_ENV_PROXY=1`。Actor 的网络通过 HTTP 代理转发，给 Node 设置此变量后，内置 fetch 才会使用代理；否则 npm / GitHub 更新请求可能报 `getaddrinfo EAI_AGAIN`。PATH 应包含 `/opt/needy-runtime/bin`、Linux Node 的 `bin` 以及镜像原有工具路径。

在 Actor 内通过插件 JS launcher 执行安装，把 CLI 与安装记录放入持久化目录：

```sh
node /path/to/plugin/skills/artifacts/app/ryugi.cjs install \
  --mode full --harness claude-code --yes \
  --install-dir /opt/needy-runtime/artideck-install \
  --bin-dir /opt/needy-runtime/bin
adeck update --install-dir /opt/needy-runtime/artideck-install
adeck update --check
file "$HOME/.artideck/hook/"*/adeck-hook
```

Linux hook 应显示 ELF aarch64，而不是 Mach-O。缓存和安装目录在远端持久化，VM 重建后可以继续使用；新版本通过正常安装器刷新插件并选择对应平台的 hook。主机 Mac 只存储这些 Linux 文件，不执行它们。

## 验证

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile runtime.py remote_workspace.py
sh -n start-zsh.sh
```

导入测试使用真实 rsync、Git 和远端 Python 脚本，仅替换 SSH 字节传输，覆盖脏工作区、忽略文件、首次建仓、目录带空格、子目录以及远端修改不被后续导入覆盖。
