"""Триггер-движок: правила в ~/.config/tg-agent/triggers/*.py, горячая перезагрузка.

Обработчик — обычная async-функция, декорированная @trigger(...):

    from tg_agent.triggers import trigger

    @trigger(chat="@durov", from_user="some_user", pattern=r"рабочий ии")
    async def on_keyword(event, ctx):
        await ctx.reply(f"Принято: {event.raw_text}")
        await ctx.run_opencode(f"Выполни задачу из сообщения: {event.raw_text}")
"""

import asyncio
import importlib.util
import logging
import re
import sys
import time  # noqa: F401  (time.monotonic в engine; time также нужен dataclass-ам ниже)
from dataclasses import dataclass, field
from pathlib import Path

from . import config

log = logging.getLogger("tg-agent.triggers")


def _opencode_default_model() -> str:
    """Дефолтная модель из opencode.json — триггеры не отстают от смены дефолта вручную."""
    import json as _json

    try:
        cfg = _json.loads(
            (Path.home() / ".config" / "opencode" / "opencode.json").read_text()
        )
        if cfg.get("model"):
            return cfg["model"]
    except Exception:
        pass
    return "nvidia/thinkingmachines/inkling-2-small"


_TRIGGERS: list["Trigger"] = []


def trigger(
    func=None,
    *,
    chat=None,
    from_user=None,
    pattern=None,
    incoming=True,
    name=None,
    media_kind=None,
    cooldown=0,
):
    """Регистрирует функцию-обработчик.

    chat       — id (str/int), username с/без @, или None (все чаты)
    from_user  — id (str/int), username с/без @, или None (все авторы)
    pattern    — regex по тексту сообщения (search, case-insensitive)
    incoming   — только входящие (по умолчанию True)
    media_kind — kind медиа сообщения: строка или список
                 (photo/video/voice/audio/document/gif/sticker/...), None = любое
    cooldown   — мин. секунд между срабатываниями в одном чате (0 = без паузы)
    """

    def deco(fn):
        kinds = None
        if media_kind:
            kinds = {media_kind} if isinstance(media_kind, str) else set(media_kind)
        _TRIGGERS.append(
            Trigger(
                func=fn,
                name=name or fn.__name__,
                chat=_norm(chat),
                from_user=_norm(from_user),
                pattern=re.compile(pattern, re.IGNORECASE | re.S) if pattern else None,
                incoming=incoming,
                media_kinds=kinds,
                cooldown=float(cooldown or 0),
            )
        )
        return fn

    return deco(func) if func else deco


def _norm(v):
    if v is None:
        return None
    return str(v).lstrip("@").lower()


@dataclass
class Trigger:
    func: object
    name: str
    chat: str | None
    from_user: str | None
    pattern: re.Pattern | None
    incoming: bool
    module: str = ""
    media_kinds: set | None = None
    cooldown: float = 0.0

    def matches(self, chat_keys, sender_keys, text, outgoing, media_kind=None):
        if self.incoming and outgoing:
            return False
        if self.chat is not None and self.chat not in chat_keys:
            return False
        if self.from_user is not None and self.from_user not in sender_keys:
            return False
        if self.pattern is not None and not self.pattern.search(text or ""):
            return False
        if self.media_kinds is not None and media_kind not in self.media_kinds:
            return False
        return True


