// The content of the "使用教程" page (handoff_guide.md 4 and 5): plain data, no React, so node --test
// can check it. The button names in quotes are the clients' own words (the check table is in
// handoff_guide.md 15). Desktop texts never use the words the clients hide (VPN, engine, protocol …,
// handoff_guide.md D10); the mobile texts may, because the system dialogs say VPN themselves. The
// Linux guide (handoff_linux.md 9.4) has a desktop and a server half; servers are run from a
// terminal, so it shows commands (`…`) and may name DNS and ports, as the command line does.

export type PlatformId = 'windows' | 'macos' | 'android' | 'ios' | 'linux';
export const platformIds: PlatformId[] = ['windows', 'macos', 'android', 'ios', 'linux'];

/** Each platform's own guide address (handoff_seo.md D5); /guide is the overview. */
export const guidePath = (id: PlatformId) => `/guide/${id}` as const;

/** Site paths a guide text may link to. */
export const guideLinkPaths = [
  '/register',
  '/plans',
  '/download',
  '/dashboard',
  '/tickets',
  '/forgot-password',
  '/guide',
  ...platformIds.map(guidePath),
];

export type Highlight = {
  /** The number drawn in the circle; the step text names the same number. */
  n: number;
  /** Percent of the picture: left, top, width, height (0–100). */
  rect: [number, number, number, number];
  shape?: 'circle' | 'box';
  /** Where the number sits: the top-left corner (default) or the top-right one (text on the left). */
  badge?: 'start' | 'end';
};

export type Step = {
  title: string;
  /**
   * Plain text. "**x**" is emphasis, "[x](/path)" a link to a site path in guideLinkPaths, "`x`" a
   * command typed in a terminal. A circled number (①②③) names the highlight with that number on
   * the step's picture.
   */
  body: string;
  /** Key into the picture manifest (guide-images.ts); steps without a picture are text only. */
  shot?: string;
  /** Numbered marks drawn on the picture (handoff_guide.md D7); they need a shot. */
  highlights?: Highlight[];
  /** The step that fetches the installer: the page shows the download button or the support hint. */
  download?: boolean;
  /**
   * A terminal window under the text (Linux): "$ x" is a command to type (with a copy button), "# x"
   * a note on the next command, "…" lines left out, any other line what the terminal prints. What
   * follows an asterlink command is the command line's own output (guide.test.mjs compares it with
   * native/core/internal/linuxcli/testdata/guide-transcript.txt).
   */
  terminal?: string[];
};

export type TerminalLine = { kind: 'command' | 'comment' | 'output' | 'more'; text: string };

/** A step's terminal lines, sorted into what is typed, the notes and what is printed. */
export function parseTerminal(lines: string[]): TerminalLine[] {
  return lines.map((line) => {
    if (line.startsWith('$ ')) return { kind: 'command', text: line.slice(2) };
    if (line.startsWith('# ')) return { kind: 'comment', text: line.slice(2) };
    if (line === '…') return { kind: 'more', text: line };
    return { kind: 'output', text: line };
  });
}

export type Section = {
  id: string;
  title: string;
  steps: Step[];
  note?: { kind: 'tip' | 'warn'; text: string };
};

export type Faq = { q: string; a: string };

export type Platform = {
  id: PlatformId;
  name: string;
  icon: 'windows' | 'apple' | 'android' | 'phone' | 'linux';
  /** One line: the system and chip the client needs. */
  device: string;
  /** Which card of the download page answers for this platform (handoff_download.md 6.4). */
  downloadKey: 'windows' | 'macos' | 'android' | 'ios' | 'linux';
  sections: Section[];
  faq: Faq[];
};

/** The sections every platform has, in order (handoff_guide.md 4.1). */
export const requiredSections = [
  'device',
  'download',
  'authorize',
  'login',
  'lines',
  'connect',
  'usage',
  'background',
  'upgrade',
] as const;

export const beforeYouStart: { title: string; body: string }[] = [
  { title: '注册账号', body: '先在网站[注册](/register)一个账号，记住邮箱和密码。' },
  {
    title: '购买套餐',
    body: '到[套餐与订阅](/plans)选一个套餐。没有有效套餐时，客户端能登录但不能连接。',
  },
  {
    title: '了解设备数量',
    body: '同一账号可同时在线的设备数以套餐为准，在[总览](/dashboard)页可以看到正在使用的设备。',
  },
  { title: '用同一个账号登录', body: '客户端里填写的邮箱和密码，就是你在网站注册时用的那一组。' },
];

const lineExplain =
  '“专线”和“普通线路”是两类线路，购买的套餐决定能用哪些。每条线路都标有“线路倍率”①：倍率 1.5× 表示实际用掉 1 GB，会按 1.5 GB 扣减套餐流量；倍率 1× 就是用多少扣多少。';

