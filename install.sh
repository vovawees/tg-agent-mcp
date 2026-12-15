#!/bin/bash
# tg-agent-mcp installer: venv + symlinks + systemd unit + (optional) OpenCode MCP registration.
# Interactive Telegram login runs on first install if config is missing.
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$PWD"
log() { printf '\n==> %s\n' "$*"; }
warn() { printf 'ВНИМАНИЕ: %s\n' "$*" >&2; }

command -v python3 >/dev/null || { echo "Нужен python3 >= 3.10"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
  || { echo "Python слишком старый (нужен >= 3.10): $(python3 --version)"; exit 1; }
for t in ffmpeg ffprobe tesseract pdftotext; do
  command -v "$t" >/dev/null || warn "$t не найден — связанные возможности (кадры/OCR/PDF) будут недоступны. Поставь: ffmpeg tesseract poppler"
done

log "venv + зависимости"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
if [ "${1:-}" = "--with-whisper" ]; then
  log "faster-whisper (транскрипция для text-агентов, модель скачается при первом использовании)"
  .venv/bin/pip install -q -r requirements-whisper.txt || warn "faster-whisper не встал — поставь позже: .venv/bin/pip install -r requirements-whisper.txt"
fi

log "Симлинки в ~/.local/bin"
mkdir -p "$HOME/.local/bin"
ln -sf "$ROOT/bin/tg" "$HOME/.local/bin/tg"
ln -sf "$ROOT/bin/tg-mcp" "$HOME/.local/bin/tg-mcp"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) warn "~/.local/bin не в PATH — добавь: export PATH=\"$HOME/.local/bin:$PATH\"";; esac

log "systemd-юнит tg-agent"
mkdir -p "$HOME/.config/systemd/user"
sed "s|%h/tg-agent|$ROOT|" tg-agent.service > "$HOME/.config/systemd/user/tg-agent.service"
systemctl --user daemon-reload || warn "systemctl --user недоступен — юнит просто скопирован вручную"

CFG="$HOME/.config/tg-agent/config.json"
if [ ! -f "$CFG" ]; then
  echo
  echo "Telegram: нужны api_id/api_hash с https://my.telegram.org (apps -> API development tools)."
  if [ -t 0 ]; then
    log "Интерактивный логин (setup -> code -> verify)"
    .venv/bin/python -m tg_agent.login setup
    .venv/bin/python -m tg_agent.login code
    printf 'Введи код из Telegram: '
    read -r CODE
    .venv/bin/python -m tg_agent.login verify "$CODE"
  else
    echo "Неинтерактивно: выполни вручную:"
    echo "  .venv/bin/python -m tg_agent.login setup && .venv/bin/python -m tg_agent.login code"
    echo "  .venv/bin/python -m tg_agent.login verify <код>"
  fi
fi

log "Демон"
systemctl --user enable --now tg-agent.service 2>/dev/null \
  || warn "Не стартовал автоматически: journalctl --user -u tg-agent -n 50"

# ---------- регистрация в OpenCode ----------
OC="$HOME/.config/opencode/opencode.json"
if [ -f "$OC" ] || command -v opencode >/dev/null 2>&1; then
  log "Регистрирую tg-agent в OpenCode ($OC)"
  TG_MCP="$ROOT/bin/tg-mcp" python3 - <<'PY'
import json, os, pathlib
p = pathlib.Path.home() / ".config/opencode/opencode.json"
cfg = json.loads(p.read_text()) if p.exists() else {}
srv = cfg.setdefault("mcp", {}).setdefault("servers", {}).setdefault("tg-agent", {})
srv.update({
    "type": "local",
    "command": [os.environ["TG_MCP"]],
    "protocol": "legacy",
    "codemode": False,
})
srv.setdefault("environment", {"TG_AGENT_VISION": "auto"})
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
print("mcp.servers.tg-agent ->", srv["command"])
PY
else
  warn "OpenCode не найден — добавь MCP вручную (сниппет в README, секция «Подключение к OpenCode»)."
fi

log "Проверка"
sleep 1
if "$ROOT/bin/tg-mcp" --check >/dev/null 2>&1; then
  echo "OK: bin/tg-mcp --check проходит. Команды: tg, tg-mcp"
else
  warn "tg-mcp --check не прошёл — демон поднялся? journalctl --user -u tg-agent -n 30"
fi
echo
echo "Дальше: перезапусти OpenCode (или /reload) — агент увидит инструменты tg_*."
echo "Vision-профиль по умолчанию auto=image; сменить: TG_AGENT_VISION=text|image|video в mcp.servers.tg-agent.environment."
