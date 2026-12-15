"""HTTP API (только 127.0.0.1, Bearer-токен)."""

import asyncio
import hmac
import io
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import web
from telethon import utils as tl_utils
from telethon.tl.functions.contacts import GetContactsRequest
from telethon.tl.functions.messages import (
    GetRecentStickersRequest,
    GetSavedGifsRequest,
    SendReactionRequest,
)
from telethon.tl.types import (
    Channel,
    Chat,
    DocumentAttributeSticker,
    ReactionEmoji,
    User,
)

from . import config, media_adapt
from . import doctor as doctor_mod

log = logging.getLogger("tg-agent.api")

API_VERSION = "0.3.6"

WRITE_PATHS = {
    "/send",
    "/send_file",
    "/send_sticker",
    "/send_gif",
    "/send_poll",
    "/forward",
    "/react",
    "/edit",
    "/delete",
    "/pin",
    "/typing",
    "/draft",
    "/script",
    "/click_button",
    "/poll_vote",
    "/webapp_open",
    "/notes",
    "/notes/delete",
}


async def _retry_flood(make_coro, retries=2):
    """Повтор при FloodWaitError: подождать seconds (кап 120) и повторить."""
    from telethon.errors import FloodWaitError

    for attempt in range(retries + 1):
        try:
            return await make_coro()
        except FloodWaitError as e:
            if attempt >= retries:
                raise
            wait = min(int(getattr(e, "seconds", 5) or 5), 120)
            log.warning("FloodWait %ss on attempt %s — waiting", wait, attempt + 1)
            await asyncio.sleep(wait)


def _schedule_dt(body):
    """schedule_in_seconds | schedule_at (ISO) -> aware datetime | None."""
    if body.get("schedule_in_seconds") is not None:
        return datetime.now(timezone.utc) + timedelta(
            seconds=float(body["schedule_in_seconds"])
        )
    if body.get("schedule_at"):
        raw = str(body["schedule_at"]).replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


_alias_cache = {"mtime": 0.0, "map": {}}


def load_aliases():
    """Псевдонимы пиров из ~/.config/tg-agent/aliases.json: {"кофе": 123456789}.

    Значение может быть id (int/str-digits) или @username. Ключи — в нижнем регистре.
    """
    path = config.CONFIG_DIR / "aliases.json"
    try:
        st = path.stat()
    except FileNotFoundError:
        return {}
    if _alias_cache["mtime"] != st.st_mtime:
        try:
            data = json.loads(path.read_text())
            _alias_cache["map"] = {str(k).strip().lower(): v for k, v in data.items()}
            _alias_cache["mtime"] = st.st_mtime
        except Exception:
            log.exception("failed to load aliases.json")
            _alias_cache["map"] = {}
    return _alias_cache["map"]


def _j(data, status=200):
    return web.json_response(
        data,
        status=status,
        dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str),
    )


def media_kind(m):
    if not m.media:
        return None
    name = type(m.media).__name__
    doc = getattr(m.media, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", "") or ""
        attrs = [type(a).__name__ for a in (doc.attributes or [])]
        if "DocumentAttributeSticker" in attrs:
            return "sticker"
        if "DocumentAttributeAnimated" in attrs or "gif" in mime:
            return "gif"
        if "DocumentAttributeAudio" in attrs:
            for a in doc.attributes:
                if getattr(a, "voice", False):
                    return "voice"
            return "audio"
        if "DocumentAttributeVideo" in attrs or mime.startswith("video"):
            return "video"
        return "document"
    if name == "MessageMediaPhoto":
        return "photo"
    if name == "MessageMediaWebPage":
        return "webpage"
    if name == "MessageMediaGeo":
        return "geo"
    return name


def media_meta(m):
    """Подробные метаданные медиа одного сообщения (без скачивания)."""
    kind = media_kind(m)
    if kind is None:
        return None
    out = {"kind": kind}
    media = m.media
    doc = getattr(media, "document", None)
    if doc is not None:
        out.update(
            id=doc.id,
            mime=getattr(doc, "mime_type", None),
            size=getattr(doc, "size", None),
        )
        for a in getattr(doc, "attributes", []) or []:
            an = type(a).__name__
            if an == "DocumentAttributeFilename":
                out["name"] = getattr(a, "file_name", None)
            elif an == "DocumentAttributeVideo":
                out["duration_sec"] = getattr(a, "duration", None)
                out["width"], out["height"] = (
                    getattr(a, "w", None),
                    getattr(a, "h", None),
                )
            elif an == "DocumentAttributeAudio":
                out["duration_sec"] = getattr(a, "duration", None)
                out["title"] = getattr(a, "title", None)
                out["performer"] = getattr(a, "performer", None)
            elif an == "DocumentAttributeSticker":
                out["alt"] = getattr(a, "alt", None)
            elif an == "DocumentAttributeImageSize":
                out["width"], out["height"] = (
                    getattr(a, "w", None),
                    getattr(a, "h", None),
                )
        return out
    photo = getattr(media, "photo", None)
    sizes = getattr(photo, "sizes", None) or []
    if sizes:
        big = sizes[-1]
        out.update(
            width=getattr(big, "w", None),
            height=getattr(big, "h", None),
            size=getattr(big, "size", None),
        )
    webpage = getattr(media, "webpage", None)
    if webpage is not None:
        out.update(
            url=getattr(webpage, "url", None),
            site_name=getattr(webpage, "site_name", None),
        )
    geo = getattr(media, "geo", None)
    if geo is not None and getattr(geo, "point", None) is not None:
        out.update(
            lat=getattr(geo.point, "lat", None), long=getattr(geo.point, "long", None)
        )
    return out


def _button_style(b):
    style = getattr(b, "style", None)
    if style is None:
        return None
    if getattr(style, "bg_danger", None):
        return "danger"
    if getattr(style, "bg_success", None):
        return "success"
    if getattr(style, "bg_primary", None):
        return "primary"
    return "default"


_BUTTON_KINDS = {
    "InlineButtonTypeCallback": "callback",
    "InlineButtonTypeUrl": "url",
    "InlineButtonTypeUrlAuth": "url_auth",
    "InlineButtonTypeWebView": "webview",
    "InlineButtonTypeSwitchInline": "switch_inline",
    "InlineButtonTypeUserProfile": "user_profile",
    "InlineButtonTypeCopy": "copy",
    "InlineButtonTypeGame": "game",
    "InlineButtonTypeBuy": "buy",
    "InlineButtonTypeDisabled": "disabled",
}


def buttons_meta(m):
    """Кнопки сообщения (inline и reply-keyboard): текст, kind, стиль/цвет, payload.

    Для callback: data (utf-8 если читается) + data_b64 (точные байты для клика).
    """
    markup = getattr(m, "reply_markup", None)
    rows = getattr(markup, "rows", None) if markup is not None else None
    if not rows:
        return []
    inline = type(markup).__name__ == "ReplyInlineMarkup"
    out = []
    idx = 0
    for r_i, row in enumerate(rows):
        for c_i, b in enumerate(getattr(row, "buttons", []) or []):
            inner = getattr(b, "type", None) or getattr(b, "button", None)
            tname = type(inner).__name__
            entry = {
                "index": idx,
                "row": r_i,
                "col": c_i,
                "text": getattr(b, "text", "") or "",
                "kind": _BUTTON_KINDS.get(tname, tname),
                "style": _button_style(b),
                "markup": "inline" if inline else "reply_keyboard",
            }
            data = getattr(inner, "data", None)
            if isinstance(data, (bytes, bytearray)):
                entry["data_b64"] = __import__("base64").b64encode(bytes(data)).decode()
                entry["data"] = bytes(data).decode("utf-8", errors="replace")
            url = getattr(inner, "url", None)
            if url:
                entry["url"] = url
            if tname == "InlineButtonTypeSwitchInline":
                entry["query"] = getattr(inner, "query", "")
                entry["same_peer"] = getattr(inner, "same_peer", None)
            if tname == "InlineButtonTypeUserProfile":
                entry["user_id"] = getattr(inner, "user_id", None)
            if tname == "InlineButtonTypeCopy":
                entry["copy_text"] = getattr(inner, "copy_text", None)
            if not inline and tname.startswith("ButtonType"):
                if tname == "ButtonTypeDefault":
                    entry["kind"] = "reply_text"  # клик = отправить текст кнопки
                elif tname == "ButtonTypeSimpleWebView":
                    entry["kind"] = "webview"
                else:  # RequestPhone/GeoLocation/Poll/Peer — требуют действий пользователя в клиенте
                    entry["kind"] = tname.replace("ButtonType", "reply_").lower()
            out.append(entry)
            idx += 1
    return out


def find_button(buttons, *, index=None, row=None, col=None, text=None):
    """Найти кнопку по flat-index / row+col / точному тексту. None если нет."""
    if index is not None:
        for b in buttons:
            if b["index"] == int(index):
                return b
        return None
    if row is not None and col is not None:
        for b in buttons:
            if b["row"] == int(row) and b["col"] == int(col):
                return b
        return None
    if text is not None:
        for b in buttons:
            if b["text"] == text:
                return b
    return None


def event_matches(e, peer_id=None, pattern=None, from_user_id=None):
    """Совпадает ли событие демона с фильтром wait_message (чистая функция для тестов)."""
    if peer_id is not None and e.get("peer_id") != peer_id:
        return False
    if from_user_id is not None and e.get("sender_id") != from_user_id:
        return False
    if pattern:
        rx = (
            pattern
            if hasattr(pattern, "search")
            else re.compile(pattern, re.IGNORECASE | re.S)
        )
        if not rx.search(e.get("text") or ""):
            return False
    return True


def utf16_slice(text, offset, length):
    """Срез по Telegram-сущности: offset/length в UTF-16 code units, не в code points."""
    raw = (text or "").encode("utf-16-le", errors="ignore")
    chunk = raw[offset * 2 : (offset + length) * 2]
    return chunk.decode("utf-16-le", errors="ignore")


def merge_command_descriptions(scanned, info_commands):
    """Слить описания команд из bot_info в скан истории (чистая функция для тестов).

    scanned/info_commands — списки dict с ключами command/description.
    """
    by_cmd = {c.get("command"): c for c in (info_commands or []) if c.get("command")}
    out = []
    seen = set()
    for c in scanned or []:
        cmd = c.get("command")
        seen.add(cmd)
        merged = dict(c)
        info = by_cmd.get(cmd)
        if info and info.get("description"):
            if (
                not merged.get("description")
                or merged["description"].strip("/" + cmd) == ""
            ):
                merged["description"] = info["description"]
            merged["source"] = "history+bot_info"
        out.append(merged)
    for cmd, info in by_cmd.items():
        if cmd not in seen:
            out.append({**info, "seen": 0, "source": "bot_info"})
    return out


def msg_brief(m):
    sender_name = None
    try:
        sender_name = (
            tl_utils.get_display_name(m.sender) if getattr(m, "sender", None) else None
        )
    except Exception:
        pass
    reply_to = getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None)
    return {
        "id": m.id,
        "chat_id": getattr(m, "chat_id", None),
        "date": m.date.isoformat() if m.date else None,
        "out": bool(m.out),
        "sender_id": m.sender_id,
        "sender_name": sender_name,
        "reply_to": reply_to,
        "text": m.message or "",
        "media": media_kind(m),
        "media_meta": media_meta(m),
        "buttons": buttons_meta(m),
        "grouped_id": getattr(m, "grouped_id", None),
        "views": getattr(m, "views", None),
    }


