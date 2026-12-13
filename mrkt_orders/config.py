"""Settings in .env next to the project: API keys, session path, proxy."""
import json
import logging
import os
import stat
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
SESSIONS_DIR = ROOT / "sessions"
ORDERS_FILE = ROOT / "orders.json"

KEYS = ("API_ID", "API_HASH", "MRKT_SESSION", "MRKT_PROXY")
log = logging.getLogger("mrkt_orders")


def atomic_write(path, text: str):
    """The whole file or nothing: a crash, a restart or a full disk in the middle of a
    write leaves the old file as it was, never half of one. Keeps the file's permissions."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def save_state(file, cfg: dict) -> str | None:
    """Write a settings/state dict (without its "_file" key) to JSON. Never raises: a full
    disk must not stop trading. -> None, or what went wrong.
    dict() and the C json encoder run without letting other threads in, so a worker thread
    changing the state at the same moment cannot break the snapshot."""
    try:
        data = dict(cfg)
        data.pop("_file", None)
        snap = json.loads(json.dumps(data, ensure_ascii=False))
        atomic_write(file, json.dumps(snap, ensure_ascii=False, indent=1))
    except Exception as e:
        log.warning("cannot save %s: %s: %s", file, type(e).__name__, e)
        return f"{type(e).__name__}: {e}"
    return None


def load_dotenv():
    """KEY=VALUE lines from ./.env and <project>/.env; real environment variables win."""
    for path in (Path(".env"), ENV_FILE):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for ln in lines:
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def save_env(updates: dict):
    """Write keys into <project>/.env, keeping other lines; None removes a key."""
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = ["# Настройки mrkt_orders. Файл секретный — никому не отправляй."]
    left = dict(updates)
    out = []
    for ln in lines:
        key = ln.split("=", 1)[0].strip() if "=" in ln and not ln.lstrip().startswith("#") else None
        if key in left:
            val = left.pop(key)
            if val is not None:
                out.append(f"{key}={val}")
            continue
        out.append(ln)
    out += [f"{k}={v}" for k, v in left.items() if v is not None]
    atomic_write(ENV_FILE, "\n".join(out) + "\n")
    for k, v in updates.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = str(v)


def resolve_session(path: str | None) -> str | None:
    """Session path as given, or relative to the project folder."""
    if not path:
        return None
    p = Path(path)
    if p.is_absolute() or p.exists() or Path(path + ".session").exists():
        return str(p)
    return str(ROOT / p)


def session_exists(path: str | None) -> bool:
    if not path:
        return False
    p = Path(path)
    return p.exists() or Path(str(p) + ".session").exists()
