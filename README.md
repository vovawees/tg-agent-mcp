<div align="center">

# 📱 tg-agent-mcp

**Your personal Telegram, as tools for AI agents.**
MTProto daemon + CLI + MCP server — read chats, send messages, view media,
and let any MCP-capable agent (OpenCode, Claude, …) work with your account.

![Python](https://img.shields.io/badge/python-3.10%2B-blue) ![MCP](https://img.shields.io/badge/MCP-stdio%20JSON--RPC-green) ![License](https://img.shields.io/badge/license-MIT-lightgrey) ![Platform](https://img.shields.io/badge/platform-Linux-orange)

</div>

> Полный контроль над **личным** Telegram-аккаунтом (не ботом!) для человека из
> терминала и для ИИ-агента по MCP. Демон на Telethon/MTProto, локальный HTTP API
> только на `127.0.0.1` под Bearer-токеном, ноль открытых портов наружу.

## ✨ Возможности

| | |
|---|---|
| 💬 **Сообщения** | Читать диалоги и историю, поиск по всему Telegram, контакты, участники, резолв пиров по id/@username/алиасу |
| 📤 **Отправка** | Текст (Markdown/HTML), файлы/фото/видео со стримингом, голосовые, кружки, стикеры и GIF из recents, опросы и викторины, реакции, форвардинг |
| 👁 **Медиа для любого агента** | Адаптация под vision-профиль модели: текст / фото / фото+видео (см. ниже) |
| 🎙 **Транскрипция** | Локально (faster-whisper) — голосовые и аудио из видео превращаются в текст |
| 🔍 **OCR** | Tesseract для фото и кадров видео, текст из PDF — без отправки данных наружу |
| ⚙️ **Автоматизация** | Триггеры на Python по чату/автору/регулярке, `wait_for`, запуск OpenCode из триггера |
| 🛡 **Архив скрыт** | Архивные чаты не читаются и не триггерят, пока явно не попросишь `include_archived` |
| 🧰 **53 MCP-инструмента** | Плюс ресурсы `tg://…` и промпты-команды `check_inbox`, `summarize_chat`, `draft_reply` |
| 🔘 **Боты и Mini Apps** | Кнопки сообщений видны агенту (текст, kind, стиль-цвет, data/url) и нажимаются; команды ботов; Mini Apps открываются аутентифицированно (WebView URL + initData) |
| 📬 **События** | Дайджест непрочитанных (`tg_inbox`) и long-poll новых сообщений (`tg_wait_event`) — без поллинга истории |
| 📝 **Заметки агента** | К людям, ботам, каналам и любым целям (`tg_note_add`); видны в `tg_peer_info` |
| 🤖 **BotDriver** | Антиспам-драйвер в скриптах: ожидание ответов/правок, клики с паузами-джиттером, FloodWait-ретраи — сценарий одним `tg_script` |
| 🛡 **Guardrails** | `writable_peers` + лимит отправок, audit-лог действий агента, read-only профиль MCP |

## 👁 Медиа под возможности агента

Не все модели видят одинаково. `tg_view_media` отдаёт медиа **так, как видит
вызывающий агент** — профиль задаётся per-call, переменной окружения
`TG_AGENT_VISION`, полем `"vision"` в конфиге или по умолчанию `auto`:

| Профиль | Фото | Видео | Голос / аудио |
|---|---|---|---|
| `text` — только текст | OCR + метаданные, **без картинок** | кадры + OCR по кадрам + транскрипт звука | транскрипт |
| `image` — только фото | image-блок + OCR-подсказка | серия кадров-картинок с метками времени + транскрипт | транскрипт |
| `video` — фото и видео | image-блок + OCR-подсказка | постер-кадр + путь к файлу + транскрипт\* | транскрипт |

\* У протокола MCP нет стандартного video-контента, поэтому для видео всегда
прилагаются кадры и локальный путь к файлу — агент с поддержкой видео
прикрепит файл сам, остальные увидят кадры.

`tg_capabilities` честно показывает текущий профиль и доступные экстракторы
(ffmpeg, tesseract, whisper…). Если движка транскрипции нет — агент получит
понятную инструкцию по установке вместо выдуманного «услышал».

## 🚀 Быстрый старт

Требуется: Linux, Python ≥ 3.10, `ffmpeg` (кадры/аудио — настоятельно рекомендуется),
опционально `tesseract` и `poppler` (`pdftotext`). API id/hash берутся на
[my.telegram.org](https://my.telegram.org) (приложения → API development tools).

```bash
git clone https://github.com/<you>/tg-agent-mcp.git ~/tg-agent && cd ~/tg-agent
./install.sh        # venv + зависимости + симлинки tg/tg-mcp + systemd-юнит
```

Дальше установщик проведёт интерактивный логин (или выполни вручную):

```bash
.venv/bin/python -m tg_agent.login setup          # api_id, api_hash, телефон, 2FA-пароль
.venv/bin/python -m tg_agent.login code           # код придёт в Telegram
.venv/bin/python -m tg_agent.login verify <код>   # авторизация готова
systemctl --user enable --now tg-agent            # демон: 127.0.0.1:8787
tg me && tg capabilities                          # проверка
tg-mcp --check                                    # проверка MCP без OpenCode
```

### Подключение к OpenCode

`install.sh` сам прописывает сервер в `~/.config/opencode/opencode.json`.
Вручную — либо CLI, либо JSONC:

```bash
opencode mcp add tg-agent --global --env TG_AGENT_VISION=auto -- ~/tg-agent/bin/tg-mcp
```

```jsonc
{
  "mcp": {
    "servers": {
      "tg-agent": {
        "type": "local",
        "command": ["~/tg-agent/bin/tg-mcp"],   // абсолютный путь к своему клону
        "protocol": "legacy",                    // наш сервер — классический handshake
        "codemode": false,                       // инструменты напрямую, не через Code Mode
        "environment": { "TG_AGENT_VISION": "auto" }  // auto | text | image | video
      }
    }
  }
}
```

Проверка: `opencode mcp list` → `tg-agent connected`. Дальше агент сам увидит
48 инструментов `tg_*` и подсказки сервера в системном промпте.

### Другие MCP-клиенты

Сервер — обычный stdio MCP без зависимостей от OpenCode: укажи команду
`~/tg-agent/bin/tg-mcp` в конфиге любого MCP-клиента (Claude Desktop,
Cursor, Continue и т.д.), демон при этом должен быть запущен.

## 🧭 Как это работает

```
Telegram (ваш аккаунт, MTProto)
        │
   ┌────▼─────────────────────────────┐     ┌──────────────────┐
   │ tgd (демон, Telethon)            │     │ tg (CLI)         │
   │  · держит единственную сессию    │◄────┤ человек          │
   │  · HTTP API 127.0.0.1:8787       │     └──────────────────┘
   │    (Bearer-токен из конфига)     │     ┌──────────────────┐
   │  · SQLite-лог, триггеры          │◄────┤ tg-mcp (MCP)     │
   └──────────────────────────────────┘     │ ИИ-агент: 30     │
        ▲ только loopback                    │ tg_* инструментов│
        │                                    └──────────────────┘
   ffmpeg / tesseract / whisper (опционально, локально)
```

Один `.session` — один владелец-демон (lock-файл). MCP-процесс сессию **не**
трогает — ходит в демон по HTTP, поэтому инструментов может быть хоть сколько.

## 🧰 Инструменты MCP (`tg_*`)

**Чтение:** `tg_capabilities` · `tg_me` · `tg_resolve_peer` · `tg_dialogs` ·
`tg_history` · `tg_search` · `tg_contacts` · `tg_participants` ·
`tg_log_recent` · `tg_log_search` · `tg_recents` · `tg_message_info`

**Медиа:** `tg_view_media` (адаптивно под vision) · `tg_download_media` · `tg_transcribe`

**Отправка и управление:** `tg_send_text` · `tg_send_file` · `tg_send_sticker` ·
`tg_send_gif` · `tg_send_poll` · `tg_forward` · `tg_react` · `tg_edit_message` ·
`tg_delete_messages` · `tg_pin_message` · `tg_mark_read` · `tg_typing`

**События и диагностика:** `tg_inbox` · `tg_wait_event` · `tg_wait_for_message` · `tg_audit` · `tg_doctor` · `tg_note_add/get/list/delete`

**Боты и Mini Apps:** `tg_click_button` (клик по кнопке: текст/kind/стиль-цвет/data в `tg_message_info`) · `tg_bot_commands` · `tg_bot_info` · `tg_open_webapp` (аутентифицированный URL + initData; UI не рендерится)

**Профили и опросы:** `tg_peer_info` (полная карточка) · `tg_view_profile_photo` · `tg_pinned_messages` · `tg_topics` · `tg_save_draft`/`tg_get_draft` · `tg_export_chat` · `tg_message_reactions` · `tg_vote_poll` · `tg_prune_cache`

**Автоматизация:** `tg_triggers_list` · `tg_triggers_reload` · `tg_script`
(произвольный Python в демоне — мощно, используй осознанно)

Ресурсы: `tg://capabilities`, `tg://me`, `tg://aliases`, `tg://dialogs`.
Промпты (в OpenCode становятся командами): `/tg_agent:check_inbox`,
`/tg_agent:summarize_chat`, `/tg_agent:draft_reply`.

## ⌨️ CLI

```bash
tg me                                # кто я
tg capabilities                      # vision-профили + экстракторы
tg dialogs [-n 50] [--include-archived]
tg read <peer> [-n 30]               # <peer>: @username | id | алиас | me
tg search <текст> [--peer <peer>]
tg info <peer> <msg_id>              # детали + media_meta
tg view <peer> <msg_id> [--vision text|image|video]
tg transcribe <peer> <msg_id> [--language ru]
tg download <peer> <msg_id>
tg send <peer> "текст" [--md|--html] [--reply-to N] [--silent]
tg send-file <peer> ./photo.png [-c подпись] [--voice|--video-note|--doc|--streaming]
tg sticker <peer> recent:3           # или путь / id документа
tg gif <peer> recent:0
tg poll <peer> "Вопрос?" Да Нет [--quiz --correct 0]
tg react <peer> <msg_id> 🔥
tg edit <peer> <msg_id> "новый текст"
tg delete <peer> <id...>             # по умолчанию и у собеседника
tg pin <peer> <msg_id> [--unpin]
tg mark-read <peer> | tg typing <peer>
tg forward <from> <to> <id...>
tg aliases                           # короткие имена пиров
tg log-recent | tg log-search <q>    # локальный SQLite-лог демона
tg triggers list | tg triggers reload
tg script -c 'print(await client.get_me())'
tg buttons <peer> <msg_id>       # кнопки сообщения бота (index/текст/kind/стиль)
tg click <peer> <msg_id> <index> # нажать кнопку (callback / reply-text / url)
tg bot-commands <peer> | tg bot-info <peer>   # команды и инфо бота (+menu-button)
tg webapp --bot @bot --short-name app        # Mini App: URL + initData
tg inbox | tg wait [--since SEQ] | tg doctor | tg audit
tg peer-info <peer> | tg photo <peer> | tg export <peer> [--media]
tg api POST /react '{"peer":"me","msg_id":1,"emoji":"👍"}'   # сырой API
```

У большинства команд есть `--json` (машинный вывод).

## ⚙️ Конфигурация

`~/.config/tg-agent/config.json` (создаётся `login setup`, права 600):

```jsonc
{
  "api_id": 1234567,
  "api_hash": "…",
  "phone": "+10000000000",
  "password": "",              // 2FA-пароль, если включён
  "port": 8787,                // локальный порт демона
  "token": "…",                // Bearer-токен HTTP API (генерируется сам)
  "vision": "auto",            // auto | text | image | video (необязательно)
  "writable_peers": [],        // если непусто: агент пишет только в эти чаты (id/@username/алиас)
  "send_rate_per_min": 0       // потолок записывающих вызовов в минуту (0 = без лимита)
}
```

Переменные окружения: `TG_AGENT_VISION` (vision-профиль), `TG_AGENT_READONLY=1` (только читающие MCP-инструменты), `TG_AGENT_DISABLE_TOOLS=tg_script,tg_delete_*` (fnmatch-фильтр инструментов), `TG_MCP_TOKEN` (Bearer для HTTP-режима), `TG_AGENT_HOME`
(конфиг), `TG_AGENT_DATA` (данные), `TG_AGENT_PORT` / `TG_AGENT_TOKEN`
(доступ MCP/CLI к демону), `TG_WHISPER_MODEL` (по умолчанию `base`).

Алиасы пиров — `~/.config/tg-agent/aliases.json`: `{ "кофе": 123456789 }`,
работают везде, где принимается `<peer>` (`tg send кофе "привет"`).

### Опциональные экстракторы

| Возможность | Что поставить |
|---|---|
| Кадры видео, аудио-дорожка, превью | `ffmpeg` + `ffprobe` |
| OCR фото и кадров | `tesseract` (+ `tesseract-data-rus` для русского) |
| Текст из PDF | `poppler` (`pdftotext`) |
| Транскрипция голоса/видео | `.venv/bin/pip install -r requirements-whisper.txt` (faster-whisper; модель скачается при первом использовании) |

## ⚙️ Триггеры

Файлы `~/.config/tg-agent/triggers/*.py`, горячая перезагрузка по mtime.
Пример — автоответчик на ключевую фразу через OpenCode (см. `examples/`):

```python
from tg_agent.triggers import trigger

@trigger(pattern=r"рабочий\s*ии")   # chat=, from_user= — необязательные фильтры
async def work_ai(event, ctx):
    await ctx.typing()
    result = await ctx.run_opencode(f"Выполни просьбу:\n{event.raw_text}")
    await ctx.reply(result[:4000])
```

`ctx` даёт: `client` (Telethon), `send/reply/react/send_file/send_sticker/
typing/download`, `wait_for(...)`, `run_opencode(...)`, `recent_messages/search_log`.

Несколько аккаунтов: по одному MCP-серверу на профиль с разными `TG_AGENT_HOME` / `TG_AGENT_PORT` / `TG_AGENT_SERVER_NAME` в `environment`. HTTP вместо stdio: `bin/tg-mcp --http 127.0.0.1:8788` (`POST /mcp`, `GET /healthz`, auth через `TG_MCP_TOKEN`) — подключается как remote MCP.

## 🔒 Безопасность

- HTTP API слушает **только** `127.0.0.1`, доступ — Bearer-токен из `config.json` (600).
- Сессия Telethon (`tg.session`) — полный доступ к аккаунту: права 600, не коммитить.
- Триггеры и `tg_script` — произвольный код в демоне по замыслу: запускай только свой/проверенный.
- Записывающие вызовы ограничиваются `writable_peers` + `send_rate_per_min` в конфиге; каждое действие агента пишется в audit-лог (`tg audit`).
- Команды ботов: TL `bots.getBotCommands` доступен только бот-токену, поэтому `tg_bot_commands` собирает их сканом истории чата, а `tg_bot_info` — из `GetFullUser` (menu-button и описания оттуда).
- Архивные чаты скрыты из всех инструментов, пока явно не передашь `include_archived` —
  агент случайно не залезет в то, что ты убрал с глаз.

## 🛠 Разработка

```bash
.venv/bin/python -m unittest discover -s tests -v   # без живого Telegram
bin/tg-mcp --list-tools                              # все инструменты JSON-ом
```

Архитектура и исходный дизайн — в [docs/design.md](docs/design.md),
память проекта — в `.ai/status.txt` (если есть).

## ❓ Troubleshooting

| Симптом | Что делать |
|---|---|
| `tg-mcp --check`: демон недоступен | `systemctl --user status tg-agent` / `journalctl --user -u tg-agent -n 50` |
| OpenCode показывает `tg-agent pending` | Проверь путь в `command` и что `bin/tg-mcp --check` работает вручную; оставь `protocol: legacy` и `codemode: false` |
| Агент «не видит» фото | Он text-only: это нормально — `tg_view_media` вернёт OCR. Для картинок нужен vision-профиль `image`/`video` у модели |
| «Транскрипция недоступна» | Поставь `requirements-whisper.txt` или whisper CLI |
| OCR не читает русский | Поставь языковой пакет Tesseract (`tesseract-data-rus` / `tesseract-ocr-rus`) |
| Сессия протухла | `login code` → `login verify <код>` (и обнови при необходимости `tg.session`) |
| Клик по кнопке: `BotResponseTimeoutError` | Бот не ответил на callback вовремя — это поведение бота; запрос дошёл. Попробуй другую кнопку |
| `tg_bot_commands` не нашёл команд | Бот не публиковал `/команды` в истории чата; для бот-токена команды доступны через Bot API `getMyCommands` |

## 📄 Лицензия

MIT — см. [LICENSE](LICENSE). Используй на свой аккаунт и на свой риск:
автоматизация личного аккаунта подчиняется правилам Telegram.
