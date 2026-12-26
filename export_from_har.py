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

    # 优先从 session 元数据中兜底提取对方 UIN
    if not peer_uin:
        for field in ("session_user_uin", "to_uin", "peer_uin", "user_uin"):
            val = str(sess.get(field) or "").strip()
            if val and val != my_uin:
                peer_uin = val
                break

    # 从消息发送者里推导对方的数字 UIN 和昵称
    for m in msgs:
        fu = m.get("from_user") or {}
        uin = str(fu.get("uin") or "").strip()
        if uin and uin != my_uin:
            peer_uin = peer_uin or uin
            peer_enc_uin = peer_enc_uin or str(fu.get("encrypt_uin") or "").strip()
            peer_nick = peer_nick or str(fu.get("nick") or "").strip()
            break

    # 若最近消息全是自己发送，尝试从 session_id (my_uin_peer_uin) 拆分兜底
    if not peer_uin and session_id and "_" in session_id:
        left, right = session_id.split("_", 1)
        if left == my_uin and right and right != my_uin:
            peer_uin = right
        elif right == my_uin and left and left != my_uin:
            peer_uin = left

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
    prev_role = ""
    for r in records:
        show_divider = bool(r["time"] and (r["time"] - prev_ts > 300 or prev_ts == 0))
        if show_divider:
            bubbles.append(
                f'<div class="time-divider" data-date="{r["date"]}"><span>{html.escape(r["time_str"])}</span></div>'
            )

        role = r["sender_role"]
        is_grouped = (
            not show_divider
            and role in ("me", "peer")
            and role == prev_role
            and bool(r["time"] and prev_ts and 0 <= r["time"] - prev_ts <= 120)
        )
        prev_ts = r["time"] or prev_ts
        prev_role = role

        av_src = avatar_local.get(role, "")
        if is_grouped:
            av_html = '<div class="avatar spacer" aria-hidden="true"></div>'
        elif av_src:
            av_html = f'<img class="avatar" src="{html.escape(av_src)}" alt="">'
        else:
            av_html = f'<div class="avatar placeholder">{"我" if role == "me" else "友"}</div>'

        short_time = r["time_str"][11:] if len(r["time_str"]) >= 19 else r["time_str"]
        bubble_extra_cls = ""

        if r["type"] == "image":
            img_src = r["image_local"]
            if img_src:
                bubble_extra_cls = " img-bubble"
                body = (
                    f'<img class="chat-img" src="{html.escape(img_src)}" loading="lazy" '
                    f'data-time="{html.escape(r["time_str"])}" alt="图片">'
                )
            else:
                bubble_extra_cls = " missing-bubble"
                body = '<span class="missing">[图片未下载]</span>'
            search_txt = "[图片]"
        elif r["type"] == "card":
            bubble_extra_cls = " card-bubble"
            cover = (
                f'<img class="card-cover" src="{html.escape(r["image_local"])}" loading="lazy" alt="">'
                if r["image_local"]
                else '<div class="card-cover card-cover-empty" aria-hidden="true">♪</div>'
            )
            body = (
                f'<div class="card-link">{cover}<div class="card-info">'
                f'<div class="card-tag">分享卡片</div>'
                f'<div class="card-title">{html.escape(r["title"] or "分享内容")}</div>'
                f'<div class="card-desc">{html.escape(r["text"])}</div>'
                "</div></div>"
            )
            search_txt = f'{r["title"]} {r["text"]}'.lower()
        else:
            body = f'<div class="text">{html.escape(r["text"]).replace(chr(10), "<br>")}</div>'
            search_txt = r["text"].lower()

        row_cls = f"msg-row {role}" + (" grouped" if is_grouped else "")
        if role == "system":
            bubbles.append(
                f'<div class="{row_cls}" data-type="{r["type"]}" data-date="{r["date"]}" data-text="{html.escape(search_txt)}">'
                f'  <div class="bubble" title="{html.escape(r["time_str"])}">{body}</div>'
                "</div>"
            )
        else:
            sender_html = (
                ""
                if is_grouped
                else f'<div class="sender">{html.escape(r["sender_name"])} <span class="ts" title="{html.escape(r["time_str"])}">{html.escape(short_time)}</span></div>'
            )
            bubbles.append(
                f'<div class="{row_cls}" data-type="{r["type"]}" data-date="{r["date"]}" data-text="{html.escape(search_txt)}">'
                f'  {av_html if role == "peer" else ""}'
                f'  <div class="msg-main">'
                f'    {sender_html}'
                f'    <div class="bubble{bubble_extra_cls}" title="{html.escape(r["time_str"])}">{body}</div>'
                f"  </div>"
                f'  {av_html if role == "me" else ""}'
                "</div>"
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
  :root {{
    color-scheme: light dark;
    --bg: #f4f6f8;
    --surface: rgba(255, 255, 255, 0.88);
    --surface-solid: #ffffff;
    --border: rgba(15, 23, 42, 0.08);
    --text: #182230;
    --text-muted: #667085;
    --text-subtle: #98a2b3;
    --peer-bg: #ffffff;
    --peer-border: rgba(15, 23, 42, 0.07);
    --me-bg: #d3f6df;
    --me-text: #103322;
    --me-border: rgba(23, 185, 120, 0.22);
    --card-bg: #ffffff;
    --card-border: rgba(15, 23, 42, 0.09);
    --system-bg: rgba(15, 23, 42, 0.06);
    --divider-bg: rgba(15, 23, 42, 0.06);
    --accent: #17b978;
    --accent-soft: rgba(23, 185, 120, 0.14);
    --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.05);
    --shadow-md: 0 6px 20px rgba(15, 23, 42, 0.08);
    --control-bg: #ffffff;
  }}
  @media (prefers-color-scheme: dark) {{
    :root:not([data-theme="light"]) {{
      --bg: #0f1419;
      --surface: rgba(22, 27, 34, 0.88);
      --surface-solid: #161b22;
      --border: rgba(240, 246, 252, 0.1);
      --text: #e6edf3;
      --text-muted: #9198a1;
      --text-subtle: #6e7681;
      --peer-bg: #1c232d;
      --peer-border: rgba(240, 246, 252, 0.08);
      --me-bg: #144333;
      --me-text: #dff8eb;
      --me-border: rgba(34, 197, 134, 0.28);
      --card-bg: #1c232d;
      --card-border: rgba(240, 246, 252, 0.1);
      --system-bg: rgba(240, 246, 252, 0.08);
      --divider-bg: rgba(240, 246, 252, 0.08);
      --accent: #22c586;
      --accent-soft: rgba(34, 197, 134, 0.18);
      --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 8px 24px rgba(0, 0, 0, 0.36);
      --control-bg: #1c232d;
    }}
  }}
  :root[data-theme="dark"] {{
    --bg: #0f1419;
    --surface: rgba(22, 27, 34, 0.88);
    --surface-solid: #161b22;
    --border: rgba(240, 246, 252, 0.1);
    --text: #e6edf3;
    --text-muted: #9198a1;
    --text-subtle: #6e7681;
    --peer-bg: #1c232d;
    --peer-border: rgba(240, 246, 252, 0.08);
    --me-bg: #144333;
    --me-text: #dff8eb;
    --me-border: rgba(34, 197, 134, 0.28);
    --card-bg: #1c232d;
    --card-border: rgba(240, 246, 252, 0.1);
    --system-bg: rgba(240, 246, 252, 0.08);
    --divider-bg: rgba(240, 246, 252, 0.08);
    --accent: #22c586;
    --accent-soft: rgba(34, 197, 134, 0.18);
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.28);
    --shadow-md: 0 8px 24px rgba(0, 0, 0, 0.36);
    --control-bg: #1c232d;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    -webkit-font-smoothing: antialiased;
  }}
  header {{
    position: sticky;
    top: 0;
    z-index: 20;
    background: var(--surface);
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--border);
    padding: 12px 24px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }}
  .header-info {{ min-width: 0; }}
  header h1 {{ margin: 0; font-size: 16px; font-weight: 650; letter-spacing: -0.01em; }}
  .meta {{ font-size: 12px; color: var(--text-muted); margin-top: 3px; display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
  .count-pill {{ background: var(--accent-soft); color: var(--accent); padding: 1px 8px; border-radius: 999px; font-weight: 600; }}
  .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
  #search, #dateFilter, .btn {{
    height: 34px;
    padding: 0 12px;
    border: 1px solid var(--border);
    border-radius: 10px;
    font-size: 13px;
    outline: none;
    background: var(--control-bg);
    color: var(--text);
    transition: border-color 0.15s, background-color 0.15s, color 0.15s;
  }}
  #search {{ width: 210px; }}
  #search:focus, #dateFilter:focus {{ border-color: var(--accent); }}
  .btn {{ cursor: pointer; font-weight: 500; }}
  .btn:hover {{ border-color: var(--accent); }}
  .btn.active {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
  .chat-container {{ max-width: 860px; margin: 16px auto; padding: 8px 18px 96px; }}
  .time-divider {{ text-align: center; margin: 22px 0 14px; }}
  .time-divider span {{
    background: var(--divider-bg);
    color: var(--text-muted);
    font-size: 11.5px;
    padding: 4px 11px;
    border-radius: 999px;
    font-variant-numeric: tabular-nums;
  }}
  .msg-row {{ display: flex; align-items: flex-start; gap: 10px; margin-bottom: 14px; }}
  .msg-row.grouped {{ margin-top: -8px; margin-bottom: 10px; }}
  .msg-row.peer {{ justify-content: flex-start; }}
  .msg-row.me {{ justify-content: flex-end; }}
  .msg-row.system {{ justify-content: center; margin: 14px 0; }}
  .avatar {{ width: 38px; height: 38px; border-radius: 10px; object-fit: cover; flex-shrink: 0; background: var(--divider-bg); }}
  .avatar.spacer {{ visibility: hidden; height: 1px; background: transparent; }}
  .avatar.placeholder {{ display: grid; place-items: center; background: #d5ddec; color: #3f4f73; font-size: 14px; font-weight: 600; }}
  .me .avatar.placeholder {{ background: #bfead2; color: #195b3e; }}
  .msg-main {{ display: flex; flex-direction: column; max-width: 72%; min-width: 0; }}
  .msg-row[data-type="image"] .msg-main {{ max-width: min(72%, 340px); }}
  .msg-row.me .msg-main {{ align-items: flex-end; }}
  .msg-row.peer .msg-main {{ align-items: flex-start; }}
  .sender {{ font-size: 12px; color: var(--text-muted); margin: 0 4px 5px; display: flex; align-items: baseline; gap: 6px; }}
  .sender .ts {{ font-size: 11px; color: var(--text-subtle); font-variant-numeric: tabular-nums; }}
  .bubble {{
    padding: 10px 14px;
    border-radius: 14px;
    line-height: 1.58;
    font-size: 14.5px;
    word-break: break-word;
    box-shadow: var(--shadow-sm);
  }}
  .peer .bubble {{ background: var(--peer-bg); border: 1px solid var(--peer-border); border-top-left-radius: 4px; }}
  .me .bubble {{ background: var(--me-bg); color: var(--me-text); border: 1px solid var(--me-border); border-top-right-radius: 4px; }}
  .system .bubble {{ background: var(--system-bg); color: var(--text-muted); font-size: 12.5px; padding: 5px 12px; border-radius: 999px; box-shadow: none; }}
  .bubble.img-bubble {{
    padding: 0;
    background: transparent !important;
    border: none !important;
    box-shadow: none;
  }}
  .bubble.missing-bubble {{
    color: var(--text-muted);
    font-size: 13px;
    background: var(--system-bg) !important;
    border: 1px dashed var(--border) !important;
  }}
  .chat-img {{
    max-width: min(320px, 100%);
    max-height: 420px;
    border-radius: 12px;
    border: 1px solid var(--border);
    box-shadow: var(--shadow-md);
    display: block;
    cursor: zoom-in;
    transition: transform 0.16s ease;
  }}
  .chat-img:hover {{ transform: scale(1.01); }}
  .bubble.card-bubble {{
    background: var(--card-bg) !important;
    color: var(--text) !important;
    border: 1px solid var(--card-border) !important;
    border-radius: 14px !important;
    padding: 11px 13px;
    min-width: 220px;
    max-width: 340px;
    box-shadow: var(--shadow-sm);
  }}
  .card-link {{ display: flex; align-items: center; gap: 12px; color: inherit; }}
  .card-cover {{ width: 54px; height: 54px; border-radius: 8px; object-fit: cover; flex-shrink: 0; border: 1px solid var(--border); }}
  .card-cover-empty {{ display: grid; place-items: center; background: var(--accent-soft); color: var(--accent); font-size: 20px; font-weight: 700; }}
  .card-info {{ min-width: 0; }}
  .card-tag {{ font-size: 10.5px; color: var(--accent); font-weight: 600; margin-bottom: 2px; }}
  .card-title {{ font-weight: 600; font-size: 14px; line-height: 1.35; color: var(--text); }}
  .card-desc {{ font-size: 12px; color: var(--text-muted); margin-top: 3px; line-height: 1.4; }}
  .empty-state {{ display: none; text-align: center; padding: 56px 20px; color: var(--text-muted); font-size: 14px; }}
  .empty-state.show {{ display: block; }}
  .hidden {{ display: none !important; }}
  .fab-group {{
    position: fixed;
    right: 20px;
    bottom: 22px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    z-index: 30;
  }}
  .fab {{
    width: 38px;
    height: 38px;
    border-radius: 50%;
    border: 1px solid var(--border);
    background: var(--surface);
    backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    color: var(--text);
    font-size: 15px;
    cursor: pointer;
    box-shadow: var(--shadow-md);
    display: grid;
    place-items: center;
  }}
  .fab:hover {{ border-color: var(--accent); color: var(--accent); }}
  #lightbox {{
    position: fixed;
    inset: 0;
    background: rgba(10, 14, 20, 0.9);
    display: none;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    z-index: 999;
    padding: 24px;
  }}
  #lightbox.open {{ display: flex; }}
  #lightbox img {{ max-width: 90vw; max-height: 84vh; border-radius: 8px; box-shadow: 0 8px 32px rgba(0,0,0,0.55); }}
  .lb-nav {{
    position: fixed;
    top: 50%;
    transform: translateY(-50%);
    width: 44px;
    height: 44px;
    border-radius: 50%;
    border: 1px solid rgba(255,255,255,0.22);
    background: rgba(255,255,255,0.12);
    color: #fff;
    font-size: 20px;
    cursor: pointer;
    display: grid;
    place-items: center;
  }}
  .lb-nav:hover {{ background: rgba(255,255,255,0.24); }}
  #lbPrev {{ left: 20px; }}
  #lbNext {{ right: 20px; }}
  #lbClose {{
    position: fixed;
    top: 18px;
    right: 22px;
    width: 38px;
    height: 38px;
    border-radius: 50%;
    border: 1px solid rgba(255,255,255,0.22);
    background: rgba(255,255,255,0.12);
    color: #fff;
    font-size: 18px;
    cursor: pointer;
  }}
  #lbCaption {{ margin-top: 12px; color: rgba(255,255,255,0.8); font-size: 12.5px; font-variant-numeric: tabular-nums; }}
  @media (max-width: 640px) {{
    header {{ padding: 10px 14px; }}
    #search {{ width: 100%; flex: 1 1 160px; }}
    .msg-main {{ max-width: 82%; }}
    .chat-container {{ padding: 6px 12px 84px; }}
  }}
</style>
</head>
<body>
<header>
  <div class="header-info">
    <h1>与 {html.escape(peer_nick)} 的 QQ 音乐聊天记录</h1>
    <div class="meta">
      <span id="matchCount" class="count-pill">共 {len(records)} 条</span>
      <span>{total_imgs} 张图片</span>
      <span>{html.escape(time_range)}</span>
    </div>
  </div>
  <div class="controls">
    <select id="dateFilter" aria-label="按日期筛选">{"".join(date_options)}</select>
    <button id="imgOnlyBtn" class="btn" type="button">只看图片</button>
    <input id="search" type="search" placeholder="搜索聊天内容..." aria-label="搜索聊天内容">
    <button id="themeBtn" class="btn" type="button" title="切换浅色/深色模式">深色</button>
  </div>
</header>
<div class="chat-container" id="chatContainer">
  {"".join(bubbles)}
  <div id="emptyState" class="empty-state">没有找到匹配的聊天记录</div>
</div>
<div class="fab-group">
  <button class="fab" type="button" title="回到顶部" onclick="window.scrollTo({{top:0,behavior:'smooth'}})">↑</button>
  <button class="fab" type="button" title="跳到底部" onclick="window.scrollTo({{top:document.body.scrollHeight,behavior:'smooth'}})">↓</button>
</div>
<div id="lightbox" role="dialog" aria-modal="true" aria-label="图片预览">
  <button id="lbClose" type="button" aria-label="关闭">×</button>
  <button id="lbPrev" class="lb-nav" type="button" aria-label="上一张">‹</button>
  <img id="lightboxImg" alt="放大图片">
  <button id="lbNext" class="lb-nav" type="button" aria-label="下一张">›</button>
  <div id="lbCaption"></div>
</div>
<script>
const totalCount = {len(records)};
const rows = Array.from(document.querySelectorAll('.msg-row'));
const dividers = Array.from(document.querySelectorAll('.time-divider'));
const searchInput = document.getElementById('search');
const dateFilter = document.getElementById('dateFilter');
const imgOnlyBtn = document.getElementById('imgOnlyBtn');
const matchCountEl = document.getElementById('matchCount');
const emptyStateEl = document.getElementById('emptyState');
const themeBtn = document.getElementById('themeBtn');
const lightbox = document.getElementById('lightbox');
const lightboxImg = document.getElementById('lightboxImg');
const lbCaption = document.getElementById('lbCaption');
const lbPrev = document.getElementById('lbPrev');
const lbNext = document.getElementById('lbNext');
const lbClose = document.getElementById('lbClose');

let imgOnly = false;
let filterTimer = null;
let galleryImgs = [];
let galleryIdx = -1;

function isDarkActive() {{
  const explicit = document.documentElement.getAttribute('data-theme');
  if (explicit) return explicit === 'dark';
  return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
}}
function syncThemeLabel() {{
  themeBtn.textContent = isDarkActive() ? '浅色' : '深色';
}}
themeBtn.addEventListener('click', () => {{
  document.documentElement.setAttribute('data-theme', isDarkActive() ? 'light' : 'dark');
  syncThemeLabel();
}});
syncThemeLabel();

function applyFilters() {{
  const q = searchInput.value.trim().toLowerCase();
  const d = dateFilter.value;
  let visible = 0;
  for (let i = 0; i < rows.length; i++) {{
    const el = rows[i];
    const ok = (!q || el.dataset.text.includes(q)) && (!d || el.dataset.date === d) && (!imgOnly || el.dataset.type === 'image');
    el.classList.toggle('hidden', !ok);
    if (ok) visible++;
  }}
  const hideDividers = q.length > 0 || imgOnly;
  for (let i = 0; i < dividers.length; i++) {{
    const el = dividers[i];
    el.classList.toggle('hidden', hideDividers || (!!d && el.dataset.date !== d));
  }}
  matchCountEl.textContent = (visible === totalCount) ? ('共 ' + totalCount + ' 条') : ('显示 ' + visible + ' / ' + totalCount + ' 条');
  emptyStateEl.classList.toggle('show', visible === 0 && totalCount > 0);
}}

searchInput.addEventListener('input', () => {{
  clearTimeout(filterTimer);
  filterTimer = setTimeout(applyFilters, 200);
}});
dateFilter.addEventListener('change', applyFilters);
imgOnlyBtn.addEventListener('click', () => {{
  imgOnly = !imgOnly;
  imgOnlyBtn.classList.toggle('active', imgOnly);
  applyFilters();
}});

function showLightboxAt(idx) {{
  if (!galleryImgs.length) return;
  galleryIdx = (idx + galleryImgs.length) % galleryImgs.length;
  const target = galleryImgs[galleryIdx];
  lightboxImg.src = target.src;
  const ts = target.dataset.time ? (' · ' + target.dataset.time) : '';
  lbCaption.textContent = (galleryIdx + 1) + ' / ' + galleryImgs.length + ts;
  lbPrev.classList.toggle('hidden', galleryImgs.length <= 1);
  lbNext.classList.toggle('hidden', galleryImgs.length <= 1);
  lightbox.classList.add('open');
}}
function closeLightbox() {{
  lightbox.classList.remove('open');
}}

document.getElementById('chatContainer').addEventListener('click', (ev) => {{
  const img = ev.target.closest('img.chat-img');
  if (!img) return;
  galleryImgs = Array.from(document.querySelectorAll('.msg-row:not(.hidden) img.chat-img'));
  const idx = galleryImgs.indexOf(img);
  showLightboxAt(idx >= 0 ? idx : 0);
}});
lbPrev.addEventListener('click', (ev) => {{ ev.stopPropagation(); showLightboxAt(galleryIdx - 1); }});
lbNext.addEventListener('click', (ev) => {{ ev.stopPropagation(); showLightboxAt(galleryIdx + 1); }});
lbClose.addEventListener('click', (ev) => {{ ev.stopPropagation(); closeLightbox(); }});
lightbox.addEventListener('click', (ev) => {{ if (ev.target === lightbox || ev.target === lightboxImg) closeLightbox(); }});
document.addEventListener('keydown', (ev) => {{
  if (!lightbox.classList.contains('open')) return;
  if (ev.key === 'Escape') closeLightbox();
  else if (ev.key === 'ArrowLeft') showLightboxAt(galleryIdx - 1);
  else if (ev.key === 'ArrowRight') showLightboxAt(galleryIdx + 1);
}});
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
