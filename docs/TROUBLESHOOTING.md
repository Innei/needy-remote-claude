# 故障排查与配置取舍

## 连接与认证

| 现象 | 检查位置与处理 |
| --- | --- |
| SSH 超时或拒绝连接 | 检查 `transport.json` 中 SSH 主机和 `-p` 端口，以及远端网络和 sshd；连接不会自动切换线路 |
| SSH 认证失败 | 用同样的 SSH 参数测试 `true`；检查 SSH Key、主机密钥和账号，保留主机密钥校验 |
| `channel open failed` / 转发被拒 | 检查远端 daemon 是否监听 `forward` 指定的 loopback 端口，以及 sshd 是否允许 TCP 转发 |
| credential / identity 错误 | 用专用包装器执行 `config context check remote`，由远端重新签发邀请后再配对；不要提交或复用他人的 `config.yaml` |

排查命令：

```sh
"$HOME/.local/share/needy-remote-claude/needy" config context check remote
```

不要直接执行 `connect` 并向其输入普通文字来测试：stdout 是 needy 协议流，日志必须写到 stderr。

连接脚本通过 exec 执行 SSH `-W`，不读取或重放协议字节。修改 connector 命令后，新命令会建立独立的代理连接；已有连接不会自动迁移。

### 断连日志

安装后的专用客户端默认记录诊断，无需加 `--needy-verbose`。每次调用在 `~/.local/share/needy-remote-claude/diagnostics/connections/` 建立独立目录：

- `events.jsonl`：UTC 时间、客户端启动/退出、操作阶段、收到的终止信号，以及 Needy 的结构化基础设施错误（含 context、selection_source 和 transport）。记录的是客户端最终退出码；SSH 被客户端直接终止时，不虚构独立 SSH 退出状态。
- `ssh-PID-ID.log`：OpenSSH `-v` 的原始握手、认证、转发和关闭信息。SSH 仍直接执行，协议 stdin/stdout 不经过日志采集。详细 SSH 信息写文件；失败时把 SSH 原始错误和日志目录显示到 stderr。

Needy 可能复用较早客户端建立的 HTTP/2 代理和 SSH 连接。基础设施失败时，诊断目录还保存相同配置连接最近最多八份 SSH 日志末尾快照 `related-ssh-*.log`；events 中记录来源路径、采集时间和是否截断。它们是同一目标的候选连接证据，不将最近一次连接误认成唯一故障连接，也不会为了日志关闭连接复用。

遇到 `h2 protocol error`，保留终端给出的整个日志目录。用相同目录的客户端错误与 SSH 关闭信息判断是 SSH 链路先断，还是 SSH 仍连接而控制端先关闭协议流。日志只能反映本机实际观察到的事实，不能保证解释对端进程被强杀或宿主机瞬间失联的原因；整个本机客户端被 SIGKILL 时也可能只有开始记录。

错误和日志位置之后，最后一行始终附 `needy: reattach:` 恢复提示，即使关闭日志或日志目录不可写也会显示。原命令是 `proc attach` 时直接给出原进程的接入命令；Claude 的 `run exec --actor` 则先提示 `proc ls --run RUN_ID`，再用列表中的进程 ID 执行 `proc attach PROCESS_ID`。命令保留原 config/context 或地址和凭据文件引用。这里接入的是已有独立 Claude 进程；`run attach` 对应 VM 的驱动程序，在共享环境中是保活 sleep。不会自动重放原执行命令；如果远端进程已经结束，attach 不能恢复它。

目录权限为 0700、文件为 0600。不记录协议数据、程序 stdout、应用 stderr、完整 argv、环境值或 token；SSH 日志仍含主机地址、账号、密钥文件路径和公钥指纹，对外分享前脱敏。新调用时保留最近 100 份、7 天内的已结束日志；仍存活的客户端或 SSH 进程对应目录保留。

`NEEDY_CONNECTION_LOG_DIR=/path/to/logs` 可改变保存位置；`NEEDY_CONNECTION_LOG=0` 可关闭。日志目录不可写时直接正常连接，不因诊断失败阻止启动。只影响新启动的客户端，不重启远端 daemon，也不重试可能已经执行的命令。

## 工作目录和命令执行位置

启动脚本不执行 `cd`，会把调用时的 `$PWD` 同时用作工作区来源和 Actor 工作目录。不要先切换到配置目录，再期待会话自动打开其他项目。

`claude.yaml` 的兜底命令路由是本机 executor。`shell.yaml` 则使用 `unknown: actor`，方便检查远端 Linux 环境；`needy-remote-bash` 中直接运行工具的位置与 Claude profile 的兜底行为不同。

本机工具找不到时，检查 Actor PATH（影响 Claude 的 shell snapshot）和 adeck hook 环境中的本机 PATH。两者的目录顺序不同；不能简单把 Linux PATH 原样用于本机 hook。

