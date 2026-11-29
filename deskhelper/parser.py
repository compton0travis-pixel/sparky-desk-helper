"""Fast rule-based parser: plain English -> validated Action, no model needed."""
import os
import re

from .ops import Action, ValidationError, validate

FMTS = r"(mp4|mkv|webm|mov|avi|gif|mp3|wav|flac|ogg|m4a|aac|png|jpe?g|webp|bmp|tiff?)"
_TIME = re.compile(r"(\d+):(\d+)(?::(\d+))?(?:\.\d+)?|(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m)\s*(?:(\d+)\s*(?:seconds?|secs?|s)\b)?"
                   r"|(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s)\b")
_NUM = r"(\d+(?:\.\d+)?)"


def parse_times(text):
    """Times in order of appearance, in seconds."""
    out = []
    for m in _TIME.finditer(text):
        if m.group(1) is not None:
            a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
            out.append(a * 3600 + b * 60 + int(c) if c is not None else a * 60 + b)
        elif m.group(4) is not None:
            out.append(float(m.group(4)) * 60 + (int(m.group(5)) if m.group(5) else 0))
        else:
            out.append(float(m.group(6)))
    return out


def _range(t):
    """(start, end) from times, or from a bare 'A-B' / 'A to B' range."""
    ts = parse_times(t)
    if len(ts) >= 2:
        return ts[0], ts[1]
    m = re.search(_NUM + r"\s*(?:-|to|until|through)\s*" + _NUM, t)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def _fmt(s):
    s = s.lower()
    return {"jpeg": "jpg", "tif": "tiff"}.get(s, s)


def _factor(t):
    if "half" in t:
        return 0.5
    if "quarter" in t:
        return 0.25
    if re.search(r"double|twice", t):
        return 2.0
    m = re.search(_NUM + r"\s*(?:x|times)\b|\bx\s*" + _NUM, t)
    if m:
        return float(m.group(1) or m.group(2))
    m = re.search(_NUM + r"\s*%", t)
    if m:
        return float(m.group(1)) / 100
    return None


VOCAB = ["crop", "convert", "zoom", "slow", "slower", "speed", "resize", "rotate", "flip", "mirror", "compress", "shrink",
         "trim", "extract", "audio", "black", "bars", "letterbox", "square", "half", "double", "faster", "smaller",
         "rescale", "scale", "upscale", "downscale", "remove", "clip", "rip", "organize", "chromecast",
         "duplicates", "rename", "silence", "volume", "louder", "quieter", "normalize", "grayscale", "sharpen", "contact",
         "merge", "split", "unzip", "checksum", "metadata", "lowercase", "uppercase", "temperature", "processes", "jellyfin", "pause", "resume"]


def _normalize(text):
    t = text.lower().strip().rstrip(".!?")
    t = t.replace("\u00bd", " half ").replace("\u00bc", " quarter ").replace("1/2 speed", "half speed").replace("1/4 speed", "quarter speed")
    t = re.sub(r"\bchrome?\s?cas?t\b", "chromecast", t)
    t = re.sub(r"\bcapt?ures?\b", "captures", t)
    t = re.sub(r"\b(?:rmind|remnd|remid|remimd|reminde|rimind|remnid)\b", "remind", t)
    return " " + re.sub(r"\s+", " ", t) + " "


def _fuzzy(t):
    """Fix small typos in command words ('cropt' -> 'crop'). Only used when the plain parse found nothing."""
    import difflib
    out = []
    for w in t.split(" "):
        if len(w) >= 4 and w.isalpha() and w not in VOCAB:
            m = difflib.get_close_matches(w, VOCAB, n=1, cutoff=0.75)
            out.append(m[0] if m else w)
        else:
            out.append(w)
    return " ".join(out)


_ORIG = [""]


_FILL = re.compile(r"^\s*(?:(?:hey|hi|hello|ok|okay|yo)[ ,]+sparky|sparky|uh+|um+|er+m?|hmm+|like|so|well|pls|plz|please)(?=[\s,.:;!\-]|$)[\s,.:;!\-]*", re.I)
_CHATP = re.compile(r"\s*(?:chat|ask|hey sparky|sparky)\s*[:,]\s*\S", re.I)


def strip_fillers(text):
    """Voice/filler prefixes ('hey sparky uh ...', 'um pls ...') are not part of the request. Never empties the text."""
    s = str(text)
    if _CHATP.match(s):
        return s
    for _ in range(6):
        m = _FILL.match(s)
        if not m or not s[m.end():].strip():
            break
        s = s[m.end():]
    return s.strip()


def parse(text, kind=None):
    """Return a validated Action, or None if the phrasing isn't understood."""
    text = strip_fillers(text)
    _ORIG[0] = text
    t = _normalize(text)
    for cand in (t, _fuzzy(t)):
        try:
            a = _parse(cand, kind)
            if a:
                return validate(a, "rules")
        except ValidationError:
            return None
    return None


_SPLIT = re.compile(r"\s*(?:,|;|&|->|\band then\b|\bthen\b|\band\b|\bafter that\b|\bplus\b)\s*")


def parse_chain(text, kind=None):
    """'crop to 1:1 and convert to mp4' -> [Action, Action]. None unless 2+ parts each parse on their own."""
    parts = [p for p in _SPLIT.split(text.strip()) if p and p.strip()]
    if len(parts) < 2 or len(parts) > 7:
        return None
    texts = []
    for part in parts:             # 'move the pdfs and docx into it': the 'and' is inside one step, not between two
        if texts and re.match(r"\s*(?:please )?(?:move|copy|put|back ?up)\b", texts[-1], re.I) and not re.search(r"\b(?:to|into|onto|in|inside)\s+\S", texts[-1], re.I) \
                and re.search(r"\b(?:to|into|onto|in|inside)\s+\S", part, re.I) and not re.match(r"\s*(?:please )?(?:make|create|move|copy|rename|open|organi[sz]e|sort|zip|read|find|search|list|write|add|save|launch|crop|convert|trim)\b", part, re.I):
            texts[-1] = texts[-1] + " and " + part
        else:
            texts.append(part)
    acts, last_folder = [], None
    for part in texts:
        txt = part
        if last_folder and re.match(r"\s*(?:please )?(?:move|copy|put|drop|send|back ?up)\b", txt, re.I):
            txt = re.sub(r"\b(?:it|there|that folder|the new folder|the folder|that)\s*$", '"' + last_folder.replace("\\", "\\\\") + '"', txt, flags=re.I)
        a = parse(txt, kind)
        acts.append(a)
        if a and a.op == "make_folder":
            last_folder = a.params["path"]
    if len(acts) < 2 or not all(acts):
        return None
    if all(a.op == "capture_organize" for a in acts):      # 'organize my captures and gather the shorts' is one job, not two
        return None
    return acts


