<h1 align="center">QQMusic<sup>♫</sup> Chat&nbsp;Exporter</h1>

<p align="center">
  备份 QQ 音乐私信，随时离线搜索。
</p>

<p align="center">
  <a href="https://www.python.org/downloads/" title="下载 Python"><kbd>&nbsp;🐍&nbsp; <b>Python 3.8+</b>&nbsp;</kbd></a>
  <a href="export_from_har.py" title="查看导出脚本"><kbd>&nbsp;◇&nbsp; <b>纯标准库</b>&nbsp;</kbd></a>
  <a href="#导出文件" title="查看导出格式"><kbd>&nbsp;↓&nbsp; <b>HTML · JSON · CSV · TXT</b>&nbsp;</kbd></a>
  <a href="LICENSE" title="查看 MIT 许可证"><kbd>&nbsp;✓&nbsp; <b>MIT</b>&nbsp;</kbd></a>
</p>

<p align="center">
  <a href="#快速开始"><strong>▶&nbsp;快速开始</strong></a>&nbsp;
  <a href="docs/har.md">准备&nbsp;HAR</a>&nbsp;
  <a href="#命令行参数" title="命令行参数">参数</a>&nbsp;
  <a href="#隐私与联网" title="隐私与联网">隐私</a>&nbsp;
  <a href="#常见问题" title="常见问题">问答</a>
</p>

<!-- 更新预览图时，将下面两个 jsDelivr 链接中的版本号替换为新图片的提交 SHA。 -->
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/Zagadka-3906/qqmusic-chat-exporter@5e4307c3f3311d8d1980831eb20cb939dab7d8fc/docs/preview-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="https://cdn.jsdelivr.net/gh/Zagadka-3906/qqmusic-chat-exporter@5e4307c3f3311d8d1980831eb20cb939dab7d8fc/docs/preview.png">
  <img src="docs/preview.png" alt="聊天记录预览。神椿市食堂把单曲循环听成了 99 碗咖喱乌冬，可不发来「单曲续碗」梗图。图片未显示时，可点下方链接查看原图。">
</picture>

<p align="center">
  <sub>虚构会话 &nbsp;·&nbsp; <a href="docs/preview.png">浅色原图</a> &nbsp;·&nbsp; <a href="docs/preview-dark.png">深色原图</a> &nbsp;·&nbsp; <a href="docs/kafu-udon.png">「单曲续碗」梗图</a></sub>
</p>

## 快速开始

