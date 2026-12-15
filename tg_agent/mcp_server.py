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
  4) по умолчанию auto=text (безопасно для провайдеров без vision в tool-result; картинка — только явный vision=image|video или env).
"""

import argparse
import fnmatch
import shutil
import subprocess
import time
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
        self.session_id = (
            None  # ai.opencode/sessionID текущего вызова (для audit в демоне)
        )
        self.profile_info = {}  # readonly/disabled/active_tools — выставляет Server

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
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        if self.session_id:
            headers["X-Agent-Session"] = str(self.session_id)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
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


def format_prop():
    return {
        "type": "string",
        "enum": ["compact", "json"],
        "default": "compact",
        "description": "compact — построчный текст (экономит контекст агента, "
        "structuredContent всегда полный JSON); json — сырой JSON в текстовом блоке.",
    }


def _one_line(text, limit=200):
    t = " ".join(str(text or "").split())
    return t[:limit] + ("…" if len(t) > limit else "")


def _media_suffix(m):
    kind = m.get("media")
    if not kind:
        return ""
    meta = m.get("media_meta") or {}
    bits = [str(kind)]
    if meta.get("duration_sec"):
        bits.append(f"{meta['duration_sec']}s")
    if meta.get("width") and meta.get("height"):
        bits.append(f"{meta['width']}x{meta['height']}")
    if meta.get("alt"):
        bits.append(f"alt={meta['alt']}")
    return " [" + " ".join(bits) + "]"


def fmt_messages(msgs):
    lines = []
    for m in msgs or []:
        if not isinstance(m, dict):
            lines.append(str(m))
            continue
        date = (m.get("date") or "")[11:19] if m.get("date") else ""
        mark = "→" if m.get("out") or m.get("out") == 1 else "←"
        who = m.get("sender_name") or m.get("sender_id") or "?"
        btn = ""
        if m.get("buttons"):
            texts = " | ".join(str(b.get("text") or "")[:28] for b in m["buttons"][:4])
            btn = f" [кнопки {len(m['buttons'])}: {texts[:140]}]"
        lines.append(
            f"[{m.get('id')}] {date} {mark} {who}: {_one_line(m.get('text'))}{_media_suffix(m)}{btn}"
        )
    return "\n".join(lines) if lines else "(пусто)"


def fmt_dialogs(dialogs):
    lines = []
    for d in dialogs or []:
        uname = f"@{d['username']}" if d.get("username") else ""
        unread = f" ({d['unread_count']} new)" if d.get("unread_count") else ""
        last = _one_line(d.get("last_message"), 120)
        lines.append(f"{d.get('id')} {d.get('name')} {uname}{unread} — {last}")
    return "\n".join(lines) if lines else "(пусто)"


def list_result(data, structured_key, args, formatter):
    """Список: text — compact-строки (или JSON), structuredContent — полный JSON."""
    structured = {structured_key: data}
    if (args or {}).get("format") == "json":
        text = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        text = formatter(data)
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
    }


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
        "Если не задан — берётся env TG_AGENT_VISION / config, иначе auto=text (безопасно: без картинок).",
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
        "server": getattr(client, "server_name", SERVER_NAME),
        "version": __version__,
        "profile": getattr(client, "profile_info", {}),
        "vision": {
            "effective": profile,
            "source": source,
            "profiles": list(media_adapt.PROFILES),
        },
        "extractors": media_adapt.available_extractors(),
        "session": _embed_decision(client),
        "embed_images": {
            "enabled": _embed_images_enabled(),
            "note": "image-блоки в tool-result выключены по умолчанию (риск отравления сессии "
                    "у провайдеров без vision); включается env TG_AGENT_EMBED_IMAGES=1",
        },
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
    data = client.get(
        "/dialogs",
        {
            "limit": args.get("limit", 50),
            "q": args.get("q"),
            "include_archived": 1 if args.get("include_archived") else 0,
        },
    )
    return list_result(data, "dialogs", args, fmt_dialogs)


def t_history(client, args):
    data = client.get(
        "/history",
        {
            "peer": args["peer"],
            "limit": args.get("limit", 30),
            "before_id": args.get("before_id"),
            "thread_id": args.get("thread_id"),
            "include_archived": 1 if args.get("include_archived") else 0,
        },
    )
    return list_result(data, "messages", args, fmt_messages)


def t_search(client, args):
    data = client.get(
        "/search",
        {
            "q": args["q"],
            "peer": args.get("peer"),
            "limit": args.get("limit", 30),
            "media": args.get("media"),
            "from_user": args.get("from_user"),
            "min_date": args.get("min_date"),
            "max_date": args.get("max_date"),
            "include_archived": 1 if args.get("include_archived") else 0,
        },
    )
    return list_result(data, "messages", args, fmt_messages)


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
    data = client.get(
        "/log/recent",
        {"peer_id": args.get("peer_id"), "limit": args.get("limit", 30)},
    )
    return list_result(data, "messages", args, fmt_messages)


def t_log_search(client, args):
    data = client.get(
        "/log/search",
        {
            "q": args["q"],
            "peer_id": args.get("peer_id"),
            "limit": args.get("limit", 30),
        },
    )
    return list_result(data, "messages", args, fmt_messages)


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
        client.get("/message", {"peer": args["peer"], "id": args["msg_id"],
                                "include_archived": 1 if args.get("include_archived") else 0})
    )


def _download(client, peer, msg_id, timeout=300, include_archived=False):
    return client.get("/download", {"peer": peer, "id": msg_id,
                                    "include_archived": 1 if include_archived else 0},
                      timeout=timeout)


def t_download_media(client, args):
    return text_result(_download(client, args["peer"], args["msg_id"],
                                 include_archived=bool(args.get("include_archived"))))


def t_view_media(client, args):
    peer, msg_id = args["peer"], args["msg_id"]
    msg = client.get("/message", {"peer": peer, "id": msg_id, "include_archived": 1 if args.get("include_archived") else 0})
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
    dl = _download(client, peer, msg_id, timeout=600, include_archived=bool(args.get("include_archived")))
    path = dl.get("path")
    if not path:
        raise ToolError(f"download failed: {dl}")
    decision = _embed_decision(client)
    max_bytes = None
    if args.get("max_image_mb"):
        max_bytes = int(float(args["max_image_mb"]) * 1024 * 1024)
    content, artifacts = media_adapt.adapt(
        path,
        kind,
        meta=meta,
        vision=profile,
        frames=args.get("frames", 5),
        transcribe_audio=args.get("transcribe", True),
        ocr=args.get("ocr", True),
        image_max_bytes=max_bytes,
        embed_images=decision["embed"],
        no_read=decision["bad_provider"],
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
            "embed_images": decision["embed"],
            "embed_decision": decision,
            "artifacts": artifacts,
            "media": meta,
            "caption": msg.get("text", ""),
        },
    }


def t_transcribe(client, args):
    peer, msg_id = args["peer"], args["msg_id"]
    msg = client.get("/message", {"peer": peer, "id": msg_id, "include_archived": 1 if args.get("include_archived") else 0})
    meta = msg.get("media_meta") or {}
    kind = meta.get("kind") or msg.get("media") or ""
    if kind not in ("voice", "audio", "video", "gif", "video_note"):
        raise ToolError(
            f"tg_transcribe: сообщение {msg_id} — media={kind!r}, транскрибировать нечего. "
            "Для фото используй tg_view_media (vision=text даст OCR)."
        )
    dl = _download(client, peer, msg_id, timeout=600, include_archived=bool(args.get("include_archived")))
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
                "thread_id": args.get("thread_id"),
                "schedule_in_seconds": args.get("schedule_in_seconds"),
                "schedule_at": args.get("schedule_at"),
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
        "thread_id": args.get("thread_id"),
        "schedule_in_seconds": args.get("schedule_in_seconds"),
        "schedule_at": args.get("schedule_at"),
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


def t_inbox(client, args):
    data = client.get(
        "/inbox",
        {"limit": args.get("limit", 20), "per_chat": args.get("per_chat", 3)},
    )
    if (args or {}).get("format") == "json":
        return text_result(data, structured_key="dialogs")
    lines = []
    for d in data.get("dialogs", []):
        uname = f"@{d['username']}" if d.get("username") else ""
        lines.append(
            f"== {d.get('name')} {uname} ({d.get('unread_count')} new) id={d.get('id')}"
        )
        lines.append(fmt_messages(d.get("recent")))
    return {
        "content": [
            {
                "type": "text",
                "text": "\n".join(lines) if lines else "(нет непрочитанных)",
            }
        ],
        "structuredContent": data,
    }


def t_wait_event(client, args):
    timeout = float(args.get("timeout", 25))
    data = client.get(
        "/events",
        {"since": args.get("since", 0), "wait": timeout},
        timeout=timeout + 30,
    )
    evs = data.get("events", [])
    lines = []
    for e in evs:
        lines.append(
            f"[{e.get('seq')}] {e.get('type')} peer={e.get('peer_id')} "
            f"msg={e.get('msg_id')} from={e.get('sender_id')}: {_one_line(e.get('text'), 160)}"
            + (f" [{e['media']}]" if e.get("media") else "")
        )
    return {
        "content": [
            {
                "type": "text",
                "text": "\n".join(lines) if lines else "(нет новых событий)",
            }
        ],
        "structuredContent": data,
    }


def t_audit(client, args):
    return text_result(
        client.get("/audit", {"limit": args.get("limit", 50)}), structured_key="audit"
    )


def t_doctor(client, args):
    from . import doctor as doctor_mod

    info = {
        "static": doctor_mod.collect_static(cfg=read_cfg()),
        "mcp": {
            "server_name": getattr(client, "server_name", SERVER_NAME),
            "profile": getattr(client, "profile_info", {}),
            "opencode_registered": None,
        },
        "daemon": None,
    }
    # Локальная проверка: прописан ли этот MCP в opencode.json и путь живой?
    try:
        oc_path = Path.home() / ".config" / "opencode" / "opencode.json"
        oc = json.loads(oc_path.read_text()) if oc_path.exists() else {}
        servers = (oc.get("mcp") or {}).get("servers") or {}
        found = []
        for name, srv in servers.items():
            cmd = (srv or {}).get("command") or []
            joined = " ".join(str(c) for c in cmd)
            if "tg-mcp" in joined or "mcp_server" in joined:
                found.append(
                    {
                        "name": name,
                        "command": cmd,
                        "command_exists": bool(cmd) and Path(str(cmd[0])).exists(),
                    }
                )
        info["mcp"]["opencode_registered"] = bool(found)
        info["mcp"]["opencode_servers"] = found
    except Exception as e:  # noqa: BLE001
        info["mcp"]["opencode_registered"] = f"error: {e}"
    try:
        info["daemon"] = client.get("/doctor", timeout=15)
    except ToolError as e:
        info["daemon"] = {"available": False, "error": str(e)}
    return text_result(info)


def t_peer_info(client, args):
    return text_result(
        client.get(
            "/peer_info",
            {
                "peer": args["peer"],
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_pinned(client, args):
    data = client.get(
        "/pinned",
        {
            "peer": args["peer"],
            "limit": args.get("limit", 50),
            "include_archived": 1 if args.get("include_archived") else 0,
        },
    )
    return list_result(data, "messages", args, fmt_messages)


def t_topics(client, args):
    return text_result(
        client.get(
            "/topics",
            {
                "peer": args["peer"],
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        ),
        structured_key="topics",
    )


def t_save_draft(client, args):
    return text_result(
        client.post(
            "/draft",
            {
                "peer": args["peer"],
                "text": args["text"],
                "reply_to": args.get("reply_to"),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_get_draft(client, args):
    return text_result(
        client.get(
            "/draft",
            {
                "peer": args["peer"],
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_export_chat(client, args):
    return text_result(
        client.get(
            "/export",
            {
                "peer": args["peer"],
                "format": args.get("format", "md"),
                "limit": args.get("limit", 1000),
                "media": 1 if args.get("media") else 0,
                "max_media": args.get("max_media", 50),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
            timeout=900,
        )
    )


def t_prune_cache(client, args):
    max_mb = float(args.get("max_mb", 512))
    return text_result(
        {
            "before_mb": round(media_adapt.adapted_cache_bytes() / (1024 * 1024), 2),
            **media_adapt.prune_adapted(int(max_mb * 1024 * 1024)),
            "max_mb": max_mb,
        }
    )


def t_click_button(client, args):
    return text_result(
        client.post(
            "/click_button",
            {
                "peer": args["peer"],
                "msg_id": args["msg_id"],
                "index": args.get("index"),
                "row": args.get("row"),
                "col": args.get("col"),
                "text": args.get("text"),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


def t_bot_commands(client, args):
    return text_result(
        client.get(
            "/bot_commands",
            {"peer": args["peer"], "lang": args.get("lang")},
            timeout=60,
        )
    )


def t_bot_info(client, args):
    return text_result(
        client.get(
            "/bot_info", {"peer": args["peer"], "lang": args.get("lang")}, timeout=60
        )
    )


def t_open_webapp(client, args):
    return text_result(
        client.post(
            "/webapp_open",
            {
                "peer": args.get("peer"),
                "bot": args.get("bot"),
                "short_name": args.get("short_name"),
                "url": args.get("url"),
                "msg_id": args.get("msg_id"),
                "button_index": args.get("button_index"),
                "platform": args.get("platform"),
                "start_param": args.get("start_param"),
                "include_archived": 1 if args.get("include_archived") else 0,
            },
            timeout=120,
        )
    )


def t_view_profile_photo(client, args):
    peer = args["peer"]
    dl = client.get("/profile_photo", {"peer": peer}, timeout=300)
    profile, source = media_adapt.resolve_profile(args.get("vision"), read_cfg())
    decision = _embed_decision(client)
    content, artifacts = media_adapt.adapt(
        dl["path"], "photo", meta={"kind": "photo"}, vision=profile,
        embed_images=decision["embed"], no_read=decision["bad_provider"],
    )
    header = f"[tg_view_profile_photo peer={peer} vision={profile} ({source})]\n"
    if content and content[0].get("type") == "text":
        content[0] = {"type": "text", "text": header + content[0]["text"]}
    else:
        content.insert(0, {"type": "text", "text": header.rstrip()})
    return {
        "content": content,
        "structuredContent": {
            "path": dl["path"],
            "peer": dl.get("peer"),
            "vision": profile,
            "artifacts": artifacts,
        },
    }


def t_message_reactions(client, args):
    return text_result(
        client.get(
            "/reactions",
            {
                "peer": args["peer"],
                "id": args["msg_id"],
                "limit": args.get("limit", 100),
            },
            timeout=120,
        )
    )


def t_wait_for_message(client, args):
    timeout = float(args.get("timeout", 30))
    return text_result(
        client.get(
            "/wait_message",
            {
                "peer": args["peer"],
                "pattern": args.get("pattern"),
                "from_user": args.get("from_user"),
                "timeout": timeout,
            },
            timeout=timeout + 30,
        )
    )


def t_note_add(client, args):
    return text_result(
        client.post(
            "/notes",
            {
                "target": args["target"],
                "text": args["text"],
                "tags": args.get("tags"),
                "target_type": args.get("target_type"),
            },
        )
    )


def t_note_get(client, args):
    return text_result(
        client.get(
            "/notes",
            {
                "target": args.get("target"),
                "target_type": args.get("target_type"),
                "q": args.get("q"),
                "limit": args.get("limit", 50),
            },
        )
    )


def t_note_list(client, args):
    return text_result(
        client.get("/notes", {"q": args.get("q"), "limit": args.get("limit", 50)})
    )


def t_note_delete(client, args):
    return text_result(
        client.post(
            "/notes/delete",
            {
                "id": args.get("id"),
                "target": args.get("target"),
                "target_type": args.get("target_type"),
            },
        )
    )


def t_vote_poll(client, args):
    return text_result(
        client.post(
            "/poll_vote",
            {
                "peer": args["peer"],
                "msg_id": args["msg_id"],
                "option": args["option"],
                "include_archived": 1 if args.get("include_archived") else 0,
            },
        )
    )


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
        "run_opencode, driver/BotDriver, sleep_random, wait_for_message...). "
        "Top-level await ПОДДЕРЖИВАЕТСЯ: пиши просто `await client.send_message(...)` без asyncio-обёрток. "
        "Антиспам-паттерн для длинных бот-сценариев — ОДИН скрипт с driver: "
        "`d = driver(peer); r = await d.send_and_wait('/cmd', pattern='...', timeout=60); "
        "r = await d.click_and_wait(mid, text='Кнопка')` (timeout проставь на весь сценарий, напр. 1800) — "
        "вместо десятков tg_* вызовов и shell-поллинга. Внимание: импортированные модули из /tmp кэшируются "
        "процессом демона — после правки файла используй importlib.reload или уникальное имя модуля. "
        "МОЩНО И ОПАСНО: только доверенный код.",
        "inputSchema": S(
            {
                "code": {"type": "string"},
                "path": {"type": "string"},
                "timeout": {"type": "number", "default": 120},
            }
        ),
        "handler": t_script,
    },
    {
        "name": "tg_inbox",
        "annotations": READ,
        "description": "Дайджест входящих одним вызовом: непрочитанные диалоги + "
        "свежие сообщения по каждому. Дешевле, чем dialogs+history по чатам.",
        "inputSchema": S(
            {
                "limit": {"type": "integer", "default": 20},
                "per_chat": {"type": "integer", "default": 3},
                "format": format_prop(),
            }
        ),
        "handler": t_inbox,
    },
    {
        "name": "tg_wait_event",
        "annotations": READ,
        "description": "Подождать новых событий демона (long-poll, до timeout сек): "
        "new/edit/delete сообщений. since — seq из прошлого ответа "
        "(structuredContent.seq); без него — с начала буфера.",
        "inputSchema": S(
            {"since": {"type": "integer"}, "timeout": {"type": "number", "default": 25}}
        ),
        "handler": t_wait_event,
    },
    {
        "name": "tg_audit",
        "annotations": READ,
        "description": "Audit-лог действий агента в демоне: время, OpenCode sessionID, "
        "инструмент/путь, пир, HTTP-статус. Кто и что делал от твоего имени.",
        "inputSchema": S({"limit": {"type": "integer", "default": 50}}),
        "handler": t_audit,
    },
    {
        "name": "tg_doctor",
        "annotations": READ,
        "description": "Диагностика в одном вызове: демон/сессия/экстракторы/кэши, "
        "регистрация MCP в OpenCode, vision-профиль, подсказки починок.",
        "inputSchema": S({}),
        "handler": t_doctor,
    },
    {
        "name": "tg_peer_info",
        "annotations": READ,
        "description": "Полная карточка пира: тип, имя, username, статус/был онлайн, "
        "premium, verified, about (если Telegram отдаёт).",
        "inputSchema": S({"peer": peer_prop(), "include_archived": arch_prop()}),
        "handler": t_peer_info,
    },
    {
        "name": "tg_pinned_messages",
        "annotations": READ,
        "description": "Закреплённые сообщения чата/канала.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "limit": {"type": "integer", "default": 50},
                "format": format_prop(),
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_pinned,
    },
    {
        "name": "tg_topics",
        "annotations": READ,
        "description": "Топики форум-супергруппы: id + заголовок. id используется как "
        "thread_id в tg_send_text/tg_history.",
        "inputSchema": S({"peer": peer_prop(), "include_archived": arch_prop()}),
        "handler": t_topics,
    },
    {
        "name": "tg_save_draft",
        "annotations": WRITE,
        "description": "Сохранить черновик сообщения в чате (пустой текст — очистить).",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "text": {"type": "string"},
                "reply_to": {"type": "integer"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_save_draft,
    },
    {
        "name": "tg_get_draft",
        "annotations": READ,
        "description": "Текущий черновик в чате (текст + reply_to), пусто если нет.",
        "inputSchema": S({"peer": peer_prop(), "include_archived": arch_prop()}),
        "handler": t_get_draft,
    },
    {
        "name": "tg_export_chat",
        "annotations": READ,
        "description": "Экспорт истории чата в файл (md/json, хронологический порядок). "
        "Опционально скачивает медиа (max_media шт.) рядом. Возвращает путь и число сообщений.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "format": {"type": "string", "enum": ["md", "json"], "default": "md"},
                "limit": {"type": "integer", "default": 1000},
                "media": {"type": "boolean", "default": False},
                "max_media": {"type": "integer", "default": 50},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_export_chat,
    },
    {
        "name": "tg_prune_cache",
        "annotations": WRITE,
        "description": "Почистить кэш адаптированных медиа (кадры/превью/OCR-артефакты), "
        "оставив не больше max_mb самых свежих. Исходные скачанные файлы не трогает.",
        "inputSchema": S({"max_mb": {"type": "number", "default": 512}}),
        "handler": t_prune_cache,
    },
    {
        "name": "tg_click_button",
        "annotations": WRITE,
        "description": "Нажать кнопку в сообщении бота/канала. Кнопки видны в tg_message_info/tg_history "
        "(поле buttons: index, row/col, text, kind, style-цвет, data/url). "
        "kind=callback — реальный клик (ответ бота в message/alert/url); "
        "url/webview — вернёт action=open_url (webview — через tg_open_webapp); "
        "reply-клавиатура — отправит текст кнопки. Ищи кнопка по index, row+col или точному text.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "index": {"type": "integer", "description": "flat-индекс кнопки"},
                "row": {"type": "integer"},
                "col": {"type": "integer"},
                "text": {"type": "string", "description": "точный текст кнопки"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_click_button,
    },
    {
        "name": "tg_bot_commands",
        "annotations": READ,
        "description": "Команды бота: /command + описание (подмешивается из tg_bot_info, если доступно; "
        "сам TL-метод bot-only, поэтому fallback — скан истории). Полные описания и menu-button — "
        "в tg_bot_info. Отправляются обычным tg_send_text текстом '/команда аргументы'.",
        "inputSchema": S(
            {
                "peer": peer_prop("Бот: @username/id"),
                "lang": {"type": "string", "default": "en"},
            }
        ),
        "handler": t_bot_commands,
    },
    {
        "name": "tg_bot_info",
        "annotations": READ,
        "description": "Информация о боте: имя, описание, команды и menu-button "
        "(commands или webapp-miniapp с url/short_name, если есть).",
        "inputSchema": S(
            {
                "peer": peer_prop("Бот: @username/id"),
                "lang": {"type": "string", "default": "en"},
            }
        ),
        "handler": t_bot_info,
    },
    {
        "name": "tg_open_webapp",
        "annotations": WRITE,
        "description": "Открыть Mini App: возвращает аутентифицированный WebView URL и распарсенный "
        "initData (user/hash/auth_date/query_id/start_param). Режимы: "
        "{bot, short_name} | {bot, url} | {peer, msg_id, button_index} — кнопка-webview. "
        "UI приложения не рендерится: агент открывает URL или дёргает API приложения с initData.",
        "inputSchema": S(
            {
                "peer": peer_prop(
                    "Чат, от имени которого открывается (по умолчанию = бот)"
                ),
                "bot": peer_prop("Бот mini-app: @username/id"),
                "short_name": {
                    "type": "string",
                    "description": "short_name приложения, напр. из t.me/bot/app",
                },
                "url": {"type": "string", "description": "прямой https URL приложения"},
                "msg_id": {"type": "integer"},
                "button_index": {"type": "integer"},
                "platform": {"type": "string", "default": "android"},
                "start_param": {"type": "string"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_open_webapp,
    },
    {
        "name": "tg_view_profile_photo",
        "annotations": READ,
        "description": "Фото профиля пира глазами агента (vision-профиль как tg_view_media): "
        "image — картинкой, text — OCR+метаданные.",
        "inputSchema": S({"peer": peer_prop(), "vision": vision_prop()}),
        "handler": t_view_profile_photo,
    },
    {
        "name": "tg_message_reactions",
        "annotations": READ,
        "description": "Кто и как отреагировал на сообщение: counts по эмодзи + who (user_id, эмодзи, дата).",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "limit": {"type": "integer", "default": 100},
            }
        ),
        "handler": t_message_reactions,
    },
    {
        "name": "tg_vote_poll",
        "annotations": WRITE,
        "description": "Проголосовать в опросе (option — индекс варианта с 0). Возвращает опрос с обновлёнными счётчиками.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "msg_id": {"type": "integer"},
                "option": {"type": "integer"},
                "include_archived": arch_prop(),
            }
        ),
        "handler": t_vote_poll,
    },
    {
        "name": "tg_wait_for_message",
        "annotations": READ,
        "description": "Подождать следующее сообщение в чате (new или edit), подходящее под "
        "pattern (regex) / from_user. Один вызов вместо поллинга истории: "
        "вернёт {found,event,msg} или {found:false} по таймауту. "
        "Свои отправленные сообщения могут не эхоиться в ту же сессию.",
        "inputSchema": S(
            {
                "peer": peer_prop(),
                "pattern": {"type": "string", "description": "regex по тексту"},
                "from_user": peer_prop("Только от этого отправителя"),
                "timeout": {"type": "number", "default": 30},
            }
        ),
        "handler": t_wait_for_message,
    },
    {
        "name": "tg_note_add",
        "annotations": WRITE,
        "description": "Добавить заметку: к человеку/боту/каналу/группе (target=@username|id|алиас|me) "
        "или к произвольной строке (напр. 'проект-x'). Заметки видны в tg_peer_info "
        "и через tg_note_get — сохраняй контекст между сессиями.",
        "inputSchema": S(
            {
                "target": {"type": "string"},
                "text": {"type": "string"},
                "tags": {"type": "array", "items": {"type": "string"}},
                "target_type": {
                    "type": "string",
                    "description": "peer (по умолчанию, резолвится) или произвольный тип",
                },
            }
        ),
        "handler": t_note_add,
    },
    {
        "name": "tg_note_get",
        "annotations": READ,
        "description": "Заметки по цели (target резолвится как в tg_note_add); без target — последние по фильтру q.",
        "inputSchema": S(
            {
                "target": {"type": "string"},
                "target_type": {"type": "string"},
                "q": {"type": "string", "description": "поиск по тексту/цели"},
                "limit": {"type": "integer", "default": 50},
            }
        ),
        "handler": t_note_get,
    },
    {
        "name": "tg_note_list",
        "annotations": READ,
        "description": "Список заметок (с необязательным поиском q по тексту и целям).",
        "inputSchema": S(
            {"q": {"type": "string"}, "limit": {"type": "integer", "default": 50}}
        ),
        "handler": t_note_list,
    },
    {
        "name": "tg_note_delete",
        "annotations": DESTRUCTIVE,
        "description": "Удалить заметку по id или все заметки цели (target).",
        "inputSchema": S(
            {
                "id": {"type": "integer"},
                "target": {"type": "string"},
                "target_type": {"type": "string"},
            }
        ),
        "handler": t_note_delete,
    },
]

# Дополнительные параметры схем (v0.3): compact-формат, топики, отложенная отправка.
_SCHEDULE_PROPS = {
    "schedule_in_seconds": {
        "type": "number",
        "description": "Отправить через N секунд (отложенная отправка Telegram)",
    },
    "schedule_at": {
        "type": "string",
        "description": "Отправить в ISO-дату/время (напр. 2026-12-16T10:00:00+03:00)",
    },
    "thread_id": {
        "type": "integer",
        "description": "Топик форум-группы (из tg_topics)",
    },
}
for _t in TOOLS:
    _extra = {}
    if _t["name"] in (
        "tg_history",
        "tg_search",
        "tg_dialogs",
        "tg_log_recent",
        "tg_log_search",
    ):
        _extra["format"] = format_prop()
    if _t["name"] == "tg_history":
        _extra["thread_id"] = _SCHEDULE_PROPS["thread_id"]
    if _t["name"] == "tg_search":
        _extra.update(
            {
                "media": {
                    "type": "string",
                    "enum": [
                        "photos",
                        "videos",
                        "voice",
                        "documents",
                        "audio",
                        "links",
                        "gifs",
                        "pinned",
                    ],
                    "description": "Фильтр по типу медиа",
                },
                "from_user": peer_prop("Только сообщения этого отправителя"),
                "min_date": {
                    "type": "string",
                    "description": "ISO-дата снизу (включительно)",
                },
                "max_date": {
                    "type": "string",
                    "description": "ISO-дата сверху (включительно)",
                },
            }
        )
    if _t["name"] in ("tg_send_text", "tg_send_file"):
        _extra.update(_SCHEDULE_PROPS)
    if _t["name"] in ("tg_view_media", "tg_download_media", "tg_transcribe", "tg_message_info"):
        _extra["include_archived"] = arch_prop()
    if _t["name"] == "tg_view_media":
        _extra["max_image_mb"] = {
            "type": "number",
            "description": "Бюджет файла одной картинки в MB (по умолчанию ~0.7; env TG_IMAGE_MAX_BYTES). "
                           "Меньше — быстрее и безопаснее для провайдеров, которые вешают на больших image-блоках.",
        }
    if _extra:
        _t["inputSchema"]["properties"].update(_extra)

# Явные required: агенту видно сразу, сервер валидирует до хэндлера (без голых KeyError).
_REQUIRED = {
    "tg_resolve_peer": ["peer"],
    "tg_history": ["peer"],
    "tg_search": ["q"],
    "tg_participants": ["peer"],
    "tg_message_info": ["peer", "msg_id"],
    "tg_view_media": ["peer", "msg_id"],
    "tg_download_media": ["peer", "msg_id"],
    "tg_transcribe": ["peer", "msg_id"],
    "tg_send_text": ["peer", "text"],
    "tg_send_file": ["peer", "path"],
    "tg_send_sticker": ["peer", "sticker"],
    "tg_send_gif": ["peer", "gif"],
    "tg_send_poll": ["peer", "question", "options"],
    "tg_forward": ["from_peer", "to_peer", "ids"],
    "tg_react": ["peer", "msg_id"],
    "tg_edit_message": ["peer", "msg_id", "text"],
    "tg_delete_messages": ["peer", "ids"],
    "tg_pin_message": ["peer", "msg_id"],
    "tg_mark_read": ["peer"],
    "tg_typing": ["peer"],
    "tg_click_button": ["peer", "msg_id"],
    "tg_bot_commands": ["peer"],
    "tg_bot_info": ["peer"],
    "tg_topics": ["peer"],
    "tg_pinned_messages": ["peer"],
    "tg_peer_info": ["peer"],
    "tg_save_draft": ["peer", "text"],
    "tg_get_draft": ["peer"],
    "tg_export_chat": ["peer"],
    "tg_view_profile_photo": ["peer"],
    "tg_message_reactions": ["peer", "msg_id"],
    "tg_vote_poll": ["peer", "msg_id", "option"],
    "tg_wait_for_message": ["peer"],
    "tg_note_add": ["target", "text"],
}
for _t in TOOLS:
    if _t["name"] in _REQUIRED:
        _t["inputSchema"]["required"] = _REQUIRED[_t["name"]]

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
        "tg_delete_messages с revoke=true удаляет и у собеседника. "
        "Ждать сообщения — tg_wait_event (long-poll), входящие одним вызовом — tg_inbox. "
        "Боты: сначала tg_bot_info (команды с настоящими описаниями + menu-button) и tg_bot_commands; "
        "кнопки видны в поле buttons у tg_message_info и прямо в compact-строках tg_history "
        "(тексты кнопок) — нажимай tg_click_button по text именно так, index не обязателен. "
        "Последовательности действий с ботами делай ОДНИМ tg_script с top-level await и driver "
        "(send_and_wait/click_and_wait/wait_reply, паузы уже внутри), а не десятками отдельных "
        "вызовов и shell-поллингом sleep/cat. Контекст о людях/ботах/чатах сохраняй заметками tg_note_add. "
        "Image-блоки НЕ встраиваются по умолчанию (embed_images=off): отдаётся локальный путь — "
        "открывай его инструментом read (OpenCode прикрепит фото только если модель поддерживает vision); "
        "auto-профиль = text без картинок. Включение embed: env TG_AGENT_EMBED_IMAGES=1 — только для "
        "провайдеров с поддержкой image в tool-result, иначе сессия умирает навсегда (как qwen/NVIDIA); "
        "для провайдеров из denylist (nvidia) сервер отключает embed сам и запрещает read картинки. "
        "если хост завис на картинке — повтори вызов с vision=text."
        + (
            " ВНИМАНИЕ: этот сервер в read-only/урезанном профиле "
            "(TG_AGENT_READONLY/TG_AGENT_DISABLE_TOOLS) — записывающих инструментов может не быть."
            if _env_truthy("TG_AGENT_READONLY")
            or os.environ.get("TG_AGENT_DISABLE_TOOLS")
            else ""
        )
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


ARG_ALIASES = {
    "peer_id": "peer",
    "chat_id": "peer",
    "chat": "peer",
    "query": "q",
    "search": "q",
    "text_query": "q",
    "message_id": "msg_id",
}


def _normalize_args(args):
    """Принять интуитивные алиасы имён параметров (peer_id/query/message_id...)."""
    out = dict(args or {})
    for alias, canon in ARG_ALIASES.items():
        if canon not in out and alias in out:
            out[canon] = out[alias]
    return out


def _missing_required(tool, args):
    required = tool["inputSchema"].get("required") or []
    return [k for k in required if args.get(k) is None or args.get(k) == ""]


_BAD_IMAGE_PROVIDERS = {"nvidia"}  # image в tool-result абортит шаг и отравляет сессию
_session_model_cache: dict = {}


def _parse_session_model(payload):
    """(providerID, model_id) из ответа GET /api/session/{id} -> {"data": {"model": {...}}}."""
    data = payload.get("data") if isinstance(payload, dict) else None
    model = (data or {}).get("model") or {}
    if not isinstance(model, dict):
        return None, None
    return model.get("providerID"), model.get("id")


def _session_provider(session_id):
    """Модель сессии через локальный OpenCode API (кэш 120с). None при любой ошибке."""
    if not session_id:
        return None, None
    now = time.time()
    hit = _session_model_cache.get(session_id)
    if hit and now - hit[2] < 120:
        return hit[0], hit[1]
    result = (None, None)
    exe = shutil.which("opencode") or str(Path.home() / ".opencode" / "bin" / "opencode")
    try:
        r = subprocess.run([exe, "api", "get", f"/api/session/{session_id}"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout:
            result = _parse_session_model(json.loads(r.stdout))
    except Exception:
        result = (None, None)
    _session_model_cache[session_id] = (result[0], result[1], now)
    return result


def _embed_decision(client):
    """Embed image-блоков разрешён только при env=1 И провайдер не в denylist."""
    provider, model_id = _session_provider(getattr(client, "session_id", None))
    bad = provider in _BAD_IMAGE_PROVIDERS if provider else False
    return {
        "embed": bool(_embed_images_enabled() and not bad),
        "bad_provider": bad,
        "provider": provider,
        "model": model_id,
        "env_on": _embed_images_enabled(),
    }


def _embed_images_enabled():
    """Встраивать ли image-блоки в tool-result. Дефолт ВЫКЛ: провайдеры без vision
    в tool-сообщениях (NVIDIA/qwen) абортят шаг, и картинка в истории отравляет
    сессию навсегда. Включается env TG_AGENT_EMBED_IMAGES=1 осознанно."""
    return _env_truthy("TG_AGENT_EMBED_IMAGES")


def _env_truthy(name):
    return str(os.environ.get(name, "")).lower() in ("1", "true", "yes", "on")


class Server:
    def __init__(
        self, client=None, *, readonly=None, disable_patterns=None, server_name=None
    ):
        self.client = client or DaemonClient()
        self.name = server_name or os.environ.get("TG_AGENT_SERVER_NAME") or SERVER_NAME
        if readonly is None:
            readonly = _env_truthy("TG_AGENT_READONLY")
        if disable_patterns is None:
            raw = os.environ.get("TG_AGENT_DISABLE_TOOLS", "")
            disable_patterns = [p.strip() for p in raw.split(",") if p.strip()]
        self.readonly = bool(readonly)
        self.disable_patterns = list(disable_patterns or [])

        def _allowed(t):
            if self.readonly and not t["annotations"].get("readOnlyHint"):
                return False
            return not any(
                fnmatch.fnmatch(t["name"], pat) for pat in self.disable_patterns
            )

        self.tools = [t for t in TOOLS if _allowed(t)]
        self.tools_by_name = {t["name"]: t for t in self.tools}
        self.client.server_name = self.name
        self.client.profile_info = {
            "server_name": self.name,
            "readonly": self.readonly,
            "disable_patterns": self.disable_patterns,
            "active_tools": len(self.tools),
            "total_tools": len(TOOLS),
        }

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
                        "serverInfo": {"name": self.name, "version": __version__},
                        "instructions": instructions_text(),
                    }
                )
            if method.startswith("notifications/"):
                return None
            if method == "ping":
                return ok({})
            if method == "tools/list":
                return ok({"tools": [public_tool(t) for t in self.tools]})
            if method == "tools/call":
                name = params.get("name", "")
                args = params.get("arguments") or {}
                meta = params.get("_meta") or {}
                if meta.get("ai.opencode/sessionID"):
                    self.client.session_id = meta["ai.opencode/sessionID"]
                tool = self.tools_by_name.get(name)
                if tool is None:
                    known = name in TOOLS_BY_NAME
                    text = (
                        f"tool {name} disabled by profile "
                        f"(TG_AGENT_READONLY/TG_AGENT_DISABLE_TOOLS)"
                        if known
                        else f"unknown tool {name}"
                    )
                    return ok(
                        {
                            "content": [{"type": "text", "text": text}],
                            "isError": True,
                        }
                    )
                args = _normalize_args(args)
                missing = _missing_required(tool, args)
                if missing:
                    props = list((tool["inputSchema"].get("properties") or {}).keys())
                    return ok(
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"missing required parameters: {missing}. "
                                    f"Tool {name} expects: {props}. "
                                    f"Aliases ok: peer_id->peer, chat_id->peer, query->q, message_id->msg_id.",
                                }
                            ],
                            "isError": True,
                        }
                    )
                try:
                    return ok(tool["handler"](self.client, args))
                except KeyError as e:
                    props = list((tool["inputSchema"].get("properties") or {}).keys())
                    return ok(
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"missing parameter {e}. Tool {name} expects: {props}.",
                                }
                            ],
                            "isError": True,
                        }
                    )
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
        log(f"{self.name} mcp v{__version__} tools={len(self.tools)}/{len(TOOLS)}")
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

    def serve_http(self, host: str, port: int):
        """Streamable-HTTP-подобный транспорт: POST /mcp (JSON-RPC), GET /healthz.

        Stateless: Mcp-Session-Id выдаётся на initialize и дальше не требуется
        (клиенты OpenCode remote это принимают). Auth — env TG_MCP_TOKEN (Bearer),
        если задан. Слушай только loopback, если не понимаешь последствий.
        """
        import hmac as _hmac
        import uuid as _uuid
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        server = self
        mcp_token = os.environ.get("TG_MCP_TOKEN", "")

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                log("http:", fmt % args)

            def _send(self, code, obj=None, extra_headers=None):
                body = (
                    b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode()
                )
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                if self.path == "/healthz":
                    self._send(
                        200,
                        {"ok": True, "server": server.name, "tools": len(server.tools)},
                    )
                elif self.path == "/mcp":
                    self._send(405, {"error": "POST /mcp only (stateless mode)"})
                else:
                    self._send(404, {"error": "not found"})

            def do_DELETE(self):
                self._send(200, {})

            def do_POST(self):
                if self.path != "/mcp":
                    return self._send(404, {"error": "not found"})
                if mcp_token:
                    auth = self.headers.get("Authorization", "")
                    if not auth.startswith("Bearer ") or not _hmac.compare_digest(
                        auth[7:], mcp_token
                    ):
                        return self._send(401, {"error": "unauthorized"})
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    req = json.loads(raw.decode() or "{}")
                except ValueError:
                    return self._send(400, {"error": "bad json"})
                resp = server.handle(req)
                headers = {}
                if req.get("method") == "initialize":
                    headers["Mcp-Session-Id"] = str(_uuid.uuid4())
                if resp is None:
                    return self._send(202, None, headers)
                return self._send(200, resp, headers)

        httpd = ThreadingHTTPServer((host, port), Handler)
        log(
            f"{self.name} http listening on http://{host}:{port}/mcp "
            f"(tools={len(self.tools)}/{len(TOOLS)}, auth={'on' if mcp_token else 'off'})"
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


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
        help="список инструментов JSON в stdout и выход (с учётом readonly/disable-фильтров)",
    )
    ap.add_argument(
        "--http",
        metavar="HOST:PORT",
        default=None,
        help="HTTP-транспорт вместо stdio, напр. --http 127.0.0.1:8788 (auth: TG_MCP_TOKEN)",
    )
    args = ap.parse_args()
    server = Server()
    if args.list_tools:
        print(
            json.dumps(
                [public_tool(t) for t in server.tools], ensure_ascii=False, indent=2
            )
        )
        return
    if args.http:
        host, _, port = args.http.rpartition(":")
        server.serve_http(host or "127.0.0.1", int(port or "8788"))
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