def entity_brief(e):
    t = (
        "user"
        if isinstance(e, User)
        else (
            "channel"
            if isinstance(e, Channel)
            else ("chat" if isinstance(e, Chat) else type(e).__name__)
        )
    )
    return {
        "id": e.id,
        "type": t,
        "name": tl_utils.get_display_name(e),
        "username": getattr(e, "username", None),
        "bot": getattr(e, "bot", None),
    }


def make_app(daemon):
    app = web.Application(client_max_size=512 * 1024 * 1024)

    @web.middleware
    async def auth(request, handler):
        header = request.headers.get("Authorization", "")
        token = daemon.config["token"]
        if not header.startswith("Bearer ") or not hmac.compare_digest(
            header[7:], token
        ):
            return _j({"error": "unauthorized"}, 401)
        is_write = request.method == "POST" and request.path in WRITE_PATHS
        if is_write and not daemon.rate_allow():
            return _j(
                {
                    "error": "rate limit: send_rate_per_min exceeded (config), retry later"
                },
                429,
            )
        try:
            resp = await handler(request)
        except web.HTTPException:
            raise
        except Exception as e:
            log.exception("handler error on %s", request.path)
            resp = _j({"error": f"{type(e).__name__}: {e}"}, 500)
        if is_write:
            peer = request.query.get("peer")
            if peer is None and request.content_type and "json" in request.content_type:
                try:
                    body = await request.json()
                    peer = body.get("peer") or body.get("to_peer")
                except Exception:
                    peer = None
            try:
                daemon.db.audit_insert(
                    session_id=request.headers.get("X-Agent-Session") or "-",
                    tool=request.path,
                    peer=str(peer) if peer is not None else None,
                    status=resp.status,
                )
            except Exception:
                log.exception("audit_insert failed")
        return resp

    app.middlewares.append(auth)

    async def get_entity(peer):
        if isinstance(peer, str):
            p = peer.strip()
            alias = load_aliases().get(p.lower())
            if alias is not None:
                peer = alias
                p = str(alias).strip()
            if p.lstrip("-").isdigit():
                peer = int(p)
            elif p.lower() == "me":
                peer = "me"
            else:
                peer = p if p.startswith("@") or "/" in p else "@" + p
        return await daemon.client.get_entity(peer)

    def _truthy(v):
        return str(v).lower() in ("1", "true", "yes", "on")

    async def archived_block(request, entity, body=None):
        """403 если чат в архиве и пользователь не передал include_archived."""
        inc = request.query.get("include_archived")
        if body is not None:
            inc = body.get("include_archived", inc)
        if _truthy(inc):
            return None
        try:
            pid = tl_utils.get_peer_id(entity)
        except Exception:
            pid = getattr(entity, "id", None)
        if pid in await daemon.archived_peer_ids():
            try:
                label = tl_utils.get_display_name(entity)
            except Exception:
                label = None
            return _j(
                {
                    "error": "chat is archived (hidden by user request). "
                    "Pass include_archived=1 to override explicitly.",
                    "peer_id": pid,
                    "peer_name": label,
                },
                403,
            )
        return None

    async def writable_block(entity):
        """403 если config writable_peers задан и чата в нём нет."""
        if await daemon.check_writable(entity):
            return None
        return _j(
            {"error": "chat is not in config writable_peers (write guardrail)"}, 403
        )

    async def doc_meta(d, idx=None):
        attrs = {type(a).__name__: a for a in (getattr(d, "attributes", []) or [])}
        st = attrs.get("DocumentAttributeSticker")
        return {
            "index": idx,
            "id": d.id,
            "mime": getattr(d, "mime_type", None),
            "alt": getattr(st, "alt", None) if st else None,
            "size": getattr(d, "size", None),
            "name": getattr(attrs.get("DocumentAttributeFilename"), "file_name", None),
        }

    # ---------- basic ----------
    async def health(request):
        me = await daemon.get_me_cached()
        profile, source = media_adapt.resolve_profile(cfg=daemon.config)
        return _j(
            {
                "ok": True,
                "version": API_VERSION,
                "user": entity_brief(me),
                "vision": {
                    "effective": profile,
                    "source": source,
                    "profiles": list(media_adapt.PROFILES),
                    "extractors": media_adapt.available_extractors(),
                },
            }
        )

    async def capabilities(request):
        profile, source = media_adapt.resolve_profile(cfg=daemon.config)
        return _j(
            {
                "version": API_VERSION,
                "vision": {
                    "effective": profile,
                    "source": source,
                    "profiles": list(media_adapt.PROFILES),
                    "set_via": "per-call vision param > env TG_AGENT_VISION > config.json vision",
                },
                "extractors": media_adapt.available_extractors(),
                "notes": [
                    "text: агент видит только текст — фото через OCR, видео кадрами+OCR+транскрипт, голос транскриптом",
                    "image: фото картинкой, видео — кадрами-картинками + транскрипт",
                    "video: фото картинкой, видео — постер + файл по пути + транскрипт (MCP video-контента нет)",
                ],
            }
        )

    async def doctor(request):
        data = doctor_mod.collect_static(cfg=daemon.config)
        try:
            me = await daemon.get_me_cached()
            data["runtime"] = {
                "authorized": True,
                "user": entity_brief(me),
                "uptime_sec": int(time.time() - daemon._started_at),
                "event_seq": daemon._event_seq,
                "archived_cached": len(daemon._archived or set()),
                "archived_cache_age_sec": int(time.time() - daemon._archived_at)
                if daemon._archived_at
                else None,
                "triggers": daemon.triggers.list_triggers(),
            }
        except Exception as e:
            data["runtime"] = {"authorized": False, "error": f"{type(e).__name__}: {e}"}
        return _j(data)

    async def inbox(request):
        """Дайджест входящих: непрочитанные диалоги + свежие сообщения по каждому."""
        max_dialogs = int(request.query.get("limit", 20))
        per_chat = int(request.query.get("per_chat", 3))
        archived = await daemon.archived_peer_ids()
        out = []
        async for d in daemon.client.iter_dialogs(limit=200):
            if len(out) >= max_dialogs:
                break
            try:
                if tl_utils.get_peer_id(d.entity) in archived:
                    continue
            except Exception:
                pass
            if not d.unread_count:
                continue
            recent = []
            try:
                recent = [
                    msg_brief(m)
                    async for m in daemon.client.iter_messages(d.entity, limit=per_chat)
                ]
            except Exception:
                pass
            out.append(
                {
                    "id": d.id,
                    "name": d.name,
                    "username": getattr(d.entity, "username", None),
                    "unread_count": d.unread_count,
                    "recent": recent,
                }
            )
        return _j({"dialogs": out, "count": len(out)})

    async def events(request):
        """Long-poll событий демона (new/edit/delete). since — seq последнего виденного."""
        since = int(request.query.get("since", daemon._event_seq))
        wait = min(float(request.query.get("wait", 0)), 60.0)
        deadline = time.monotonic() + wait
        while True:
            evs = daemon.events_since(since)
            if evs or time.monotonic() >= deadline:
                return _j({"events": evs, "seq": daemon._event_seq})
            await asyncio.sleep(0.5)

    async def audit(request):
        limit = int(request.query.get("limit", 50))
        return _j(daemon.db.audit_recent(limit))

    async def _resolve_note_target(raw, explicit_type=None):
        """Цель заметки -> (target_type, target_key, label, peer_id|None).

        Пиры (id/@username/алиас/me) резолвятся в peer:<id>; что не резолвится —
        произвольная строка (target_type из запроса или "custom").
        """
        raw_s = str(raw).strip()
        et = (explicit_type or "").strip().lower()
        if et and et != "peer":
            return et, raw_s, raw_s, None
        try:
            ent = await get_entity(raw_s)
            pid = tl_utils.get_peer_id(ent)
            label = tl_utils.get_display_name(ent)
            uname = getattr(ent, "username", None)
            if uname:
                label = f"{label} (@{uname})" if label else f"@{uname}"
            return "peer", str(pid), label, pid
        except Exception:
            return et or "custom", raw_s, raw_s, None

    async def notes_add(request):
        body = await request.json()
        ttype, tkey, label, pid = await _resolve_note_target(
            body.get("target", ""), body.get("target_type")
        )
        if not str(body.get("text", "")).strip():
            return _j({"error": "text required"}, 400)
        nid = daemon.db.note_add(
            target_type=ttype,
            target_key=tkey,
            text=str(body["text"]),
            target_label=label,
            tags=body.get("tags"),
            session_id=request.headers.get("X-Agent-Session"),
        )
        return _j(
            {
                "id": nid,
                "target_type": ttype,
                "target_key": tkey,
                "target_label": label,
                "peer_id": pid,
            }
        )

    async def notes_get(request):
        target = request.query.get("target")
        limit = int(request.query.get("limit", 50))
        if target:
            ttype, tkey, label, pid = await _resolve_note_target(
                target, request.query.get("target_type")
            )
            rows = daemon.db.notes_for(ttype, tkey, limit)
            return _j(
                {
                    "target_type": ttype,
                    "target_key": tkey,
                    "target_label": label,
                    "peer_id": pid,
                    "notes": rows,
                }
            )
        rows = daemon.db.notes_list(request.query.get("q"), limit)
        return _j({"notes": rows, "count": len(rows)})

    async def notes_delete(request):
        body = await request.json()
        if body.get("id") is not None:
            n = daemon.db.note_delete(note_id=int(body["id"]))
            return _j({"ok": True, "deleted": n})
        if body.get("target"):
            ttype, tkey, _label, _pid = await _resolve_note_target(
                body["target"], body.get("target_type")
            )
            n = daemon.db.note_delete(target_type=ttype, target_key=tkey)
            return _j({"ok": True, "deleted": n})
        return _j({"error": "id or target required"}, 400)

    async def wait_message(request):
        """Дождаться сообщения (new/edit) по фильтрам — один вызов вместо поллинга."""
        peer = await get_entity(request.query.get("peer"))
        try:
            peer_id = tl_utils.get_peer_id(peer)
        except Exception:
            peer_id = getattr(peer, "id", None)
        from_id = None
        if request.query.get("from_user"):
            fent = await get_entity(request.query["from_user"])
            try:
                from_id = tl_utils.get_peer_id(fent)
            except Exception:
                from_id = getattr(fent, "id", None)
        pattern = request.query.get("pattern") or None
        rx = re.compile(pattern, re.IGNORECASE | re.S) if pattern else None
        timeout = min(float(request.query.get("timeout", 30)), 120.0)
        start_seq = daemon._event_seq
        deadline = time.monotonic() + timeout
        while True:
            for e in daemon.events_since(start_seq):
                if event_matches(e, peer_id=peer_id, pattern=rx, from_user_id=from_id):
                    msg = None
                    try:
                        m = await daemon.client.get_messages(peer, ids=int(e["msg_id"]))
                        msg = msg_brief(m) if m is not None else None
                    except Exception:
                        pass
                    return _j(
                        {
                            "found": True,
                            "event": e,
                            "msg": msg,
                            "seq": daemon._event_seq,
                        }
                    )
            if time.monotonic() >= deadline:
                return _j(
                    {"found": False, "seq": daemon._event_seq, "waited_sec": timeout}
                )
            await asyncio.sleep(0.4)

    async def peer_info(request):
        """Расширенная карточка: brief + full (about, счётчики, фото, бот-мета)."""
        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        try:
            pid = tl_utils.get_peer_id(peer)
        except Exception:
            pid = getattr(peer, "id", None)
        out = {**entity_brief(peer), "peer_id": pid}
        status = getattr(peer, "status", None)
        if status is not None:
            out["status"] = type(status).__name__
            was = getattr(status, "was_online", None)
            out["status_last_seen"] = was.isoformat() if was else None
        out["premium"] = getattr(peer, "premium", None)
        out["verified"] = getattr(peer, "verified", None)
        out["about"] = getattr(peer, "about", None)
        out["has_profile_photo"] = bool(getattr(peer, "photo", None))
        full = {}
        try:
            if isinstance(peer, User):
                from telethon.tl.functions.photos import GetUserPhotosRequest
                from telethon.tl.functions.users import GetFullUserRequest

                inp = tl_utils.get_input_peer(peer)
                res = await daemon.client(GetFullUserRequest(id=inp))
                fu = getattr(res, "full_user", None)
                if fu is not None:
                    full["about"] = getattr(fu, "about", None)
                    full["common_chats_count"] = getattr(fu, "common_chats_count", None)
                    full["blocked"] = getattr(fu, "blocked", None)
                    full["phone_calls_available"] = getattr(
                        fu, "phone_calls_available", None
                    )
                    full["video_calls_available"] = getattr(
                        fu, "video_calls_available", None
                    )
                    pp = getattr(fu, "profile_photo", None)
                    full["profile_photo_id"] = getattr(pp, "id", None) if pp else None
                    bi = getattr(fu, "bot_info", None)
                    if bi is not None:
                        full["bot"] = {
                            "description": getattr(bi, "description", None),
                            "commands_count": len(getattr(bi, "commands", []) or []),
                        }
                try:
                    photos = await daemon.client(
                        GetUserPhotosRequest(id=inp, offset=0, max_id=0, limit=1)
                    )
                    full["photos_count"] = getattr(photos, "count", None)
                except Exception:
                    pass
            elif isinstance(peer, (Channel, Chat)):
                from telethon.tl.functions.channels import GetFullChannelRequest

                res = await daemon.client(
                    GetFullChannelRequest(channel=tl_utils.get_input_peer(peer))
                )
                fc = getattr(res, "full_chat", None)
                if fc is not None:
                    for k in (
                        "about",
                        "participants_count",
                        "admins_count",
                        "kicked_count",
                        "banned_count",
                        "read_inbox_max_id",
                        "slowmode_seconds",
                    ):
                        if hasattr(fc, k):
                            v = getattr(fc, k)
                            full[k] = v.isoformat() if hasattr(v, "isoformat") else v
                    full["verified"] = getattr(fc, "verified", None)
        except Exception as e:
            full["error"] = f"{type(e).__name__}: {e}"
        if full:
            out["full"] = full
            if full.get("about") and not out.get("about"):
                out["about"] = full["about"]
        try:
            recent_notes = daemon.db.notes_for("peer", str(pid), limit=3)
            if recent_notes:
                out["notes"] = recent_notes
        except Exception:
            pass
        return _j(out)

    async def profile_photo(request):
        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        dest = config.MEDIA_DIR / f"profile_{getattr(peer, 'id', 'peer')}"
        path = await _retry_flood(
            lambda: daemon.client.download_profile_photo(peer, file=str(dest))
        )
        if not path:
            return _j({"error": "no profile photo"}, 404)
        return _j({"path": str(path), "peer": entity_brief(peer)})

    async def click_button(request):
        """Клик по кнопке сообщения: callback -> GetBotCallbackAnswer; url/webview -> action."""
        from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

        body, peer, blocked = await _peer_body(request, write=True)
        if blocked:
            return blocked
        msg_id = int(body["msg_id"])
        msg = await daemon.client.get_messages(peer, ids=msg_id)
        if msg is None:
            return _j({"error": "message not found"}, 404)
        buttons = buttons_meta(msg)
        target = find_button(
            buttons,
            index=body.get("index"),
            row=body.get("row"),
            col=body.get("col"),
            text=body.get("text"),
        )
        if target is None:
            return _j(
                {
                    "error": "button not found (index/row+col/text)",
                    "buttons": buttons,
                },
                400,
            )
        base = {"button": target, "peer_id": body["peer"], "msg_id": msg_id}
        kind = target["kind"]
        if target.get("markup") == "reply_keyboard" and kind == "reply_text":
            sent = await _retry_flood(
                lambda: daemon.client.send_message(peer, target["text"])
            )
            return _j({**base, "action": "sent_reply_text", "sent": msg_brief(sent)})
        if kind == "callback":
            import base64 as _b64

            data = _b64.b64decode(target.get("data_b64") or "")
            res = await _retry_flood(
                lambda: daemon.client(
                    GetBotCallbackAnswerRequest(
                        peer=tl_utils.get_input_peer(peer), msg_id=msg_id, data=data
                    )
                )
            )
            return _j(
                {
                    **base,
                    "action": "callback_answer",
                    "message": getattr(res, "message", None),
                    "alert": bool(getattr(res, "alert", False)),
                    "url": getattr(res, "url", None),
                    "cache_time": getattr(res, "cache_time", None),
                }
            )
        if kind in ("url", "url_auth", "webview"):
            extra = {}
            if kind == "webview":
                extra["hint"] = (
                    "это Mini App: открой через tg_open_webapp (аутентифицированный URL)"
                )
            return _j({**base, "action": "open_url", "url": target.get("url"), **extra})
        if kind == "switch_inline":
            return _j(
                {
                    **base,
                    "action": "switch_inline_query",
                    "query": target.get("query"),
                    "same_peer": target.get("same_peer"),
                }
            )
        if kind == "user_profile":
            return _j(
                {
                    **base,
                    "action": "open_user_profile",
                    "user_id": target.get("user_id"),
                }
            )
        if kind == "copy":
            return _j({**base, "action": "copy_text", "text": target.get("copy_text")})
        if kind == "disabled":
            return _j({**base, "error": "button is disabled"}, 400)
        return _j({**base, "action": "unsupported", "kind": kind})

    async def bot_commands(request):
        """Команды бота. TL bots.getBotCommands — bot-only, для user-аккаунта
        Telegram отвечает UserBotRequiredError, поэтому fallback: скан истории
        чата по MessageEntityBotCommand (и свои /команды, и бота)."""
        from telethon.tl.functions.bots import GetBotCommandsRequest
        from telethon.tl.types import BotCommandScopeDefault, BotCommandScopePeer

        peer = await get_entity(request.query.get("peer"))
        lang = request.query.get("lang") or "en"
        scopes = [
            BotCommandScopePeer(peer=tl_utils.get_input_peer(peer)),
            BotCommandScopeDefault(),
        ]
        for scope in scopes:
            try:
                res = await daemon.client(
                    GetBotCommandsRequest(scope=scope, lang_code=lang)
                )
                cmds = getattr(res, "commands", []) or []
                return _j(
                    {
                        "commands": [
                            {
                                "command": getattr(c, "command", ""),
                                "description": getattr(c, "description", ""),
                                "params": getattr(c, "params", None),
                            }
                            for c in cmds
                        ],
                        "count": len(cmds),
                        "source": "telegram_api",
                    }
                )
            except Exception:
                continue
        # Fallback-скан истории
        scan_limit = min(int(request.query.get("scan_limit", 300)), 1000)
        seen: dict[str, dict] = {}
        async for msg in daemon.client.iter_messages(peer, limit=scan_limit):
            text = msg.message or ""
            for ent in getattr(msg, "entities", []) or []:
                if type(ent).__name__ != "MessageEntityBotCommand":
                    continue
                off = getattr(ent, "offset", 0) or 0
                ln = getattr(ent, "length", 0) or 0
                cmd = utf16_slice(text, off, ln).lstrip("/")
                cmd_main = cmd.split("@")[0].split()[0] if cmd else ""
                if not re.fullmatch(r"[a-z0-9_]{1,32}", cmd_main):
                    continue  # мусорные обрезки (эмодзи сдвигают офсеты)
                if not cmd_main or cmd_main in seen:
                    if cmd_main in seen:
                        seen[cmd_main]["seen"] += 1
                    continue
                line = ""
                for ln_text in text.splitlines():
                    if "/" + cmd_main in ln_text:
                        line = ln_text.strip()[:160]
                        break
                seen[cmd_main] = {
                    "command": cmd_main,
                    "description": line,
                    "params": None,
                    "seen": 1,
                    "example_msg_id": msg.id,
                }
        cmds = list(seen.values())
        source = "history_scan"
        # Настоящие описания лежат в BotInfo из GetFullUser — подмешиваем их в скан.
        try:
            from telethon.tl.functions.users import GetFullUserRequest

            res = await daemon.client(
                GetFullUserRequest(id=tl_utils.get_input_peer(peer))
            )
            bi = getattr(getattr(res, "full_user", None), "bot_info", None)
            if bi is not None:
                info_cmds = [
                    {
                        "command": getattr(c, "command", ""),
                        "description": getattr(c, "description", ""),
                    }
                    for c in (getattr(bi, "commands", []) or [])
                ]
                cmds = merge_command_descriptions(cmds, info_cmds)
                source = "history_scan+bot_info"
        except Exception:
            pass
        return _j(
            {
                "commands": cmds,
                "count": len(cmds),
                "source": source,
                "note": "bots.getBotCommands доступен только бот-токену; "
                "команды собраны из сущностей истории чата, описания — из tg_bot_info, если доступны",
            }
        )

    async def bot_info(request):
        """Инфо о боте. bots.getBotInfo — bot-only; fallback GetFullUser.bot_info (user-callable)."""
        from telethon.tl.functions.bots import GetBotInfoRequest

        peer = await get_entity(request.query.get("peer"))
        lang = request.query.get("lang") or "en"

        def _menu_out(menu):
            if menu is None:
                return None
            return {
                "type": type(menu).__name__,
                "text": getattr(menu, "text", None),
                "url": getattr(menu, "url", None),
            }

        def _cmds(bi):
            return [
                {
                    "command": getattr(c, "command", ""),
                    "description": getattr(c, "description", ""),
                }
                for c in (getattr(bi, "commands", []) or [])
            ]

        try:
            res = await daemon.client(
                GetBotInfoRequest(lang_code=lang, bot=tl_utils.get_input_peer(peer))
            )
            return _j(
                {
                    "name": getattr(res, "name", None),
                    "description": getattr(res, "description", None),
                    "commands": _cmds(res),
                    "menu_button": _menu_out(getattr(res, "menu_button", None)),
                    "source": "telegram_api",
                }
            )
        except Exception:
            pass
        from telethon.tl.functions.users import GetFullUserRequest

        res = await daemon.client(GetFullUserRequest(id=tl_utils.get_input_peer(peer)))
        bi = getattr(getattr(res, "full_user", None), "bot_info", None)
        if bi is None:
            return _j({"error": "bot_info not available for this peer"}, 404)
        return _j(
            {
                "name": getattr(bi, "name", None),
                "description": getattr(bi, "description", None),
                "commands": _cmds(bi),
                "menu_button": _menu_out(getattr(bi, "menu_button", None)),
                "source": "full_user",
            }
        )

    async def webapp_open(request):
        """Открыть Mini App: получить аутентифицированный WebView URL + распарсенный initData.

        Режимы: {bot, short_name, peer?} | {bot, url, peer?} |
        {msg_id, button_index, peer} (кнопка-webview в сообщении).
        UI мини-приложения не рендерится — агент получает URL и initData-поля
        (user/hash/auth_date/query_id/start_param) для вызовов API приложения.
        """
        from telethon.tl.functions.messages import (
            RequestAppWebViewRequest,
            RequestWebViewRequest,
        )
        from telethon.tl.types import InputBotAppShortName

        body = await request.json()
        peer_raw = body.get("peer") or body.get("bot")
        chat = await get_entity(peer_raw) if peer_raw else None
        blocked = await archived_block(request, chat, body) if chat else None
        if blocked:
            return blocked
        bot = await get_entity(body["bot"]) if body.get("bot") else chat
        url = body.get("url")
        short_name = body.get("short_name")
        if body.get("msg_id") is not None:
            msg = await daemon.client.get_messages(chat, ids=int(body["msg_id"]))
            if msg is None:
                return _j({"error": "message not found"}, 404)
            target = find_button(buttons_meta(msg), index=body.get("button_index"))
            if target is None or not target.get("url"):
                return _j(
                    {
                        "error": "button has no url (нужна webview/url кнопка)",
                        "buttons": buttons_meta(msg),
                    },
                    400,
                )
            url = target["url"]
            if not body.get("bot") and getattr(msg, "sender_id", None):
                try:
                    bot = await daemon.client.get_entity(msg.sender_id)
                except Exception:
                    pass
        if bot is None:
            return _j({"error": "bot required (или peer/msg_id с кнопкой)"}, 400)
        inp_chat = tl_utils.get_input_peer(chat or bot)
        inp_bot = tl_utils.get_input_peer(bot)
        if short_name:
            res = await _retry_flood(
                lambda: daemon.client(
                    RequestAppWebViewRequest(
                        peer=inp_chat,
                        app=InputBotAppShortName(bot_id=inp_bot, short_name=short_name),
                        platform=body.get("platform") or "android",
                        write_allowed=True,
                    )
                )
            )
        elif url:
            res = await _retry_flood(
                lambda: daemon.client(
                    RequestWebViewRequest(
                        peer=inp_chat,
                        bot=inp_bot,
                        platform=body.get("platform") or "android",
                        from_bot_menu=bool(body.get("from_bot_menu")),
                        url=url,
                        start_param=body.get("start_param"),
                    )
                )
            )
        else:
            return _j(
                {"error": "нужен short_name или url (или msg_id+button_index)"}, 400
            )
        full_url = getattr(res, "url", None)
        init_data = {}
        if full_url:
            import urllib.parse as _up

            frag = _up.urlparse(full_url).fragment
            qs = _up.parse_qs(frag if "=" in frag else _up.urlparse(full_url).query)
            flat = {k: v[0] for k, v in qs.items()}
            raw = flat.get("tgWebAppData") or ""
            parsed = _up.parse_qs(raw)
            init_data = {k: v[0] for k, v in parsed.items()}
            if init_data.get("user"):
                try:
                    init_data["user"] = json.loads(init_data["user"])
                except Exception:
                    pass
        return _j(
            {
                "url": full_url,
                "bot_id": getattr(bot, "id", None),
                "short_name": short_name,
                "init_data": init_data,
                "note": "UI мини-приложения сервером не рендерится: используй URL в браузере "
                "или вызывай API приложения с initData (query_id/hash).",
            }
        )

    async def reactions(request):
        from telethon.tl.functions.messages import GetMessageReactionsListRequest

        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        msg_id = int(request.query.get("id"))
        limit = int(request.query.get("limit", 100))
        msg = await daemon.client.get_messages(peer, ids=msg_id)
        counts = []
        mr = getattr(msg, "reactions", None) if msg else None
        for r in (getattr(mr, "results", []) or []) if mr else []:
            reaction = getattr(r, "reaction", None)
            counts.append(
                {
                    "emoji": getattr(reaction, "emoticon", None),
                    "document_id": getattr(reaction, "document_id", None),
                    "count": getattr(r, "count", None),
                    "chosen": getattr(r, "chosen_order", None) is not None,
                }
            )
        who = []
        try:
            res = await daemon.client(
                GetMessageReactionsListRequest(
                    peer=tl_utils.get_input_peer(peer), id=msg_id, limit=limit
                )
            )
            for pr in getattr(res, "results", []) or []:
                reaction = getattr(pr, "reaction", None)
                who.append(
                    {
                        "user_id": getattr(pr, "peer_id", None)
                        and getattr(pr.peer_id, "user_id", None),
                        "emoji": getattr(reaction, "emoticon", None),
                        "document_id": getattr(reaction, "document_id", None),
                        "date": getattr(pr, "date", None) and pr.date.isoformat(),
                    }
                )
        except Exception as e:
            who = []
            # Telegram на сообщениях без реакций отвечает MsgIdInvalidError — не ошибка для агента
            if type(e).__name__ == "MsgIdInvalidError" and not counts:
                return _j({"counts": counts, "who": who})
            return _j(
                {"counts": counts, "who": who, "who_error": f"{type(e).__name__}: {e}"}
            )
        return _j({"counts": counts, "who": who})

    async def poll_vote(request):
        from telethon.tl.functions.messages import SendVoteRequest

        body, peer, blocked = await _peer_body(request, write=True)
        if blocked:
            return blocked
        msg = await daemon.client.get_messages(peer, ids=int(body["msg_id"]))
        if msg is None:
            return _j({"error": "message not found"}, 404)
        poll = getattr(getattr(msg, "media", None), "poll", None)
        answers = getattr(poll, "answers", []) if poll else []
        opt_idx = int(body["option"])
        if opt_idx < 0 or opt_idx >= len(answers):
            return _j(
                {"error": f"option index out of range (0..{len(answers) - 1})"}, 400
            )
        await _retry_flood(
            lambda: daemon.client(
                SendVoteRequest(
                    peer=tl_utils.get_input_peer(peer),
                    msg_id=int(body["msg_id"]),
                    options=[answers[opt_idx].option],
                )
            )
        )
        updated = await daemon.client.get_messages(peer, ids=int(body["msg_id"]))
        return _j(msg_brief(updated) if updated else {"ok": True})

    async def pinned(request):
        from telethon.tl.types import InputMessagesFilterPinned

        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        limit = int(request.query.get("limit", 50))
        msgs = [
            msg_brief(m)
            async for m in daemon.client.iter_messages(
                peer, limit=limit, filter=InputMessagesFilterPinned
            )
        ]
        return _j(msgs)

    async def topics(request):
        from telethon.tl.functions.messages import GetForumTopicsRequest

        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        res = await daemon.client(
            GetForumTopicsRequest(
                peer=tl_utils.get_input_peer(peer),
                offset_date=datetime(1970, 1, 1, tzinfo=timezone.utc),
                offset_id=0,
                offset_topic=0,
                limit=100,
            )
        )
        out = []
        for t in getattr(res, "topics", []) or []:
            out.append(
                {
                    "id": getattr(t, "id", None),
                    "title": getattr(t, "title", None),
                    "closed": getattr(t, "closed", None),
                    "pinned": getattr(t, "pinned", None),
                }
            )
        return _j(out)

    async def draft_get(request):
        peer = await get_entity(request.query.get("peer"))
        drafts = await daemon.client.get_drafts(peer)
        if drafts is None:
            items = []
        elif isinstance(drafts, (list, tuple)):
            items = list(drafts)
        else:
            items = [drafts]  # get_drafts(entity) возвращает один Draft, не список
        for d in items:
            # telethon custom Draft: поле .text (у сырого TL Draft — .message)
            text = (
                getattr(d, "text", None)
                or getattr(d, "message", "")
                or getattr(d, "raw_text", "")
            )
            return _j(
                {
                    "text": text or "",
                    "reply_to": getattr(d, "reply_to_msg_id", None),
                }
            )
        return _j({"text": "", "reply_to": None})

    async def draft_save(request):
        from telethon.tl.functions.messages import SaveDraftRequest
        from telethon.tl.types import InputReplyToMessage

        body, peer, blocked = await _peer_body(request, write=True)
        if blocked:
            return blocked
        kw = {}
        if body.get("reply_to"):
            kw["reply_to"] = InputReplyToMessage(reply_to_msg_id=int(body["reply_to"]))
        await _retry_flood(
            lambda: daemon.client(
                SaveDraftRequest(
                    peer=tl_utils.get_input_peer(peer),
                    message=str(body.get("text", "")),
                    **kw,
                )
            )
        )
        return _j({"ok": True})

    async def export_chat(request):
        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        fmt = (request.query.get("format") or "md").lower()
        limit = min(int(request.query.get("limit", 1000)), 10000)
        want_media = _truthy(request.query.get("media"))
        max_media = int(request.query.get("max_media", 50))
        msgs = [
            msg_brief(m)
            async for m in daemon.client.iter_messages(peer, limit=limit, reverse=True)
        ]
        raw_msgs = msgs
        peer_id = getattr(peer, "id", "peer")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        export_dir = config.DATA_DIR / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        path = export_dir / f"{peer_id}_{stamp}.{fmt}"
        downloaded = 0
        media_paths = {}
        if want_media:
            for brief in raw_msgs:
                if downloaded >= max_media:
                    break
                if not brief.get("media"):
                    continue
                try:
                    m = await daemon.client.get_messages(peer, ids=brief["id"])
                    dest = export_dir / "media" / f"{peer_id}_{brief['id']}"
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    p = await daemon.client.download_media(m, file=str(dest))
                    if p:
                        media_paths[brief["id"]] = str(p)
                        downloaded += 1
                except Exception:
                    pass
        if fmt == "json":
            payload = {
                "peer_id": peer_id,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "count": len(raw_msgs),
                "messages": [
                    {**b, "media_path": media_paths.get(b["id"])} for b in raw_msgs
                ],
            }
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            lines = [
                f"# Экспорт чата {peer_id} ({len(raw_msgs)} сообщений)",
                f"Дата экспорта: {datetime.now(timezone.utc).isoformat()}",
                "",
            ]
            for b in raw_msgs:
                who = b.get("sender_name") or b.get("sender_id")
                media = f" [media: {b['media']}]" if b.get("media") else ""
                lines.append(f"## [{b['id']}] {b.get('date')} {who}{media}")
                if b.get("text"):
                    lines.append(b["text"])
                if b["id"] in media_paths:
                    lines.append(f"media file: {media_paths[b['id']]}")
                lines.append("")
            path.write_text("\n".join(lines))
        return _j(
            {
                "path": str(path),
                "count": len(raw_msgs),
                "media_downloaded": downloaded,
                "size": path.stat().st_size,
            }
        )

    async def me(request):
        return _j(entity_brief(await daemon.client.get_me()))

    async def resolve(request):
        peer = await get_entity(request.query.get("peer"))
        try:
            pid = tl_utils.get_peer_id(peer)
        except Exception:
            pid = getattr(peer, "id", None)
        return _j({**entity_brief(peer), "peer_id": pid})

    async def message_info(request):
        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        msg = await daemon.client.get_messages(peer, ids=int(request.query.get("id")))
        if msg is None:
            return _j({"error": "message not found"}, 404)
        return _j(msg_brief(msg))

    async def dialogs(request):
        limit = int(request.query.get("limit", 100))
        q = (request.query.get("q") or "").strip().lower()
        include_archived = _truthy(request.query.get("include_archived"))
        archived = set() if include_archived else await daemon.archived_peer_ids()
        out = []
        async for d in daemon.client.iter_dialogs(limit=limit if not q else None):
            try:
                if tl_utils.get_peer_id(d.entity) in archived:
                    continue
            except Exception:
                pass
            if (
                q
                and q not in (d.name or "").lower()
                and q not in (getattr(d.entity, "username", None) or "").lower()
            ):
                continue
            out.append(
                {
                    "id": d.id,
                    "name": d.name,
                    "username": getattr(d.entity, "username", None),
                    "is_user": d.is_user,
                    "is_group": d.is_group,
                    "is_channel": d.is_channel,
                    "unread_count": d.unread_count,
                    "last_message_id": d.message.id if d.message else None,
                    "last_message": (
                        d.message.message[:200]
                        if d.message and d.message.message
                        else None
                    ),
                }
            )
            if q and len(out) >= limit:
                break
        return _j(out)

    async def history(request):
        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        limit = int(request.query.get("limit", 50))
        before = request.query.get("before_id")
        kw = {}
        if before:
            kw["offset_id"] = int(before)
        if request.query.get("thread_id"):
            kw["reply_to"] = int(request.query["thread_id"])
        msgs = [
            msg_brief(m)
            async for m in daemon.client.iter_messages(peer, limit=limit, **kw)
        ]
        return _j(msgs)

    async def search(request):
        q = request.query.get("q", "")
        peer = request.query.get("peer")
        limit = int(request.query.get("limit", 50))
        entity = await get_entity(peer) if peer else None
        if entity is not None:
            blocked = await archived_block(request, entity)
            if blocked:
                return blocked
        archived = (
            set()
            if _truthy(request.query.get("include_archived"))
            else await daemon.archived_peer_ids()
        )
        kw = {}
        media_q = (request.query.get("media") or "").lower()
        if media_q:
            from telethon.tl import types as _t

            fmap = {
                "photos": "InputMessagesFilterPhotos",
                "videos": "InputMessagesFilterVideo",
                "voice": "InputMessagesFilterVoice",
                "documents": "InputMessagesFilterDocument",
                "audio": "InputMessagesFilterAudio",
                "links": "InputMessagesFilterUrl",
                "gifs": "InputMessagesFilterGif",
                "pinned": "InputMessagesFilterPinned",
            }
            cls_name = fmap.get(media_q)
            if not cls_name or not hasattr(_t, cls_name):
                return _j({"error": f"unknown media filter {media_q!r}"}, 400)
            kw["filter"] = getattr(_t, cls_name)
        if request.query.get("from_user"):
            kw["from_user"] = await get_entity(request.query["from_user"])
        max_date = request.query.get("max_date")
        if max_date:
            kw["offset_date"] = datetime.fromisoformat(max_date.replace("Z", "+00:00"))
        min_date = None
        if request.query.get("min_date"):
            min_date = datetime.fromisoformat(
                request.query["min_date"].replace("Z", "+00:00")
            )
            if min_date.tzinfo is None:
                min_date = min_date.replace(tzinfo=timezone.utc)
        msgs = []
        async for m in daemon.client.iter_messages(entity, search=q, limit=limit, **kw):
            if getattr(m, "chat_id", None) in archived:
                continue
            if min_date is not None and m.date is not None and m.date < min_date:
                continue
            msgs.append(msg_brief(m))
        return _j(msgs)

    async def send(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body) or await writable_block(
            peer
        )
        if blocked:
            return blocked
        parse_mode = {"md": "md", "markdown": "md", "html": "html"}.get(
            str(body.get("parse_mode", "")).lower()
        )
        kw = {}
        if body.get("thread_id") and not body.get("reply_to"):
            kw["reply_to"] = int(body["thread_id"])
        sched = _schedule_dt(body)
        if sched:
            kw["schedule"] = sched
        msg = await _retry_flood(
            lambda: daemon.client.send_message(
                peer,
                body["text"],
                reply_to=body.get("reply_to"),
                silent=bool(body.get("silent")),
                parse_mode=parse_mode,
                link_preview=body.get("link_preview", True),
                **kw,
            )
        )
        return _j(msg_brief(msg))

    async def send_file(request):
        ctype = request.content_type or ""
        peer_raw = None
        path = None
        caption = None
        include_archived = None
        reply_to = silent = None
        streaming = None
        thread_id = None
        sched_body = {}
        voice = video_note = force_document = False
        if ctype.startswith("multipart/form-data"):
            reader = await request.multipart()
            fields = {}
            upload = {}
            async for part in reader:
                if part.name == "file":
                    dest = config.MEDIA_DIR / (part.filename or "upload.bin")
                    with open(dest, "wb") as f:
                        while True:
                            chunk = await part.read_chunk(1 << 16)
                            if not chunk:
                                break
                            f.write(chunk)
                    upload = {"path": str(dest)}
                else:
                    fields[part.name] = (await part.text()).strip()
            peer_raw = fields.get("peer")
            path = upload.get("path")
            caption = fields.get("caption")
            include_archived = fields.get("include_archived")
            voice = fields.get("voice") == "1"
            video_note = fields.get("video_note") == "1"
            force_document = fields.get("force_document") == "1"
            streaming = fields.get("supports_streaming") == "1"
            silent = fields.get("silent") == "1"
            reply_to = int(fields["reply_to"]) if fields.get("reply_to") else None
            thread_id = int(fields["thread_id"]) if fields.get("thread_id") else None
            sched_body = {
                "schedule_in_seconds": fields.get("schedule_in_seconds"),
                "schedule_at": fields.get("schedule_at"),
            }
        else:
            body = await request.json()
            sched_body = body
            peer_raw = body.get("peer")
            path = body.get("path")
            caption = body.get("caption")
            include_archived = body.get("include_archived")
            voice = bool(body.get("voice"))
            video_note = bool(body.get("video_note"))
            force_document = bool(body.get("force_document"))
            streaming = body.get("supports_streaming")
            silent = body.get("silent")
            reply_to = body.get("reply_to")
            thread_id = body.get("thread_id")
        if not peer_raw or not path:
            return _j({"error": "peer and path/file required"}, 400)
        if not Path(path).exists():
            return _j({"error": f"file not found: {path}"}, 404)
        peer = await get_entity(peer_raw)
        blocked = await archived_block(
            request, peer, {"include_archived": include_archived}
        ) or await writable_block(peer)
        if blocked:
            return blocked
        kw = {}
        if reply_to:
            kw["reply_to"] = int(reply_to)
        elif thread_id:
            kw["reply_to"] = int(thread_id)
        if silent is not None:
            kw["silent"] = bool(silent)
        if streaming is not None:
            kw["supports_streaming"] = bool(streaming)
        sched = _schedule_dt(
            {k: v for k, v in sched_body.items() if v not in (None, "")}
        )
        if sched:
            kw["schedule"] = sched
        msg = await _retry_flood(
            lambda: daemon.client.send_file(
                peer,
                path,
                caption=caption,
                voice_note=voice,
                video_note=video_note,
                force_document=force_document,
                **kw,
            )
        )
        return _j(msg_brief(msg))

    async def recent_stickers(request):
        res = await daemon.client(GetRecentStickersRequest(attached=False, hash=0))
        stickers = getattr(res, "stickers", []) or []
        return _j([await doc_meta(d, i) for i, d in enumerate(stickers)])

    async def recent_gifs(request):
        res = await daemon.client(GetSavedGifsRequest(hash=0))
        gifs = getattr(res, "gifs", []) or []
        return _j([await doc_meta(d, i) for i, d in enumerate(gifs)])

    async def recent_emoji(request):
        try:
            from telethon.tl.functions.messages import GetRecentEmojiStatusesRequest

            res = await daemon.client(GetRecentEmojiStatusesRequest(hash=0))
            statuses = getattr(res, "recent_statuses", []) or []
            return _j(
                {"emoji_statuses": [getattr(s, "document_id", None) for s in statuses]}
            )
        except Exception as e:
            return _j(
                {
                    "error": f"recent emoji not available: {e}",
                    "note": "Telegram exposes recent-emoji only as premium statuses; plain emoji are just unicode — send them inline in text.",
                },
                200,
            )

    async def send_sticker(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body) or await writable_block(
            peer
        )
        if blocked:
            return blocked
        sticker = body.get("sticker")
        if not sticker:
            return _j({"error": "sticker required: path | recent:N | document id"}, 400)
        if isinstance(sticker, str) and sticker.startswith("recent:"):
            idx = int(sticker.split(":", 1)[1])
            res = await daemon.client(GetRecentStickersRequest(attached=False, hash=0))
            stickers = getattr(res, "stickers", []) or []
            if idx >= len(stickers):
                return _j(
                    {"error": f"recent:{idx} out of range ({len(stickers)} available)"},
                    400,
                )
            sticker = stickers[idx]
        msg = await _retry_flood(lambda: daemon.client.send_file(peer, sticker))
        return _j(msg_brief(msg))

    async def send_gif(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body) or await writable_block(
            peer
        )
        if blocked:
            return blocked
        gif = body.get("gif")
        if gif and str(gif).startswith("recent:"):
            idx = int(str(gif).split(":", 1)[1])
            res = await daemon.client(GetSavedGifsRequest(hash=0))
            gifs = getattr(res, "gifs", []) or []
            if idx >= len(gifs):
                return _j(
                    {"error": f"recent:{idx} out of range ({len(gifs)} available)"}, 400
                )
            gif = gifs[idx]
        elif not gif:
            return _j({"error": "gif required: path | recent:N | document id"}, 400)
        msg = await _retry_flood(
            lambda: daemon.client.send_file(peer, gif, supports_streaming=True)
        )
        return _j(msg_brief(msg))

    async def react(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body) or await writable_block(
            peer
        )
        if blocked:
            return blocked
        emojis = body.get("emojis") or body.get("emoji") or "👍"
        if isinstance(emojis, str):
            emojis = [emojis]
        reactions = (
            [] if body.get("remove") else [ReactionEmoji(emoticon=e) for e in emojis]
        )
        await _retry_flood(
            lambda: daemon.client(
                SendReactionRequest(
                    peer=peer,
                    msg_id=int(body["msg_id"]),
                    reaction=reactions,
                )
            )
        )
        return _j({"ok": True, "emojis": emojis, "remove": bool(body.get("remove"))})

    async def forward(request):
        body = await request.json()
        from_peer = await get_entity(body["from_peer"])
        to_peer = await get_entity(body["to_peer"])
        blocked = (
            await archived_block(request, from_peer, body)
            or await archived_block(request, to_peer, body)
            or await writable_block(to_peer)
        )
        if blocked:
            return blocked
        ids = body.get("ids") or [body.get("id")]
        msgs = await _retry_flood(
            lambda: daemon.client.forward_messages(
                to_peer, [int(i) for i in ids], from_peer
            )
        )
        return _j([msg_brief(m) for m in (msgs if isinstance(msgs, list) else [msgs])])

    async def download(request):
        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        msg_id = int(request.query.get("id"))
        msg = await daemon.client.get_messages(peer, ids=msg_id)
        if msg is None or not getattr(msg, "media", None):
            return _j({"error": "message has no media"}, 404)
        meta = media_meta(msg) or {}
        dest = config.MEDIA_DIR / f"{getattr(peer, 'id', 'peer')}_{msg_id}"
        path = await daemon.client.download_media(msg, file=str(dest))
        p = Path(path) if path else None
        return _j(
            {
                "path": str(p) if p else None,
                "name": meta.get("name") or (p.name if p else None),
                "size": p.stat().st_size if p and p.exists() else meta.get("size"),
                "kind": meta.get("kind"),
                "media": meta,
                "msg": msg_brief(msg),
            }
        )

    async def _peer_body(request, write=False):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body)
        if not blocked and write:
            blocked = await writable_block(peer)
        return body, peer, blocked

    async def edit_message(request):
        body, peer, blocked = await _peer_body(request, write=True)
        if blocked:
            return blocked
        parse_mode = {"md": "md", "markdown": "md", "html": "html"}.get(
            str(body.get("parse_mode", "")).lower()
        )
        msg = await _retry_flood(
            lambda: daemon.client.edit_message(
                peer,
                int(body["msg_id"]),
                body["text"],
                parse_mode=parse_mode,
                link_preview=body.get("link_preview", True),
            )
        )
        return _j(msg_brief(msg))

    async def delete_messages(request):
        body, peer, blocked = await _peer_body(request, write=True)
        if blocked:
            return blocked
        ids = body.get("ids") or [body.get("id") or body.get("msg_id")]
        await _retry_flood(
            lambda: daemon.client.delete_messages(
                peer, [int(i) for i in ids], revoke=body.get("revoke", True)
            )
        )
        return _j({"ok": True, "deleted": [int(i) for i in ids]})

    async def pin_message(request):
        body, peer, blocked = await _peer_body(request, write=True)
        if blocked:
            return blocked
        if body.get("pin", True):
            await _retry_flood(
                lambda: daemon.client.pin_message(
                    peer, int(body["msg_id"]), notify=bool(body.get("notify"))
                )
            )
        else:
            await daemon.client.unpin_message(peer, int(body["msg_id"]))
        return _j({"ok": True, "pin": bool(body.get("pin", True))})

    async def mark_read(request):
        body, peer, blocked = await _peer_body(request)
        if blocked:
            return blocked
        msg = body.get("max_id") or body.get("msg_id")
        ok = await daemon.client.send_read_acknowledge(
            peer, max_id=int(msg) if msg else None
        )
        return _j({"ok": bool(ok)})

    async def typing(request):
        body, peer, blocked = await _peer_body(request)
        if blocked:
            return blocked
        seconds = min(float(body.get("seconds", 0)), 30.0)
        action = body.get("action", "typing")
        async with daemon.client.action(peer, action):
            await asyncio.sleep(seconds)
        return _j({"ok": True, "action": action, "seconds": seconds})

    async def send_poll(request):
        from telethon.tl.functions.messages import SendMediaRequest
        from telethon.tl.types import (
            InputMediaPoll,
            Poll,
            PollAnswer,
            TextWithEntities,
        )

        body, peer, blocked = await _peer_body(request, write=True)
        if blocked:
            return blocked
        options = [str(o) for o in body["options"]]
        if not (2 <= len(options) <= 10):
            return _j({"error": "poll needs 2..10 options"}, 400)
        answers = [
            PollAnswer(TextWithEntities(o, []), option=bytes([i + 1]))
            for i, o in enumerate(options)
        ]
        poll = Poll(
            id=0,
            question=TextWithEntities(str(body["question"]), []),
            answers=answers,
            hash=0,
            multiple_choice=bool(body.get("multiple")),
            quiz=bool(body.get("quiz")),
        )
        correct = body.get("correct_option")
        media = InputMediaPoll(
            poll, correct_answers=[int(correct) + 1] if correct is not None else None
        )
        res = await _retry_flood(
            lambda: daemon.client(
                SendMediaRequest(
                    peer=peer, media=media, message="", silent=bool(body.get("silent"))
                )
            )
        )
        updates = getattr(res, "updates", None)
        msgs = getattr(updates, "messages", []) if updates else []
        return _j(msg_brief(msgs[0]) if msgs else {"ok": True})

    async def contacts(request):
        res = await daemon.client(GetContactsRequest(hash=0))
        return _j([entity_brief(u) for u in res.users])

    async def participants(request):
        peer = await get_entity(request.query.get("peer"))
        blocked = await archived_block(request, peer)
        if blocked:
            return blocked
        limit = int(request.query.get("limit", 200))
        try:
            users = await daemon.client.get_participants(peer, limit=limit)
        except Exception as e:
            return _j({"error": str(e)}, 403)
        return _j([entity_brief(u) for u in users])

    async def db_recent(request):
        peer = request.query.get("peer_id")
        limit = int(request.query.get("limit", 50))
        archived = await daemon.archived_peer_ids()
        rows = [
            r
            for r in daemon.db.recent(int(peer) if peer else None, limit * 4)
            if r.get("peer_id") not in archived
        ][:limit]
        return _j(rows)

    async def db_search(request):
        q = request.query.get("q", "")
        peer = request.query.get("peer_id")
        limit = int(request.query.get("limit", 50))
        archived = await daemon.archived_peer_ids()
        rows = [
            r
            for r in daemon.db.search(q, int(peer) if peer else None, limit * 4)
            if r.get("peer_id") not in archived
        ][:limit]
        return _j(rows)

    # ---------- triggers & scripting ----------
    async def triggers_list(request):
        return _j(daemon.triggers.list_triggers())

    async def triggers_reload(request):
        daemon.triggers.load_all()
        return _j({"ok": True, "triggers": daemon.triggers.list_triggers()})

    async def script(request):
        body = await request.json()
        code = body.get("code")
        if not code and body.get("path"):
            code = Path(body["path"]).read_text()
        if not code:
            return _j({"error": "code or path required"}, 400)
        timeout = float(body.get("timeout", 120))

        ns = daemon.script_namespace()

        async def runner():
            try:
                compiled = compile(code, "<tg-script>", "exec")
            except SyntaxError as e:
                # Поддержка top-level await: оборачиваем код в async main.
                # Агент пишет просто `await client.send_message(...)` без asyncio-обёрток.
                if "await" not in str(e) and "outside function" not in str(e):
                    raise
                import textwrap

                wrapped = "async def __tg_script_main__():\n" + textwrap.indent(
                    code.rstrip("\n") + "\n", "    "
                )
                exec(compile(wrapped, "<tg-script>", "exec"), ns)
                return await ns["__tg_script_main__"]()
            exec(compiled, ns)
            fn = ns.get("main")
            if callable(fn):
                res = fn()
                if asyncio.iscoroutine(res):
                    res = await res
                return res
            return ns.get("result")

        import contextlib

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                result = await asyncio.wait_for(runner(), timeout)
            except asyncio.TimeoutError:
                return _j(
                    {"error": f"timeout after {timeout}s", "output": buf.getvalue()},
                    408,
                )
            except Exception as e:
                return _j(
                    {"error": f"{type(e).__name__}: {e}", "output": buf.getvalue()}, 500
                )
        return _j({"ok": True, "result": _safe(result), "output": buf.getvalue()})

    def add(method, path, handler):
        app.router.add_route(method, path, handler)

    add("GET", "/health", health)
    add("GET", "/capabilities", capabilities)
    add("GET", "/doctor", doctor)
    add("GET", "/inbox", inbox)
    add("GET", "/events", events)
    add("GET", "/audit", audit)
    add("POST", "/notes", notes_add)
    add("GET", "/notes", notes_get)
    add("POST", "/notes/delete", notes_delete)
    add("GET", "/wait_message", wait_message)
    add("GET", "/peer_info", peer_info)
    add("GET", "/profile_photo", profile_photo)
    add("POST", "/click_button", click_button)
    add("GET", "/bot_commands", bot_commands)
    add("GET", "/bot_info", bot_info)
    add("POST", "/webapp_open", webapp_open)
    add("GET", "/reactions", reactions)
    add("POST", "/poll_vote", poll_vote)
    add("GET", "/pinned", pinned)
    add("GET", "/topics", topics)
    add("GET", "/draft", draft_get)
    add("POST", "/draft", draft_save)
    add("GET", "/export", export_chat)
    add("GET", "/me", me)
    add("GET", "/resolve", resolve)
    add("GET", "/message", message_info)
    add("GET", "/dialogs", dialogs)
    add("GET", "/history", history)
    add("GET", "/search", search)
    add("POST", "/send", send)
    add("POST", "/send_file", send_file)
    add("GET", "/recent_stickers", recent_stickers)
    add("GET", "/recent_gifs", recent_gifs)
    add("GET", "/recent_emoji", recent_emoji)
    add("POST", "/send_sticker", send_sticker)
    add("POST", "/send_gif", send_gif)
    add("POST", "/react", react)
    add("POST", "/forward", forward)
    add("POST", "/edit", edit_message)
    add("POST", "/delete", delete_messages)
    add("POST", "/pin", pin_message)
    add("POST", "/read", mark_read)
    add("POST", "/typing", typing)
    add("POST", "/send_poll", send_poll)
    add("GET", "/download", download)
    add("GET", "/contacts", contacts)
    add("GET", "/participants", participants)
    add("GET", "/log/recent", db_recent)
    add("GET", "/log/search", db_search)
    add("GET", "/triggers", triggers_list)
    add("POST", "/triggers/reload", triggers_reload)
    add("POST", "/script", script)
    return app


def _safe(obj):
    try:
        json.dumps(obj)
        return obj
    except TypeError:
        return str(obj)
