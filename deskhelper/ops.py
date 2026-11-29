"""The fixed whitelist of operations, their parameters, and strict validation.

Nothing outside SPEC can ever run. The model or rule parser only produces
{"op": name, "params": {...}}, and it must pass validate()."""
import re

from .media import OpError

ALL_FORMATS = {"mp4", "mkv", "webm", "mov", "avi", "gif", "mp3", "wav", "flac", "ogg", "m4a", "aac",
               "png", "jpg", "webp", "bmp", "tiff"}
AUDIO_OUT = {"mp3", "wav", "flac", "ogg", "m4a", "aac"}
FORMAT_ALIASES = {"jpeg": "jpg", "tif": "tiff", "ogv": "ogg", "oga": "ogg"}


class ValidationError(OpError):
    pass


def _num(v, lo, hi, name):
    try:
        if isinstance(v, bool):
            raise ValueError
        f = float(v)
    except (TypeError, ValueError):
        raise ValidationError(f"'{name}' must be a number")
    if not (lo <= f <= hi):
        raise ValidationError(f"'{name}' must be between {lo} and {hi}")
    return f


def _int(v, lo, hi, name):
    return int(round(_num(v, lo, hi, name)))


def _enum(v, values, name):
    s = str(v).strip().lower().lstrip(".")
    s = FORMAT_ALIASES.get(s, s)
    if s not in values:
        raise ValidationError(f"'{name}' must be one of: {', '.join(sorted(values))}")
    return s


def _ratio(v):
    m = re.fullmatch(r"\s*(\d{1,3})\s*[:/xX]\s*(\d{1,3})\s*", str(v))
    if not m or int(m.group(1)) == 0 or int(m.group(2)) == 0:
        raise ValidationError("'ratio' must look like 16:9")
    return f"{int(m.group(1))}:{int(m.group(2))}"


def _lib_ratio(v):
    r = _ratio(v)
    if r not in ("16:9", "4:3"):
        raise ValidationError("'ratio' must be 16:9 or 4:3")
    return r


def _degrees(v):
    try:
        d = int(float(v)) % 360
    except (TypeError, ValueError):
        raise ValidationError("'degrees' must be 90, 180 or 270")
    if d not in (90, 180, 270):
        raise ValidationError("'degrees' must be 90, 180 or 270")
    return d


def N(lo, hi, name):
    return lambda v: _num(v, lo, hi, name)


def I(lo, hi, name):
    return lambda v: _int(v, lo, hi, name)


def E(values, name):
    return lambda v: _enum(v, values, name)


