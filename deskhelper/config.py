"""Config: defaults merged with an optional config.json in the app folder."""
import copy
import json
import os

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULTS = {
    "ollama_url": "http://127.0.0.1:11434",
    "model": "qwen2.5:3b-instruct",
    "use_llm": True,            # only used when the rule parser can't read a request
    "force_cpu": True,          # sends num_gpu=0 so the model never touches the GPU
    "num_ctx": 4096,
    "keep_alive": "30s",        # model is unloaded 30 s after the last request
    "llm_threads": 4,
    "llm_timeout_s": 90,
    "ollama_autostart": True,   # start `ollama serve` (hidden) if it isn't running
    "ffmpeg_path": "",          # blank = auto-locate (app bin/, then PATH)
    "ffmpeg_threads": 4,
    "low_priority": True,       # ffmpeg runs at below-normal priority
    "always_on_top": True,
    "toggle_hotkey": "ctrl+alt+s",   # show/hide Sparky (global on Windows)
    "character": "sparky",       # folder name under characters/
    "characters_dir": "characters",
    "sprite_scale": 2,
    "quips": True,
    "library": {                 # Media Librarian jobs (set real paths in config.json)
        "films_dir": "",         # e.g. "D:\\Media\\Films" — required for organize_films
        "death_row": "",         # e.g. "D:\\Media\\Replaced originals" — required for fix_audio / fix_aspect
        "drives": [],            # empty = auto-detect attached drives (drive_space)
        "protected": ["music", "original audio"],
    },
    "dictation": {
        "enabled": True,
        "model": "base.en",     # tiny.en / base.en / tiny / base
        "hotkey": "F9",         # hold to talk (global on Windows, in-window elsewhere)
        "global_hotkey": True,
        "idle_unload_s": 60,
        "max_seconds": 30,
        "threads": 4,
        "language": "en",
    },
}


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def config_path(app_dir=None):
    return os.path.join(app_dir or APP_DIR, "config.json")


def load_config(app_dir=None):
    cfg = copy.deepcopy(DEFAULTS)
    p = config_path(app_dir)
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _merge(cfg, data)
        except Exception:
            pass  # a broken config.json should never stop the app
    cfg["_app_dir"] = app_dir or APP_DIR
    return cfg


def save_value(key, value, app_dir=None):
    """Persist one top-level key into config.json (keeps the user's other edits)."""
    p = config_path(app_dir)
    data = {}
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception:
            data = {}
    data[key] = value
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
