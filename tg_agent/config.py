"""Конфигурация и пути. Все секреты живут в ~/.config/tg-agent (0700/0600)."""

import json
import os
import secrets
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("TG_AGENT_HOME", Path.home() / ".config" / "tg-agent"))
CONFIG_PATH = CONFIG_DIR / "config.json"
DATA_DIR = Path(
    os.environ.get("TG_AGENT_DATA", Path.home() / ".local" / "share" / "tg-agent")
)
DB_PATH = DATA_DIR / "messages.db"
TRIGGERS_DIR = CONFIG_DIR / "triggers"
MEDIA_DIR = DATA_DIR / "media"
LOG_DIR = DATA_DIR / "logs"
LOCK_PATH = DATA_DIR / "tgd.lock"
SESSION_PATH = CONFIG_DIR / "tg.session"


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, DATA_DIR, TRIGGERS_DIR, MEDIA_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)


def load_config() -> dict:
    ensure_dirs()
    if not CONFIG_PATH.exists():
        raise SystemExit(
            f"No config at {CONFIG_PATH}. Run: python -m tg_agent.login setup"
        )
    cfg = json.loads(CONFIG_PATH.read_text())
    cfg.setdefault("port", 8787)
    cfg.setdefault("token", secrets.token_urlsafe(32))
    return cfg


def save_config(cfg: dict) -> None:
    ensure_dirs()
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)


def init_config(api_id: int, api_hash: str, phone: str, password: str | None) -> dict:
    ensure_dirs()
    cfg = {}
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text())
    cfg.update(
        {
            "api_id": int(api_id),
            "api_hash": api_hash,
            "phone": phone,
            "password": password or "",
            "port": cfg.get("port", 8787),
            "token": cfg.get("token") or secrets.token_urlsafe(32),
        }
    )
    save_config(cfg)
    return cfg


def api_base(cfg: dict) -> str:
    return f"http://127.0.0.1:{cfg['port']}"