VID_IMG = {"video", "image"}
# name -> (accepted file kinds, {param: (checker, required, default)}, help)
SPEC = {
    "convert": ({"video", "audio", "image"}, {"format": (E(ALL_FORMATS, "format"), True, None)}, "convert to another format"),
    "crop_aspect": (VID_IMG, {"ratio": (_ratio, True, None)}, "centre-crop to an aspect ratio"),
    "crop_box": (VID_IMG, {"w": (I(2, 20000, "w"), True, None), "h": (I(2, 20000, "h"), True, None),
                           "x": (I(0, 20000, "x"), False, None), "y": (I(0, 20000, "y"), False, None)},
                 "crop to w x h pixels (centred unless x,y given)"),
    "crop_black_bars": (VID_IMG, {}, "detect and remove black bars"),
    "zoom": (VID_IMG, {"factor": (N(1.0, 8.0, "factor"), False, 2.0), "cx": (N(0, 1, "cx"), False, 0.5),
                       "cy": (N(0, 1, "cy"), False, 0.5)}, "zoom in on a point (cx,cy 0..1, default centre)"),
    "speed": ({"video", "audio"}, {"factor": (N(0.1, 8.0, "factor"), True, None)}, "change speed (0.5 half, 2 double)"),
    "resize": (VID_IMG, {"short_side": (I(16, 8000, "short_side"), False, None), "width": (I(16, 8000, "width"), False, None),
                         "height": (I(16, 8000, "height"), False, None), "percent": (N(1, 400, "percent"), False, None)},
               "resize keeping aspect; exactly one of short_side, width, height, percent"),
    "extract_audio": ({"video"}, {"format": (E(AUDIO_OUT, "format"), False, "mp3")}, "save the audio track"),
    "gif": ({"video"}, {"start": (N(0, 86400, "start"), False, 0.0), "end": (N(0, 86400, "end"), False, None),
                        "fps": (I(1, 30, "fps"), False, 12), "width": (I(64, 1920, "width"), False, 480)},
            "animated GIF from a time range"),
    "rotate": (VID_IMG, {"degrees": (_degrees, True, None)}, "rotate clockwise 90/180/270"),
    "flip": (VID_IMG, {"direction": (E({"horizontal", "vertical"}, "direction"), True, None)}, "mirror"),
    "compress": (VID_IMG, {"target_mb": (N(0.05, 20000, "target_mb"), False, None)}, "shrink the file, optionally under N MB"),
    "trim": ({"video", "audio"}, {"start": (N(0, 86400, "start"), False, None), "end": (N(0, 86400, "end"), False, None)},
             "keep only a time range"),
    # ---- library jobs (Media Librarian) ----
    "probe": ({"video", "audio"}, {}, "resolution class, codecs, duration, problems"),
    "fix_audio_compat": ({"video"}, {}, "Chromecast fix: Opus/DTS audio -> EAC3/AAC, verify, swap, original -> the replaced-originals folder"),
    "fix_aspect": ({"video"}, {"ratio": (_lib_ratio, True, None)}, "fix squished rips (stream copy, verify, swap, original -> the replaced-originals folder)"),
    "detect_bars": ({"video"}, {}, "detect black bars at 3 points (report only)"),
    "verify_upscale": ({"video"}, {}, "check durations, frame rate, size of an upscale (report only)"),
    "organize_films": ({"video"}, {}, "move scene-named films into Films/<Title> (<Year>)/"),
    "drive_space": ({"none"}, {}, "free space on library drives"),
    "jf_refresh": ({"none"}, {}, "ask Jellyfin to rescan (needs the Jellyfin key; beta)"),
}
LIBRARY_OPS = {"probe", "fix_audio_compat", "fix_aspect", "detect_bars", "verify_upscale",
               "organize_films", "drive_space", "jf_refresh"}
NO_FILE_OPS = {"drive_space", "jf_refresh"}
# library ops that move/replace files: preview shows the exact moves first
MOVING_OPS = {"fix_audio_compat", "fix_aspect", "organize_films"}


FRIENDLY = {"convert": "convert", "crop_aspect": "crop", "crop_box": "crop", "crop_black_bars": "black-bar crop",
            "zoom": "zoom", "speed": "speed change", "resize": "resize", "extract_audio": "audio extract", "gif": "GIF",
            "rotate": "rotate", "flip": "flip", "compress": "compress", "trim": "trim", "probe": "file check",
            "fix_audio_compat": "audio fix", "fix_aspect": "aspect fix", "detect_bars": "bar detection",
            "verify_upscale": "upscale check", "organize_films": "organize", "drive_space": "drive space",
            "jf_refresh": "Jellyfin rescan"}


def friendly(op):
    return FRIENDLY.get(op, str(op).replace("_", " "))


# ---------------- expansion toolset ----------------
def S(maxlen, pattern=None, name="text"):
    def chk(v):
        s = str(v).strip()
        if not s or len(s) > maxlen or any(ord(c) < 32 for c in s):
            raise ValidationError(f"'{name}' must be 1-{maxlen} printable characters")
        if pattern and not re.fullmatch(pattern, s):
            raise ValidationError(f"'{name}' has characters I won't accept")
        return s
    return chk


def B(v):
    if isinstance(v, bool):
        return v
    if str(v).lower() in ("true", "yes", "1"):
        return True
    if str(v).lower() in ("false", "no", "0"):
        return False
    raise ValidationError("expected true or false")


def _pages(v):
    s = str(v).replace(" ", "")
    if not re.fullmatch(r"\d{1,4}(-\d{1,4})?(,\d{1,4}(-\d{1,4})?){0,20}", s):
        raise ValidationError("'pages' must look like 1-3,5")
    return s


NAME_SAFE = r"[^<>:\"/\\|?*\x00-\x1f]+"
FILTERS = {"grayscale", "sepia", "blur", "sharpen", "invert", "auto_contrast", "brighten", "darken", "contrast"}
RENAME_MODES = {"lower", "upper", "title", "spaces_to_underscores", "underscores_to_spaces", "clean", "prefix",
                "suffix", "replace", "number", "date_prefix"}
