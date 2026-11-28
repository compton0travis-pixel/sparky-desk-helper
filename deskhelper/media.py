"""Low-level media helpers: file kinds, ffmpeg location, probing, safe process runs."""
import json
import os
import re
import shutil
import subprocess
import threading

IS_WIN = os.name == "nt"

VIDEO_EXT = {"mp4", "mkv", "mov", "avi", "webm", "m4v", "wmv", "flv", "mpg", "mpeg", "ts", "gif"}
AUDIO_EXT = {"mp3", "wav", "flac", "ogg", "m4a", "aac", "opus", "wma"}
IMAGE_EXT = {"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"}
DOC_EXT = {"pdf"}
ZIP_EXT = {"zip"}


class OpError(Exception):
    """A problem with a plain-English message that is safe to show the user."""


class Cancelled(OpError):
    """The user cancelled; not a failure."""


def ext_of(path):
    return os.path.splitext(path)[1].lower().lstrip(".")


def kind_of(path):
    if os.path.isdir(path):
        return "folder"
    e = ext_of(path)
    if e in VIDEO_EXT:
        return "video"
    if e in AUDIO_EXT:
        return "audio"
    if e in IMAGE_EXT:
        return "image"
    if e in DOC_EXT:
        return "pdf"
    if e in ZIP_EXT:
        return "zip"
    return "unknown"


def fmt_time(s):
    s = float(s)
    h, r = divmod(int(s), 3600)
    m, sec = divmod(r, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fmt_size(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


_ff_cache = {}


def find_tool(name, cfg=None):
    """ffmpeg/ffprobe: config path, app bin/, PATH. Returns path or None."""
    cfg = cfg or {}
    key = (name, cfg.get("ffmpeg_path", ""), cfg.get("_app_dir", ""))
    if key in _ff_cache:
        return _ff_cache[key]
    exe = name + (".exe" if IS_WIN else "")
    cands = []
    cp = cfg.get("ffmpeg_path", "")
    if cp:
        cands.append(os.path.join(cp, exe) if os.path.isdir(cp) else os.path.join(os.path.dirname(cp), exe))
    if cfg.get("_app_dir"):
        cands.append(os.path.join(cfg["_app_dir"], "bin", exe))
    if IS_WIN:   # winget-installed ffmpeg (not always on PATH)
        import glob
        la = os.environ.get("LOCALAPPDATA", "")
        cands += sorted(glob.glob(os.path.join(la, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "*", "bin", exe)), reverse=True)
    found = next((c for c in cands if os.path.isfile(c)), None) or shutil.which(name)
    _ff_cache[key] = found
    return found


def require_tool(name, cfg):
    p = find_tool(name, cfg)
    if not p:
        raise OpError(f"{name} wasn't found. Run Setup.bat (it fetches ffmpeg) or put {name}.exe in the app's bin folder.")
    return p


def _popen_kwargs(cfg, low_priority=True):
    kw = {}
    low = low_priority and (cfg or {}).get("low_priority", True)
    if IS_WIN:
        flags = 0x08000000  # CREATE_NO_WINDOW
        if low:
            flags |= 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
        kw["creationflags"] = flags
    elif low:
        kw["preexec_fn"] = lambda: os.nice(10)
    return kw


def run_capture(args, cfg, timeout=120, low_priority=True):
    """Run a list-form command (never a shell string): (rc, stdout, stderr)."""
    p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                       stdin=subprocess.DEVNULL, **_popen_kwargs(cfg, low_priority))
    return p.returncode, p.stdout, p.stderr


def run_ffmpeg(args, cfg, duration=None, progress=None, cancel=None):
    """ffmpeg at below-normal priority with limited threads; progress 0..1; raises OpError."""
    exe = require_tool("ffmpeg", cfg)
    full = [exe, "-hide_banner", "-nostdin", "-v", "error", "-threads", str(int(cfg.get("ffmpeg_threads", 4))),
            "-progress", "pipe:1", "-nostats"] + list(args)
    proc = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                            stdin=subprocess.DEVNULL, **_popen_kwargs(cfg))
    err_buf = []
    t = threading.Thread(target=lambda: err_buf.append(proc.stderr.read()), daemon=True)
    t.start()
    cancelled = False
    for line in proc.stdout:
        if cancel is not None and cancel.is_set():
            cancelled = True
            proc.terminate()
            break
        if progress and duration and line.startswith("out_time_us="):
            try:
                progress(min(0.99, int(line.split("=")[1]) / 1e6 / duration))
            except (ValueError, ZeroDivisionError):
                pass
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
    t.join(timeout=2)
    if cancelled:
        raise Cancelled("Cancelled.")
    if proc.returncode != 0:
        msg = (err_buf[0] if err_buf else "").strip().splitlines()
        raise OpError("ffmpeg failed: " + (" | ".join(msg[-3:])[:400] if msg else "unknown error"))
    if progress:
        progress(1.0)


def probe(path, cfg):
    """dict: has_video/has_audio/width/height/duration/fps/vstream/astream/streams/format."""
    exe = require_tool("ffprobe", cfg)
    rc, out, err = run_capture([exe, "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                               cfg, timeout=60, low_priority=False)
    if rc != 0:
        raise OpError("That file doesn't look like readable media: " + (err.strip().splitlines() or ["unknown"])[-1][:200])
    d = json.loads(out or "{}")
    info = {"streams": d.get("streams", []), "format": d.get("format", {})}
    v = next((s for s in info["streams"] if s.get("codec_type") == "video"
              and not s.get("disposition", {}).get("attached_pic", 0)), None)
    a = next((s for s in info["streams"] if s.get("codec_type") == "audio"), None)
    info.update(has_video=v is not None, has_audio=a is not None, vstream=v, astream=a)
    w = h = 0
    fps = None
    if v:
        w, h = int(v.get("width", 0)), int(v.get("height", 0))
        rot = 0
        try:
            rot = int(float(v.get("tags", {}).get("rotate", 0)))
        except (ValueError, TypeError):
            pass
        for sd in v.get("side_data_list", []) or []:
            if "rotation" in sd:
                rot = int(float(sd["rotation"]))
        if abs(rot) % 180 == 90:
            w, h = h, w
        m = re.match(r"(\d+)/(\d+)", v.get("avg_frame_rate", "") or "")
        if m and int(m.group(2)):
            fps = int(m.group(1)) / int(m.group(2))
    info.update(width=w, height=h, fps=fps)
    try:
        info["duration"] = float(info["format"].get("duration") or 0)
    except ValueError:
        info["duration"] = 0.0
    return info


def stream_duration(stream):
    try:
        return float(stream.get("duration"))
    except (TypeError, ValueError):
        return None


def even(n):
    return max(2, int(n) // 2 * 2)


def unique_path(path):
    """Never overwrite: add _2, _3... if the file already exists."""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    i = 2
    while os.path.exists(f"{stem}_{i}{ext}"):
        i += 1
    return f"{stem}_{i}{ext}"
