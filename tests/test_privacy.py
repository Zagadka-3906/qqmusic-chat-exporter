"""只使用临时目录、虚构 HAR 和模拟网络响应。运行 python -m unittest discover -s tests。"""

import base64
import contextlib
import csv
import http.client
import io
import json
import sys
import tempfile
import unittest
import urllib.request
import urllib.response
import zlib
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import export_from_har as app


ACCOUNT = "8118"
PEER = "8228"
SESSION = f"{ACCOUNT}_{PEER}"
CONTACT = {"session_id": SESSION, "peer_uin": PEER, "peer_nick": "fixture-peer"}
MEDIA = "https://test.qpic.cn/example.png?demo=fixture-link"
PNG = b"\x89PNG\r\n\x1a\n" + b"test" * 60


def entry(account=ACCOUNT, peer=PEER, compressed=False):
    body = json.dumps({
        "comm": {"qq": account, "br": "1", "field": "fixture-auth"},
        "read": {
            "module": "music.privateMsg.PrivateMsgRead",
            "method": "GetMessage",
            "param": {"user_id": peer, "session_id": account + "_" + peer},
        },
    })
    post = {"text": body}
    if compressed:
        post = {"encoding": "base64", "text": base64.b64encode(zlib.compress(body.encode())).decode()}
    return {"request": {
        "url": "https://u6.y.qq.com/cgi-bin/musics.fcg",
        "headers": [{"name": "Cookie", "value": "fixture-cookie"}],
        "postData": post,
    }}


def message(i=1, kind=1, **meta):
    return {
        "id": f"fixture-id-{i}", "time": 1700000000 + i, "msg_type": kind,
        "from_user": {"uin": PEER, "nick": "fixture-peer", "avatar": MEDIA},
        "meta_data": meta,
    }