const windows: Platform = {
  id: 'windows',
  name: 'Windows',
  icon: 'windows',
  device:
    'Windows 10（2004，版本号 19041）及以上，或 Windows 11；仅支持 64 位 Intel / AMD 电脑（x64）',
  downloadKey: 'windows',
  sections: [
    {
      id: 'device',
      title: '适用设备',
      steps: [
        {
          title: '确认电脑满足要求',
          body: '需要 Windows 10 2004 及以上版本，或 Windows 11，并且是 64 位 Intel / AMD 电脑。暂不支持 ARM 版 Windows。查看方法：打开“设置”，进入“系统”，再点“系统信息”。',
        },
      ],
    },
    {
      id: 'download',
      title: '第一步 下载安装',
      steps: [
        {
          title: '获取安装程序',
          body: '安装程序的文件名形如 AsterLink-Setup-x64-版本号.exe。下载页列出安装包时可直接下载；没有列出时，请联系客服获取。',
          download: true,
        },
        {
          title: '运行安装程序',
          body: '双击安装程序。如果出现“Windows 已保护你的电脑”，点“更多信息”，再点“仍要运行”。',
        },
        {
          title: '允许管理员权限',
          body: '出现“用户账户控制”提示时点“是”。如果当前不是管理员账户，Windows 会要求输入管理员的密码。',
        },
        {
          title: '完成安装并启动',
          body: '安装结束页勾选“启动 AsterLink”，点“完成”，AsterLink 就会打开。',
        },
      ],
    },
    {
      id: 'authorize',
      title: '第二步 首次授权',
      steps: [
        {
          title: '看登录页上方有没有“后台服务”卡片',
          body: '第一次使用时，登录页上方可能出现“后台服务”卡片。没有出现就直接做下一步。',
        },
        {
          title: '点卡片上的按钮',
          body: '卡片上的按钮①会显示为“安装（需要管理员权限）”“修复（需要管理员权限）”或“启动（需要管理员权限）”，点它并在“用户账户控制”中点“是”。完成后会自动继续，必要时点“重新检测”②。',
          shot: 'windows/login-service',
          highlights: [
            { n: 1, rect: [57.6, 21.6, 18.6, 7.2] },
            { n: 2, rect: [76.0, 21.6, 12.0, 7.2] },
          ],
        },
      ],
      note: { kind: 'tip', text: '这一步每台电脑通常只需要做一次。' },
    },
    {
      id: 'login',
      title: '第三步 登录',
      steps: [
        {
          title: '输入邮箱和密码',
          body: '在邮箱框①和密码框②里填写网站注册时的邮箱和密码，点“登录”③。点密码框右侧的“显示密码”按钮可以查看输入的内容。',
          shot: 'windows/login',
          highlights: [
            { n: 1, rect: [51.0, 36.6, 39.6, 7.2] },
            { n: 2, rect: [51.0, 48.6, 39.6, 7.2] },
            { n: 3, rect: [51.0, 63.4, 39.6, 7.4] },
          ],
        },
        {
          title: '选择是否记住密码',
          body: '勾选“记住密码”，下次打开会自动登录；密码只保存在这台电脑的凭据管理器里。忘记密码点“忘记密码”，会打开网站的[找回密码](/forgot-password)页面。',
        },
      ],
      note: { kind: 'warn', text: '点“退出登录”会清除这台电脑上保存的密码。' },
    },
    {
      id: 'lines',
      title: '第四步 选择线路',
      steps: [
        {
          title: '打开“线路”',
          body: '点窗口左侧的“线路”①。可以在上方搜索②，也可以按“全部”“专线”“普通线路”筛选③，线路按地区分组。',
          shot: 'windows/lines',
          highlights: [
            { n: 1, rect: [1.0, 25.6, 20.4, 9.2] },
            { n: 2, rect: [25.4, 21.6, 23.2, 9.6] },
            { n: 3, rect: [75.2, 21.6, 21.8, 9.6] },
          ],
        },
        { title: '点选一条线路', body: '点一条线路，它会出现“已选”标记。' },
        {
          title: '看懂线路倍率',
          body: lineExplain,
          shot: 'windows/lines-rate',
          highlights: [{ n: 1, rect: [84.6, 13.0, 13.4, 11.0] }],
        },
      ],
      note: { kind: 'tip', text: '已连接时换线路，会先提示“将断开当前连接”，确认后需要重新连接。' },
    },
    {
      id: 'connect',
      title: '第五步 连接与断开',
      steps: [
        {
          title: '回到“连接”',
          body: '点窗口左侧的“连接”①，页面中间是一个大圆形按钮②。',
          shot: 'windows/connect-ready',
          highlights: [
            { n: 1, rect: [1.0, 11.6, 20.4, 7.0] },
            { n: 2, rect: [51.4, 15.6, 18.8, 28.8], shape: 'circle' },
          ],
        },
        {
          title: '点圆形按钮连接',
          body: '状态会依次显示“正在准备”“正在连接”，成功后显示“已连接”①。页面下方会显示“本次已用 X · 按倍率计 Y”②。',
          shot: 'windows/connect-connected',
          highlights: [
            { n: 1, rect: [55.4, 46.0, 11.0, 7.2] },
            { n: 2, rect: [74.8, 90.6, 20.6, 6.4] },
          ],
        },
        { title: '再点一次断开', body: '连接中再点同一个按钮即可断开，状态变回“未连接”。' },
      ],
    },
    {
      id: 'usage',
      title: '第六步 查看套餐与用量',
      steps: [
        {
          title: '在“连接”页看套餐卡',
          body: '套餐卡上有剩余流量①和到期时间②。看到“正在同步用量”表示刚用的流量正在上报，稍等片刻就会更新。',
          shot: 'windows/plan-card',
          highlights: [
            { n: 1, rect: [36.6, 38.4, 23.0, 9.0] },
            { n: 2, rect: [36.6, 56.4, 14.0, 9.0] },
          ],
        },
        {
          title: '续费与升级',
          body: '套餐用完或到期后，到网站的[套餐与订阅](/plans)续费，回到 AsterLink 会自动同步。',
        },
        {
          title: '看账户信息',
          body: '点“账户”①可以查看账户、套餐、外观设置，以及版本信息。',
          shot: 'windows/account',
          highlights: [{ n: 1, rect: [1.0, 25.4, 20.4, 7.0] }],
        },
      ],
    },
    {
      id: 'background',
      title: '后台运行与退出',
      steps: [
        {
          title: '关闭窗口不会退出',
          body: '点窗口右上角的“×”①，AsterLink 会缩到屏幕右下角的任务栏通知区域继续运行，连接不受影响。第一次关闭时会有一条提示。',
          shot: 'windows/window',
          highlights: [{ n: 1, rect: [94.6, 0.2, 5.2, 4.4] }],
        },
        {
          title: '找回图标',
          body: '图标可能被收在“^”（显示隐藏的图标）里。点它可以打开窗口；右键图标，菜单里有“打开 AsterLink”①、“连接”（连接后变为“断开”②）和“退出”③。',
          shot: 'windows/tray',
          highlights: [
            { n: 1, rect: [2.0, 25.0, 96.0, 19.0], badge: 'end' },
            { n: 2, rect: [2.0, 45.0, 96.0, 21.0], badge: 'end' },
            { n: 3, rect: [2.0, 74.0, 96.0, 19.0], badge: 'end' },
          ],
        },
        {
          title: '彻底退出',
          body: '右键图标选“退出”，或在“账户”页点“退出 AsterLink”。退出前会先断开连接。',
        },
      ],
    },
    {
      id: 'upgrade',
      title: '升级与卸载',
      steps: [
        {
          title: '升级',
          body: '先从任务栏通知区域的图标选“退出”，再运行新版本的安装程序覆盖安装。提示需要先退出时，退出后重试即可。',
        },
        {
          title: '卸载',
          body: '打开“设置”，进入“应用”，找到 AsterLink 点“卸载”。卸载时如果询问是否删除保存的密码和偏好，默认选“否”。',
        },
      ],
      note: {
        kind: 'tip',
        text: '选择删除后重新安装，会被当作一台新设备，可能暂时多占一个在线设备名额。',
      },
    },
  ],
  faq: [
    {
      q: '找不到右下角的 AsterLink 图标怎么办？',
      a: '点任务栏右下角的“^”展开隐藏的图标。还是没有，说明程序已经退出，从开始菜单重新打开 AsterLink。',
    },
    {
      q: '提示后台服务异常怎么办？',
      a: '先退出登录回到登录页，按“后台服务”卡片上的按钮完成安装、修复或启动，并同意管理员权限；也可以在“账户”页的“后台服务”部分点“重新检测”。',
    },
    {
      q: '升级时提示要先退出怎么办？',
      a: '右键任务栏通知区域的 AsterLink 图标，选“退出”，然后重新运行安装程序。',
    },
    { q: '可以装在 ARM 版 Windows 上吗？', a: '暂时不可以，目前只支持 64 位 Intel / AMD 电脑。' },
  ],
};

