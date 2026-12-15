"""BotDriver — драйвер взаимодействия с ботами/чатами из tg_script и триггеров.

Зачем: агент в живой сессии писал свой pglib (пулинг get_messages в цикле,
sleep/cat через shell, run_coroutine_threadsafe-костыли) — 34 tg_script +
43 shell-вызова вместо пары вызовов. Driver даёт готовые примитивы:

    d = driver(peer)                      # в tg_script namespace: driver(peer, ...)
    r = await d.send_and_wait("/myphones", pattern="телефон", timeout=30)
    r = await d.click_and_wait(msg_id, text="Нерабочие", pattern="категори")
    msgs = await d.wait_reply(after_id, pattern="Готово", quiet=3)

Особенности поддержанных ботов:
- бот может НЕ отвечать на callback (BotResponseTimeoutError) — click() это
  переживает и возвращает {"timeout": True}: действие могло сработать правкой.
- бот может редактировать своё сообщение вместо нового — wait_reply с
  include_edited_id замечает изменение текста/кнопок исходного сообщения.
- анти-спам: pace() — случайная пауза между действиями (min_delay..max_delay),
  FloodWaitError повторяется после ожидания, а не роняет сценарий.
"""

import asyncio
import random
import re

from .api import buttons_meta, find_button, msg_brief


async def sleep_random(min_s=0.8, max_s=2.5):
    await asyncio.sleep(random.uniform(float(min_s), float(max_s)))


async def _with_flood(make_coro, retries=2):
    from telethon.errors import FloodWaitError

    for attempt in range(retries + 1):
        try:
            return await make_coro()
        except FloodWaitError as e:
            if attempt >= retries:
                raise
            await asyncio.sleep(min(int(getattr(e, "seconds", 5) or 5), 120) + 1)


def _fingerprint(m) -> tuple:
    btns = tuple(
        (
            b.get("index"),
            b.get("text"),
            b.get("kind"),
            b.get("data_b64") or b.get("url"),
        )
        for b in buttons_meta(m)
    )
    return ((getattr(m, "message", None) or ""), btns)


