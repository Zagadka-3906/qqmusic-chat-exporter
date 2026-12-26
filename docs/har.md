[← 返回项目首页](../README.md)　/　[直接检查已有 HAR](#检查输入)

# 准备 QQ 音乐私信 HAR

HAR 是记录网络请求的文件。导出器需要其中的私信请求来识别登录信息和目标会话，后续历史记录由脚本联网读取。采集时只需触发历史消息加载，无需手动翻到聊天开头。

> [!WARNING]
> 仅在自己控制的设备上处理本人账号的数据。HAR 可能带有 Cookie、认证信息和聊天内容。请勿上传到在线解析网站、公开仓库或问题反馈，也不要使用他人提供的 HAR。

## 准备目录

建议在本机不自动同步的私人位置，按下面的方式将代码和数据分开。后续命令都在项目根目录执行。

```text
工作目录/
├── qqmusic-chat-exporter/
│   ├── README.md
│   └── export_from_har.py
└── qqmusic-private/
    ├── captured.har
    └── chat-01/             # 自动创建
```

已有文件可以直接放到 `qqmusic-private` 中，保留原文件名也可以。运行命令时请相应替换路径，然后跳到[检查输入](#检查输入)。

## 在模拟器中准备文件

下面以 [MuMu 模拟器](https://mumu.163.com/) 的 Android 12 实例和 [Reqable Android 版](https://reqable.com/zh-CN/download) 为例。不同版本的菜单、端口和保存位置可能不同。运行导出脚本本身不依赖模拟器或 ADB。

### 1. 准备独立环境

1. 新建一个专用模拟器实例，安装 QQ 音乐和 Reqable。避免在该实例上登录无关账号。
2. 在模拟器里直接使用 Reqable 时，选择[独立模式](https://reqable.com/zh-CN/docs/getting-started/collaboration/)。按照应用内的「证书管理」和[官方证书指南](https://reqable.com/zh-CN/docs/getting-started/installation/)检查该实例的 HTTPS 调试配置。
3. 证书会改变设备的信任设置。Android 7 及以上版本默认仅对系统证书信任 HTTPS 调试流量；以 MuMu 模拟器 12（Android 12）为例，需在模拟器「设备设置」中开启 **Root 权限**与 **系统盘可写** 后重启实例，再按 Reqable 应用内「证书管理 → Root 设备」的指引安装系统证书（或使用 Reqable 桌面端一键配置）。若当前环境不支持，请勿在日常使用的主力手机上盲目修改系统分区或安装来历不明的证书。

### 2. 只记录目标会话

1. 在开始记录之前，先登录自己的 QQ 音乐账号。一次 HAR 只使用一个账号，建议只打开一个目标会话。
2. 在 Reqable 的应用筛选中仅选择 QQ 音乐，开始记录。进入目标私信，向上翻动一两页，等较早的消息加载出来。
3. 回到 Reqable，立即停止记录。确认能看到历史消息请求后，导出为 HAR，记下实际文件名和保存位置。若只能看到连接信息或 TLS 握手失败，请先检查调试环境。
4. 使用本地文件传输，将 HAR 保存为仓库外的 `qqmusic-private/captured.har`。可使用模拟器的共享文件夹，也可以使用下面的 ADB 方式。

<details>
<summary><strong>可选 · 用 ADB 从模拟器复制到电脑</strong></summary>

如果使用 [Android SDK Platform Tools 中的 ADB](https://developer.android.com/tools/adb?hl=zh-cn)，先确保终端能找到 `adb` 命令。也可将命令中的 `adb` 替换为模拟器自带的可执行文件路径。

先在电脑上新建 `qqmusic-private` 文件夹。下例假设该实例的 ADB 地址为 `127.0.0.1:16384`，文件保存在 `/sdcard/Download/Reqable/`。请以模拟器和 Reqable 中显示的实际值为准。

```bash
adb connect 127.0.0.1:16384
adb devices
adb -s 127.0.0.1:16384 shell "ls /sdcard/Download/Reqable/*.har"
```

确认设备和文件名，替换下面的 `example.har`。如果电脑上已存在 `captured.har`，请换用新文件名，避免覆盖。

```bash
adb -s 127.0.0.1:16384 pull "/sdcard/Download/Reqable/example.har" "../qqmusic-private/captured.har"
adb disconnect 127.0.0.1:16384
```

</details>

## 检查输入

在 `export_from_har.py` 所在目录执行下面的命令。它只读取本地文件，不会联系 QQ 音乐。

```bash
python export_from_har.py "../qqmusic-private/captured.har" --list
```

| 终端结果 | 下一步 |
| --- | --- |
| 出现序号和请求次数 | 按首次出现的顺序确认目标后，回到[快速开始](../README.md#快速开始)导出。列表不显示联系人身份。 |
| 找不到 HAR 文件 | 确认当前工作目录、文件名和扩展名。路径含空格时请保留引号。 |
| HAR 格式有误 | 检查文件是否完整导出为 HAR，确认没有把压缩包或其他会话文件直接改名。 |
| 未找到私信请求 | 确认记录期间打开过具体会话并加载了较早的消息。请求需要带有可解析的请求体，仅有 URL 或响应内容不够。 |
| 多个账号或无法确认当前账号 | 检查该文件是否只记录一个账号，且私信请求带有账号信息。 |
| 目标会话缺失或不确定 | 单独为该会话重新准备一份 HAR，避免把不同联系人的请求混在一起。 |

<details>
<summary><strong>输入检查清单 · 只在本地查看</strong></summary>

- 文件是 UTF-8 JSON，根节点下有 `log.entries` 数组。
- 目标 HTTPS 请求指向 QQ 音乐接口，例如 `u6.y.qq.com/cgi-bin/musics.fcg` 或 `u.y.qq.com/cgi-bin/musicu.fcg`，且 `request.postData.text` 中有请求体。脚本支持明文 JSON 和 Base64 编码的 zlib 压缩数据。
- 请求体包含账号字段 `comm.qq` 或 `comm.uin`，以及 `music.privateMsg.PrivateMsgRead` 模块的 `GetMessage` 调用，参数中有 `session_id` 或 `user_id`。
- 某些工具会在导出 HAR 时[移除敏感请求头](https://developer.chrome.com/docs/devtools/network/reference#save-as-har)。列出会话成功只代表脚本能解析会话标识，无法证明登录信息完整或仍然有效。

</details>

## 完成后清理

确认导出内容和图片可用后，清除不再需要的抓包记录、模拟器下载目录和共享文件夹中的 HAR 副本。关闭调试代理，移除为这次操作添加的证书，或删除不再使用的专用实例。请将长期保留的聊天备份放在有访问控制的目录中。

[返回快速开始](../README.md#快速开始) · [查看隐私与联网说明](../README.md#隐私与联网)