def response(messages, more=False):
    data = {"messages": messages, "has_more": more}
    return io.BytesIO(json.dumps({"req": {"code": 0, "data": data}}).encode())


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.har = self.root / "fixture-source.har"
        self.out = self.root / "fixture-output"
        self.write_har(entry())
        self.logs = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(self.logs))
        stack.enter_context(contextlib.redirect_stderr(self.logs))
        stack.enter_context(patch("socket.create_connection", side_effect=AssertionError("禁止联网")))
        stack.enter_context(patch("time.sleep"))

    def write_har(self, *entries):
        self.har.write_text(json.dumps({"log": {"entries": entries}}), encoding="utf-8")

    def cli(self, *args):
        with patch.object(sys, "argv", ["export_from_har.py", str(self.har), "-o", str(self.out), *args]):
            app.main()

    def export(self, messages, **options):
        return app.export_all(messages, ACCOUNT, CONTACT, self.out, **options)

    def assert_private_logs(self):
        logs = self.logs.getvalue()
        for value in ("fixture-", SESSION, ACCOUNT, PEER, str(self.root)):
            self.assertNotIn(value, logs)

    def test_list_and_invalid_selection_never_request_history(self):
        self.write_har(entry(), entry(peer="303", compressed=True))
        with patch.object(app, "open_request") as request:
            self.cli("--list")
            self.assertIn("[2]", self.logs.getvalue())
            with patch("builtins.input", return_value=""):
                self.cli()
            with patch("builtins.input", return_value="bad"), self.assertRaises(SystemExit):
                self.cli()
            with self.assertRaises(SystemExit):
                self.cli("--session-index", "0")
            request.assert_not_called()
        self.assertFalse(self.out.exists())
        self.assert_private_logs()

    def test_mixed_accounts_and_unrelated_endpoints_rejected(self):
        self.write_har(entry(), entry(account="404"))
        with self.assertRaises(app.ExportError):
            app.parse_har(self.har)
        other = entry()
        other["request"]["url"] = "https://test.invalid/cgi-bin/musics.fcg"
        self.write_har(other)
        with self.assertRaises(app.ExportError):
            app.parse_har(self.har)

    def test_default_output_and_pagination(self):
        newest = message(2, 3, url=MEDIA)
        older = message(1, content="<示例> & 你好")
        pages = [response([newest]), response([newest], True), response([newest, older])]
        with patch.object(app, "open_request", side_effect=pages) as request:
            self.cli("--no-images")
        self.assertEqual(request.call_count, 3)
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, app.API_URL)
        self.assertEqual(req.get_header("Cookie"), "fixture-cookie")
        self.assertNotIn("Cookie", req.headers)
        self.assertEqual(json.loads(req.data)["req"]["param"]["last_id"], "fixture-id-2")
        self.assertFalse((self.out / "raw_messages.json").exists())
        records = json.loads((self.out / "chat_history.json").read_bytes())["messages"]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["text"], "<示例> & 你好")
        self.assertEqual(records[0]["sender_name"], "对方")
        self.assertNotIn("sender_uin", records[0])
        for path in self.out.glob("chat_history.*"):
            data = path.read_text(encoding="utf-8-sig")
            for value in ("fixture-", SESSION, PEER, "test.qpic.cn"):
                self.assertNotIn(value, data)
        self.assert_private_logs()

    def test_unrelated_session_ids_stay_separate_and_mismatched_response_stops(self):
        other = entry(peer="opaque-peer")
        body = json.loads(other["request"]["postData"]["text"])
        del body["read"]["param"]["session_id"]
        other["request"]["postData"]["text"] = json.dumps(body)
        self.write_har(entry(), other)
        _, sessions = app.parse_har(self.har)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]["peer_enc_uin"], "")
        wrong = {"session": {"session_id": "fixture-wrong"}, "messages": [message()]}
        reply = io.BytesIO(json.dumps({"req": {"code": 0, "data": wrong}}).encode())
        with patch.object(app, "open_request", return_value=reply), self.assertRaises(SystemExit):
            self.cli("--session-index", "1")
        self.assertFalse(self.out.exists())
        self.assert_private_logs()

    def test_explicit_private_backup_does_not_log_or_embed_remote_urls(self):
        msgs = [message(1, 3, url=MEDIA), message(2, title="分享", url=MEDIA)]
        with patch.object(app, "open_request", side_effect=[response(msgs), response(msgs)]):
            self.cli("--include-private", "--no-images")
        self.assertEqual(json.loads((self.out / "raw_messages.json").read_bytes()), msgs)
        data = json.loads((self.out / "chat_history.json").read_bytes())
        self.assertEqual(data["session_id"], SESSION)
        self.assertEqual(data["messages"][0]["url"], MEDIA)
        page = (self.out / "chat_history.html").read_text(encoding="utf-8")
        self.assertNotIn(MEDIA, page)
        self.assertIn("[图片未下载]", page)
        self.assertIn("Content-Security-Policy", page)
        self.assert_private_logs()

    def test_no_redirect_is_followed(self):
        auth, _ = app.parse_har(self.har)
        for status in (301, 302, 303, 307, 308):
            headers = Message()
            headers["Location"] = "https://redirect.invalid/fixture-link"
            reply = urllib.response.addinfourl(io.BytesIO(), headers, app.API_URL, status)
            reply.msg = "fixture-error"
            with self.subTest(status=status), patch.object(
                urllib.request.HTTPSHandler, "https_open", return_value=reply
            ) as send:
                with self.assertRaisesRegex(app.ExportError, "重定向"):
                    app.fetch_page(auth, {})
                self.assertEqual(send.call_count, 1)
                self.assertEqual(send.call_args.args[0].full_url, app.API_URL)

    def test_media_policy_and_no_cookie(self):
        for untrusted in ("https://qpic.cn.invalid/a", "https://user@qpic.cn/a",
                          "https://qpic.cn:90/a", "file:///demo", "https://127.0.0.1/a",
                          "https://bad.invalid/a", "https://example.invalid\\@qpic.cn/a"):
            self.assertFalse(app.media_url(untrusted))
        with patch.object(app, "open_request", return_value=io.BytesIO(PNG)) as request:
            self.export([message(1, 3, url=MEDIA.replace("https:", "http:"))])
        request.assert_called_once()
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, MEDIA)
        self.assertIsNone(req.get_header("Cookie"))
        self.assertEqual((self.out / "images/img_0001.png").read_bytes(), PNG)
        self.assertFalse((self.out / "images/avatar_peer.png").exists())

    def test_missing_media_and_hostile_text_never_create_remote_elements(self):
        msgs = [message(1, 3, url=MEDIA), message(2, 3, url="https://test.invalid/media"),
                message(3, title='<img src="https://test.invalid/a">', url=MEDIA)]
        with patch.object(app, "open_request", return_value=io.BytesIO(b"<html>oops</html>")) as request:
            result = self.export(msgs)
        request.assert_called_once()
        self.assertEqual(result[-1], 2)
        html = (self.out / "chat_history.html").read_text(encoding="utf-8")
        self.assertEqual(html.count("[图片未下载]"), 2)
        self.assertNotIn('<img src="https:', html)
        self.assertNotIn("href=", html)
        self.assertIn("&lt;img", html)

    def test_nonempty_directory_never_reused(self):
        self.out.mkdir()
        (self.out / "images").mkdir()
        old = self.out / "images/img_0001.png"
        old.write_bytes(PNG)
        with patch.object(app, "open_request") as request:
            with self.assertRaises(app.ExportError):
                self.export([message(1, 3, url=MEDIA)])
            with self.assertRaises(SystemExit):
                self.cli()
            request.assert_not_called()
        self.assertEqual(old.read_bytes(), PNG)
        self.assertFalse((self.out / "chat_history.html").exists())
        self.assert_private_logs()

    def test_partial_image_response_is_not_written(self):
        with patch.object(app, "open_request", side_effect=http.client.IncompleteRead(b"fixture-partial")):
            result = self.export([message(1, 3, url=MEDIA)])
        self.assertEqual(result[-1], 1)
        self.assertFalse(list((self.out / "images").iterdir()))
        self.assert_private_logs()

    def test_csv_formula_like_fields_are_text_but_json_is_unchanged(self):
        m = message(content="=1+1", title="+demo", url="@demo")
        m["from_user"]["nick"] = "-demo"
        self.export([m], include_private=True, download_images=False)
        with (self.out / "chat_history.csv").open(encoding="utf-8-sig", newline="") as f:
            row = list(csv.reader(f))[1]
        for idx in (2, 4, 5, 7):
            self.assertTrue(row[idx].startswith("'"))
        for example in (" \t=1", "\ufeff+demo", "＠demo", "\rtext"):
            self.assertTrue(app.csv_cell(example).startswith("'"))
        data = json.loads((self.out / "chat_history.json").read_bytes())
        self.assertEqual(data["messages"][0]["text"], "=1+1")

    def test_cli_errors_redact_input_paths_and_responses(self):
        errors = [OSError("fixture-link"), io.BytesIO(b'{"req":{"code":1,"error":"fixture-error"}}')]
        with patch.object(app, "open_request", side_effect=errors), self.assertRaises(SystemExit):
            self.cli()
        self.har.write_text("{", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.cli()
        self.assert_private_logs()

    def test_resolve_session_meta_fallback_when_all_recent_from_self(self):
        auth, _ = app.parse_har(self.har)
        self_msg = {
            "id": "fixture-self-1", "time": 1700000100, "msg_type": 0,
            "from_user": {"uin": ACCOUNT, "nick": "self"},
            "meta_data": {"content": "hello"},
        }
        payload = {
            "req": {"code": 0, "data": {
                "session": {"session_id": SESSION},
                "messages": [self_msg],
            }}
        }
        target = {"session_id": "", "peer_uin": "", "peer_enc_uin": "enc-peer"}
        with patch.object(app, "open_request", return_value=io.BytesIO(json.dumps(payload).encode())):
            info = app.resolve_session_meta(auth, target)
        self.assertEqual(info["session_id"], SESSION)
        self.assertEqual(info["peer_uin"], PEER)

    def test_html_modern_features_and_grouping_preserve_csp(self):
        m1 = message(1, content="第一条")
        m2 = message(2, content="第二条")
        m3 = {
            "id": "fixture-sys", "time": 1700000010, "msg_type": 0,
            "from_user": {"uin": ""}, "tips": "系统提示", "meta_data": {},
        }
        self.export([m1, m2, m3], download_images=False)
        page = (self.out / "chat_history.html").read_text(encoding="utf-8")
        self.assertIn("Content-Security-Policy", page)
        self.assertIn("prefers-color-scheme: dark", page)
        self.assertIn("themeBtn", page)
        self.assertIn("lbPrev", page)
        self.assertIn("msg-row peer grouped", page)
        self.assertNotIn("href=", page)
        self.assertNotIn('<img src="https:', page)


if __name__ == "__main__":
    unittest.main()
