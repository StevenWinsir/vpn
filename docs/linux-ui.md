# Linux 桌面应用（handoff_linux.md 第 6 轮）

本文说明 Linux 桌面应用（Avalonia）的结构、页面、凭据、托盘与验证方式。守护进程见 `docs/linux-daemon.md`，命令行见 `docs/linux-cli.md`，打包见 `docs/linux-release.md`。验收证据见 handoff_linux.md 第 14 节第 6 轮记录。

没有真机（handoff_linux.md 第 0 节）。下文“已验证”指 CI 替代测试：Ubuntu 24.04 runner 上的虚拟显示（Xvfb）与私有会话总线，以及第 4 轮那台以 systemd 为 PID 1 的一次性容器（其中运行真实后端）。真实 GNOME / KDE 桌面、Wayland、输入法和 HiDPI 显示器列入补测 R-08、R-09（第 7 轮的验收项）。

## 1. 代码位置

| 位置 | 内容 |
| --- | --- |
| `apps/linux/AsterLink.Linux.App/` | 应用本体（程序集名 `AsterLink`，安装路径 `/usr/lib/asterlink/gui/AsterLink`，守护进程只把这个路径的调用方认作桌面应用）：窗口、四个页面、托盘、后台服务卡片、设计预览 |
| `apps/linux/AsterLink.Linux.Platform/` | 不依赖界面框架的平台部分：控制套接字传输层、Secret Service、桌面路径、托盘宿主检测、桌面通知、构建参数、系统描述 |
| `apps/linux/AsterLink.Linux.Tests/` | 单元测试（任何系统都能运行；`LiveKeyringTests` 只在设置了 `ASTERLINK_KEYRING_TEST=1` 且有真实密钥环时运行） |
| `apps/windows/AsterLink.Shared/` | 直接引用，不复制：会话控制、文案、错误文本、诊断信息、IPC 帧、快照模型 |
| `scripts/linux/gui_suite.py`、`scripts/linux/gui_session.py` | CI 验收（`--suite gui`、`--suite gui-container`） |

应用只是守护进程的遥控器：不保存令牌、不解析线路参数、不计量。登录后的会话由守护进程按“随 GUI 持有”（held）的方式保管：应用的连接关闭，会话就结清并结束。

为让共用逻辑在 Linux 上可用，Shared 只做了两处向后兼容的扩展：会话文案可以由平台传入（默认仍是 Windows 的文字），以及“启动时是否自动登录”可以由前端否决（本机已有命令行会话时不自动登录，见第 4 节）。Windows 的行为与测试不变。

## 2. 页面

四个页面与 Windows 一一对应：登录、连接、线路、账户；布局、文案和状态颜色以 Windows 第 4 轮设计为准。并排对照图（左起 macOS、Windows、Linux）：

- 浅色：`docs/images/linux-ui-compare-light.png`
- 深色：`docs/images/linux-ui-compare-dark.png`

Linux 特有的内容：

- **后台服务卡片**（登录页顶部，账户页“后台服务”一节）：显示守护进程的状态和唯一能帮上忙的一步。未安装 → 去官网下载；未运行 → 显示启动命令和“复制命令”按钮（应用不能自己启动系统服务）；当前用户无权使用 → 说明需要桌面会话或加入 `asterlink` 用户组；另一位用户正在使用 → 等对方退出后“重新检测”；版本不一致 → 重新打开应用；其他 → 稍后重试。卡片里不出现版本号、错误码或异常文本。
- **没有系统密钥环**：“记住密码”不可选，下方说明原因（第 3 节）。
- **本机已通过命令行登录**：登录页提示“在这里登录会替换命令行的登录”，并且启动时不自动登录。附着到命令行会话属于第 7 轮。
- **没有托盘**：账户页的说明改为“关闭窗口即退出 AsterLink；如果正在连接，会先请你确认并断开连接”。

设计预览（`AsterLink --preview 目录`）不需要显示器，用界面框架的无头渲染画出 31 个场景，每个场景浅色和深色各一张，连接、线路、账户三个页面另有 200% 缩放，共 68 张；同时写出每张图上用户能看到或听到的全部文字（`texts.json`）和被截断的单行文字（`index.json`）。CI 用它们检查场景齐全、关键文字在场、文案规则和截断（第 6 节）。

深浅色默认跟随系统：界面框架读取 xdg-desktop-portal 的 color-scheme，读取不到时为浅色；账户页可以固定为浅色或深色，选择保存在偏好文件中。

## 3. 凭据与本地文件

- 密码只通过 freedesktop Secret Service 保存（GNOME 密钥环、KWallet、KeePassXC 都实现了它），使用加密会话（dh-ietf1024-sha256-aes128-cbc-pkcs7），存入 `default` 别名的集合。条目带两个属性：应用标识 `vip.asterlink.desktop` 和账户（API 地址加小写邮箱），因此不同后端、不同账户互不覆盖。
- 启动时探测会话总线上是否有 Secret Service。没有时“记住密码”被禁用并写明原因，**不会改用文件保存**；此后读取一律视为“没有记住的密码”，保存直接报告失败，不会每次登录都弹出警告。
- 密钥环被锁定时，按桌面环境的方式请用户解锁一次；用户拒绝时视为未保存，登录本身不受影响。
- 磁盘上只有 `$XDG_CONFIG_HOME/asterlink/`（未设置时为 `~/.config/asterlink/`，目录权限 0700）下的偏好：上次的邮箱、主题、是否已提示过“窗口已在后台运行”。没有密码，也没有令牌（令牌只在守护进程里）。
- 已知限制：与 Windows 相同，读写密钥环的调用是同步的，桌面弹出解锁对话框时窗口会等待用户操作完毕。

