# Linux 守护进程 asterlinkd 设计（handoff_linux.md 第 3 轮）

本文说明 Linux 的特权宿主 `asterlinkd`：它在同一进程内托管 Managed Core，经 systemd 运行，并为命令行和桌面 GUI 提供本机控制通道。验收证据见 handoff_linux.md 第 14 节第 3 轮记录；网络层见 `docs/linux-tun-design.md`。

没有真机（handoff_linux.md 第 0 节）。下文“已验证”都指 CI 替代测试：以 systemd 为 PID 1 的一次性 Ubuntu 24.04 特权容器，以及 SELinux 强制模式的一次性 Rocky Linux 9 虚拟机（第 8 节）。

## 1. 代码位置

| 文件 | 内容 |
| --- | --- |
| `native/core/cmd/asterlinkd/main_linux.go` | 入口：`--version`、`--recover-network`、服务主体（目录、设备 ID、启动恢复、套接字、就绪通知、休眠抑制锁、SIGTERM 结清） |
| `native/core/internal/linuxd/linuxd.go`、`policy.go`、`owner.go` | 纯策略（任何系统都单测）：构建身份、布局、对端判定（D4）、命令策略（登录目标锁定、设备 ID、版本）、所有权与串行（D5、6.4） |
| `native/core/internal/linuxd/daemon.go` | 套接字服务：握手、限额、每条请求的分派、随 GUI 持有会话的结束、休眠与关机路径 |
| `native/core/internal/linuxd/support.go` | journald 日志行、机器级设备 ID、状态目录、套接字监听（陈旧套接字处理）、纯 Go 的 sd_notify |
| `native/core/internal/linuxd/peer_linux.go`、`dbus_linux.go` | 内核事实（SO_PEERCRED、/proc）、polkit、logind 休眠抑制锁（纯 Go D-Bus：godbus/dbus v5，无 CGO） |
| `native/core/internal/managed/tunnel.go` 的 `Suspend` | 休眠前结束隧道：数据通路关闭、尾账确认、在线租约以 `lifecycle` 释放，之后保持登录、断开 |
| `apps/linux/packaging/systemd/asterlinkd.service`、`polkit/vip.asterlink.daemon.policy` | systemd 单元（含加固）与 polkit 动作（第 5 轮打包） |
| `native/core/internal/testapi`、`cmd/asterlink-daemontest`、`scripts/linux/daemon_suite.py` | 仅测试：迷你客户端 API、帧客户端、logind 替身、真实 systemd 下的验收（守护进程的依赖检查保证不链接 testapi） |

## 2. 进程与生命周期

- 安装位置 `/usr/libexec/asterlink/asterlinkd`（交接书原定 `/usr/lib/asterlink/`）。SELinux 系统上 `/usr/lib` 下的文件标签为 `lib_t`，systemd 执行它时不切换域，守护进程会以 `init_t` 运行并被拒绝访问网络（第 3 轮 Rocky 9 实测）；`/usr/libexec` 下为 `bin_t`，进入普通的 `unconfined_service_t`。不提供自定义 SELinux 策略。

