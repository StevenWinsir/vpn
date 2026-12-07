# Linux 安装包与发布（handoff_linux.md 第 5 轮，第 7 轮加入桌面应用）

本文说明 Linux 服务器 / 命令行版的三种安装包（.deb、.rpm、.tar.gz）怎样生成、装到哪里、安装 / 升级 / 卸载时做什么，以及发布前的审计和私有目录。守护进程见 `docs/linux-daemon.md`，命令行见 `docs/linux-cli.md`。验收证据见 handoff_linux.md 第 14 节第 5 轮记录。

没有真机（handoff_linux.md 第 0 节）。下文“已验证”指 CI 替代测试：每个发行版一台以 systemd 为 PID 1 的一次性特权容器（`--suite package-matrix`），以及安装包对接真实后端的浸泡（`--suite soak-container`）。

## 1. 代码位置

| 文件 | 内容 |
| --- | --- |
| `apps/linux/VERSION` | 发布版本号（D11：第一版 1.0.0） |
| `apps/linux/packaging/nfpm.yaml` | 唯一的包描述：deb、rpm 由它生成，tar.gz 用它的文件清单。`${...}` 由打包脚本填入 |
| `apps/linux/packaging/scripts/` | 三种格式共用的维护脚本：`postinstall.sh`、`preremove.sh`、`postremove.sh` |
| `apps/linux/packaging/tar/` | tar.gz 附带的 `install.sh`、`uninstall.sh`、`README.txt`（`@...@` 字段打包时填入） |
| `apps/linux/packaging/sysusers/asterlink.conf` | 用户组 `asterlink` 的 sysusers 声明 |
| `apps/linux/packaging/desktop/`、`icons/hicolor/` | 桌面应用的菜单项和图标（第 7 轮） |
| `scripts/package-native-linux.py` | 发布脚本：构建两个架构的 Go 程序并发布桌面应用（`scripts/linux_native.py` 的 `publish_gui`：先以锁定模式还原、不带运行时标识，再按架构发布自包含单文件，不输出调试文件；只把三个公开参数写进程序）、生成六个包、签名 rpm、写私有目录、审计 |
| `scripts/release_scrub.py` | 审计：能打开 .deb（ar）、.rpm（签名头、头部、xz/gzip cpio）和 .tar.gz，只用 Python 标准库 |
| `scripts/linux/package_suite.py` | 发行版矩阵（L5-01、L5-03） |
| `scripts/linux/soak_linux.py` | 安装包浸泡（L5-04） |
| `scripts/test-native-linux.py --suite package` | 发布脚本的端到端检查与独立复审（L5-02） |

打包工具是 nfpm 2.49.0，版本和四个下载（linux / darwin × amd64 / arm64）的 sha256 锁在 `apps/linux/toolchain.lock.json`，脚本下载后先核对哈希再用，缓存在 `artifacts/tools/`。

## 2. 安装后的文件

| 路径 | 权限 | 说明 |
| --- | --- | --- |
| `/usr/libexec/asterlink/asterlinkd` | 0755 | 守护进程（SELinux 标签 `bin_t`，见第 3 轮更正） |
| `/usr/bin/asterlink` | 0755 | 命令行 |
| `/usr/lib/systemd/system/asterlinkd.service` | 0644 | systemd 单元 |
| `/usr/share/polkit-1/actions/vip.asterlink.daemon.policy` | 0644 | polkit 策略（桌面会话本地用户） |
| `/usr/lib/NetworkManager/conf.d/90-asterlink.conf` | 0644 | 告诉 NetworkManager 不接管 `asterlink*` 网卡 |
| `/usr/lib/systemd/network/10-asterlink.network` | 0644 | 告诉 systemd-networkd 同样不接管 |
| `/usr/lib/sysusers.d/asterlink.conf` | 0644 | 用户组 `asterlink` |
| `/usr/lib/asterlink/gui/AsterLink` | 0755 | 桌面应用（第 7 轮；守护进程只认这个路径的程序为桌面应用） |
| `/usr/share/applications/vip.asterlink.AsterLink.desktop` | 0644 | 应用菜单项（第 7 轮） |
| `/usr/share/icons/hicolor/<16…512>x<…>/apps/asterlink.png`、`scalable/apps/asterlink.svg` | 0644 | 图标：9 个尺寸的 PNG 和 SVG（第 7 轮，来自品牌流水线） |

