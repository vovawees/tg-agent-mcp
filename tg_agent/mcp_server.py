"""MCP-сервер tg-agent (stdio, JSON-RPC 2.0, без внешних зависимостей).

Запуск: bin/tg-mcp  (или python -m tg_agent.mcp_server)
Регистрация в OpenCode — mcp.servers.tg-agent, type=local, protocol=legacy,
codemode=false (инструменты видны напрямую, а не через Code Mode).

Сервер сам НЕ держит Telethon-сессию (ею владеет демон tgd) — ходит в
локальный HTTP API демона (127.0.0.1:8787, Bearer-токен из config.json).
Если демон не запущен, tools/list всё равно работает, а вызовы честно
говорят, что демон недоступен и как его поднять.

stdout — транспортный канал MCP: туда пишется ТОЛЬКО JSON-RPC.
Все логи — в stderr.

Vision-профиль агента (text|image|video) задаётся:
  1) параметром vision у tg_view_media / tg_transcribe,
  2) env TG_AGENT_VISION в конфиге MCP-сервера,
  3) полем "vision" в ~/.config/tg-agent/config.json,
  4) по умолчанию auto=image (фото — картинкой, видео — кадрами).
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__, media_adapt

SERVER_NAME = "tg-agent"
SUPPORTED_PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]


def log(*args):
    print(f"[tg-mcp]", *args, file=sys.stderr, flush=True)


class ToolError(RuntimeError):
    pass


class DaemonUnavailable(ToolError):
    pass


def config_path() -> Path:
    home = os.environ.get("TG_AGENT_HOME")
    return (
        Path(home) / "config.json"
        if home
        else Path.home() / ".config" / "tg-agent" / "config.json"
    )


def read_cfg() -> dict:
    try:
        return json.loads(config_path().read_text())
    except FileNotFoundError:
        return {}
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"cannot read {config_path()}: {e}")


class DaemonClient:
    def __init__(self):
        self._cache = None

    def _base_token(self):
        cfg = read_cfg()
        port = int(os.environ.get("TG_AGENT_PORT") or cfg.get("port", 8787))
        token = os.environ.get("TG_AGENT_TOKEN") or cfg.get("token", "")
        return f"http://127.0.0.1:{port}", token, cfg

    def request(self, method, path, body=None, params=None, timeout=180):
        base, token, _ = self._base_token()
        url = base + path
        if params:
            qs = urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None and v != ""}
            )
            if qs:
                url += "?" + qs
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            payload = e.read().decode()
            try:
                payload = json.loads(payload)
            except Exception:
                pass
            raise ToolError(
                f"tg-agent daemon {method} {path} -> HTTP {e.code}: {payload}"
            )
        except urllib.error.URLError as e:
            raise DaemonUnavailable(
                f"tg-agent daemon недоступен на {base}: {e.reason}. "
                "Поднять: systemctl --user start tg-agent "
                "(или ~/tg-agent/bin/tgd в отдельном терминале)"
            )
        except TimeoutError:
            raise ToolError(f"tg-agent daemon {path}: timeout after {timeout}s")

    def get(self, path, params=None, timeout=180):
        return self.request("GET", path, params=params, timeout=timeout)

    def post(self, path, body=None, timeout=180):
        return self.request("POST", path, body=body or {}, timeout=timeout)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def text_result(obj, structured_key=None):
    """JSON-объект/список -> MCP result: text-блок + structuredContent."""
    if isinstance(obj, str):
        return {"content": [{"type": "text", "text": obj}]}
    if structured_key:
        structured = {structured_key: obj}
    elif isinstance(obj, dict):
        structured = obj
    else:
        structured = {"result": obj}
    return {
        "content": [
            {"type": "text", "text": json.dumps(obj, ensure_ascii=False, indent=2)}
        ],
        "structuredContent": structured,
    }


def peer_prop(
    desc="Чат: id (число, можно строкой), @username, алиас из aliases.json или 'me' (Избранное).",
):
    return {"type": "string", "description": desc}


def arch_prop():
    return {
        "type": "boolean",
        "default": False,
        "description": "Включая архивные чаты (по умолчанию скрыты запросом пользователя). "
        "Не включай без явной причины.",
    }


def vision_prop():
    return {
        "type": "string",
        "enum": ["text", "image", "video"],
        "description": "Vision-профиль вызывающего агента. text — только текст "
        "(OCR/транскрипт/кадры текстом), image — видит фото, но не видео "
        "(видео отдаётся кадрами), video — видит фото и видео. "
        "Если не задан — берётся env TG_AGENT_VISION / config, иначе auto=image.",
    }


def S(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


READ = {"readOnlyHint": True, "openWorldHint": True}
WRITE = {"readOnlyHint": False, "openWorldHint": True}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}


# --------------------------------------------------------------------------
# tool handlers: (client, args) -> MCP result
# --------------------------------------------------------------------------


def t_capabilities(client, args):
    profile, source = media_adapt.resolve_profile(args.get("vision"), read_cfg())
    info = {
        "server": SERVER_NAME,
        "version": __version__,
        "vision": {
            "effective": profile,
            "source": source,
            "profiles": list(media_adapt.PROFILES),
        },
        "extractors": media_adapt.available_extractors(),
        "daemon": "checking…",
    }
    try:
        info["daemon"] = client.get("/capabilities", timeout=10)
    except ToolError as e:
        info["daemon"] = {
            "available": False,
            "error": str(e),
            "start_hint": "systemctl --user start tg-agent",
        }
    info["profile_guide"] = {
        "text": "Агент НЕ получает картинок: tg_view_media вернёт OCR фото, "
        "кадры видео текстом (OCR по кадрам) и транскрипт аудио.",
        "image": "Агент видит фото: tg_view_media вернёт image-блоки; видео — "
        "серией кадров с метками времени + транскрипт.",
        "video": "Агент видит фото и видео: фото — image-блок; видео — постер + "
        "путь к файлу + транскрипт (video-контента в MCP нет, кадры-папки в artifacts).",
    }
    return text_result(info)


def t_me(client, args):
    return text_result(client.get("/me"))


def t_resolve_peer(client, args):
    return text_result(client.get("/resolve", {"peer": args["peer"]}))


def t_dialogs(client, args):
    return text_result(
        client.get(
            "/dialogs",
            {
                "limit": args.get("limit", 50),
                "q": args.get("q"),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        ),
        structured_key="dialogs",
    )


def t_history(client, args):
    return text_result(
        client.get(
            "/history",
            {
                "peer": args["peer"],
                "limit": args.get("limit", 30),
                "before_id": args.get("before_id"),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        ),
        structured_key="messages",
    )


def t_search(client, args):
    return text_result(
        client.get(
            "/search",
            {
                "q": args["q"],
                "peer": args.get("peer"),
                "limit": args.get("limit", 30),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        ),
        structured_key="messages",
    )


def t_contacts(client, args):
    rows = client.get("/contacts")
    return text_result(
        (rows or [])[: args.get("limit", 200)], structured_key="contacts"
    )


def t_participants(client, args):
    return text_result(
        client.get(
            "/participants", {"peer": args["peer"], "limit": args.get("limit", 200)}
        ),
        structured_key="participants",
    )


def t_log_recent(client, args):
    return text_result(
        client.get(
            "/log/recent",
            {"peer_id": args.get("peer_id"), "limit": args.get("limit", 30)},
        ),
        structured_key="messages",
    )


def t_log_search(client, args):
    return text_result(
        client.get(
            "/log/search",
            {
                "q": args["q"],
                "peer_id": args.get("peer_id"),
                "limit": args.get("limit", 30),
            },
        ),
        structured_key="messages",
    )


def t_recents(client, args):
    kind = args.get("kind", "stickers")
    path = {
        "stickers": "/recent_stickers",
        "gifs": "/recent_gifs",
        "emoji": "/recent_emoji",
    }[kind]
    return text_result(client.get(path), structured_key=kind)


def t_message_info(client, args):
    return text_result(
        client.get("/message", {"peer": args["peer"], "id": args["msg_id"]})
    )


def _download(client, peer, msg_id, timeout=300):
    return client.get("/download", {"peer": peer, "id": msg_id}, timeout=timeout)


def t_download_media(client, args):
    return text_result(_download(client, args["peer"], args["msg_id"]))


def t_view_media(client, args):
    peer, msg_id = args["peer"], args["msg_id"]
    msg = client.get("/message", {"peer": peer, "id": msg_id})
    meta = msg.get("media_meta") or {}
    kind = meta.get("kind") or msg.get("media")
    profile, source = media_adapt.resolve_profile(args.get("vision"), read_cfg())
    if not kind:
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"У сообщения {msg_id} нет медиа. Сообщение: "
                    f"{json.dumps(msg, ensure_ascii=False)}",
                }
            ]
        }
    dl = _download(client, peer, msg_id, timeout=600)
    path = dl.get("path")
    if not path:
        raise ToolError(f"download failed: {dl}")
    content, artifacts = media_adapt.adapt(
        path,
        kind,
        meta=meta,
        vision=profile,
        frames=args.get("frames", 5),
        transcribe_audio=args.get("transcribe", True),
        ocr=args.get("ocr", True),
    )
    header = (
        f"[tg_view_media peer={peer} msg={msg_id} kind={kind} "
        f"vision={profile} ({source}) caption={msg.get('text', '')!r}]\n"
    )
    if content and content[0].get("type") == "text":
        content[0] = {"type": "text", "text": header + content[0]["text"]}
    else:
        content.insert(0, {"type": "text", "text": header.rstrip()})
    return {
        "content": content,
        "structuredContent": {
            "path": path,
            "kind": kind,
            "vision": profile,
            "artifacts": artifacts,
            "media": meta,
            "caption": msg.get("text", ""),
        },
    }


def t_transcribe(client, args):
    peer, msg_id = args["peer"], args["msg_id"]
    msg = client.get("/message", {"peer": peer, "id": msg_id})
    meta = msg.get("media_meta") or {}
    kind = meta.get("kind") or msg.get("media") or ""
    if kind not in ("voice", "audio", "video", "gif", "video_note"):
        raise ToolError(
            f"tg_transcribe: сообщение {msg_id} — media={kind!r}, транскрибировать нечего. "
            "Для фото используй tg_view_media (vision=text даст OCR)."
        )
    dl = _download(client, peer, msg_id, timeout=600)
    model = args.get("model") or os.environ.get("TG_WHISPER_MODEL", "base")
    try:
        result = media_adapt.transcribe(
            dl["path"], model=model, language=args.get("language")
        )
    except media_adapt.TranscribeUnavailable as e:
        raise ToolError(str(e))
    return text_result({**result, "path": dl["path"], "kind": kind})


def t_send_text(client, args):
    return text_result(
        client.post(
            "/send",
            {
                "peer": args["peer"],
                "text": args["text"],
                "reply_to": args.get("reply_to"),
                "silent": args.get("silent", False),
                "parse_mode": args.get("parse_mode") or "",
                "link_preview": args.get("link_preview", True),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_send_file(client, args):
    kind = args.get("kind_hint", "auto")
    body = {
        "peer": args["peer"],
        "path": args["path"],
        "caption": args.get("caption"),
        "reply_to": args.get("reply_to"),
        "silent": args.get("silent", False),
        "include_archived": 1 if args.get("include_archived") else 0,
        "force_document": kind == "document",
        "voice": kind == "voice",
        "video_note": kind == "video_note",
        "supports_streaming": kind in ("video", "gif") or None,
    }
    return text_result(client.post("/send_file", body, timeout=1200))


def t_send_sticker(client, args):
    return text_result(
        client.post(
            "/send_sticker",
            {
                "peer": args["peer"],
                "sticker": args["sticker"],
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_send_gif(client, args):
    return text_result(
        client.post(
            "/send_gif",
            {
                "peer": args["peer"],
                "gif": args["gif"],
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_send_poll(client, args):
    return text_result(
        client.post(
            "/send_poll",
            {
                "peer": args["peer"],
                "question": args["question"],
                "options": args["options"],
                "multiple": args.get("multiple", False),
                "quiz": args.get("quiz", False),
                "correct_option": args.get("correct_option"),
                "silent": args.get("silent", False),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_forward(client, args):
    return text_result(
        client.post(
            "/forward",
            {
                "from_peer": args["from_peer"],
                "to_peer": args["to_peer"],
                "ids": args["ids"],
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_react(client, args):
    body = {
        "peer": args["peer"],
        "msg_id": args["msg_id"],
        "include_archived": 1 if args.get("include_archived") else 0,
    }
    if args.get("remove"):
        body["remove"] = True
        body["emoji"] = args.get("emoji", "👍")
    elif args.get("emojis"):
        body["emojis"] = args["emojis"]
    else:
        body["emoji"] = args.get("emoji", "👍")
    return text_result(client.post("/react", body))


def t_edit_message(client, args):
    return text_result(
        client.post(
            "/edit",
            {
                "peer": args["peer"],
                "msg_id": args["msg_id"],
                "text": args["text"],
                "parse_mode": args.get("parse_mode") or "",
                "link_preview": args.get("link_preview", True),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_delete_messages(client, args):
    return text_result(
        client.post(
            "/delete",
            {
                "peer": args["peer"],
                "ids": args["ids"],
                "revoke": args.get("revoke", True),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_pin_message(client, args):
    return text_result(
        client.post(
            "/pin",
            {
                "peer": args["peer"],
                "msg_id": args["msg_id"],
                "pin": args.get("pin", True),
                "notify": args.get("notify", False),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_mark_read(client, args):
    return text_result(
        client.post(
            "/read",
            {
                "peer": args["peer"],
                "max_id": args.get("max_id"),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_typing(client, args):
    return text_result(
        client.post(
            "/typing",
            {
                "peer": args["peer"],
                "action": args.get("action", "typing"),
                "seconds": args.get("seconds", 0),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_triggers_list(client, args):
    return text_result(client.get("/triggers"), structured_key="triggers")


def t_triggers_reload(client, args):
    return text_result(client.post("/triggers/reload", {}))


def t_script(client, args):
    timeout = float(args.get("timeout", 120))
    body = {"timeout": timeout}
    if args.get("code"):
        body["code"] = args["code"]
    if args.get("path"):
        body["path"] = args["path"]
    if not (body.get("code") or body.get("path")):
        raise ToolError("tg_script: нужен code или path")
    return text_result(client.post("/script", body, timeout=timeout + 60))


TOOLS = [
    {
        "name": "tg_capabilities",
        "annotations": READ,
        "description": "Возможности сервера и демона: текущий vision-профиль агента "
        "(text|image|video), доступные экстракторы (ffmpeg/tesseract/whisper), "
        "доступность демона. Вызывай ПЕРВЫМ перед работой с медиа.",
        "inputSchema": S({"vision": vision_prop()}),
        "handler": t_capabilities,
    },
    {
        "name": "tg_me",
        "annotations": READ,
        "description": "Авторизованный аккаунт (кто я в Telegram).",
        "inputSchema": S({}),
        "handler": t_me,
    },
    {
        "name": "tg_resolve_peer",
        "annotations": READ,
        "description": "Резолв peer-строки (id/@username/алиас/'me') в сущность: id, тип, имя, username.",
        "inputSchema": S({"peer": peer_prop()}, ["peer"]),
        "handler": t_resolve_peer,
    },
    {
        "name": "tg_dialogs",
        "annotations": READ,
        "description": "Список диалогов (архив скрыт, если не include_archived). q — фильтр по имени/username. "
        "Каждая запись: id, name, username, тип, unread_count, последнее сообщение.",
        "inputSchema": S(
            {
                "limit": {"type": "integer", "default": 50},
                "q": {
                    "type": "string",
                    "description": "фильтр по подстроке имени/username",
                },
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_dialogs,
    },
    {
        "name": "tg_history",
        "annotations": READ,
        "description": "История чата. Каждое сообщение: id, отправитель, текст, media-тип и media_meta "
        "(mime/size/duration/width/height/name/alt стикера). before_id — пагинация старше.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "limit": {"type": "integer", "default": 30},
                "before_id": {"type": "integer"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_history,
    },
    {
        "name": "tg_search",
        "annotations": READ,
        "description": "Поиск сообщений по тексту (по Telegram, не только локальный лог). peer необязателен.",
        "inputSchema": S(
            {
                "q": {"type": "string"},
                "peer": peer_prop("Ограничить чатом (необязательно)"),
                "limit": {"type": "integer", "default": 30},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_search,
    },
    {
        "name": "tg_contacts",
        "annotations": READ,
        "description": "Контакты аккаунта.",
        "inputSchema": S({"limit": {"type": "integer", "default": 200}}),
        "handler": t_contacts,
    },
    {
        "name": "tg_participants",
        "annotations": READ,
        "description": "Участники группы/канала.",
        "inputSchema": S(
            {"peer": peer_prop(), "limit": {"type": "integer", "default": 200}}
        ),
        "handler": t_participants,
    },
    {
        "name": "tg_log_recent",
        "annotations": READ,
        "description": "Последние сообщения из локального SQLite-лога демона (быстрее истории, "
        "только то, что было при запущенном демоне).",
        "inputSchema": S(
            {
                "peer_id": {"type": "integer"},
                "limit": {"type": "integer", "default": 30},
            }
        ),
        "handler": t_log_recent,
    },
    {
        "name": "tg_log_search",
        "annotations": READ,
        "description": "Поиск по локальному SQLite-логу демона.",
        "inputSchema": S(
            {
                "q": {"type": "string"},
                "peer_id": {"type": "integer"},
                "limit": {"type": "integer", "default": 30},
            }
        ),
        "handler": t_log_search,
    },
    {
        "name": "tg_recents",
        "annotations": READ,
        "description": "Недавние стикеры/гифки/эмодзи-статусы аккаунта (для отправки: sticker='recent:N').",
        "inputSchema": S(
            {
                "kind": {
                    "type": "string",
                    "enum": ["stickers", "gifs", "emoji"],
                    "default": "stickers",
                }
            }
        ),
        "handler": t_recents,
    },
    {
        "name": "tg_message_info",
        "annotations": READ,
        "description": "Подробная информация об одном сообщении и его медиа (media_meta) без скачивания.",
        "inputSchema": S({"peer": peer_prop(), "msg_id": {"type": "integer"}}),
        "handler": t_message_info,
    },
    {
        "name": "tg_view_media",
        "annotations": READ,
        "description": "ПОСМОТРЕТЬ медиа сообщения так, как видит вызывающий агент. "
        "vision=text: фото->OCR, видео->кадры+OCR+транскрипт, голос->транскрипт (без картинок). "
        "vision=image: фото->image-блок, видео->кадры-картинки+транскрипт. "
        "vision=video: фото->image-блок, видео->постер+путь+транскрипт. "
        "Никогда не утверждай, что видел медиа, если в ответе нет image-блоков/транскрипта/OCR.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "vision": vision_prop(),
                "frames": {
                    "type": "integer",
                    "default": 5,
                    "description": "Кадров из видео",
                },
                "transcribe": {"type": "boolean", "default": True},
                "ocr": {"type": "boolean", "default": True},
            }
        ),
        "handler": t_view_media,
    },
    {
        "name": "tg_download_media",
        "annotations": READ,
        "description": "Скачать медиа в файл (без адаптации под vision) — путь на диске + метаданные. "
        "Для осмотра агентом используй tg_view_media.",
        "inputSchema": S({"peer": peer_prop(), "msg_id": {"type": "integer"}}),
        "handler": t_download_media,
    },
    {
        "name": "tg_transcribe",
        "annotations": READ,
        "description": "Транскрибировать голос/аудио/видео сообщения локально (faster-whisper/whisper CLI). "
        "Если движка нет — честная ошибка с инструкцией по установке.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "model": {"type": "string", "default": "base"},
                "language": {"type": "string", "description": "напр. ru; пусто = авто"},
            }
        ),
        "handler": t_transcribe,
    },
    {
        "name": "tg_send_text",
        "annotations": WRITE,
        "description": "Отправить текстовое сообщение. parse_mode: md|html|пусто (как есть). "
        "reply_to — id сообщения-ответа. link_preview=false убирает превью ссылок.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "text": {"type": "string"},
                "reply_to": {"type": "integer"},
                "silent": {"type": "boolean"},
                "parse_mode": {"type": "string", "enum": ["md", "html", ""]},
                "link_preview": {"type": "boolean", "default": True},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_send_text,
    },
    {
        "name": "tg_send_file",
        "annotations": WRITE,
        "description": "Отправить файл с диска (фото/видео/документ/голосовое/кружок). "
        "kind_hint: auto (по расширению) | photo | video (стриминг) | gif | document | voice | video_note.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "path": {"type": "string"},
                "caption": {"type": "string"},
                "kind_hint": {
                    "type": "string",
                    "enum": [
                        "auto",
                        "photo",
                        "video",
                        "gif",
                        "document",
                        "voice",
                        "video_note",
                    ],
                    "default": "auto",
                },
                "reply_to": {"type": "integer"},
                "silent": {"type": "boolean"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_send_file,
    },
    {
        "name": "tg_send_sticker",
        "annotations": WRITE,
        "description": "Отправить стикер: 'recent:N' (из tg_recents), путь к файлу или id документа.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "sticker": {"type": "string"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_send_sticker,
    },
    {
        "name": "tg_send_gif",
        "annotations": WRITE,
        "description": "Отправить GIF: 'recent:N', путь к файлу или id документа (со стримингом).",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "gif": {"type": "string"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_send_gif,
    },
    {
        "name": "tg_send_poll",
        "annotations": WRITE,
        "description": "Создать опрос: question + 2..10 вариантов; quiz=true и correct_option (индекс с 0) — викторина.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "question": {"type": "string"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 2,
                    "maxItems": 10,
                },
                "multiple": {"type": "boolean", "default": False},
                "quiz": {"type": "boolean", "default": False},
                "correct_option": {"type": "integer"},
                "silent": {"type": "boolean"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_send_poll,
    },
    {
        "name": "tg_forward",
        "annotations": WRITE,
        "description": "Переслать сообщения ids из from_peer в to_peer.",
        "inputSchema": S(
            {
                "from_peer": peer_prop("Откуда"),
                "to_peer": peer_prop("Куда"),
                "ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_forward,
    },
    {
        "name": "tg_react",
        "annotations": WRITE,
        "description": "Реакции на сообщение: emoji (строка) или emojis (список). remove=true — снять свои реакции. "
        "Некоторые эмодзи и реакции в Избранном Telegram требует Premium — вернёт честную ошибку.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "emoji": {"type": "string", "default": "👍"},
                "emojis": {"type": "array", "items": {"type": "string"}},
                "remove": {"type": "boolean", "default": False},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_react,
    },
    {
        "name": "tg_edit_message",
        "annotations": WRITE,
        "description": "Изменить СВОЁ сообщение (текст, parse_mode md/html).",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "text": {"type": "string"},
                "parse_mode": {"type": "string", "enum": ["md", "html", ""]},
                "link_preview": {"type": "boolean", "default": True},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_edit_message,
    },
    {
        "name": "tg_delete_messages",
        "annotations": DESTRUCTIVE,
        "description": "Удалить сообщения ids в чате. revoke=true (по умолчанию) — удалить и у собеседника тоже.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
                "revoke": {"type": "boolean", "default": True},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_delete_messages,
    },
    {
        "name": "tg_pin_message",
        "annotations": WRITE,
        "description": "Закрепить (pin=true) или открепить (pin=false) сообщение в чате.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "pin": {"type": "boolean", "default": True},
                "notify": {"type": "boolean", "default": False},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_pin_message,
    },
    {
        "name": "tg_mark_read",
        "annotations": WRITE,
        "description": "Отметить чат прочитанным (до max_id включительно; без него — всё).",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "max_id": {"type": "integer"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_mark_read,
    },
    {
        "name": "tg_typing",
        "annotations": WRITE,
        "description": "Показать статус набора: action typing|upload_photo|... , seconds — сколько держать (0..30).",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "action": {"type": "string", "default": "typing"},
                "seconds": {"type": "number", "default": 0},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_typing,
    },
    {
        "name": "tg_triggers_list",
        "annotations": READ,
        "description": "Активные триггеры автоматизации демона.",
        "inputSchema": S({}),
        "handler": t_triggers_list,
    },
    {
        "name": "tg_triggers_reload",
        "annotations": WRITE,
        "description": "Перезагрузить триггеры демона с диска.",
        "inputSchema": S({}),
        "handler": t_triggers_reload,
    },
    {
        "name": "tg_script",
        "annotations": WRITE,
        "description": "Выполнить произвольный Python В ДЕMОНЕ (namespace: client, db, send, wait_for, "
        "run_opencode...). МОЩНО И ОПАСНО: только доверенный код. Для обычных операций "
        "используй специализированные tg_* инструменты.",
        "inputSchema": S(
            {
                "code": {"type": "string"},
                "path": {"type": "string"},
                "timeout": {"type": "number", "default": 120},
            }
        ),
        "handler": t_script,
    },
]

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}

PROMPTS = [
    {
        "name": "check_inbox",
        "description": "Разобрать входящие: непрочитанные диалоги и свежие сообщения",
        "arguments": [
            {
                "name": "focus",
                "description": "на чём сфокусироваться (необязательно)",
                "required": False,
            }
        ],
    },
    {
        "name": "summarize_chat",
        "description": "Краткий пересказ истории чата",
        "arguments": [
            {
                "name": "peer",
                "description": "id/@username/алиас чата",
                "required": True,
            },
            {
                "name": "n",
                "description": "сколько последних сообщений (по умолчанию 50)",
                "required": False,
            },
        ],
    },
    {
        "name": "draft_reply",
        "description": "Черновик ответа собеседнику по контексту чата (не отправлять без подтверждения)",
        "arguments": [
            {
                "name": "peer",
                "description": "id/@username/алиас чата",
                "required": True,
            },
            {
                "name": "tone",
                "description": "тон: кратко/дружелюбно/формально...",
                "required": False,
            },
        ],
    },
]


def public_tool(t):
    return {
        "name": t["name"],
        "title": t["name"],
        "description": t["description"],
        "inputSchema": t["inputSchema"],
        "annotations": t["annotations"],
    }


def instructions_text() -> str:
    try:
        profile, source = media_adapt.resolve_profile(cfg=read_cfg())
    except Exception:
        profile, source = "image", "default (auto)"
    return (
        "tg-agent — личный Telegram-аккаунт пользователя (MTProto, не бот). "
        f"Текущий vision-профиль для tg_view_media: {profile} ({source}); "
        "если вызывающая модель видит иначе (только текст / только фото / фото+видео) — "
        "передавай параметр vision явно либо вызови tg_capabilities. "
        "Архивные чаты скрыты по умолчанию (include_archived=true — только по явной просьбе). "
        "peer: id, @username, алиас или 'me' (Избранное). "
        "Перед отправкой/удалением от имени пользователя убедись, что чат выбран верно "
        "(tg_resolve_peer / tg_dialogs). "
        "Не утверждай, что видел/услышал медиа, если в ответе tg_view_media нет "
        "image-блоков, OCR или транскрипта. "
        "tg_delete_messages с revoke=true удаляет и у собеседника."
    )


RESOURCES = [
    {
        "uri": "tg://capabilities",
        "name": "capabilities",
        "description": "Vision-профиль, экстракторы, статус демона",
        "mimeType": "application/json",
    },
    {
        "uri": "tg://me",
        "name": "me",
        "description": "Авторизованный аккаунт",
        "mimeType": "application/json",
    },
    {
        "uri": "tg://aliases",
        "name": "aliases",
        "description": "Алиасы пиров (aliases.json)",
        "mimeType": "application/json",
    },
    {
        "uri": "tg://dialogs",
        "name": "dialogs",
        "description": "Список диалогов (первые 50)",
        "mimeType": "application/json",
    },
]


def read_resource(client, uri):
    if uri == "tg://capabilities":
        res = t_capabilities(client, {})
        text = res["content"][0]["text"]
    elif uri == "tg://me":
        text = json.dumps(client.get("/me"), ensure_ascii=False, indent=2)
    elif uri == "tg://aliases":
        p = config_path().parent / "aliases.json"
        text = p.read_text() if p.exists() else "{}"
    elif uri == "tg://dialogs":
        text = json.dumps(
            client.get("/dialogs", {"limit": 50}), ensure_ascii=False, indent=2
        )
    else:
        raise ToolError(f"unknown resource {uri}")
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}


def get_prompt(name, arguments):
    arguments = arguments or {}
    if name == "check_inbox":
        focus = arguments.get("focus") or "общая картина"
        text = (
            f"Разбери входящие в Telegram ({focus}): вызови tg_dialogs, найди чаты с "
            "unread_count>0 и свежими сообщениями, для каждого при необходимости "
            "tg_history. Итог: короткий дайджест по чатам — кто, что, требуется ли ответ. "
            "Медиа смотри через tg_view_media со своим vision-профилем."
        )
    elif name == "summarize_chat":
        peer = arguments.get("peer", "?")
        n = arguments.get("n") or "50"
        text = (
            f"Перескажи последние {n} сообщений чата {peer}: вызови tg_history, "
            "при необходимости посмотри медиа через tg_view_media. Итог: суть, "
            "решения, открытые вопросы, кто что обещал. Без воды."
        )
    elif name == "draft_reply":
        peer = arguments.get("peer", "?")
        tone = arguments.get("tone") or "естественный, по тону собеседника"
        text = (
            f"Подготовь ЧЕРНОВИК ответа в чат {peer} (тон: {tone}): прочитай tg_history, "
            "предложи 2-3 варианта ответа разной длины. НЕ отправляй сам — "
            "покажи пользователю на подтверждение."
        )
    else:
        raise ToolError(f"unknown prompt {name}")
    return {
        "description": name,
        "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
    }


# --------------------------------------------------------------------------
# JSON-RPC dispatch (инжектируемый клиент — для тестов)
# --------------------------------------------------------------------------


class Server:
    def __init__(self, client=None):
        self.client = client or DaemonClient()

    def handle(self, req: dict):
        """-> ответ dict или None (уведомление)."""
        method = req.get("method", "")
        params = req.get("params") or {}
        req_id = req.get("id")
        is_notification = "id" not in req

        def ok(result):
            return (
                None
                if is_notification
                else {"jsonrpc": "2.0", "id": req_id, "result": result}
            )

        def err(code, message):
            return (
                None
                if is_notification
                else {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": code, "message": message},
                }
            )

        try:
            if method == "initialize":
                pv = params.get("protocolVersion")
                version = pv if pv in SUPPORTED_PROTOCOLS else "2025-06-18"
                return ok(
                    {
                        "protocolVersion": version,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                            "prompts": {"listChanged": False},
                        },
                        "serverInfo": {"name": SERVER_NAME, "version": __version__},
                        "instructions": instructions_text(),
                    }
                )
            if method.startswith("notifications/"):
                return None
            if method == "ping":
                return ok({})
            if method == "tools/list":
                return ok({"tools": [public_tool(t) for t in TOOLS]})
            if method == "tools/call":
                name = params.get("name", "")
                args = params.get("arguments") or {}
                tool = TOOLS_BY_NAME.get(name)
                if tool is None:
                    return ok(
                        {
                            "content": [
                                {"type": "text", "text": f"unknown tool {name}"}
                            ],
                            "isError": True,
                        }
                    )
                try:
                    return ok(tool["handler"](self.client, args))
                except Exception as e:  # noqa: BLE001 — агенту видна ошибка инструментом
                    log(f"tool {name} failed: {e}")
                    return ok(
                        {
                            "content": [
                                {"type": "text", "text": f"{type(e).__name__}: {e}"}
                            ],
                            "isError": True,
                        }
                    )
            if method == "resources/list":
                return ok({"resources": RESOURCES})
            if method == "resources/read":
                return ok(read_resource(self.client, params.get("uri", "")))
            if method == "prompts/list":
                return ok({"prompts": PROMPTS})
            if method == "prompts/get":
                try:
                    return ok(
                        get_prompt(params.get("name", ""), params.get("arguments"))
                    )
                except ToolError as e:
                    return err(-32602, str(e))
            # server/discover (проба 2026-07-28) и прочее — быстрый отказ,
            # клиент откатится на legacy handshake; висящих проб у нас нет.
            return err(-32601, f"method not found: {method}")
        except ToolError as e:
            return err(-32603, str(e))
        except Exception as e:  # noqa: BLE001
            log(f"fatal in {method}: {e!r}")
            return err(-32603, f"internal error: {e}")

    def serve_stdio(self):
        log(f"{SERVER_NAME} mcp v{__version__} tools={len(TOOLS)}")
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError:
                log("bad json from client, skipped")
                continue
            resp = self.handle(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def main():
    ap = argparse.ArgumentParser(prog="tg-mcp")
    ap.add_argument(
        "--check",
        action="store_true",
        help="один вызов tg_capabilities в stdout и выход (без stdio-цикла)",
    )
    ap.add_argument(
        "--list-tools",
        action="store_true",
        help="список инструментов JSON в stdout и выход",
    )
    args = ap.parse_args()
    server = Server()
    if args.list_tools:
        print(json.dumps([public_tool(t) for t in TOOLS], ensure_ascii=False, indent=2))
        return
    if args.check:
        res = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "tg_capabilities", "arguments": {}},
            }
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    server.serve_stdio()


if __name__ == "__main__":
    main()