## 配置、会话和插件路径

`CLAUDE_CONFIG_DIR` 始终指向本机绝对路径的独立 `claude/`，`claude_canonical` 挂载使 Actor 也看到这个路径。额外的 `~/.claude` 挂载兼容 Claude Feature 及默认目录引用。

这份主状态采用可写 mount，变更即时回到本机。`claude_cache`、`claude_cli_cache`、`claude_config`、`claude_state` 四组 `host:` sync 则来自远端 daemon 的专用目录；二者用途和来源不同，避免把 sync 误认为主会话的实时持久化机制。

插件路径异常时依次检查 `settings.json`、`installed_plugins.json`、`known_marketplaces.json`。同一插件从旧 HOME 迁移到新目录后，安装登记仍可能包含旧绝对路径；按当前 `CLAUDE_CONFIG_DIR` 重装插件比只修改某一个报错路径更完整。

## adeck / Ryugi hook

模板针对 `run-hook.cmd` 设置了两类匹配：含 `CLAUDE_PLUGIN_ROOT` 的调用，以及 `ryugi-dev/adeck` 缓存路径。命中的 hook 会在本机运行，恢复本机 HOME / USER / LOGNAME / PATH，并传递会话上下文。

Claude 会将 Monitor 和 Bash 命令包在 shell snapshot 中。`glob-match` 的 `**` 必须独立成路径段，`**CLAUDE_PLUGIN_ROOT**` 仍不能跨过 snapshot 路径中的 `/`。模板采用 `**/*CLAUDE_PLUGIN_ROOT*/hooks/run-hook.cmd**`，其他插件路径采用 `**/*CLAUDE_PLUGIN_ROOT*/**`。缺少 `CLAUDE_CODE_SESSION_ID` 时，adeck 评论监听会直接退出且返回 0；排查时应验证变量确实到达本机，而不能只看退出码。修改规则后需要新建 run，已有 run 保留原规则。

这些规则不是所有插件的通用适配。插件换了调用形式或 marketplace 名称时，先检查真实命令是否匹配，再更新模板。模板中的主机绝对路径应由安装过程替换。

## Dashboard 启动时报 JSON Parse error

`claude-dashboard` mod 在启动时用 `CLAUDE_DASHBOARD_MOD_SETTINGS=1` 请求 renderer 输出 JSON。needy 可以把这条 Node 命令转发到本机，但普通路由只默认传递终端和语言变量；丢失 Dashboard 模式变量后，renderer 输出的是带颜色的状态栏文本，mod 再把它当作 JSON 解析就会报错。

Claude 和 shell profile 为插件缓存内的 `claude-dashboard/*/dist/index.js` 设置专用规则，传递 settings、pane、view、band 的模式变量，并恢复本机 HOME、PATH 和独立的 `CLAUDE_CONFIG_DIR`。同一插件的 `ensure-statusline.mjs` 启动 hook 也需要传递 `CLAUDE_PLUGIN_ROOT` 和 `CLAUDE_PLUGIN_DATA`，否则 shell 会把脚本路径展开成 `/hooks/ensure-statusline.mjs`，报 `MODULE_NOT_FOUND`。修改配置后，新建 run 才会加载新规则，已有 run 不会自动更新。

## 临时文件、socket 和 Bash 输出

- `TMPDIR=/tmp` 配合 `host_fs.tmp: hybrid`，让 Unix socket 等需要留在 Actor 的对象使用该视图。
- `CLAUDE_CODE_TMPDIR` 放到本机专用目录，给任务输出和 cwd 回传提供两端可见路径。
- 升级 needy 后仍需保留这两个目录的用途差异；不要仅为统一路径把它们都改到主机映射目录。

## 为什么两条命令显式留在 Actor

`claude **`：Claude 的内置子功能可能通过 `argv[0]` 选择入口，转发到 executor 会丢失这个语义。

`cp -p /home/agent/.claude/.claude.json /home/agent/.claude.json`：官方 Claude Feature 启动钩子需要在 Actor 内复制文件；若走默认路由，会误在本机执行。

这两条是针对当前行为的兼容规则。升级 Feature 或 needy 后先复查真实调用，再决定是否移除，避免把远端内部生命周期操作混入本机开发命令。

## 版本控制

仓库根目录也是运行目录，因此 `.gitignore` 默认排除根目录所有内容，只允许脚本、模板、文档和指定测试文件。更新可分享配置时编辑 `examples/`；本机实际配置继续保持私有。

提交前检查 `git diff --cached --name-only`，确认没有 `.env`、真实 `config.yaml` / `transport.json`、`claude/`、`backups/` 或 `.artideck/`。不要为提交运行数据使用 `git add -f`。