class TriggerContext:
    """Доступ, выдаваемый обработчикам: полный клиент + хелперы."""

    def __init__(self, daemon, event):
        self._d = daemon
        self.event = event
        self.client = daemon.client
        self.log = logging.getLogger(f"tg-agent.ctx.{event.chat_id}")

    # --- messaging helpers ---------------------------------------------------
    async def send(self, peer, text, **kw):
        return await self.client.send_message(peer, text, **kw)

    async def reply(self, text, **kw):
        return await self.client.send_message(
            self.event.chat_id, text, reply_to=self.event.id, **kw
        )

    async def react(self, emoji="👍", msg_id=None):
        from telethon.tl.functions.messages import SendReactionRequest
        from telethon.tl.types import ReactionEmoji

        await self.client(
            SendReactionRequest(
                peer=self.event.chat_id,
                msg_id=msg_id or self.event.id,
                reaction=[ReactionEmoji(emoticon=emoji)],
            )
        )

    async def typing(self, action="typing"):
        async with self.client.action(self.event.chat_id, action):
            await asyncio.sleep(0.1)

    async def download(self, msg=None, path=None):
        return await self.client.download_media(msg or self.event.message, file=path)

    def driver(self, peer=None, **kw):
        """BotDriver для чата события (или указанного пира): send_and_wait/click_and_wait с пейсингом."""
        from .driver import BotDriver

        return BotDriver(
            self.client, peer if peer is not None else self.event.chat_id, **kw
        )

    async def wait_for_message(
        self, peer=None, pattern=None, timeout=60, from_user=None
    ):
        """Ждать следующее сообщение (msg_brief) в чате события; None по таймауту."""
        d = self.driver(peer)
        got = await d.wait_next(
            pattern=pattern, timeout=timeout, from_user=from_user, quiet=0.5
        )
        return got[0] if got else None

    async def send_and_wait(self, text, pattern=None, timeout=30, quiet=2.0):
        """Отправить в чат события и дождаться ответа бота одним вызовом."""
        return await self.driver().send_and_wait(
            text, pattern=pattern, timeout=timeout, quiet=quiet
        )

    async def send_file(self, peer, file, **kw):
        return await self.client.send_file(peer, file, **kw)

    async def send_sticker(self, peer, sticker):
        """sticker: путь к файлу, file_id/document, или 'recent:N' (N-й из последних)."""
        if isinstance(sticker, str) and sticker.startswith("recent:"):
            idx = int(sticker.split(":", 1)[1])
            recent = await self._d.recent_stickers()
            doc = recent[idx]
            return await self.client.send_file(peer, doc)
        return await self.client.send_file(peer, sticker)

    # --- flow control ---------------------------------------------------------
    async def sleep(self, seconds):
        await asyncio.sleep(seconds)

    async def wait_for(self, chat, from_user=None, pattern=None, timeout=300):
        """Ждать следующее сообщение, подходящее под фильтры. None по таймауту."""
        from telethon import events as _events

        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        rx = re.compile(pattern, re.IGNORECASE | re.S) if pattern else None
        chat_n, from_n = _norm(chat), _norm(from_user)

        async def _handler(ev):
            if ev.chat_id in await self._d.archived_peer_ids():
                return
            keys_chat = await self._d.peer_keys(ev.chat_id)
            keys_from = await self._d.peer_keys(ev.sender_id)
            if chat_n and chat_n not in keys_chat:
                return
            if from_n and from_n not in keys_from:
                return
            if rx and not rx.search(ev.raw_text or ""):
                return
            if not fut.done():
                fut.set_result(ev)
            self.client.remove_event_handler(_handler)

        self.client.add_event_handler(_handler, _events.NewMessage)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.client.remove_event_handler(_handler)
            return None

    async def run_opencode(
        self,
        prompt,
        timeout=1800,
        cwd=None,
        model=None,
        retries=1,
    ):
        """Запустить headless OpenCode; вернуть текст ответа (без служебного шума).

        model=None → поле "model" из ~/.config/opencode/opencode.json,
        fallback — inkling-2-small (если конфиг не читается).
        """
        if not model:
            model = _opencode_default_model()
        import json as _json
        import re as _re
        import shutil

        exe = shutil.which("opencode") or str(
            Path.home() / ".opencode" / "bin" / "opencode"
        )

        def extract(raw: str) -> str:
            parts = []
            for line in raw.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    evt = _json.loads(line)
                except ValueError:
                    continue
                part = evt.get("part") or {}
                if evt.get("type") == "text" and part.get("type") == "text":
                    parts.append(part.get("text", ""))
            text = "".join(parts).strip()
            if text:
                return text
            return _re.sub(r"\x1b\[[0-9;]*m", "", raw).strip()

        last = ""
        for attempt in range(retries + 1):
            proc = await asyncio.create_subprocess_exec(
                exe,
                "run",
                "--format",
                "json",
                "-m",
                model,
                prompt,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd or str(Path.home()),
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout)
                last = extract(out.decode(errors="replace"))
            except asyncio.TimeoutError:
                proc.kill()
                last = f"[timeout after {timeout}s]"
            if last and not last.startswith("["):
                return last
            if attempt < retries:
                await asyncio.sleep(5)
        return last or "[opencode returned empty output]"

    # --- misc ------------------------------------------------------------------
    def recent_messages(self, peer_id=None, limit=20):
        return self._d.db.recent(peer_id, limit)

    def search_log(self, query, peer_id=None, limit=20):
        return self._d.db.search(query, peer_id, limit)