const macos: Platform = {
  id: 'macos',
  name: 'macOS',
  icon: 'apple',
  device: 'macOS 15 及以上，Apple 芯片的 Mac（M 系列）',
  downloadKey: 'macos',
  sections: [
    {
      id: 'device',
      title: '适用设备',
      steps: [
        {
          title: '确认 Mac 满足要求',
          body: '需要 macOS 15 及以上，并且是 Apple 芯片（M1 及更新）的 Mac。暂不支持 Intel 芯片的 Mac。查看方法：点屏幕左上角的苹果菜单，选“关于本机”。',
        },
      ],
    },
    {
      id: 'download',
      title: '第一步 下载安装',
      steps: [
        {
          title: '获取安装包',
          body: '安装包是一个 DMG 文件。下载页列出安装包时可直接下载；没有列出时，请联系客服获取。',
          download: true,
        },
        {
          title: '拖进“应用程序”',
          body: '双击打开 DMG，把 AsterLink 图标拖到旁边的“应用程序”文件夹。',
        },
        {
          title: '从“应用程序”里打开',
          body: '一定要从“应用程序”文件夹里打开 AsterLink，直接在 DMG 窗口里运行会提示先拖过去。',
        },
        {
          title: '遇到“无法验证”提示',
          body: '如果系统提示无法验证、阻止打开，打开“系统设置”，进入“隐私与安全性”，在页面下方点“仍要打开”，再确认一次。',
        },
      ],
    },
    {
      id: 'authorize',
      title: '第二步 首次授权',
      steps: [
        {
          title: '点“启用”',
          body: '登录页会显示“首次使用：允许 AsterLink 在后台运行”卡片，点“启用”①。',
          shot: 'macos/login-setup',
          highlights: [{ n: 1, rect: [48.6, 40.0, 7.0, 6.6] }],
        },
        {
          title: '在系统设置里打开开关',
          body: '系统设置会自动打开“通用 › 登录项与扩展”。在“允许在后台”里，打开 AsterLink 的开关，可能需要输入这台 Mac 的密码。',
        },
        {
          title: '回到 AsterLink',
          body: '回到 AsterLink，它会自动继续，不需要点刷新。如果开关没找到，点卡片上的“再次打开系统设置”。',
        },
        {
          title: '遇到钥匙串提示',
          body: '如果出现“AsterLink 想要使用钥匙串中的……”，点“始终允许”。',
        },
      ],
      note: { kind: 'tip', text: '这是 macOS 对所有常驻后台程序的统一要求，只需允许一次。' },
    },
    {
      id: 'login',
      title: '第三步 登录',
      steps: [
        {
          title: '输入邮箱和密码',
          body: '在邮箱框①和密码框②里填写网站注册时的邮箱和密码，点“登录”③。',
          shot: 'macos/login',
          highlights: [
            { n: 1, rect: [50.4, 34.0, 34.6, 6.6] },
            { n: 2, rect: [50.4, 45.2, 34.6, 6.6] },
            { n: 3, rect: [50.4, 58.0, 34.6, 7.0] },
          ],
        },
        {
          title: '选择是否记住密码',
          body: '勾选“记住密码”，下次打开会自动登录；密码只保存在这台 Mac 的钥匙串里。忘记密码点“忘记密码”，会打开网站的[找回密码](/forgot-password)页面。',
        },
      ],
      note: { kind: 'warn', text: '点“退出登录”会清除这台 Mac 上保存的密码。' },
    },
    {
      id: 'lines',
      title: '第四步 选择线路',
      steps: [
        {
          title: '打开“线路”',
          body: '点窗口左侧的“线路”①。可以搜索②，也可以按“全部”“专线”“普通线路”筛选③，线路按地区分组。',
          shot: 'macos/lines',
          highlights: [
            { n: 1, rect: [0.8, 15.6, 19.4, 5.4] },
            { n: 2, rect: [23.6, 18.4, 29.6, 5.6] },
            { n: 3, rect: [54.0, 18.8, 20.6, 4.4] },
          ],
        },
        { title: '点选一条线路', body: '点一条线路，它会出现“已选”标记。' },
        {
          title: '看懂线路倍率',
          body: lineExplain,
          shot: 'macos/lines-rate',
          highlights: [{ n: 1, rect: [78.6, 21.0, 12.8, 16.0] }],
        },
      ],
      note: { kind: 'tip', text: '已连接时换线路，会先提示“将断开当前连接”，确认后需要重新连接。' },
    },
    {
      id: 'connect',
      title: '第五步 连接与断开',
      steps: [
        {
          title: '回到“连接”',
          body: '点窗口左侧的“连接”①，页面中间是一个大圆形按钮②。',
          shot: 'macos/connect-ready',
          highlights: [
            { n: 1, rect: [0.8, 11.2, 19.4, 5.4] },
            { n: 2, rect: [49.4, 21.8, 20.6, 30.8], shape: 'circle' },
          ],
        },
        {
          title: '点圆形按钮连接',
          body: '状态会依次显示“正在准备”“正在连接”，成功后显示“已连接”①。页面下方会显示“本次已用 X · 按倍率计 Y”②。',
          shot: 'macos/connect-connected',
          highlights: [
            { n: 1, rect: [55.2, 54.4, 9.2, 6.6] },
            { n: 2, rect: [73.8, 92.6, 16.4, 6.6] },
          ],
        },
        { title: '再点一次断开', body: '连接中再点同一个按钮即可断开，状态变回“未连接”。' },
      ],
    },
    {
      id: 'usage',
      title: '第六步 查看套餐与用量',
      steps: [
        {
          title: '在“连接”页看套餐卡',
          body: '套餐卡上有剩余流量①和到期时间②。看到“正在同步用量”表示刚用的流量正在上报，稍等片刻就会更新。',
          shot: 'macos/plan-card',
          highlights: [
            { n: 1, rect: [35.8, 38.6, 23.4, 10.6] },
            { n: 2, rect: [35.8, 59.6, 13.6, 10.0] },
          ],
        },
        {
          title: '续费与升级',
          body: '套餐用完或到期后，到网站的[套餐与订阅](/plans)续费，回到 AsterLink 会自动同步。',
        },
        {
          title: '看账户信息',
          body: '点“账户”①可以查看账户、套餐、外观设置，以及版本信息。',
          shot: 'macos/account',
          highlights: [{ n: 1, rect: [0.8, 20.0, 19.4, 5.4] }],
        },
      ],
    },
    {
      id: 'background',
      title: '后台运行与退出',
      steps: [
        {
          title: '关闭窗口不会退出',
          body: '关闭主窗口后，Dock 里的图标会消失，只在屏幕顶部的菜单栏留下 AsterLink 图标，连接不受影响。',
        },
        {
          title: '找回窗口',
          body: '点菜单栏里的 AsterLink 图标，选“打开 AsterLink”①。菜单栏太满时图标可能被刘海遮住，可以先退出几个别的菜单栏程序。',
          shot: 'macos/menubar',
          highlights: [{ n: 1, rect: [3.6, 81.6, 71.0, 14.4] }],
        },
        {
          title: '彻底退出',
          body: '点菜单栏图标选“退出”，或按 ⌘Q，或在“账户”页点“退出 AsterLink”。',
        },
      ],
    },
    {
      id: 'upgrade',
      title: '升级与卸载',
      steps: [
        {
          title: '升级',
          body: '先断开连接，用新版本替换“应用程序”里的 AsterLink，再打开。如果提示“后台服务需要更新”，到“账户”页按提示点“重新安装后台服务”。',
        },
        {
          title: '卸载',
          body: '卸载前，先到“账户”页的“后台服务”部分点“移除后台服务”，再使用安装包里附带的卸载程序。',
        },
      ],
    },
  ],
  faq: [
    {
      q: '为什么提示“后台服务尚未启用”？',
      a: '“允许在后台”里 AsterLink 的开关被关掉了。到“系统设置 › 通用 › 登录项与扩展”重新打开，或在“账户”页的“后台服务”部分点“启用”。',
    },
    {
      q: '找不到菜单栏图标怎么办？',
      a: '菜单栏图标太多时会被刘海遮住。退出几个不常用的菜单栏程序，或从“应用程序”里再次打开 AsterLink 即可回到窗口。',
    },
    { q: '可以装在 Intel 芯片的 Mac 上吗？', a: '暂时不可以，目前只支持 Apple 芯片的 Mac。' },
  ],
};

const android: Platform = {
  id: 'android',
  name: 'Android',
  icon: 'android',
  device: 'Android 8.0 及以上，64 位 ARM 手机（arm64-v8a）',
  downloadKey: 'android',
  sections: [
    {
      id: 'device',
      title: '适用设备',
      steps: [
        {
          title: '确认手机满足要求',
          body: '需要 Android 8.0 及以上的 64 位手机。查看方法：打开“设置”，进入“关于手机”。',
        },
      ],
    },
    {
      id: 'download',
      title: '第一步 下载安装',
      steps: [
        {
          title: '用手机浏览器下载',
          body: '在手机浏览器里打开[下载页](/download)，点“下载 APK”。',
          download: true,
        },
        {
          title: '允许安装',
          body: '下载完成后点“打开”。如果系统提示不允许安装未知应用，点“设置”，允许当前使用的浏览器安装应用，然后返回继续安装。',
        },
        { title: '完成安装', body: '点“安装”，安装结束后点“打开”。' },
      ],
      note: {
        kind: 'tip',
        text: '想核对文件是否完整，可以把下载页给出的 SHA-256 与下载文件对照；不核对也不影响使用。',
      },
    },
    {
      id: 'authorize',
      title: '第二步 首次授权',
      steps: [
        {
          title: '允许 VPN 连接',
          body: '第一次点连接时，系统会弹出 VPN 连接请求，点“确定”（或“允许”）。',
        },
        {
          title: '允许通知',
          body: 'Android 13 及以上会询问是否允许通知，建议允许：通知栏会显示连接状态、实时速率和断开原因。',
        },
      ],
      note: { kind: 'tip', text: '不需要 root。如果点了拒绝，再点一次连接按钮就会重新询问。' },
    },
    {
      id: 'login',
      title: '第三步 登录',
      steps: [
        {
          title: '输入邮箱和密码',
          body: '在邮箱框①和密码框②里填写网站注册时的邮箱和密码，点“登录”③。',
          shot: 'android/login',
          highlights: [
            { n: 1, rect: [4.4, 25.9, 91.2, 7.2] },
            { n: 2, rect: [4.4, 34.6, 91.2, 7.0] },
            { n: 3, rect: [4.4, 50.2, 91.2, 7.0] },
          ],
        },
        {
          title: '选择是否记住密码',
          body: '勾选“记住密码”，下次打开会自动登录；密码经系统密钥库加密，只保存在本机。还没有账号点“注册账号”，忘记密码点“忘记密码”。',
        },
      ],
      note: { kind: 'warn', text: '“我的”页的“退出登录”会断开连接，并删除本机保存的密码。' },
    },
    {
      id: 'lines',
      title: '第四步 选择线路',
      steps: [
        {
          title: '打开“线路”',
          body: '点底部的“线路”标签①。可以搜索线路或地区②，也可以按“全部”“专线”“普通”筛选③。',
          shot: 'android/lines',
          highlights: [
            { n: 1, rect: [42.0, 91.6, 15.6, 7.6] },
            { n: 2, rect: [4.4, 7.4, 91.2, 7.2] },
            { n: 3, rect: [4.4, 15.6, 91.2, 5.2] },
          ],
        },
        { title: '点选一条线路', body: '点一条线路，它会出现“已选择”标记。' },
        {
          title: '看懂线路倍率',
          body: lineExplain,
          shot: 'android/lines-rate',
          highlights: [{ n: 1, rect: [33.4, 15.4, 20.4, 7.2] }],
        },
      ],
      note: {
        kind: 'tip',
        text: '已连接时换线路，会先弹出“切换线路？”，点“断开并切换”后需要重新连接。',
      },
    },
    {
      id: 'connect',
      title: '第五步 连接与断开',
      steps: [
        {
          title: '回到“连接”',
          body: '点底部的“连接”标签①，页面中间是一个大圆形按钮②。',
          shot: 'android/connect-ready',
          highlights: [
            { n: 1, rect: [8.0, 91.6, 15.6, 7.6] },
            { n: 2, rect: [29.6, 8.8, 40.6, 19.0], shape: 'circle' },
          ],
        },
        {
          title: '点圆形按钮连接',
          body: '状态会依次显示“正在准备”“正在连接”，成功后显示“已连接”和连接时长①，下方显示“本次已用 X · 按倍率计 Y”②。',
          shot: 'android/connect-connected',
          highlights: [
            { n: 1, rect: [19.0, 30.4, 62.0, 5.2] },
            { n: 2, rect: [7.6, 66.2, 62.4, 3.4] },
          ],
        },
        {
          title: '再点一次断开',
          body: '也可以在通知栏的 AsterLink 通知上点“断开”。断开后状态变回“未连接”。',
        },
      ],
    },
    {
      id: 'usage',
      title: '第六步 查看套餐与用量',
      steps: [
        {
          title: '在“连接”页看套餐卡',
          body: '套餐卡上有剩余流量①和到期时间②。看到“正在同步用量”表示刚用的流量正在上报，稍等片刻就会更新。',
          shot: 'android/connect-ready',
          highlights: [
            { n: 1, rect: [7.6, 59.2, 25.6, 3.4] },
            { n: 2, rect: [54.8, 53.8, 37.2, 3.2] },
          ],
        },
        {
          title: '续费与升级',
          body: '点“我的”页的“续费或升级”①，或到网站的[套餐与订阅](/plans)，回到 AsterLink 会自动同步。',
          shot: 'android/account',
          highlights: [{ n: 1, rect: [8.4, 31.8, 40.8, 5.8] }],
        },
      ],
    },
    {
      id: 'background',
      title: '后台运行与省电',
      steps: [
        {
          title: '通知栏里的状态',
          body: '连接期间通知栏会一直显示 AsterLink 的通知。你也可以把 AsterLink 的快捷开关添加到下拉菜单里，一键连接或断开。',
        },
        {
          title: '设置后台运行',
          body: '点“我的”页的“后台运行与省电”①，按提示把 AsterLink 设为“不限制”。没设置时，系统可能在你切到别的 App 看视频或息屏后限制 AsterLink，表现为网速变慢或断开。',
          shot: 'android/account-background',
          highlights: [{ n: 1, rect: [5.0, 52.0, 90.0, 9.2] }],
        },
        {
          title: '小米、华为、OPPO、vivo 等手机的放行步骤',
          body:
            '这些手机在系统自带的省电之外还有自己的后台管理，需要再放行一次。入口名称随系统版本略有不同：' +
            '小米（HyperOS、MIUI）：设置 → 应用设置 → 应用管理 → AsterLink → 省电策略，选“无限制”，并打开“自启动”。' +
            '华为、荣耀：设置 → 电池 → 应用启动管理（或“启动管理”）→ AsterLink，关闭“自动管理”，在弹窗里打开“允许自启动”“允许关联启动”“允许后台活动”。' +
            'OPPO、一加、realme（ColorOS）：设置 → 电池 → 应用耗电管理 → AsterLink，打开“允许后台运行”（或“允许完全后台行为”）。' +
            'vivo、iQOO：设置 → 电池 → 后台耗电管理 → AsterLink，选“允许后台高耗电”。' +
            '三星：设置 → 电池 → 后台使用限制 → 从不休眠的应用，添加 AsterLink。' +
            '放行后在最近任务里不要一键清理 AsterLink。',
        },
        {
          title: '关于“始终开启的 VPN”',
          body: '本版本不支持系统的“始终开启的 VPN”，请在 AsterLink 里连接和断开。',
        },
      ],
    },
    {
      id: 'upgrade',
      title: '升级与卸载',
      steps: [
        {
          title: '升级',
          body: '回到[下载页](/download)下载新版本直接覆盖安装，记住的密码与设置会保留。系统不允许安装比现有版本更旧的版本。',
        },
        {
          title: '卸载',
          body: '在系统设置的应用列表里卸载 AsterLink，VPN 配置、记住的密码和设备标识会一并删除。',
        },
      ],
    },
  ],
  faq: [
    {
      q: '拒绝了 VPN 连接请求怎么办？',
      a: '界面会提示需要允许 AsterLink 创建 VPN 连接。再点一次圆形连接按钮，在弹出的系统请求里点“确定”即可。',
    },
    {
      q: '连接被其他 VPN 应用顶掉了怎么办？',
      a: '同一时间手机只能运行一个 VPN。关闭其他 VPN 应用，回到 AsterLink 重新连接。',
    },
    { q: '提示“应用版本过低”怎么办？', a: '回到[下载页](/download)下载最新版本覆盖安装。' },
    { q: '为什么安装不了？', a: '目前只支持 64 位 ARM 的 Android 8.0 及以上手机。' },
  ],
};

