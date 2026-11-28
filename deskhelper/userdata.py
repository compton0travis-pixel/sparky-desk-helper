"""Per-user settings kept OUT of the app folder (never shipped): window position, character,
Jellyfin URL/key. Windows: %LOCALAPPDATA%\\DeskHelper\\user.json"""
import json
import os


def user_dir():
    base = os.environ.get("DESKHELPER_HOME")
    if not base:
        base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "DeskHelper")
    os.makedirs(base, exist_ok=True)
    return base


def _path():
    return os.path.join(user_dir(), "user.json")


def load():
    try:
        with open(_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save(**kw):
    d = load()
    d.update(kw)
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, _path())
    try:
        os.chmod(_path(), 0o600)
    except OSError:
        pass


def log_path():
    return os.path.join(user_dir(), "deskhelper.log")


def log(msg):
    """Append a line to the log. Callers must never pass secrets; keys are scrubbed anyway."""
    try:
        key = load().get("jellyfin_key")
        if key:
            msg = str(msg).replace(key, "***")
        with open(log_path(), "a", encoding="utf-8") as f:
            f.write(msg.rstrip() + "\n")
    except Exception:
        pass
