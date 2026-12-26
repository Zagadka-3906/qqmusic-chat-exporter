#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QQ 音乐私信备份工具（纯 Python 标准库）。

从本人 HAR 读取登录信息，联网获取历史消息，生成仅引用本地图片的 HTML 及 JSON、CSV、TXT。
默认省略身份字段和原始消息。正文、时间与下载的图片仍属于私人数据。
"""

import argparse
import base64
import concurrent.futures
import csv
import datetime
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

API_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
MEDIA_DOMAINS = ("qpic.cn", "qlogo.cn", "gtimg.cn", "gtimg.com", "y.qq.com", "music.qq.com")


class ExportError(Exception):
    """只允许向终端输出不含用户数据的提示。"""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 返回 None 使 urllib 停止跳转。不信任响应提供的目标地址。
        return None


def open_request(req):
    return urllib.request.build_opener(NoRedirect()).open(req, timeout=20)


def media_url(url):
    """只请求已知的图片域名。旧 HTTP 地址升级为 HTTPS，拒绝账号、端口和异常主机。"""
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    host = parts.netloc.lower()
    if parts.scheme not in ("http", "https") or not re.fullmatch(r"[a-z0-9.-]+", host):
        return ""
    if not any(host == d or host.endswith("." + d) for d in MEDIA_DOMAINS):
        return ""
    return parts._replace(scheme="https", fragment="").geturl()


def try_inflate_post_body(post_data):
    """兼容 HAR 中直接明文 JSON 或 Base64 + zlib 压缩的请求体。"""
    text = (post_data or {}).get("text") or ""
    if not text:
        return None

    # 1. 尝试直接解析明文 JSON
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            return json.loads(stripped)
        except Exception:
            pass

    # 2. 尝试 Base64 解码 + 查找 zlib 头 (0x78 0x9c / 0x01 / 0xda)
    candidates = []
    if (post_data or {}).get("encoding") == "base64":
        try:
            candidates.append(base64.b64decode(text))
        except Exception:
            pass
    try:
        candidates.append(base64.b64decode(text.encode("ascii", errors="ignore")))
    except Exception:
        pass
    candidates.append(text.encode("latin1", errors="ignore"))

    for raw in candidates:
        if not raw:
            continue
        for sig in (b"\x78\x9c", b"\x78\x01", b"\x78\xda"):
            pos = raw.find(sig)
            if 0 <= pos <= 32:
                try:
                    return json.loads(zlib.decompress(raw[pos:]).decode("utf-8"))
                except Exception:
                    pass
    return None


def parse_har(har_path):
    """
    解析 HAR 文件，自动提取：
      - auth: {comm, cookie, user_agent, my_uin}
      - sessions: 抓包中出现过的所有私信目标列表
    """
    with open(har_path, "r", encoding="utf-8", errors="replace") as f:
        har = json.load(f)

    auth = None
    sessions = {}

    for entry in har.get("log", {}).get("entries", []):
        req = entry.get("request", {})
        if not re.fullmatch(
            r"https://u[0-9]*\.y\.qq\.com(?::443)?/cgi-bin/music[su]\.fcg(?:\?[^#]*)?",
            req.get("url", ""), re.IGNORECASE
        ):
            continue
        body_json = try_inflate_post_body(req.get("postData"))
        if not isinstance(body_json, dict) or "comm" not in body_json:
            continue

        # 查找任意调用了 music.privateMsg.PrivateMsgRead.GetMessage 的请求节点
        msg_req = None
        for k, v in body_json.items():
            if k == "comm" or not isinstance(v, dict):
                continue
            if (
                v.get("module") == "music.privateMsg.PrivateMsgRead"
                and v.get("method") == "GetMessage"
            ):
                msg_req = v
                break

        if not msg_req:
            continue

        comm = dict(body_json["comm"])
        my_uin = str(comm.get("qq") or comm.get("uin") or "").strip()
        if not my_uin:
            raise ExportError("无法确认当前账号，请重新准备单个账号的 HAR。")
        if auth is not None and my_uin != auth["my_uin"]:
            raise ExportError("HAR 中存在多个账号，请为每个账号单独准备文件。")
        if auth is None:
            hdrs = {h["name"].lower(): h["value"] for h in req.get("headers", [])}
            comm.pop("br", None)  # 关闭 Brotli，直接返回明文 JSON
            auth = {
                "comm": comm,
                "cookie": hdrs.get("cookie", ""),
                "user_agent": hdrs.get("user-agent", "Mozilla/5.0"),
                "my_uin": my_uin,
            }

        param = msg_req.get("param") or {}
        sid = str(param.get("session_id") or "").strip()
        uid = str(param.get("user_id") or "").strip()
        if not sid and not uid:
            continue

        # 合并同一个联系人的数字 UIN 与加密 UIN
        peer_uin = ""
        peer_enc_uin = ""
        if sid and "_" in sid:
            parts = sid.split("_", 1)
            if len(parts) == 2 and parts[1].isdigit():
                peer_uin = parts[1]
        if uid:
            if uid.isdigit():
                peer_uin = peer_uin or uid
            else:
                peer_enc_uin = uid

        # 只合并具有相同明确标识的请求，不能依据候选数量猜测联系人。
        key = ("session", sid) if sid else ("user", uid)
        session = sessions.setdefault(key, {
            "session_id": sid, "peer_uin": "", "peer_enc_uin": "", "request_count": 0,
        })
        session["peer_uin"] = session["peer_uin"] or peer_uin
        session["peer_enc_uin"] = session["peer_enc_uin"] or peer_enc_uin
        session["request_count"] += 1

    if auth is None:
        raise ExportError(
            "未在 HAR 文件中找到 QQ 音乐私信请求 (music.privateMsg.PrivateMsgRead.GetMessage)。\n"
            "请确认抓包时已打开目标聊天页面并向上翻动加载历史消息，且 HTTPS 已正确解密。"
        )

    return auth, list(sessions.values())


def fetch_page(auth, param, max_retries=5):
    payload = {
        "comm": auth["comm"],
        "req": {
            "module": "music.privateMsg.PrivateMsgRead",
            "method": "GetMessage",
            "param": param,
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(API_URL, data=body, headers=headers, method="POST")
            req.add_unredirected_header("Cookie", auth["cookie"])
            req.add_unredirected_header("User-Agent", auth["user_agent"])
            with open_request(req) as resp:
                raw = resp.read()
                res = json.loads(raw.decode("utf-8"))
            req_res = res.get("req", {})
            if req_res.get("code", -1) != 0:
                raise ExportError("私信接口返回错误，请检查登录状态和 HAR 是否有效。")
            data = req_res.get("data") or {}
            returned = (data.get("session") or {}).get("session_id")
            if returned and param.get("session_id") and str(returned) != param["session_id"]:
                raise ExportError("接口返回的会话与选择不一致，已停止导出。")
            return data
        except (OSError, ValueError, http.client.HTTPException) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
                if 300 <= exc.code < 400:
                    raise ExportError("已阻止接口重定向，未向跳转地址发送请求。") from None
            if attempt == max_retries:
                raise ExportError("请求失败，请检查网络连接和 HAR 文件。") from None
            wait = min(8.0, 0.8 * attempt)
            print(f"    [!] 第 {attempt} 次请求失败，{wait:.1f}s 后重试...", flush=True)
            time.sleep(wait)


def resolve_session_meta(auth, target):
    """通过拉取第 1 页最新消息，自动补齐 session_id、peer_uin、peer_nick 等元数据。"""
    first_user_id = target["peer_enc_uin"] or target["peer_uin"]
    param = {
        "user_id": first_user_id,
        "order": 1,
        "size": 20,
        "flag": 0,
        "ext": {"NeedPraiseInfo": "1"},
    }
    if target["session_id"]:
        param["session_id"] = target["session_id"]

    data = fetch_page(auth, param)
    sess = data.get("session") or {}
    msgs = data.get("messages") or []

    session_id = target["session_id"] or str(sess.get("session_id") or sess.get("id") or "").strip()
    peer_uin = target["peer_uin"]
    peer_enc_uin = target["peer_enc_uin"]
    peer_nick = ""
    my_uin = auth["my_uin"]

    # 从消息发送者里推导对方的数字 UIN 和昵称
    for m in msgs:
        fu = m.get("from_user") or {}
        uin = str(fu.get("uin") or "").strip()
        if uin and uin != my_uin:
            peer_uin = peer_uin or uin
            peer_enc_uin = peer_enc_uin or str(fu.get("encrypt_uin") or "").strip()
            peer_nick = peer_nick or str(fu.get("nick") or "").strip()
            break

    if not session_id and my_uin and peer_uin:
        session_id = f"{my_uin}_{peer_uin}"

    return {
        "session_id": session_id,
        "peer_uin": peer_uin,
        "peer_enc_uin": peer_enc_uin,
        "peer_nick": peer_nick or peer_uin or peer_enc_uin or "未知联系人",
    }


def fetch_all_messages(auth, session_info, page_size=100, delay_sec=0.08):
    all_by_id = {}
    page = 0
    last_id = None
    t0 = time.time()

    session_id = session_info["session_id"]
    peer_uin = session_info["peer_uin"]
    peer_enc_uin = session_info["peer_enc_uin"]

    while True:
        page += 1
        if last_id is None:
            param = {
                "user_id": peer_enc_uin or peer_uin,
                "order": 1,
                "size": page_size,
                "flag": 0,
                "ext": {"NeedPraiseInfo": "1"},
            }
            if session_id:
                param["session_id"] = session_id
        else:
            param = {
                "user_id": peer_uin or peer_enc_uin,
                "last_id": last_id,
                "order": -1,
                "size": page_size,
                "flag": 0,
                "ext": {"NeedPraiseInfo": "1"},
            }
            if session_id:
                param["session_id"] = session_id

        data = fetch_page(auth, param)
        msgs = data.get("messages") or []
        has_more = data.get("has_more")

        if not msgs:
            print(f"[+] 第 {page} 页返回 0 条消息，拉取完成！")
            break

        msgs_sorted = sorted(
            msgs, key=lambda x: (x.get("sort_time") or 0, x.get("time") or 0, x.get("id", ""))
        )
        new_count = 0
        for m in msgs_sorted:
            mid = m.get("id")
            if mid and mid not in all_by_id:
                all_by_id[mid] = m
                new_count += 1

        oldest = msgs_sorted[0]
        oldest_id = oldest.get("id")

        if page == 1 or page % 10 == 0 or new_count == 0 or not has_more:
            elapsed = time.time() - t0
            print(
                f"[第 {page:04d} 页] 本页 {len(msgs):3d} 条 | 新增 {new_count:3d} | "
                f"累计 {len(all_by_id):6d} 条 | {elapsed:.1f}s",
                flush=True,
            )

        if new_count == 0 or oldest_id == last_id:
            print("[+] 无更多新消息，拉取完成！")
            break
        if has_more is False or has_more == 0:
            print("[+] 服务端返回 has_more=False，已到达历史最顶部！")
            break

        last_id = oldest_id
        if delay_sec > 0:
            time.sleep(delay_sec)

    return sorted(
        all_by_id.values(),
        key=lambda x: (x.get("sort_time") or 0, x.get("time") or 0, x.get("id", "")),
    )


def image_extension(data):
    """忽略文件名和响应头，避免将错误页等内容保存为图片。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return ""


