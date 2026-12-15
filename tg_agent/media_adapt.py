"""Адаптация скачанных медиа под возможности ИИ-агента (vision-профиль).

Профили:
  text  — агент видит только текст: фото -> OCR + метаданные,
          видео -> кадры + OCR кадров + транскрипт аудио,
          голос/аудио -> транскрипт. Картинки агенту НЕ отдаём.
  image — агент видит фото, но не видео: фото -> image-блок,
          видео -> серия кадров (image-блоки) + транскрипт + метаданные.
  video — агент видит фото и видео: фото -> image-блок,
          видео -> постер-кадр + метаданные + путь к файлу
          (у MCP нет стандартного video-контента, поэтому кадры —
          обязательный fallback) + транскрипт.

Всё деградирует мягко: нет ffmpeg/tesseract/whisper — вернём метаданные
и путь к файлу с пояснением, что установить. Никогда не «выдумываем»
содержимое медиа, которое не смогли обработать.
"""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from . import config

PROFILES = ("text", "image", "video")
DEFAULT_PROFILE = "image"  # auto: фото отдаём картинкой, видео — кадрами
MAX_IMAGE_BYTES = 18 * 1024 * 1024
MAX_IMAGE_DIM = 1568
TEXT_DOC_MAX = 200_000
TEXT_KINDS = {
    ".txt",
    ".md",
    ".json",
    ".csv",
    ".log",
    ".html",
    ".htm",
    ".xml",
    ".py",
    ".js",
    ".ts",
    ".yaml",
    ".yml",
    ".ini",
    ".cfg",
    ".toml",
    ".sh",
}


class MediaAdaptError(RuntimeError):
    pass


class TranscribeUnavailable(MediaAdaptError):
    pass


def resolve_profile(explicit=None, cfg=None) -> tuple[str, str]:
    """explicit (per-call) > env TG_AGENT_VISION > config.json vision > auto."""
    cfg = cfg or {}
    for value, source in (
        (explicit, "per-call"),
        (os.environ.get("TG_AGENT_VISION"), "env TG_AGENT_VISION"),
        (cfg.get("vision"), "config.json:vision"),
    ):
        if value:
            v = str(value).strip().lower()
            if v == "auto":
                return DEFAULT_PROFILE, f"{source} (auto)"
            if v in PROFILES:
                return v, source
            raise MediaAdaptError(
                f"unknown vision profile {value!r}; expected one of {PROFILES} or 'auto'"
            )
    return DEFAULT_PROFILE, "default (auto)"


def available_extractors() -> dict:
    langs = []
    tess = shutil.which("tesseract")
    if tess:
        try:
            out = subprocess.run(
                [tess, "--list-langs"], capture_output=True, text=True, timeout=15
            )
            langs = [
                ln.strip()
                for ln in (out.stderr or out.stdout).splitlines()[1:]
                if ln.strip()
            ]
        except Exception:
            langs = []
    import importlib.util

    return {
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "ffprobe": bool(shutil.which("ffprobe")),
        "tesseract": bool(tess),
        "tesseract_langs": langs,
        "pdftotext": bool(shutil.which("pdftotext")),
        "whisper_cli": bool(shutil.which("whisper")),
        "faster_whisper": importlib.util.find_spec("faster_whisper") is not None,
    }


def adapted_cache_bytes() -> int:
    base = config.MEDIA_DIR / "adapted"
    if not base.exists():
        return 0
    total = 0
    for p in base.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def prune_adapted(max_bytes: int = 512 * 1024 * 1024) -> dict:
    """Удаляет старейшие adapted-подкаталоги, пока кэш не уложится в max_bytes."""
    base = config.MEDIA_DIR / "adapted"
    removed, freed = 0, 0
    if not base.exists():
        return {"removed_dirs": 0, "freed_bytes": 0, "remaining_bytes": 0}
    dirs = sorted(
        (d for d in base.iterdir() if d.is_dir()),
        key=lambda d: d.stat().st_mtime,
    )
    total = adapted_cache_bytes()
    for d in dirs:
        if total <= max_bytes:
            break
        size = sum(p.stat().st_size for p in d.rglob("*") if p.is_file())
        shutil.rmtree(d, ignore_errors=True)
        removed += 1
        freed += size
        total -= size
    return {
        "removed_dirs": removed,
        "freed_bytes": freed,
        "remaining_bytes": max(total, 0),
    }