const ios: Platform = {
  id: 'ios',
  name: 'iPhone',
  icon: 'phone',
  device: 'iOS 17 及以上，仅支持 iPhone',
  downloadKey: 'ios',
  sections: [
    {
      id: 'device',
      title: '适用设备',
      steps: [
        {
          title: '确认 iPhone 满足要求',
          body: '需要 iOS 17 及以上的 iPhone，暂不支持 iPad。查看方法：打开“设置”，进入“通用”，再点“关于本机”。',
        },
      ],
    },
    {
      id: 'download',
      title: '第一步 下载安装',
      steps: [
        {
          title: '用 Safari 打开下载页',
          body: '一定要用 iPhone 自带的 Safari 打开[下载页](/download)，用微信或其他浏览器打开可能没有反应。',
          download: true,
        },
        {
          title: '点“在 iPhone 上安装”',
          body: '系统询问是否安装时，选择“安装”，然后回到主屏幕，等待图标下载完成。',
        },
        {
          title: '遇到“未受信任”提示时',
          body: '首次打开如果提示“未受信任的开发者”，到“设置 → 通用 → VPN 与设备管理”，找到 AsterLink 并“信任该开发者”。',
        },
      ],
      note: {
        kind: 'warn',
        text: '仅限已登记的设备安装。如果点击后提示无法安装，请联系客服登记你的设备。',
      },
    },
    {
      id: 'authorize',
      title: '第二步 首次授权',
      steps: [
        {
          title: '点“继续”',
          body: '第一次点连接时，AsterLink 会先显示“首次连接需要添加 VPN 配置”，点“继续”①。',
          shot: 'ios/vpn-setup',
          highlights: [{ n: 1, rect: [6.0, 80.8, 88.0, 6.8] }],
        },
        {
          title: '允许添加 VPN 配置',
          body: '系统弹窗“AsterLink 想要添加 VPN 配置”，选择“允许”。',
        },
        {
          title: '验证身份',
          body: '按提示输入锁屏密码或使用面容 ID。这一步只由系统处理，AsterLink 不会获取或保存它。',
        },
        {
          title: '允许通知',
          body: '连接成功后会询问通知权限，建议允许：套餐到期或流量用尽导致断开时会提醒你。',
        },
      ],
    },
    {
      id: 'login',
      title: '第三步 登录',
      steps: [
        {
          title: '输入邮箱和密码',
          body: '在邮箱框①和密码框②里填写网站注册时的邮箱和密码，点“登录”③。',
          shot: 'ios/login',
          highlights: [
            { n: 1, rect: [5.4, 35.0, 91.6, 6.8] },
            { n: 2, rect: [5.4, 45.1, 91.6, 6.8] },
            { n: 3, rect: [5.4, 60.0, 91.6, 7.2] },
          ],
        },
        {
          title: '选择是否记住密码',
          body: '勾选“记住密码”，下次打开会自动登录。忘记密码点“忘记密码”。',
        },
      ],
      note: { kind: 'warn', text: '“我的”页的“退出登录”会断开连接，并删除记住的密码。' },
    },
    {
      id: 'lines',
      title: '第四步 选择线路',
      steps: [
        {
          title: '打开“线路”',
          body: '点底部的“线路”标签①。可以搜索②，也可以按“全部”“专线”“普通”筛选③。',
          shot: 'ios/lines',
          highlights: [
            { n: 1, rect: [38.0, 91.0, 24.0, 7.4] },
            { n: 2, rect: [3.4, 13.4, 93.2, 6.0] },
            { n: 3, rect: [7.6, 21.2, 85.0, 5.0] },
          ],
        },
        { title: '点选一条线路', body: '点一条线路，它会出现已选标记。' },
        {
          title: '看懂线路倍率',
          body: lineExplain,
          shot: 'ios/lines-rate',
          highlights: [{ n: 1, rect: [17.4, 16.0, 23.2, 6.4] }],
        },
      ],
      note: { kind: 'tip', text: '已连接时换线路，会提示“将断开当前连接，切换后需要重新连接”。' },
    },
    {
      id: 'connect',
      title: '第五步 连接与断开',
      steps: [
        {
          title: '回到“连接”',
          body: '点底部的“连接”标签①，页面中间是一个大圆形按钮②。',
          shot: 'ios/connect-ready',
          highlights: [
            { n: 1, rect: [16.4, 91.0, 24.2, 7.4] },
            { n: 2, rect: [27.0, 17.6, 46.0, 21.6], shape: 'circle' },
          ],
        },
        {
          title: '点圆形按钮连接',
          body: '状态会依次显示“正在准备”“正在连接”，成功后显示“已连接”和连接时长①，下方显示“本次已用 X · 按倍率计 Y”②。手机顶部状态栏会出现“VPN”图标。',
          shot: 'ios/connect-connected',
          highlights: [
            { n: 1, rect: [20.4, 38.8, 58.6, 5.6] },
            { n: 2, rect: [8.2, 76.6, 66.4, 3.6] },
          ],
        },
        {
          title: '再点一次断开',
          body: '请在 AsterLink 里连接和断开。系统“设置”里也有 VPN 开关，但它不会按你选好的线路连接，不建议使用。',
        },
      ],
    },
    {
      id: 'usage',
      title: '第六步 查看套餐与用量',
      steps: [
        {
          title: '在“连接”页看套餐卡',
          body: '套餐卡上有剩余流量①和到期时间②。看到“正在同步用量”表示刚用的流量正在上报，稍等片刻就会更新。',
          shot: 'ios/connect-ready',
          highlights: [
            { n: 1, rect: [8.2, 65.0, 48.0, 3.8] },
            { n: 2, rect: [64.4, 60.2, 28.0, 3.6] },
          ],
        },
        {
          title: '续费与升级',
          body: '套餐用完或到期后，到网站的[套餐与订阅](/plans)续费，回到 AsterLink 会自动同步。',
        },
        {
          title: '查看配置状态',
          body: '“我的”页可以看到 VPN 配置的状态①，显示“尚未添加”表示还没有允许添加。',
          shot: 'ios/account-vpn',
          highlights: [{ n: 1, rect: [3.4, 59.0, 93.2, 15.6] }],
        },
      ],
    },
    {
      id: 'background',
      title: '后台运行与通知',
      steps: [
        {
          title: '保持通知开启',
          body: '因套餐到期或流量用尽在后台断开时，AsterLink 会用通知提醒你。请在“设置 → 通知”中保持 AsterLink 的通知开启。',
        },
        {
          title: '切到其他应用',
          body: '连接后可以放心切到其他应用，只要状态栏还有“VPN”图标，连接就在继续。',
        },
      ],
    },
    {
      id: 'upgrade',
      title: '升级与卸载',
      steps: [
        {
          title: '升级',
          body: '回到[下载页](/download)再安装一次新版本即可覆盖，记住的密码与 VPN 配置会保留。',
        },
        {
          title: '卸载',
          body: '长按 AsterLink 图标，选择删除应用，VPN 配置会一并移除。',
        },
      ],
    },
  ],
  faq: [
    {
      q: '点“在 iPhone 上安装”没有反应怎么办？',
      a: '请改用 iPhone 自带的 Safari 打开下载页。在微信或其他浏览器里打开，系统不会弹出安装提示。',
    },
    {
      q: '拒绝了添加 VPN 配置怎么办？',
      a: '“我的”页的 VPN 配置会显示“尚未添加”。回到“连接”页再点一次圆形按钮，在系统弹窗里选择“允许”。',
    },
    { q: '可以装在 iPad 上吗？', a: '暂时不可以，目前只支持 iPhone。' },
  ],
};

