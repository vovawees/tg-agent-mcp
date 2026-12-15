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


if __name__ == "__main__":
    unittest.main()
