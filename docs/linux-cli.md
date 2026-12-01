# Linux 命令行 asterlink 与无人值守（handoff_linux.md 第 4 轮）

本文说明 Linux 命令行 `asterlink` 的命令、输出、退出码，以及无人值守（D3：记住账号、到期自动重新登录、开机自动连接）在守护进程里的规则。守护进程本身见 `docs/linux-daemon.md`，网络层见 `docs/linux-tun-design.md`。验收证据见 handoff_linux.md 第 14 节第 4 轮记录。

没有真机（handoff_linux.md 第 0 节）。下文“已验证”指 CI 替代测试：以 systemd 为 PID 1 的一次性 Ubuntu 24.04 特权容器，其中运行真实后端（第 6 节）。

## 1. 代码位置

| 文件 | 内容 |
| --- | --- |
| `native/core/internal/linuxcli/` | 命令行本体（纯 Go，任何系统都单测）：参数、命令、输出、退出码、套接字客户端；`tty_linux.go` 为终端无回显读密码 |
| `native/core/cmd/asterlink/` | 入口：把真实终端、套接字和系统信息接进 `linuxcli.Run` |
| `native/core/internal/linuxd/unattended.go`、`unattended_daemon.go`、`creds_linux.go` | D3：记住的账号文件、`daemon_remember`/`daemon_autoconnect`、无人值守后台任务、systemd-creds 加密 |
| `native/core/cmd/asterlinkd/diagnose_linux.go` | `daemon_diagnose`：只读的本机检查（供 `asterlink diagnose`） |
| `scripts/linux/cli_suite.py` | CI 验收（`--suite cli-container`） |

命令行只是遥控器：不保存令牌、不解析线路、不计量。它不链接引擎、会话状态机或守护进程代码（core 套件的 `deps.asterlink_*` 检查），amd64 约 4.3 MB。

## 2. 命令

| 命令 | 作用 | 发往守护进程 |
| --- | --- | --- |
| `login [--email E] [--password-stdin] [--remember]` | 登录。没有 `--email` 时在终端询问邮箱；密码从控制终端无回显读取，或用 `--password-stdin` 从标准输入读一行（此时必须给 `--email`）。**没有任何把密码写在参数里的选项**。`--remember` 见第 4 节 | `daemon_remember`（可选）、`login` |
| `status [--watch]` | 账号、套餐与到期日、剩余流量（已确认；与估算不同时同时显示）、连接状态、当前线路、本次用量和速度、记住账号与开机自动连接的状态、最后一次原因。`--watch` 每 2 秒刷新，Ctrl+C 结束 | `read_snapshot`、`daemon_status` |
| `nodes` | 线路列表：序号、名称、地区、专线/普通线路、线路倍率；`*` 标出当前线路。不含任何服务器参数（快照里本来就没有）。刚登录时最多等 10 秒第一份目录 | `read_snapshot` |
| `use <线路>` | 按序号、名称（不区分大小写）或线路编号选择 | `select_node` |
| `connect` / `disconnect` | 连接时每秒读一次快照，显示“正在准备…/正在连接…” | `connect` / `disconnect` |
| `refresh` | 同步线路列表 | `refresh_catalog` |
| `logout` | 结清并登出，同时清除记住的账号；没有会话时也发送（只清除记住的账号） | `logout` |
| `autoconnect on\|off` | 开机自动连接上次线路；需要已记住的账号 | `daemon_autoconnect` |
| `diagnose` | 短诊断报告（时间、应用版本、系统、后台服务、连接状态、错误码）加本机检查（运行权限、虚拟网卡、系统版本、网络过滤支持、其他网络加速工具、物理网络、DNS 方式、防火墙）。守护进程不可达时仍输出本机系统信息 | `daemon_diagnose` |
| `version` / `help` | 版本号（不含任何组件信息）/ 用法 | — |

- 线路列表中“可用性”一栏未提供：快照的线路元数据里没有这个字段，目录只列出当前套餐能用的线路；不可用时由连接结果（`group_full`、`group_unavailable` 等）说明。
- 套接字固定为 `/run/asterlink/control.sock`，没有选项可以改：密码只能发给已安装的守护进程。
- 用户可见的中文全部经 `scripts/test-app-copy.py` 扫描（帮助文本在内）；错误句子一律取自 `native/core/internal/apiclient/messages.go`（D9）。

## 3. 输出与退出码

- 文本模式：结果写到标准输出；失败时把该错误码的中文句子写到标准错误。
- `--json`（任何命令，位置不限）：每次一行 JSON。成功为 `{"ok": true, ...}`，字段只有稳定的代码、数字和名称（账号邮箱、线路名称这类数据本身除外），不含任何中文文案；失败恰为 `{"ok": false, "code": "<稳定错误码>", "exit": <退出码>}`。`status --watch --json` 每次刷新一行。

