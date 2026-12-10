# Claude 状态目录批量回写

`writeback` 模式把 Claude 的配置和小状态文件保存在远端控制主机的本地目录。Actor 访问这份目录，后台再通过 SSH 批量同步到发起命令的本机，减少配置保存过程中的跨网文件操作。

当前实现使用远端持久化目录，不是纯内存 tmpfs。退出 Claude 或重建 Actor VM 不会删除未同步的数据。Actor 到同一主机目录仍经过 Needy 的文件接口，不是绕过 FUSE 的原生 guest 目录。

## 启用和配置

在安装目录创建 `state-cache.json`，可以从 [配置模板](../examples/state-cache.json) 开始：

```sh
cp -n examples/state-cache.json state-cache.json
```

```json
{
  "mode": "writeback",
  "interval_seconds": 2,
  "pass_through": ["plugins", "projects", "file-history", "skills"],
  "remote_python": "/usr/bin/python3",
  "timeout_seconds": 60
}
```

没有这个文件时默认 `off`。也可以用 `NEEDY_REMOTE_CLAUDE_STATE_MODE=off` 或 `writeback` 覆盖本次命令的模式。启用后继续使用原来的 `needy-remote-claude` 命令。

| 配置项 | 含义 |
| --- | --- |
| `mode` | `off` 使用原实时挂载；`writeback` 启用缓存和批量同步 |
| `interval_seconds` | 后台同步间隔，默认 2 秒，可设 0.25～3600 秒；较小间隔增加扫描和传输开销 |
| `local_directory` | 本机状态目录，默认安装目录下的 `claude`；必须对应原 profile 中 `executor:local:` 的目录挂载 |
| `remote_directory` | 远端持久化目录，默认 `~/.local/share/needy-remote-claude/state-cache/<标识>/files`；`~` 是远端账户 HOME |
| `pass_through` | 继续实时挂载的相对目录；默认让插件、历史会话、文件历史和 skills 留在原挂载中，避免首次复制大量历史数据 |
| `remote_python` | 远端控制主机的 Python 3，默认 `/usr/bin/python3` |
| `timeout_seconds` | 一次同步请求的超时，默认 60 秒 |

同步沿用 `transport.json` 的 SSH 命令和目标，不增加连接凭据。远端 Python 应在运行 Needy 控制服务的同一主机和账户中执行。

## 使用过程

启动时先同步本机与远端状态，再启动独立 Claude 进程。运行中每隔指定时间扫描变更，通过同一条 SSH 连接批量传输；退出时补一次同步。多个终端使用同一份远端目录，本机同步任务也通过锁串行处理批次。

同步复制最终文件和删除记录。Claude 的临时文件、目录锁和 socket 不会被复制。两次后台扫描之间的多次原子保存通常只回写最后一个版本。

启动器为每个 Claude 进程分配独立的 `/tmp/cc-socks/needy-<随机标识>.sock`，通过 `--messaging-socket-path` 传入。Needy 的 hybrid `/tmp` 将 `cc-socks` 整个目录保存在 Actor 本地，socket 和目录准备无需访问本机挂载。`CLAUDE_CODE_TMPDIR` 继续使用两端可见的目录，供本机执行的命令回传任务输出和 cwd；不要为了迁移 socket 而整体改动它。手动指定 `--messaging-socket-path` 时，启动器保留该路径。

较大的批次会自动压缩传输，减少更新日志等文本文件占用的带宽；解压后仍校验帧大小和文件内容散列。数据在两端按原格式保存。

配置会生成一个继承原 `claude.yaml` 的 profile，只覆盖状态目录的来源及明确配置的直通子目录；原 profile、环境变量、命令路由和镜像锁保留。所有状态目录别名指向同一份远端缓存。项目工作区继续实时挂载，本机工具创建的项目文件无需等待后台同步。

首次启用需要传输缓存范围内已有的数据，耗时与体积有关。`pass_through` 的目录不会被首次复制，其读写仍可能产生跨网等待。修改直通目录或远端目录前，应先结束使用旧配置的 Claude 并完成同步。

## `/resume` 与历史会话

默认 `pass_through` 包含 `projects`，所以会话列表仍通过本机实时挂载读取。Claude 2.1.323 会先枚举会话，再串行补充首批最多 50 个会话的摘要；跨网小文件读取会累积到 “Loading conversations…” 的等待中。

2026-12-10 的隔离 TUI 验证使用同版 Claude、69 个生成会话，测量提交 `/resume` 到列表显示的时间：只缓存配置为 19.032 秒，同时缓存 `projects` 为 0.948 秒，两组的搜索和取消都通过。首轮另测得 21.239 秒与 1.125 秒。全目录实时挂载的另一个样本等待超过 145 秒仍未显示列表，只有超时下界。这些隔离样本不能视为真实历史的固定收益。

要让会话目录也参与缓存，可以在结束使用旧策略的 Claude 并成功 `sync` 后，把配置改为：