def private_file(path, mode="x", **kwargs):
    return open(path, mode, opener=lambda name, flags: os.open(name, flags, 0o600), **kwargs)


def download_one_image(task):
    idx, urls, base_name, images_dir = task
    headers = {"User-Agent": "Mozilla/5.0"}
    for url in dict.fromkeys(media_url(u) for u in urls):
        if not url:
            continue
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=headers)
                with open_request(req) as resp:
                    data = resp.read()
            except urllib.error.HTTPError as exc:
                exc.close()
                break
            except (OSError, ValueError, http.client.HTTPException):
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
                continue
            ext = image_extension(data)
            if not ext:
                break
            fname = base_name + ext
            with private_file(os.path.join(images_dir, fname), "xb") as f:
                f.write(data)
            return idx, f"images/{fname}", True
    return idx, "", False


def check_output_dir(path):
    if os.path.islink(path) or getattr(os.path, "isjunction", lambda p: False)(path):
        raise ExportError("请使用普通目录保存备份，不能使用目录链接。")
    if os.path.exists(path) and (not os.path.isdir(path) or os.listdir(path)):
        raise ExportError("输出目录非空或路径已占用。请用 -o 指定一个新的空目录。")


def csv_cell(value):
    """让可能被表格软件当成公式的字符串以文本形式导入。"""
    if isinstance(value, str) and re.match(r"^[\s\ufeff\u200b]*[=+\-@＝＋－＠\t\r\n]", value):
        return "'" + value
    return value