退出码（稳定，脚本可以据此判断；`linuxcli.ExitCodes`）：

| 值 | 名称 | 含义 | 典型错误码 |
| --- | --- | --- | --- |
| 0 | ok | 成功 | — |
| 1 | failure | 其他：本机不能连接、服务忙、安装不完整 | `tun_in_use`、`vpn_conflict`、`dns_unsupported`、`busy`、`login_target_mismatch` |
| 2 | usage | 未知命令或选项、缺参数、没有提供密码、找不到线路 | `usage`、`password_required`、`no_terminal`、`node_not_found` |
| 3 | not_signed_in | 需要会话但没有（或服务器结束了会话） | `not_signed_in`、`native_session_expired` |
| 4 | permission | 无权使用，或会话属于另一位用户 | `unauthorized`、`peer_rejected`、`owner_busy`、`connection_limit` |
| 5 | refused | 服务拒绝：密码错误、无套餐、到期、流量用完、设备上限、线路满或不可用、未记住账号 | `invalid_credentials`、`quota_exhausted`、`subscription_expired`、`device_limit`、`group_full`、`remember_required` |
| 6 | network | 连不上服务 | `network_unreachable`、`tls_failure`、`auth_unavailable` |
| 7 | daemon_unreachable | 守护进程未运行或未安装 | `daemon_unreachable` |
| 8 | version_mismatch | 命令行与守护进程版本不同（升级未完成） | `version_mismatch` |

未列出的服务端错误码一律为 5。单测 `TestExitCodes` 从产生每个退出码的真实情形出发逐一覆盖；CI 在真实机器上再覆盖 0、2、3、4、5、6、7、8（L4-06）。

## 4. 无人值守（D3）

### 4.1 记住账号

- `asterlink login --remember` 先发 `daemon_remember {"on": true}`：只给**这个连接的下一次成功登录**做标记。服务器接受密码后，守护进程才把邮箱和密码写入记住的账号文件；被拒绝的密码不会被记住，标记随该次登录结束。只有命令行可以发 `daemon_remember`（GUI 用自己的密钥环，第 6 轮）。
- 任何前端**不带** `--remember` 的成功登录都会清除记住的账号：到期自动登录永远不会把机器登回一个已被替换的账号。同一账号同一用户再次 `--remember` 时保留其开机自动连接设置和上次线路。
- `logout` 和 `daemon_remember {"on": false}` 清除记住的账号。会话属于另一位非 root 用户时，修改记住的账号或开机自动连接得到 `owner_busy`。
- 文件：`/var/lib/asterlink/unattended/state`，目录 root 0700、文件 root 0600，原子写入。首行是格式与保护方式（`asterlink-unattended 1 <方式>`）：
  - `systemd-creds`：系统有 systemd 250 及以上时使用，经 `systemd-creds encrypt --with-key=host` 用本机主机密钥（`/var/lib/systemd/credential.secret`）加密，复制到别的机器或没有该密钥都无法解开。不用 TPM：服务的设备策略不开放 TPM，而且 TPM 重置不应决定服务器能否恢复上线。明文只经标准输入输出传给 `systemd-creds`，不经参数或环境变量；`systemd-creds` 只从固定路径 `/usr/bin`、`/bin` 调用。守护进程启动时做一次往返探测，失败就退回下一种方式并在日志里说明。
  - `file`：没有 systemd-creds（Ubuntu 22.04 为 systemd 249、RHEL/Rocky 8 为 239）时，内容按原样存在 root 0600 文件里，保护只靠文件权限。`asterlink status` 分别显示“已开启（加密保存）”和“已开启（仅 root 可读）”。
  - 文件读不出（主机密钥变了、内容损坏、未知格式）时**不猜测**：自动登录停用，状态显示“记住的账号信息已损坏”（`unattended_damaged`），重新 `login --remember` 或 `logout` 即可。
- 邮箱和密码不进入日志、状态或任何前端；`daemon_status` 的 `unattended` 只有：是否记住、是否开机自动连接、是否有上次线路、是否损坏、保护方式、最后一次自动操作的原因码、本次启动以来的自动登录次数。

### 4.2 到期自动重新登录（一次）

原生会话的绝对时长是 `SESSION_HOURS`（默认 12 小时）。会话被服务器以 `native_session_expired` 或 `native_session_required` 结束时，如果结束的是**记住账号的那位用户的常驻会话**，后台任务用记住的密码重新登录一次（新会话仍是该用户的常驻会话）；原会话如果处于连接中（包括正在连接），再选同一线路并连接。整个过程在修改槽内进行，与任何前端命令一样一次一个；期间其他修改类命令得到 `busy`。数据通路中断约数秒（重新登录加重新连接）。后台任务在每次登录和连接成功时就记下这个会话（所有者、是否连接、线路、Core 的代次），每秒的采样只做补充；所以登录后一秒内就被结束的会话也不会被漏掉，而登录之前取得的旧快照（代次更小）也不会被误认为新会话的结束。