- 系统集成文件全部放在 `/usr/lib`（发行版目录），不放 `/etc`：管理员在 `/etc` 下的同名文件优先，卸载时也不会碰到管理员自己的配置。计划原写的 NM 片段位置随之改到 `/usr/lib/NetworkManager/conf.d/`。
- 用户组 `asterlink` 安装时创建，不把任何用户加进去；通过 SSH 使用的非 root 用户需要 `sudo usermod -aG asterlink 用户名`（README 和指南说明）。
- 设备 ID 不由安装脚本生成，守护进程第一次启动时在 `/var/lib/asterlink` 下创建（第 3 轮）。
- tar.gz 安装另外把 `uninstall.sh` 和两个卸载用维护脚本复制到 `/usr/libexec/asterlink/`。
- 第 7 轮把桌面应用放进同一个包（D6）：程序、菜单项和图标共 12 个文件，一共 19 个文件。安装和卸载时维护脚本刷新菜单和图标缓存（`update-desktop-database`、`gtk-update-icon-cache`，没有这些工具的服务器上跳过）。

## 3. 三种包

| | .deb | .rpm | .tar.gz |
| --- | --- | --- | --- |
| 文件名 | `AsterLink-<版本>-linux-<x64\|arm64>.deb` | 同名 `.rpm` | 同名 `.tar.gz` |
| 适用 | Ubuntu 22.04/24.04、Debian 12/13 | Rocky / AlmaLinux 8、9，Fedora，openSUSE Leap 16 | 其他使用 systemd 的发行版 |
| 依赖 | `systemd (>= 239)` | `systemd >= 239` | 安装脚本检查 |
| 推荐（第 7 轮） | `libx11-6, libice6, libsm6, libxrandr2, libxi6, libxcursor1, libxext6, libxfixes3, libfontconfig1, fonts-noto-cjk \| fonts-wqy-microhei, xdg-utils` | `libX11, libICE, libSM, libXrandr, libXi, libXcursor, libXext, libXfixes, fontconfig`、Noto CJK 字体（富依赖，按发行版的包名依次尝试）、`xdg-utils` | 不安装依赖 |
| 压缩 | xz | xz | gzip |
| 签名 | 不签（D8，靠 https 和 SHA-256） | GPG（第 5 节） | 不签 |

- Go 二进制是静态的，不依赖系统库，所以唯一的硬依赖是 systemd。桌面应用需要的 X11 客户端库（其中 libXrandr 决定能否按屏幕缩放：缺了它界面框架只认一块缩放为 1 的屏幕，HiDPI 不生效）、fontconfig、中文字体和打开网页的工具只是推荐依赖（第 7 轮）：桌面上默认安装时一并装上，服务器用 `--no-install-recommends` / `install_weak_deps=False` / `--no-recommends` 安装时仍然只多出 asterlink 本身（L5-03）。桌面应用是自包含 .NET 程序，不依赖系统的 .NET 或 libicu。
- 三种包里的 19 个文件逐字节相同、权限相同（`--suite package` 的 `package.same_content_*` 检查）。
- 包的元数据：维护者、供应商、打包者都是 `AsterLink`（不写邮箱，见第 9 节的待确认事项）；许可证字段（D10）为 `Copyright AsterLink, see https://www.asterlink.vip/terms`；rpm 的构建主机写 `asterlink`，不暴露构建机名；描述和摘要是中文：“AsterLink 客户端（后台服务、命令行与桌面应用）”，说明桌面从应用菜单打开、服务器用命令行，并说明图形库和中文字体是推荐依赖。
- 可重复构建：文件时间取源码提交时间（或 `SOURCE_DATE_EPOCH`），tar.gz 的属主是 root、gzip 头时间为 0。

## 4. 维护脚本做什么

一套脚本服务三种格式。deb 传动作名（`configure`、`remove`、`purge`、`upgrade`……），rpm 传计数（`$1` 为 0、1、2 及以上），tar 的 install.sh / uninstall.sh 模仿 deb 的写法调用。任何一步失败都不让包管理器的事务失败：脚本报告问题（中文），包保持安装状态，`asterlink diagnose` 说明缺什么。

| 时机 | 做什么 |
| --- | --- |
| 首次安装 | 创建用户组（systemd-sysusers，没有时用 groupadd）；daemon-reload；NetworkManager / networkd 在运行时让它们重读配置；`enable` 并 `start` asterlinkd。不登录、不连接 |
| 升级 | daemon-reload；`try-restart`：服务原来在运行就重启，开启了 D3（记住账号 + 开机自动连接）的机器会自己登录一次并恢复连接 |
| 卸载（remove） | `disable --now` 停止服务；运行 `asterlinkd --recover-network` 把网络还原到连接之前；文件由包管理器删除；daemon-reload、reset-failed，网络管理器重读配置。**保留** `/var/lib/asterlink`（设备 ID、记住的账号） |
| 清除（purge） | 在卸载之后再删除 `/var/lib/asterlink` 和用户组 `asterlink` |
| 没有运行中的 systemd（镜像构建、chroot） | 只 `enable`，下次开机启动 |

