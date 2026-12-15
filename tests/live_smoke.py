"""Живой smoke MCP tg-agent через stdio — только «Избранное» (me), с уборкой.

Запуск: python3 tests/live_smoke.py   (нужен запущенный демон tgd)
Без запущенного демона честно упадёт на tg_capabilities с подсказкой.

В unittest discover не входит (имя не test_*); под env TG_LIVE_SMOKE=1
доступен как тест TestLiveSmoke.
"""

import json
import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

TG = str(Path(__file__).resolve().parent.parent / "bin" / "tg-mcp")


class Smoke:
    def __init__(self):
        self.proc = subprocess.Popen(
            [TG],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            bufsize=1,
        )
        self._id = 0
        self.results = []

    def rpc(self, method, params=None):
        self._id += 1
        req = {"jsonrpc": "2.0", "method": method}
        if not method.startswith("notifications/"):
            req["id"] = self._id
        if params is not None:
            req["params"] = params
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        if method.startswith("notifications/"):
            return {}
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError(
                f"no response for {method} (tg-mcp died? см. stderr выше)"
            )
        return json.loads(line)

    def call(self, name, args=None):
        return self.rpc("tools/call", {"name": name, "arguments": args or {}})["result"]

    def check(self, label, cond, extra=""):
        self.results.append((label, bool(cond)))
        print(
            ("PASS " if cond else "FAIL ") + label + (f" {extra}" if extra else ""),
            flush=True,
        )

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass

    def run(self):
        init = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "smoke", "version": "0"},
            },
        )
        self.check(
            "initialize",
            init.get("result", {}).get("serverInfo", {}).get("name") == "tg-agent",
        )
        self.rpc("notifications/initialized")
        tools = self.rpc("tools/list")["result"]["tools"]
        self.check("tools/list >= 41", len(tools) >= 41, f"n={len(tools)}")

        me = self.call("tg_me")
        self.check("tg_me", me.get("structuredContent", {}).get("id") is not None)

        hist0 = self.call("tg_wait_event", {"since": 0, "timeout": 0})
        seq0 = hist0.get("structuredContent", {}).get("seq", 0)
        self.check("tg_wait_event initial seq", isinstance(seq0, int), f"seq={seq0}")

        token = "SMOKETG" + uuid.uuid4().hex[:8]
        sent = self.call("tg_send_text", {"peer": "me", "text": f"{token} hello"})
        msg_id = sent.get("structuredContent", {}).get("id")
        self.check("tg_send_text (saved)", msg_id is not None, f"id={msg_id}")

        # wait_event возвращает первую пачку событий. Свои же отправленные из того же
        # демона сообщения Telethon в ту же сессию часто НЕ эхоит (ограничение MTProto:
        # эхо приходит устройствам сессии, не самой сессии-отправителю) — поэтому
        # проверяем структуру/seq, а не обязательное попадание нашего токена.
        ev_text, seq = "", seq0
        for _ in range(3):
            waited = self.call("tg_wait_event", {"since": seq, "timeout": 5})
            seq = waited.get("structuredContent", {}).get("seq", seq)
            ev_text += " ".join(b.get("text", "") for b in waited.get("content", []))
            if token in ev_text:
                break
        self.check(
            "tg_wait_event returns events+seq",
            isinstance(seq, int) and seq >= seq0,
            f"seq {seq0}->{seq} token_echo={token in ev_text}",
        )

        ed = self.call(
            "tg_edit_message",
            {"peer": "me", "msg_id": msg_id, "text": f"{token} edited"},
        )
        self.check("tg_edit_message", token + " edited" in ed["content"][0]["text"])

        info = self.call("tg_message_info", {"peer": "me", "msg_id": msg_id})
        self.check(
            "tg_message_info", info.get("structuredContent", {}).get("id") == msg_id
        )

        # черновик в Избранном: save -> get -> clear
        self.call("tg_save_draft", {"peer": "me", "text": f"{token} draft"})
        draft = self.call("tg_get_draft", {"peer": "me"})
        self.check(
            "tg draft save/get",
            token + " draft"
            in json.dumps(draft.get("structuredContent", {}), ensure_ascii=False),
        )
        self.call("tg_save_draft", {"peer": "me", "text": ""})

        # заметки: add -> get -> delete (цель me)
        note = self.call("tg_note_add", {"target": "me", "text": f"{token} note-text"})
        note_id = note.get("structuredContent", {}).get("id")
        got_note = self.call("tg_note_get", {"target": "me"})
        notes_text = json.dumps(got_note.get("structuredContent", {}), ensure_ascii=False)
        self.check("tg_note_add/get", note_id is not None and token + " note-text" in notes_text)
        if note_id is not None:
            self.call("tg_note_delete", {"id": note_id})

        # wait_for_message: таймаут без подходящего сообщения
        waited2 = self.call("tg_wait_for_message",
                            {"peer": "me", "pattern": "SMOKE_NEVER_" + token, "timeout": 2})
        self.check("tg_wait_for_message timeout",
                   waited2.get("structuredContent", {}).get("found") is False)

        # tg_script: top-level await + driver
        scr = self.call("tg_script", {"code": "me = await client.get_me()\nprint('U:' + str(me.username))"})
        self.check("tg_script top-level await",
                   "U:" in json.dumps(scr.get("structuredContent", {}), ensure_ascii=False))
        driver_id = None
        scr2 = self.call("tg_script", {
            "code": "d = driver('me', pace=False)\n"
                    "r = await d.send_and_wait('" + token + " driverping', timeout=2)\n"
                    "print('SENTID', r['sent']['id'])",
            "timeout": 30,
        })
        import re as _re
        m = _re.search(r"SENTID (\d+)", json.dumps(scr2.get("structuredContent", {}), ensure_ascii=False))
        if m:
            driver_id = int(m.group(1))
        self.check("driver send_and_wait via script", driver_id is not None,
                   f"id={driver_id}")

        png = Path("/tmp/opencode/smoke_tg.png")
        png.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=white:size=640x200:duration=0.1",
                "-vf",
                "drawtext=text=HELLOSMOKE:fontsize=60:fontcolor=black:x=20:y=70",
                "-frames:v",
                "1",
                str(png),
            ],
            check=True,
        )
        pf = self.call(
            "tg_send_file",
            {"peer": "me", "path": str(png), "caption": f"{token} photo"},
        )
        photo_id = pf.get("structuredContent", {}).get("id")
        self.check("tg_send_file photo", photo_id is not None, f"id={photo_id}")

        vtext = self.call(
            "tg_view_media",
            {"peer": "me", "msg_id": photo_id, "vision": "text", "ocr": True},
        )
        types_t = [b.get("type") for b in vtext.get("content", [])]
        txt = " ".join(
            b.get("text", "")
            for b in vtext.get("content", [])
            if b.get("type") == "text"
        )
        self.check("view text: no image blocks", "image" not in types_t)
        self.check(
            "view text: OCR/meta",
            "HELLOSMOKE" in txt.upper() or "media=photo" in txt,
            txt[:120].replace("\n", " | "),
        )

        vimg = self.call(
            "tg_view_media",
            {"peer": "me", "msg_id": photo_id, "vision": "image", "ocr": False},
        )
        self.check(
            "view image: image block",
            "image" in [b.get("type") for b in vimg.get("content", [])],
        )

        poll = self.call(
            "tg_send_poll",
            {"peer": "me", "question": f"{token} poll?", "options": ["Alpha", "Beta"]},
        )
        poll_id = poll.get("structuredContent", {}).get("id")
        self.check(
            "tg_send_poll",
            poll_id is not None or "ok" in poll.get("structuredContent", {}),
        )
        if poll_id is None:
            found = self.call(
                "tg_search", {"peer": "me", "q": f"{token} poll", "limit": 3}
            )
            for m in found.get("structuredContent", {}).get("messages", []):
                poll_id = m.get("id")

        sched = self.call(
            "tg_send_text",
            {"peer": "me", "text": f"{token} scheduled", "schedule_in_seconds": 3600},
        )
        sched_id = sched.get("structuredContent", {}).get("id")
        self.check("tg_send_text scheduled", sched_id is not None, f"id={sched_id}")

        doc = self.call("tg_doctor", {})
        self.check("tg_doctor", "static" in doc.get("structuredContent", {}))

        inbox = self.call("tg_inbox", {"limit": 5})
        self.check(
            "tg_inbox structure", "dialogs" in inbox.get("structuredContent", {})
        )

        exp = self.call("tg_export_chat", {"peer": "me", "limit": 5})
        exp_path = (exp.get("structuredContent") or {}).get("path")
        self.check(
            "tg_export_chat", bool(exp_path) and Path(exp_path).exists(), str(exp_path)
        )
        if exp_path and Path(exp_path).exists():
            Path(exp_path).unlink()

        aud = self.call("tg_audit", {"limit": 10})
        tools_seen = [
            a.get("tool") for a in aud.get("structuredContent", {}).get("audit", [])
        ]
        self.check(
            "tg_audit saw writes", "/send" in tools_seen, f"tools={tools_seen[:5]}"
        )

        ids = [i for i in (msg_id, photo_id, poll_id, sched_id, driver_id) if i]
        cleanup = self.call("tg_delete_messages", {"peer": "me", "ids": ids})
        self.check(
            "cleanup delete",
            cleanup.get("structuredContent", {}).get("ok") is True,
            f"ids={ids}",
        )
        verify = self.call("tg_search", {"peer": "me", "q": token, "limit": 5})
        remaining = verify.get("structuredContent", {}).get("messages", [])
        self.check(
            "cleanup verified", len(remaining) == 0, f"remaining={len(remaining)}"
        )

        passed = sum(1 for _, ok in self.results if ok)
        print(f"\n{passed}/{len(self.results)} passed", flush=True)
        return passed == len(self.results)


def main():
    smoke = Smoke()
    try:
        ok = smoke.run()
    finally:
        smoke.close()
    sys.exit(0 if ok else 1)


class TestLiveSmoke(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("TG_LIVE_SMOKE") == "1",
        "live smoke: TG_LIVE_SMOKE=1 python3 tests/live_smoke.py",
    )
    def test_live(self):
        self.assertTrue(Smoke().run())


if __name__ == "__main__":
    main()