class TriggerEngine:
    def __init__(self, daemon, triggers_dir: Path | None = None):
        self.daemon = daemon
        self.dir = triggers_dir or config.TRIGGERS_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.triggers: list[Trigger] = []
        self._mtimes: dict[Path, float] = {}
        self._last_fired: dict[tuple, float] = {}
        self._semaphore: asyncio.Semaphore | None = None

    def load_all(self):
        global _TRIGGERS
        _TRIGGERS = []
        self._mtimes = {}
        for py in sorted(self.dir.glob("*.py")):
            self._load_file(py)
        self.triggers = list(_TRIGGERS)
        log.info("loaded %d trigger(s) from %s", len(self.triggers), self.dir)

    def _load_file(self, path: Path):
        mod_name = f"tg_trigger_{path.stem}_{int(path.stat().st_mtime * 1000)}"
        spec = importlib.util.spec_from_file_location(mod_name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
            for t in _TRIGGERS:
                if not t.module:
                    t.module = path.name
            self._mtimes[path] = path.stat().st_mtime
        except Exception:
            log.exception("failed to load trigger file %s", path)

    def maybe_reload(self):
        changed = []
        current = set(self.dir.glob("*.py"))
        for py in current:
            if self._mtimes.get(py) != py.stat().st_mtime:
                changed.append(py)
        for py in list(self._mtimes):
            if py not in current:
                changed.append(py)
        if changed:
            log.info("trigger files changed, reloading: %s", [p.name for p in changed])
            self.load_all()

    async def handle_event(self, event):
        try:
            self.maybe_reload()
        except Exception:
            log.exception("trigger reload failed")
        outgoing = bool(getattr(event.message, "out", False))
        text = event.raw_text or ""
        try:
            from .api import media_kind as _mk

            mk = _mk(event.message)
        except Exception:
            mk = None
        chat_keys = await self.daemon.peer_keys(event.chat_id)
        sender_keys = await self.daemon.peer_keys(event.sender_id)
        now = time.monotonic()
        for t in self.triggers:
            if not t.matches(chat_keys, sender_keys, text, outgoing, media_kind=mk):
                continue
            if t.cooldown > 0:
                key = (t.name, event.chat_id)
                if now - self._last_fired.get(key, 0.0) < t.cooldown:
                    log.info(
                        "trigger %s skipped (cooldown %.0fs, chat=%s)",
                        t.name,
                        t.cooldown,
                        event.chat_id,
                    )
                    continue
                self._last_fired[key] = now
            ctx = TriggerContext(self.daemon, event)
            log.info(
                "trigger %s fired (chat=%s sender=%s)",
                t.name,
                event.chat_id,
                event.sender_id,
            )
            asyncio.create_task(self._run_safe(t, event, ctx))

    async def _run_safe(self, t: Trigger, event, ctx: TriggerContext):
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(4)
        async with self._semaphore:
            try:
                await t.func(event, ctx)
            except Exception:
                log.exception("trigger %s failed", t.name)

    def list_triggers(self):
        return [
            {
                "name": t.name,
                "module": t.module,
                "chat": t.chat,
                "from_user": t.from_user,
                "pattern": t.pattern.pattern if t.pattern else None,
                "media_kinds": sorted(t.media_kinds) if t.media_kinds else None,
                "cooldown": t.cooldown or None,
            }
            for t in self.triggers
        ]