RAND_KINDS = {"coin", "dice", "number", "password", "uuid"}
UNIT_RE = r"[A-Za-z\u00b0]{1,12}"
AV = {"video", "audio"}
T = {
    # --- media & shorts ---
    "shorts": ({"video"}, {"start": (N(0, 86400, "start"), False, None), "end": (N(0, 86400, "end"), False, None),
                           "mode": (E({"blur", "crop"}, "mode"), False, "blur")}, "vertical 1080x1920 Short (blur-fill or centre-crop), max 60 s"),
    "frame": ({"video"}, {"at": (N(0, 86400, "at"), False, None)}, "save one frame as a PNG"),
    "mute": ({"video"}, {}, "remove the audio track (video is not re-encoded)"),
    "volume": (AV, {"factor": (N(0.05, 8, "factor"), True, None)}, "louder/quieter (1.5 = 50% louder)"),
    "normalize": (AV, {}, "even out loudness (EBU R128)"),
    "trim_silence": ({"audio"}, {}, "cut silence from the start and long gaps"),
    "strip_metadata": ({"video", "audio", "image"}, {}, "remove tags / EXIF / GPS from a copy"),
    "remux_chromecast": ({"video"}, {}, "Chromecast-safe MKV copy (original untouched)"),
    "concat": ({"folder"}, {}, "join all videos (or all audio files) in a folder in name order"),
    # --- images ---
    "image_filter": ({"image"}, {"name": (E(FILTERS, "name"), True, None), "amount": (N(0.2, 30, "amount"), False, None)},
                     "grayscale / sepia / blur / sharpen / invert / auto-contrast / brighten / darken / contrast"),
    "add_text": ({"image"}, {"text": (S(80, None, "text"), True, None), "position": (E({"top", "center", "bottom"}, "position"), False, "bottom"),
                             "size": (N(3, 30, "size"), False, 7)}, "stamp a caption on an image"),
    "contact_sheet": ({"folder"}, {}, "one JPG thumbnail grid of a folder's images"),
    "images_to_pdf": ({"folder"}, {}, "all images in a folder -> one PDF"),
    # --- documents ---
    "pdf_merge": ({"folder"}, {}, "merge all PDFs in a folder (name order)"),
    "pdf_extract": ({"pdf"}, {"pages": (_pages, True, None)}, "new PDF with just those pages"),
    "pdf_split": ({"pdf"}, {}, "one PDF per page, in a new folder"),
    "pdf_text": ({"pdf"}, {}, "pull the text out into a .txt"),
    "pdf_info": ({"pdf"}, {}, "pages and properties (read-only)"),
    # --- files ---
    "zip_folder": ({"folder"}, {}, "zip a folder (new .zip next to it)"),
    "unzip": ({"zip"}, {}, "extract into a new folder (never overwrites)"),
    "bulk_rename": ({"folder"}, {"mode": (E(RENAME_MODES, "mode"), True, None), "text": (S(40, NAME_SAFE, "text"), False, None),
                                 "with": (S(40, NAME_SAFE, "with"), False, None)}, "rename every file in a folder by a rule (dry-run first)"),
    "find_duplicates": ({"folder"}, {"recursive": (B, False, False)}, "list identical files (read-only)"),
    "move_duplicates": ({"folder"}, {"recursive": (B, False, False)}, "move extra copies to _duplicates (never deletes)"),
    "organize_files": ({"folder"}, {"by": (E({"type", "date"}, "by"), False, "type")}, "sort a folder into Images/Videos/... or by month"),
    "largest_files": ({"folder"}, {}, "biggest files and folders (read-only)"),
    "find_files": ({"folder"}, {"name": (S(60, NAME_SAFE, "name"), False, None), "ext": (S(5, r"[A-Za-z0-9]+", "ext"), False, None),
                                "min_mb": (N(0, 100000, "min_mb"), False, None), "newer_days": (N(0, 3650, "newer_days"), False, None)},
                   "search a folder by name / type / size / age (read-only)"),
    "file_hash": ({"video", "audio", "image", "pdf", "zip", "unknown"}, {"algo": (E({"sha256", "md5", "sha1"}, "algo"), False, "sha256")},
                  "checksum of a file"),
    # --- read-only PC helper ---
    "pc_status": ({"none"}, {}, "CPU, RAM, uptime, disks"),
    "pc_temps": ({"none"}, {}, "GPU temperature/load (nvidia-smi) and CPU temp if Windows exposes it"),
    "kernel_power": ({"none"}, {"days": (I(1, 365, "days"), False, 30)}, "count Kernel-Power 41 (unexpected shutdown) events"),
    "temp_files": ({"none"}, {}, "how big the Temp folders are (never deletes)"),
    "top_processes": ({"none"}, {}, "what's using the most memory"),
    "net_check": ({"none"}, {}, "internet reachable? ping, local IP"),
    "pc_health": ({"none"}, {"what": (E({"all", "status", "cpu", "ram", "gpu", "temps", "disks", "network", "processes", "uptime", "crashes", "why"}, "what"), False, "all"),
                             "sort": (E({"both", "cpu", "ram"}, "sort"), False, "both")},
                  "how's the PC: CPU/per-core, RAM, GPU+VRAM+what uses it, temps, disks+health, network+ping, top processes, uptime, crashes"),
    # --- quick utils ---
    "calc": ({"none"}, {"expr": (S(80, r"[0-9+\-*/().%\sof^]+", "expr"), True, None)}, "calculator"),
    "units": ({"none"}, {"value": (N(-1e12, 1e12, "value"), True, None), "from": (S(12, UNIT_RE, "from"), True, None),
                         "to": (S(12, UNIT_RE, "to"), True, None)}, "unit converter"),
    "timer": ({"none"}, {"seconds": (N(1, 86400, "seconds"), True, None), "label": (S(40, None, "label"), False, None)}, "timer / reminder"),
    "clock": ({"none"}, {"until": (S(10, r"\d{4}-\d{2}-\d{2}", "until"), False, None)}, "time, date, days until a date"),
    "random": ({"none"}, {"kind": (E(RAND_KINDS, "kind"), True, None), "a": (N(-1e9, 1e9, "a"), False, None),
                          "b": (N(-1e9, 1e9, "b"), False, None)}, "coin / dice / number / password / uuid"),
}
SPEC.update(T)
TOOL_OPS = set(T)
FOLDER_OPS = {n for n, v in SPEC.items() if v[0] == {"folder"}}
NO_FILE_OPS |= {n for n, v in T.items() if v[0] == {"none"}}
# ops that read files but never change anything
READ_ONLY_OPS = {"probe", "detect_bars", "verify_upscale", "drive_space", "pdf_info", "find_duplicates", "largest_files",
                 "find_files", "file_hash", "pc_status", "pc_temps", "pc_health", "kernel_power", "temp_files", "top_processes",
                 "net_check", "calc", "units", "clock", "random", "timer"}
