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
@click.option("--include-archived", is_flag=True, help="Показать и архивные чаты")
@click.pass_context
def dialogs_cmd(ctx, limit, include_archived):
    """Список чатов (архив скрыт по умолчанию)."""
    s, r = req(
        "GET",
        "/dialogs",
        params={"limit": limit, "include_archived": int(include_archived)},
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
@click.option("--include-archived", is_flag=True)
@click.pass_context
def read(ctx, peer, limit, before, include_archived):
    """История сообщений чата."""
    s, r = req(
        "GET",
        "/history",
        params={
            "peer": peer,
            "limit": limit,
            "before_id": before,
            "include_archived": int(include_archived),
        },
    )
    out(r, ctx.obj["json"])


@cli.command(context_settings=CTX)
@click.argument("query")
@click.option("--peer", default=None)
@click.option("-n", "--limit", default=30)
@click.option("--include-archived", is_flag=True)
@click.pass_context
def search(ctx, query, peer, limit, include_archived):
    """Поиск сообщений по тексту."""
    s, r = req(
        "GET",
        "/search",
        params={
            "q": query,
            "peer": peer,
            "limit": limit,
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
@click.option("--include-archived", is_flag=True)
@click.pass_context
def send(ctx, peer, text, reply_to, silent, parse_mode, include_archived):
    """Отправить текст."""
    s, r = req(
        "POST",
        "/send",
        {
            "peer": peer,
            "text": " ".join(text),
            "reply_to": reply_to,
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