准备 [Python](https://www.python.org/downloads/) 和一份包含本人私信请求的 HAR 文件。脚本只用标准库，无需安装第三方包。还没有 HAR？请先阅读 [MuMu 与 Reqable 操作指南](docs/har.md)。

> [!IMPORTANT]
> HAR 可能包含登录凭据。请把它和备份放在仓库外的私人目录，勿上传到 GitHub 或附在 Issue 中。导出只接受新目录或空目录，不会覆盖旧记录或复用其他会话的图片。

在 GitHub 上选择 **Code → Download ZIP** 并解压，在 [`export_from_har.py`](export_from_har.py) 所在目录打开终端。示例中的 `qqmusic-private` 和项目目录同级，路径可按需替换。Windows 上也可用 `py`，macOS 和 Linux 上可用 `python3`。

**1. 确认会话**　这条命令只读取本地 HAR，不联网。列表按首次出现的顺序显示候选会话序号和请求次数，不显示账号或昵称。

```bash
python export_from_har.py "../qqmusic-private/captured.har" --list
```

**2. 导出对话**　脚本会联网向 QQ 音乐请求历史消息，并下载允许的聊天图片和卡片封面。若有多个候选会话，输入序号选择一个，直接回车取消。

```bash
python export_from_har.py "../qqmusic-private/captured.har" -o "../qqmusic-private/chat-01"
```

**3. 打开备份**　双击 `chat-01/chat_history.html`，输入关键词搜索正文或分享卡片，按日期筛选、切换浅色/深色模式，或点击「只看图片」后在灯箱中用方向键与 `Esc` 翻看原图。核对正文、起止时间和图片下载结果，再清理不再需要的 HAR 副本。

**默认隐藏身份信息。** 页面用「我」「对方」或「系统」标记消息来源。正文、时间和图片仍会保留，文件未经加密。要保留昵称、头像和原始消息，可按下方说明选择完整备份。

## 导出文件

| 文件 | 适合做什么 | 包含的内容 |
| --- | --- | --- |
| `chat_history.html` | 回看对话 | 聊天气泡、精确到秒的本地时间、图片和分享卡片 |
| `chat_history.txt` | 快速查找文字 | 时间、发送方、正文、图片路径或卡片标题 |
| `chat_history.csv` | 用表格分析 | UTF-8 BOM 编码，包含发送方、类型、正文、标题、本地图片路径等列 |
| `chat_history.json` | 编写脚本处理 | 消息统计和整理后的 `messages` 数组 |
| `raw_messages.json` | 保留接口字段 | 仅完整备份生成，包含合并、去重和排序后的原始消息对象 |
| `images/` | 保存媒体 | 成功下载的图片和卡片封面，完整备份还会尝试下载头像 |

迁移时请保留整个目录。HTML 只从 `images/` 读取图片。跳过下载或下载失败时，页面显示「图片未下载」，不会尝试联网补图。

<details>
<summary><strong>如何保留昵称、头像、账号标识和原始消息？</strong></summary>

仅在需要完整个人备份时添加 `--include-private`。它会保留接口返回的昵称、会话 ID、消息 ID、账号标识和媒体地址，并额外写入 `raw_messages.json`。这些文件可能包含带访问参数的链接，请勿分享。HTML 在两种模式下都不会嵌入远程图片地址或可点击的外部卡片链接。

```bash
python export_from_har.py "../qqmusic-private/captured.har" --include-private -o "../qqmusic-private/private-01"
```

加上 `--no-images` 可以跳过媒体下载。完整备份中的原始消息和链接仍会保存。

</details>

<details>
<summary><strong>怎样核对一份备份是否完整？</strong></summary>

- **核对时间范围。** HTML 页首显示首条和末条消息的时间。对照应用里能看到的几条旧消息，确认导出了预期的会话和时间段。能取回多少历史消息取决于服务端的返回结果。
- **核对消息数。** `chat_history.json` 中的 `total_messages` 应等于 `messages` 数组的长度。单条消息包含 `index`、`time`、`sender_name`、`type`、`text`、`title` 和 `image_local` 等字段。
- **核对图片。** `total_images` 只统计图片消息。`images_downloaded` 和 `images_failed` 还统计卡片封面，不统计头像。运行时加了 `--no-images`，后两项都会是 0。要找缺少本地文件的图片，可检查 `type` 为 `image` 且 `image_local` 为空的记录。

</details>

## 命令行参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `har` | `captured.har` | HAR 文件路径，省略时从当前工作目录读取 |
| `-o`、`--output` | `./output` | 不存在时自动创建，已有目录必须为空 |
| `--list` | 关闭 | 本地列出会话后退出，不验证登录态 |
| `--session-index N` | 交互选择 | 多会话时指定第 N 个，序号从 1 开始 |
| `--no-images` | 关闭 | 跳过图片、头像和封面下载，仍会联网拉取消息 |
| `--include-private` | 关闭 | 保留昵称、标识、链接及原始消息，允许下载头像 |
| `--page-size N` | `100` | 分页拉取时每页请求的消息条数 |
| `--delay 秒数` | `0.08` | 相邻两页之间的等待时间，单位为秒 |
| `--workers N` | `16` | 并发下载图片的线程数 |
| `-h`、`--help` | — | 查看命令帮助并退出 |

<details>
<summary><strong>示例 · 选择第二个会话、跳过图片或降低请求频率</strong></summary>

按 `--list` 的结果选择第二个会话，跳过媒体下载。

```bash
python export_from_har.py "../qqmusic-private/captured.har" --session-index 2 --no-images -o "../qqmusic-private/chat-02"
```

使用 4 个下载线程，每页拉取 50 条，翻页前等待半秒。

```bash
python export_from_har.py "../qqmusic-private/captured.har" --workers 4 --page-size 50 --delay 0.5 -o "../qqmusic-private/chat-03"
```

</details>

## 隐私与联网

| 阶段 | 数据去向 |
| --- | --- |
| 列出会话 | `--list` 仅在本地解析，显示序号和请求次数。发现多个账号或无法确认当前账号时停止。 |
| 拉取历史 | 登录信息只随发往 `https://u.y.qq.com/cgi-bin/musicu.fcg` 的请求发送。脚本拒绝 HTTP 重定向，Cookie 也被设置为[不随跳转传递](https://docs.python.org/3/library/urllib.request.html#urllib.request.Request.add_unredirected_header)。 |
| 下载媒体 | 仅通过 HTTPS 请求下列图片域名及其子域名，不携带 HAR 的 Cookie，不跟随重定向。图片服务器能看到请求来源 IP。 |
| 查看备份 | HTML 没有外部依赖。图片使用本地路径，搜索、筛选和放大都在浏览器中完成。 |

允许的媒体域名为 `qpic.cn`、`qlogo.cn`、`gtimg.cn`、`gtimg.com`、`y.qq.com` 和 `music.qq.com`。如果只想拉取消息，请添加 `--no-images`。

> [!CAUTION]
> **隐藏身份字段后，备份仍然属于私人数据。** 聊天正文、分享标题、系统提示、照片及其元数据可能透露身份。脚本不会改写这些内容。新版本的保护只适用于重新导出的文件，旧版 HTML 仍可能加载远程图片。

- **反馈问题**时只提供系统、Python 版本、操作步骤和必要的错误信息。脚本隐藏路径、账号和响应正文，但终端截图可能包含输入命令、目录名等信息。
- **使用 CSV** 时，脚本会给疑似公式的字段添加单引号前缀。表格应用对[公式文本](https://owasp.org/www-community/attacks/CSV_Injection)的处理不同，建议按文本导入。原始正文可在 JSON 中查阅。
- **提交代码**前用 `git status --short` 和 `git diff --cached --name-only` 核对文件。[忽略规则](.gitignore)已覆盖常见抓包、导出文件和压缩包，但无法保护任意改名的副本或[已被跟踪的文件](https://git-scm.com/docs/gitignore)。

## 常见问题

### 为什么列表里没有目标会话？

脚本只识别 HAR 中匹配的私信历史请求。只访问私信列表可能没有触发请求。请确认在目标聊天窗口向上翻过历史消息，再按[输入检查清单](docs/har.md#检查输入)核对文件。

### 能列出会话，为什么导出时报错？

`--list` 能确认文件可解析。登录态是否有效，需要联网请求才能判断。先检查网络和账号登录状态，确认 HAR 只来自一个账号。若仍失败，可能是接口或请求格式变化。请勿公开完整响应。

### 为什么同一个人可能出现两次？

首屏和翻页请求有时使用不同的标识。缺少可靠的对应关系时，脚本会分开列出候选会话，避免把两个联系人合并。请按打开会话的顺序和请求次数判断，无法确认时建议只记录目标会话。

### 为什么图片变小了，或者显示未下载？

脚本优先尝试原图，失败后会尝试其他尺寸或缩略图。地址不在允许范围、需要跳转、链接失效或图片格式无法识别时，脚本会跳过该资源。已生成的页面不会自行重新下载。

### 中途停止后能接着导出吗？

消息分页没有断点续传。请保留需要的旧文件，改用 `-o` 指定新目录重试。为避免混入旧图片，脚本不会向非空目录继续写入。

<details>
<summary><strong>技术说明 · 从 HAR 到本地备份</strong></summary>

1. `parse_har` 识别 `musics.fcg` 或 `musicu.fcg` 的请求体，支持明文 JSON 和 Base64 编码的 zlib 压缩数据。它从首个匹配的 `music.privateMsg.PrivateMsgRead.GetMessage` 请求读取登录信息，并汇总候选会话。
2. `resolve_session_meta` 先请求最近 20 条消息来补充联系人信息。`fetch_all_messages` 从最新一页开始，以每页最早消息的 `id` 作为下一页的 `last_id`。
3. 当服务端标记已到末页、返回空页、没有新增消息或翻页游标不再变化时，脚本停止翻页。脚本只保留 `id` 非空的消息，按 `id` 去重后再按 `sort_time`、`time`、`id` 排序。
4. `export_all` 按所选模式处理身份信息和媒体，并生成四种阅读和分析格式。实际可获取的记录范围和图片质量取决于接口返回及链接是否仍然有效。

</details>

<details>
<summary><strong>开发者 · 运行离线隐私测试</strong></summary>

在项目根目录执行以下命令。测试使用虚构 HAR、模拟响应和临时目录，覆盖跳转拦截、目录隔离、日志和身份信息处理、CSV 公式及媒体访问等行为。

```bash
python -m unittest discover -s tests -v
```

</details>

## 使用范围与许可

本项目是非官方工具，仅用于备份本人有权访问和保存的私信。请尊重对话参与者的隐私，遵守平台规则。分享卡片展示标题和描述，工具不下载歌曲音频。

代码按 [MIT 许可证](LICENSE) 发布。
