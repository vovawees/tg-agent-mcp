#!/usr/bin/env python3
"""tg — CLI к демону tg-agent (localhost API). Запуск через bin/tg (берёт .venv)."""

import json
import sys
import urllib.request
import urllib.error
from pathlib import Path

import click

CONFIG_PATH = Path.home() / ".config" / "tg-agent" / "config.json"
CTX = dict(ignore_unknown_options=True)


def cfg():
    c = json.loads(CONFIG_PATH.read_text())
    return c["port"], c["token"]


def req(method, path, body=None, params=None, timeout=60):
    port, token = cfg()
    url = f"http://127.0.0.1:{port}{path}"
    if params:
        from urllib.parse import urlencode

        url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        payload = e.read().decode()
        try:
            payload = json.loads(payload)
        except Exception:
            pass
        return e.code, payload
    except urllib.error.URLError as e:
        print(
            f"cannot reach tg-agent daemon on 127.0.0.1:{port} — is tgd running? ({e.reason})",
            file=sys.stderr,
        )
        sys.exit(2)


def out(obj, as_json):
    if as_json:
        click.echo(json.dumps(obj, ensure_ascii=False, indent=2))
        return
    if isinstance(obj, list):
        for item in obj:
            print_item(item)
    else:
        print_item(obj)


def print_item(o):
    if not isinstance(o, dict):
        print(o)
        return
    if "text" in o and "id" in o:  # message
        who = o.get("sender_name") or o.get("sender_id") or "?"
        mark = "→" if o.get("out") else "←"
        media = f" [{o['media']}]" if o.get("media") else ""
        print(
            f"[{o.get('date', '')[:19]}] {mark} {who}: {o.get('text', '')}{media}  (id={o['id']})"
        )
    else:
        print(json.dumps(o, ensure_ascii=False))


@click.group(context_settings=CTX)
@click.option("--json", "as_json", is_flag=True, help="Сырой JSON")
@click.pass_context
def cli(ctx, as_json):
    ctx.ensure_object(dict)
    ctx.obj["json"] = as_json


@cli.command(context_settings=CTX)
@click.pass_context
def me(ctx):
    """Кто я (авторизованный аккаунт)."""
    s, r = req("GET", "/me")
    out(r, ctx.obj["json"])