- `Type=notify`：目录、设备 ID、启动恢复和套接字都就绪后才发 `READY=1`（状态文本 `idle`），`systemctl start` 此时才返回。开机只启动，不登录也不连接；只有用户记住了账号并开启开机自动连接（D3，第 4 轮）时，就绪之后由后台任务登录并连接上次线路（`docs/linux-cli.md` 4.3）。
- 启动：建 `/var/lib/asterlink`（0755）、`/run/asterlink`（0755）；清空并重建 Core 私有目录 `/var/lib/asterlink/core`（0700，引擎每次运行的工作目录经 `TMPDIR` 放在这里）；读取或首次生成设备 ID；执行一次 `engine.RecoverNetwork()`。
- 停止（SIGTERM/SIGINT）：先恢复系统 DNS，再在 12 秒预算内结束会话（数据通路关闭、最后一批用量上报、租约释放、登出），最后再执行一次网络恢复。单元的 `TimeoutStopSec=30` 留出余量；`KillMode=mixed` 只给主进程发 SIGTERM，不打断恢复过程中运行的 `resolvectl`/`nmcli`/`firewall-cmd`。
- 崩溃：`Restart=on-failure`、`RestartSec=2`，120 秒内最多 10 次。`ExecStopPost=asterlinkd --recover-network` 在每次停止和崩溃后执行，新进程启动时再执行一次。内存中的会话随崩溃丢失，用户需要重新登录（与 Windows `worker_exited` 一致）；被杀死的会话来不及登出，它的在线租约在服务器端按租约时长过期（与其他平台 kill -9 同口径）。
- `OOMScoreAdjust=-500`：内存紧张时降低被优先杀死的概率；硬杀仍不能保证尾账。
- 日志：守护进程自己的行写到 stderr（带 syslog 优先级前缀，进入 journald），只含 uid、pid、命令名、错误码和计数；引擎经 logrus 写到 stdout 的内容被重定向到 /dev/null，因为它可能含目的地址和线路名。

## 3. 控制通道

- `/run/asterlink/control.sock`，目录 0755、套接字 0666；谁能做什么由守护进程按内核凭据判定，不靠文件权限。启动时若该路径已有套接字：有进程在监听就拒绝启动，否则替换；不是套接字的文件不替换。
- 帧格式与 Core 相同（4 字节大端长度 + 严格 JSON）。首帧必须是 `daemon_hello` 且不超过 4 KiB；之后每帧不超过 16 KiB（Core 的最大逐命令上限，即 login）。读不出的帧（超长、空帧）回答一次后断开；格式错误的 JSON 按请求回答错误，连接保留。
- 限额：每个 uid 同时 8 个连接，总共 64 个；每个连接同时处理 4 条请求。请求按 `request_id` 回答，可能乱序（read_snapshot 可以先于更早的 connect 返回）。

### 3.1 对端判定（D4）

1. 身份只取自内核：SO_PEERCRED（连接时的 pid/uid/gid），再读 `/proc/<pid>/status`（实际 uid 复核、附加组）、`/proc/<pid>/exe`（程序路径，`(deleted)` 视为未安装）、`/proc/<pid>/stat` 第 22 字段（启动时间，供 polkit）。
2. root 永远允许（root 可以替换任何文件，程序检查对它没有意义）。
3. 非 root：程序必须是已安装的前端（`/usr/bin/asterlink` 为命令行，`/usr/lib/asterlink/gui/AsterLink` 为 GUI），否则 `peer_rejected`；`daemon_hello` 声明的角色必须与该程序一致。
4. 然后：属于 `asterlink` 组（主组或附加组）即允许；否则问 polkit（`vip.asterlink.daemon.control`，unix-process 主体带 pid、启动时间、uid，不弹交互）；polkit 只对活动的本地桌面会话放行。都不满足为 `unauthorized`。没有 polkit 时只认 root 和组。
5. 版本门（6.5）：`daemon_hello` 的 `app_version` 必须等于守护进程版本，否则 `version_mismatch` 并断开。

已知边界（与 Windows 文档第 8 节同口径）：程序检查是纵深防御，挡不住同一用户的进程注入或冒充已安装程序；连接后 exec 成其他程序也不会重新检查（exec 之后该连接由新程序持有，攻击代码不再运行）。读取其他用户进程的 `/proc/<pid>/exe` 是内核的 ptrace 读访问检查，需要 CAP_SYS_PTRACE，见第 5 节。

### 3.2 命令策略（6.3）

