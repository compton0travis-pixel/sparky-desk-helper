"""Typed paths, drive and known-folder names -> real paths, plus the 'never touch these' safety check."""
import os
import re

from .media import OpError

IS_WIN = os.name == "nt"
_exists, _isdir = os.path.exists, os.path.isdir      # hooks: tests stub these to simulate Windows drives
KNOWN = ("desktop", "downloads", "documents", "pictures", "videos", "music")
SYSTEM_DIRS_WIN = ("windows", "program files", "program files (x86)", "programdata", "$recycle.bin", "system volume information",
                   "recovery", "boot", "appdata")
SYSTEM_DIRS_NIX = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/run", "/sbin", "/sys", "/usr", "/var")


def home():
    return os.environ.get("USERPROFILE") or os.path.expanduser("~")


def known_folder(name):
    """Desktop/Downloads/... as a real existing path (OneDrive-redirected folders included), or None."""
    n = name.strip().lower()
    if n not in KNOWN:
        return None
    title = n.capitalize()
    h = home()
    cands = [os.path.join(h, title)]
    for od in ("OneDrive", "OneDrive - Personal"):
        cands.append(os.path.join(h, od, title))
    for env in ("OneDrive", "OneDriveConsumer"):
        if os.environ.get(env):
            cands.append(os.path.join(os.environ[env], title))
    for c in cands:
        if os.path.isdir(c):
            return c
    return None


def drive_root(letter):
    p = letter.upper() + ":\\"
    return p if (IS_WIN and _isdir(p)) else None


_KN = "|".join(KNOWN)
_WIN_PATH = re.compile(r"""(?P<q>["'])?(?P<p>[A-Za-z]:[\\/][^"'<>|?*\r\n]*)""")
_DRIVE_WORDS = re.compile(r"\b(?:(?:the|my|on|in|from|to|into|of)\s+)?(?:drive\s+)?([a-z])\s*(?::|\s+drive\b)(?![\\/\w])", re.I)
_KNOWN_RE = re.compile(r"\b(?:(?P<det>my|the|your)\s+|(?P<prep>in|on|from|to|into|inside|under|onto)\s+(?:my |the )?)(?P<k>" + _KN + r")\b(?:\s+(?:folder|directory))?", re.I)
_PATHISH = re.compile(r"""(?:^|[\s("'])(~[\\/][^\s]+|\.{1,2}[\\/][^\s]+|/(?:[A-Za-z0-9._\- ]+/)*[A-Za-z0-9._\-]{2,})""")


def _trim_candidates(p):
    """'F:\\Documents, can you now read' -> try the longest prefix that exists, shrinking by words/punctuation."""
    p = p.strip()
    seen = set()
    words = p.split(" ")
    for n in range(len(words), 0, -1):
        c = " ".join(words[:n]).rstrip(" ,;.!?)\"'")
        c = re.split(r"[,;]\s", c)[0].rstrip(" ,;.!?)\"'")
        if c and c not in seen:
            seen.add(c)
            yield c


def find_paths(text):
    """-> list of (kind, path, start, end). Only existing paths are returned. kind: path|drive|known."""
    out = []
    for m in _WIN_PATH.finditer(text):
        raw = m.group("p")
        for c in _trim_candidates(raw):
            if _exists(c):
                out.append(("path", c, m.start("p"), m.start("p") + len(c)))
                break
    for m in _PATHISH.finditer(text):
        raw = m.group(1)
        for c in _trim_candidates(raw):
            ex = os.path.expanduser(c)
            if _exists(ex):
                out.append(("path", ex, m.start(1), m.start(1) + len(c)))
                break
    for m in _DRIVE_WORDS.finditer(text):
        if any(s <= m.start(1) < e for _, _, s, e in out):
            continue
        r = drive_root(m.group(1))
        if r:
            out.append(("drive", r, m.start(), m.end()))
    for m in _KNOWN_RE.finditer(text):
        if any(s <= m.start("k") < e for _, _, s, e in out):
            continue
        k = known_folder(m.group("k"))
        if k:
            out.append(("known", k, m.start(), m.end()))
    rank = {"path": 0, "drive": 1, "known": 2}
    out.sort(key=lambda x: (rank[x[0]], x[2]))      # an explicit path beats a folder *name* mentioned in passing
    return out


def resolve(p, base=None):
    """A param value -> absolute path. Accepts known-folder names, 'F:' / 'F drive', ~/x, relative to base."""
    s = str(p or "").strip().strip('"').strip("'")
    if not s:
        return None
    k = known_folder(s)
    if k:
        return k
    m = re.fullmatch(r"([A-Za-z])(?::\s*(?:drive)?|\s+drive)[\\/]?", s)
    if m:
        return drive_root(m.group(1)) or (m.group(1).upper() + ":\\")
    parts = re.split(r"[\\/]", s)
    if len(parts) > 1 and parts[0].lower() in KNOWN and known_folder(parts[0]):
        return os.path.normpath(os.path.join(known_folder(parts[0]), *parts[1:]))
    s = os.path.expanduser(s)
    if os.path.isabs(s) or re.match(r"[A-Za-z]:[\\/]", s):
        return os.path.normpath(s)
    if base:
        b = base if os.path.isdir(base) else os.path.dirname(base)
        return os.path.normpath(os.path.join(b, s))
    return os.path.abspath(s)


def check_safe(path, cfg=None, what="touch"):
    """Raise OpError for system folders and the user's do-not-touch list."""
    ap = os.path.abspath(path)
    low = ap.lower().replace("\\", "/")
    parts = [x for x in re.split(r"[\\/]+", ap.lower()) if x]
    if IS_WIN or re.match(r"[a-z]:/", low):
        if any(x in SYSTEM_DIRS_WIN for x in parts):
            raise OpError(f"I won't {what} anything inside a Windows/system folder ({ap}).")
        if len(parts) <= 1 and re.match(r"[a-z]:$", parts[0] if parts else ""):
            raise OpError(f"I won't {what} a whole drive root; pick a folder on it.")
    else:
        if ap == "/" or any(low == d or low.startswith(d + "/") for d in SYSTEM_DIRS_NIX):
            raise OpError(f"I won't {what} anything inside a system folder ({ap}).")
    prot = ((cfg or {}).get("library") or {}).get("protected", [])
    for pr in prot:
        if pr.lower() in parts:
            raise OpError(f"'{pr}' is on the do-not-touch list; I won't change files there.")
    here = (cfg or {}).get("_app_dir")
    if here and os.path.normcase(ap).startswith(os.path.normcase(os.path.abspath(here))):
        raise OpError("That's my own program folder; I'm leaving it alone.")
    return ap


def pretty(p):
    return p.replace(home(), "~") if p.startswith(home()) and not IS_WIN else p


def check_not_protected(path, what="change"):
    """Never rename or move a user's own known folder (Documents, Desktop...), their home folder or a drive root."""
    from .media import OpError
    if not path:
        return
    n = os.path.normcase(os.path.normpath(str(path).rstrip("\\/") or str(path)))
    if os.path.dirname(n) == n or re.fullmatch(r"[a-z]:\\?", n):
        raise OpError(f"I won't {what} a whole drive.")
    prot = {os.path.normcase(os.path.normpath(home()))}
    for k in KNOWN:
        kf = known_folder(k)
        if kf:
            prot.add(os.path.normcase(os.path.normpath(kf)))
    if n in prot:
        raise OpError(f"I won't {what} {os.path.basename(n) or n}: it's one of your main folders. Pick something inside it.")
