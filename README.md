# QQMusic Chat Exporter — QQ 音乐私信全量聊天记录导出工具

一键将手机 **QQ 音乐** 的私信聊天记录（文字、精确到秒的时间戳、**无损高清原图**、歌曲/卡片分享）全量导出到本地，生成支持**关键词搜索、按日期筛选、只看图片、点击放大原图**的离线 `HTML` 图文聊天记录，以及 `JSON`、`CSV`、`TXT` 备份。

> **为什么需要这个工具？**
> 1. QQ 音乐官方未提供私信导出功能，且 PC 端 / 网页版均未开放私信入口。
> 2. 即使手机已 Root，QQ 音乐本地 SQLite 数据库（`im_session_message_table`）也**仅缓存每个会话最新的约 50 条消息**，上滑加载的云端历史消息不会落盘。
> 3. 传统的 ADB / 无障碍自动翻屏截图方案速度极慢、只能截到被裁切的聊天气泡缩略图，且图片未加载完时容易截到聊天背景。

---

## 核心特性

- **极速全量**：直接复用你本机合法登录态调用分页接口（每页 100 条），约 **400 条/秒**，近 10 万条记录实测 5 分钟内全部拉完并下完全部原图。
- **无损原图**：直接获取服务端返回的高清原图直链（`meta_data.url`），16 线程并发下载并支持断点续传。
- **精确无漏**：按服务端唯一 `message_id` 去重、按微秒级 `sort_time` 严格排序，每条消息附带精确到秒的时间戳。
- **纯 Python 标准库，零第三方依赖**：Python 3.8+ 开箱即用，无需 `pip install` 任何依赖包。
- **100% 本地运行**：脚本仅从你本地导出的 `.har` 文件读取登录态，绝不向任何第三方服务器上传数据。

---

## 技术原理简述

1. QQ 音乐移动端拉取私信历史记录的接口为 `https://u6.y.qq.com/cgi-bin/musics.fcg`（内部 `module` 为 `music.privateMsg.PrivateMsgRead`，`method` 为 `GetMessage`），请求体经过 Base64 + zlib 压缩，且默认在 `comm` 中携带 `"br": "1"`（返回 Brotli 压缩流）。
2. 当从抓包 HAR 中提取当前账号的 `comm` 与 `Cookie` 后，移除 `comm["br"]` 并请求明文端点 `https://u.y.qq.com/cgi-bin/musicu.fcg`，即可直接获得**纯明文 JSON** 响应。
3. 使用上一页最早一条消息的 `id` 作为下一页的 `last_id`，配合 `"order": -1, "size": 100`，循环拉取直至服务端返回 `has_more = 0`，即可完整回溯至会话第一条消息。

---

## 完整操作步骤（推荐：电脑模拟器方案，不碰主力机）

> **为什么推荐在电脑 Android 模拟器里抓一次包？**
> Android 7+ 默认不信任用户级 CA 证书，而 QQ 音乐的私信接口要求系统级 CA 信任。如果你的主力手机未 Root 或是**临时 Root（重启会失效）**，在电脑上用模拟器完成这一步**只需几分钟，且完全不影响主力机**。

### 环境准备
- 电脑安装 **Python 3.8+**
- 电脑安装 **ADB**（Android Platform Tools，或直接使用模拟器自带的 `adb`）

---

### 第一步：在模拟器中抓取一次私信请求的 HAR 文件