```json
"pass_through": ["plugins", "file-history", "skills"]
```

首次会传输整个 `projects`，包括会话正文和 `tool-results`。上述约 8 MB 生成历史在压缩后的首次预填充用了 4.972 秒，未计入已填充缓存的 `/resume` 时间。两组最终同步均无冲突或待处理项；会话缓存这组最后一个同步批次用了 3.932 秒，不代表整个退出流程的端到端耗时。本机 hooks 或工具若直接读取远端刚产生的 `transcript_path`、工具结果文件，会受后台同步间隔影响；因此这一策略作为可选项，默认仍保留实时映射。

## 查看状态和手动同步

```sh
python3 state_cache.py status
python3 state_cache.py sync
```

状态包括最后一次批次的上传、下载、冲突和待重试项。本机运行元数据位于运行目录的 `state-cache/<标识>`。没有同步错误时，Claude 的退出码保持原样；Claude 正常退出但最后回写仍有冲突或错误时，启动器返回 `75`，同时保留远端数据。

Claude 运行期间，后台同步的待重试、失败和恢复状态只写入日志，不插入 TUI。退出 Claude 后才显示最终同步反馈。已经运行的旧启动器不会热更新，需要下次启动才会采用这一日志行为；不会自动终止已有 Claude。

`status` 的 `trace_file` 指向该同步进程的私有 JSONL 日志，位于 `state-cache/<标识>/sync-<pid>.jsonl`，权限为 `0600`。记录包括同步锁等待、本机扫描、远端 snapshot/read/apply 批次、相关相对路径及耗时，不记录文件正文或环境变量值。每份日志达到 4 MiB 后滚动，保留一份上一段日志。

状态中的 `lock_wait_s` 是等待其他同步批次释放锁的时间，`elapsed_s` 是取得锁后的同步耗时。日志中的 `sync.end.duration_s` 包含两部分，可用来区分首次迁移造成的排队和实际传输。这里是同步批次的 trace，不是 Actor 中逐个文件 syscall 的 trace。

只有远端内容确实变化且需要下载或合并时才读取远端正文。本机单边改动会直接进行带版本复核的上传；两端相同的内容直接更新基线，避免下载远端旧版本。

### 启动前的啰嗦模式

```sh
needy-remote-claude --needy-verbose
```

启动阶段的提示默认带有 `needy: [+12.3s]`，表示从这次命令启动起经过的秒数。启动器和底层客户端共享起点；括号中的 `still waiting (20.0s)` 仍表示当前阶段等了多久。`Remote process created; waiting for initial output` 表示远端进程已创建，正在等它首次写终端，不能据此判断是在读文件还是等网络。

啰嗦模式额外显示有效 profile 的 `MAP` 路径映射、工作区映射、启动前缓存同步中每个文件的 `INSPECT` / `READ` / `WRITE` / `DELETE` 操作、两端实际路径、结果和耗时。`local` 指启动命令的机器，`remote` 指控制主机缓存；`executor:local` 的挂载读取仍可能跨网。单个文件的 `duration` 是这一端的文件系统操作耗时。`RPC` 行标注 `local -> remote` 或 `remote -> local`，其耗时是整个批次的往返时间，不拆成每个文件的网络耗时；snapshot 返回的是目录元数据。

文件明细也保存在该进程的 `sync-<pid>.jsonl`，不记录正文和环境变量值。详细输出只覆盖预检和启动前同步，在发起 Claude 进程前关闭；首次终端输出之前仍保留普通等待提示，Claude 开始输出后不插入日志。Claude 初始化后通过实时挂载发起的逐个 FUSE/syscall 不属于此模式，不能把启动前的同步明细当成这些调用的完整 trace。

SSH 连接中断后，后续批次重新连接并重新比较状态。进程被强制结束时，下次启动或手动 `sync` 会继续处理远端保留的数据。`runtime.py stop` 在停止当前缓存环境前先尝试同步，有未解决的问题会拒绝停止。

## 并发修改与冲突

同步以最近共同版本为基线。两端修改 JSON 的不同字段时自动合并；修改同一字段、无法合并的内容或一端删除另一端修改时，保留两侧文件，并把冲突副本记录在本机元数据目录的 `conflicts` 中，不自行选择覆盖某一端。

写入 `.claude.json` 时，同步器与 Claude 使用同一个目录锁。其他文件采用写入前的版本复核和原子替换；不遵守同一锁协议的第三方写入仍可能在复核与替换之间竞态。因此，本机同时运行的状态编辑工具也应避免与同步器并发覆盖同一文件。

解决冲突时，把两侧文件调整为一致的期望内容，再运行 `sync`。确认无冲突和待处理项后，才停用缓存或清理目录。冲突副本含配置正文，应和原配置一样保存在私有目录中。

停用前先关闭使用缓存的 Claude，运行 `sync` 成功，再将 `mode` 改为 `off`。仅切换模式不会删除远端缓存，也不会自动停止旧 VM。