各格式的差别：

- **deb**：`apt remove` 保留数据，`apt purge` 清除。卸载后再安装时 dpkg 仍会把旧版本号传给 postinst，脚本靠卸载时留下的标记 `/var/lib/asterlink/.package-removed` 认出这是一次新的安装（服务已被 disable），因此会重新启用并启动。
- **rpm**：rpm 没有 purge 这一步，`dnf remove` / `zypper remove` / `rpm -e` **同时删除数据和用户组**（等同 deb 的 purge）。这是与计划正文“卸载保留数据”唯一的格式差别，第 9.2 节已更正。
- **tar.gz**：`uninstall.sh` 保留数据，`uninstall.sh --purge` 清除，与 deb 相同。

各用户自己的偏好和密钥环（第 6 轮 GUI 之后才有）卸载脚本清不到，与 Windows 卸载的边界相同，在指南中说明。

## 5. rpm 签名

| `--rpm-signing` | 用途 | 密钥从哪里来 |
| --- | --- | --- |
| `none` | 本地快速试打 | 不签 |
| `test` | CI 与矩阵：验证签名流程，`rpm -K` 在导入公钥前失败、导入后通过 | 在临时 GNUPGHOME 里生成 RSA 3072 一次性密钥（2 天有效），用完即删 |
| `key` | 正式发布 | 环境变量 `ASTERLINK_RPM_SIGNING_KEY`（私钥文件路径，必须在仓库之外）和 `NFPM_RPM_PASSPHRASE`（口令） |

- 密钥和口令只经环境变量传入，**没有任何命令行选项接受它们**（`package.no_key_on_command_line` 检查），也不进仓库。
- 公钥写进私有目录（`RPM-GPG-KEY-asterlink.asc`，测试密钥为 `RPM-GPG-KEY-asterlink-test.asc`），由运营者发布到网站（U-82）。`release-info.json` 的 `trusted_rpm_signature` 只有 `key` 模式才为 true。
- deb 不签名（D8）：apt 对单独下载的 .deb 不校验签名，用户靠 https 与下载页的 SHA-256 核对。

正式发布的命令（密钥文件和口令事先放进环境变量，不出现在命令里）：

```
python3 scripts/package-native-linux.py --env-file apps/linux/.env --rpm-signing key
```

## 6. 发布目录与私有目录

公开目录（例如 `artifacts/native-linux/release-<运行编号>/`）只有六个包和 `SHA256SUMS`。同级的 `<公开目录名>-private/` 是内部资料，**不得发布**：

| 文件 | 内容 |
| --- | --- |
| `THIRD_PARTY_LICENSES.txt` | 两个 Go 程序链接的全部第三方模块的许可证；第 7 轮起还有桌面应用里的 .NET 运行时和 NuGet 包（Avalonia、SkiaSharp、HarfBuzzSharp、Tmds.DBus 等，许可证和第三方声明取自还原的包） |
| `SOURCE.txt`、源码归档 | 对应源码说明与归档（与 Windows / macOS 同一做法） |
| `dependencies.cdx.json` | CycloneDX 依赖清单 |
| `release-info.json` | 版本、渠道、六个包的哈希和大小、签名模式与指纹、源码提交、未结事项 |
| `download-entry.txt` | 下载后台录入单：六条（x64 / arm64 × deb / rpm / tar.gz），字段与后台表单一致 |
| `RPM-GPG-KEY-*.asc` | rpm 签名公钥 |
| `README-内部资料.txt`、`SHA256SUMS` | 说明与校验 |

脚本最后运行审计（第 7 节），有任何问题就以非零退出。`--internal` 生成开发渠道的演练包；正式包要求 env 文件的 `APP_ENV=release`。`--skip-source-archives` 只用于本地迭代。

## 7. 发布审计

`release_scrub.py` 的 Linux 扩展打开每个包：deb 的 control 文件和维护脚本、rpm 的头部（摘要、描述、许可证、维护脚本、文件名）、三种包里的每个文件，按 linux 基线扫描引擎和组件名、许可证文本、源码说明、构建路径。Go 二进制内残留的包路径按 D16 记入基线（只有 asterlinkd 有）。桌面应用内嵌与 Windows 相同的 AsterLink.Shared.dll，其中 IPC 字段名 `MihomoRevision` 按 Windows 的同一决定记入基线（只允许 `mihomo` / `Mihomo`）；.NET 运行时自身的 `Xslt_ScriptAndExtensionClash` 不是引擎残留，按词首规则不计。私有专属的文件名（许可证、SBOM、录入单……）出现在公开目录或任何包里都算泄漏。`--self-test` 在三种包里各埋一次泄漏，审计必须全部发现。