def _parse(t, kind):
    A = lambda op, **p: {"op": op, "params": p}
    r = _parse_tools(t, kind, A)
    if r:
        return r
    # ---- library jobs ----
    if re.search(r"(drive|disk|free|storage)\s+space|how much (free )?space|space left", t):
        return A("drive_space")
    if re.search(r"(refresh|rescan|scan)\b.*(jellyfin|library)|jellyfin.*(refresh|rescan)", t):
        return A("jf_refresh")
    if re.search(r"verify.*upscal|check.*upscal|upscal.*(check|verify|ok\b)", t):
        return A("verify_upscale")
    if re.search(r"\b(detect|find|scan|look for|check for)\b.*\b(bars|letterbox|borders)", t):
        return A("detect_bars")
    if re.search(r"chromecast|fix (the )?audio|\bopus\b|\bdts\b|no sound on (the )?tv", t):
        return A("fix_audio_compat")
    if re.search(r"squish|stretch|fix (the )?(display )?aspect|display aspect|aspect (is )?wrong", t):
        return A("fix_aspect", ratio="4:3" if "4:3" in t else "16:9")
    if (re.search(r"\b(organi[sz]e|sort)\b", t) and (kind == "video" or re.search(r"\b(films?|movies?)\b", t))) or \
            re.search(r"(rename|file|move).*(into|to).*(films?|movies?)", t):
        return A("organize_films")
    if re.search(r"\b(probe|file info|media info|info (on|about)|what'?s? (is )?(this|in this)|resolution|codec|what format|check (this|the) (file|video|movie))", t):
        return A("probe")

    only = None
    m = re.search(r"\b" + FMTS + r"s?\b(?: files?| images?| pictures?)?\s+(?:to|into|->)\s+(?:an? )?\.?" + FMTS + r"\b", t)
    if m and _fmt(m.group(1)) != _fmt(m.group(2)):
        only = [_fmt(m.group(1))]

    def done(a):
        if only:
            a["only"] = only
        return a

    # ---- gif ----
    if re.search(r"\bgif\b", t) and not (re.search(r"\bgif\s+(?:to|into)\s+\w+", t) and not re.search(r"(to|into|as|a|an)\s+\.?gif\b", t.replace("gif to", "x to"))):
        r = _range(t)
        p = {}
        if r:
            p["start"], p["end"] = r
        else:
            ts = parse_times(t)
            if ts:
                p["end"] = ts[0]
        m = re.search(_NUM + r"\s*fps", t)
        if m:
            p["fps"] = float(m.group(1))
        m = re.search(r"(\d{2,4})\s*(?:px|pixels)?\s*wide", t)
        if m:
            p["width"] = int(m.group(1))
        return A("gif", **p)
    # ---- extract audio ----
    if re.search(r"\b(extract|rip|pull|get|save|grab|strip)\b.*\b(audio|sound|soundtrack|music)\b|\baudio only\b|\bjust the audio\b", t):
        m = re.search(r"\b(mp3|wav|flac|ogg|m4a|aac)\b", t)
        return A("extract_audio", format=m.group(1) if m else "mp3")
    # ---- black bars ----
    if re.search(r"(black|letterbox|pillarbox|bars|borders|stripes)", t) and re.search(r"\b(crop|remove|trim|cut|get rid|strip|lose|kill|off|clear|delete|drop|eliminate|clean)\b", t):
        return A("crop_black_bars")
    # ---- speed ----
    if re.search(r"\b(slow|slower|slowmo|slow-mo|slow motion)\b", t):
        f = _factor(t)
        if f is None:
            f = 0.5
        elif f > 1:
            f = 1 / f
        return A("speed", factor=f)
    if re.search(r"\b(speed|sped|faster|as fast|fast forward|timelapse|time-lapse)\b", t):
        f = _factor(t)
        if f is None:
            f = 2.0
        elif f < 1 and re.search(r"\b(faster|up)\b", t):
            f = 1 / f
        return A("speed", factor=f)
    # ---- zoom ----
    if "zoom" in t:
        p = {}
        m = re.search(_NUM + r"\s*x\b|\bx\s*" + _NUM + r"|zoom(?: in)?(?: by| to)? " + _NUM, t)
        if m:
            p["factor"] = float(next(g for g in m.groups() if g))
        elif re.search(r"\b(double|twice)\b", t):
            p["factor"] = 2.0
        if re.search(r"\bleft\b", t):
            p["cx"] = 0.0
        elif re.search(r"\bright\b", t):
            p["cx"] = 1.0
        if re.search(r"\btop\b|\bupper\b", t):
            p["cy"] = 0.0
        elif re.search(r"\bbottom\b|\blower\b", t):
            p["cy"] = 1.0
        return A("zoom", **p)
    # ---- rotate / flip ----
    if re.search(r"\brotate\b|\bturn (it |this )?(left|right|around|upside|\d)", t):
        if re.search(r"upside|180|around", t):
            return A("rotate", degrees=180)
        m = re.search(r"\b(90|270)\b", t)
        if m:
            d = int(m.group(1))
            return A("rotate", degrees=270 if re.search(r"counter|anti|left|-\s?90", t) and d == 90 else d)
        if re.search(r"left|counter|anti", t):
            return A("rotate", degrees=270)
        return A("rotate", degrees=90)
    if re.search(r"\b(flip|mirror)\b", t):
        return A("flip", direction="vertical" if re.search(r"vertical|upside|over|top", t) else "horizontal")
    # ---- compress with a size ----
    m = re.search(_NUM + r"\s*(kb|mb|gb)\b", t)
    if m and re.search(r"\b(compress|shrink|smaller|under|below|less than|within|reduce|fit|max|at most|down to)\b", t):
        mb = float(m.group(1)) * {"kb": 1 / 1024, "mb": 1, "gb": 1024}[m.group(2)]
        return done(A("compress", target_mb=mb))
    # ---- resize ----
    m = re.search(r"\b(\d{3,4})p\b", t)
    if m and not re.search(r"\bcrop\b", t):
        return done(A("resize", short_side=int(m.group(1))))
    if re.search(r"\b4k\b", t) and re.search(r"\b(resize|scale|make|upscale|to)\b", t):
        return done(A("resize", short_side=2160))
    if re.search(r"\b(resize|rescale|scale|downscale|upscale|make (it|this))\b", t) and not re.search(r"\bcrop\b", t):
        m = re.search(_NUM + r"\s*%", t)
        if m:
            return done(A("resize", percent=float(m.group(1))))
        m = re.search(r"\b(\d{2,5})\s*(?:px|pixels)?\s*(?:wide|width)\b|width (?:of |to )?(\d{2,5})", t)
        if m:
            return done(A("resize", width=int(m.group(1) or m.group(2))))
        m = re.search(r"\b(\d{2,5})\s*(?:px|pixels)?\s*(?:tall|high|height)\b|height (?:of |to )?(\d{2,5})", t)
        if m:
            return done(A("resize", height=int(m.group(1) or m.group(2))))
        m = re.search(r"\b(\d{2,5})\s*x\s*(\d{2,5})\b", t)
        if m:
            return done(A("resize", width=int(m.group(1))))
        m = re.search(r"\b(half|quarter)\b", t)
        if m:
            return done(A("resize", percent=50 if m.group(1) == "half" else 25))
        m = re.search(r"\bto (\d{2,5})\b", t)
        if m:
            return done(A("resize", width=int(m.group(1))))
    # ---- crop ----
    if re.search(r"\bcrop\b|\bsquare\b|\bcut (it )?to\b", t) and "trim" not in t:
        m = re.search(r"\bat (\d+)\s*[, ]\s*(\d+)\b", t)
        pos = {"x": int(m.group(1)), "y": int(m.group(2))} if m else {}
        m = re.search(r"\b(\d{2,5})\s*x\s*(\d{2,5})\b", t)
        if m:
            return A("crop_box", w=int(m.group(1)), h=int(m.group(2)), **pos)
        m = re.search(r"\b(\d{1,2})\s*(?::|/|by)\s*(\d{1,2})\b", t)
        if m:
            return A("crop_aspect", ratio=f"{m.group(1)}:{m.group(2)}")
        if "square" in t:
            return A("crop_aspect", ratio="1:1")
        if re.search(r"vertical|portrait|tiktok|reel|shorts?", t):
            return A("crop_aspect", ratio="9:16")
        if re.search(r"widescreen|landscape", t):
            return A("crop_aspect", ratio="16:9")
        return None
    # ---- trim ----
    if re.search(r"\b(trim|cut|clip|keep|shorten|chop)\b", t) or re.search(r"\bfirst " + _NUM + r"\s*(s|sec|seconds|min|minutes)\b", t):
        m = re.search(r"\bfirst " + _NUM + r"\s*(s|sec\w*|min\w*|m)\b", t)
        if m:
            v = float(m.group(1)) * (60 if m.group(2).startswith("m") else 1)
            return A("trim", end=v)
        r = _range(t)
        if r:
            return A("trim", start=r[0], end=r[1])
        ts = parse_times(t)
        if ts and re.search(r"\b(start|from|after|begin)", t):
            return A("trim", start=ts[0])
        if ts and re.search(r"\b(end|until|before|stop|up to)", t):
            return A("trim", end=ts[0])
        return None
    # ---- convert ----
    ms = list(re.finditer(r"(?:\bto|\binto|\bas|->|\bmake it an?|\bmake it)\s+(?:an? )?\.?" + FMTS + r"\b", t))
    if ms:
        return done(A("convert", format=_fmt(ms[-1].group(1))))
    m = re.search(r"\b(convert|change|save|export|turn|transcode|re-?encode)\b.*?\b" + FMTS + r"\b", t)
    if m:
        return done(A("convert", format=_fmt(m.group(2))))
    # ---- generic compress ----
    if re.search(r"\b(compress|shrink|smaller|reduce (the )?size|lighter)\b", t):
        return A("compress")
    return None


# ================= toolbox rules (checked first; specific enough not to steal the older phrasings) =================
_Q = re.compile(r'"([^"]+)"|\u201c([^\u201d]+)\u201d|\'([^\']+)\'')


def _quoted():
    return [next(g for g in m.groups() if g) for m in _Q.finditer(_ORIG[0])]


def _bare_after(kw):
    m = re.search(r"\b(?:" + kw + r")\s+(?:with\s+|of\s+|as\s+)?(?:\"([^\"]+)\"|(\S+))", _ORIG[0], re.I)
    return (m.group(1) or m.group(2)) if m else None


def _secs(num, unit):
    n = float(num)
    return n * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1)


def _pages_arg(t):
    m = re.search(r"\bpages?\s+(\d[\d\s,\-to]*)", t)
    if not m:
        return None
    s = re.sub(r"\s*to\s*", "-", m.group(1)).replace(" ", "").strip(",-")
    return s or None


def _date_phrase(t):
    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", t)
    if m:
        return m.group(1)
    import datetime
    today = datetime.date.today()
    for word, (mo, dy) in {"christmas": (12, 25), "new year": (1, 1), "halloween": (10, 31), "thanksgiving": (11, 26)}.items():
        if word in t:
            d = datetime.date(today.year, mo, dy)
            if d < today:
                d = datetime.date(today.year + 1, mo, dy)
            return d.isoformat()
    return None


# ---------------- v5: files, folders and PC-care phrasing ----------------
_DET = r"(?:the |my |a |an |this |that |our |your )?"


def _o():
    o = re.sub(r"\s+", " ", _ORIG[0].strip()).strip(" .!?")
    o = re.sub(r"\bchrome?\s?cas?t\b", "chromecast", o, flags=re.I)
    o = re.sub(r"\bcapt?ures?\b", "captures", o, flags=re.I)
    return re.sub(r"\b(?:rmind|remnd|remid|remimd|reminde|rimind|remnid)\b", "remind", o, flags=re.I)


def _clean_arg(x):
    x = (x or "").strip().strip("\"'\u201c\u201d").strip(" .,;")
    x = re.sub(r"^(?:the |my |a |an )", "", x, flags=re.I)
    x = re.sub(r"\s+(?:folder|directory)$", "", x, flags=re.I)
    return x.strip()


def _pronoun(x):
    return not x or re.fullmatch(r"(?:this|that|it|these|those|them|(?:the )?(?:file|folder|directory|document|pdf|video)|the selected(?: file| folder)?|(?:the )?current(?: file| folder)?|here)", x.strip(), re.I)


def _found():
    from . import paths
    return paths.find_paths(_ORIG[0])