- Core 命令先经 `ipc.DecodeRequest`（Core 自己的严格解码器）检查，再原样交给 `ipc.HandleOne`；不存在第二套解码规则。
- `login`：`api_base`、`channel` 必须等于构建时经 ldflags 编入的值（来自 `apps/linux/.env` 的 `API_BASE_URL`、`APP_ENV`），否则 `login_target_mismatch`；`device_id` 必须等于机器级设备 ID，否则 `device_mismatch`；`app_version` 必须等于守护进程版本，否则 `version_mismatch`。被拒绝的登录不会到达 API。
- 守护进程自有命令：`daemon_hello`（`app_version`、`client`=cli/gui）、`daemon_status`（无载荷）。两者返回守护进程版本、协议版本、渠道、API 地址、设备 ID、会话模式（none/held/resident）、所有者 uid、调用方 uid 与角色，以及无人值守状态（第 4 轮，见 `docs/linux-cli.md` 4.1）；不含任何会话内容。
- 第 4 轮新增：`daemon_remember {"on": bool}`（仅命令行）、`daemon_autoconnect {"on": bool}`、`daemon_diagnose`（无载荷，只读本机检查）。规则见 `docs/linux-cli.md` 第 4 节。
- Core 的 `shutdown` 在这里只表示“前端结束自己的连接”，永不停止守护进程。

### 3.3 所有权与并发（D5、6.4）

- 同一时间一个会话，属于发起登录的 uid。GUI 发起的登录为 `held`（随该连接持有），命令行发起的为 `resident`（常驻）。
- 会话存在时，其他非 root 用户的任何 Core 命令都得到 `owner_busy`（`daemon_status` 仍可看到所有者 uid 和模式）；root 可以操作。会话是否存在以 Core 的快照为准，所以服务器端结束的会话不会留下所有者。
- 修改类命令（login、select_node、connect、disconnect、logout、refresh_catalog）全局一次一个，其他立即 `busy`，不排队；read_snapshot 直接读 Manager 快照，不等。
- `held` 会话的连接关闭（GUI 退出、注销、崩溃）：该连接上正在执行的命令先被取消，然后守护进程抢占修改槽（取消其他正在执行的命令），按正常退出结清并登出。之后有更新的登录时不会误撤。GUI 附着到同一 uid 的常驻会话并退出，不影响该会话。

## 4. 休眠（5.10）

- 启动时经系统总线向 logind 申请 `delay` 型 `sleep` 抑制锁（who=AsterLink）。收到 `PrepareForSleep(true)` 且发送者确实是 `org.freedesktop.login1` 的当前所有者时：在 4.5 秒预算内（logind 默认上限 5 秒）抢占修改槽并调用 `Manager.Suspend`（关闭数据通路、确认尾账、以 `lifecycle` 释放租约），然后关闭抑制锁描述符。会话保持登录、断开，最后错误为 `lifecycle_reconfirmation_required`（“设备休眠或网络变化，已断开，请重新连接”）。
- `PrepareForSleep(false)`：重新申请抑制锁，不自动重连（与桌面端规则一致）。
- 没有 logind 的机器（多数容器）不申请，记一行日志。

## 5. systemd 加固（逐条实测，见第 3 轮记录）

| 项 | 取值 | 说明 |
| --- | --- | --- |
| `CapabilityBoundingSet` | CAP_NET_ADMIN CAP_NET_RAW CAP_NET_BIND_SERVICE CAP_SYS_PTRACE | 前三项见交接书 6.1。**CAP_SYS_PTRACE 是偏离**：读取其他用户进程的 `/proc/<pid>/exe` 需要它（ptrace 读访问检查）；系统调用过滤拒绝 `ptrace`、`process_vm_readv/writev`、`kcmp` 和整个 `@debug` 组，因此它只剩读取 /proc 链接这一种用途。不要 CAP_DAC_OVERRIDE：守护进程只写 root 自己的文件 |
| `SystemCallFilter` | `~@debug @mount @swap @reboot @raw-io @module @obsolete @cpu-emulation process_vm_readv process_vm_writev kcmp`，`SystemCallErrorNumber=EPERM` | 拒绝而不是杀死进程 |
| `RestrictAddressFamilies` | AF_UNIX AF_INET AF_INET6 AF_NETLINK | 路由、规则、nftables 都走 netlink |
| `ProtectSystem` | `true`（只读 /usr、/boot） | 不用 `full`/`strict`：静态 `/etc/resolv.conf` 在 /etc 内原子替换 |
| `ProtectKernelTunables` | 不设 | 会让 /proc/sys 只读，挡住守卫对 `src_valid_mark` 的写入 |
| `ProtectKernelModules`、`ProtectKernelLogs`、`ProtectControlGroups`、`ProtectClock`、`ProtectHostname`、`ProtectHome`、`PrivateTmp`、`NoNewPrivileges`、`RestrictNamespaces`、`RestrictRealtime`、`RestrictSUIDSGID`、`LockPersonality`、`SystemCallArchitectures=native` | yes | TUN 和 nf_tables 模块由内核按需加载，不经守护进程 |
| `DevicePolicy=closed` + `DeviceAllow=/dev/net/tun rw` | | 只开放 TUN 设备 |