def _run(cmd, timeout=300):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _adapt_dir(path: Path) -> Path:
    st = path.stat()
    key = hashlib.sha1(f"{path}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[
        :16
    ]
    d = config.MEDIA_DIR / "adapted" / key
    d.mkdir(parents=True, exist_ok=True)
    return d


def probe_media(path) -> dict:
    path = str(path)
    if not shutil.which("ffprobe"):
        return {}
    try:
        r = _run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                path,
            ],
            timeout=60,
        )
        data = json.loads(r.stdout or "{}")
    except Exception:
        return {}
    fmt = data.get("format") or {}
    out = {}
    try:
        out["duration_sec"] = round(float(fmt.get("duration")), 2)
    except (TypeError, ValueError):
        pass
    for s in data.get("streams") or []:
        if s.get("codec_type") == "video" and "width" in s:
            out.update(
                width=s.get("width"),
                height=s.get("height"),
                video_codec=s.get("codec_name"),
                fps=s.get("avg_frame_rate"),
            )
        elif s.get("codec_type") == "audio" and "audio_codec" not in out:
            out.update(audio_codec=s.get("codec_name"))
    return out


def ocr_image(path, timeout=120) -> str:
    tess = shutil.which("tesseract")
    if not tess:
        raise MediaAdaptError("tesseract не установлен (OCR недоступен)")
    langs = available_extractors()["tesseract_langs"]
    lang = "rus+eng" if "rus" in langs else "eng"
    r = _run([tess, str(path), "stdout", "-l", lang], timeout=timeout)
    if r.returncode != 0:
        raise MediaAdaptError(f"tesseract failed: {(r.stderr or '').strip()[:300]}")
    return (r.stdout or "").strip()


def make_image_version(path, max_dim=MAX_IMAGE_DIM) -> Path:
    """Любую картинку/первый кадр -> jpg <= max_dim (ffmpeg)."""
    src = Path(path)
    out = _adapt_dir(src) / (src.stem + ".jpg")
    if out.exists() and out.stat().st_size:
        return out
    if not shutil.which("ffmpeg"):
        raise MediaAdaptError("ffmpeg не установлен (не могу сделать image-версию)")
    vf = f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease"
    r = _run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(src),
            "-vf",
            vf,
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(out),
        ],
        timeout=180,
    )
    if r.returncode != 0 or not out.exists():
        raise MediaAdaptError(
            f"ffmpeg image convert failed: {(r.stderr or '').strip()[:300]}"
        )
    return out


def extract_frames(path, count=5) -> list[tuple[float, Path]]:
    src = Path(path)
    info = probe_media(src)
    duration = info.get("duration_sec") or 0
    outdir = _adapt_dir(src) / "frames"
    outdir.mkdir(exist_ok=True)
    fractions = [0.05, 0.3, 0.5, 0.7, 0.95][:count] if duration else [0.0] * count
    frames = []
    for i, frac in enumerate(fractions):
        ts = round(duration * frac, 2) if duration else 0.0
        out = outdir / f"frame{i}_{ts:.1f}s.jpg"
        if not out.exists():
            cmd = ["ffmpeg", "-y", "-v", "error"]
            if ts:
                cmd += ["-ss", str(ts)]
            cmd += [
                "-i",
                str(src),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({MAX_IMAGE_DIM},iw)':'min({MAX_IMAGE_DIM},ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "3",
                str(out),
            ]
            r = _run(cmd, timeout=180)
            if r.returncode != 0:
                if duration and not frames:  # seek мог не сработать у коротких файлов
                    r2 = _run(
                        [
                            "ffmpeg",
                            "-y",
                            "-v",
                            "error",
                            "-i",
                            str(src),
                            "-frames:v",
                            "1",
                            str(out),
                        ],
                        timeout=180,
                    )
                    if r2.returncode != 0:
                        raise MediaAdaptError(
                            f"ffmpeg frame extract failed: {(r.stderr or '').strip()[:300]}"
                        )
                else:
                    continue
        frames.append((ts, out))
    return frames


def extract_audio_wav(path) -> Path:
    src = Path(path)
    out = _adapt_dir(src) / (src.stem + ".16k.wav")
    if out.exists() and out.stat().st_size:
        return out
    if not shutil.which("ffmpeg"):
        raise MediaAdaptError("ffmpeg не установлен (не могу извлечь аудио)")
    r = _run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(src),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            str(out),
        ],
        timeout=600,
    )
    if r.returncode != 0:
        raise MediaAdaptError(
            f"ffmpeg audio extract failed: {(r.stderr or '').strip()[:300]}"
        )
    return out


