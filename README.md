# AsterLink · VPN 账户、节点管理与 macOS 开发闭环

Next.js + Mantine 前端、Go + Gin + GORM API、PostgreSQL，以及基于 Mihomo TUN 的原生 macOS 托管客户端。前后端分别使用自己的 `.env`。

**当前是可验证的开发闭环，不是可直接收费运营的成品。** 已接通管理员节点 YAML、套餐过滤、真实内核累计流量与逐节点倍率结算；账本仍属于 `client_reported`，没有节点侧独立计量/可撤销的每用户代理凭据。托管 macOS 连接当前使用回环 mixed 监听和系统代理，不是全设备 TUN。生产模式拒绝启用这种代理下发方式，避免把开发账本误当成商业强制计费。

## 已实现的主链路

管理员通过 `/login` 登录，进入 `/admin/nodes`：导入、读取、修改节点 YAML，配置启停、地区、普通/专线、倍率和允许套餐。普通用户不能调用管理员 API。节点密码使用独立 32 字节密钥进行 AES-GCM 加密，配置写入与无密码审计记录同事务完成；更新使用版本号避免管理员并发覆盖。

macOS 客户端先登录自己的网站账户，再由后端检查有效期、测试/付费权益、设备上限和额度。普通界面只显示可选节点与账户信息；节点密钥由 Core 使用，默认不提供 YAML 编辑/导出。**不展示 YAML 不等于无法从用户自己控制的设备中提取密钥。**

连接前必须获得已确认的授权，之后按累计上下行计数上报。重复批次幂等；切换线路/倍率时先结清旧段，再绑定新版本。断网、会话拒绝、额度耗尽、过期、配置变化等情况停止官方客户端连接。默认每 60 秒上报、授权租约 90 秒；这不是服务器端瞬时断开保证。

macOS 可选择在钥匙串记住密码，按 API 地址隔离、不使用明文偏好文件或 iCloud 同步。重开只预填密码，仍需重新登录；关闭应用撤销当前会话，显式退出登录清除保存项。钥匙串不可用时不降级为明文存储。其他平台尚未实现这一记忆功能。

## 支付、账号设置与管理后台

