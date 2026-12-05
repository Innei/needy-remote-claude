# 故障排查与配置取舍

## 连接与认证

| 现象 | 检查位置与处理 |
| --- | --- |
| `direct SSH is unavailable and there is no cached Cloudflare endpoint` | 先恢复 SSH，再执行 `control-connection.py refresh`；或从远端实际日志取得当前域名，手动写入 `quick-tunnel-hostname` |
| SSH 端口可达，但连接仍失败 | `route` 只探测 TCP。检查 SSH Key、主机密钥、账号和转发权限；连接脚本不会在协议流启动后再重试备用线路 |
| fallback 仍无法连通 | 检查两端 cloudflared、远端进程、域名缓存和 `forward` 对应的 daemon 端口；Quick Tunnel 重启后旧域名会失效 |
| credential / identity 错误 | 用专用包装器执行 `config context check remote`，由远端重新签发邀请后再配对；不要提交或复用他人的 `config.yaml` |
| `refresh` 没有产生域名 | 检查 `remote_log`。脚本只读取日志最后 64 KiB，并使用最后一个 `https://*.trycloudflare.com`；失败时保留缓存并向 stderr 提示 |

排查命令：

```sh
python3 control-connection.py route
python3 control-connection.py refresh
"$HOME/.local/share/needy-remote-claude/needy" config context check remote
```

不要直接执行 `connect` 并向其输入普通文字来测试：stdout 是 needy 协议流，日志必须写到 stderr。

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

这些规则不是所有插件的通用适配。插件换了调用形式或 marketplace 名称时，先检查真实命令是否匹配，再更新模板。模板中的主机绝对路径应由安装过程替换。

## 临时文件、socket 和 Bash 输出

- `TMPDIR=/tmp` 配合 `host_fs.tmp: hybrid`，让 Unix socket 等需要留在 Actor 的对象使用该视图。
- `CLAUDE_CODE_TMPDIR` 放到本机专用目录，给任务输出和 cwd 回传提供两端可见路径。
- 升级 needy 后仍需保留这两个目录的用途差异；不要仅为统一路径把它们都改到主机映射目录。

## 备用线路读取 skills 较慢

fallback profile 继承对应主 profile，并在同一个绝对路径额外挂载 `claude/skills/` 的只读视图。配置注释采用 needy 默认 300 秒元数据缓存。

在本机维护全局 skills；更新后重新创建会话可立即刷新。此策略只覆盖这个 skills 子目录，不等于对全部插件文件或整个工作区做离线缓存。

## 为什么两条命令显式留在 Actor

`claude **`：Claude 的内置子功能可能通过 `argv[0]` 选择入口，转发到 executor 会丢失这个语义。

`cp -p /home/agent/.claude/.claude.json /home/agent/.claude.json`：官方 Claude Feature 启动钩子需要在 Actor 内复制文件；若走默认路由，会误在本机执行。

这两条是针对当前行为的兼容规则。升级 Feature 或 needy 后先复查真实调用，再决定是否移除，避免把远端内部生命周期操作混入本机开发命令。

## 版本控制

仓库根目录也是运行目录，因此 `.gitignore` 默认排除根目录所有内容，只允许脚本、模板、文档和指定测试文件。更新可分享配置时编辑 `examples/`；本机实际配置继续保持私有。

提交前检查 `git diff --cached --name-only`，确认没有 `.env`、真实 `config.yaml` / `transport.json`、`claude/`、`backups/` 或 `.artideck/`。不要为提交运行数据使用 `git add -f`。