// Linux (handoff_linux.md 9.4): one guide with a desktop half and a server half, written for someone
// who has never used a terminal. The pictures are the desktop app's own preview scenes (Linux CI,
// gui suite); the commands are checked against the command line's help, and what the terminal prints
// after an asterlink command against the command line's real output (guide.test.mjs). The account in
// the terminals is the screenshots' demo account.
const linuxExpiry = '套餐：尊享月卡（到期时间 2027-01-15）';
const linux: Platform = {
  id: 'linux',
  name: 'Linux',
  icon: 'linux',
  device:
    '使用 systemd 的 64 位 Linux（x64 或 ARM64）：Ubuntu 22.04、Debian 12、Fedora、Rocky Linux / AlmaLinux 8、openSUSE Leap 16 及以上；桌面和服务器都可以用',
  downloadKey: 'linux',
  sections: [
    {
      id: 'device',
      title: '适用系统',
      steps: [
        {
          title: '打开终端',
          body: 'Linux 版的安装和服务器上的使用都在“终端”里输入命令完成。桌面电脑：Ubuntu、Debian 等按 **Ctrl + Alt + T**，或在应用菜单里搜索“终端”（KDE 桌面叫 Konsole）。云服务器：用云服务商网页控制台里的“远程连接”，或在自己电脑上用 SSH 工具登录服务器。',
        },
        {
          title: '看懂下面的命令框',
          body: '下文黑底的框就是终端：以 **$** 开头的行是要输入的命令（$ 本身不用输入），可以点行尾的复制按钮，在终端里按 **Ctrl + Shift + V** 粘贴（SSH 工具里一般是右键或 Ctrl + V），再按回车运行；其余的行是运行后终端显示的内容，“…”表示省略的部分。命令开头的 `sudo` 表示用管理员权限运行，会要求输入你登录电脑用的密码：**输入时屏幕上不显示任何字符**，这是正常的，输完直接按回车。',
        },
        {
          title: '确认系统和架构',
          body: '运行下面两条命令。第一条显示系统名称和版本（看 PRETTY_NAME 那一行），第二条显示架构：**x86_64** 对应 x64，**aarch64** 对应 ARM64。需要使用 systemd 的 64 位 Linux：Ubuntu 22.04 / 24.04、Debian 12 / 13、Fedora、Rocky Linux 与 AlmaLinux 8 / 9、openSUSE Leap 16；其他使用 systemd 的发行版（systemd 239、Linux 4.18 及以上，并有虚拟网卡设备 /dev/net/tun）可以用压缩包安装。',
          terminal: [
            '$ cat /etc/os-release',
            'PRETTY_NAME="Ubuntu 24.04.1 LTS"',
            'NAME="Ubuntu"',
            'VERSION_ID="24.04"',
            '…',
            '$ uname -m',
            'x86_64',
          ],
        },
        {
          title: '桌面和服务器',
          body: '桌面需要 X11，或带 XWayland 的 Wayland 桌面（GNOME、KDE Plasma、Xfce 等），有窗口界面；服务器只用命令行，不需要图形界面。不支持 32 位系统、WSL、容器内运行、没有 systemd 的系统（如 Alpine）和 CentOS 7。',
        },
      ],
    },
    {
      id: 'download',
      title: '第一步 下载安装',
      steps: [
        {
          title: '选择安装包',
          body: '在[下载页](/download)的 Linux 卡片里，按上一步看到的系统选：Ubuntu、Debian 选“Ubuntu / Debian”（.deb）；Fedora、Rocky Linux、AlmaLinux、openSUSE 选“Fedora / Rocky / AlmaLinux / openSUSE”（.rpm）；其他发行版选“其他发行版”（.tar.gz 压缩包）。再按架构选 x64 或 ARM64。浏览器下载的文件默认保存在“下载”文件夹。下载页没有列出安装包时，请联系客服获取。',
          download: true,
        },
        {
          title: '桌面：Ubuntu / Debian 安装 deb 包',
          body: '打开终端，先进入下载文件夹：中文系统运行 `cd ~/下载`，英文系统运行 `cd ~/Downloads`。用 `ls AsterLink-*` 确认能看到安装包，再运行安装命令（开头的 `./` 不能省略）。输入密码后，如果询问是否继续，输入 **y** 再按回车。安装会一并装上界面需要的图形库和中文字体，并启动后台服务。',
          terminal: [
            '$ cd ~/下载',
            '$ ls AsterLink-*',
            'AsterLink-1.0.0-linux-x64.deb',
            '$ sudo apt install ./AsterLink-*.deb',
          ],
        },
        {
          title: '桌面：Fedora / Rocky / AlmaLinux / openSUSE 安装 rpm 包',
          body: '同样先进入下载文件夹，再按系统运行其中一条安装命令，询问是否继续时输入 **y** 再按回车。Fedora、Rocky Linux、AlmaLinux 用 dnf；openSUSE 用 zypper，并且要带上 `--allow-unsigned-rpm`。',
          terminal: [
            '$ cd ~/下载',
            '# Fedora、Rocky Linux、AlmaLinux：',
            '$ sudo dnf install ./AsterLink-*.rpm',
            '# openSUSE：',
            '$ sudo zypper install --allow-unsigned-rpm ./AsterLink-*.rpm',
          ],
        },
        {
          title: '其他发行版：用压缩包安装',
          body: '进入下载文件夹，先解压，再进入解压出的文件夹运行安装脚本。脚本会先检查 systemd、系统版本和虚拟网卡设备，不满足时说明原因并退出，不改动系统；看到“已安装，后台服务已启动”就装好了。以后再运行新版本的脚本就是升级。',
          terminal: [
            '$ cd ~/下载',
            '$ tar -xzf AsterLink-*.tar.gz',
            '$ cd AsterLink-*/',
            '$ sudo ./install.sh',
            'AsterLink 1.0.0 已安装，后台服务已启动。',
            '…',
          ],
        },
        {
          title: '服务器：用命令下载安装',
          body: '服务器上没有浏览器时，在自己电脑上打开[下载页](/download)，在 Linux 卡片的“服务器上用命令下载安装”里，复制与服务器系统、架构对应的命令，到服务器的终端里逐行运行：先下载，再核对 SHA-256（显示“成功”或“OK”才继续），最后安装。命令里的地址始终指向当前版本。',
        },
        {
          title: '服务器：不装桌面组件',
          body: '下载页复制的命令已经去掉推荐的图形库和字体，只装 AsterLink 本身：deb 用 `sudo apt install --no-install-recommends ./文件名.deb`，rpm 用 `sudo dnf install --setopt=install_weak_deps=False ./文件名.rpm`，openSUSE 用 `sudo zypper install --no-recommends --allow-unsigned-rpm ./文件名.rpm`。',
        },
        {
          title: '确认后台服务在运行',
          body: '运行 `systemctl status asterlinkd`，看到 **active (running)** 就说明装好了，按 q 退出查看。桌面的登录页如果出现“后台服务未运行”①，点“复制命令”②，在终端运行复制的命令，再点“重新检测”③。',
          terminal: [
            '$ systemctl status asterlinkd',
            '● asterlinkd.service - AsterLink 后台服务',
            '     Loaded: loaded (/usr/lib/systemd/system/asterlinkd.service; enabled; …)',
            '     Active: active (running) since …',
            '…',
          ],
          shot: 'linux/login-service-start',
          highlights: [
            { n: 1, rect: [58.2, 18.6, 30.0, 6.0] },
            { n: 2, rect: [58.2, 25.2, 8.8, 6.2] },
            { n: 3, rect: [67.4, 25.2, 10.8, 6.2] },
          ],
        },
      ],
      note: {
        kind: 'tip',
        text: '下载文件夹里只留一个 AsterLink 安装包，命令里的 * 才会只匹配到它；也可以把 * 换成完整的文件名。',
      },
    },
    {
      id: 'authorize',
      title: '第二步 使用权限',
      steps: [
        {
          title: '桌面会话里直接使用',
          body: '在本机桌面登录的用户，从应用菜单打开 AsterLink 就能使用，不需要输入管理员密码。root 用户始终可以使用。',
        },
        {
          title: '服务器：把用户加入 asterlink 用户组',
          body: '非 root 用户通过 SSH 使用命令行时，需要先加入 asterlink 用户组。运行下面的命令（`$USER` 会自动换成当前用户名，也可以写成具体的用户名），然后运行 `exit` 退出，再重新登录 SSH 才生效。重新登录后运行 `groups`，看到其中有 asterlink 即可。',
          terminal: [
            '$ sudo usermod -aG asterlink $USER',
            '$ exit',
            '# 重新登录 SSH 后：',
            '$ groups',
            'ubuntu adm sudo asterlink',
          ],
        },
        {
          title: '看到“当前用户无权使用 AsterLink”',
          body: '说明当前用户既不在本机的桌面会话里，也不在 asterlink 用户组中①。按上一步加入用户组，重新登录系统后点“重新检测”②。',
          shot: 'linux/login-permission',
          highlights: [
            { n: 1, rect: [58.2, 11.2, 30.4, 10.0] },
            { n: 2, rect: [58.2, 22.4, 11.0, 6.0] },
          ],
        },
      ],
      note: {
        kind: 'tip',
        text: '同一时间只有一个登录，属于登录的那位用户；本机的其他用户会看到“本机的另一位用户正在使用 AsterLink”。',
      },
    },
    {
      id: 'login',
      title: '第三步 登录',
      steps: [
        {
          title: '桌面：输入邮箱和密码',
          body: '从应用菜单打开 AsterLink，在邮箱框①和密码框②里填写网站注册时的邮箱和密码，点“登录”③。',
          shot: 'linux/login',
          highlights: [
            { n: 1, rect: [51.6, 36.8, 38.4, 6.6] },
            { n: 2, rect: [51.6, 48.4, 38.4, 6.6] },
            { n: 3, rect: [51.6, 64.2, 38.4, 6.8] },
          ],
        },
        {
          title: '桌面：记住密码',
          body: '勾选“记住密码”，下次打开会自动登录；密码只保存在系统密钥环（GNOME 密钥环、KWallet 等）里。没有密钥环时这一项不能勾选，密码也不会写进任何文件。',
        },
        {
          title: '服务器：命令行登录',
          body: '运行 `asterlink login`，在“邮箱:”后面输入网站注册时的邮箱，按回车；在“密码:”后面输入密码，按回车（输入密码时不显示字符）。看到“登录成功”和你的套餐就登录好了。',
          terminal: [
            '$ asterlink login',
            '邮箱: demo@example.com',
            '密码: ',
            '登录成功：demo@example.com',
            linuxExpiry,
          ],
        },
        {
          title: '服务器：在脚本里登录',
          body: '写脚本时可以用 `asterlink login --email 邮箱 --password-stdin`，从标准输入读取密码。命令里不能直接写密码，以免被其他用户在进程列表或命令历史里看到。',
        },
      ],
      note: {
        kind: 'warn',
        text: '在窗口里点“退出登录”或运行 asterlink logout，会结束登录并清除这台电脑上记住的密码或账号。',
      },
    },
    {
      id: 'lines',
      title: '第四步 选择线路',
      steps: [
        {
          title: '桌面：打开“线路”',
          body: '点窗口左侧的“线路”①。可以在上方搜索②，也可以按“全部”“专线”“普通线路”筛选③，点一条线路即可选中。',
          shot: 'linux/lines',
          highlights: [
            { n: 1, rect: [1.4, 26.0, 19.4, 9.2] },
            { n: 2, rect: [25.4, 22.4, 42.4, 9.4] },
            { n: 3, rect: [76.0, 22.4, 20.8, 9.4] },
          ],
        },
        {
          title: '服务器：查看并选择线路',
          body: '运行 `asterlink nodes` 查看线路列表：每行依次是序号、名称、地区、专线或普通线路和线路倍率，`*` 标出当前线路。再运行 `asterlink use` 加序号选择线路，例如 `asterlink use 1`；也可以写线路名称，名称里有空格时要加引号，例如 `asterlink use "东京专线 01"`。',
          terminal: [
            '$ asterlink nodes',
            '   1  东京专线 01  日本 · 东京  专线  线路倍率 1×',
            '   2  新加坡专线 02  新加坡  专线  线路倍率 1×',
            '   3  香港直连 01  中国香港  普通线路  线路倍率 0.5×',
            '（* 为当前线路；使用 asterlink use <序号或名称> 选择线路）',
            '$ asterlink use 1',
            '已选择线路：东京专线 01（专线，线路倍率 1×）',
          ],
        },
        {
          title: '看懂线路倍率',
          body: lineExplain,
          shot: 'linux/lines-rate',
          highlights: [{ n: 1, rect: [86.2, 44.0, 12.6, 36.0] }],
        },
      ],
      note: {
        kind: 'tip',
        text: '已连接时换线路，窗口会先提示“会断开当前连接”，确认后需要重新连接；命令行选择后再运行一次 asterlink connect 即可切换。',
      },
    },
    {
      id: 'connect',
      title: '第五步 连接与断开',
      steps: [
        {
          title: '桌面：回到“连接”',
          body: '点窗口左侧的“连接”①，页面中间是一个大圆形按钮②。',
          shot: 'linux/connect-ready',
          highlights: [
            { n: 1, rect: [1.4, 11.2, 19.4, 6.2] },
            { n: 2, rect: [52.6, 15.6, 17.0, 25.0], shape: 'circle' },
          ],
        },
        {
          title: '桌面：点圆形按钮连接',
          body: '状态会依次显示“正在准备”“正在连接”，成功后显示“已连接”①，右下方显示“本次已用 X · 按倍率计 Y”②。连接中再点同一个按钮即可断开。',
          shot: 'linux/connect-connected',
          highlights: [
            { n: 1, rect: [56.2, 44.2, 9.8, 6.4] },
            { n: 2, rect: [75.4, 87.6, 19.8, 6.4] },
          ],
        },
        {
          title: '服务器：连接与断开',
          body: '选好线路后运行 `asterlink connect`，显示“已连接”就成功了；不用时运行 `asterlink disconnect` 断开。连接会一直保持，关掉终端或断开 SSH 也不影响。',
          terminal: [
            '$ asterlink connect',
            '已连接：东京专线 01',
            '$ asterlink disconnect',
            '已断开连接',
          ],
        },
      ],
      note: {
        kind: 'tip',
        text: '连接后，这台机器上所有用户、程序和容器的流量都会经过 AsterLink，并计入登录账号的套餐流量。',
      },
    },
    {
      id: 'usage',
      title: '第六步 查看套餐与用量',
      steps: [
        {
          title: '桌面：看套餐卡',
          body: '“连接”页的套餐卡上有剩余流量①和到期时间②。看到“正在同步用量”表示刚用的流量正在上报，稍等片刻就会更新。',
          shot: 'linux/plan-card',
          highlights: [
            { n: 1, rect: [36.4, 48.0, 22.4, 11.0] },
            { n: 2, rect: [36.4, 58.0, 14.0, 11.0] },
          ],
        },
        {
          title: '服务器：查看状态',
          body: '`asterlink status` 显示账号、套餐与到期时间、剩余流量（已确认的部分；与估算不同时两者都显示）、连接状态和当前线路，以及本次的上传、下载和当前速度。加 `--watch` 每 2 秒刷新一次，按 Ctrl + C 退出。',
          terminal: [
            '$ asterlink status',
            '账号：demo@example.com',
            linuxExpiry,
            '剩余流量：137.50 GB（已确认）',
            '连接状态：已连接',
            '当前线路：东京专线 01（日本 · 东京，专线，线路倍率 1×）',
            '本次用量：上传 12.40 MB，下载 356.80 MB',
            '当前速度：上传 8.20 KB/s，下载 1.35 MB/s',
            '记住账号：未开启',
            '开机自动连接：未开启',
          ],
        },
        {
          title: '续费与升级',
          body: '套餐用完或到期后，到网站的[套餐与订阅](/plans)续费，AsterLink 会自动同步，不需要重新登录。',
        },
        {
          title: '桌面：看账户信息',
          body: '点“账户”①可以查看账户、套餐、外观设置、后台服务状态和版本信息。',
          shot: 'linux/account',
          highlights: [{ n: 1, rect: [1.4, 25.0, 19.4, 6.2] }],
        },
      ],
    },
    {
      id: 'background',
      title: '后台运行与退出',
      steps: [
        {
          title: '桌面：关闭窗口',
          body: '桌面有托盘时（KDE Plasma、Xfce 自带；GNOME 需要 AppIndicator 扩展，Ubuntu 已自带），关闭窗口后 AsterLink 在托盘里继续运行，连接不受影响，第一次关闭时会有一条通知。没有托盘的桌面上，关闭窗口即退出；如果正在连接，会先请你确认“退出将断开连接”。',
        },
        {
          title: '桌面：托盘菜单',
          body: '点托盘里的 AsterLink 图标打开菜单，里面有“显示窗口”①、“连接”（连接后变为“断开”②）和“退出”③。“退出”会先断开连接，再结束登录和程序。',
          shot: 'linux/tray',
          highlights: [
            { n: 1, rect: [4.0, 42.0, 92.0, 15.0], badge: 'end' },
            { n: 2, rect: [4.0, 57.4, 92.0, 15.0], badge: 'end' },
            { n: 3, rect: [4.0, 78.0, 92.0, 15.0], badge: 'end' },
          ],
        },
        {
          title: '窗口的登录与命令行的登录',
          body: '在窗口里登录的，退出 AsterLink、注销桌面或关机时自动结算并退出登录。用命令行登录的会一直保持，直到运行 `asterlink logout`、停止后台服务或关机。',
          terminal: ['$ asterlink logout', '已退出登录'],
        },
        {
          title: '命令行登录后打开窗口',
          body: '本机已经用命令行登录时，同一位用户打开窗口会直接显示这次登录，可以断开或连接；退出窗口不会结束命令行的登录。',
          shot: 'linux/command-line-session',
        },
      ],
    },
    {
      id: 'unattended',
      title: '服务器：记住账号与开机自动连接',
      steps: [
        {
          title: '记住账号',
          body: '用 `asterlink login --remember` 登录，按提示输入邮箱和密码。登录有效期（默认 12 小时）到了会自动用记住的密码重新登录一次，并重新连接原来的线路，期间会断开约数秒。密码只在服务器接受后才保存，保存在只有 root 能读的文件里，系统支持时还会用本机密钥加密。',
          terminal: [
            '$ asterlink login --remember',
            '邮箱: demo@example.com',
            '密码: ',
            '登录成功：demo@example.com',
            linuxExpiry,
            '已记住账号：登录到期后将自动重新登录。可执行 asterlink autoconnect on 开启开机自动连接。',
          ],
        },
        {
          title: '开机自动连接',
          body: '记住账号后，先选择线路并连接一次，再运行 `asterlink autoconnect on`。之后后台服务每次启动（开机、升级、重启服务）都会自动登录并连接上次使用的线路。`asterlink status` 的最后两行显示两项都已开启。',
          terminal: [
            '$ asterlink use 1',
            '已选择线路：东京专线 01（专线，线路倍率 1×）',
            '$ asterlink connect',
            '已连接：东京专线 01',
            '$ asterlink autoconnect on',
            '开机自动连接已开启：后台服务启动后将自动登录并连接上次使用的线路',
            '$ asterlink status',
            '…',
            '记住账号：已开启（…）',
            '开机自动连接：已开启',
          ],
        },
        {
          title: '关闭开机自动连接',
          body: '运行 `asterlink autoconnect off`。记住的账号仍然保留；连记住的账号一起清除，运行 `asterlink logout`。',
          terminal: ['$ asterlink autoconnect off', '开机自动连接已关闭'],
        },
        {
          title: '密码改了以后',
          body: '记住的密码被拒绝时只试一次：随即停止自动登录并清除记住的账号，`asterlink status` 显示“记住的密码已失效，已停止自动登录，请重新登录”。重新运行 `asterlink login --remember` 即可。',
        },
      ],
      note: {
        kind: 'warn',
        text: '记住账号意味着这台机器会一直在线并持续使用套餐流量；不再需要时运行 asterlink logout，记住的账号会一并清除。',
      },
    },
    {
      id: 'server-network',
      title: '服务器：SSH、防火墙与 Docker',
      steps: [
        {
          title: 'SSH 和对外服务照常可用',
          body: '连接后，从外部访问本机的 SSH、网站等服务照常回复，不经过线路；Docker 发布到主机端口的容器服务也一样。本机和容器主动访问外网的流量会经过线路，并计入套餐流量。',
        },
        {
          title: '防火墙不用关',
          body: 'ufw、firewalld、nftables、iptables 都可以保持开启。连接时 AsterLink 只为自己的虚拟网卡临时放行，不开放任何对外端口；断开后放行随之撤销，防火墙的配置文件不会被修改。',
        },
        {
          title: '用诊断命令排查',
          body: '遇到问题先运行 `asterlink diagnose`。它会检查运行权限、虚拟网卡、系统版本、网络过滤支持、其他网络加速工具、物理网络、DNS 设置和防火墙，并输出可以发给客服的诊断信息，其中不含密码和邮箱。',
          terminal: ['$ asterlink diagnose'],
        },
      ],
      note: {
        kind: 'tip',
        text: '第一次在远程服务器上连接时，建议先在云服务商的网页控制台里开一个备用终端，万一远程连接出现问题也能操作。',
      },
    },
    {
      id: 'upgrade',
      title: '升级与卸载',
      steps: [
        {
          title: '查看当前版本',
          body: '运行 `asterlink version`；桌面也可以在“账户”页看到版本信息。',
          terminal: ['$ asterlink version', 'AsterLink 1.0.0'],
        },
        {
          title: '升级',
          body: '从下载页下载新版本，先删掉下载文件夹里的旧安装包，再用安装时的同一条命令装一次即可，记住的账号会保留。后台服务会自动重启，开启了开机自动连接的机器会重新连接。打开着的窗口会显示“AsterLink 已更新”，点“重新打开”即可。',
          terminal: [
            '# Ubuntu / Debian：',
            '$ sudo apt install ./AsterLink-*.deb',
            '# Fedora、Rocky Linux、AlmaLinux：',
            '$ sudo dnf install ./AsterLink-*.rpm',
            '# openSUSE：',
            '$ sudo zypper install --allow-unsigned-rpm ./AsterLink-*.rpm',
            '# 压缩包：解压新版本后，在解压出的文件夹里',
            '$ sudo ./install.sh',
          ],
          shot: 'linux/updated',
        },
        {
          title: '卸载',
          body: '按安装方式运行对应的命令。卸载时会先断开连接，把网络恢复到连接之前的样子。deb 的 `remove` 会保留记住的账号和设备标识，`purge` 一并删除；rpm 卸载会同时删除这些数据；压缩包的卸载脚本加 `--purge` 一并删除。',
          terminal: [
            '# Ubuntu / Debian（保留数据 / 一并删除）：',
            '$ sudo apt remove asterlink',
            '$ sudo apt purge asterlink',
            '# Fedora、Rocky Linux、AlmaLinux：',
            '$ sudo dnf remove asterlink',
            '# openSUSE：',
            '$ sudo zypper remove asterlink',
            '# 压缩包：',
            '$ sudo /usr/libexec/asterlink/uninstall.sh',
          ],
        },
        {
          title: '各用户自己的设置',
          body: '桌面应用的偏好（`~/.config/asterlink/`）和密钥环里记住的密码属于各个用户，卸载不会删除，需要时由该用户自己删除。',
        },
      ],
      note: {
        kind: 'tip',
        text: '删除数据后重新安装，会被当作一台新设备，可能暂时多占一个在线设备名额。',
      },
    },
  ],
  faq: [
    {
      q: '输入 sudo 的密码时屏幕上什么都没有，是卡住了吗？',
      a: '没有卡住。Linux 输入密码时不显示任何字符，照常输完按回车即可；提示密码不对时再输一次。',
    },
    {
      q: '提示“AsterLink 后台服务未运行”怎么办？',
      a: '运行 `sudo systemctl start asterlinkd` 启动后台服务，再重新运行刚才的命令；桌面上点“重新检测”。仍然不行时，用 `systemctl status asterlinkd` 查看原因。',
    },
    {
      q: '提示找不到 asterlink 命令（command not found）怎么办？',
      a: '说明还没装好：回到“第一步 下载安装”重新运行安装命令，留意安装过程中有没有报错。装好后命令在 /usr/bin/asterlink，无需重启。',
    },
    {
      q: '在远程服务器上连接，会断开 SSH 吗？',
      a: '不会。外部访问本机的连接按原路返回，连接、使用和断开的过程中 SSH 都保持不断。稳妥起见，第一次使用时仍建议在云服务商的网页控制台里留一个备用终端。',
    },
    {
      q: '连接后打不开云服务商的内网域名怎么办？',
      a: '连接期间域名解析都经过线路，云服务商只在内网能解析的名称（例如以 .internal 结尾的）会解析失败。需要访问这些地址时请先运行 `asterlink disconnect` 断开。',
    },
    {
      q: '桌面上看不到托盘图标怎么办？',
      a: 'GNOME 需要启用 AppIndicator 扩展（Ubuntu 已自带）。没有托盘的桌面上，关闭窗口即退出 AsterLink，“账户”页也会这样说明；从应用菜单可以随时重新打开。',
    },
    {
      q: '提示“本机的另一位用户正在使用 AsterLink”怎么办？',
      a: '同一时间只有一个登录。等对方退出登录，或由 root 运行 `sudo asterlink logout` 结束它，再重新登录。',
    },
    {
      q: '提示“检测到其他网络加速工具正在运行”怎么办？',
      a: '本机已有接管全部流量的隧道或加速工具时，AsterLink 不会连接，以免两者冲突。先关闭它再连接；只连公司或家里内网的组网工具不受影响。',
    },
    {
      q: '服务器上的 UDP 服务在连接后收不到回复？',
      a: '少数监听所有地址、并按普通方式回复的 UDP 服务，在连接期间的回复会经过线路，外部客户端收不到正确的回复。常见的 DNS 服务器不受影响；遇到这种情况，请把该服务绑定到具体的 IP 地址。',
    },
  ],
};