- **支付**：网站结算弹窗支持微信支付与支付宝（支付网关接入见 `支付接入技术文档.md`），可选优惠码；价格只在服务端计算，浏览器不能指定金额。回调没有签名，所以只有来自 `PAYMENT_NOTIFY_ALLOWED_IPS` 白名单且实付不少于应付的回调才会自动开通，其余进入“待人工核对”。测试价由 `.env` 的 `PAYMENT_TEST_PRICE_*` 控制，只对名单内账户生效。
- **套餐商店与年付**：管理员在 `/admin/console/plans`（“套餐管理”）新增、编辑、下架、软删除套餐，定义名称、月付价格、线路类型（普通 / 专线）、同时在线设备额度、有效天数、流量、描述、内部备注、排序和推荐标记；每个套餐可开启年付，年付价 = 月价 × 12 × 折扣 ÷ 100 向下取整（默认 9 折，全局折扣和单个套餐折扣都可在后台调整，50–100 的整数）。`/plans` 默认显示月付，可切换到年付（`?cycle=yearly`），折扣徽标、横幅、划线原价和立省金额醒目标出；年付与月付是同一套餐的两个付费周期，续费时 APP 会话不变。**年付流量按 30 天周期刷新**：从开通（付款）时刻起每 30 天，本周期额度重置为该套餐的月流量，不论上个周期是否用完、余量不累计；周期内用完则拒绝连接，直到下次刷新（APP 与节点侧都按刷新后的余额判断，刷新本身不会让客户端掉线）。订单保存周期、原价和权益快照，之后改套餐不影响已付款订单。设备额度的生效值是 min(套餐设备数, `CLIENT_MAX_ONLINE_DEVICES`)。发布顺序、回滚（先停用有周期范围的优惠码）和实测项 U-10 … U-12 见 [docs/payment-operations.md](docs/payment-operations.md) 第七节。
- **有效期内升级（补差价）**：订阅有效期内可以在 `/plans` 升级到更高的套餐（月付价格更高，且流量、设备数、专线权限都不降低），到期日不变，只为剩余天数补差价：应付 = max(新套餐剩余天数的标价 − 本周期实付金额中尚未消耗的部分, 最低补差)，收费天数向上取整、抵扣天数向下取整，金额都向商家有利的方向取整，不能用优惠码；新增流量按日流量差 × 剩余天数发放，剩余流量保留。降级和“平级”更换在有效期内不可购买、不退差价，提示到期后再买。后台“套餐管理”可关闭升级或修改最低补差（默认 1.00 元），订单详情有升级明细。升级后已登录的 APP 会断开一次并提示“套餐已变更，请重新登录”，APP 无需更新。规则、算法与算例、人工审核处理、回滚、实测清单（U-41 … U-46）和安全审查结论见 [docs/payment-operations.md](docs/payment-operations.md) 第十一、十二节。
- **推荐有礼**：每位用户有一个 8 位推荐码（首次打开 `/referral` 时生成），`/register` 可选填推荐码或打开邀请链接 `/register?ref=…`；无效的推荐码不报错、静默不生效。被推荐人第一次真实付款后，推荐人在有有效套餐的前提下获得等额流量（1 元 = 1 GiB，只认首单，奖励异步发放，年付订阅的奖励不会被 30 天刷新清零）。`/referral` 和总览摘要卡显示推荐码、脱敏的推荐记录和累计奖励，后台用户详情只读展示推荐关系。发布顺序、排查、回滚、实测清单（U-13 … U-16）和安全审查结论见 [docs/payment-operations.md](docs/payment-operations.md) 第九、十节，配置见 `backend/DEPLOYMENT.md`。
- **工单**：登录后左侧栏“我的工单”（`/tickets`）可以按 5 个分类（连接与节点、账号与登录、套餐订单与支付、客户端下载与安装、其他）提交问题，选填使用的设备和关联订单，在同一页面查看“客服”回复、继续补充或自行关闭；有新回复时侧边栏显示未读角标。管理后台“工单”标签（`/admin/console/tickets`）按等待时长排列待处理工单，15 秒内自动出现新工单和用户新回复，可逐条回复，也可以不回复直接关闭（可选关闭说明）。每张工单从提交起保留 30 天，到期后两端立即不可见并被自动物理删除，不可恢复。开关 `TICKETS_ENABLED`（默认开启）；处理流程、排查、发布顺序、回滚、实测清单（U-36 … U-40）和安全审查结论见 [docs/ticket-operations.md](docs/ticket-operations.md)。
- **操作提示**：网站上的操作结果（登录、退出、保存、复制、发送、删除等）以顶部居中的轻提示显示，几秒后自动消失；表单和请求错误仍显示在原位置，后台刷新不提示。何时用、怎么写、如何新增见 [docs/web-messages.md](docs/web-messages.md)。
- **账号设置**：登录后的 `/account` 可改密码、删除账号（两阶段，物理清除全部关联数据，只保留不含用户标识的回调流水）、查看最近登录。
- **管理后台**：`/admin/console/…` 独立于节点管理，覆盖用户、订单与支付、工单、登录记录（含 IP 归属地）、优惠码、公告（逐条强制确认）与只读的模拟登录。
- **上线与运维**：发布顺序、Nginx 回调路径、真实付款实测清单（U-01 … U-09）、排查指引、回滚和安全审查结论见 [docs/payment-operations.md](docs/payment-operations.md)；后端命令见 [backend/DEPLOYMENT.md](backend/DEPLOYMENT.md)。开发方的所有支付验证都针对按文档写成的本地模拟网关，**真实网关的结论只能由部署后的实测得出**。

## 本机开发

需要项目所固定的 Go、Flutter/Dart、Rust/Xcode，以及 Node.js 22+ 和 PostgreSQL 工具。CI 版本见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)。本机 SDK 入口使用 `scripts/flclash-env.sh`，Node/nvm 入口使用 `scripts/node.sh`。

先从 `backend/.env.example` 与 `frontend/.env.example` 配置各自真实 `.env`，权限设为 `0600`；真实凭据、日志、备份和测试证据均不提交 Git。首次启用开发节点目录，需要：

```dotenv
# backend/.env —— 仅开发环境
APP_ENV=development
AUTO_MIGRATE=false
CLIENT_NODE_CATALOG_ENABLED=true
CLIENT_ALLOW_TEST_ENTITLEMENTS=true
TEST_PURCHASE_ENABLED=true
NODE_ENCRYPTION_KEY=<openssl rand -base64 32 生成，保管并备份，不能随意替换>
```

`CLIENT_ALLOW_TEST_ENTITLEMENTS` 与 `TEST_PURCHASE_ENABLED` 必须同时开启才允许测试套餐客户端联调。轻量套餐没有专线权益；应使用普通线路测试，或用另一个具有专线权益的测试账户，不应绕过套餐检查。