## 4. 守护进程与会话

- 启动时先用一次短连接检查守护进程（握手后立即关闭，不持有会话），状态决定后台服务卡片的内容；就绪后才开始正常启动流程。
- 若握手结果显示另一位用户（不同 uid）持有会话，显示“另一位用户正在使用”；若是同一用户通过命令行持有的常驻会话，显示命令行提示并且不自动登录。
- 连接被拒时的映射：套接字不存在 → 未安装或未运行（看守护进程程序是否存在）；权限不足（套接字被拒或守护进程拒绝）→ 无权使用；不是已安装的程序 → 请从应用菜单打开；版本不一致 → 已更新。
- 登录请求里的 API 地址、发布渠道、设备 ID 和应用版本必须与守护进程一致，否则守护进程拒绝；应用的这些值来自构建时嵌入的参数文件（与 Windows 和 macOS 相同的严格解析）和 `apps/linux/VERSION`。

## 5. 托盘与关闭窗口

- 托盘宿主是否存在，看会话总线上是否有 StatusNotifierWatcher 并且已注册宿主（GNOME 需要 AppIndicator 扩展，KDE Plasma 和 XFCE 自带）。
- 有托盘时：关闭窗口只是隐藏，连接不中断；第一次隐藏时发一条桌面通知说明去哪里找回窗口（只发一次）。托盘菜单为：状态（不可点）、显示窗口、连接或断开、退出；图标随空闲、在线、出错三种状态变化，提示文字包含当前线路。“退出”先断开并结清，再结束会话和程序。
- 没有托盘时：关闭窗口即退出；如果正在连接，先确认“退出将断开连接。确定退出 AsterLink 吗？”，取消则什么也不变。不会出现“窗口关了、进程还在、却找不回来”的情况。
- 不提供开机自启动应用。单实例、桌面注销、附着命令行会话、输入法与 HiDPI 实测属于第 7 轮。

## 6. 构建与发布形态

- .NET 10，Avalonia 12.1.6，D-Bus 库 Tmds.DBus.Protocol 0.94.1（与界面框架自身使用的版本相同）。三个项目都有 `packages.lock.json`，CI 以锁定模式还原；版本同时登记在 `apps/linux/toolchain.lock.json`，foundation 套件比对。
- 警告即错误；不生成调试文件、不带源码链接、路径映射为 `/src/`，与 Windows 第 5 轮的发布清理规则一致。
- 发布形态为自包含单文件（linux-x64、linux-arm64），不裁剪。启用了不变全球化（不依赖 libicu）：日期和数字统一按不变区域格式化，相关测试在该模式下通过后才打开。
- 界面框架的构建统计任务被替换为空任务（`apps/linux/Directory.Build.targets`），CI 另外设置了它的退出变量；构建过程不向外发送任何信息。
- 不打包字体：字体链依次为 Noto Sans CJK SC 等常见中文字体，安装包以弱依赖推荐 Noto CJK（第 7 轮加入包内）。

## 7. 验证方式与边界

`linux.yml` 的 `gui` 任务分两步：

1. `--suite gui`（runner 本身，不需要 root）：锁定还原与 Release 构建；Linux 单元测试和 Shared 的测试在 Linux 上运行（L6-01）；设计预览全部场景、关键文字、文案规则、无截断（L6-02）；真实窗口在 Xvfb 上启动两次，一次会话总线上没有 Secret Service、一次运行 gnome-keyring，分别检查“记住密码”不可用（带原因）和可用；用应用自己的加密会话向 gnome-keyring 存取并由 `secret-tool` 读回；临时主目录里找不到该次使用的密钥环口令（L6-03）；品牌资产和文案守卫覆盖 Linux（L6-04）；最后发布供下一步使用的测试版窗口。
2. `--suite gui-container`（一次性 systemd 容器，真实后端与测试节点）：把测试版窗口安装到 `/usr/lib/asterlink/gui/AsterLink`，以 `asterlink` 组成员 alice 的身份在 Xvfb 上运行，**只通过无障碍接口（AT-SPI）操作**，与读屏软件看到的一样（每个控件的 AutomationId、动作和文字）：后台服务就绪 → 登录 → 选线 → 连接 → 经测试节点产生真实流量 → 断开，后端账本与守护进程计数完全一致并按线路倍率计费；第一次会话带“桌面面板替身”（StatusNotifierWatcher 和通知服务），检查托盘菜单、关窗驻留与一次性通知、从托盘显示窗口和退出；第二次会话没有面板，检查关窗先确认、取消不影响连接、确认后断开并退出。全程扫描所有进程的参数和环境，结束后扫描用户目录、`/tmp`、`/run/user`、`/dev/shm`：密码不出现，令牌形状的字符串都不是服务器签发过的令牌（L6-05、L6-03）。

替代测试证明不了的：真实桌面环境的托盘外观与交互（GNOME 扩展、KDE、XFCE）、Wayland 下的窗口行为、KWallet 与 KeePassXC 的 Secret Service 兼容性、中文输入法、HiDPI 实机效果——列入 R-08、R-09。