def _parse_files(t, kind, A):
    from . import paths
    o = _o()
    ol = o.lower()
    fp = _found()
    hasp = bool(fp) or kind is not None
    # shutdown / abort
    if re.search(r"\b(abort|cancel|stop|undo)\b.*\bshut ?down\b|\bshut ?down\b.*\b(abort|cancel)\b|\bdon'?t shut ?down\b", ol):
        return A("abort_shutdown")
    if re.search(r"\b(shut ?down|power off|turn off)\b (?:the |my )?(?:pc|computer|machine|system|laptop)\b(?! (?:monitor|screen))|\b(?:shut ?down|power off)\s+(?:in|after)\s+(?:about\s+)?(?:\d+|an?|half an?)\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)\b|\bshut ?down\b.*\bwhen\b.*\b(done|finished|complete)", ol) \
            and not re.search(r"\b(why|how|can you|do you|will)\b.*\?$", ol):
        dm = re.search(r"\bin\s+(?:about\s+|around\s+)?(\d{1,4}|an?|half an?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b", ol)
        if dm and not re.search(r"\bwhen\b", ol):
            q = dm.group(1)
            n = 0.5 if q.startswith("half") else (1 if q in ("a", "an") else int(q))
            sec = int(n * (1 if dm.group(2).startswith("s") else 60 if dm.group(2).startswith("m") else 3600))
            return A("shutdown_pc", delay=max(10, min(86400, sec)))
        return A("shutdown_pc")
    # transcript
    if re.search(r"\b(save|write|export|make|take|put|copy|dump)\b.*\b(transcript|conversation|chat( log| history)?)\b|\b(transcript|chat log)\b.*\b(save|desktop|file|txt)\b", ol):
        f = [x for x in fp if x[0] in ("known", "path", "drive")]
        return A("save_transcript", **({"folder": f[-1][1]} if f else {}))
    # undo organize
    if re.search(r"\bundo\b.*\b(organi[sz]\w*|sort\w*|that|last|it)\b|\b(put|move) (them|the files|everything) back\b|\brevert\b.*\b(organi[sz]\w*|sort\w*)", ol) and not re.search(r"\bshut", ol):
        return A("undo_organize")
    # crash explainer / rolling log
    if re.search(r"\bwhy (did|does|do|is|has|was|would)\b.*\b(my )?(pc|computer|machine|system|it)\b.*\b(crash\w*|restart\w*|reboot\w*|shut\w* (off|down)|power\w* off|turn\w* off|bsod|blue screen|freez\w*|die|died|dying)\b"
                 r"|\bwhat (caused|causes|made)\b.*\b(crash|restart|reboot|shut ?off|blue screen|bsod)\b|\bexplain\b.*\b(crash\w*|bsod|blue screen|shut ?offs?|power ?offs?)\b"
                 r"|\b(crash|power[- ]?off|shut ?off|bsod)\b.*\b(history|log|events?|reasons?|causes?|explain\w*)\b|\bkeeps? (crashing|restarting|rebooting|shutting (off|down)|turning off)\b"
                 r"|\bwhat (happened|went wrong)\b.*\b(last night|crash|shut ?off|restart)\b"
                 r"|\b(any|recent|latest|did|has|have|had|were there)\b.*\b(crash\w*|bsods?|blue ?screens?|bluescreen\w*)\b(?!.*\b(?:game|app|program|photoshop|chrome|browser|obs)\b)"
                 r"|\b(pc|computer|system|machine|laptop)\b.*\b(crashed|bsod\w*|blue ?screened|bluescreened)\b|^\s*(?:any )?crash(?:es)?\s*$", ol):
        m = re.search(r"\b(\d{1,3})\s*days?\b", ol)
        return A("crash_explain", **({"days": int(m.group(1))} if m else {}))
    if re.search(r"\b(rolling|background|running|continuous)\b.*\blog\w*\b|\blog (my )?(pc|cpu|gpu|temps?|temperatures?|load)\b|\blogging\b.*\b(pc|temps?|load)\b", ol) \
            and re.search(r"\b(on|off|start|stop|enable|disable|turn|switch|begin|keep|status|running|enabled)\b", ol):
        if (re.match(r"\s*(?:is|are|does|do|did|what|whats|what's|how|has|was|which)\b", ol) or ol.endswith("?") or _ORIG[0].strip().endswith("?")) \
                and not re.search(r"\b(turn|switch|enable|disable|start|stop|begin|keep|please|pls|plz)\b", ol):
            return A("rolling_log", action="status")      # a question about it is a read, never a change
        if re.search(r"\b(status|state|enabled|running)\b", ol) and not re.search(r"\b(turn|switch|enable|disable|start|stop|begin|keep|please|pls|plz)\b", ol):
            return A("rolling_log", action="status")
        off = bool(re.search(r"\b(off|stop|disable|end|pause)\b", ol)) and not re.search(r"\bturn on\b|\bswitch on\b|\benable\b|\bstart\b", ol)
        return A("rolling_log", action="off" if off else "on")
    # chromecast playability
    if re.search(r"\bchromecast\b|\bcast\b", ol) and re.search(r"\b(will|would|can|could|does|do|is|are|check|test|compatible|compatibility|work|works|play|plays|direct ?play)\b", ol) \
            and not re.search(r"\b(fix|convert|make|remux|repair|copy|transcode|re-?encode)\b", ol):
        f = [x for x in fp if os.path.exists(x[1]) and x[0] == "path"]
        return A("cast_check", **({"path": f[0][1]} if f else {}))
    # list / open / drive usage
    if re.search(r"\b(list|show|what'?s|what is|whats|ls|dir|contents of|look in|browse)\b", ol) and re.search(r"\b(in|inside|on|of|under)\b|^(?:list|show|dir|ls)\b", ol) \
            and fp and not re.search(r"\b(tv|chromecast|jellyfin|playing|monitor|vitals|gpu|cpu|processes|space|taking up|biggest|largest)\b", ol) \
            and not re.search(r"\b(find|search|look for|locate|organi[sz]e|sort|categori[sz]e|rename|move|copy|read|summari[sz]e|label|tidy|zip|back ?up)\b", ol) and (fp[0][0] in ("known", "drive", "path")):
        return A("list_dir", path=fp[0][1])
    if re.search(r"\b(list|show|what'?s in|what is in|what do i have in)\b.*\b(this|the|current|that) (folder|directory)\b", ol) and kind == "folder":
        return A("list_dir")
    if re.search(r"\b(what'?s|what is|whats|who'?s) (taking up|using|eating|hogging|filling)\b.*\b(space|storage|disk|drive)\b|\bhow full\b|\b(disk|drive|storage) usage\b|\bwhere did (all )?my (space|storage)\b|\bbiggest (folders?|directories)\b|\bspace hogs?\b|\bwhich (drive|disk)s? .*(full|biggest|largest|most)\b|\bhow much (free )?(space|storage)\b.*\b(left|free|have|on)\b", ol):
        if kind == "folder" and not fp:
            return A("largest_files")
        if fp:
            return A("drive_usage", path=fp[0][1])
        return A("drive_usage")
    if re.fullmatch(r"(?:please |can you |could you )?(?:open|show me|show|go to|pull up|browse)(?: up)? (?:the |my )?(?:.+)", ol) and fp and fp[0][2] <= 25 \
            and not re.search(r"\bjellyfin\b|\bmonitor\b", ol) and len(ol) - (fp[0][3]) < 25:
        return A("open_path", path=fp[0][1])
    m = re.fullmatch(r"(?:please |can you |could you )?(?:open|launch|start|run|fire up|bring up)\s+(?:up )?(?:the |my )?(?P<n>[a-z][a-z0-9 .\-+&']{1,40}?)(?: app| program| application)?", ol)
    if m and not re.search(r"\bjellyfin\b|\bmonitor\b|\bvitals\b|\bgauges?\b|\bmeters?\b|\bdashboard\b", ol):
        from . import sysops
        target, nm = sysops.resolve_app(m.group("n"))
        if target:
            return A("launch_app", name=nm)
    # make folder
    m = re.search(r"\b(?:make|create|add|set up|start|new)\s+(?:me\s+)?(?:a |an |the )?(?:new )?(?:folder|directory)s?(?:\s+(?:called|named|for|titled|labelled|labeled))?\s+(?P<n>.+?)(?:\s+(?:in|on|inside|under|at|within)\s+(?P<w>.+?))?(?:\s+(?:and|then)\s+.*)?$", o, re.I)
    if m and _clean_arg(m.group("n")) and not re.search(r"\b(and|then)\b", _clean_arg(m.group("n")), re.I):
        name = _clean_arg(m.group("n"))
        w = _clean_arg(m.group("w"))
        if w:
            ww = paths.resolve(w, None)
            name = os.path.join(ww, name) if ww else name
        return A("make_folder", path=name)
    # copy / move / back up / put
    m = re.fullmatch(r"(?:please |can you |could you )?(?P<v>copy|duplicate|back ?up|move|put|relocate|transfer|send|drop)\s+(?P<s>.+?)\s+(?P<pr>to|into|onto|in|inside)\s+(?P<d>.+)", o, re.I)
    if m:
        verb = m.group("v").lower()
        src, dest = _clean_arg(m.group("s")), _clean_arg(m.group("d"))
        dest = re.sub(r"^(?:new )?(?:folder|directory)\s+(?:called|named|titled|labell?ed)\s+", "", dest, flags=re.I).strip("\"' ")
        if verb in ("put", "drop", "send") and m.group("pr").lower() == "to" and verb == "send":
            return None
        if dest and not _pronoun(dest) and not re.search(r"\b(jellyfin|tv|chromecast|youtube|email|clipboard)\b", ol):
            p = {"dest": dest}
            if not _pronoun(src):
                p["src"] = src
            return A("copy" if verb in ("copy", "duplicate", "backup", "back up") else "move", **p)
    # single rename
    m = re.fullmatch(r"(?:please |can you |could you )?rename\s+(?P<s>.+?)\s+(?:to|as)\s+(?P<n>.+)", o, re.I)
    if m and not re.search(r"\b(all|every|each|them|these|those|files|everything)\b", m.group("s"), re.I) \
            and not re.search(r"\b(lower|upper)\s?case|title case|capital\w*|numbered|numbers?|underscore|prefix|suffix|a ?z|describe|accura\w*|based on|from (their )?content", m.group("n"), re.I):
        s, n = _clean_arg(m.group("s")), _clean_arg(m.group("n"))
        if n and not re.search(r"[\\/:*?\"<>|]", n):
            return A("rename", new_name=n, **({} if _pronoun(s) else {"src": s}))
    # write a text file / append a note
    m = re.search(r"\b(?:write|create|make|save|start)\s+(?:me\s+)?(?:a |an )?(?:new )?(?:text |txt |plain )?(?:file|note|document|list)\b(?:\s+(?:called|named|titled)\s+(?P<n>.+?))?\s+(?:saying|that says|which says|with(?: the)? (?:text|words|content)|containing|with)\s*:?\s*(?P<t>.+)$", o, re.I)
    if m and m.group("t"):
        nm = _clean_arg(m.group("n"))
        f = [x for x in fp if x[0] in ("known", "path") and os.path.isdir(x[1])]
        p = {"text": m.group("t").strip().strip("\"'")}
        if nm and not re.search(r"[\\/:*?\"<>|]", nm):
            p["name"] = nm
        if f:
            p["folder"] = f[-1][1]
        return A("write_text_file", **p)
    m = re.search(r"\b(?:add|append|jot|write|make|take|save|put)\s+(?:down\s+)?(?:a\s+)?(?:quick\s+)?note\b(?:\s+to\s+(?P<f>.+?))?\s*(?::|-|saying|that says|to say|that|:)\s*(?P<t>.+)$|^note(?: to self)?\s*:\s*(?P<t2>.+)$", o, re.I)
    if m and (m.group("t") or m.group("t2")):
        f = _clean_arg(m.group("f")) if m.groupdict().get("f") else None
        if not f:
            return A("quick_note", action="add", text=(m.group("t") or m.group("t2")).strip()[:500])
        return A("append_note", text=(m.group("t") or m.group("t2")).strip(), **({"file": f} if f else {}))
    # organize by what's inside
    wants_org = re.search(r"\b(?:re-?)?(?:organi[sz]e|sort|categori[sz]e|tidy|group|label|catalog|classify)\w*\b|\bclean (?:up|out)\b", ol)
    renamey = re.search(r"\b(re-?name|re-?title|l[ae]b[ae]?l\w*|call them)\b.*\b(describe|accura\w*|based on|from (their )?(contents?|text)|by (what|content)|what('s| is) in|what they|properly|meaningful|descriptive)\b|\b(describe|accura\w*)\b.*\bnames?\b", ol)
    if (wants_org or renamey) and not re.search(r"\b(films?|movies?|jellyfin)\b", ol) and kind != "video" \
            and not re.search(r"\bby (type|date|month|kind|extension|file type)\b", ol):
        p = {}
        if fp:
            p["path"] = fp[0][1]
        if re.search(r"\b(re-?name|re-?title|l[ae]b[ae]?l\w*|call them|describe|accura\w*)\b", ol):
            p["rename"] = True
        if renamey and not wants_org:
            p["by"] = "none"
        elif re.search(r"\bby (type|kind)\b", ol):
            p["by"] = "type"
        return A("smart_organize", **p)
    # read a document
    readish = re.search(r"\b(read|summari[sz]e|skim|tl;?dr|what does|what'?s in|what is in|what'?s this (file|document|pdf) about|tell me (what|about)|look (at|through)|go through|explain)\b", ol)
    filey = re.search(r"\b(pdf|docx?|document|file|txt|text file|letter|contract|resume|invoice|statement|manual|paper|report|it|this|that)\b", ol) or any(os.path.isfile(x[1]) for x in fp)
    pdf_text_phrase = re.search(r"\b(pdf|document) (to|into|as) (text|txt)\b|\bextract (the )?text\b|\btext (out )?of\b", ol)
    if readish and filey and not pdf_text_phrase and (hasp) and not re.search(r"\b(folder|folders|directory|drive)\b", ol) \
            and not re.search(r"\b(subtitles?|lyrics|movie|show)\b", ol) and not re.search(r"^can you read\b|^are you able", ol):
        f = [x for x in fp if os.path.isfile(x[1])]
        p = {}
        if f:
            p["path"] = f[0][1]
        q = None
        m = re.search(r"\b(?:say|says|mention\w*|state\w*|tell\w*)\s+(?:about|on|regarding)\s+(.+)$", o, re.I)
        if m:
            q = m.group(1)
        elif re.search(r"\?$", o) or re.match(r"(?:what|when|who|how|where|which|does|is|are|do)\b", ol):
            q = o
        if q and len(q) <= 200 and not re.fullmatch(r"(what'?s in|what is in) (this|the|that) (file|document|pdf)", ol):
            p["question"] = q[:200]
        return A("read_file", **p)
    # search by name and content
    m = re.search(r"\b(?:search|find|look for|look up|locate|hunt for|dig up)\b", ol)
    if m and not re.search(r"\b(bigger|larger|smaller|older|newer|over|under|more than|less than|\d+\s?(mb|gb|kb)|days?|weeks?|months?|duplicates?|bars?|jellyfin|library|movies?|films?|shows?|episodes?|upscal\w*)\b", ol):
        contenty = re.search(r"\b(about|containing|contain|mention\w*|that (say|has|have|include)|with the (word|words|text)|inside|content\w*|talk\w* about|regarding|related to)\b", ol)
        scopey = re.search(r"\b(everywhere|my pc|my computer|all my|on my (pc|computer)|whole|entire|libraries|library|normal places)\b|\b(files?|documents?|docs?|pdfs?|notes?|letters?)\b", ol)
        if contenty or (scopey and fp) or re.search(r"\bsearch\b.*\bfor\b", ol):
            qm = re.search(r"\b(?:about|containing|contain|mention\w*|that (?:say|says|has|have|include)|with the (?:word|words|text)|regarding|related to|named|called|for)\s+(?P<q>.+?)(?:\s+(?:in|on|from|under|inside|within)\s+.+)?$", o, re.I)
            q = _clean_arg(qm.group("q")) if qm else ""
            q = re.sub(r"^(?:the (?:word|words|text) )", "", q, flags=re.I)
            if q and len(q) >= 2 and not _pronoun(q):
                p = {"query": q[:100]}
                wh = [x for x in fp if x[0] in ("known", "path", "drive") and os.path.isdir(x[1])]
                if wh:
                    p["where"] = wh[-1][1]
                if re.search(r"\b(name|names|named|called|filename)\b", ol) and not contenty:
                    p["content"] = False
                return A("search_files", **p)
    return None