export const platforms: Record<PlatformId, Platform> = { windows, macos, android, ios, linux };

/** The questions every platform answers, with that platform's own button names. */
export function commonFaq(id: PlatformId): Faq[] {
  const mobile = id === 'android' || id === 'ios';
  const where = mobile ? '“我的”页' : '“账户”页';
  return [
    {
      q: '提示没有套餐、套餐已到期或流量用尽怎么办？',
      a: '到网站的[套餐与订阅](/plans)购买或续费，回到 AsterLink 会自动同步，不需要重新登录。',
    },
    {
      q: '提示“已达到同时在线设备上限”怎么办？',
      a: `先在其他设备上断开连接或退出登录，再回来重新连接。同时在线的设备数以套餐为准，可以在[总览](/dashboard)页查看。`,
    },
    {
      q: '连上了但打不开网页怎么办？',
      a: `先换一条线路再试。仍然不行，请在${where}点“复制诊断信息”，再到“我的工单”提交，把诊断信息粘贴进去。`,
    },
    {
      q: '忘记密码怎么办？',
      a: '在登录页点“忘记密码”，或直接打开网站的[找回密码](/forgot-password)页面。',
    },
    {
      q: '换了手机或电脑怎么办？',
      a: `在新设备上用同一个账号登录即可。旧设备请退出登录，释放设备名额。`,
    },
    {
      q: '为什么流量比预期用得快？',
      a: '线路有“线路倍率”，倍率 1.5× 表示用掉 1 GB 会按 1.5 GB 扣减。连接页的“按倍率计”显示的就是实际扣减的流量。',
    },
  ];
}