“一次”沿用 Windows 的规则，并为长期在线的服务器明确为：

- 人工登录之后的第一次到期总会自动重新登录；
- 自动登录得到的会话如果在 `MinAutoSessionLife`（10 分钟）之内又被结束，**不再**自动登录（服务器反复立即结束会话时，守护进程不会反复调用登录接口），状态显示该原因码；正常的 12 小时到期则每次都会自动重新登录，所以服务器可以长期在线；
- 人工登录会重新开启这一机制；
- 密码被拒绝（`invalid_credentials`）：只试这一次，记住的账号立即清除，状态显示 `credentials_refused`（“记住的密码已失效，已停止自动登录，请重新登录”），不再重试；
- 只有“服务不可达或暂时不可用”的失败（`network_unreachable`、`auth_unavailable`、`client_service_unavailable`、`rate_limited`、`bad_response`、`tls_failure`、`no_network` 等，以及连接阶段的 `tunnel_failed`、`group_full` 等暂时性原因）才会重试，间隔从 15 秒起翻倍、最长 5 分钟：这些情况下服务器没有判断过密码。其他拒绝（套餐到期、流量用完、设备上限）停止并显示原因。

以下结束**不会**触发自动登录：`logout`、GUI 持有会话的结束、套餐变更（`subscription_changed`）、守护进程停止。

### 4.3 开机自动连接

- `asterlink autoconnect on` 需要已记住的账号（否则 `remember_required`）；开启时如果还没有上次线路而当前已选线路，就取当前线路。每次记住账号的会话连接成功，都把该线路记为上次线路。
- 守护进程每次启动（开机、升级后的重启、`systemctl restart`）且开启时：以记住的账号登录、等待线路目录、选择上次线路并连接，失败按 4.2 的规则重试或停止。上次线路已不在目录中时只登录、不连接，状态显示 `node_not_found`。
- 关闭时守护进程启动后保持空闲（不登录也不连接），记住的账号仍用于到期自动登录。
- 守护进程单元只依赖 `network.target`；开机时网络尚未就绪的情况由上述重试覆盖。

## 5. 安全口径

- 密码：终端无回显（关闭 ECHO，保留规范模式；Ctrl+C 时先恢复终端设置），或标准输入；不经参数和环境变量。命令行在登录后立即丢弃它。
- 记住的密码只在守护进程内存中短暂出现（登录载荷、加密时的标准输入），文件见 4.1。
- 全设备 TUN 意味着本机所有用户和容器的流量都计入登录的账号；记住账号意味着本机 root 可以让这台机器一直在线。指南（第 8 轮）写明。

## 6. 验证方式与边界

- 单测（任何系统）：`internal/linuxcli` 在真实 Unix 套接字上驱动真实的 linuxd 守护进程、真实 Manager 和迷你 API：整个命令流程、`--json` 不含文案、每个退出码、中文文案来自 Core、`status --watch`、诊断输出；Linux 上 `TestReadSecretDoesNotEcho` 在伪终端上确认密码不回显且终端设置恢复。`internal/linuxd` 的 D3 测试：文件模式与加密、损坏不猜测、只记住被接受的密码、不带 `--remember` 的登录和 logout 清除、一次自动登录并重连同一线路、立即再次到期不再登录、人工登录重新开启、密码被拒只试一次、服务不可达时重试、开机自动连接、上次线路下线；`TestRearmedThenRefusedPassword` 按 CI 的顺序把这些串在一起（`ASTERLINK_SLOW=1` 时用产品的 1 秒采样间隔）。
- CI（`--suite cli-container`）：以 systemd 为 PID 1 的一次性容器内带 PostgreSQL；后端为 `backend/internal/api` 的计费测试世界（真实 Gin 路由与 PostgreSQL，`TestAndroidBillingWorld`，本轮新增 `session_expire`、`password`、`token_check`、`fill`/`unfill` 控制），运行在第 2 轮拓扑服务器命名空间的 127.0.0.1:18980；线路指向拓扑中的受控节点；守护进程是固定该 API 的测试构建，单元原样安装；命令行装在 `/usr/bin/asterlink`，以 `asterlink` 组成员身份运行。另在守护进程启动前运行 Linux 版 `asterlink-billtest`（B01 两种倍率的精确账本、B02 丢失确认）。
- 不能证明：真实云主机上整机重启后的自动连接（补测 R-05）；线上测试后端和真实线路的计费闭环（R-06）；systemd 249/239 系统上的 `file` 保护方式只由单测覆盖（第 5 轮发行版矩阵会在这些系统上安装运行）。
