"""HTTP API (только 127.0.0.1, Bearer-токен)."""

import asyncio
import hmac
import io
import json
import logging
import re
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

log = logging.getLogger("tg-agent.api")

API_VERSION = "0.2.0"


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
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Exception as e:
            log.exception("handler error on %s", request.path)
            return _j({"error": f"{type(e).__name__}: {e}"}, 500)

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
            return _j(
                {
                    "error": "chat is archived (hidden by user request). "
                    "Pass include_archived=1 to override explicitly."
                },
                403,
            )
        return None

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
        me = await daemon.client.get_me()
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
        msgs = []
        async for m in daemon.client.iter_messages(entity, search=q, limit=limit):
            if getattr(m, "chat_id", None) in archived:
                continue
            msgs.append(msg_brief(m))
        return _j(msgs)

    async def send(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body)
        if blocked:
            return blocked
        parse_mode = {"md": "md", "markdown": "md", "html": "html"}.get(
            str(body.get("parse_mode", "")).lower()
        )
        msg = await daemon.client.send_message(
            peer,
            body["text"],
            reply_to=body.get("reply_to"),
            silent=bool(body.get("silent")),
            parse_mode=parse_mode,
            link_preview=body.get("link_preview", True),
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
        else:
            body = await request.json()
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
        if not peer_raw or not path:
            return _j({"error": "peer and path/file required"}, 400)
        if not Path(path).exists():
            return _j({"error": f"file not found: {path}"}, 404)
        peer = await get_entity(peer_raw)
        blocked = await archived_block(
            request, peer, {"include_archived": include_archived}
        )
        if blocked:
            return blocked
        kw = {}
        if reply_to:
            kw["reply_to"] = int(reply_to)
        if silent is not None:
            kw["silent"] = bool(silent)
        if streaming is not None:
            kw["supports_streaming"] = bool(streaming)
        msg = await daemon.client.send_file(
            peer,
            path,
            caption=caption,
            voice_note=voice,
            video_note=video_note,
            force_document=force_document,
            **kw,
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
        blocked = await archived_block(request, peer, body)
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
        msg = await daemon.client.send_file(peer, sticker)
        return _j(msg_brief(msg))

    async def send_gif(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body)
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
        msg = await daemon.client.send_file(peer, gif, supports_streaming=True)
        return _j(msg_brief(msg))

    async def react(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body)
        if blocked:
            return blocked
        emojis = body.get("emojis") or body.get("emoji") or "👍"
        if isinstance(emojis, str):
            emojis = [emojis]
        reactions = (
            [] if body.get("remove") else [ReactionEmoji(emoticon=e) for e in emojis]
        )
        await daemon.client(
            SendReactionRequest(
                peer=peer,
                msg_id=int(body["msg_id"]),
                reaction=reactions,
            )
        )
        return _j({"ok": True, "emojis": emojis, "remove": bool(body.get("remove"))})

    async def forward(request):
        body = await request.json()
        from_peer = await get_entity(body["from_peer"])
        to_peer = await get_entity(body["to_peer"])
        blocked = await archived_block(
            request, from_peer, body
        ) or await archived_block(request, to_peer, body)
        if blocked:
            return blocked
        ids = body.get("ids") or [body.get("id")]
        msgs = await daemon.client.forward_messages(
            to_peer, [int(i) for i in ids], from_peer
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

    async def _peer_body(request):
        body = await request.json()
        peer = await get_entity(body["peer"])
        blocked = await archived_block(request, peer, body)
        return body, peer, blocked

    async def edit_message(request):
        body, peer, blocked = await _peer_body(request)
        if blocked:
            return blocked
        parse_mode = {"md": "md", "markdown": "md", "html": "html"}.get(
            str(body.get("parse_mode", "")).lower()
        )
        msg = await daemon.client.edit_message(
            peer,
            int(body["msg_id"]),
            body["text"],
            parse_mode=parse_mode,
            link_preview=body.get("link_preview", True),
        )
        return _j(msg_brief(msg))

    async def delete_messages(request):
        body, peer, blocked = await _peer_body(request)
        if blocked:
            return blocked
        ids = body.get("ids") or [body.get("id") or body.get("msg_id")]
        await daemon.client.delete_messages(
            peer, [int(i) for i in ids], revoke=body.get("revoke", True)
        )
        return _j({"ok": True, "deleted": [int(i) for i in ids]})

    async def pin_message(request):
        body, peer, blocked = await _peer_body(request)
        if blocked:
            return blocked
        if body.get("pin", True):
            await daemon.client.pin_message(
                peer, int(body["msg_id"]), notify=bool(body.get("notify"))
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

        body, peer, blocked = await _peer_body(request)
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
        res = await daemon.client(
            SendMediaRequest(
                peer=peer, media=media, message="", silent=bool(body.get("silent"))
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
            exec(compile(code, "<tg-script>", "exec"), ns)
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