# ---------------- v6: slow/loud/hot, alerts, snapshot, captures, network drive, reminders/notes, games, drivers ----------------
_CRASHY = r"\b(crash\w*|restart\w*|reboot\w*|shut\w* off|power\w* off|bsod|blue screen)\b"
_PCW = r"(?:pc|computer|system|machine|laptop|rig)"
_BAD = r"(?:slow|laggy|lagging|hot|warm|loud|noisy|sluggish|overheat\w*|stutter\w*|freezing|spinning|roaring|screaming)"
_CAPN = r"(?:captures?|clips?|recordings?|gameplay|shadow ?play|\bobs\b|game ?bar|game clips|screenshots?|shorts? candidates?|highlights?)"
_TVW = r"\b(tv|television|chromecast|living room|jellyfin)\b"


def _num_after(t, words, lo=20, hi=130):
    m = re.search(r"\b(?:" + words + r")\b[^\d]{0,32}?(\d{2,3})(?:\s*(?:degrees|deg|c|celsius|%|percent))?\b", t)
    if m and lo <= int(m.group(1)) <= hi:
        return int(m.group(1))
    return None


_NUMW = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_MINW = {"fifteen": 15, "thirty": 30, "forty five": 45, "forty-five": 45, "fortyfive": 45, "ten": 10, "twenty": 20, "fifty": 50, "o'clock": 0, "oclock": 0, "oh five": 5}
_WDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_UNIT_AFTER = r"(?!\s*(?:minutes?|mins?|hours?|hrs?|seconds?|secs?|days?|times?|%|percent|degrees))"


def _ampm(x):
    return (x or "").lower().replace(".", "")[:2] or None


def _clock_in(o):
    """First clock time in the text -> (hour, minute, 'am'|'pm'|None, start, end), or None. Handles 5pm, 5:30, 'at 5', 'at like five thirty', noon."""
    m = re.search(r"(?<![\d:.])(?:\b(?:at|by|around|@)\s*)?(?:like\s+)?(\d{1,2}):(\d{2})\s*(a\.?m\.?|p\.?m\.?)?(?![\d:])", o, re.I)
    if m:
        return int(m.group(1)), int(m.group(2)), _ampm(m.group(3)), m.start(), m.end()
    m = re.search(r"(?<![\d:.])(?:\b(?:at|by|around|@)\s*)?(?:like\s+)?(\d{1,2})\s*(a\.?m\.?|p\.?m\.?)(?![a-z\d])", o, re.I)
    if m:
        return int(m.group(1)), 0, _ampm(m.group(2)), m.start(), m.end()
    m = re.search(r"\b(?:at|by|around|@)\s*(?:like\s+)?(\d{1,2})(?![\d:])" + _UNIT_AFTER, o, re.I)
    if m and 0 <= int(m.group(1)) <= 24:
        return int(m.group(1)), 0, None, m.start(), m.end()
    m = re.search(r"\b(?:at|by|around)\s*(?:like\s+)?(" + "|".join(_NUMW) + r")(?:[ -](fifteen|thirty|forty[ -]?five|ten|twenty|fifty|o'?clock|oh five))?\s*(a\.?m\.?|p\.?m\.?)?\b", o, re.I)
    if m:
        mm = _MINW.get((m.group(2) or "").lower().replace("  ", " "), 0) if m.group(2) else 0
        return _NUMW[m.group(1).lower()], mm, _ampm(m.group(3)), m.start(), m.end()
    m = re.search(r"\b(?:at |by |around )?(noon|midday|midnight)\b", o, re.I)
    if m:
        return 12, 0, ("am" if m.group(1).lower() == "midnight" else "pm"), m.start(), m.end()
    return None


def _weekday_in(ol):
    m = re.search(r"\b(?:on |next |this )?(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?\b", ol)
    return (_WDAYS[m.group(1)[:3]], m.group(0)) if m else None


def _ORIG_WD(ol, wd):
    return wd[1]


_NOTE_LEAD = (r"(?:(?:make|take|add|write|save|put|jot|create|start)\s+(?:me\s+)?(?:a\s+|an\s+)?(?:quick\s+|new\s+)?note|quick note|note to self|note)")
_NOTE_LOOSE = r"(?:(?:write|jot|note|put|type)\s+(?:this|that|it)\s+down|jot down|note down|write down|remember (?:that|to))"


