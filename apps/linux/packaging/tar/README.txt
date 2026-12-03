AsterLink for Linux @ASTERLINK_VERSION@（@ASTERLINK_MACHINE@）

适用于没有 apt、dnf 或 zypper 安装包可用的 Linux 系统。Ubuntu、Debian 请优先使用 .deb；
Rocky、AlmaLinux、Fedora、openSUSE 请优先使用 .rpm。

系统要求：使用 systemd 的 Linux（systemd 239 或更新，Linux 4.18 或更新），需要虚拟网卡设备 /dev/net/tun。

安装（在解压后的文件夹内）：
  sudo ./install.sh

桌面：安装后从应用菜单打开 AsterLink。桌面应用需要 X11 图形库和中文字体（例如 Noto Sans CJK），
大多数桌面系统已经安装；服务器不需要。

命令行：
  asterlink login        登录
  asterlink nodes        查看线路
  asterlink use 1        选择线路
  asterlink connect      连接
  asterlink status       查看状态
  asterlink disconnect   断开
  asterlink --help       全部命令

非 root 用户通过 SSH 使用时，需要先加入 asterlink 用户组：
  sudo usermod -aG asterlink 用户名
（重新登录后生效）

卸载：
  sudo /usr/libexec/asterlink/uninstall.sh            卸载程序，保留本机保存的数据
  sudo /usr/libexec/asterlink/uninstall.sh --purge    卸载并删除本机保存的数据

使用帮助：@ASTERLINK_WEBSITE@
