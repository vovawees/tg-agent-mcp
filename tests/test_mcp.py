"""Unit-тесты MCP-сервера и media_adapt (без живого Telegram).

Запуск: .venv/bin/python -m unittest discover -s tests -v
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tg_agent import media_adapt
from tg_agent.mcp_server import TOOLS, DaemonUnavailable, Server, ToolError


class FakeClient:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def get(self, path, params=None, timeout=180):
        self.calls.append(("GET", path, params))
        if self.fail:
            raise DaemonUnavailable("daemon down (fake)")
        if path == "/me":
            return {"id": 1, "type": "user", "name": "Me"}
        if path == "/capabilities":
            return {"version": "test"}
        if path == "/message":
            return {
                "id": params["id"],
                "text": "cap",
                "media": "photo",
                "media_meta": {"kind": "photo", "mime": "image/png", "size": 3},
            }
        if path == "/download":
            return {"path": self.photo_path, "kind": "photo"}
        if path == "/inbox":
            return {"dialogs": [{"id": 5, "name": "Chat", "username": "chat",
                                 "unread_count": 2,
                                 "recent": [{"id": 9, "date": "2026-01-01T10:00:00+00:00",
                                             "out": False, "sender_name": "Ann",
                                             "text": "привет", "media": "photo",
                                             "media_meta": {"kind": "photo"}}]}],
                    "count": 1}
        if path == "/events":
            return {"events": [{"seq": 7, "type": "new", "peer_id": 5, "msg_id": 9,
                                "sender_id": 5, "text": "привет",
                                "media": None}], "seq": 7}
        if path == "/doctor":
            return {"ok": True}
        if path == "/audit":
            return [{"id": 1, "tool": "/send"}]
        if path == "/history":
            return [{"id": 3, "date": "2026-01-01T10:00:00+00:00", "out": True,
                     "sender_name": "Me", "text": "hi there", "media": None,
                     "media_meta": None}]
        if path == "/export":
            return {"path": "/tmp/export.md", "count": 3, "media_downloaded": 0}
        if path == "/bot_commands":
            return {"commands": [{"command": "start", "description": "Старт"}], "count": 1}
        if path == "/bot_info":
            return {"name": "Bot", "description": "", "commands": [],
                    "menu_button": {"type": "BotMenuButtonWebApp", "text": "App",
                                    "url": "https://example.com/app"}}
        if path == "/profile_photo":
            return {"path": self.photo_path, "peer": {"id": 1}}
        if path == "/reactions":
            return {"counts": [{"emoji": "👍", "count": 2}], "who": []}
        return {"ok": True}

    def post(self, path, body=None, timeout=180):
        self.calls.append(("POST", path, body))
        if self.fail:
            raise DaemonUnavailable("daemon down (fake)")
        return {"id": 99, "text": (body or {}).get("text", "")}


def rpc(server, method, params=None, rid=1):
    req = {"jsonrpc": "2.0", "method": method}
    if rid is not None:
        req["id"] = rid
    if params is not None:
        req["params"] = params
    return server.handle(req)


class TestProtocol(unittest.TestCase):
    def setUp(self):
        self.srv = Server(FakeClient())

    def test_initialize_echoes_supported_version_and_instructions(self):
        r = rpc(self.srv, "initialize", {"protocolVersion": "2025-06-18"})
        res = r["result"]
        self.assertEqual(res["protocolVersion"], "2025-06-18")
        self.assertEqual(res["serverInfo"]["name"], "tg-agent")
        self.assertIn("vision", res["instructions"])
        self.assertIn("tools", res["capabilities"])

    def test_initialize_unknown_version_falls_back(self):
        r = rpc(self.srv, "initialize", {"protocolVersion": "2999-01-01"})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")

    def test_tools_list_unique_and_schematised(self):
        r = rpc(self.srv, "tools/list")
        tools = r["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(len(names), 28)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["description"])
        for must in (
            "tg_view_media",
            "tg_capabilities",
            "tg_send_poll",
            "tg_transcribe",
            "tg_delete_messages",
        ):
            self.assertIn(must, names)

    def test_ping_and_unknown_method(self):
        self.assertEqual(rpc(self.srv, "ping")["result"], {})
        err = rpc(self.srv, "server/discover")
        self.assertEqual(err["error"]["code"], -32601)

    def test_notification_no_response(self):
        self.assertIsNone(rpc(self.srv, "notifications/initialized", rid=None))

    def test_unknown_tool_is_error_result_not_crash(self):
        r = rpc(self.srv, "tools/call", {"name": "tg_nope", "arguments": {}})
        self.assertTrue(r["result"]["isError"])

    def test_prompts_and_resources_listed(self):
        prompts = rpc(self.srv, "prompts/list")["result"]["prompts"]
        self.assertEqual(
            {p["name"] for p in prompts},
            {"check_inbox", "summarize_chat", "draft_reply"},
        )
        resources = rpc(self.srv, "resources/list")["result"]["resources"]
        self.assertTrue(any(r_["uri"] == "tg://capabilities" for r_ in resources))

    def test_capabilities_survives_daemon_down(self):
        srv = Server(FakeClient(fail=True))
        r = rpc(srv, "tools/call", {"name": "tg_capabilities", "arguments": {}})
        self.assertFalse(r["result"].get("isError", False))
        data = r["result"]["structuredContent"]
        self.assertFalse(data["daemon"]["available"])
        self.assertIn("vision", data)

    def test_tool_error_becomes_is_error_result(self):
        srv = Server(FakeClient(fail=True))
        r = rpc(srv, "tools/call", {"name": "tg_me", "arguments": {}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("daemon down", r["result"]["content"][0]["text"])


class TestProfiles(unittest.TestCase):
    def test_precedence(self):
        with mock.patch.dict(os.environ, {"TG_AGENT_VISION": "text"}):
            self.assertEqual(media_adapt.resolve_profile("video", {})[0], "video")
            self.assertEqual(
                media_adapt.resolve_profile(None, {"vision": "video"})[0], "text"
            )
        with mock.patch.dict(os.environ, {}, clear=True):
            os.environ.pop("TG_AGENT_VISION", None)
            self.assertEqual(
                media_adapt.resolve_profile(None, {"vision": "auto"}),
                ("image", "config.json:vision (auto)"),
            )
            self.assertEqual(media_adapt.resolve_profile()[0], "image")
        with self.assertRaises(media_adapt.MediaAdaptError):
            media_adapt.resolve_profile("hologram", {})


needs_ffmpeg = unittest.skipUnless(shutil.which("ffmpeg"), "no ffmpeg")


class TestMediaAdapt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = mock.patch.object(
            media_adapt.config, "MEDIA_DIR", Path(self.tmp.name) / "media"
        )
        self.m.start()
        (Path(self.tmp.name) / "media").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.m.stop()
        self.tmp.cleanup()

    def _photo(self):
        p = Path(self.tmp.name) / "hello.png"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=red:size=320x240:duration=0.1",
                "-frames:v",
                "1",
                str(p),
            ],
            check=True,
        )
        return p

    def _video(self):
        p = Path(self.tmp.name) / "clip.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x240:rate=10:duration=2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=2",
                "-shortest",
                "-pix_fmt",
                "yuv420p",
                str(p),
            ],
            check=True,
        )
        return p

    @needs_ffmpeg
    def test_photo_text_profile_has_no_image_blocks(self):
        content, _ = media_adapt.adapt(self._photo(), "photo", vision="text", ocr=False)
        self.assertTrue(all(b["type"] == "text" for b in content))
        self.assertIn("OCR", content[0]["text"])

    @needs_ffmpeg
    def test_photo_image_profile_has_image_block(self):
        content, artifacts = media_adapt.adapt(
            self._photo(), "photo", vision="image", ocr=False
        )
        self.assertTrue(any(b["type"] == "image" for b in content))
        self.assertGreaterEqual(len(artifacts), 2)

    @needs_ffmpeg
    def test_video_image_profile_frames(self):
        content, _ = media_adapt.adapt(
            self._video(), "video", vision="image", transcribe_audio=False, ocr=False
        )
        imgs = [b for b in content if b["type"] == "image"]
        self.assertGreaterEqual(len(imgs), 3)
        text = " ".join(b.get("text", "") for b in content if b["type"] == "text")
        self.assertIn("frame @", text)

    @needs_ffmpeg
    def test_video_text_profile_no_images_but_frames_text(self):
        content, _ = media_adapt.adapt(
            self._video(), "video", vision="text", transcribe_audio=False, ocr=False
        )
        self.assertTrue(all(b["type"] == "text" for b in content))
        text = content[0]["text"]
        self.assertIn("frame @", text)
        self.assertIn("duration_sec", text)

    @needs_ffmpeg
    def test_video_video_profile_poster_and_path(self):
        content, _ = media_adapt.adapt(
            self._video(), "video", vision="video", transcribe_audio=False, ocr=False
        )
        imgs = [b for b in content if b["type"] == "image"]
        self.assertEqual(len(imgs), 1)  # poster only
        text = " ".join(b.get("text", "") for b in content if b["type"] == "text")
        self.assertIn("MCP не имеет video-контента", text)

    @needs_ffmpeg
    def test_probe_and_document_text(self):
        v = self._video()
        info = media_adapt.probe_media(v)
        self.assertAlmostEqual(info["duration_sec"], 2.0, delta=0.5)
        txt = Path(self.tmp.name) / "note.txt"
        txt.write_text("привет из файла")
        content, _ = media_adapt.adapt(txt, "document", vision="text")
        self.assertIn("привет из файла", content[0]["text"])

    def test_tools_registry_matches_handlers(self):
        for t in TOOLS:
            self.assertTrue(callable(t["handler"]), t["name"])



class TestCompactAndNewTools(unittest.TestCase):
    def setUp(self):
        self.fake = FakeClient()
        self.srv = Server(self.fake)

    def call(self, name, args=None):
        return rpc(self.srv, "tools/call", {"name": name, "arguments": args or {}})["result"]

    def test_history_compact_default_json_structured(self):
        r = self.call("tg_history", {"peer": "me"})
        text = r["content"][0]["text"]
        self.assertIn("[3]", text)
        self.assertIn("hi there", text)
        self.assertNotIn("{", text)  # compact, не JSON
        self.assertEqual(r["structuredContent"]["messages"][0]["id"], 3)

    def test_history_json_format_and_thread_passthrough(self):
        r = self.call("tg_history", {"peer": "me", "thread_id": 42, "format": "json"})
        self.assertIn("\"id\": 3", r["content"][0]["text"])
        params = self.fake.calls[-1][2]
        self.assertEqual(params["thread_id"], 42)

    def test_inbox_compact(self):
        r = self.call("tg_inbox", {})
        self.assertIn("== Chat", r["content"][0]["text"])
        self.assertIn("[photo]", r["content"][0]["text"])
        self.assertEqual(r["structuredContent"]["count"], 1)

    def test_wait_event(self):
        r = self.call("tg_wait_event", {"since": 6, "timeout": 1})
        self.assertIn("[7] new", r["content"][0]["text"])
        self.assertEqual(r["structuredContent"]["seq"], 7)

    def test_send_text_schedule_and_thread_passthrough(self):
        self.call("tg_send_text", {"peer": "me", "text": "later",
                                   "schedule_in_seconds": 3600, "thread_id": 9})
        body = self.fake.calls[-1][2]
        self.assertEqual(body["schedule_in_seconds"], 3600)
        self.assertEqual(body["thread_id"], 9)

    def test_search_filters_passthrough(self):
        self.call("tg_search", {"q": "x", "media": "photos", "from_user": "@ann",
                                "min_date": "2026-01-01"})
        params = self.fake.calls[-1][2]
        self.assertEqual(params["media"], "photos")
        self.assertEqual(params["from_user"], "@ann")
        self.assertEqual(params["min_date"], "2026-01-01")

    def test_export_and_doctor_and_audit(self):
        r = self.call("tg_export_chat", {"peer": "me", "limit": 10})
        self.assertEqual(r["structuredContent"]["count"], 3)
        r = self.call("tg_doctor", {})
        self.assertIn("static", r["structuredContent"])
        r = self.call("tg_audit", {})
        self.assertEqual(r["structuredContent"]["audit"][0]["tool"], "/send")

    def test_readonly_profile_hides_writes(self):
        srv = Server(FakeClient(), readonly=True)
        names = [t["name"] for t in rpc(srv, "tools/list")["result"]["tools"]]
        self.assertIn("tg_me", names)
        self.assertNotIn("tg_send_text", names)
        self.assertNotIn("tg_delete_messages", names)
        r = rpc(srv, "tools/call", {"name": "tg_send_text",
                                    "arguments": {"peer": "me", "text": "x"}})["result"]
        self.assertTrue(r["isError"])
        self.assertIn("disabled by profile", r["content"][0]["text"])

    def test_disable_patterns_and_server_name(self):
        srv = Server(FakeClient(), disable_patterns=["tg_delete_*", "tg_script"],
                     server_name="tg-work")
        names = [t["name"] for t in rpc(srv, "tools/list")["result"]["tools"]]
        self.assertNotIn("tg_delete_messages", names)
        self.assertNotIn("tg_script", names)
        self.assertIn("tg_send_text", names)
        init = rpc(srv, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "tg-work")

    def test_session_id_from_meta_reaches_client(self):
        fake = FakeClient()
        srv = Server(fake)
        rpc(srv, "tools/call", {"name": "tg_me", "arguments": {},
                                "_meta": {"ai.opencode/sessionID": "ses_123"}})
        self.assertEqual(fake.session_id, "ses_123")


class TestDoctorAndPrune(unittest.TestCase):
    def test_doctor_static_shape(self):
        from tg_agent import doctor

        d = doctor.collect_static(cfg={})
        for k in ("python", "extractors", "session", "vision", "hints", "version"):
            self.assertIn(k, d)

    def test_prune_adapted_removes_oldest(self):
        with tempfile.TemporaryDirectory() as td:
            import time as _time

            base = Path(td) / "adapted"
            media_dir = Path(td)
            for i, size in enumerate((600, 600)):
                d = base / f"old{i}"
                d.mkdir(parents=True)
                (d / "f.bin").write_bytes(b"x" * size)
                os.utime(d, (_time.time() - 1000 + i, _time.time() - 1000 + i))
            with mock.patch.object(media_adapt.config, "MEDIA_DIR", media_dir):
                res = media_adapt.prune_adapted(max_bytes=700)
            self.assertEqual(res["removed_dirs"], 1)
            self.assertTrue((base / "old1").exists())


class TestTriggerMatching(unittest.TestCase):
    def test_media_kind_filter_and_cooldown_fields(self):
        from tg_agent.triggers import Trigger

        t = Trigger(func=None, name="x", chat=None, from_user=None, pattern=None,
                    incoming=True, media_kinds={"photo"}, cooldown=30)
        self.assertTrue(t.matches(set(), set(), "", False, media_kind="photo"))
        self.assertFalse(t.matches(set(), set(), "", False, media_kind="voice"))
        self.assertFalse(t.matches(set(), set(), "", False, media_kind=None))


class TestDBExtras(unittest.TestCase):
    def test_audit_and_update_delete_and_fts(self):
        from tg_agent.db import MessageDB

        with tempfile.TemporaryDirectory() as td:
            db = MessageDB(Path(td) / "t.db")
            db.insert(peer_id=1, msg_id=1, text="hello world from fts",
                      media_type="photo", out=False)
            db.audit_insert(session_id="ses_1", tool="/send", peer="me", status=200)
            rows = db.search("world from")
            self.assertEqual(len(rows), 1, f"fts search failed: {rows}")
            self.assertTrue(db.update_text(1, 1, "edited text here"))
            self.assertEqual(db.search("edited")[0]["msg_id"], 1)
            self.assertEqual(db.search("hello world"), [])
            db.delete_ids(1, [1])
            self.assertEqual(db.search("edited"), [])
            aud = db.audit_recent(5)
            self.assertEqual(aud[0]["session_id"], "ses_1")
            db.close()


class TestButtonsMeta(unittest.TestCase):
    def _msg_with_buttons(self):
        from telethon.tl.types import (
            InlineButtonTypeCallback,
            InlineButtonTypeDisabled,
            InlineButtonTypeUrl,
            InlineButtonTypeWebView,
            KeyboardButtonStyle,
            KeyboardInlineButton,
            KeyboardInlineButtonRow,
            ReplyInlineMarkup,
        )

        class M:
            pass

        m = M()
        m.reply_markup = ReplyInlineMarkup(rows=[
            KeyboardInlineButtonRow(buttons=[
                KeyboardInlineButton(
                    text="Оплатить",
                    type=InlineButtonTypeCallback(data=b"pay:42"),
                    style=KeyboardButtonStyle(bg_primary=True),
                ),
                KeyboardInlineButton(
                    text="Сайт", type=InlineButtonTypeUrl(url="https://example.com")
                ),
            ]),
            KeyboardInlineButtonRow(buttons=[
                KeyboardInlineButton(
                    text="Играть", type=InlineButtonTypeWebView(url="https://t.me/bot/app")
                ),
                KeyboardInlineButton(text="Скоро", type=InlineButtonTypeDisabled()),
            ]),
        ])
        return m

    def test_buttons_meta_kinds_styles_data(self):
        import base64

        from tg_agent.api import buttons_meta

        btns = buttons_meta(self._msg_with_buttons())
        self.assertEqual(len(btns), 4)
        self.assertEqual(btns[0]["kind"], "callback")
        self.assertEqual(btns[0]["style"], "primary")
        self.assertEqual(base64.b64decode(btns[0]["data_b64"]), b"pay:42")
        self.assertEqual(btns[0]["data"], "pay:42")
        self.assertEqual((btns[0]["row"], btns[0]["col"]), (0, 0))
        self.assertEqual(btns[1]["kind"], "url")
        self.assertEqual(btns[2]["kind"], "webview")
        self.assertEqual(btns[3]["kind"], "disabled")
        self.assertEqual(btns[3]["index"], 3)

    def test_find_button_strategies(self):
        from tg_agent.api import buttons_meta, find_button

        btns = buttons_meta(self._msg_with_buttons())
        self.assertEqual(find_button(btns, index=2)["text"], "Играть")
        self.assertEqual(find_button(btns, row=1, col=0)["text"], "Играть")
        self.assertEqual(find_button(btns, text="Сайт")["index"], 1)
        self.assertIsNone(find_button(btns, index=99))
        self.assertIsNone(find_button(btns, text="нет такой"))

    def test_msg_brief_includes_buttons(self):
        from tg_agent.api import msg_brief

        m = self._msg_with_buttons()
        m.id, m.chat_id, m.date, m.sender_id = 7, 5, None, 5
        m.out, m.message, m.media, m.views = False, "hi", None, None
        m.reply_to, m.grouped_id, m.sender = None, None, None
        brief = msg_brief(m)
        self.assertEqual(len(brief["buttons"]), 4)


class TestNewToolPassthrough(unittest.TestCase):
    def setUp(self):
        self.fake = FakeClient()
        self.srv = Server(self.fake)

    def call(self, name, args=None):
        return rpc(self.srv, "tools/call", {"name": name, "arguments": args or {}})["result"]

    def test_click_button_passthrough(self):
        self.call("tg_click_button", {"peer": "@bot", "msg_id": 5, "index": 2})
        method, path, body = self.fake.calls[-1]
        self.assertEqual((method, path), ("POST", "/click_button"))
        self.assertEqual(body["index"], 2)

    def test_bot_commands_and_info(self):
        r = self.call("tg_bot_commands", {"peer": "@bot"})
        self.assertEqual(r["structuredContent"]["commands"][0]["command"], "start")
        r = self.call("tg_bot_info", {"peer": "@bot"})
        self.assertEqual(r["structuredContent"]["menu_button"]["type"],
                         "BotMenuButtonWebApp")

    def test_open_webapp_passthrough(self):
        self.call("tg_open_webapp", {"bot": "@bot", "short_name": "app"})
        method, path, body = self.fake.calls[-1]
        self.assertEqual(path, "/webapp_open")
        self.assertEqual(body["short_name"], "app")

    def test_vote_and_reactions_passthrough(self):
        self.call("tg_vote_poll", {"peer": "me", "msg_id": 3, "option": 1})
        self.assertEqual(self.fake.calls[-1][2]["option"], 1)
        r = self.call("tg_message_reactions", {"peer": "me", "msg_id": 3})
        self.assertEqual(r["structuredContent"]["counts"][0]["emoji"], "👍")

    def test_tools_count_grew(self):
        names = [t["name"] for t in TOOLS]
        self.assertGreaterEqual(len(names), 48)
        for must in ("tg_click_button", "tg_open_webapp", "tg_bot_commands",
                     "tg_view_profile_photo", "tg_inbox", "tg_wait_event", "tg_doctor"):
            self.assertIn(must, names)

if __name__ == "__main__":
    unittest.main()