class BotDriver:
    def __init__(
        self, client, peer, *, bot_id=None, min_delay=0.8, max_delay=2.5, pace=True
    ):
        self.client = client
        self.peer = peer
        self.bot_id = bot_id
        self.min_delay = float(min_delay)
        self.max_delay = float(max_delay)
        self.pace_enabled = bool(pace)

    async def pace(self):
        if self.pace_enabled:
            await sleep_random(self.min_delay, self.max_delay)

    # ---------- чтение ----------
    async def get(self, msg_id):
        m = await self.client.get_messages(self.peer, ids=int(msg_id))
        return msg_brief(m) if m is not None else None

    async def latest(self, limit=5):
        msgs = await self.client.get_messages(self.peer, limit=limit)
        return [msg_brief(m) for m in (msgs or [])]

    async def find_button_message(self, pattern=None, limit=15):
        """Самое свежее сообщение с кнопками (опц. фильтр по тексту regex)."""
        rx = re.compile(pattern, re.IGNORECASE | re.S) if pattern else None
        msgs = await self.client.get_messages(self.peer, limit=limit)
        for m in msgs or []:
            btns = buttons_meta(m)
            if not btns:
                continue
            if rx and not rx.search(m.message or ""):
                continue
            return msg_brief(m)
        return None

    # ---------- отправка / клики ----------
    async def send(self, text, *, reply_to=None):
        await self.pace()
        msg = await _with_flood(
            lambda: self.client.send_message(self.peer, text, reply_to=reply_to)
        )
        return msg_brief(msg)

    async def click(
        self,
        msg_id,
        *,
        text=None,
        index=None,
        row=None,
        col=None,
        data=None,
        data_prefix=None,
    ):
        """Клик по кнопке. Возвращает словарь как tg_click_button; таймаут бота не ошибка."""
        await self.pace()
        msg = await self.client.get_messages(self.peer, ids=int(msg_id))
        if msg is None:
            return {"error": "message not found"}
        buttons = buttons_meta(msg)
        target = find_button(buttons, index=index, row=row, col=col, text=text)
        if target is None and (data is not None or data_prefix is not None):
            for b in buttons:
                if data is not None and b.get("data") == data:
                    target = b
                    break
                if data_prefix is not None and (b.get("data") or "").startswith(
                    data_prefix
                ):
                    target = b
                    break
        if target is None:
            return {"error": "button not found", "buttons": buttons}
        kind = target["kind"]
        if target.get("markup") == "reply_keyboard" and kind == "reply_text":
            sent = await self.send(target["text"])
            return {"button": target, "action": "sent_reply_text", "sent": sent}
        if kind == "callback":
            import base64

            from telethon.errors import BotResponseTimeoutError
            from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

            raw = base64.b64decode(target.get("data_b64") or "")
            inp = await self.client.get_input_entity(self.peer)
            try:
                res = await _with_flood(
                    lambda: self.client(
                        GetBotCallbackAnswerRequest(
                            peer=inp, msg_id=int(msg_id), data=raw
                        )
                    )
                )
                return {
                    "button": target,
                    "action": "callback_answer",
                    "message": getattr(res, "message", None),
                    "alert": bool(getattr(res, "alert", False)),
                    "url": getattr(res, "url", None),
                }
            except BotResponseTimeoutError:
                return {
                    "button": target,
                    "action": "callback_answer",
                    "timeout": True,
                    "note": "бот не ответил на callback; действие могло сработать правкой сообщения — смотри wait_reply(include_edited_id)",
                }
        if kind in ("url", "url_auth", "webview"):
            return {"button": target, "action": "open_url", "url": target.get("url")}
        return {"button": target, "action": f"unsupported:{kind}"}

    # ---------- ожидание ----------
    def _matches(self, text, sender_id, pattern, from_user):
        if from_user is not None and sender_id != from_user:
            return False
        if pattern and not re.search(pattern, text or "", re.IGNORECASE | re.S):
            return False
        return True

    async def wait_reply(
        self,
        after_id=0,
        *,
        pattern=None,
        from_user=None,
        timeout=30,
        quiet=2.0,
        include_edited_id=None,
        limit=15,
    ):
        """Ждать сообщения новее after_id (и/или правки include_edited_id).

        Возвращает список msg_brief; пустой — таймаут. Устаканивается после
        quiet секунд без новых подходящих сообщений.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout)
        found: dict[int, dict] = {}
        last_new = loop.time()
        edited_fp = None
        if include_edited_id is not None:
            m0 = await self.client.get_messages(self.peer, ids=int(include_edited_id))
            edited_fp = _fingerprint(m0) if m0 is not None else None
        while loop.time() < deadline:
            msgs = await self.client.get_messages(self.peer, limit=limit)
            progressed = False
            for m in msgs or []:
                if include_edited_id is not None and m.id == int(include_edited_id):
                    fp = _fingerprint(m)
                    if (
                        edited_fp is not None
                        and fp != edited_fp
                        and self._matches(
                            m.message or "",
                            getattr(m, "sender_id", None),
                            pattern,
                            from_user,
                        )
                    ):
                        edited_fp = fp
                        found[m.id] = msg_brief(m)
                        progressed = True
                    continue
                if m.id <= int(after_id or 0) or m.id in found:
                    continue
                if not self._matches(
                    m.message or "", getattr(m, "sender_id", None), pattern, from_user
                ):
                    continue
                found[m.id] = msg_brief(m)
                progressed = True
            if progressed:
                last_new = loop.time()
            elif found and loop.time() - last_new >= float(quiet):
                break
            await asyncio.sleep(random.uniform(0.5, 1.0))
        return [found[k] for k in sorted(found)]

    async def wait_next(self, *, pattern=None, from_user=None, timeout=30, quiet=2.0):
        """Ждать следующее подходящее сообщение от настоящего момента."""
        latest = await self.client.get_messages(self.peer, limit=1)
        after_id = latest[0].id if latest else 0
        return await self.wait_reply(
            after_id, pattern=pattern, from_user=from_user, timeout=timeout, quiet=quiet
        )

    async def send_and_wait(
        self, text, *, pattern=None, timeout=30, quiet=2.0, from_user=None
    ):
        sent = await self.send(text)
        replies = await self.wait_reply(
            sent["id"],
            pattern=pattern,
            from_user=from_user,
            timeout=timeout,
            quiet=quiet,
        )
        return {"sent": sent, "replies": replies}

    async def click_and_wait(
        self, msg_id, *, pattern=None, timeout=30, quiet=2.0, from_user=None, **click_kw
    ):
        res = await self.click(msg_id, **click_kw)
        replies = await self.wait_reply(
            msg_id,
            pattern=pattern,
            from_user=from_user,
            timeout=timeout,
            quiet=quiet,
            include_edited_id=msg_id,
        )
        return {"click": res, "replies": replies}