export function faqFor(id: PlatformId): Faq[] {
  return [...platforms[id].faq, ...commonFaq(id)];
}

// ---- inline text ----------------------------------------------------------------------------

export type Inline =
  | { type: 'text'; text: string }
  | { type: 'strong'; text: string }
  | { type: 'code'; text: string }
  | { type: 'link'; text: string; href: string };

/** Splits a guide text into plain, emphasised, command and linked pieces. */
export function parseInline(text: string): Inline[] {
  const out: Inline[] = [];
  const pattern = /\*\*([^*]+)\*\*|\[([^\]]+)\]\(([^)]+)\)|`([^`]+)`/g;
  let last = 0;
  for (const match of text.matchAll(pattern)) {
    if (match.index > last) out.push({ type: 'text', text: text.slice(last, match.index) });
    if (match[1] !== undefined) out.push({ type: 'strong', text: match[1] });
    else if (match[4] !== undefined) out.push({ type: 'code', text: match[4] });
    else out.push({ type: 'link', text: match[2], href: match[3] });
    last = match.index + match[0].length;
  }
  if (last < text.length) out.push({ type: 'text', text: text.slice(last) });
  return out;
}

/** Every piece of visible text of a platform's guide (the copy checks read this). */
export function guideTexts(id: PlatformId): string[] {
  const platform = platforms[id];
  const texts = [platform.name, platform.device];
  for (const section of platform.sections) {
    texts.push(section.title);
    if (section.note) texts.push(section.note.text);
    for (const step of section.steps) {
      texts.push(step.title, step.body);
      // The commands and notes of a terminal are ours; what it prints is the program's.
      for (const line of parseTerminal(step.terminal ?? []))
        if (line.kind === 'command' || line.kind === 'comment') texts.push(line.text);
    }
  }
  for (const item of faqFor(id)) texts.push(item.q, item.a);
  return texts;
}

/** Every command a platform's guide writes: the `…` in its texts and the "$ …" of its terminals. */
export function guideCommands(id: PlatformId): string[] {
  const commands = guideTexts(id).flatMap((text) =>
    parseInline(text)
      .filter((part) => part.type === 'code')
      .map((part) => part.text),
  );
  for (const section of platforms[id].sections)
    for (const step of section.steps)
      for (const line of parseTerminal(step.terminal ?? []))
        if (line.kind === 'command') commands.push(line.text);
  return commands;
}

/** The circled numbers ①–⑨ a text names, in ascending order (they point at a picture's marks). */
export const markDigits = '①②③④⑤⑥⑦⑧⑨';
export function markNumbers(text: string): number[] {
  const found = new Set<number>();
  for (const char of text) {
    const at = markDigits.indexOf(char);
    if (at >= 0) found.add(at + 1);
  }
  return [...found].sort((a, b) => a - b);
}

// ---- choosing the platform ------------------------------------------------------------------

export const isPlatformId = (value: string | null | undefined): value is PlatformId =>
  !!value && (platformIds as string[]).includes(value);

/**
 * The platform of a browser's User-Agent. An iPad's Safari reports a Mac, so it lands on macOS
 * (the iPad is not supported either way); a Linux desktop (X11 or Wayland browsers say "Linux" or
 * "X11"; Android says Linux too and is checked first) gets Linux; anything unknown gets Windows.
 */
export function detectPlatform(userAgent: string): PlatformId {
  if (/iPhone|iPod/i.test(userAgent)) return 'ios';
  if (/Android/i.test(userAgent)) return 'android';
  if (/Macintosh|Mac OS X|iPad/i.test(userAgent)) return 'macos';
  if (/\bLinux\b|\bX11\b/i.test(userAgent) && !/CrOS/i.test(userAgent)) return 'linux';
  return 'windows';
}

/**
 * Where an old guide address with ?platform=x goes now (handoff_seo.md D5): a known platform to its
 * own page, anything else to the overview. Null when the address has no platform parameter.
 */
export function legacyGuideTarget(param: string | string[] | undefined): string | null {
  if (param === undefined) return null;
  const value = Array.isArray(param) ? param[0] : param;
  return isPlatformId(value) ? guidePath(value) : '/guide';
}

/** What the page knows about a released client (the version only; nothing else leaves the server). */
export type GuideDownloads = Record<
  'windows' | 'macos' | 'android' | 'ios' | 'linux',
  { version: string } | null
>;

export function downloadAvailable(id: PlatformId, downloads: GuideDownloads): boolean {
  return downloads[platforms[id].downloadKey] !== null;
}
