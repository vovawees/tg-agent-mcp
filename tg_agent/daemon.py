"""tgd — демон: держит MTProto-сессию, слушает события, отдаёт HTTP API на 127.0.0.1."""

import argparse
import asyncio
import collections
import fcntl
import logging
import logging.handlers
import signal
import sys
import time
from pathlib import Path

from aiohttp import web
from telethon import TelegramClient, events, utils as tl_utils

from . import api, config
from .config import load_config
from .db import MessageDB
from .triggers import TriggerEngine, TriggerContext

log = logging.getLogger("tg-agent")


def setup_logging():
    config.ensure_dirs()
    fmt = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(
        config.LOG_DIR / "tgd.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)


class Daemon:
    def __init__(self, cfg: dict):
        self.config = cfg
        if config.SESSION_PATH.exists():
            try:
                config.SESSION_PATH.chmod(0o600)
            except OSError:
                pass
        self.client = TelegramClient(
            str(config.SESSION_PATH), cfg["api_id"], cfg["api_hash"]
        )
        if config.SESSION_PATH.exists():
            try:
                config.SESSION_PATH.chmod(0o600)
            except OSError:
                pass
        self.db = MessageDB(config.DB_PATH)
        self.triggers = TriggerEngine(self)
        self._peer_cache: dict[int, set[str]] = {}
        self._archived: set[int] | None = None
        self._archived_at = 0.0
        self._archived_lock = asyncio.Lock()
        self._me_cache = None
        self._me_at = 0.0
        self._started_at = time.time()
        self._writable_ids: set[int] | None = None
        self._write_ts: collections.deque = collections.deque()
        # Кольцевой буфер событий для long-poll /events (агенты ждут, а не поллят).
        self._event_seq = 0
        self._events: collections.deque = collections.deque(maxlen=300)

    async def get_me_cached(self, ttl=300):
        if self._me_cache is not None and time.time() - self._me_at < ttl:
            return self._me_cache
        me = await self.client.get_me()
        self._me_cache, self._me_at = me, time.time()
        return me

    def push_event(self, kind, peer_id, msg_id, sender_id=None, text="", media=None):
        self._event_seq += 1
        self._events.append(
            {
                "seq": self._event_seq,
                "type": kind,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                "peer_id": peer_id,
                "msg_id": msg_id,
                "sender_id": sender_id,
                "text": (text or "")[:300],
                "media": media,
            }
        )
        return self._event_seq

    def events_since(self, since: int):
        return [e for e in self._events if e["seq"] > since]

    # ---------- guardrails: writable_peers + rate limit ----------
    async def _resolve_writable_ids(self) -> set[int]:
        if self._writable_ids is not None:
            return self._writable_ids
        ids: set[int] = set()
        for entry in self.config.get("writable_peers") or []:
            try:
                peer = entry
                if isinstance(peer, str):
                    alias = api.load_aliases().get(peer.strip().lower())
                    if alias is not None:
                        peer = alias
                    p = str(peer).strip()
                    if p.lower() == "me":
                        ids.add((await self.get_me_cached()).id)
                        continue
                    peer = (
                        int(p)
                        if p.lstrip("-").isdigit()
                        else (p if p.startswith("@") else "@" + p)
                    )
                ent = await self.client.get_entity(peer)
                ids.add(tl_utils.get_peer_id(ent))
            except Exception:
                log.exception("writable_peers: cannot resolve %r", entry)
        self._writable_ids = ids
        return ids

    async def check_writable(self, entity) -> bool:
        """True, если запись в этот чат разрешена (пустой writable_peers = везде)."""
        if not (self.config.get("writable_peers") or []):
            return True
        allowed = await self._resolve_writable_ids()
        try:
            pid = tl_utils.get_peer_id(entity)
        except Exception:
            pid = getattr(entity, "id", None)
        return pid in allowed

    def rate_allow(self) -> bool:
        """Лимит записывающих вызовов в минуту (config send_rate_per_min, 0=без лимита)."""
        limit = int(self.config.get("send_rate_per_min") or 0)
        if limit <= 0:
            return True
        now = time.monotonic()
        while self._write_ts and now - self._write_ts[0] > 60:
            self._write_ts.popleft()
        if len(self._write_ts) >= limit:
            return False
        self._write_ts.append(now)
        return True

    async def peer_keys(self, peer_id):
        """Множество строк-ключей для матчинга фильтров: id и username (lower)."""
        if peer_id is None:
            return {""}
        peer_id = int(peer_id)
        if peer_id in self._peer_cache:
            return self._peer_cache[peer_id]
        keys = {str(peer_id), str(abs(peer_id))}
        try:
            ent = await self.client.get_entity(peer_id)
            uname = getattr(ent, "username", None)
            if uname:
                keys.add(uname.lower())
            title = getattr(ent, "title", None)
            if title:
                keys.add(title.lower())
        except Exception:
            pass
        self._peer_cache[peer_id] = keys
        return keys

    async def archived_peer_ids(self) -> set[int]:
        """ID архивных чатов (marked ids), кэш 120 сек, без stampede под локом."""
        if self._archived is not None and time.time() - self._archived_at < 120:
            return self._archived
        async with self._archived_lock:
            if self._archived is not None and time.time() - self._archived_at < 120:
                return self._archived
            ids: set[int] = set()
            try:
                # ignore_pinned=True обязателен: с дефолтом Telethon первый чанк
                # GetDialogs (exclude_pinned=False) притаскивает закреплённые
                # чаты главного списка и в архивную папку — pinned ≠ archived.
                async for d in self.client.iter_dialogs(
                    archived=True, limit=None, ignore_pinned=True
                ):
                    try:
                        ids.add(tl_utils.get_peer_id(d.entity))
                    except Exception:
                        try:
                            ids.add(d.id)
                        except Exception:
                            pass
            except Exception:
                log.exception("failed to fetch archived dialogs")
            self._archived = ids
            self._archived_at = time.time()
            log.info("archived peers: %d", len(ids))
            return ids

    async def recent_stickers(self):
        from telethon.tl.functions.messages import GetRecentStickersRequest

        res = await self.client(GetRecentStickersRequest(attached=False, hash=0))
        return getattr(res, "stickers", []) or []

    def script_namespace(self):
        """Пространство имён для /script и trigger-контекста без живого события."""
        import re as _re
        from pathlib import Path as _P

        class _NoEvent:
            chat_id = None
            sender_id = None
            id = None
            raw_text = ""
            message = None

        ctx = TriggerContext(self, _NoEvent())

        async def wait_for(chat, from_user=None, pattern=None, timeout=300):
            return await ctx.wait_for(
                chat, from_user=from_user, pattern=pattern, timeout=timeout
            )

        async def send(peer, text, **kw):
            return await self.client.send_message(peer, text, **kw)

        async def send_file(peer, path, **kw):
            return await self.client.send_file(peer, path, **kw)

        from .driver import BotDriver, sleep_random

        def driver(peer, **kw):
            """BotDriver: send_and_wait / click_and_wait / wait_reply с пейсингом и FloodWait-ретраями."""
            return BotDriver(self.client, peer, **kw)

        async def wait_for_message(peer, pattern=None, timeout=30, from_user=None):
            """Ждать следующее сообщение в чате (после текущего момента). Возвращает msg_brief или None."""
            d = BotDriver(self.client, peer)
            got = await d.wait_next(
                pattern=pattern, timeout=timeout, from_user=from_user, quiet=0.5
            )
            return got[0] if got else None

        return {
            "client": self.client,
            "db": self.db,
            "triggers": self.triggers,
            "asyncio": asyncio,
            "re": _re,
            "Path": _P,
            "send": send,
            "send_file": send_file,
            "wait_for": wait_for,
            "run_opencode": ctx.run_opencode,
            "download": ctx.download,
            "recent_stickers": self.recent_stickers,
            "BotDriver": BotDriver,
            "driver": driver,
            "sleep_random": sleep_random,
            "wait_for_message": wait_for_message,
            "print": print,
        }

    async def _on_new_message(self, event):
        if event.chat_id in await self.archived_peer_ids():
            return  # архивные чаты не логируем и не триггерим
        log.info(
            "event: out=%s chat=%s sender=%s text=%r",
            getattr(event.message, "out", None),
            event.chat_id,
            event.sender_id,
            (event.raw_text or "")[:80],
        )
        try:
            sender = await event.get_sender()
            sender_name = tl_utils.get_display_name(sender) if sender else None
            chat = await event.get_chat()
            peer_name = tl_utils.get_display_name(chat) if chat else None
            media = api.media_kind(event.message)
            self.db.insert(
                peer_id=event.chat_id,
                msg_id=event.id,
                peer_name=peer_name,
                sender_id=event.sender_id,
                sender_name=sender_name,
                text=event.raw_text,
                media_type=media,
                date=event.date,
                out=bool(event.message.out),
            )
        except Exception:
            log.exception("failed to log message")
        self.push_event(
            "new",
            event.chat_id,
            event.id,
            sender_id=event.sender_id,
            text=event.raw_text or "",
            media=api.media_kind(event.message),
        )
        try:
            await self.triggers.handle_event(event)
        except Exception:
            log.exception("trigger dispatch failed")

    async def _on_edited_message(self, event):
        """Правка: обновляем лог, пушим событие и диспатчим триггеры по новому тексту."""
        try:
            if event.chat_id in await self.archived_peer_ids():
                return
        except Exception:
            pass
        try:
            self.db.update_text(event.chat_id, event.id, event.raw_text or "")
        except Exception:
            log.exception("failed to log edited message")
        self.push_event(
            "edit",
            event.chat_id,
            event.id,
            sender_id=event.sender_id,
            text=event.raw_text or "",
            media=api.media_kind(event.message),
        )
        try:
            await self.triggers.handle_event(event)
        except Exception:
            log.exception("trigger dispatch failed (edit)")

    async def _on_deleted_message(self, event):
        """Удаление: чистим лог и пушим событие. Триггеры не дёргаем (текста уже нет)."""
        chat_id = getattr(event, "chat_id", None)
        ids = [int(i) for i in (getattr(event, "deleted_ids", None) or [])]
        if chat_id is None or not ids:
            return
        try:
            self.db.delete_ids(chat_id, ids)
        except Exception:
            log.exception("failed to log deleted messages")
        for mid in ids:
            self.push_event("delete", chat_id, mid)

    async def run(self):
        if not self.client.is_connected():
            await self.client.connect()
        if not await self.client.is_user_authorized():
            log.error(
                "Session not authorized. Run: python -m tg_agent.login code && python -m tg_agent.login verify <code>"
            )
            sys.exit(2)
        me = await self.client.get_me()
        log.info("authorized as %s (id=%s)", tl_utils.get_display_name(me), me.id)

        self.client.add_event_handler(self._on_new_message, events.NewMessage)
        self.client.add_event_handler(self._on_edited_message, events.MessageEdited)
        self.client.add_event_handler(self._on_deleted_message, events.MessageDeleted)
        self._me_cache, self._me_at = me, time.time()
        self.triggers.load_all()

        app = api.make_app(self)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", int(self.config.get("port", 8787)))
        await site.start()
        log.info("API listening on http://127.0.0.1:%s", self.config.get("port", 8787))

        stop = asyncio.Event()

        def _stop(*_):
            stop.set()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _stop)

        await stop.wait()
        log.info("shutting down")
        await runner.cleanup()
        await self.client.disconnect()
        self.db.close()


def main():
    parser = argparse.ArgumentParser(prog="tgd")
    parser.parse_args()
    setup_logging()

    config.ensure_dirs()
    lock_file = open(config.LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("tgd already running (lock held)", file=sys.stderr)
        sys.exit(1)

    cfg = load_config()
    daemon = Daemon(cfg)
    try:
        asyncio.run(daemon.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