_fw_models: dict = {}


def transcribe(path, model="base", language=None) -> dict:
    """Транскрипция аудио/видео. Движки: faster_whisper -> whisper CLI -> недоступно."""
    src = Path(path)
    wav = extract_audio_wav(src) if src.suffix.lower() != ".wav" else src
    # 1) faster_whisper (локально)
    try:
        from faster_whisper import WhisperModel  # type: ignore

        if model not in _fw_models:
            _fw_models[model] = WhisperModel(model, device="cpu", compute_type="int8")
        segments, info = _fw_models[model].transcribe(str(wav), language=language)
        text = " ".join(s.text.strip() for s in segments).strip()
        return {
            "text": text,
            "language": getattr(info, "language", None),
            "engine": f"faster_whisper:{model}",
        }
    except ImportError:
        pass
    # 2) whisper CLI
    cli = shutil.which("whisper")
    if cli:
        outdir = _adapt_dir(src) / "transcript"
        outdir.mkdir(exist_ok=True)
        cmd = [
            cli,
            str(wav),
            "--model",
            model,
            "--output_format",
            "json",
            "--output_dir",
            str(outdir),
            "--fp16",
            "False",
        ]
        if language:
            cmd += ["--language", language]
        r = _run(cmd, timeout=1800)
        jpath = outdir / (wav.stem + ".json")
        if r.returncode == 0 and jpath.exists():
            data = json.loads(jpath.read_text())
            return {
                "text": (data.get("text") or "").strip(),
                "language": data.get("language"),
                "engine": f"whisper-cli:{model}",
            }
        raise MediaAdaptError(f"whisper CLI failed: {(r.stderr or '').strip()[:300]}")
    raise TranscribeUnavailable(
        "транскрипция недоступна: не найден faster_whisper и не установлен whisper CLI. "
        "Установить локально: pip install faster-whisper  (модель скачается при первом запуске; "
        "для text-профиля это единственный способ «услышать» голос/видео)"
    )


def document_text(path) -> str:
    src = Path(path)
    if src.suffix.lower() == ".pdf":
        if not shutil.which("pdftotext"):
            raise MediaAdaptError("pdftotext не установлен (pdf-текст недоступен)")
        r = _run(["pdftotext", "-layout", str(src), "-"], timeout=180)
        if r.returncode != 0:
            raise MediaAdaptError(f"pdftotext failed: {(r.stderr or '').strip()[:300]}")
        return (r.stdout or "")[:TEXT_DOC_MAX]
    if src.suffix.lower() in TEXT_KINDS or src.suffix == "":
        data = src.read_bytes()[:TEXT_DOC_MAX]
        return data.decode("utf-8", errors="replace")
    raise MediaAdaptError(
        f"текстовой формат не поддерживается для {src.suffix or 'без расширения'}"
    )


def _img_block(path: Path) -> dict:
    import base64

    return {
        "type": "image",
        "mimeType": "image/jpeg",
        "data": base64.b64encode(Path(path).read_bytes()).decode(),
    }


def _meta_line(kind, meta, probe) -> str:
    bits = [f"media={kind}"]
    for src in (meta or {}, probe or {}):
        for k in (
            "mime",
            "name",
            "size",
            "duration_sec",
            "width",
            "height",
            "video_codec",
            "audio_codec",
            "alt",
        ):
            if src.get(k) not in (None, "") and k not in bits:
                bits.append(f"{k}={src[k]}")
    return " ".join(bits)