def export_all(raw_messages, my_uin, session_info, output_dir, download_images=True,
               workers=16, include_private=False):
    check_output_dir(output_dir)
    os.makedirs(output_dir, mode=0o700, exist_ok=True)
    images_dir = os.path.join(output_dir, "images")
    # 独占创建，防止两个导出任务同时写入同一个备份。
    os.mkdir(images_dir, mode=0o700)

    if include_private:
        raw_json_path = os.path.join(output_dir, "raw_messages.json")
        with private_file(raw_json_path, encoding="utf-8") as f:
            json.dump(raw_messages, f, ensure_ascii=False)
        print(f"[+] 已保存原始消息备份（{len(raw_messages)} 条）")

    peer_uin = session_info["peer_uin"]
    my_nick = "我"
    peer_nick = (session_info["peer_nick"] or "对方") if include_private else "对方"
    my_avatar_url = ""
    peer_avatar_url = ""

    for m in (reversed(raw_messages) if include_private else ()):
        fu = m.get("from_user") or {}
        uin = str(fu.get("uin") or "").strip()
        if uin == my_uin and not my_avatar_url:
            if fu.get("nick"):
                my_nick = fu["nick"].strip()
            my_avatar_url = fu.get("avatar") or ""
        elif uin and uin != my_uin and not peer_avatar_url:
            if not peer_uin:
                peer_uin = uin
            if fu.get("nick"):
                peer_nick = fu["nick"].strip()
            peer_avatar_url = fu.get("avatar") or ""
        if my_avatar_url and peer_avatar_url:
            break

    records = []
    download_tasks = []
    img_seq = 0

    for idx, m in enumerate(raw_messages, start=1):
        fu = m.get("from_user") or {}
        meta = m.get("meta_data") or {}
        uin = str(fu.get("uin") or "").strip()
        if uin == my_uin:
            role = "me"
            sender_name = my_nick
        elif uin and (uin == peer_uin or not peer_uin):
            role = "peer"
            sender_name = peer_nick
        else:
            role = "system"
            sender_name = (fu.get("nick") or "系统").strip() if include_private else "系统"

        ts = int(m.get("time") or 0)
        time_str = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""
        date_str = time_str[:10] if time_str else ""

        msg_type_num = m.get("msg_type", 0)
        pic_url = (meta.get("pic") or "").strip()
        orig_url = (meta.get("url") or "").strip()
        content = (meta.get("content") or "").strip()
        title = (meta.get("title") or "").strip()
        tips = (m.get("tips") or "").strip()

        is_image = (msg_type_num == 3) or (
            bool(pic_url)
            and (content in ("", "[图片]") or "T060" in pic_url or "T060" in orig_url)
        )

        rec = {
            "index": idx,
            "time": ts,
            "time_str": time_str,
            "date": date_str,
            "sender_role": role,
            "sender_name": sender_name,
            "msg_type": msg_type_num,
            "type": "text",
            "text": content,
            "title": title,
            "width": meta.get("width", 0),
            "height": meta.get("height", 0),
            "image_local": "",
        }
        if include_private:
            rec.update(id=m.get("id", ""), sender_uin=uin, url=orig_url, pic_url=pic_url)

        if is_image:
            rec["type"] = "image"
            img_seq += 1
            cand_urls = []
            if orig_url.startswith("http"):
                cand_urls.append(orig_url)
            if pic_url.startswith("http"):
                unresized = re.sub(r"R\d+x\d+M", "M", pic_url)
                if unresized not in cand_urls:
                    cand_urls.append(unresized)
                if pic_url not in cand_urls:
                    cand_urls.append(pic_url)
            download_tasks.append((idx - 1, cand_urls, f"img_{img_seq:04d}", images_dir))
        elif tips and not content:
            rec["type"] = "system"
            rec["text"] = tips
        elif title or (orig_url and orig_url.startswith(("http", "qqmusic"))):
            rec["type"] = "card"
            if pic_url.startswith("http"):
                img_seq += 1
                download_tasks.append((idx - 1, [pic_url], f"card_{img_seq:04d}", images_dir))
        elif not content:
            rec["type"] = "other"
            rec["text"] = tips or title or f"[消息类型 {msg_type_num}]"

        records.append(rec)

    ok_cnt = 0
    fail_cnt = 0
    avatar_local = {"me": "", "peer": ""}

    if download_images:
        avatar_tasks = []
        if my_avatar_url:
            avatar_tasks.append((-1, [my_avatar_url], "avatar_me", images_dir))
        if peer_avatar_url:
            avatar_tasks.append((-2, [peer_avatar_url], "avatar_peer", images_dir))

        print(
            f"[+] 开始下载 {len(download_tasks)} 张图片及封面（{workers} 线程）...",
            flush=True,
        )
        t_img = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for idx_code, rel_path, ok in ex.map(download_one_image, avatar_tasks):
                if ok:
                    if idx_code == -1:
                        avatar_local["me"] = rel_path
                    elif idx_code == -2:
                        avatar_local["peer"] = rel_path

            futures = [ex.submit(download_one_image, t) for t in download_tasks]
            done_cnt = 0
            for fut in concurrent.futures.as_completed(futures):
                rec_i, rel_path, ok = fut.result()
                done_cnt += 1
                if ok:
                    ok_cnt += 1
                    records[rec_i]["image_local"] = rel_path
                else:
                    fail_cnt += 1
                if done_cnt % 100 == 0 or done_cnt == len(download_tasks):
                    print(
                        f"    [图片进度] {done_cnt}/{len(download_tasks)} "
                        f"(成功 {ok_cnt}, 失败 {fail_cnt}, 耗时 {time.time() - t_img:.1f}s)",
                        flush=True,
                    )

    total_imgs = sum(1 for r in records if r["type"] == "image")

    # 1. JSON
    json_path = os.path.join(output_dir, "chat_history.json")
    with private_file(json_path, encoding="utf-8") as f:
        json.dump(
            {
                "peer_name": peer_nick,
                "my_name": my_nick,
                **({"session_id": session_info["session_id"]} if include_private else {}),
                "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "total_messages": len(records),
                "total_images": total_imgs,
                "images_downloaded": ok_cnt,
                "images_failed": fail_cnt,
                "messages": records,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    # 2. CSV (UTF-8 BOM)
    csv_path = os.path.join(output_dir, "chat_history.csv")
    with private_file(csv_path, encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, quoting=csv.QUOTE_ALL)
        columns = ["序号", "精确时间", "发送方", "类型", "内容", "标题", "本地图片"]
        w.writerow(columns + (["原始链接"] if include_private else []))
        for r in records:
            values = [r[key] for key in ("index", "time_str", "sender_name", "type",
                                          "text", "title", "image_local")]
            if include_private:
                values.append(r["url"] or r["pic_url"])
            w.writerow(map(csv_cell, values))

    # 3. TXT
    txt_path = os.path.join(output_dir, "chat_history.txt")
    with private_file(txt_path, encoding="utf-8") as f:
        for r in records:
            if r["type"] == "image":
                src = r["image_local"] or r.get("url") or r.get("pic_url") or "未下载"
                f.write(f"[{r['time_str']}] {r['sender_name']}: [图片: {src}]\n")
            elif r["type"] == "card":
                link = f" ({r['url']})" if r.get("url") else ""
                f.write(f"[{r['time_str']}] {r['sender_name']}: [卡片] {r['title']} - {r['text']}{link}\n")
            else:
                f.write(f"[{r['time_str']}] {r['sender_name']}: {r['text']}\n")

    # 4. HTML 图文视图
    html_path = os.path.join(output_dir, "chat_history.html")
    dates = sorted({r["date"] for r in records if r["date"]})
    date_options = ['<option value="">全部日期</option>'] + [
        f'<option value="{d}">{d}</option>' for d in dates
    ]

    bubbles = []
    prev_ts = 0
    for r in records:
        if r["time"] and (r["time"] - prev_ts > 300 or prev_ts == 0):
            bubbles.append(
                f'<div class="time-divider" data-date="{r["date"]}"><span>{html.escape(r["time_str"])}</span></div>'
            )
        prev_ts = r["time"] or prev_ts

        role = r["sender_role"]
        av_src = avatar_local.get(role, "")
        av_html = (
            f'<img class="avatar" src="{html.escape(av_src)}" alt="">'
            if av_src
            else f'<div class="avatar placeholder">{"我" if role == "me" else "友"}</div>'
        )

        if r["type"] == "image":
            img_src = r["image_local"]
            body = (
                f'<img class="chat-img" src="{html.escape(img_src)}" loading="lazy" '
                f'onclick="openLightbox(this.src)" alt="图片">'
                if img_src else '<span class="missing">[图片未下载]</span>'
            )
            search_txt = "[图片]"
        elif r["type"] == "card":
            cover = (
                f'<img class="card-cover" src="{html.escape(r["image_local"])}" loading="lazy">'
                if r["image_local"]
                else ""
            )
            body = (
                f'<div class="card-link">{cover}<div class="card-info">'
                f'<div class="card-title">{html.escape(r["title"] or "分享内容")}</div>'
                f'<div class="card-desc">{html.escape(r["text"])}</div>'
                "</div></div>"
            )
            search_txt = f'{r["title"]} {r["text"]}'.lower()
        else:
            body = f'<div class="text">{html.escape(r["text"]).replace(chr(10), "<br>")}</div>'
            search_txt = r["text"].lower()

        bubbles.append(
            f'<div class="msg-row {role}" data-type="{r["type"]}" data-date="{r["date"]}" data-text="{html.escape(search_txt)}">'
            f'  {av_html if role == "peer" else ""}'
            f'  <div class="msg-main">'
            f'    <div class="sender">{html.escape(r["sender_name"])} <span class="ts">{html.escape(r["time_str"])}</span></div>'
            f'    <div class="bubble">{body}</div>'
            f"  </div>"
            f'  {av_html if role == "me" else ""}'
            f"</div>"
        )

    time_range = f"{records[0]['time_str']} 至 {records[-1]['time_str']}" if records else ""
    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file:; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>QQ 音乐聊天记录</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: #ededed; color: #222; }}
  header {{ position: sticky; top: 0; z-index: 20; background: #fff; border-bottom: 1px solid #e5e7eb; padding: 12px 20px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px; box-shadow: 0 1px 4px rgba(0,0,0,0.04); }}
  header h1 {{ margin: 0; font-size: 17px; }}
  .meta {{ font-size: 12px; color: #666; margin-top: 2px; }}
  .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
  #search, #dateFilter {{ padding: 6px 12px; border: 1px solid #d1d5db; border-radius: 16px; font-size: 13px; outline: none; background: #fff; }}
  #search {{ width: 220px; }}
  #search:focus, #dateFilter:focus {{ border-color: #07c160; }}
  .btn {{ padding: 6px 12px; border: 1px solid #d1d5db; border-radius: 16px; background: #fff; font-size: 13px; cursor: pointer; }}
  .btn.active {{ background: #07c160; color: #fff; border-color: #07c160; }}
  .chat-container {{ max-width: 860px; margin: 18px auto; padding: 0 16px 80px; }}
  .time-divider {{ text-align: center; margin: 20px 0 12px; }}
  .time-divider span {{ background: #dcdcdc; color: #555; font-size: 12px; padding: 3px 10px; border-radius: 10px; }}
  .msg-row {{ display: flex; align-items: flex-start; gap: 10px; margin-bottom: 14px; }}
  .msg-row.peer {{ justify-content: flex-start; }}
  .msg-row.me {{ justify-content: flex-end; }}
  .msg-row.system {{ justify-content: center; }}
  .avatar {{ width: 40px; height: 40px; border-radius: 8px; object-fit: cover; flex-shrink: 0; background: #ddd; }}
  .avatar.placeholder {{ display: grid; place-items: center; background: #d5ddec; color: #475578; font-weight: 600; }}
  .me .avatar.placeholder {{ background: #c4ead7; color: #246950; }}
  .msg-main {{ display: flex; flex-direction: column; max-width: 72%; }}
  .msg-row[data-type="image"] .msg-main {{ max-width: min(72%, 328px); }}
  .msg-row.me .msg-main {{ align-items: flex-end; }}
  .msg-row.peer .msg-main {{ align-items: flex-start; }}
  .sender {{ font-size: 12px; color: #888; margin: 0 4px 4px; }}
  .sender .ts {{ font-size: 11px; color: #aaa; margin-left: 6px; }}
  .bubble {{ padding: 10px 14px; border-radius: 12px; line-height: 1.55; font-size: 15px; word-break: break-word; box-shadow: 0 1px 2px rgba(0,0,0,0.06); }}
  .peer .bubble {{ background: #fff; border-top-left-radius: 3px; }}
  .me .bubble {{ background: #95ec69; border-top-right-radius: 3px; }}
  .system .bubble {{ background: #e0e0e0; color: #555; font-size: 13px; }}
  .chat-img {{ max-width: min(300px, 100%); max-height: 400px; border-radius: 8px; display: block; cursor: zoom-in; }}
  .card-link {{ display: flex; align-items: center; gap: 10px; text-decoration: none; color: inherit; }}
  .card-cover {{ width: 56px; height: 56px; border-radius: 6px; object-fit: cover; flex-shrink: 0; }}
  .card-title {{ font-weight: 600; font-size: 14px; }}
  .card-desc {{ font-size: 12px; color: #555; margin-top: 3px; }}
  .hidden {{ display: none !important; }}
  #lightbox {{ position: fixed; inset: 0; background: rgba(0,0,0,0.88); display: none; align-items: center; justify-content: center; z-index: 999; cursor: zoom-out; }}
  #lightbox img {{ max-width: 94vw; max-height: 94vh; border-radius: 6px; box-shadow: 0 4px 24px rgba(0,0,0,0.5); }}
</style>
</head>
<body>
<header>
  <div>
    <h1>与 {html.escape(peer_nick)} 的 QQ 音乐聊天记录</h1>
    <div class="meta">共 {len(records)} 条消息 · {total_imgs} 张图片 · 时间范围：{html.escape(time_range)}</div>
  </div>
  <div class="controls">
    <select id="dateFilter" onchange="applyFilters()">{"".join(date_options)}</select>
    <button id="imgOnlyBtn" class="btn" onclick="toggleImgOnly()">只看图片</button>
    <input id="search" type="search" placeholder="搜索聊天内容..." oninput="applyFilters()">
  </div>
</header>
<div class="chat-container">
  {"".join(bubbles)}
</div>
<div id="lightbox" onclick="this.style.display='none'"><img id="lightboxImg" alt="放大图片"></div>
<script>
let imgOnly = false;
function toggleImgOnly() {{
  imgOnly = !imgOnly;
  document.getElementById('imgOnlyBtn').classList.toggle('active', imgOnly);
  applyFilters();
}}
function applyFilters() {{
  const q = document.getElementById('search').value.trim().toLowerCase();
  const d = document.getElementById('dateFilter').value;
  document.querySelectorAll('.msg-row').forEach(el => {{
    const okText = !q || el.dataset.text.includes(q);
    const okDate = !d || el.dataset.date === d;
    const okImg = !imgOnly || el.dataset.type === 'image';
    el.classList.toggle('hidden', !(okText && okDate && okImg));
  }});
  document.querySelectorAll('.time-divider').forEach(el => {{
    const okDate = !d || el.dataset.date === d;
    el.classList.toggle('hidden', !okDate || (q.length > 0) || imgOnly);
  }});
}}
function openLightbox(src) {{
  document.getElementById('lightboxImg').src = src;
  document.getElementById('lightbox').style.display = 'flex';
}}
</script>
</body>
</html>
"""
    with private_file(html_path, encoding="utf-8") as f:
        f.write(html_doc)

    return html_path, json_path, csv_path, txt_path, len(records), total_imgs, ok_cnt, fail_cnt


class PrivateArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse 默认会回显用户的输入，可能包含私人路径。
        self.exit(2, "[!] 命令行参数有误，请用 --help 查看用法。\n")


def run():
    parser = PrivateArgumentParser(
        prog="export_from_har.py", description="从本人 HAR 导出 QQ 音乐私信；默认省略身份字段和原始消息。",
        allow_abbrev=False,
    )
    parser.add_argument("har", nargs="?", default="captured.har", help="HAR 文件路径（默认 captured.har）")
    parser.add_argument("-o", "--output", default="output", help="新目录或空目录（默认 ./output）")
    parser.add_argument("--page-size", type=int, default=100, help="每页的消息条数（默认 100）")
    parser.add_argument("--delay", type=float, default=0.08, help="翻页间隔秒数（默认 0.08）")
    parser.add_argument("--workers", type=int, default=16, help="图片下载线程数（默认 16）")
    parser.add_argument("--no-images", action="store_true", help="跳过图片、封面和头像下载")
    parser.add_argument("--include-private", action="store_true",
                        help="额外保留昵称、标识、媒体链接和原始消息，并允许下载头像")
    parser.add_argument("--list", action="store_true", help="仅在本地列出会话序号和请求数")
    parser.add_argument("--session-index", type=int, help="指定会话序号（从 1 开始）")
    args = parser.parse_args()
    if args.page_size <= 0 or args.workers <= 0 or not 0 <= args.delay < float("inf"):
        raise ExportError("页大小和线程数必须为正整数，翻页间隔必须为非负有限数。")
    if not os.path.isfile(args.har):
        raise ExportError("找不到 HAR 文件，请检查文件名和路径。")

    print("[+] 正在解析 HAR 文件...", flush=True)
    auth, sessions = parse_har(args.har)
    if not sessions:
        raise ExportError("HAR 中未检测到任何私信会话。")
    print(f"[+] 检测到 {len(sessions)} 个候选会话（按请求首次出现的顺序排列）")
    index = args.session_index
    if args.list or (index is None and len(sessions) > 1):
        for i, session in enumerate(sessions, start=1):
            print(f"  [{i}] 会话 {i} · {session['request_count']} 次请求")
        if args.list:
            return
        sel = input("请输入目标会话序号，直接回车取消：").strip()
        if not sel:
            print("[+] 已取消导出。")
            return
        if not sel.isdecimal():
            raise ExportError("会话序号无效，已取消导出。")
        index = int(sel)
    if index is None:
        index = 1
    if not 1 <= index <= len(sessions):
        raise ExportError(f"会话序号超出范围（1~{len(sessions)}）。")

    check_output_dir(args.output)
    if args.include_private:
        print("[!] 已启用完整备份，文件含身份标识、链接及原始消息，请勿公开。")
    print(f"[+] 正在确认会话 {index} 并拉取历史消息...", flush=True)
    t_start = time.time()
    session_info = resolve_session_meta(auth, sessions[index - 1])
    raw_messages = fetch_all_messages(
        auth, session_info, page_size=args.page_size, delay_sec=args.delay
    )
    if not raw_messages:
        print("[!] 未拉取到任何消息，未写入文件。")
        return

    result = export_all(
        raw_messages,
        auth["my_uin"],
        session_info,
        args.output,
        download_images=not args.no_images,
        workers=args.workers,
        include_private=args.include_private,
    )
    n_msg, n_img, ok_img, fail_img = result[4:]
    print(f"[+] 导出完成！共 {n_msg} 条消息，{n_img} 条图片消息，耗时 {time.time() - t_start:.1f} 秒。")
    if not args.no_images:
        print(f"    图片及封面下载成功 {ok_img}，失败或已拦截 {fail_img}。")
    print("    可打开输出目录内的 chat_history.html 浏览。")
    print("[安全提醒] 备份仍包含私人内容，请妥善保管备份并清理不再需要的 HAR。")


def main():
    try:
        run()
    except ExportError as exc:
        message = str(exc)
    except json.JSONDecodeError:
        message = "HAR 格式有误，请确认文件完整且为 JSON 格式。"
    except (EOFError, KeyboardInterrupt):
        message = "已取消操作。"
    except OSError:
        message = "无法访问文件或网络，请检查权限、目录和网络连接。"
    except Exception:
        # 未知异常的详情和回溯可能包含令牌、响应正文或本机路径。
        message = "处理失败，请检查 HAR 和消息格式。为保护隐私，已隐藏异常详情。"
    else:
        return
    print(f"[!] {message}", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