def _note_match(o):
    """'note: x' / 'make a note that x' / 'quick note: x' / 'write this down: x' -> the note text, '' for an empty note, None if not a note."""
    if re.match(r"\s*(?:show|list|search|find|what|read|open|see|view|delete|cancel)\b", o, re.I):
        return None
    m = re.match(r"\s*(?:please\s+|pls\s+)?" + _NOTE_LEAD + r"\b(?:\s*[:\-,]\s*|\s+(?:that|saying|says|to say)\b\s*[:\-,]?\s*|\s*$)(.*)$", o, re.I)
    if m and not re.match(r"\s*(?:to|in|on|called|named|file)\b", m.group(1), re.I):
        return m.group(1).strip(" .\"'")
    m = re.match(r"\s*(?:please\s+)?" + _NOTE_LOOSE + r"\b\s*[:\-,]?\s*(.*)$", o, re.I)
    if m:
        txt = m.group(1).strip(" .\"'")
        return "" if re.fullmatch(r"(?:this|that|it|me)?", txt.lower()) else txt
    return None


def _parse_v6(t, kind, A):
    from . import extras, reminders
    o = _o()
    ol = o.lower()
    # 1. why is my PC slow / loud / hot -> one sentence
    if not re.search(_CRASHY, t) and (
            re.search(r"\bwhy\b.*\b(" + _PCW + r"|everything|game|games|it|fans?)\b.*\b" + _BAD + r"\b", t)
            or re.search(r"\b(?:is|are|feels?|keeps?|running|getting|so|too)\s+(?:my\s+)?(?:" + _PCW + r")\b.*\b" + _BAD + r"\b|\b" + _PCW + r"\b.*\b(?:is|feels|keeps|running|getting|so|too)\b.*\b" + _BAD + r"\b", t)
            or re.search(r"^\s*(?:my\s+)?" + _PCW + r"\s+(?:is\s+|feels\s+|so\s+|too\s+|really\s+|very\s+)*" + _BAD + r"\b", t)
            or re.search(r"\bwhat'?s (slowing|heating|wrong with)\b.*\b" + _PCW + r"\b|\bwhy is everything (so )?slow\b|\bfans?\b.*\b(so loud|too loud|are loud|is loud|loud|noisy)\b", t)):
        return A("why_slow")
    # 2. temperature / fan alerts
    _alw = r"(?:alerts?|alertz|alrts?|warnings?|notifications?|notifs?)"
    _hotw = r"(?:temp\w*|fans?|heat\w*|thermal|overheat\w*|hot|cpu|gpu|graphics)"
    _bare_alert = re.fullmatch(r"\s*(?:please |pls |plz |can you |could you )?(?:(?:turn|switch|set|put|stop|start|enable|disable|show|check|what|whats|what's|are|is|any)\s+)?(?:(?:my|the|temp\w*|sparky|on|off|any|are|is)\s+)*alerts?(?:\s+(?:on|off|status|please|pls|plz|enabled|running))*\s*", t)
    if (re.search(r"\b" + _alw + r"\b", t) and re.search(r"\b" + _hotw + r"\b", t)) or _bare_alert \
            or re.search(r"\b(?:warn|alert|notify|tell|ping|let)\s+me\b.*\b(?:when|if|whenever|once)\b.*(?:\btemps?\w*|\bhot\b|\bheat\w*|overheat\w*|\b(?:cpu|gpu|fans?|graphics)\b.*\b(?:hot|high|warm|\d+))", t):
        p = {}
        for key, words in (("cpu_temp", "cpu|processor"), ("gpu_temp", "gpu|graphics|video card")):
            v = _num_after(t, words)
            if v:
                p[key] = v
        v = _num_after(t, "fan|fans", 20, 100)
        if v:
            p["fan_pct"] = v
        if not any(k in p for k in ("cpu_temp", "gpu_temp", "fan_pct")):
            m = re.search(r"\b(?:hits?|reaches|gets?|goes|above|over|passes|exceeds)\s+(?:to\s+)?(\d{2,3})\b", t)
            if m and 40 <= int(m.group(1)) <= 110 and not re.search(r"\bfans?\b", t):
                if not re.search(r"\bgpu|graphics\b", t):
                    p["cpu_temp"] = int(m.group(1))
                if not re.search(r"\bcpu|processor\b", t):
                    p["gpu_temp"] = int(m.group(1))
        m = re.search(r"\b(?:every|cooldown|at most once every)\s+(\d{1,3})\s*(?:min|mins|minutes)\b", t)
        if m:
            p["cooldown_min"] = int(m.group(1))
        asked = re.match(r"\s*(?:is|are|do|does|did|what|whats|what's|how|which|show|check|status|any)\b", t) or _ORIG[0].strip().endswith("?")
        cmdv = re.search(r"\b(turn|switch|enable|disable|stop|start|activate|please|pls|plz|set|put)\b", t)
        if asked and not cmdv and not any(k in p for k in ("cpu_temp", "gpu_temp", "fan_pct", "cooldown_min")):
            p["action"] = "status"
        elif re.search(r"\b(off|disable|disabled|stop|no more|cancel|silence|mute|kill)\b", t) and not re.search(r"\b(?:alert|warn|notify|tell|ping|let) me\b", t):
            p["action"] = "off"
        elif re.search(r"\b(on|enable|enabled|start|activate|alert me|warn me|notify me|tell me|let me know|ping me)\b", t):
            p["action"] = "on"
        elif not any(k in p for k in ("cpu_temp", "gpu_temp", "fan_pct", "cooldown_min")):
            p["action"] = "status" if not re.search(r"\b(?:warn|alert|notify|tell|ping|let)\s+me\b", t) else "on"
        return A("alerts", **p)
    # 4. one-file PC snapshot
    if (re.search(r"\bsnapshot\b", t) and re.search(r"\b(pc|computer|system|machine|specs?|my|sparky)\b", t)) or \
            re.search(r"\b(save|export|write|create|generate|make|dump)\b.*\b(pc|computer|system)\b.*\b(specs?|report|info|information)\b|"
                      r"\b(save|export|write|dump)\b.*\b(my )?specs?\b.*\b(file|desktop|text|txt)\b", t):
        return A("pc_snapshot")
    # 11. capture & clip organizer
    if re.search(r"\b(organi[sz]e|sort|tidy|tidy up|clean up|gather|collect|group|file|arrange)\b", t) and re.search(_CAPN, t) \
            and not re.search(r"\b(make|cut|trim|turn|convert|export)\b.*\bshort\b(?! candidates)", t):
        p = {}
        fp = _found()
        if fp:
            p["path"] = fp[0][1]
        if re.search(r"shorts? candidates?|\b(gather|collect|find|pull)\b.*\bshorts?\b", t) and not re.search(r"\b(by game|sort|organi[sz]e)\b", t):
            p["what"] = "shorts"
        elif re.search(r"\bwithout (the )?shorts\b|\b(just|only) by game\b|\bno shorts\b", t):
            p["what"] = "sort"
        return A("capture_organize", **p)
    # 18. router / network drive
    if re.search(r"\b(check|test|ping|is|how'?s|status of|reach|see if)\b.*\b(router|nas|network (drive|share|folder|storage|location|disk)|mapped drive|smb share|file server)\b"
                 r"|\bhow much (space|storage)\b.*\b(nas|router|network (drive|share)|mapped drive)\b|\b(nas|router|network drive|mapped drive)\b.*\b(up|online|reachable|working|alive|down|free space|space left)\b", t):
        p = {}
        m = re.search(r"\\\\[^\s\"'<>|?*]+", o) or re.search(r"\b((?:\d{1,3}\.){3}\d{1,3})\b", o) or re.search(r"(?<![A-Za-z0-9])([A-Za-z]):(?![\w])", o) \
            or re.search(r"\b([A-Za-z]) drive\b", o)
        if m:
            p["path"] = m.group(m.lastindex or 0).rstrip(".,;)")
            if re.fullmatch(r"[A-Za-z]", p["path"]):
                p["path"] += ":"
        if re.search(r"\b(remember|save (it|that|this)|keep (it|that)|store (it|that))\b", t):
            p["remember"] = True
        return A("net_drive_check", **p)
    # 19. reminders
    if re.search(r"\b(show|list|what|which|any|see|view|do i have)\b.*\b(my |the |all )?(reminders?|timers?)\b|^\s*(my )?(reminders?|timers?)\s*$", t):
        return A("reminder", action="list")
    if re.search(r"\b(cancel|delete|remove|drop|forget|clear|stop)\b.*\b(reminders?|timers?)\b", t):
        p = {"action": "cancel"}
        m = re.search(r"(?:number|no\.?|#|reminder|timer)\s*(\d{1,2})\b", t)
        if m:
            p["n"] = int(m.group(1))
        elif re.search(r"\b(all|every|everything)\b", t):
            p["all"] = True
        else:
            m = re.search(r"\b(?:about|for|to)\s+(.+)$", ol)
            if not m:
                return A("reminder", action="cancel")
            p["text"] = m.group(1)[:120]
        return A("reminder", **p)
    nm = _note_match(o)
    if nm is not None:
        if not nm:
            return None
        return A("quick_note", action="add", text=nm[:500])
    rem = re.search(r"\b(?:remind me|set (?:a |an )?(?:reminder|alarm)|reminder|don'?t let me forget)\b", t)
    if rem and not re.search(r"\bin\s+(?:about\s+|around\s+|like\s+)?\d+(?:\.\d+)?\s*(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", t):
        ck = _clock_in(o)
        day = "tomorrow" if re.search(r"\btomorrow\b", ol) else None
        wd = _weekday_in(ol)
        rel = re.search(r"\bin\s+(a|an|half an?)\s+(hour|minute|min)\b", ol)
        spans = []
        due_at, seconds = None, None
        if rel:
            seconds = int((0.5 if rel.group(1).startswith("half") else 1) * (3600 if rel.group(2) == "hour" else 60))
            spans.append(rel.span())
        elif ck:
            hh, mm, ampm, s0, e0 = ck
            spans.append((s0, e0))
            if not ampm:
                if re.search(r"\b(tonight|this evening|in the evening|this afternoon|in the afternoon|at night)\b", ol) and 1 <= hh <= 11:
                    ampm = "pm"
                elif re.search(r"\b(in the morning|this morning)\b", ol) and 1 <= hh <= 11:
                    ampm = "am"
            try:
                if wd is not None:
                    import datetime as _dt
                    now = _dt.datetime.now()
                    ah = hh if ampm else (hh + 12 if (1 <= hh <= 6 or hh == 12) else hh)
                    if ampm:
                        ah = hh % 12 + (12 if ampm == "pm" else 0)
                    tgt = (now + _dt.timedelta(days=(wd[0] - now.weekday()) % 7)).replace(hour=ah % 24, minute=mm, second=0, microsecond=0)
                    if tgt <= now:
                        tgt += _dt.timedelta(days=7)
                    due_at = tgt.strftime("%Y-%m-%d %H:%M")
                else:
                    due = reminders.resolve_clock(hh, mm, ampm, day)
                    due_at = __import__("datetime").datetime.fromtimestamp(due).strftime("%Y-%m-%d %H:%M")
            except Exception:
                return None
        txt = o
        for s0, e0 in sorted(spans, reverse=True):
            txt = txt[:s0] + " " + txt[e0:]
        if wd is not None and (due_at or seconds):
            txt = re.sub(r"\b(?:on |next |this )?" + re.escape(_ORIG_WD(ol, wd)) + r"\b", " ", txt, flags=re.I)
        txt = re.sub(r"\b(?:please |pls |can you |could you )?(?:remind me|set (?:a |an )?(?:reminder|alarm)|reminder|don'?t let me forget)\b|\b(?:tomorrow|today|tonight|this (?:morning|afternoon|evening)|in the (?:morning|afternoon|evening))\b|\b(?:please|pls|plz)\b", " ", txt, flags=re.I)
        txt = re.sub(r"\s+(?:at|by|around|on|for)\s*$", "", re.sub(r"\s+", " ", txt).strip(" :,-."), flags=re.I)
        txt = re.sub(r"^[\s:,\-]*(?:to|that|about|of)\s+", "", txt, flags=re.I).strip(" :,-.")
        p = {"action": "add", "text": (txt or "Reminder")[:120]}
        if due_at:
            p["at"] = due_at
        elif seconds:
            p["seconds"] = seconds
        return A("reminder", **p)         # no time given: the runner answers 'When?' instead of guessing
    if re.search(r"\b(search|find|look)\b.*\b(?:my |quick |the )?notes\b", t) and not re.search(r"\b(file|txt|document|folder|desktop|documents)\b", t):
        m = re.search(r"\bnotes?\s+(?:for|about|on)\s+(.+)$|\b(?:for|about)\s+(.+?)\s+in (?:my )?(?:quick )?notes\b", ol)
        q = next((g for g in m.groups() if g), None) if m else None
        return A("quick_note", action="search", query=q[:80]) if q else A("quick_note", action="list")
    if re.search(r"\b(show|list|what are|see|read|open|give me|view)\b.*\b(my |the )?(quick )?notes\b|^\s*(my )?(quick )?notes\s*$", t) and not re.search(r"\b(file|txt|document|folder|desktop|documents)\b", t) and not _found():
        m = re.search(r"\b(?:notes?)\s+(?:about|on|for)\s+(.+)$", ol)
        return A("quick_note", action="search", query=m.group(1)[:80]) if m else A("quick_note", action="list")
    # 22. game & emulator launcher (names come from config + built-in emulator names)
    emus, games = extras.known_names()
    known = emus | games
    for rx in (r"^(?:please )?(?:launch|start|run|open|boot|fire up|load)\s+(?:up )?(?:the |my )?(?P<emu>[\w.\- ]+?)\s+(?:with|using|and (?:load|play|run|open|start)|loading|running|playing)\s+(?P<game>.+)$",
               r"^(?:please )?(?:play|launch|start|run|open|boot)\s+(?:the |my )?(?P<game>.+?)\s+(?:on|in|with|using|through)\s+(?:the |my )?(?P<emu>[\w.\-]+)$",
               r"^(?:please )?(?:launch|start|run|open|play|boot|fire up)\s+(?:the |my )?(?:game |emulator )?(?P<emu>[\w.\- ]+?)$"):
        m = re.match(rx, o, re.I)
        if m and m.group("emu").strip().lower() in known and not re.search(_TVW, ol):
            p = {"name": m.group("emu").strip()}
            if "game" in m.groupdict() and m.group("game"):
                p["game"] = m.group("game").strip(" .\"'")[:100]
            return A("game_launch", **p)
    # 25. driver / BIOS / Windows build inventory
    if not re.search(r"\b(install|uninstall|download|flash|roll ?back|reinstall)\b|\bupdate (my|the|all)\b", t) or re.search(r"\b(latest|newest|up to date|current)\b", t):
        if re.search(r"\b(list|show|what|which|check|see|read|view|tell me|give me|get)\b.*\b(drivers?|bios|chipset|firmware|windows (build|version))\b"
                     r"|\bdriver (versions?|inventory|list)\b|\bwhat version (of|is)\b.*\b(driver|bios|windows|chipset)\b"
                     r"|\b(do i have|is my|are my)\b.*\b(latest|newest|up to date|current|old|outdated)\b.*\b(drivers?|bios|chipset)\b"
                     r"|\b(is|are)\b.*\b(drivers?|bios|chipset)\b.*\b(latest|newest|up to date|current|old|outdated)\b", t):
            return A("driver_inventory")
    return None


