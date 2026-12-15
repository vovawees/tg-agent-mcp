# tg-agent — дизайн

Дата: 2026-12-03. Статус: на согласовании.

> **Обновление (v0.2):** MCP-сервер для OpenCode реализован —
> `tg_agent/mcp_server.py` (30 инструментов `tg_*`, stdio, поверх того же
> HTTP API демона) с адаптацией медиа под vision-профиль агента
> (`tg_agent/media_adapt.py`). Пункт «Не-цели (v1)» ниже — исторический.

## Зачем
Дать OpenCode-агенту (мне) полноценный доступ к **личному** Telegram-аккаунту
владельца: читать чаты, отправлять текст/файлы/стикеры/гифки/эмодзи, искать,
и — главное — запускать произвольную логику по событиям («дождись сообщения
от X с фразой Y → выполни задачу», «все сообщения из чата Z эскалируй агенту»).

## Цели
- Полное чтение: список чатов/диалогов, история, поиск, медиа, контакты, участники.
- Полная отправка: текст (с эмодзи), файлы/фото/видео/голосовые, стикеры и гифки
  из «часто используемых» (recent), пересылка, ответы, реакции.
- Событийная автоматизация: триггеры (от кого / из какого чата / regex по тексту /
  тип медиа) → произвольный Python-обработчик с полным доступом к клиенту.
- Эскалация к агенту: обработчик может позвать `opencode run` с контекстом
  (чат, автор, текст) — агент сам разбирается и может ответить в Telegram.
- CLI для прямых команд + скриптовый движок для логики. Без ограничений «на всякий случай».

## Не-цели (v1)
- Мультиаккаунт, веб-UI, мобильное приложение.
- Входящие голосовые звонки. Очередь с приоритетами — если понадобится, потом.
- MCP-сервер для OpenCode — v1 обходится CLI + файлами; MCP можно добавить позже поверх того же API.

## Архитектура

```
┌─────────────┐   HTTP 127.0.0.1:port (Bearer token)  ┌──────────────────────┐
│  tg (CLI)   │ ─────────────────────────────────────►│                      │
│  я (агент)  │                                        │   tgd (asyncio)      │
├─────────────┤                                        │  Telethon client     │
│ triggers/   │  загружаются демоном, hot-reload       │  - event listener    │
│  *.py       │ ◄──────────────────────────────────────│  - HTTP API          │
└─────────────┘                                        │  - trigger engine    │
                                                        │  - SQLite msg log    │
                                                        └─────────┬────────────┘
                                                                  ▼
                                                        Telegram (MTProto)
```

Единственный владелец сессии — демон (Telethon не терпит конкурентного доступа
к .session). Все операции, включая CLI, идут через его localhost API.

## Компоненты

### 1. `tgd` — демон (Python 3, asyncio, Telethon)
- Логин по api_id/api_hash + телефон + 2FA-пароль (интерактивный, один раз,
  сессия в `~/.config/tg-agent/tg.session`, chmod 600).
- Слушает события: новые сообщения (все чаты), редактирования, удаления (best-effort),
  реакции. Пишет входящее в SQLite-лог (`~/.local/share/tg-agent/messages.db`).
- HTTP API на 127.0.0.1 (порт по умолчанию 8787, настраивается), Bearer-токен
  из `~/.config/tg-agent/config.json` (chmod 600). Только loopback, наружу не смотрит.
- Endpoints (v1):
  - `GET  /health`
  - `GET  /dialogs [--limit]` — список чатов с id, именем, типом, непрочитанным
  - `GET  /history?peer=<id|@username>&limit=50&before_id=` — история
  - `GET  /search?q=&peer=` — поиск по сообщениям
  - `POST /send` — {peer, text, reply_to?, silent?}
  - `POST /send_file` — multipart: peer, file, caption?, voice?, video_note?
  - `POST /send_sticker` — peer, sticker (file_id/путь) или `recent:<n>`
  - `GET  /recent_stickers`, `/recent_gifs`, `/recent_emoji` (из recent-ов аккаунта)
  - `POST /react` — peer, message_id, emoji
  - `POST /forward` — from_peer, id, to_peer
  - `GET  /download?peer=&id=` — скачать медиа
  - `GET  /contacts`, `GET /me`, `GET /participants?peer=`
  - `GET  /triggers`, `POST /triggers/reload`, `POST /triggers/test`
  - `POST /script` — выполнить произвольный Python с контекстом (runpy-style,
    для разовых сценариев «сделай X» без регистрации триггера)
- Триггер-движок: правила в `~/.config/tg-agent/triggers/*.py`. Каждый файл —
  модуль с функциями-обработчиками, декорированными `@trigger(...)`. Демон
  подгружает/перезагружает их на лету (по mtime или по `POST /triggers/reload`).
- Контекст обработчика `ctx`: полный `client` (Telethon), хелперы
  (`send`, `reply`, `react`, `typing`, `download`, `sleep`, `wait_for(...)`,
  `run_opencode(prompt)`), логгер, доступ к SQLite-логу. Никаких ограничений —
  это полноценный Python, ровно то, что просили («скрипты с логикой»).
- Пример: 
  ```python
  @trigger(chat="@durov", from_user="me_friend", pattern=r"рабочий ии")
  async def on_keyword(event, ctx):
      await ctx.run_opencode(f"Сообщение от {event.sender_id}: {event.raw_text}. Выполни то, что просят.")
  ```
- `run_opencode(prompt)` → `subprocess opencode run "<prompt>"` в фоне, stdout в лог;
  агент сам решает, что ответить/сделать, и может вернуться в Telegram через тот же API/CLI.

### 2. `tg` — CLI (тонкий клиент API)
Команды-обёртки над endpoint'ами: `tg dialogs`, `tg read <peer> [-n 50]`,
`tg send <peer> "текст"`, `tg send-file <peer> ./file [--caption]`,
`tg sticker <peer> recent:3`, `tg search <query>`, `tg react ...`,
`tg triggers list|reload|tail-log`, `tg script run file.py`. Вывод — человекочитаемый
и `--json` для машинной обработки мной.

### 3. Автозапуск и надёжность
- systemd **user** unit `tg-agent.service` (Restart=always), `loginctl enable-linger`
  если доступно. Иначе — nohup/cron @reboot fallback.
- Ротация логов, SQLite в WAL.
- При старте демон проигрывает пропущенные события? Нет (v1): только новые.

### 4. Безопасность
- API только на 127.0.0.1 + Bearer-токен (32 байта, генерится при установке).
- Все секреты и сессия — chmod 600, директории 700. Никуда не коммитятся.
- Действия от имени аккаунта выполняются без подтверждений (так запрошено),
  поэтому триггеры — только из локальных файлов под контролем владельца.

## Что нужно от владельца для входа
1. api_id / api_hash / телефон — получены.
2. Код из Telegram (придёт после первого запуска) — введёшь один раз.
3. 2FA-пароль — получен.

## План реализации
1. Скелет проекта, venv, зависимости (telethon, aiohttp/fastapi+uvicorn, click).
2. Логин и сессия (интерактивно, с твоим кодом).
3. Демон: API + отправка/чтение + медиа + recents.
4. SQLite-лог, триггер-движок, hot-reload, `ctx` SDK.
5. CLI `tg`.
6. systemd user unit, автозапуск.
7. Проверка: отправка себе сообщения, файл, стикер, тестовый триггер
   («напиши слово X → бот подтверждает»), `opencode run` из триггера.