MOVING_OPS |= {"bulk_rename", "move_duplicates", "organize_files"}

# ---------------- generic file/PC primitives (v5): the model and rules compose these ----------------
def PATHP(name="path"):
    return S(400, r"[^\x00-\x1f*?<>|\"]+", name)


def LT(maxlen, name="text"):
    def chk(v):
        s = str(v).replace("\r", "")
        if not s.strip() or len(s) > maxlen or any(ord(c) < 32 and c not in "\n\t" for c in s):
            raise ValidationError(f"'{name}' must be 1-{maxlen} characters of plain text")
        return s
    return chk


X = {
    "list_dir": ({"none"}, {"path": (PATHP(), False, None)}, "show what's in a folder (read-only)"),
    "read_file": ({"none"}, {"path": (PATHP(), False, None), "question": (S(200, None, "question"), False, None)},
                  "read a PDF, Word (.docx) or text file; with a question, find the answer in it (read-only)"),
    "search_files": ({"none"}, {"query": (S(100, None, "query"), True, None), "where": (PATHP("where"), False, None), "content": (B, False, True)},
                     "find files by name and by what's inside them (read-only; default places: Desktop, Documents, Downloads)"),
    "smart_organize": ({"none"}, {"path": (PATHP(), False, None), "by": (E({"content", "type", "none"}, "by"), False, "content"), "rename": (B, False, False)},
                       "sort a folder's loose files into topic folders by reading them (type folders as fallback); optional rename from content; undoable"),
    "undo_organize": ({"none"}, {}, "put back the files from the last smart_organize"),
    "make_folder": ({"none"}, {"path": (PATHP(), True, None)}, "create a folder (a name goes inside the current folder, or give a full path)"),
    "copy": ({"none"}, {"src": (PATHP("src"), False, None), "dest": (PATHP("dest"), True, None)}, "copy a file or folder (never overwrites)"),
    "move": ({"none"}, {"src": (PATHP("src"), False, None), "dest": (PATHP("dest"), True, None)}, "move a file or folder (never overwrites or deletes)"),
    "rename": ({"none"}, {"src": (PATHP("src"), False, None), "new_name": (S(150, NAME_SAFE, "new_name"), True, None)}, "rename one file or folder"),
    "write_text_file": ({"none"}, {"name": (S(150, NAME_SAFE, "name"), False, None), "folder": (PATHP("folder"), False, None), "text": (LT(20000), True, None)},
                        "create a new .txt/.md/.csv/.log/.json file with this text (never overwrites)"),
    "append_note": ({"none"}, {"text": (LT(2000), True, None), "file": (PATHP("file"), False, None)}, "add a dated line to a notes .txt/.md (default Documents\\Sparky Notes.txt)"),
    "save_transcript": ({"none"}, {"folder": (PATHP("folder"), False, None)}, "save this conversation as a text file (default: Desktop)"),
    "open_path": ({"none"}, {"path": (PATHP(), False, None)}, "open a file or folder with its normal app (never programs/scripts)"),
    "launch_app": ({"none"}, {"name": (S(60, None, "name"), True, None)}, "start a Windows tool or a Start Menu app by name"),
    "drive_usage": ({"none"}, {"path": (PATHP(), False, None)}, "free space on every drive; with a path, the biggest folders in it (read-only)"),
    "crash_explain": ({"none"}, {"days": (I(1, 365, "days"), False, 30)}, "explain recent crashes/power-offs from Event Viewer (read-only)"),
    "rolling_log": ({"none"}, {"action": (E({"on", "off", "status"}, "action"), True, None)}, "turn the light load/temperature log on or off (off by default)"),
    "cast_check": ({"none"}, {"path": (PATHP(), False, None)}, "will this video direct-play on a Chromecast Ultra? (ffprobe; read-only)"),
    "shutdown_pc": ({"none"}, {"delay": (I(10, 86400, "delay"), False, 60)}, "shut the PC down after a warning delay (needs confirmation)"),
    "abort_shutdown": ({"none"}, {}, "cancel a pending shutdown"),
}
SPEC.update(X)
FS_OPS = {"list_dir", "read_file", "search_files", "smart_organize", "undo_organize", "make_folder", "copy", "move", "rename",
          "write_text_file", "append_note", "save_transcript", "open_path", "launch_app", "drive_usage", "crash_explain", "rolling_log",
          "cast_check", "shutdown_pc", "abort_shutdown"}
