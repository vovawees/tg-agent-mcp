"""tg doctor: статическая диагностика окружения (без сети и Telegram RPC)."""

import os
import platform
import shutil
import sys
from pathlib import Path

from . import __version__, config, media_adapt


def _dir_mb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return round(total / (1024 * 1024), 2)


def collect_static(cfg=None) -> dict:
    """Проверки файловой системы/окружения. cfg — прочитанный config.json (если есть)."""
    cfg = cfg if cfg is not None else {}
    session = config.SESSION_PATH
    checks = {}

    checks["python"] = {
        "version": platform.python_version(),
        "ok": sys.version_info >= (3, 10),
    }
    checks["_extractors"] = media_adapt.available_extractors()
    if session.exists():
        st = session.stat()
        checks["session"] = {
            "exists": True,
            "size": st.st_size,
            "mode_octal": oct(st.st_mode & 0o777),
            "ok": (st.st_mode & 0o777) == 0o600,
            "hint": None
            if (st.st_mode & 0o777) == 0o600
            else "chmod 600 ~/.config/tg-agent/tg.session",
        }
    else:
        checks["session"] = {
            "exists": False,
            "ok": False,
            "hint": "python -m tg_agent.login setup && login code && login verify <код>",
        }
    checks["config"] = {
        "exists": config.CONFIG_PATH.exists(),
        "writable_peers_count": len(cfg.get("writable_peers") or []),
        "send_rate_per_min": cfg.get("send_rate_per_min", 0),
    }
    profile, source = media_adapt.resolve_profile(cfg=cfg)
    checks["vision"] = {"effective": profile, "source": source}
    checks["port"] = cfg.get("port", 8787)
    checks["data"] = {
        "media_mb": _dir_mb(config.MEDIA_DIR),
        "adapted_cache_mb": round(media_adapt.adapted_cache_bytes() / (1024 * 1024), 2),
        "logs_mb": _dir_mb(config.LOG_DIR),
    }
    try:
        import sqlite3

        conn = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        checks["db"] = {
            "messages": conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        }
        try:
            checks["db"]["audit"] = conn.execute(
                "SELECT count(*) FROM audit"
            ).fetchone()[0]
        except sqlite3.Error:
            checks["db"]["audit"] = None
        conn.close()
    except Exception as e:  # noqa: BLE001
        checks["db"] = {"error": str(e)}
    checks["triggers_files"] = (
        len(list(config.TRIGGERS_DIR.glob("*.py")))
        if config.TRIGGERS_DIR.exists()
        else 0
    )
    checks["disk_free_gb"] = round(
        shutil.disk_usage(str(Path.home())).free / (1024**3), 1
    )
    checks["version"] = __version__
    checks["env"] = {
        "TG_AGENT_VISION": os.environ.get("TG_AGENT_VISION"),
        "TG_AGENT_READONLY": os.environ.get("TG_AGENT_READONLY"),
        "TG_AGENT_DISABLE_TOOLS": os.environ.get("TG_AGENT_DISABLE_TOOLS"),
        "TG_WHISPER_MODEL": os.environ.get("TG_WHISPER_MODEL"),
    }
    hints = []
    ex = checks.pop("_extractors")
    checks["extractors"] = ex
    if not ex["whisper_cli"] and not ex["faster_whisper"]:
        hints.append("транскрипция недоступна: pip install -r requirements-whisper.txt")
    if ex["tesseract"] and "rus" not in ex["tesseract_langs"]:
        hints.append(
            "OCR только EN: поставь tesseract-data-rus (Arch) / tesseract-ocr-rus (Debian)"
        )
    if not ex["ffmpeg"]:
        hints.append("нет ffmpeg: кадры видео и превью недоступны (pacman -S ffmpeg)")
    checks["hints"] = hints
    checks["ok"] = bool(
        checks["python"]["ok"]
        and checks["session"]["exists"]
        and checks["config"]["exists"]
    )
    return checks
