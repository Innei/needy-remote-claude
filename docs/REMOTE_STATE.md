# 项目在本机，Claude 状态在远端

项目始终使用本机当前目录和实时文件挂载，不打包、不上传、不生成远端项目副本。`remote-state.json` 的 `mode: remote` 只选择远端 Claude 状态模式；必须先配置相应 profile 和远端 Linux 工具，再打开开关。旧的 `remote-workspace.json` 不再读取。

```mermaid
flowchart TB
    terminal[本机项目目录] --> launcher[启动器：直接查询共享 VM]
    launcher --> actor[远端 Linux Actor：Claude]
    actor <-->|相同绝对路径，实时读写| project[本机项目文件]
    actor -->|开发命令| local[本机 native executor]
    local --> project
    actor <-->|远端文件服务| state[远端 Claude 状态、plugins、skills、Linux 工具]
```

## 配置边界

脱敏模板为 [claude-remote-state.json](../examples/claude-remote-state.json)。替换 `__LOCAL_HOME__` 和 `__LOCAL_USER__`，用它生成私有的 `claude.yaml`；保留当前镜像的内联锁定文件。调试 shell 可使用同一模板，改 `actor.command` 为 `[/bin/bash]` 并保存为 `shell.yaml`。入口仍会传入当前本机项目目录。

- 本机 `local` executor 使用 `runner: {client: true}`；`remote_state` 是 daemon 所在远端 Mac 的 native executor。
- 工作区将本机 HOME 可写挂载到 Actor 的相同绝对路径；`/Volumes` 单独实时挂载。共享 VM 中的 Claude 进程直接使用启动时的本机 cwd。
- `host_fs: false` 关闭广泛的根目录映射。本机 HOME 和 `/Volumes` 之外的项目，需要显式增加对应 identity 挂载。
- Claude 状态目录挂载到 `/home/agent/.claude`，设置相同的 `CLAUDE_CONFIG_DIR`；移除本机 Claude、plugins 和 skills 的子挂载。不要在本机 HOME 挂载下叠加远端状态挂载。
- 远端 `runtime/` 映射到 `/opt/needy-runtime`，`cache/` 映射到 Actor `~/.cache`，`artideck/` 映射到 Actor `~/.artideck`。来源均为远端 `~/.local/share/needy-remote-claude/remote-linux/`。
- `TMPDIR=/tmp` 保留 Actor 原生临时目录；`CLAUDE_CODE_TMPDIR` 指向本机 HOME 挂载中的共享目录，供路由到本机的 Bash 返回任务输出和 cwd。
- 开发命令按模板中的命令名路由到本机，并设置本机 HOME、USER 和 PATH。插件路径、插件 shell 命令、运行时路径中的命令留在 Linux Actor。新增开发工具时检查并扩展匹配规则。
- 插件 shell 规则同时覆盖 `sh -c 'script args'` 和 `sh script args`。后者是无 shebang 的 `run-hook.cmd` 触发 shell fallback 后的形式；只匹配最后一个参数会误把它交给本机，报脚本不存在。
- 不设置 `default_executor` 或 `match: '**'`。捕获所有 exec 会在旧 guest 中破坏无 shebang 的 `run-hook.cmd` 所需的 shell fallback。未匹配命令默认留在 Actor。

迁移现有状态时，保留原状态目录备份，再修正插件注册 JSON 中的绝对安装路径。Linux 插件目录不能继续登记本机的 macOS 路径。不要复制本机原生 hook 或本机 `node_modules` 到 Actor。开关不会自动搬迁状态、安装工具或重写配置。

检查两个 profile 后，从 [remote-state.json](../examples/remote-state.json) 创建根目录开关。此模式不启用旧 `state-cache.json` 的同步或回写；启动器仍为每个 Claude 进程注入 Actor 本地的 `/tmp/cc-socks/needy-<随机标识>.sock`。不注入时 Claude 会把 socket 建在挂载自本机的 `CLAUDE_CODE_TMPDIR` 中，跨会话 `SendMessage` 因此找不到任何会话。没有开关或设置 `mode: off` 时保留原状态缓存行为；项目仍在本机。

配置指纹变化会选择新的共享 VM，已有 VM 不会自动停止。已有远端项目副本也不会被删除或用作当前项目。

## Linux 工具与 adeck 更新

存储主机是 macOS，执行插件的 Actor 是 Linux；二进制按 Actor 平台安装。Apple Silicon 对应 Linux arm64。把 Linux Node 安装到远端 `runtime/` 并加入 Actor PATH，设置 `NODE_USE_ENV_PROXY=1`，使 Node 内置 fetch 使用 Actor 的 HTTP 代理。

在 Actor 中通过插件的 JS launcher 安装 CLI。以下路径中的版本号按实际插件目录替换：

```sh
node /home/agent/.claude/plugins/cache/ryugi-dev/adeck/VERSION/skills/artifacts/app/ryugi.cjs install \
  --mode full --harness claude-code --yes \
  --install-dir /opt/needy-runtime/artideck-install \
  --bin-dir /opt/needy-runtime/bin
adeck update --install-dir /opt/needy-runtime/artideck-install
adeck update --check
file "$HOME/.artideck/hook/"*/adeck-hook
```

Linux hook 应为 ELF aarch64。状态、安装记录和缓存保存在远端，后续使用正常更新器选择对应 Linux 平台的 hook。远端 Mac 只存储这些 Linux 文件。

## 共享环境查询与检查

客户端需要 `run get --live-only --missing-ok` 和 `run exec --actor`。启动器按共享名称直接查询，随后按完整 ID 打开独立进程，正常复用不读取历史列表。同名历史导致 GetRun 名称歧义时，客户端才读取列表区分活跃实例；其他查询错误直接返回。更新器会在安装前拒绝缺少这些能力的构建。

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile runtime.py update.py
sh -n start.sh start-zsh.sh
python3 runtime.py start -- --version
```

运行时还需验证：在本机修改测试文件，Actor 立即读到变化；从项目 cwd 执行 Git 和 Node 确实回到本机；插件 hook 和更新使用 Linux 二进制。Claude 登录和模型请求需要单独验证，显示界面或版本号并不能证明认证可用。

## 共享 VM 的身份

共享环境由镜像与挂载配置、连接配置、Native/Guest 构建和实际创建参数决定。启动器文案或进度日志变动不再使环境失效；项目 cwd、会话参数和 `startup-cache.json` 都属于独立进程。

原先把 `runtime.py` 整个文件计入指纹，修改启动器就会生成新 VM 名称，旧 VM 继续保活。本次迁移登记了与当前创建配置一致的已有环境，继续复用它。运行时目录内的 `.alias` 是经过核对的环境名称映射，不应手动指向不同配置的环境。

遇到 `h2 protocol error: error reading a body from connection`，表示 Needy 的控制连接读流中断。先检查选定的上下文：`needy config context check`。健康检查恢复不等于已有交互流能自动恢复，也不能只凭该错误判断 Claude 登录或 VM 是否退出。保持原目标，核对控制进程存活时间、SSH 与 VM 状态后再处理；不要自动重放可能已执行的命令。