TOOL_OPS |= set(X)
NO_FILE_OPS |= set(X)
READ_ONLY_OPS |= {"list_dir", "read_file", "search_files", "drive_usage", "crash_explain", "cast_check", "abort_shutdown"}
MOVING_OPS |= {"smart_organize", "undo_organize", "move", "copy", "rename"}
# ops that can be chained into one multi-step plan with a single preview
COMPOSABLE_OPS = {"make_folder", "copy", "move", "rename", "write_text_file", "append_note", "open_path", "launch_app", "smart_organize"}

# ---------------- v6 abilities (logic in extras.py / reminders.py) ----------------
CLOCK_AT = r"(?:\d{4}-\d{2}-\d{2} )?\d{2}:\d{2}"      # 'HH:MM' (next time it is that) or 'YYYY-MM-DD HH:MM'
X6 = {
    "why_slow": ({"none"}, {}, "why is the PC slow, loud or hot: one sentence naming the top CPU/RAM/GPU/disk culprit and what to do (read-only)"),
    "alerts": ({"none"}, {"action": (E({"on", "off", "status", "set"}, "action"), False, None), "cpu_temp": (N(40, 110, "cpu_temp"), False, None),
                          "gpu_temp": (N(40, 110, "gpu_temp"), False, None), "fan_pct": (N(20, 100, "fan_pct"), False, None),
                          "cooldown_min": (I(1, 240, "cooldown_min"), False, None)},
               "temperature and fan alerts as a small Sparky bubble (no popup, no sound); OFF by default; set limits and turn on/off"),
    "pc_snapshot": ({"none"}, {}, "save one text report on the Desktop: specs, Windows build, BIOS, GPU driver, temps, disk usage, recent Event Viewer errors"),
    "capture_organize": ({"none"}, {"path": (PATHP(), False, None), "what": (E({"all", "sort", "shorts"}, "what"), False, "all")},
                         "sort OBS / ShadowPlay / Game Bar captures by game and date and gather Shorts candidates into one folder (preview, undoable)"),
    "net_drive_check": ({"none"}, {"path": (PATHP(), False, None), "remember": (B, False, False)},
                        "is the router / NAS / network drive reachable and how much space is free (UNC path, mapped drive or address; read-only)"),
    "reminder": ({"none"}, {"action": (E({"add", "list", "cancel"}, "action"), False, "add"), "text": (S(120, None, "text"), False, None),
                            "seconds": (N(1, 31536000, "seconds"), False, None), "at": (S(16, CLOCK_AT, "at"), False, None), "day": (E({"today", "tomorrow"}, "day"), False, None),
                            "n": (I(1, 50, "n"), False, None), "all": (B, False, False)},
                 "reminders kept across restarts (bubble only, no sound): add at a clock time or after a delay, list, cancel"),
    "quick_note": ({"none"}, {"action": (E({"add", "list", "search"}, "action"), False, "add"), "text": (S(500, None, "text"), False, None),
                              "query": (S(80, None, "query"), False, None)}, "quick notes kept in a local JSON file: add, list, search"),
    "game_launch": ({"none"}, {"name": (S(60, None, "name"), True, None), "game": (S(100, None, "game"), False, None)},
                    "launch a game or emulator from your configured list, e.g. PCSX2 with a game; warns if no controller is connected"),
    "driver_inventory": ({"none"}, {}, "read-only list of GPU/chipset/other driver versions, BIOS and Windows build (offline: never says 'latest')"),
}
SPEC.update(X6)
FS_OPS |= set(X6)
TOOL_OPS |= set(X6)
NO_FILE_OPS |= set(X6)
READ_ONLY_OPS |= {"why_slow", "net_drive_check", "reminder", "quick_note", "driver_inventory"}
MOVING_OPS |= {"capture_organize"}
IMMEDIATE_EXTRA = {("alerts", "status"), ("rolling_log", "status")}      # an alerts status question is a read; changing the limits or on/off asks first