systemd 239（RHEL 8）不认识 `ProtectKernelLogs`（244）、`ProtectClock`（245）、`ProtectHostname`（242），会记一行警告并忽略；单元仍然可用，这些项在旧系统上不生效。

## 6. 状态与文件

| 路径 | 内容 | 权限 |
| --- | --- | --- |
| `/var/lib/asterlink/device-id` | 机器级设备 UUID；首次启动生成（第 5 轮安装脚本也会生成）；内容损坏时拒绝启动，不另生成一个（否则这台机器会多占一个设备名额） | root 0644 |
| `/var/lib/asterlink/network-recovery.json` 等 | 网络恢复记录（第 2 轮） | root 0600 |
| `/var/lib/asterlink/core/` | Core 私有工作目录，每次启动清空 | root 0700 |
| `/run/asterlink/control.sock` | 控制套接字 | 0666，目录 0755 |
| `/var/lib/asterlink/unattended/state` | D3 记住的账号、开机自动连接、上次线路（第 4 轮）；有 systemd-creds 时用主机密钥加密，否则原样存放；格式见 `docs/linux-cli.md` 4.1 | 目录 0700 / 文件 0600 |

## 7. 错误码

新增于 `messages.go`（中文文案只在那里）：`unauthorized`、`peer_rejected`、`owner_busy`、`busy`、`version_mismatch`、`login_target_mismatch`、`device_mismatch`、`connection_limit`。第 4 轮另加（命令行与无人值守）：`daemon_unreachable`、`usage`、`password_required`、`no_terminal`、`node_not_found`、`remember_required`、`credentials_refused`、`unattended_damaged`。另有协议错误 `hello_required`（首帧不是 daemon_hello，英文说明，前端实现错误才会出现）。

## 8. 验证方式与边界

- 单测（任何系统，`internal/linuxd`）：每一种拒绝原因、D4 判定表、所有权与修改槽、设备 ID、陈旧套接字；在真实 Unix 套接字上用真实 Manager 和迷你 API 测 owner_busy/busy、长连接期间的 read_snapshot、held/resident、休眠与关机路径。Linux 上另测 SO_PEERCRED 与 /proc 解析。
- 真实 systemd（`--suite systemd-container`）：一次性 Ubuntu 24.04 特权容器以 systemd 为 PID 1，安装原样的产品单元；唯一的测试附加项是 `NetworkNamespacePath=/run/netns/alp-host`，让守护进程的网络位于第 2 轮拓扑的服务器命名空间（容器自身网络不动）。守护进程是产品二进制的测试构建，API 固定为该命名空间回环地址上的迷你 API；引擎是真实的，连接受控节点。logind 由替身（`asterlink-daemontest logind`）提供，系统总线上的名字、抑制锁描述符和信号都是真的。
- SELinux（`--suite selinux-vm`）：Rocky Linux 9 官方云镜像（校验发布的 SHA-256），QEMU（有 KVM 时用 KVM），firewalld 开启，SELinux 强制模式；同一套验收（不含休眠替身），再检查守护进程所在域和整个运行期间的 AVC 拒绝。
- 不能证明：polkit 对真实桌面会话的放行（CI 没有活动的本地桌面会话，补测 R-08）；真实笔记本挂起和唤醒（R-04）；RHEL 8 / systemd 239 上未识别加固项的表现（第 5 轮发行版矩阵）。