```bash
# 项目根目录：先仅检查准备操作，再显式执行。
# pg_dump 主版本不能低于服务器；macOS 已安装的 libpq 18 可只对本终端启用。
export PATH="/opt/homebrew/opt/libpq/bin:/opt/homebrew/bin:$PATH"
python3 scripts/prepare-dev.py --admin-email admin@vpn.example.invalid
python3 scripts/prepare-dev.py --admin-email admin@vpn.example.invalid --apply
```

准备脚本仅支持 `APP_ENV=development`：先备份当前 schema 和 `.env`，再开启开发开关、显式迁移并创建独立管理员。不会覆盖现有账户、套餐或节点；重复邮箱拒绝创建。管理员随机密码仅写入 `.runtime/development-bootstrap-*/administrator.json`（0600）。脚本失败后检查同目录和数据库状态，不要盲目重跑。**不自动导入示例公网节点。**

也可单独执行控制台操作：

```bash
cd backend
# 只读诊断：不迁移、不写用户、不消耗额度。
go run ./cmd/doctor -email test@test.com
# 先备份，再显式迁移。
go run ./cmd/api -migrate
# 显式授权已有独立管理员账户，保留密码；不要误用普通客户邮箱。
go run ./cmd/api -grant-admin admin@vpn.example.invalid
```

启动本机前后端：

```bash
# 项目根目录，确保 Go 在 PATH 中且 3000/8080 没有其他服务占用。
bash scripts/dev.sh
```

浏览器统一使用 `http://localhost:3000`。所有浏览器 API 请求发往同源 `/api/v1`，Next.js 服务端再按 `frontend/.env` 的 `API_INTERNAL_URL` 转发到 Go。不要混用 localhost 与 127.0.0.1 的 Cookie。浏览器不读取内部后端地址或任何数据库/代理密钥。

构建原生 macOS 开发包（SwiftUI App + Swift 特权 Helper + Go Core，弃用 FlClash/Flutter；当前为阶段 1，仅有特权服务与内核握手骨架，尚无登录/连接界面）：

```bash
cp apps/macos/.env.example apps/macos/.env   # 仅公开构建参数：APP_ENV / API_BASE_URL / WEBSITE_BASE_URL
python3 scripts/test-native-macos.py --suite unit     # Go / Swift / 环境契约，不改系统网络
python3 scripts/test-native-macos.py --suite bundle   # 构建 Debug 包 + Helper→Core 握手 + 篡改拒绝
python3 scripts/build-native-macos.py --configuration Debug
```

构建参数在构建时严格校验并写入签名后的 bundle，之后改 `.env` 不影响已安装的 App；正式入口必须 HTTPS。`--suite tun` 会改动本机路由/DNS，必须在受控测试机上显式授权后运行，见 [handoff_app.md](handoff_app.md) 与 [docs/macos-tun-poc.md](docs/macos-tun-poc.md)。以上是开发包，不代表 Apple Developer 签名、公证或 App Store 发布完成。

## Linux 客户端

Linux 版只有一套代码，覆盖各发行版，也同时覆盖服务器和桌面（handoff_linux.md，8 轮已完成）：

- `asterlinkd`：Go 守护进程，在进程内嵌入共用的 Core，由 systemd 以 root 运行，能力受限。它是会话、计量、租约和 TUN 的唯一所有者，本机控制通道是 `/run/asterlink/control.sock`。
- `asterlink`：Go 命令行，供服务器和终端使用，带 `--json` 输出和稳定的退出码。
- `AsterLink`：Avalonia 桌面应用，直接复用 Windows 的 `AsterLink.Shared`。

三个程序装在同一个包里，桌面应用的运行库是推荐依赖。一份 nfpm 描述生成 deb 和 rpm（x64、arm64），另有 tar.gz（附 `install.sh`）。计费沿用 Core：客户端上报、60 秒节奏、尾账、租约，Linux 没有自己的计费逻辑。

| 文档 | 内容 |
| --- | --- |
| [docs/linux-tun-design.md](docs/linux-tun-design.md) | 网络层：TUN、路由、三种 DNS 机制、入站保护、防火墙放行、恢复记录 |
| [docs/linux-daemon.md](docs/linux-daemon.md) | 守护进程：systemd 单元与加固、对端判定（polkit / `asterlink` 用户组）、所有权、休眠 |
| [docs/linux-cli.md](docs/linux-cli.md) | 命令行：命令、退出码、记住账号与开机自动连接 |
| [docs/linux-ui.md](docs/linux-ui.md) | 桌面应用：页面、密钥环、托盘、单实例、升级提示 |
| [docs/linux-release.md](docs/linux-release.md) | 打包、签名、发布审计、下载后台录入与网站上线 |

网站的 `/download` 有 Linux 卡片：上架后显示按钮、SHA-256，以及给服务器复制的下载命令，命令使用本站的稳定地址 `/download/get/linux/<架构>/<格式>`。使用教程在 `/guide/linux`，分桌面和服务器两部分。