CATEGORIES = {
    "Video & Shorts": [("shorts", "make a short from 0:10-0:40"), ("frame", "grab a frame at 0:12"), ("mute", "remove the audio"),
                       ("concat", "join these videos"), ("remux_chromecast", "make a chromecast copy"),
                       ("convert", "convert to mp4"), ("crop_aspect", "crop to 1:1"), ("crop_black_bars", "crop the black bars"),
                       ("zoom", "zoom 2x on center"), ("speed", "slow to half speed"), ("resize", "resize to 1080p"),
                       ("gif", "make a gif of 0:10-0:15"), ("rotate", "rotate 90"), ("flip", "flip horizontally"),
                       ("compress", "compress under 25MB"), ("trim", "trim 0:10 to 0:20")],
    "Audio": [("extract_audio", "extract audio as mp3"), ("volume", "make it louder"), ("normalize", "normalize the audio"),
              ("trim_silence", "trim the silence"), ("strip_metadata", "strip the metadata")],
    "Images": [("image_filter", "make it black and white / blur / sharpen / sepia"), ("add_text", "add caption \"Hello\" at the top"),
               ("contact_sheet", "make a contact sheet"), ("images_to_pdf", "turn these images into a pdf"),
               ("convert", "convert png to jpg"), ("resize", "resize to 800 wide"), ("strip_metadata", "remove the exif / gps")],
    "Documents & PDF": [("pdf_merge", "merge the pdfs"), ("pdf_extract", "extract pages 2-4"), ("pdf_split", "split the pdf"),
                        ("pdf_text", "pdf to text"), ("pdf_info", "how many pages")],
    "Files & folders": [("bulk_rename", "rename all to lowercase / add prefix \"2026_\" / number them"), ("find_duplicates", "find duplicates"),
                        ("move_duplicates", "move the duplicates aside"), ("organize_files", "organize by type / by date"),
                        ("largest_files", "what's taking up space"), ("find_files", "find pdf files bigger than 50 MB"),
                        ("zip_folder", "zip this folder"), ("unzip", "unzip this"), ("file_hash", "sha256 of this file")],
    "Media library (Jellyfin)": [("probe", "check this file"), ("fix_audio_compat", "fix audio for chromecast"),
                                 ("fix_aspect", "fix the aspect 16:9"), ("detect_bars", "detect black bars"),
                                 ("verify_upscale", "verify this upscale"), ("organize_films", "organize into films"),
                                 ("drive_space", "drive space"), ("jf_refresh", "rescan jellyfin"),
                                 ("search_library", "search jellyfin for comedies"),
                                 ("get_episodes", "next episode of a show / a random episode"),
                                 ("list_devices", "what's on my TV / list jellyfin devices"),
                                 ("play_on_device", "play something on the TV (AI helper composes this)"),
                                 ("control_device", "pause the TV / seek to 35 minutes"),
                                 ("open_jellyfin", "open jellyfin")],
    "PC care": [("alerts", "turn on temp alerts / alert me when the gpu hits 80 (off by default)"), ("pc_snapshot", "save a pc snapshot report to my desktop"),
                ("crash_explain", "why did my pc crash / shut off"), ("rolling_log", "turn on the rolling log (off by default)"),
                     ("cast_check", "will this play on the chromecast"), ("shutdown_pc", "shut down when this is done (asks first)"),
                     ("abort_shutdown", "abort shutdown")],
    "My PC (read-only)": [("why_slow", "why is my pc slow / loud / hot"), ("driver_inventory", "show my driver and bios versions"),
                          ("net_drive_check", "check my nas / router / Z: drive"), ("pc_health", "how's my PC doing / what's using my GPU / per-core CPU / drive health / network speed"),
                          ("pc_status", "pc status"), ("pc_temps", "how hot is my gpu"), ("kernel_power", "kernel power 41 count last 30 days"),
                          ("temp_files", "how big are my temp files"), ("top_processes", "what's using my memory"),
                          ("net_check", "am I online")],
    "Folders & files": [("list_dir", "what's in F:\\Documents / list my downloads"), ("read_file", "read this pdf / what does it say about rent?"),
                            ("search_files", "find files about taxes (names and contents)"), ("smart_organize", "organize F:\\Documents by what's in them (previewed, undoable)"),
                            ("undo_organize", "undo last organize"), ("make_folder", "make a folder called Taxes"), ("copy", "copy this to my desktop"),
                            ("move", "move it to F:\\Backup"), ("rename", "rename it to Budget"), ("write_text_file", "write a note called ideas saying ..."),
                            ("append_note", "add a note: call the bank"), ("save_transcript", "save our chat to my desktop"),
                            ("open_path", "open my downloads"), ("launch_app", "open notepad"), ("drive_usage", "how full are my drives / what's taking space on F:")],
    "Reminders & notes": [("reminder", "remind me at 5pm to call mom / show my reminders / cancel reminder 2"), ("timer", "remind me in 10 minutes to stretch"),
                          ("quick_note", "quick note: call the bank / show my notes")],
    "Games": [("game_launch", "launch pcsx2 with god of war / play <a game from your list> (warns if no controller)")],
    "Quick utils": [("calc", "15% of 240 / 12*7"), ("units", "5 miles to km / 72 f to c"), ("clock", "what time is it / days until 2026-12-25"), ("random", "flip a coin / roll d20 / make a password")],
}