@cli.command(name="dialogs", context_settings=CTX)
@click.option("-n", "--limit", default=50)
@click.option("-q", "--query", "q", default=None, help="Фильтр по имени/username")
@click.option("--include-archived", is_flag=True, help="Показать и архивные чаты")
@click.pass_context
def dialogs_cmd(ctx, limit, q, include_archived):
    """Список чатов (архив скрыт по умолчанию)."""
    s, r = req(
        "GET",
        "/dialogs",
        params={"limit": limit, "q": q, "include_archived": int(include_archived)},
    )
    if ctx.obj["json"]:
        out(r, True)
    elif isinstance(r, list):
        for d in r:
            uname = f"@{d['username']}" if d.get("username") else ""
            unread = f" ({d['unread_count']} new)" if d.get("unread_count") else ""
            print(f"{d['id']:>14}  {d['name']} {uname}{unread}")
    else:
        print(r)


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("-n", "--limit", default=30)
@click.option(
    "--before", type=int, default=None, help="id сообщения, до которого читать"
)
@click.option(
    "--thread", "thread_id", type=int, default=None, help="Топик форум-группы"
)
@click.option("--include-archived", is_flag=True)
@click.pass_context
def read(ctx, peer, limit, before, thread_id, include_archived):
    """История сообщений чата."""
    s, r = req(
        "GET",
        "/history",
        params={
            "peer": peer,
            "limit": limit,
            "before_id": before,
            "thread_id": thread_id,
            "include_archived": int(include_archived),
        },
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("query")
@click.option("--peer", default=None)
@click.option("-n", "--limit", default=30)
@click.option(
    "--media",
    default=None,
    help="photos|videos|voice|documents|audio|links|gifs|pinned",
)
@click.option("--from", "from_user", default=None, help="Только от этого отправителя")
@click.option("--min-date", default=None, help="ISO-дата снизу")
@click.option("--max-date", default=None, help="ISO-дата сверху")
@click.option("--include-archived", is_flag=True)
@click.pass_context
def search(
    ctx, query, peer, limit, media, from_user, min_date, max_date, include_archived
):
    """Поиск сообщений по тексту."""
    s, r = req(
        "GET",
        "/search",
        params={
            "q": query,
            "peer": peer,
            "limit": limit,
            "media": media,
            "from_user": from_user,
            "min_date": min_date,
            "max_date": max_date,
            "include_archived": int(include_archived),
        },
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("text", nargs=-1, required=True)
@click.option("--reply-to", type=int, default=None)
@click.option("--silent", is_flag=True)
@click.option(
    "--md", "parse_mode", flag_value="md", default=None, help="Markdown-разметка"
)
@click.option("--thread", "thread_id", type=int, default=None)
@click.option(
    "--schedule-in",
    "schedule_in_seconds",
    type=float,
    default=None,
    help="Отправить через N секунд",
)
@click.option("--schedule-at", default=None, help="Отправить в ISO-дату/время")
@click.option("--include-archived", is_flag=True)
@click.pass_context
def send(
    ctx,
    peer,
    text,
    reply_to,
    silent,
    parse_mode,
    thread_id,
    schedule_in_seconds,
    schedule_at,
    include_archived,
):
    """Отправить текст."""
    s, r = req(
        "POST",
        "/send",
        {
            "peer": peer,
            "text": " ".join(text),
            "reply_to": reply_to,
            "thread_id": thread_id,
            "schedule_in_seconds": schedule_in_seconds,
            "schedule_at": schedule_at,
            "silent": silent,
            "parse_mode": parse_mode,
            "include_archived": int(include_archived),
        },
    )
    out(r, ctx.obj["json"])


@cli.command(name="send-file", context_settings=CTX)
@click.argument("peer")
@click.argument("path", type=click.Path(exists=True))
@click.option("-c", "--caption", default=None)
@click.option("--voice", is_flag=True, help="Отправить как голосовое")
@click.option("--video-note", is_flag=True, help="Видеосообщение (кружок)")
@click.option("--doc", "force_document", is_flag=True, help="Как документ, без сжатия")
@click.option("--streaming", is_flag=True, help="Видео/GIF со стримингом")
@click.option("--reply-to", type=int, default=None)
@click.option("--thread", "thread_id", type=int, default=None)
@click.option("--schedule-in", "schedule_in_seconds", type=float, default=None)
@click.option("--schedule-at", default=None)
@click.option("--silent", is_flag=True)
@click.option("--include-archived", is_flag=True)
@click.pass_context
def send_file(
    ctx,
    peer,
    path,
    caption,
    voice,
    video_note,
    force_document,
    streaming,
    reply_to,
    thread_id,
    schedule_in_seconds,
    schedule_at,
    silent,
    include_archived,
):
    """Отправить файл/фото/видео."""
    s, r = req(
        "POST",
        "/send_file",
        {
            "peer": peer,
            "path": str(Path(path).resolve()),
            "caption": caption,
            "voice": voice,
            "video_note": video_note,
            "force_document": force_document,
            "supports_streaming": streaming or None,
            "reply_to": reply_to,
            "thread_id": thread_id,
            "schedule_in_seconds": schedule_in_seconds,
            "schedule_at": schedule_at,
            "silent": silent,
            "include_archived": int(include_archived),
        },
    )
    out(r, ctx.obj["json"])


@cli.command(name="recents", context_settings=CTX)
@click.argument("kind", type=click.Choice(["stickers", "gifs", "emoji"]))
@click.pass_context
def recents(ctx, kind):
    """Последние стикеры/гифки/эмодзи из аккаунта."""
    s, r = req("GET", f"/recent_{kind}")
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("sticker", help="recent:N | путь к файлу | id документа")
@click.pass_context
def sticker(ctx, peer, sticker):
    """Отправить стикер."""
    s, r = req("POST", "/send_sticker", {"peer": peer, "sticker": sticker})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("gif", help="recent:N | путь к файлу | id документа")
@click.pass_context
def gif(ctx, peer, gif):
    """Отправить GIF."""
    s, r = req("POST", "/send_gif", {"peer": peer, "gif": gif})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.argument("emoji", default="👍")
@click.pass_context
def react(ctx, peer, msg_id, emoji):
    """Поставить реакцию."""
    s, r = req("POST", "/react", {"peer": peer, "msg_id": msg_id, "emoji": emoji})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("from_peer")
@click.argument("to_peer")
@click.argument("ids", nargs=-1, required=True, type=int)
@click.pass_context
def forward(ctx, from_peer, to_peer, ids):
    """Переслать сообщения."""
    s, r = req(
        "POST",
        "/forward",
        {"from_peer": from_peer, "to_peer": to_peer, "ids": list(ids)},
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.pass_context
def download(ctx, peer, msg_id):
    """Скачать медиа из сообщения."""
    s, r = req("GET", "/download", params={"peer": peer, "id": msg_id})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.pass_context
def contacts(ctx):
    """Контакты."""
    s, r = req("GET", "/contacts")
    if ctx.obj["json"]:
        out(r, True)
    elif isinstance(r, list):
        for c in r:
            print(
                f"{c['id']:>14}  {c['name']}"
                + (f"  @{c['username']}" if c.get("username") else "")
            )


@cli.command(name="aliases", context_settings=CTX)
@click.pass_context
def aliases_cmd(ctx):
    """Псевдонимы пиров (~/.config/tg-agent/aliases.json), напр. «кофе» -> 123456789."""
    p = Path.home() / ".config" / "tg-agent" / "aliases.json"
    try:
        data = json.loads(p.read_text())
    except FileNotFoundError:
        data = {}
    for k, v in data.items():
        print(f"{k} -> {v}")


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("-n", "--limit", default=200)
@click.pass_context
def participants(ctx, peer, limit):
    """Участники чата/канала."""
    s, r = req("GET", "/participants", params={"peer": peer, "limit": limit})
    out(r, ctx.obj["json"])


@cli.command(name="log-recent", context_settings=CTX)
@click.option("-n", "--limit", default=30)
@click.option("--peer-id", type=int, default=None)
@click.pass_context
def log_recent(ctx, limit, peer_id):
    """Последние сообщения из локального лога демона."""
    s, r = req("GET", "/log/recent", params={"limit": limit, "peer_id": peer_id})
    out(r, ctx.obj["json"])


@cli.command(name="log-search", context_settings=CTX)
@click.argument("query")
@click.option("-n", "--limit", default=30)
@click.option("--peer-id", type=int, default=None)
@click.pass_context
def log_search(ctx, query, limit, peer_id):
    """Поиск по локальному логу."""
    s, r = req(
        "GET", "/log/search", params={"q": query, "limit": limit, "peer_id": peer_id}
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.pass_context
def capabilities(ctx):
    """Vision-профили, экстракторы (ffmpeg/tesseract/whisper), статус демона."""
    s, r = req("GET", "/capabilities")
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.pass_context
def resolve(ctx, peer):
    """Резолв peer (id/@username/алиас/me) в сущность с peer_id."""
    s, r = req("GET", "/resolve", params={"peer": peer})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.pass_context
def info(ctx, peer, msg_id):
    """Подробно о сообщении и его медиа (media_meta) без скачивания."""
    s, r = req("GET", "/message", params={"peer": peer, "id": msg_id})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.option(
    "--vision",
    type=click.Choice(["text", "image", "video"]),
    default=None,
    help="Профиль агента (по умолчанию env/config/auto=image)",
)
@click.option("-n", "--frames", type=int, default=5, help="Кадров из видео")
@click.pass_context
def view(ctx, peer, msg_id, vision, frames):
    """Посмотреть медиа по vision-профилю: text=OCR/транскрипт, image=кадры, video=путь+постер."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tg_agent import media_adapt
    from tg_agent.mcp_server import read_cfg

    s, msg = req("GET", "/message", params={"peer": peer, "id": msg_id})
    meta = (msg or {}).get("media_meta") or {}
    kind = meta.get("kind") or (msg or {}).get("media")
    if not kind:
        out(msg, ctx.obj["json"])
        return
    s, dl = req("GET", "/download", params={"peer": peer, "id": msg_id}, timeout=600)
    profile, source = media_adapt.resolve_profile(vision, read_cfg())
    content, artifacts = media_adapt.adapt(
        dl["path"], kind, meta=meta, vision=profile, frames=frames
    )
    print(f"kind={kind} vision={profile} ({source}) file={dl['path']}")
    for b in content:
        if b.get("type") == "text":
            click.echo(b["text"])
        else:
            click.echo(
                f"[{b.get('type')}-блок {b.get('mimeType', '')} — в CLI не рендерится, "
                f"артефакты: {', '.join(artifacts)}]"
            )
    if ctx.obj["json"]:
        click.echo(
            json.dumps(
                {"kind": kind, "vision": profile, "artifacts": artifacts},
                ensure_ascii=False,
            )
        )


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.option("--model", default="base")
@click.option("--language", default=None)
@click.pass_context
def transcribe(ctx, peer, msg_id, model, language):
    """Локальная транскрипция голос/аудио/видео (faster-whisper или whisper CLI)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tg_agent import media_adapt

    s, dl = req("GET", "/download", params={"peer": peer, "id": msg_id}, timeout=600)
    try:
        r = media_adapt.transcribe(dl["path"], model=model, language=language)
    except media_adapt.MediaAdaptError as e:
        click.echo(f"error: {e}", err=True)
        sys.exit(1)
    out({**r, "path": dl["path"]}, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.argument("text", nargs=-1, required=True)
@click.option("--md", "parse_mode", flag_value="md", default=None)
@click.option("--html", "parse_mode", flag_value="html", default=None)
@click.pass_context
def edit(ctx, peer, msg_id, text, parse_mode):
    """Изменить своё сообщение."""
    s, r = req(
        "POST",
        "/edit",
        {
            "peer": peer,
            "msg_id": msg_id,
            "text": " ".join(text),
            "parse_mode": parse_mode or "",
        },
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("ids", nargs=-1, required=True, type=int)
@click.option("--no-revoke", is_flag=True, help="Удалить только у себя")
@click.pass_context
def delete(ctx, peer, ids, no_revoke):
    """Удалить сообщения (по умолчанию и у собеседника)."""
    s, r = req(
        "POST", "/delete", {"peer": peer, "ids": list(ids), "revoke": not no_revoke}
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.option("--unpin", is_flag=True)
@click.option("--notify", is_flag=True)
@click.pass_context
def pin(ctx, peer, msg_id, unpin, notify):
    """Закрепить/открепить сообщение."""
    s, r = req(
        "POST",
        "/pin",
        {"peer": peer, "msg_id": msg_id, "pin": not unpin, "notify": notify},
    )
    out(r, ctx.obj["json"])


@cli.command(name="mark-read", context_settings=CTX)
@click.argument("peer")
@click.option("--max-id", "max_id", type=int, default=None)
@click.pass_context
def mark_read(ctx, peer, max_id):
    """Отметить чат прочитанным."""
    s, r = req("POST", "/read", {"peer": peer, "max_id": max_id})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("--action", default="typing")
@click.option("--seconds", type=float, default=0.0)
@click.pass_context
def typing(ctx, peer, action, seconds):
    """Показать статус набора."""
    s, r = req("POST", "/typing", {"peer": peer, "action": action, "seconds": seconds})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("question")
@click.argument("options", nargs=-1, required=True)
@click.option("--multiple", is_flag=True)
@click.option("--quiz", is_flag=True)
@click.option(
    "--correct",
    "correct_option",
    type=int,
    default=None,
    help="Индекс верного ответа (0-based, для --quiz)",
)
@click.pass_context
def poll(ctx, peer, question, options, multiple, quiz, correct_option):
    """Создать опрос: tg poll <peer> "Вопрос?" Вариант1 Вариант2 ..."""
    s, r = req(
        "POST",
        "/send_poll",
        {
            "peer": peer,
            "question": question,
            "options": list(options),
            "multiple": multiple,
            "quiz": quiz,
            "correct_option": correct_option,
        },
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.pass_context
def doctor(ctx):
    """Диагностика: демон, сессия, экстракторы, кэши, подсказки."""
    s, r = req("GET", "/doctor")
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.option("-n", "--limit", default=20)
@click.option("--per-chat", default=3)
@click.pass_context
def inbox(ctx, limit, per_chat):
    """Дайджест входящих: непрочитанные диалоги + свежие сообщения."""
    s, r = req("GET", "/inbox", params={"limit": limit, "per_chat": per_chat})
    if ctx.obj["json"]:
        out(r, True)
        return
    for d in (r or {}).get("dialogs", []):
        uname = f"@{d['username']}" if d.get("username") else ""
        print(f"== {d['name']} {uname} ({d['unread_count']} new) id={d['id']}")
        out(d.get("recent") or [], False)


@cli.command(context_settings=CTX)
@click.option("--since", type=int, default=0)
@click.option(
    "--timeout", type=float, default=25.0, help="Ждать до N секунд (0 — сразу)"
)
@click.pass_context
def wait(ctx, since, timeout):
    """Ждать новые события демона (new/edit/delete). --since — seq из прошлого вывода."""
    while True:
        s, r = req(
            "GET",
            "/events",
            params={"since": since, "wait": timeout},
            timeout=timeout + 30,
        )
        for e in (r or {}).get("events", []):
            print(
                f"[{e['seq']}] {e['type']} peer={e['peer_id']} msg={e['msg_id']} "
                f"from={e.get('sender_id')}: {(e.get('text') or '')[:160]}",
                flush=True,
            )
            since = e["seq"]
        if ctx.obj["json"]:
            out(r, True)
        if not (r or {}).get("events"):
            break
        if timeout == 0:
            break


@cli.command(context_settings=CTX)
@click.option("-n", "--limit", default=50)
@click.pass_context
def audit(ctx, limit):
    """Audit-лог действий агента (sessionID, инструмент, пир, статус)."""
    s, r = req("GET", "/audit", params={"limit": limit})
    out(r, ctx.obj["json"])


@cli.command(name="peer-info", context_settings=CTX)
@click.argument("peer")
@click.option("--include-archived", is_flag=True)
@click.pass_context
def peer_info(ctx, peer, include_archived):
    """Полная карточка пира: статус, premium, verified, about."""
    s, r = req(
        "GET",
        "/peer_info",
        params={"peer": peer, "include_archived": int(include_archived)},
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("-n", "--limit", default=50)
@click.pass_context
def pinned(ctx, peer, limit):
    """Закреплённые сообщения чата."""
    s, r = req("GET", "/pinned", params={"peer": peer, "limit": limit})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("--include-archived", is_flag=True)
@click.pass_context
def topics(ctx, peer, include_archived):
    """Топики форум-супергруппы (id для --thread)."""
    s, r = req(
        "GET",
        "/topics",
        params={"peer": peer, "include_archived": int(include_archived)},
    )
    out(r, ctx.obj["json"])


@cli.command(name="draft-save", context_settings=CTX)
@click.argument("peer")
@click.argument("text", nargs=-1, required=True)
@click.option("--reply-to", type=int, default=None)
@click.pass_context
def draft_save(ctx, peer, text, reply_to):
    """Сохранить черновик в чате."""
    s, r = req(
        "POST", "/draft", {"peer": peer, "text": " ".join(text), "reply_to": reply_to}
    )
    out(r, ctx.obj["json"])


@cli.command(name="draft-get", context_settings=CTX)
@click.argument("peer")
@click.pass_context
def draft_get(ctx, peer):
    """Текущий черновик в чате."""
    s, r = req("GET", "/draft", params={"peer": peer})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("--format", "fmt", type=click.Choice(["md", "json"]), default="md")
@click.option("-n", "--limit", default=1000)
@click.option("--media", is_flag=True, help="Скачать медиа рядом с экспортом")
@click.option("--max-media", default=50)
@click.pass_context
def export(ctx, peer, fmt, limit, media, max_media):
    """Экспорт истории чата в файл ~/.local/share/tg-agent/exports/."""
    s, r = req(
        "GET",
        "/export",
        params={
            "peer": peer,
            "format": fmt,
            "limit": limit,
            "media": int(media),
            "max_media": max_media,
        },
        timeout=900,
    )
    out(r, ctx.obj["json"])


@cli.command(name="prune-cache", context_settings=CTX)
@click.option("--max-mb", type=float, default=512.0)
@click.pass_context
def prune_cache(ctx, max_mb):
    """Почистить кэш адаптированных медиа до max_mb (самые свежие остаются)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tg_agent import media_adapt

    before = media_adapt.adapted_cache_bytes()
    res = media_adapt.prune_adapted(int(max_mb * 1024 * 1024))
    out({"before_bytes": before, "max_mb": max_mb, **res}, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.pass_context
def buttons(ctx, peer, msg_id):
    """Кнопки сообщения: index, row/col, текст, kind, стиль-цвет, data/url."""
    s, r = req("GET", "/message", params={"peer": peer, "id": msg_id})
    btns = (r or {}).get("buttons") or []
    if ctx.obj["json"]:
        out(btns, True)
        return
    for b in btns:
        payload = (
            b.get("data") or b.get("url") or b.get("query") or b.get("copy_text") or ""
        )
        style = f" style={b['style']}" if b.get("style") else ""
        print(
            f"[{b['index']}] r{b['row']}c{b['col']} {b['text']!r} kind={b['kind']}{style} {payload}"
        )


@cli.command(name="click", context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.argument("index", type=int)
@click.pass_context
def click_btn(ctx, peer, msg_id, index):
    """Нажать кнопку по flat-индексу (callback — реальный клик, url — вернёт ссылку)."""
    s, r = req(
        "POST", "/click_button", {"peer": peer, "msg_id": msg_id, "index": index}
    )
    out(r, ctx.obj["json"])


@cli.command(name="bot-commands", context_settings=CTX)
@click.argument("peer")
@click.option("--lang", default="en")
@click.pass_context
def bot_commands(ctx, peer, lang):
    """Команды бота из автодополнения Telegram."""
    s, r = req("GET", "/bot_commands", params={"peer": peer, "lang": lang})
    out(r, ctx.obj["json"])


@cli.command(name="bot-info", context_settings=CTX)
@click.argument("peer")
@click.option("--lang", default="en")
@click.pass_context
def bot_info(ctx, peer, lang):
    """Инфо о боте: описание, команды, menu-button (mini app)."""
    s, r = req("GET", "/bot_info", params={"peer": peer, "lang": lang})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.option(
    "--peer", default=None, help="Чат, от которого открывается (по умолчанию = бот)"
)
@click.option("--bot", default=None, help="@username/id бота mini-app")
@click.option(
    "--short-name", default=None, help="short_name приложения (t.me/bot/<short_name>)"
)
@click.option("--url", default=None, help="Прямой URL приложения")
@click.option(
    "--msg", "msg_id", type=int, default=None, help="Сообщение с кнопкой-webview"
)
@click.option(
    "--button", "button_index", type=int, default=None, help="Индекс кнопки-webview"
)
@click.option("--start-param", default=None)
@click.pass_context
def webapp(ctx, peer, bot, short_name, url, msg_id, button_index, start_param):
    """Открыть Mini App: аутентифицированный WebView URL + initData поля."""
    s, r = req(
        "POST",
        "/webapp_open",
        {
            "peer": peer,
            "bot": bot,
            "short_name": short_name,
            "url": url,
            "msg_id": msg_id,
            "button_index": button_index,
            "start_param": start_param,
        },
        timeout=120,
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("--vision", type=click.Choice(["text", "image", "video"]), default=None)
@click.pass_context
def photo(ctx, peer, vision):
    """Фото профиля пира: скачать; с --vision — адаптация как в tg view."""
    s, r = req("GET", "/profile_photo", params={"peer": peer}, timeout=300)
    if not isinstance(r, dict) or not r.get("path"):
        out(r, ctx.obj["json"])
        return
    if not vision and not ctx.obj["json"]:
        print(r["path"])
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tg_agent import media_adapt
    from tg_agent.mcp_server import read_cfg

    profile, source = media_adapt.resolve_profile(vision, read_cfg())
    content, artifacts = media_adapt.adapt(
        r["path"], "photo", meta={"kind": "photo"}, vision=profile
    )
    print(f"vision={profile} ({source}) file={r['path']}")
    for b in content:
        if b.get("type") == "text":
            click.echo(b["text"])
        else:
            click.echo(f"[{b.get('type')}-блок, артефакты: {', '.join(artifacts)}]")
    if ctx.obj["json"]:
        click.echo(
            json.dumps(
                {"path": r["path"], "vision": profile, "artifacts": artifacts},
                ensure_ascii=False,
            )
        )


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.option("-n", "--limit", default=100)
@click.pass_context
def reactions(ctx, peer, msg_id, limit):
    """Кто отреагировал на сообщение + счётчики по эмодзи."""
    s, r = req("GET", "/reactions", params={"peer": peer, "id": msg_id, "limit": limit})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.argument("msg_id", type=int)
@click.argument("option", type=int, help="Индекс варианта с 0")
@click.pass_context
def vote(ctx, peer, msg_id, option):
    """Проголосовать в опросе."""
    s, r = req("POST", "/poll_vote", {"peer": peer, "msg_id": msg_id, "option": option})
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("peer")
@click.option("--pattern", default=None, help="regex по тексту")
@click.option("--from", "from_user", default=None)
@click.option("--timeout", type=float, default=30.0)
@click.pass_context
def wait_for(ctx, peer, pattern, from_user, timeout):
    """Подождать следующее сообщение в чате (один вызов вместо поллинга)."""
    s, r = req(
        "GET",
        "/wait_message",
        params={
            "peer": peer,
            "pattern": pattern,
            "from_user": from_user,
            "timeout": timeout,
        },
        timeout=timeout + 30,
    )
    out(r, ctx.obj["json"])


@cli.group(context_settings=CTX)
def note():
    """Заметки агента: к пирам/ботам/каналам и произвольным целям."""


@note.command("add")
@click.argument("target")
@click.argument("text", nargs=-1, required=True)
@click.option("--tags", default=None, help="через запятую")
@click.option("--type", "target_type", default=None)
@click.pass_context
def note_add(ctx, target, text, tags, target_type):
    """Добавить заметку (target: @username | id | алиас | me | произвольная строка)."""
    s, r = req(
        "POST",
        "/notes",
        {
            "target": target,
            "text": " ".join(text),
            "tags": tags,
            "target_type": target_type,
        },
    )
    out(r, ctx.obj["json"])


@note.command("get")
@click.argument("target", required=False, default=None)
@click.option("-n", "--limit", default=50)
@click.pass_context
def note_get(ctx, target, limit):
    """Заметки по цели (или последние без неё)."""
    s, r = req("GET", "/notes", params={"target": target, "limit": limit})
    out(r, ctx.obj["json"])


@note.command("list")
@click.option("-q", "--query", default=None)
@click.option("-n", "--limit", default=50)
@click.pass_context
def note_list(ctx, query, limit):
    """Список заметок (поиск по тексту/цели)."""
    s, r = req("GET", "/notes", params={"q": query, "limit": limit})
    out(r, ctx.obj["json"])


@note.command("delete")
@click.option("--id", "note_id", type=int, default=None)
@click.argument("target", required=False, default=None)
@click.pass_context
def note_delete(ctx, note_id, target):
    """Удалить заметку по id или все заметки цели."""
    s, r = req("POST", "/notes/delete", {"id": note_id, "target": target})
    out(r, ctx.obj["json"])


@cli.group(context_settings=CTX)
def triggers():
    """Триггеры автоматизации."""


@triggers.command("list")
@click.pass_context
def triggers_list(ctx):
    s, r = req("GET", "/triggers")
    out(r, ctx.obj["json"])


@triggers.command("reload")
@click.pass_context
def triggers_reload(ctx):
    s, r = req("POST", "/triggers/reload")
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("file", required=False, type=click.Path(exists=True))
@click.option("-c", "--code", default=None, help="Код строкой")
@click.option("--timeout", default=120.0)
@click.pass_context
def script(ctx, file, code, timeout):
    """Выполнить произвольный Python (клиент, db, helpers в namespace)."""
    body = {"timeout": timeout}
    if file:
        body["path"] = str(Path(file).resolve())
    elif code:
        body["code"] = code
    else:
        body["code"] = sys.stdin.read()
    s, r = req("POST", "/script", body, timeout=timeout + 30)
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("method")
@click.argument("path")
@click.argument("json_body", required=False, default=None)
@click.pass_context
def api(ctx, method, path, json_body):
    """Сырой запрос к API: tg api POST /react '{"peer":"me","msg_id":1,"emoji":"👍"}'"""
    body = json.loads(json_body) if json_body else None
    s, r = req(method.upper(), path, body)
    out(r, True)


if __name__ == "__main__":
    cli()