```bash
python3 scripts/test-native-linux.py --suite foundation --suite core   # 锁文件与参数契约、Go 单测与两种架构的交叉编译
```

需要 root、网络命名空间、systemd 或 Xvfb 的套件（netsim、dns、systemd、cli、package、package-matrix、gui、soak）只在 Linux CI（`.github/workflows/linux.yml`）的一次性 runner 和容器里运行，不要在开发机上运行。正式出包的命令和签名密钥的传入方式见 [docs/linux-release.md](docs/linux-release.md) 第 5 节。**目前没有真机验证**：所有“实机”项都记为 BLOCKED，补测清单是 handoff_linux.md 第 13 节的 R-01 … R-10。

## 管理节点和计费

节点 YAML 只接受 `proxies:` 下的自包含节点，支持受限 Shadowsocks AEAD、HTTP、SOCKS5；不接受 providers、脚本或任意完整 Clash 控制配置。密码在管理员的授权读取中可见，不出现在列表、普通账户 API 或审计记录里。

倍率保存为整数千分比：`500` 表示 0.5×，`1000` 表示 1×。`used_units` 为 1/1000 字节单位：

```text
本段扣量 units = (累计上传增量 + 累计下载增量) × 会话绑定的 rate_permille
可显示的剩余额度 bytes = floor((套餐总量 bytes × 1000 - used_units) / 1000)
```

管理员保存立即更新数据库，客户端下次同步检查版本；**不是 WebSocket 即时推送或节点侧立刻撤销。** 更新生效时旧连接停止，客户端刷新配置并由用户明确重新连接。详细行为与边界见 [节点与计量说明](docs/admin-node-metering.md)。

## 验证

根目录 CI 执行 Go/PostgreSQL 竞态回归、Next.js 构建与同源代理安全测试、真实浏览器节点管理到 Mihomo 计费验收、原生 Core/IPC/共享策略测试，以及 macOS App+Helper+Core 打包与签名校验。

```bash
# 私有临时 PostgreSQL，自动清理，不读取开发 .env。
python3 scripts/test-native.py

# 隔离浏览器 → 管理员 → 数据库目录 → 实际 Mihomo TCP → 两种倍率。
bash scripts/node.sh python3 scripts/test-node-catalog.py --output artifacts/catalog-new-run

# 前端检查；本机可设置 PLAYWRIGHT_CHROME_PATH 指向已有 Chrome。
bash scripts/node.sh npm --prefix frontend run lint
bash scripts/node.sh npm --prefix frontend run build -- --webpack
bash scripts/node.sh npm --prefix frontend run typecheck
bash scripts/node.sh npm --prefix frontend run test:api-proxy

# 只读部署诊断不意味着真实公网节点已经可用。
(cd backend && go run ./cmd/doctor -email test@test.com)
```

测试使用私有数据库/临时浏览器用户目录和本地可控代理，不读取日常 Chrome 资料。macOS App 三阶段验收脚本为 `scripts/test-macos-managed.py`，它隔离文件、钥匙串测试项与系统代理命令。验收日志和截图保留在 `artifacts/`，不得将其当作真实公网节点、全设备 TUN、正式支付或线上 TLS 的验收证据。历史阶段记录见 `docs/verification.md`；本次完整结果以 PR 和 CI 的实际状态为准。

本轮本机验收记录见 [开发闭环验收](docs/development-acceptance.md)。GitHub CI 状态应以该 PR 的实时 Checks 为准，不能用本机结果替代。

## 正式商业上线前仍必须完成

节点侧的独立计量、每用户认证与可撤销凭据、到期/超额即时限额执行；macOS TUN/特权服务及 DNS/IPv6/UDP 泄漏、休眠/网络切换/崩溃测试；真实网关的付款实测（见 docs/payment-operations.md）、退款与纠纷流程；邮箱验证、找回密码和管理员 MFA；数据库验证 TLS、密钥轮换、监控告警、备份恢复和高可用；签名、公证和其他平台逐一验收。

内嵌的 Mihomo（`native/third_party/Clash.Meta` 子模块，GPL-3.0，见其 LICENSE）及其依赖的许可证必须逐一审查；收费不等于可以忽略分发时的源码和许可证义务。不要承诺向付费用户提供无法兑现的带宽、专线质量或隐私保障。

**已在聊天中披露的数据库和代理凭据应轮换。** 当前开发数据库如仍使用 `sslmode=disable`，其公网链路未加密；提高超时不能替代 TLS、网络隔离和访问控制。
