import asyncio
import logging
import os
import re
import sys
import time
import traceback as tb_mod
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
_RECENT_ERR_SIGNATURES: dict[str, float] = {}
_IN_DB_LOG: bool = False

_SENSITIVE_LOG_RE = re.compile(
    r"(postgresql(?:\+asyncpg)?://[^\s\"'<>]+|AIza[0-9A-Za-z_-]{20,}|gsk_[0-9A-Za-z_-]{20,}|key=[0-9A-Za-z_-]{16,}|\b\d{8,11}:[A-Za-z0-9_-]{30,}\b)"
)


def redact_sensitive_text(text: str | None) -> str:
    if not text:
        return ""
    return _SENSITIVE_LOG_RE.sub("[REDACTED]", text)


def extract_project_location(tb_obj=None, stack_frames=None) -> str:
    """Walk traceback or call stack to find the exact file:line (func) inside university-bot."""
    frames = []
    if tb_obj is not None:
        frames = tb_mod.extract_tb(tb_obj)
    elif stack_frames is not None:
        frames = stack_frames

    proj_frames = []
    for fr in frames:
        fn = os.path.abspath(fr.filename)
        norm_fn = fn.replace("\\", "/")
        if (
            fn.startswith(_PROJECT_ROOT)
            and "/.venv/" not in norm_fn
            and "/venv/" not in norm_fn
            and "site-packages" not in norm_fn
            and os.path.basename(fn) != "logger.py"
            and not (os.path.basename(fn) == "bot.py" and fr.name == "__call__")
        ):
            rel = os.path.relpath(fn, _PROJECT_ROOT)
            proj_frames.append(f"{rel}:{fr.lineno} in {fr.name}()")
    if proj_frames:
        return " -> ".join(proj_frames[-3:])
    if frames:
        last = frames[-1]
        return f"{os.path.basename(last.filename)}:{last.lineno} in {last.name}()"
    return "unknown"


class DBErrorBridgeHandler(logging.Handler):
    """Automatically persist every logger.error / logger.exception anywhere in the bot to ErrorLog."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        global _IN_DB_LOG
        if _IN_DB_LOG:
            return
        # Avoid duplicating entries already saved explicitly with rich update context by bot.py
        if getattr(record, "skip_db_bridge", False):
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)

        rel_file = os.path.relpath(os.path.abspath(record.pathname), _PROJECT_ROOT)
        if rel_file.startswith(".."):
            rel_file = record.name
        loc = f"{rel_file}:{record.lineno} in {record.funcName}()"

        tb_text = ""
        if record.exc_info and record.exc_info[2] is not None:
            exc_type, exc_val, exc_tb = record.exc_info
            deep_loc = extract_project_location(tb_obj=exc_tb)
            if deep_loc != "unknown":
                loc = deep_loc
            tb_lines = tb_mod.format_exception(exc_type, exc_val, exc_tb)
            tb_text = "".join(tb_lines[-8:]).strip()

        # Deduplicate identical errors firing within 10s so DB never floods
        sig = f"{record.name}:{loc}:{msg[:120]}"
        now = time.monotonic()
        if len(_RECENT_ERR_SIGNATURES) > 300:
            stale = [k for k, ts in _RECENT_ERR_SIGNATURES.items() if now - ts > 60.0]
            for k in stale:
                _RECENT_ERR_SIGNATURES.pop(k, None)
        if now - _RECENT_ERR_SIGNATURES.get(sig, 0.0) < 10.0:
            return
        _RECENT_ERR_SIGNATURES[sig] = now

        msg = redact_sensitive_text(msg)
        tb_text = redact_sensitive_text(tb_text)
        detail = f"الموقع: {loc}\nالسجل: {record.name}\nالتفاصيل: {msg}"
        source = f"log:{record.name}"

        async def _persist() -> None:
            global _IN_DB_LOG
            if _IN_DB_LOG:
                return
            _IN_DB_LOG = True
            try:
                from database.crud import save_error_db
                await save_error_db(
                    source=source[:250],
                    error_text=detail[:2000],
                    user_id=getattr(record, "user_id", None),
                    traceback=tb_text[:3000] if tb_text else None,
                )
            except Exception:
                pass
            finally:
                _IN_DB_LOG = False

        try:
            loop.create_task(_persist())
        except Exception:
            pass


def setup_logger() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[
            logging.FileHandler("bot.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
            DBErrorBridgeHandler(),
        ],
    )