CATEGORIES["Files & folders"] += CATEGORIES.pop("Folders & files")
CATEGORIES["Files & folders"].append(("capture_organize", "organize my game captures by game and date / gather my shorts candidates"))


# ---------------- Jellyfin remote (LLM-composed primitives) ----------------
JF_TYPES = {"movie", "series", "episode", "audio", "all"}
CTRL_ACTIONS = {"pause", "resume", "stop", "seek"}
JF_SPEC = {
    "search_library": ({"none"}, {"query": (S(80, None, "query"), False, None), "type": (E(JF_TYPES, "type"), False, "all"),
                                  "genre": (S(40, NAME_SAFE, "genre"), False, None), "random": (B, False, False),
                                  "limit": (I(1, 25, "limit"), False, 8)},
                       "search the Jellyfin library (read-only)"),
    "get_episodes": ({"none"}, {"series": (S(80, None, "series"), True, None), "random": (B, False, False),
                                "next": (B, False, False), "limit": (I(1, 50, "limit"), False, 8)},
                     "list, pick a random, or get the next-up episode of a series"),
    "list_devices": ({"none"}, {}, "devices with an active Jellyfin session (read-only)"),
    "play_on_device": ({"none"}, {"item_id": (S(64, r"[A-Za-z0-9\-]+", "item_id"), False, None),
                                  "query": (S(80, None, "query"), False, None),
                                  "device": (S(80, None, "device"), False, None),
                                  "start_seconds": (N(0, 86400, "start_seconds"), False, None),
                                  "random": (B, False, False), "type": (E(JF_TYPES, "type"), False, None)},
                       "play a library item on a Jellyfin device (TV, Chromecast...)"),
    "control_device": ({"none"}, {"action": (E(CTRL_ACTIONS, "action"), True, None),
                                  "device": (S(80, None, "device"), False, None),
                                  "start_seconds": (N(0, 86400, "start_seconds"), False, None)},
                       "pause, resume, stop, or seek on a Jellyfin device"),
    "open_jellyfin": ({"none"}, {}, "open the local Jellyfin UI (start the server if needed)"),
}
SPEC.update(JF_SPEC)
JF_OPS = set(JF_SPEC)
NO_FILE_OPS |= JF_OPS
READ_ONLY_OPS |= {"search_library", "get_episodes", "list_devices"}