`scripts/test-app-copy.py` 另外检查 nfpm.yaml 的中文描述和元数据、维护脚本与 tar 脚本的提示（必须是中文）和 README。

## 8. tar.gz

解压后的文件夹：`files/`（与 deb、rpm 相同的 19 个文件）、`scripts/`（维护脚本）、`install.sh`、`uninstall.sh`、`README.txt`。

`sudo ./install.sh` 依次检查，任何一项不满足就用中文说明原因并退出 1，不改动系统：

1. 以 root 运行；文件夹完整；机器类型与包一致（x86_64 / aarch64）。
2. 不是 WSL；systemd 是正在运行的初始化系统（`/run/systemd/system`），版本不低于 239。
3. Linux 不低于 4.18；`/dev/net/tun` 存在（先尝试 `modprobe tun`）。
4. 本机没有通过 dpkg 或 rpm 装过 asterlink（两种方式混装会让卸载互相破坏）。

然后逐个文件按原权限安装、复制卸载脚本、需要时 `restorecon` 恢复 SELinux 标签，最后以 `configure <旧版本>` 调用同一个 postinstall：再次运行 install.sh 就是升级。

## 9. 上架到网站

第 8 轮起网站的 Linux 卡片和教程 `/guide/linux` 已经就绪，**不需要改网站代码**，录入后台即可（U-83）：

1. 把公开目录里的包上传到公网 https 地址（与其他平台相同，见 [client-downloads.md](client-downloads.md) 第 1 节）。文件名保持 `AsterLink-<版本>-linux-<x64|arm64>.<deb|rpm|tar.gz>` 不变：网站生成的命令按录入单的文件名保存文件，tar.gz 的解压文件夹名也是它。
2. 打开 **管理后台 → 客户端下载 → Linux**，按私有目录里 `download-entry.txt` 的六条逐条“添加”：架构、适用系统（录入单写成“适用系统：Ubuntu / Debian（.deb）”，与表单选项一字不差）、版本号、文件名、SHA-256、文件大小照抄，下载地址填第 1 步的地址，核对后“上架”。只上架其中几条也可以，网站只为上架的条目显示按钮和命令。
3. 约 30 秒后打开 `/download#linux`：按钮按系统分组（Ubuntu / Debian、Fedora / Rocky / AlmaLinux / openSUSE、其他发行版），组内按钮显示架构与大小；按钮下方的“服务器下载命令”每条是 `curl -fL -o <文件名> '<本站>/download/get/linux/<架构>/<格式>'`、`sha256sum -c` 校验和安装命令。在一台能上网的机器上复制一条运行，校验应显示 `OK`。
4. rpm 用正式密钥签名时（第 5 节 `key`），把私有目录里的 `RPM-GPG-KEY-asterlink.asc` 发布到运营者确定的位置（U-82）。网站目前不放公钥链接，教程也不要求导入公钥：用户靠 https 与 SHA-256 核对（与 deb 相同）。需要 `rpm -K` 验证的用户由客服提供公钥。
5. 换版本：编辑同一条目，改版本号、文件名、地址、SHA-256 和大小。命令里的地址 `/download/get/linux/...` 不变，旧的复制命令下载到的就是新版本，但校验行里的哈希是旧的，`sha256sum -c` 会失败，用户需要回下载页重新复制（这是有意的：命令总是和它的哈希一起变）。
6. 下架：关闭“上架”。浏览器打开该地址跳回下载页，命令行下载得到 404 和一行中文说明，不会把网页存成安装包。

网站侧的实现与测试：`frontend/src/lib/downloads.ts`（`systemGroups`、`linuxCommands`）、`frontend/src/components/download-view.tsx`、`frontend/src/lib/guides.ts`（Linux 教程）、浏览器用例 `frontend/tests/linux-release.spec.ts`（按系统分组的按钮；L8-03：用打包脚本的录入单写法生成录入单，后台录入、上架，网站跳转、下载并核对 SHA-256，下架后 404）。

## 10. 待确认与建议

- **维护者联系方式**：包里的维护者只写 `AsterLink`，没有邮箱。deb 规范建议写邮箱；需要时由用户提供一个对外地址后再加。
- **Rocky / AlmaLinux 10**：已发布，镜像可用。本轮矩阵按计划第 3 节覆盖 8 和 9；建议在第 3 节的支持范围里加入 10，届时矩阵加两行即可。
- **Rocky / AlmaLinux 8**：systemd 239 没有 `NetworkNamespacePath=`，CI 不能把守护进程放进测试网络命名空间，所以这两个发行版只验证安装、预检、升级、卸载和清除，不验证开机自动连接（其他发行版验证了）。真机补测 R-05、R-07 覆盖。