def _parse_tools(t, kind, A):
    s = t.strip()
    pdfish = kind == "pdf" or re.search(r"\bpdfs?\b", t)
    libish = re.search(r"\b(films?|movies?|library|jellyfin)\b", t)
    r = _parse_v6(t, kind, A)
    if r:
        return r
    r = _parse_files(t, kind, A)
    if r:
        return r

    # ---- cheap generic Jellyfin (specific titles / random-episode wording are left to the LLM) ----
    playish = bool(re.search(r"\bon (?:the |my |our )?(tv|television|chromecast|living room)\b", t)
                   or (re.search(r"\b(play|watch|put on|queue)\b", t)
                       and re.search(r"\b(tv|television|chromecast|living room|device)\b", t)))
    if re.search(r"\b(list|show|which|what)\b.*\b(devices?|sessions?|tvs?|chromecasts?|clients?)\b"
                 r"|\b(devices?|tvs?|chromecasts?)\b.*\b(available|connected|online|jellyfin)\b"
                 r"|what'?s (playing |on )?(my |the )?(tv|chromecast|living room)", t) and not playish:
        return A("list_devices")
    if re.search(r"\b((start|boot|bring)\s+up|start|open|launch|boot)\b.*\bjellyfin\b"
                 r"|\bjellyfin\b.*\b(web ?ui|dashboard|server|app|home)\b", t) and not playish \
            and not re.search(r"\b(rescan|refresh|scan)\b", t):
        return A("open_jellyfin")
    if re.search(r"\b(pause|resume|unpause|stop|seek|skip to|jump to)\b", t) and \
            re.search(r"\b(tv|chromecast|jellyfin|playback|living room)\b", t):
        if re.search(r"\bseek|skip to|jump to\b", t):
            act, ts = "seek", parse_times(t)
            if not ts:
                return None
            return A("control_device", action=act, start_seconds=ts[0], **({"device": "tv"} if re.search(r"\btv\b", t) else {}))
        act = "pause" if re.search(r"\bpause\b", t) and not re.search(r"\b(unpause|resume)\b", t) else \
              "stop" if re.search(r"\bstop\b", t) else "resume"
        dev = None
        m = re.search(r"\bon (?:the |my |our )?(.+)$", t)
        if m:
            dev = m.group(1).strip()
        elif re.search(r"\btv\b", t):
            dev = "tv"
        elif re.search(r"chromecast", t):
            dev = "chromecast"
        return A("control_device", action=act, **({"device": dev} if dev else {}))
    if re.search(r"\b(search|find|look up|look for)\b.*\b(jellyfin|media library|my (movies|shows|films|jellyfin library))\b", t):
        q = _quoted()
        if not q:
            m = re.search(r"\b(?:for|about)\s+(.+)$", t)
            q = [m.group(1).strip().strip(" .")] if m else []
        typ = "movie" if re.search(r"\b(movies?|films?)\b", t) else "series" if re.search(r"\b(shows?|series|tv)\b", t) else None
        p = {}
        if q:
            p["query"] = q[0][:80]
        if typ:
            p["type"] = typ
        return A("search_library", **p)

    # ---- quick utils (no file needed) ----
    m = re.search(r"\b(?:remind me|timer|alarm)\b.*?\b(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b(.*)$", t)
    if m:
        p = {"seconds": _secs(m.group(1), m.group(2))}
        lab = re.sub(r"^\s*(?:to|that|about)\s+", "", m.group(3)).strip()
        if lab:
            p["label"] = lab[:40]
        return A("timer", **p)
    if re.search(r"\b(flip|toss)\b.*\bcoin\b|\bcoin (flip|toss)\b", t):
        return A("random", kind="coin")
    m = re.search(r"\broll\b.*?\b(?:a )?d(\d+)\b|\broll (?:a )?(?:die|dice)\b|\b(?:a )?d(\d{1,3}) roll\b", t)
    if m:
        n = m.group(1) or m.group(2)
        return A("random", kind="dice", **({"a": int(n)} if n else {}))
    if re.search(r"\b(uuid|guid)\b", t):
        return A("random", kind="uuid")
    if re.search(r"\bpassword\b", t) and re.search(r"\b(make|generate|create|give|new|random|strong)\b", t):
        m = re.search(r"\b(\d{1,2})\s*(?:char|digit|letter)", t)
        return A("random", kind="password", **({"a": int(m.group(1))} if m else {}))
    if re.search(r"\b(random|pick)\b.*\bnumber\b", t):
        ns = re.findall(r"-?\d+", t)
        p = {}
        if len(ns) >= 2:
            p = {"a": int(ns[0]), "b": int(ns[1])}
        return A("random", kind="number", **p)
    m = re.search(r"\b(?:days?|how long)\s+(?:until|till|to|since)\b", t)
    if m and _date_phrase(t):
        return A("clock", until=_date_phrase(t))
    if re.search(r"\bwhat('?s| is)? (the )?(time|date|day)\b|\bwhat time is it\b|\bwhat day is it\b|\btoday'?s date\b|\bcurrent time\b", t):
        return A("clock")
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*(?:\u00b0\s*)?([a-z]{1,10}|\u00b0[cf])\s+(?:to|in|into|as)\s+(?:\u00b0\s*)?([a-z]{1,10})\b", t)
    if m:
        from .tools import UNITS
        a, b = m.group(2), m.group(3)
        if a in UNITS and b in UNITS and UNITS[a][0] == UNITS[b][0]:
            return A("units", value=float(m.group(1)), **{"from": a, "to": b})
    m = re.fullmatch(r"\s*(?:calc(?:ulate)?|compute|what'?s|what is|math|=)?\s*([\d(][\d+\-*/().%\s^\u00d7]*[\d)%]|\d+(?:\.\d+)?\s*%\s*of\s*[\d.]+)\s*\??\s*", t)
    if m and re.search(r"[+*/^%\u00d7]|\d\s*-\s*\d|\bof\b", m.group(1)) and not re.fullmatch(r"\s*\d+\s*", m.group(1)):
        return A("calc", expr=m.group(1).replace("\u00d7", "*").strip())
    # ---- read-only PC helper ----
    if re.search(r"kernel.?power|event (id )?41|unexpected (shut ?down|restart)|(how many|count).*(crash|bsod|blue screen|unexpected)|(crash|bsod|blue screen)es?.*(count|how many)", t):
        d = 30
        m = re.search(r"(\d+)\s*(days?|weeks?|months?|years?)", t)
        if m:
            d = int(m.group(1)) * {"d": 1, "w": 7, "m": 30, "y": 365}[m.group(2)[0]]
        elif re.search(r"\b(this |last |past )?week\b", t):
            d = 7
        elif re.search(r"\byear\b", t):
            d = 365
        return A("kernel_power", days=max(1, min(365, d)))
    if re.search(r"\btemp(orary)? (files?|folders?)\b|\bhow big.*\btemp\b|%temp%", t):
        return A("temp_files")
    # ---- PC monitoring (conversational; all read-only) ----
    P = lambda what, **k: A("pc_health", what=what, **k)
    tempish = re.search(r"\b(temp|temps|temperatures?|hot|heat|thermals?|cool(ing)?|overheat\w*)\b", t)
    if re.search(r"\bwhy\b.*\b(pc|computer|system|machine|laptop|rig|game|games|it)\b.*\b(slow|laggy|lagging|hot|warm|stuttering|stutter\w*|freezing|loud|sluggish|overheat\w*|running hot)\b"
                 r"|\b(my )?(pc|computer|system|machine|laptop|rig)\b.*\b(is|feels|keeps|running|getting)\b.*\b(slow|laggy|lagging|hot|sluggish|overheat\w*|stuttering|freezing)\b"
                 r"|\bwhat'?s wrong with my (pc|computer)\b|\bwhy is everything (so )?slow\b", t) and not re.search(r"\b(crash\w*|restart\w*|reboot\w*|shut\w* off|power\w* off|bsod|blue screen)\b", t):
        return P("why")
    if re.search(r"\bhow('?s| is| are)\b.*\b(my |the )?(pc|computer|system|machine|rig)\b.*\b(doing|running|holding up|looking|health\w*|going)\b"
                 r"|\b(pc|system|computer|machine) (health|checkup|check-up|report|overview|summary|vitals)\b|\bhealth check\b"
                 r"|\bis my (pc|computer|system|machine) (ok|okay|fine|healthy|alright|good)\b"
                 r"|\bshow (me )?(my )?(pc )?(vitals|stats)\b", t):
        return P("all")
    if re.search(r"\b(what|which|who)\b.*\b(using|eating|hogging|taking|maxing)\b.*\b(gpu|graphics|vram|video card)\b|\b(gpu|graphics card|video card|vram)\b.*\b(usage|used|load|busy|using|doing|memory|power|watts?|fan)\b|\bhow('?s| is) my (gpu|graphics card)\b", t) and not tempish:
        return P("gpu")
    if re.search(r"\b(what|which|who)\b.*\b(using|eating|hogging|taking|maxing)\b.*\b(cpu|processor)\b|\btop processes (by )?cpu\b", t):
        return P("processes", sort="cpu")
    if re.search(r"\b(cpu|processor)\b.*\b(usage|load|busy|percent|%|cores?|threads?|doing|using|maxed|pegged|100)\b|\bper.?core\b|\bhow busy\b|\bcore load\b|\bhow('?s| is) my (cpu|processor)\b", t) and not tempish:
        return P("cpu")
    if re.search(r"\b(ram|memory)\b.*\b(usage|used|left|free|doing|full|available)\b|\bhow much (ram|memory)\b|\bhow('?s| is) my (ram|memory)\b", t) and not re.search(r"\busing\b", t):
        return P("ram")
    if re.search(r"\bsmart\b|\b(drive|disk|ssd|hdd|nvme|hard drive)s? (health|status|condition|wear)\b|\bhealth of my (drives?|disks?|ssd|hdd)\b|\bhow (are|is) my (drives?|disks?|ssds?|hdds?)\b|\b(are|is) my (drives?|disks?|ssds?|hdds?) (healthy|ok|okay|fine|dying|failing|good)\b", t):
        return P("disks")
    if re.search(r"\b(network|internet|wi-?fi|net) (speed|usage|traffic|throughput)\b|\bbandwidth\b|\bping\b|\blatency\b|\b(upload|download) (speed|rate)\b|\bhow fast is my (internet|network|wi-?fi)\b", t):
        return P("network")
    if re.search(r"\buptime\b|\bhow long\b.*\b(pc|computer)\b.*\b(on|running|up)\b", t):
        return P("uptime")
    if re.search(r"\b(temp|temps|temperatures?|hot|heat|thermals?|cool(ing)?|overheat\w*)\b", t) and re.search(r"\b(gpu|cpu|pc|computer|card|graphics|processor|rig)\b", t):
        return A("pc_temps")
    if re.search(r"\b(gpu|cpu)\b.*\b(temp|hot|heat)", t) or re.fullmatch(r"\s*(temps?|temperatures?)\s*", t):
        return A("pc_temps")
    if re.search(r"what('?s| is) (using|eating|hogging|running)|memory hogs?|top processes|task manager|running processes|using (up )?(all )?(my )?(ram|memory|cpu)|\bram hog", t):
        return A("top_processes")
    if re.search(r"am i online|\b(internet|wi-?fi|network|connection)\b.*\b(working|down|up|on|ok|connected)\b|\b(check|test)\b.*\b(internet|connection|network)\b|\bmy (local )?ip\b", t):
        return A("net_check")
    if re.search(r"\bpc (status|health|stats)\b|system (status|info|stats|health)|how'?s my (pc|computer)|\buptime\b|how much (ram|memory)|\bcpu (usage|load)\b|\b(ram|memory) usage\b|health check", t) \
            and not re.search(r"space|disk|drive", t):
        return A("pc_status")
    # ---- documents ----
    if pdfish:
        pg = _pages_arg(t)
        if pg and re.search(r"\b(extract|keep|take|get|pull|save|only|just|pages?)\b", t):
            return A("pdf_extract", pages=pg)
        if re.search(r"\b(split|separate|burst)\b|one (pdf )?per page|each page", t):
            return A("pdf_split")
        if re.search(r"\b(merge|combine|join|stitch|concat\w*)\b", t):
            return A("pdf_merge")
        if re.search(r"how many pages|page count|\bpages\b.*\b(in|does)\b|\b(info|properties|details)\b", t):
            return A("pdf_info")
        if re.search(r"\btext\b|\btxt\b|\bwords\b|\bcopy the\b|\bread\b", t):
            return A("pdf_text")
        if re.search(r"\b(to|into|as|make|create)\b.*\bpdf\b", t) and kind in (None, "folder", "image") and not re.search(r"\b(from|this) pdf\b", t):
            return A("images_to_pdf")
    if re.search(r"\b(images?|pictures?|photos?|jpgs?|pngs?|scans?|screenshots?)\b.*\b(to|into|as)\b.*\bpdf\b|\bmake (a |one )?pdf\b", t):
        return A("images_to_pdf")
    # ---- archives & files ----
    if re.search(r"\bunzip\b|\bunpack\b|\bdecompress\b|\buncompress\b|extract (the |this )?(zip|archive)", t) or (kind == "zip" and re.search(r"\b(extract|open|unpack)\b", t)):
        return A("unzip")
    if re.search(r"\bzip\b|\barchive\b", t) and not re.search(r"\b(extract|unzip)\b", t):
        return A("zip_folder")
    if re.search(r"duplicat|\bdupes?\b|identical files|same files|copies of the same", t):
        rec = {"recursive": True} if re.search(r"subfolders?|recursive|inside (the )?folders|all folders|every folder", t) else {}
        if re.search(r"\b(move|aside|separate|quarantine|clean|get rid|put|sort|remove|delete|dump)\b", t):
            return A("move_duplicates", **rec)
        return A("find_duplicates", **rec)
    if re.search(r"\brename\b|\bbulk name\b|\bnumber (them|the files|these|all)\b|\b(add|put)\b.*\b(prefix|suffix)\b|\b(prefix|suffix)\b.*\b(files?|names?|them)\b|\b(lower|upper)\s?case\b.*\b(names?|files?|all)\b|\bcapitali[sz]e (the )?(names|files|all)\b", t) and not libish:
        q = _quoted()
        if re.search(r"\breplace\b", t) and len(q) >= 2:
            return A("bulk_rename", mode="replace", text=q[0], **{"with": q[1]})
        m = re.search(r"\breplace\s+(\S+)\s+with\s+(\S+)", _ORIG[0], re.I)
        if m:
            return A("bulk_rename", mode="replace", text=m.group(1), **{"with": m.group(2)})
        if re.search(r"spaces?\s+(to|with|into)\s+underscores?", t):
            return A("bulk_rename", mode="spaces_to_underscores")
        if re.search(r"(underscores?|dots?)\s+(to|with|into)\s+spaces?", t):
            return A("bulk_rename", mode="underscores_to_spaces")
        if re.search(r"\bdate\b", t):
            return A("bulk_rename", mode="date_prefix")
        if re.search(r"\b(lower\s?case|all lower)\b", t):
            return A("bulk_rename", mode="lower")
        if re.search(r"\b(upper\s?case|all caps|capitals)\b", t):
            return A("bulk_rename", mode="upper")
        if re.search(r"\b(title case|capitali[sz]e)\b", t):
            return A("bulk_rename", mode="title")
        if re.search(r"\b(clean|tidy|junk|tags)\b", t):
            return A("bulk_rename", mode="clean")
        for mode in ("prefix", "suffix"):
            if re.search(r"\b" + mode + r"\b", t):
                txt = (_quoted() or [_bare_after(mode)])[0]
                return A("bulk_rename", mode=mode, **({"text": txt} if txt else {}))
        if re.search(r"\bnumber|sequen|\b1,\s*2", t):
            q = _quoted()
            return A("bulk_rename", mode="number", **({"text": q[0]} if q else {}))
        return None
    if re.search(r"\b(organi[sz]e|sort|tidy( up)?|clean up)\b", t) and not libish and \
            re.search(r"\bby (type|date|month|kind|extension)\b|into (sub)?folders|\b(downloads|desktop)\b|\bfolders? by\b", t):
        return A("organize_files", by="date" if re.search(r"\bby (date|month)\b", t) else "type")
    if re.search(r"(taking|using|eating|hogging) (up )?(the |all )?(my )?(space|disk|storage)|\b(biggest|largest|big|huge)\b.*\b(files?|folders?)\b|space hogs?|what'?s (big|large)", t):
        return A("largest_files")
    m = re.search(r"\b(find|search|look for|locate|list|show)\b", t)
    if m and re.search(r"\b(files?|pdfs?|videos?|images?|photos?|pictures?|docs?|documents?|movies?|songs?|audio)\b|\.\w{2,4}\b", t) and not re.search(r"\bbars?\b|letterbox|upscal", t):
        p = {}
        ex = re.search(r"\b(?:\.?)(pdf|mkv|mp4|mov|avi|webm|png|jpe?g|gif|webp|mp3|wav|flac|zip|txt|docx?|xlsx?|iso|exe)\b", t)
        if ex:
            p["ext"] = {"jpeg": "jpg"}.get(ex.group(1), ex.group(1))
        else:
            kinds = {"video": "mp4", "movie": "mkv", "image": "jpg", "photo": "jpg", "picture": "jpg", "song": "mp3"}
            for k, e in kinds.items():
                if re.search(r"\b" + k + "s?\b", t):
                    p["ext"] = e
                    break
        q = _quoted()
        if q:
            p["name"] = q[0]
        else:
            nm = re.search(r"\b(?:named|called|containing|with)\s+(\S+)", _ORIG[0], re.I)
            if nm and nm.group(1).lower() not in ("a", "the", "size"):
                p["name"] = nm.group(1)
        sz = re.search(r"(?:bigger|larger|over|above|more) (?:than )?(\d+(?:\.\d+)?)\s*(mb|gb|megs?)", t)
        if sz:
            p["min_mb"] = float(sz.group(1)) * (1024 if sz.group(2) == "gb" else 1)
        ag = re.search(r"(?:last|past|newer than|within|since)\s+(\d+)\s*(days?|weeks?|months?)", t)
        if ag:
            p["newer_days"] = int(ag.group(1)) * {"d": 1, "w": 7, "m": 30}[ag.group(2)[0]]
        elif re.search(r"\btoday\b|\brecent(ly)?\b|\bthis week\b|\bnew(est)?\b", t):
            p["newer_days"] = 1 if "today" in t else 7
        if p:
            return A("find_files", **p)
    m = re.search(r"\b(sha-?256|sha-?1|md5)\b", t)
    if m or re.search(r"\b(checksum|hash)\b", t):
        return A("file_hash", algo=(m.group(1).replace("-", "") if m else "sha256"))
    # ---- media extras ----
    if re.search(r"(strip|remove|clean|wipe|delete|erase)\b.*\b(metadata|exif|gps|location data|geotag\w*)|\bmetadata\b.*\b(strip|remove|clean)", t):
        return A("strip_metadata")
    if re.search(r"silen(ce|t)\b", t) and re.search(r"\b(trim|cut|remove|strip|skip|delete|snip)\b", t) and kind != "video":
        return A("trim_silence")
    if re.search(r"\b(chromecast|cast)\b", t) and re.search(r"\b(copy|remux|version|new file|mkv|safe|ready)\b", t) or re.search(r"^ ?remux\b", t):
        return A("remux_chromecast")
    if re.search(r"\b(shorts?|tiktoks?|reels?)\b", t) and not re.search(r"\bcrop\b", t) and \
            re.search(r"\b(make|turn|create|cut|export|convert|render|clip|build)\b", t):
        p = {"mode": "crop"} if re.search(r"no blur|without (the )?blur|cropped|centre|center", t) else {}
        r = _range(t)
        if r:
            p.update(start=r[0], end=r[1])
        else:
            ts = parse_times(t)
            if ts and re.search(r"\b(from|starting|start|at)\b", t):
                p["start"] = ts[0]
        return A("shorts", **p)
    if re.search(r"\b(contact sheet|thumbnail grid|montage|proof sheet|overview of (the )?(images|photos|pictures))\b", t):
        return A("contact_sheet")
    if kind in (None, "video") and (re.search(r"^ ?(grab|get|save|take|export|capture|pull|snap)\b.*\b(frame|screenshot|still|snapshot|thumbnail|picture)\b", t) or re.search(r"\bframe (at|from)\b|\bscreenshot (at|of)\b|^ ?(thumbnail|screenshot)\b", t)):
        ts = parse_times(t)
        return A("frame", **({"at": ts[0]} if ts else {}))
    if kind in (None, "video") and (re.search(r"^ ?mute\b|\b(remove|strip|drop|kill|take out|get rid of|delete)\b\s+(the |all )?(audio|sound)\b(?! (as|to|into))|\bwithout (the )?(audio|sound)\b|\bsilent (copy|version)\b", t)) \
            and not re.search(r"\bextract|\bmp3|\bwav|\bflac", t):
        return A("mute")
    if re.search(r"\bnormali[sz]e\b|even out|level (out )?the (audio|volume|sound)|\bloudness\b", t) and kind != "folder":
        return A("normalize")
    if re.search(r"\b(louder|quieter|softer|boost|amplify|volume|turn (it )?(up|down)|lower the (sound|volume)|raise the (sound|volume)|too (quiet|loud))\b", t) and not re.search(r"\bspeed|\bslow", t):
        down = bool(re.search(r"quiet|soft|lower|down|reduce|decrease|less|too loud", t)) and not re.search(r"too quiet", t)
        m = re.search(r"(\d+(?:\.\d+)?)\s*db\b", t)
        if m:
            f = 10 ** ((-1 if down else 1) * float(m.group(1)) / 20)
        else:
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", t)
            x = re.search(r"(\d+(?:\.\d+)?)\s*x\b", t)
            if m and re.search(r"\b(by|more|less)\b", t):
                f = 1 - float(m.group(1)) / 100 if down else 1 + float(m.group(1)) / 100
            elif m:
                f = float(m.group(1)) / 100
            elif x:
                f = float(x.group(1))
            elif "double" in t or "twice" in t:
                f = 0.5 if down else 2.0
            elif "half" in t:
                f = 0.5
            else:
                f = 0.6 if down else 1.6
        return A("volume", factor=round(max(0.05, min(8.0, f)), 3))
    if kind in (None, "image") and re.search(r"black and white|\bb&w\b|\bb/w\b|gr[ae]y ?scale|monochrome|\bsepia\b|\bvintage\b|\bblur\w*|\bsharpen\w*|\binvert\w*|\bnegative\b|auto.?contrast|\bbrighten\w*|\bbrighter\b|\bdarken\w*|\bdarker\b|more contrast|increase contrast|\blighten\b|\bcontrast\b", t):
        mm = re.search(r"(\d+(?:\.\d+)?)\s*(%|px)?", t)
        if "sepia" in t or "vintage" in t:
            return A("image_filter", name="sepia")
        if re.search(r"black and white|b&w|b/w|gr[ae]y ?scale|monochrome", t):
            return A("image_filter", name="grayscale")
        if "blur" in t:
            return A("image_filter", name="blur", **({"amount": float(mm.group(1))} if mm and mm.group(2) != "%" else {}))
        if "sharpen" in t:
            return A("image_filter", name="sharpen")
        if re.search(r"invert|negative", t):
            return A("image_filter", name="invert")
        if "auto" in t:
            return A("image_filter", name="auto_contrast")
        amt = {"amount": 1 + float(mm.group(1)) / 100} if mm and mm.group(2) == "%" else {}
        if re.search(r"bright|lighten", t):
            return A("image_filter", name="brighten", **amt)
        if re.search(r"dark", t):
            return A("image_filter", name="darken", **amt)
        return A("image_filter", name="contrast", **amt)
    if re.search(r"\b(add|put|stamp|write|overlay)\b.*\b(text|caption|watermark|words|title|label)\b|\bcaption\b", t):
        q = _quoted()
        if q:
            pos = "top" if re.search(r"\btop\b", t) else "center" if re.search(r"\b(center|centre|middle)\b", t) else "bottom"
            return A("add_text", text=q[0], position=pos)
        return None
    if re.search(r"\b(join|merge|concat\w*|stitch|combine|append)\b", t) and (kind == "folder" or re.search(r"\b(videos?|clips?|recordings?|songs?|tracks?|audio files?|mp3s?|mp4s?)\b", t)):
        return A("concat")
    return None
