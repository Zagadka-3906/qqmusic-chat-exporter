#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QQ 音乐私信全量历史记录导出工具（零第三方依赖，纯 Python 标准库）

工作原理：
  1. 从用户本地抓包导出的 HAR 文件中自动提取当前账号的会话凭据（comm / Cookie / User-Agent）
     以及抓包期间访问过的私信会话目标（支持多会话交互选择）。
  2. 去除 Brotli 压缩标志，调用 QQ 音乐 PrivateMsgRead.GetMessage 接口，按 last_id 循环向前翻页
     拉取该会话从最新到最早的全部云端历史消息（精确到秒，唯一 ID 去重）。
  3. 并发下载聊天中全部无损原图（meta_data.url，失败自动回退缩略图）及双方头像。
  4. 导出离线可浏览的 HTML 图文视图、JSON、CSV（兼容 Excel）与 TXT 纯文本。

声明：本工具仅在本地运行，仅用于备份个人合法聊天记录，不会向任何第三方发送凭据或数据。
"""

import argparse
import base64
import concurrent.futures
import csv
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zlib

API_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"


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
    sessions = {}  # key -> dict(session_id, peer_uin, peer_enc_uin)

    for entry in har.get("log", {}).get("entries", []):
        req = entry.get("request", {})
        url = req.get("url", "")
        if "musics.fcg" not in url and "musicu.fcg" not in url:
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

        if auth is None:
            hdrs = {h["name"].lower(): h["value"] for h in req.get("headers", [])}
            comm = dict(body_json["comm"])
            comm.pop("br", None)  # 关闭 Brotli，直接返回明文 JSON
            my_uin = str(comm.get("qq") or comm.get("uin") or "").strip()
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

        key = sid or peer_uin or peer_enc_uin
        if key not in sessions:
            sessions[key] = {
                "session_id": sid,
                "peer_uin": peer_uin,
                "peer_enc_uin": peer_enc_uin,
            }
        else:
            if sid and not sessions[key]["session_id"]:
                sessions[key]["session_id"] = sid
            if peer_uin and not sessions[key]["peer_uin"]:
                sessions[key]["peer_uin"] = peer_uin
            if peer_enc_uin and not sessions[key]["peer_enc_uin"]:
                sessions[key]["peer_enc_uin"] = peer_enc_uin

    if auth is None:
        raise RuntimeError(
            "未在 HAR 文件中找到 QQ 音乐私信请求 (music.privateMsg.PrivateMsgRead.GetMessage)。\n"
            "请确认抓包时已打开目标聊天页面并向上翻动加载历史消息，且 HTTPS 已正确解密。"
        )

    # 合并可能拆成两条的“纯 encrypt_uin 首屏请求”和“带 session_id 的翻页请求”
    merged_list = list(sessions.values())
    if len(merged_list) > 1:
        with_sid = [s for s in merged_list if s["session_id"]]
        only_enc = [s for s in merged_list if not s["session_id"] and s["peer_enc_uin"]]
        # 如果恰好有一个带 session_id 且有一个纯 enc_uin，稍后通过首屏响应补齐信息
        if with_sid and len(with_sid) == 1 and len(only_enc) == 1:
            with_sid[0]["peer_enc_uin"] = with_sid[0]["peer_enc_uin"] or only_enc[0]["peer_enc_uin"]
            merged_list = with_sid

    return auth, merged_list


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
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Cookie": auth["cookie"],
        "User-Agent": auth["user_agent"],
    }
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(API_URL, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                res = json.loads(raw.decode("utf-8"))
            req_res = res.get("req", {})
            if req_res.get("code", -1) != 0:
                raise RuntimeError(f"API 返回错误 code={req_res.get('code')}: {str(req_res)[:300]}")
            return req_res.get("data", {})
        except Exception as e:
            if attempt == max_retries:
                raise
            wait = min(8.0, 0.8 * attempt)
            print(f"    [!] 第 {attempt} 次请求异常 ({e})，{wait:.1f}s 后重试...", flush=True)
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
        oldest_ts = oldest.get("time") or 0
        oldest_str = (
            datetime.datetime.fromtimestamp(oldest_ts).strftime("%Y-%m-%d %H:%M:%S")
            if oldest_ts
            else "未知"
        )

        if page == 1 or page % 10 == 0 or new_count == 0 or not has_more:
            elapsed = time.time() - t0
            print(
                f"[第 {page:04d} 页] 本页 {len(msgs):3d} 条 | 新增 {new_count:3d} | "
                f"累计 {len(all_by_id):6d} 条 | has_more={has_more} | 最早: {oldest_str} | {elapsed:.1f}s",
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


def guess_ext(url, content_type=""):
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    m = re.search(r"\.(jpg|jpeg|png|webp|gif)(?:\?|$)", url.lower())
    if m:
        return "." + m.group(1)
    return ".jpg"


def download_one_image(task):
    idx, urls, base_name, images_dir = task
    headers = {"User-Agent": "Mozilla/5.0"}
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        p = os.path.join(images_dir, base_name + ext)
        if os.path.exists(p) and os.path.getsize(p) > 200:
            return idx, f"images/{base_name}{ext}", True, "cached"

    last_err = ""
    for url in urls:
        if not url or not url.startswith("http"):
            continue
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = resp.read()
                    if len(data) < 100:
                        raise RuntimeError(f"empty body ({len(data)}B)")
                    ext = guess_ext(url, resp.headers.get("Content-Type", ""))
                    fname = base_name + ext
                    full_path = os.path.join(images_dir, fname)
                    with open(full_path, "wb") as f:
                        f.write(data)
                    return idx, f"images/{fname}", True, f"ok({len(data)}B)"
            except Exception as e:
                last_err = str(e)
                time.sleep(0.4 * (attempt + 1))
    return idx, "", False, last_err


def export_all(raw_messages, my_uin, session_info, output_dir, download_images=True, workers=16):
    images_dir = os.path.join(output_dir, "images")
    os.makedirs(images_dir, exist_ok=True)

    raw_json_path = os.path.join(output_dir, "raw_messages.json")
    with open(raw_json_path, "w", encoding="utf-8") as f:
        json.dump(raw_messages, f, ensure_ascii=False)
    print(f"[+] 已保存原始消息备份: {raw_json_path} ({len(raw_messages)} 条)")

    peer_uin = session_info["peer_uin"]
    my_nick = "我"
    peer_nick = session_info["peer_nick"] or "对方"
    my_avatar_url = ""
    peer_avatar_url = ""

    for m in reversed(raw_messages):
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
            sender_name = (fu.get("nick") or "系统").strip()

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
            "id": m.get("id", ""),
            "time": ts,
            "time_str": time_str,
            "date": date_str,
            "sender_role": role,
            "sender_uin": uin,
            "sender_name": sender_name,
            "msg_type": msg_type_num,
            "type": "text",
            "text": content,
            "title": title,
            "url": orig_url,
            "pic_url": pic_url,
            "width": meta.get("width", 0),
            "height": meta.get("height", 0),
            "image_local": "",
        }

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
            f"[+] 开始并发下载 {len(download_tasks)} 张图片（{workers} 线程，优先无损原图）...",
            flush=True,
        )
        t_img = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for idx_code, rel_path, ok, _ in ex.map(download_one_image, avatar_tasks):
                if ok:
                    if idx_code == -1:
                        avatar_local["me"] = rel_path
                    elif idx_code == -2:
                        avatar_local["peer"] = rel_path

            futures = [ex.submit(download_one_image, t) for t in download_tasks]
            done_cnt = 0
            for fut in concurrent.futures.as_completed(futures):
                rec_i, rel_path, ok, _ = fut.result()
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
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "peer_name": peer_nick,
                "my_name": my_nick,
                "session_id": session_info["session_id"],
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
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["序号", "精确时间", "发送方", "类型", "内容", "标题", "本地图片", "原图链接"])
        for r in records:
            w.writerow(
                [
                    r["index"],
                    r["time_str"],
                    r["sender_name"],
                    r["type"],
                    r["text"],
                    r["title"],
                    r["image_local"],
                    r["url"] or r["pic_url"],
                ]
            )

    # 3. TXT
    txt_path = os.path.join(output_dir, "chat_history.txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        for r in records:
            if r["type"] == "image":
                f.write(f"[{r['time_str']}] {r['sender_name']}: [图片: {r['image_local'] or r['url']}]\n")
            elif r["type"] == "card":
                f.write(f"[{r['time_str']}] {r['sender_name']}: [卡片] {r['title']} - {r['text']} ({r['url']})\n")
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
            else '<div class="avatar placeholder"></div>'
        )

        if r["type"] == "image":
            img_src = r["image_local"] or r["url"] or r["pic_url"]
            body = (
                f'<img class="chat-img" src="{html.escape(img_src)}" loading="lazy" '
                f'onclick="openLightbox(this.src)" alt="图片">'
            )
            search_txt = "[图片]"
        elif r["type"] == "card":
            cover = (
                f'<img class="card-cover" src="{html.escape(r["image_local"])}" loading="lazy">'
                if r["image_local"]
                else ""
            )
            link_open = (
                f'<a class="card-link" href="{html.escape(r["url"])}" target="_blank">'
                if r["url"].startswith("http")
                else '<div class="card-link">'
            )
            link_close = "</a>" if r["url"].startswith("http") else "</div>"
            body = (
                f'{link_open}{cover}<div class="card-info">'
                f'<div class="card-title">{html.escape(r["title"] or "分享内容")}</div>'
                f'<div class="card-desc">{html.escape(r["text"])}</div>'
                f"</div>{link_close}"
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
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>QQ 音乐聊天记录 - {html.escape(peer_nick)}</title>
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
  .msg-main {{ display: flex; flex-direction: column; max-width: 72%; }}
  .msg-row.me .msg-main {{ align-items: flex-end; }}
  .msg-row.peer .msg-main {{ align-items: flex-start; }}
  .sender {{ font-size: 12px; color: #888; margin: 0 4px 4px; }}
  .sender .ts {{ font-size: 11px; color: #aaa; margin-left: 6px; }}
  .bubble {{ padding: 10px 14px; border-radius: 12px; line-height: 1.55; font-size: 15px; word-break: break-word; box-shadow: 0 1px 2px rgba(0,0,0,0.06); }}
  .peer .bubble {{ background: #fff; border-top-left-radius: 3px; }}
  .me .bubble {{ background: #95ec69; border-top-right-radius: 3px; }}
  .system .bubble {{ background: #e0e0e0; color: #555; font-size: 13px; }}
  .chat-img {{ max-width: 300px; max-height: 400px; border-radius: 8px; display: block; cursor: zoom-in; }}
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
<div id="lightbox" onclick="this.style.display='none'"><img id="lightboxImg" src=""></div>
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
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_doc)

    return html_path, json_path, csv_path, txt_path, len(records), total_imgs, ok_cnt, fail_cnt


def main():
    parser = argparse.ArgumentParser(
        description="从 QQ 音乐抓包 HAR 文件一键全量导出私信聊天记录与无损原图"
    )
    parser.add_argument("har", nargs="?", default="captured.har", help="Reqable / 抓包导出的 HAR 文件路径（默认 captured.har）")
    parser.add_argument("-o", "--output", default="output", help="导出目录（默认 ./output）")
    parser.add_argument("--page-size", type=int, default=100, help="单页拉取条数（默认 100）")
    parser.add_argument("--delay", type=float, default=0.08, help="翻页请求间隔秒数（默认 0.08）")
    parser.add_argument("--workers", type=int, default=16, help="原图并发下载线程数（默认 16）")
    parser.add_argument("--no-images", action="store_true", help="仅导出文字和链接，不下载原图")
    parser.add_argument("--list", action="store_true", help="仅解析 HAR 中包含的会话目标并退出（不拉取消息）")
    parser.add_argument("--session-index", type=int, default=None, help="当 HAR 中有多个会话时，直接指定导出第几个（从 1 开始）")
    args = parser.parse_args()

    if not os.path.exists(args.har):
        print(f"[!] 找不到 HAR 文件: {args.har}")
        sys.exit(1)

    print(f"[+] 正在解析 HAR 文件: {args.har}", flush=True)
    auth, sessions = parse_har(args.har)
    print(f"[+] 已读取当前账号凭据（检测到 {len(sessions)} 个私信会话）", flush=True)

    if not sessions:
        print("[!] HAR 中未检测到任何私信会话。")
        sys.exit(1)

    if args.list:
        for i, s in enumerate(sessions, start=1):
            print(f"  [{i}] session_id={s['session_id'] or '(待首屏解析)'} | peer_uin={s['peer_uin'] or '-'} | enc_uin={s['peer_enc_uin'] or '-'}")
        return

    if len(sessions) == 1:
        chosen = sessions[0]
    elif args.session_index is not None:
        if 1 <= args.session_index <= len(sessions):
            chosen = sessions[args.session_index - 1]
        else:
            print(f"[!] --session-index 超出范围（1~{len(sessions)}）")
            sys.exit(1)
    else:
        print("\n检测到多个私信会话，请选择要导出的目标：")
        for i, s in enumerate(sessions, start=1):
            print(f"  [{i}] session_id={s['session_id'] or '(首屏自动解析)'} | user_id={s['peer_uin'] or s['peer_enc_uin']}")
        sel = input(f"请输入序号 (1-{len(sessions)}，默认 1): ").strip()
        idx = int(sel) if sel.isdigit() and 1 <= int(sel) <= len(sessions) else 1
        chosen = sessions[idx - 1]

    print("[+] 正在确认会话元数据...", flush=True)
    session_info = resolve_session_meta(auth, chosen)
    print(
        f"[+] 目标联系人: {session_info['peer_nick']} | session_id: {session_info['session_id']}\n"
        f"[+] 开始全量拉取历史消息（每页 {args.page_size} 条）...\n",
        flush=True,
    )

    os.makedirs(args.output, exist_ok=True)
    t_start = time.time()
    raw_messages = fetch_all_messages(
        auth, session_info, page_size=args.page_size, delay_sec=args.delay
    )
    print(f"\n[+] 全量消息拉取完成！共 {len(raw_messages)} 条，耗时 {time.time() - t_start:.1f} 秒。")
    if not raw_messages:
        print("[!] 未拉取到任何消息。")
        return

    html_p, json_p, csv_p, txt_p, n_msg, n_img, ok_img, fail_img = export_all(
        raw_messages,
        auth["my_uin"],
        session_info,
        args.output,
        download_images=not args.no_images,
        workers=args.workers,
    )
    print(f"\n[✓] 全部导出完成！总耗时 {time.time() - t_start:.1f} 秒")
    print(f"    - 总消息数: {n_msg} 条")
    print(f"    - 图片总数: {n_img} 张（原图下载成功 {ok_img}，失败 {fail_img}）")
    print(f"    - HTML 图文版: {os.path.abspath(html_p)}")
    print(f"    - JSON 备份  : {os.path.abspath(json_p)}")
    print(f"    - CSV  表格  : {os.path.abspath(csv_p)}")
    print(f"    - TXT  纯文本: {os.path.abspath(txt_p)}")
    print("\n[安全提醒] 导出完成后，请妥善保存或删除你的 .har 文件（其中包含登录 Cookie）。")


if __name__ == "__main__":
    main()
