"""Shared logging setup: console + rotating UTF-8 file log with secret redaction.

Every entry point (CLI, dashboard, scheduler, watcher) calls :func:`configure_logging`, which
writes to ``output/logs/workbench.log`` (5 MB x 5 rotations by default). A redaction filter is
attached to every handler so API keys, bearer tokens, cookies and the dashboard token never reach
the console or disk, even if a third-party library logs them.
"""

from __future__ import annotations

import logging
import re
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5
REDACTED = "***"

# Generic patterns that look like credentials, regardless of where they came from.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # OpenAI / DeepSeek / Moonshot style keys
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "sk-" + REDACTED),
    # Authorization headers
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{8,}"), r"\1 " + REDACTED),
    # key=value / key: value / "key": "value" for sensitive names
    (
        re.compile(
            r"""(?ix)
            (["']?\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?code|secret|password|passwd|
            token|cookies?|set-cookie|x-workbench-token|web_session|sessionid|session_id|a1|webid|
            ttwid|passport_csrf_token|sid_tt|sid_guard|uid_tt|msToken|odin_tt|wewe_auth_code|
            workbench_mc_cookies)["']?\s*[:=]\s*)
            (?:"[^"]*"|'[^']*'|[^\s,;&]+)
            """
        ),
        r"\1" + REDACTED,
    ),
]

_extra_secrets: set[str] = set()
_secrets_lock = threading.Lock()


def register_secret(*values: str | None) -> None:
    """Remember exact secret values (e.g. the configured LLM key) so they are always masked."""
    with _secrets_lock:
        for value in values:
            cleaned = (value or "").strip()
            if len(cleaned) >= 6:
                _extra_secrets.add(cleaned)


def redact_secrets(text: str) -> str:
    """Mask anything that looks like a credential in ``text``."""
    if not text:
        return text
    out = str(text)
    with _secrets_lock:
        known = sorted(_extra_secrets, key=len, reverse=True)
    for secret in known:
        if secret in out:
            out = out.replace(secret, REDACTED)
    for pattern, repl in _PATTERNS:
        out = pattern.sub(repl, out)
    return out


class SecretRedactingFilter(logging.Filter):
    """Logging filter that renders the record once and redacts secrets from it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = redact_secrets(message)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        if cleaned != message or record.args:
            record.msg = cleaned
            record.args = None
        return True


class _DropAccessLogFilter(logging.Filter):
    """Keep per-request uvicorn access lines (dashboard polls every few seconds) out of the file."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.name == "uvicorn.access" and record.levelno < logging.WARNING)


def _marked(handler: logging.Handler) -> bool:
    return bool(getattr(handler, "_workbench_handler", False))


def configure_logging(
    log_dir: Path | str | None = None,
    *,
    verbose: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    console: bool = True,
    secrets: Iterable[str | None] = (),
) -> Path | None:
    """Configure root logging once per process (idempotent). Returns the log file path."""
    register_secret(*secrets)
    root = logging.getLogger()
    level = logging.DEBUG if verbose else logging.INFO
    root.setLevel(level)
    formatter = logging.Formatter(LOG_FORMAT)
    redactor = SecretRedactingFilter()

    # Drop handlers we installed previously so re-configuration (tests, menu re-entry) is clean.
    for handler in list(root.handlers):
        if _marked(handler):
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    if console:
        stream = logging.StreamHandler()
        stream.setLevel(level)
        stream.setFormatter(formatter)
        stream.addFilter(redactor)
        stream._workbench_handler = True  # type: ignore[attr-defined]
        root.addHandler(stream)

    log_file: Path | None = None
    if log_dir is not None:
        directory = Path(log_dir)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            log_file = directory / "workbench.log"
            file_handler = RotatingFileHandler(
                log_file,
                maxBytes=max(64 * 1024, int(max_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding="utf-8",
                delay=True,
            )
            file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
            file_handler.setFormatter(formatter)
            file_handler.addFilter(redactor)
            file_handler.addFilter(_DropAccessLogFilter())
            file_handler._workbench_handler = True  # type: ignore[attr-defined]
            root.addHandler(file_handler)
        except OSError as exc:  # read-only disk etc. -> keep console logging only
            log_file = None
            logging.getLogger(__name__).warning("无法写入日志目录 %s: %s", directory, exc)

    # Keep chatty libraries out of the file: dashboard polling would otherwise flood it.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    for noisy in ("httpx", "httpcore", "openai._base_client", "apscheduler.executors.default"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return log_file


def configure_from_settings(settings: object, *, verbose: bool = False, console: bool = True) -> Path | None:
    """Convenience wrapper that reads log location/size and known secrets from Settings."""
    log_dir = getattr(settings, "log_path", None)
    return configure_logging(
        log_dir,
        verbose=verbose,
        max_bytes=int(getattr(settings, "log_max_bytes", DEFAULT_MAX_BYTES)),
        backup_count=int(getattr(settings, "log_backup_count", DEFAULT_BACKUP_COUNT)),
        console=console,
        secrets=(getattr(settings, "llm_api_key", ""),),
    )