def adapt(
    path, kind, meta=None, vision="image", frames=5, transcribe_audio=True, ocr=True
):
    """Скачанный файл -> (content-блоки MCP, текстовый summary, артефакты).

    content — список MCP content-блоков, подходящих профилю vision.
    """
    src = Path(path)
    kind = kind or "document"
    probe = probe_media(src) if kind in ("video", "audio", "voice", "gif") else {}
    content: list[dict] = []
    notes: list[str] = []
    artifacts: list[str] = [str(src)]

    def try_transcribe() -> str:
        if not transcribe_audio:
            return ""
        try:
            t = transcribe(src)
            return t["text"]
        except TranscribeUnavailable as e:
            notes.append(str(e))
            return ""
        except Exception as e:  # noqa: BLE001 - мягкая деградация
            notes.append(f"transcription failed: {e}")
            return ""

    def try_ocr(p) -> str:
        if not ocr:
            return ""
        try:
            return ocr_image(p)
        except Exception as e:  # noqa: BLE001
            notes.append(str(e))
            return ""

    summary_head = _meta_line(kind, meta, probe)

    if kind in ("photo", "sticker"):
        if vision == "text":
            text = try_ocr(src)
            content.append(
                {
                    "type": "text",
                    "text": f"{summary_head}\nOCR: {text or '(текст не распознан)'}\nfile: {src}",
                }
            )
        else:
            try:
                img = make_image_version(src)
                artifacts.append(str(img))
                if img.stat().st_size <= MAX_IMAGE_BYTES:
                    content.append(_img_block(img))
                else:
                    notes.append(
                        f"image too large after resize ({img.stat().st_size} bytes)"
                    )
            except Exception as e:  # noqa: BLE001
                notes.append(str(e))
            text = try_ocr(src) if ocr else ""
            content.append(
                {
                    "type": "text",
                    "text": f"{summary_head}\nOCR: {text or '(нет текста)'}\nfile: {src}",
                }
            )
    elif kind in ("video", "gif", "video_note"):
        transcript = try_transcribe()
        frames_list = []
        try:
            frames_list = extract_frames(src, count=frames)
            artifacts += [str(p) for _, p in frames_list]
        except Exception as e:  # noqa: BLE001
            notes.append(f"frames unavailable: {e}")
        if vision == "text":
            parts = [summary_head]
            if transcript:
                parts.append(f"TRANSCRIPT: {transcript}")
            for ts, fp in frames_list:
                t = try_ocr(fp)
                parts.append(f"frame @{ts}s OCR: {t[:500] or '(нет текста)'}")
            parts.append(f"file: {src}")
            content.append({"type": "text", "text": "\n".join(parts)})
        elif vision == "image":
            content.append(
                {
                    "type": "text",
                    "text": summary_head
                    + (f"\nTRANSCRIPT: {transcript}" if transcript else "")
                    + f"\nВидео ниже — кадрами ({len(frames_list)} шт.), файл: {src}",
                }
            )
            for ts, fp in frames_list:
                content.append({"type": "text", "text": f"frame @{ts}s"})
                if fp.stat().st_size <= MAX_IMAGE_BYTES:
                    content.append(_img_block(fp))
        else:  # video
            poster = frames_list[0][1] if frames_list else None
            txt = (
                summary_head
                + (f"\nTRANSCRIPT: {transcript}" if transcript else "")
                + "\nMCP не имеет video-контента: постер ниже, сам файл — по пути "
                f"{src} (если хост умеет прикреплять файлы — используй его напрямую)"
            )
            if len(frames_list) > 1:
                txt += f"\nДополнительно извлечено кадров: {len(frames_list)} в {frames_list[0][1].parent}"
            content.append({"type": "text", "text": txt})
            if poster and poster.stat().st_size <= MAX_IMAGE_BYTES:
                content.append(_img_block(poster))
    elif kind in ("voice", "audio"):
        transcript = try_transcribe()
        content.append(
            {
                "type": "text",
                "text": summary_head
                + f"\nTRANSCRIPT: {transcript or '(не расшифровано, см. notes)'}\nfile: {src}",
            }
        )
    elif kind == "document":
        body = ""
        try:
            body = document_text(src)
        except Exception as e:  # noqa: BLE001
            notes.append(str(e))
        head = summary_head
        if body:
            truncated = len(body) >= TEXT_DOC_MAX
            head += f"\n--- содержимое файла{' (обрезано)' if truncated else ''} ---\n{body}"
        content.append({"type": "text", "text": head + f"\nfile: {src}"})
    else:  # webpage, geo, unknown...
        content.append({"type": "text", "text": f"{summary_head}\nfile: {src}"})

    if notes:
        content.insert(0, {"type": "text", "text": "notes: " + " | ".join(notes)})
    return content, artifacts