class Action:
    def __init__(self, op, params, only=None, source="rules"):
        self.op, self.params, self.only, self.source = op, params, only, source

    def to_dict(self):
        d = {"op": self.op, "params": self.params}
        if self.only:
            d["only"] = self.only
        return d

    def __repr__(self):
        return f"Action({self.op}, {self.params})"


def validate(obj, source="model"):
    """Strictly validate {"op":..., "params":{...}, "only":[ext,..]} -> Action.
    Unknown ops are rejected, unknown params dropped, values range-checked."""
    if not isinstance(obj, dict):
        raise ValidationError("not a JSON object")
    op = obj.get("op")
    if not isinstance(op, str) or op not in SPEC:
        raise ValidationError(f"unknown op {str(op)[:40]!r}")
    pspec = SPEC[op][1]
    raw = obj.get("params") or {}
    if not isinstance(raw, dict):
        raise ValidationError("params must be an object")
    params = {}
    for name, (chk, req, default) in pspec.items():
        if name in raw and raw[name] is not None and raw[name] != "":
            params[name] = chk(raw[name])
        elif req:
            raise ValidationError(f"missing '{name}' for {friendly(op)}")
        elif default is not None:
            params[name] = default
    if op == "resize" and len([k for k in ("short_side", "width", "height", "percent") if k in params]) != 1:
        raise ValidationError("resize needs exactly one of short_side, width, height, percent")
    if op == "trim" and "start" not in params and "end" not in params:
        raise ValidationError("trim needs a start and/or end time")
    if op == "bulk_rename" and params["mode"] in ("prefix", "suffix", "replace") and "text" not in params:
        raise ValidationError("that rename needs a piece of text")
    if op == "bulk_rename" and params["mode"] == "replace" and "with" not in params:
        params["with"] = ""
    if op == "shorts" and "end" in params and params["end"] - params.get("start", 0) > 60:
        raise ValidationError("Shorts are 60 seconds max; pick a shorter range")
    if op == "control_device" and params["action"] == "seek" and "start_seconds" not in params:
        raise ValidationError("seek needs a time (for example 'seek to 35 minutes')")
    if op in ("trim", "gif", "shorts") and "end" in params and params["end"] <= params.get("start", 0):
        raise ValidationError("end must be after start")
    if op == "gif" and "end" in params and params["end"] - params.get("start", 0) > 60:
        raise ValidationError("GIFs longer than 60 seconds get huge; pick a shorter range")
    if op == "reminder" and params["action"] == "add" and "at" not in params and "seconds" not in params and source != "rules":
        raise ValidationError("a reminder needs a time: 'at' (HH:MM) or 'seconds'")
    if op == "quick_note" and params["action"] == "add" and "text" not in params:
        raise ValidationError("a quick note needs text")
    if op == "quick_note" and params["action"] == "search" and "query" not in params and "text" not in params:
        raise ValidationError("a note search needs a query")
    only = None
    if obj.get("only"):
        lst = obj["only"] if isinstance(obj["only"], list) else [obj["only"]]
        only = []
        for e in lst[:10]:
            e = str(e).lower().lstrip(".")
            e = FORMAT_ALIASES.get(e, e)
            if re.fullmatch(r"[a-z0-9]{2,5}", e):
                only.append(e)
        only = only or None
    return Action(op, params, only, source)


def op_help_lines():
    return [f"{n}: {h}" for n, (_, _, h) in SPEC.items() if n not in LIBRARY_OPS]
