"""Settings in .env next to the project: API keys, session path, proxy."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
SESSIONS_DIR = ROOT / "sessions"
ORDERS_FILE = ROOT / "orders.json"

KEYS = ("API_ID", "API_HASH", "MRKT_SESSION", "MRKT_PROXY")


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
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")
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