#### 1. 安装并配置 MuMu 模拟器 12（Android 12）
1. 下载安装 [MuMu 模拟器 12](https://mumu.163.com/)，新建一个 **Android 12** 实例。
2. 点击模拟器右上角菜单 → **设备设置**：
   - **磁盘** → 开启 **“系统盘可写”**
   - **其他** → 开启 **“Root 权限”**
3. 按提示重启一次模拟器。

#### 2. 安装 QQ 音乐与 Reqable
1. 在模拟器内安装 **QQ 音乐**，扫码登录你自己的账号。
2. 下载 [Reqable Android 版](https://reqable.com/) APK 拖入模拟器安装。

#### 3. 将 Reqable 根证书安装到模拟器系统证书目录
1. 打开模拟器内的 **Reqable** → 左上角菜单 → **证书管理** → **安装根证书到本机** → 切换到 **Root 设备** 标签页。
2. 点击页面中的 `<hash>.0` 文件链接（例如 `xxxxxxxx.0`），将其下载到模拟器的 `/sdcard/Download/Reqable/` 目录。
3. 在电脑终端连接 MuMu 模拟器的 ADB（默认端口 `16384`）并切换 Root 权限，将证书复制到 `/system/etc/security/cacerts/`：

```bash
# 连接 MuMu 模拟器（如使用模拟器自带 adb，可替换为对应的 adb.exe 路径）
adb connect 127.0.0.1:16384
adb -s 127.0.0.1:16384 root
adb connect 127.0.0.1:16384

# 查看刚下载的 .0 证书文件名（请将下面的 CERT_NAME 替换为实际文件名）
adb -s 127.0.0.1:16384 shell "ls /sdcard/Download/Reqable/*.0"

# 复制到系统证书目录并对齐权限与 SELinux 标签
adb -s 127.0.0.1:16384 shell "
  CERT=$(ls /sdcard/Download/Reqable/*.0 | head -n 1)
  NAME=$(basename \"$CERT\")
  mount -o rw,remount / 2>/dev/null || mount -o rw,remount /system 2>/dev/null
  cp \"$CERT\" \"/system/etc/security/cacerts/$NAME\"
  chmod 644 \"/system/etc/security/cacerts/$NAME\"
  chown root:root \"/system/etc/security/cacerts/$NAME\"
  chcon u:object_r:system_file:s0 \"/system/etc/security/cacerts/$NAME\" 2>/dev/null
  ls -laZ \"/system/etc/security/cacerts/$NAME\"
"
```

> 可在模拟器「设置 → 安全 → 加密与凭据 → 信任的凭据 → 系统」中确认出现 `Reqable CA` 即表示安装成功。

#### 4. 抓包并导出 HAR
1. 打开 **Reqable** → 顶部筛选应用仅勾选 **QQ 音乐** → 点击右下角 **▶ 开始抓包**（VPN 模式）。
2. 先将模拟器里的 **QQ 音乐** 从后台划掉重开一次（确保重新读取系统证书），然后进入你想导出的**私信聊天窗口**，**向上翻 1~2 页**加载出历史消息。
3. 切回 **Reqable** 停止抓包 → 点击右上角菜单 → **导出为 HAR 文件**（默认保存到 `/sdcard/Download/Reqable/`）。
4. 将 HAR 文件拉取到电脑当前项目目录并重命名为 `captured.har`：

```bash
# 查看导出的 HAR 路径
adb -s 127.0.0.1:16384 shell "ls /sdcard/Download/Reqable/*.har"

# 拉取到电脑（请替换为实际文件名）
adb -s 127.0.0.1:16384 pull /sdcard/Download/Reqable/xxx.har captured.har
```

> *(备选)* 如果你手头有 **已永久 Root 的真机**（已通过 Magisk/KernelSU 模块安装 Reqable/mitmproxy 系统证书）或 **iOS 设备**（官方原生支持信任自定义 CA 证书），同样只需抓 1~2 页私信并导出 HAR 文件即可，后续步骤完全一致。

---

### 第二步：运行脚本一键全量导出

将本项目下载到电脑后，把刚才拉取的 `captured.har` 放到同目录下，运行：

```bash
python export_from_har.py captured.har
```

运行完成后，**模拟器和 Reqable 即可关闭**。脚本会自动完成全部历史消息分页拉取、16 线程并发下载全部无损原图，并在 `./output/` 目录生成：

```text
output/
├── chat_history.html   # 图文聊天视图（支持搜索、日期筛选、只看图片、点击放大原图）
├── chat_history.txt    # 清爽纯文本版
├── chat_history.csv    # UTF-8 BOM 表格（Excel 直接打开不乱码）
├── chat_history.json   # 完整结构化数据
├── raw_messages.json   # 服务端原始消息数组备份
└── images/             # 全部无损原图、卡片封面及双方头像
```

---

### 常用命令行参数

```bash
# 仅查看 HAR 中检测到了哪些私信会话（不拉取）
python export_from_har.py captured.har --list

# 指定导出目录
python export_from_har.py captured.har -o ./my_backup

# 仅导出文字与图片链接，不下载原图
python export_from_har.py captured.har --no-images

# 调整下载线程数或翻页间隔（如遇限流可适当调大 --delay）
python export_from_har.py captured.har --workers 8 --delay 0.2

# 当 HAR 中包含多个会话时，直接指定导出第 N 个会话
python export_from_har.py captured.har --session-index 1
```

---

## 常见问题

1. **提示“未在 HAR 文件中找到 QQ 音乐私信请求”？**
   - 检查抓包前是否重开了 QQ 音乐 App；
   - 检查 Reqable 里抓到的 `u6.y.qq.com` 请求是否为明文解密状态（不是 TLS 握手失败）；
   - 确保抓包期间确实进入了目标聊天界面并向上翻动加载了历史记录。
2. **几万～十万条消息打开 `chat_history.html` 时稍慢？**
   - 单页 HTML 渲染接近 10 万个 DOM 节点时，浏览器首次加载需要等待 2~5 秒，加载完成后即可正常使用顶部的日期筛选、只看图片和关键词搜索功能。
3. **如何迁移备份给别人或存到网盘？**
   - 请将整个 `output/` 文件夹一起打包保存（`chat_history.html` 使用相对路径引用同目录下的 `images/` 文件夹）。

---

## 隐私与免责声明

- **请务必妥善保管并及时删除你的 `.har` 文件**：`.har` 文件包含你的账号登录 Cookie 与认证令牌，**绝对不要上传到 GitHub、网盘或发给他人**。
- 本项目仅限用于**备份个人合法聊天记录与技术学习交流**，请勿用于任何未授权的数据抓取或侵犯他人隐私的行为。使用本工具所产生的一切后果由使用者自行承担。
