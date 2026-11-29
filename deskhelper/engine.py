"""Conversation engine: request text -> plan preview -> confirmed run. UI-independent and testable."""
import os
import random
import re
import threading

from . import extras, llm, paths, textread, userdata
from .media import Cancelled, OpError, fmt_size, kind_of, probe
from .ops import CATEGORIES, FS_OPS, IMMEDIATE_EXTRA, JF_OPS, NO_FILE_OPS, READ_ONLY_OPS, SPEC, TOOL_OPS
from .ops import validate
from .parser import parse, parse_chain, strip_fillers
from .runner import build_jobs, run_job

YES = {"yes", "y", "ok", "okay", "run", "run it", "go", "do it", "yep", "yeah", "sure", "confirm", "go ahead"}
NO = {"no", "n", "nvm", "cancel", "stop", "nope", "never mind", "nevermind", "abort"}
YES_RE = re.compile(r"^(?:yes|yeah|yep|yup|sure|ok|okay|go|do it|run it|run|proceed|confirm|go ahead|go for it|sounds good|looks good|that works|please do)\b[\s,!.]*(?:please|now|do it|go ahead|run it|thanks|thank you|sparky)?[\s!.]*$", re.I)
DECLINE_RE = re.compile(r"^(?:no|nope|nah|n|nvm|nm|cancel|stop|abort|skip|never ?mind|forget (?:it|that)|don'?t|do not|not (?:now|that|yet|like that)|wrong|"
                        r"i don'?t (?:need|want|think)|that'?s (?:not|wrong)|no thanks|no thank you|hold on|wait|scratch that)\b", re.I)
HINT = "I didn't catch that. You can type help to see what I can do."


_NOT_FILE_WORDS = {"desktop", "downloads", "documents", "pictures", "videos", "music", "folder", "folders", "files", "pdfs", "pdf", "photos", "images", "videos", "docs",
                   "selected", "current", "plan", "chat", "notes", "reminders", "log", "pc", "computer", "tv", "rolling log"}
_ABOUT_V6 = re.compile(r"\b(reminders?|timers?|alerts?|notes?)\b")      # 'cancel reminder 2' / 'stop temp alerts' are commands, not a decline


def _src_hit_list(t, found=None):
    """Typed paths that are not destinations: 'to the desktop' / 'into F:\\x' never become the new selection."""
    found = paths.find_paths(t) if found is None else found
    return [f for f in found if not re.search(r"\b(to|into|onto)\s+(?:the |my )?$", t[:f[2]], re.I)
            and not re.match(r"(?:to|into|onto)\s", t[f[2]:f[3]], re.I)]


def _miss(cfg, text, pending=False, plan_id=0, err=None):
    """Hint when rules and (if tried) the model didn't produce an action. Re-checks Ollama now."""
    if pending:
        return Reply("I didn't catch that, and your plan is still waiting. Say 'yes' to run it or 'cancel' to drop it.",
                     "idle", pending=True, plan_id=plan_id)
    st, detail, _ = llm.resolve_model(cfg, log=True)
    if err:
        userdata.log(f"llm: miss {text[:80]!r} err={err}")
    if st == "ready":
        msg = "I didn't catch that as a command, and the AI helper had no answer either. Type help, or start with chat: to just talk."
    elif st == "disabled":
        msg = HINT
    else:
        msg = f"I didn't catch that as a command, and the AI helper isn't available ({detail}). Type help for the built-in tools."
    return Reply(msg, "error")
IMMEDIATE = (TOOL_OPS | JF_OPS) & READ_ONLY_OPS    # read-only helpers answer right away; nothing to confirm


def _immediate(a):
    return a.op in IMMEDIATE or (a.op, a.params.get("action") or ("set" if any(k in a.params for k in ("cpu_temp", "gpu_temp", "fan_pct", "cooldown_min")) else "status")) in IMMEDIATE_EXTRA
CAT_KEYS = {"video": "Video & Shorts", "shorts": "Video & Shorts", "short": "Video & Shorts", "audio": "Audio", "sound": "Audio",
            "image": "Images", "images": "Images", "photo": "Images", "photos": "Images", "picture": "Images",
            "pdf": "Documents & PDF", "document": "Documents & PDF", "documents": "Documents & PDF", "docs": "Documents & PDF",
            "file": "Files & folders", "files": "Files & folders", "folder": "Files & folders", "folders": "Files & folders", "library": "Files & folders",
            "jellyfin": "Media library (Jellyfin)", "media": "Media library (Jellyfin)", "tv": "Media library (Jellyfin)",
            "organize": "Files & folders", "search": "Files & folders", "read": "Files & folders", "paths": "Files & folders", "care": "PC care",
            "crash": "PC care", "crashes": "PC care", "shutdown": "PC care", "chromecast": "PC care",
            "pc": "My PC (read-only)", "computer": "My PC (read-only)", "system": "My PC (read-only)",
            "drivers": "My PC (read-only)", "driver": "My PC (read-only)", "bios": "My PC (read-only)", "network": "My PC (read-only)", "nas": "My PC (read-only)",
            "router": "My PC (read-only)", "slow": "My PC (read-only)", "alerts": "PC care", "alert": "PC care", "snapshot": "PC care", "report": "PC care",
            "reminders": "Reminders & notes", "reminder": "Reminders & notes", "notes": "Reminders & notes", "note": "Reminders & notes", "timer": "Reminders & notes",
            "timers": "Reminders & notes", "games": "Games", "game": "Games", "emulator": "Games", "launcher": "Games", "captures": "Files & folders",
            "clips": "Files & folders", "obs": "Files & folders",
            "utils": "Quick utils", "util": "Quick utils", "quick": "Quick utils", "tools": None, "chat": None}


def help_text(arg=""):
    arg = arg.strip().lower()
    cat = CAT_KEYS.get(arg.split()[0]) if arg else None
    if cat:
        return cat + ":\n" + "\n".join(f"  {ex}" for _, ex in CATEGORIES[cat]) + "\n(type help for all categories)"
    lines = ["Here's what I can do. Type 'help video', 'help files', 'help pc'... for examples:"]
    for name, items in CATEGORIES.items():
        lines.append(f"  {name}: " + ", ".join(sorted({op.replace('_', ' ') for op, _ in items})))
    lines.append("Drop a file or folder on me, then just say what you want. For questions, start with 'chat:' (needs the local AI helper).")
    return "\n".join(lines)


EXAMPLES = ("Try things like: 'convert to mp4', 'crop to 1:1', 'crop the black bars', 'zoom 2x on center', "
            "'slow to half speed', 'resize to 1080p', 'extract audio as mp3', 'make a gif of 0:10-0:15', "
            "'rotate 90', 'compress under 25MB', 'convert png to jpg'.")
DONE_QUIPS = ["Done.", "All set.", "Finished.", "Done. That was easy."]
FAIL_QUIPS = ["That didn't work.", "Hit a snag.", "Couldn't finish that."]
NEVER = [(r"\b(delete|remove|erase|trash|wipe|shred|get rid of|clean out|empty)\b", "No. I never delete or overwrite anything. I can move, copy, rename and create files, and every change shows a plan first. "
                                                                                   "(To delete, use Explorer or the Recycle Bin.)"),
         (r"\b(browse|google|the web|internet|website|online|download|email|e-mail|send (a )?message|text someone|post)\b", "No. I run fully offline and don't go online, send messages or post anything. I can check whether your internet is up ('am I online')."),
         (r"\b(install|uninstall|registry|windows settings|change settings|format|partition)\b|\b(update|flash|reinstall|roll ?back)\b.*\b(drivers?|bios)\b", "No. I don't install or uninstall software or drivers, edit the registry, change Windows settings or format drives. I only read PC status (including driver and BIOS versions) and manage files you point me at."),
         (r"\b(ocr|scanned|handwrit|read (an )?image|photos? of text)\b", "Not that. I can read text-based PDFs, Word (.docx) and plain text files, but I can't OCR scanned images offline."),
         (r"\b(play|watch|stream)\b.*\b(game|steam)\b|\bplay (a )?game\b", "I don't play games for you, but I can launch the games and emulators you've listed in config.json (say 'launch pcsx2 with <game>'), and warn you if no controller is connected.")]
CAVEATS = {"read_file": "PDF, Word (.docx) and text files; ask a question about one and I'll quote the best parts (no OCR for scanned pages).",
           "smart_organize": "I read each file, sort it into topic folders (type folders when there's no clear topic), show a preview, work in batches and log it so 'undo last organize' works.",
           "search_files": "By name and by what's inside; default places are Desktop, Documents and Downloads, or name a folder or drive.",
           "launch_app": "Windows tools and anything with a Start Menu shortcut.", "open_path": "Files and folders, never programs or scripts.",
           "shutdown_pc": "Always asks first, with a 60 s warning you can abort."}


_CAP_STOP = {"you", "can", "please", "also", "able", "like", "them", "file", "files", "folder", "folders", "with", "this", "that", "your", "from", "have", "make", "does", "thing", "things", "stuff"}
_SYN = {"pdfs": "pdf", "docs": "document", "doc": "document", "pics": "image", "pictures": "image", "photos": "image", "photo": "image", "picture": "image",
        "songs": "audio", "music": "audio", "sound": "audio", "movies": "video", "films": "video", "film": "video", "movie": "video", "clip": "video",
        "categorise": "organize", "categorize": "organize", "sort": "organize", "organise": "organize", "label": "rename", "scan": "search",
        "look": "search", "locate": "search", "find": "search", "summarize": "read", "summarise": "read", "view": "read", "relocate": "move",
        "duplicate": "copy", "backup": "copy", "crashes": "crash", "temperature": "temp", "temps": "temp", "speed": "speed"}


def _stem(w):
    w = _SYN.get(w, w)
    for suf in ("ing", "es", "ed", "s"):
        if len(w) > 4 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    return _SYN.get(w, w)


def capability_answer(q):
    """Registry-based answer to 'can you X?' (what the user asked, matched against the real op names, help and examples)."""
    ql = q.lower()
    for rx, msg in NEVER:
        if re.search(rx, ql):
            return msg
    raw = [w for w in re.findall(r"[a-z]{3,}", ql) if w not in textread._STOP]
    words = [_stem(w) for w in raw if w not in _CAP_STOP] or [_stem(w) for w in raw]
    ex = {}
    for cat, items in CATEGORIES.items():
        for op, e in items:
            ex.setdefault(op, e)
    blobs = {}
    for op, (_, _, help_) in SPEC.items():
        txt = (op.replace("_", " ") + " " + op.replace("_", " ") + " " + help_.replace("read-only", "") + " " + ex.get(op, "")).lower()
        blobs[op] = {_stem(w) for w in re.findall(r"[a-z]{3,}", txt)}
    known = set().union(*blobs.values())
    import difflib
    words = [w if w in known else (difflib.get_close_matches(w, known, 1, 0.8) or [w])[0] for w in words]   # typos: 'catagorise' -> 'categorise'
    scored = sorted(((sum(1 for w in words if w in b), op) for op, b in blobs.items() if any(w in b for w in words)), key=lambda x: (-x[0], x[1]))
    top, left = [], set(words)
    while left and len(top) < 3:                      # greedy cover: one tool per part of the question
        best = max(((len(left & blobs[o]) + (0.5 if any(w in {_stem(x) for x in o.split("_")} for w in left) else 0), -i, o) for i, (_, o) in enumerate(scored) if o not in top), default=None)
        if not best or best[0] == 0:
            break
        top.append(best[2])
        left -= blobs[best[2]]
    if not top:
        return "I don't have a tool for that yet. Here's what I really can do:\n" + help_text()
    lines = ["Yes, with these tools:"]
    for op in top:
        lines.append(f"- {op.replace('_', ' ')}: {SPEC[op][2]}" + (f" (try: '{ex[op]}')" if op in ex else ""))
        if op in CAVEATS:
            lines.append(f"    {CAVEATS[op]}")
    lines.append("I show a plan and wait for your yes before changing anything.")
    return "\n".join(lines)


GREETING = "It looks like you want to do something to a file. Drop it on me and tell me what."


class Reply:
    def __init__(self, text, state="idle", pending=False, outputs=None, plan_id=0, clip=None, ui=None):
        self.text, self.state, self.pending, self.outputs, self.plan_id = text, state, pending, outputs or [], plan_id
        self.clip = clip                   # text the UI should put on the clipboard
        self.ui = ui                       # 'monitor_on' / 'monitor_off': the UI shows or hides the live mini-monitor


class Engine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.path = None
        self.pending = None          # (jobs, notes)
        self.plan_id = 0             # bumps on every new plan; UI buttons are bound to the id they were made for
        self.cancel = threading.Event()
        self.history = []            # last ~6 turns, given to the local model as context
        self.transcript = []         # ("You"/"Sparky", text) for 'save our chat'
        cfg["_transcript"] = self.transcript
        self.shutdown_after = False
        self._skip_record = False
        self.last_text = ""
        self.last_monitor = ""      # latest PC readings, given to the chat model as context
        self.await_net = False      # Sparky asked for a router/NAS path; the next message may be the answer
        extras.register(cfg)

    # ---- file selection ----
    def set_path(self, p):
        p = p.strip().strip('"').strip("'")
        if p and os.path.exists(p):
            self.path = os.path.abspath(p)
            self.pending = None
            k = kind_of(self.path)
            if k == "folder":
                n = len([f for f in os.listdir(self.path) if os.path.isfile(os.path.join(self.path, f))])
                return f"Got the folder '{os.path.basename(self.path)}' ({n} files). What should I do with them?"
            if k == "unknown":
                return f"Got {os.path.basename(self.path)}, but I don't recognise that file type."
            return f"Got {os.path.basename(self.path)} ({fmt_size(os.path.getsize(self.path))}). What should I do with it?"
        return None

    def ai_status(self):
        return llm.status(self.cfg)

    # ---- main entry ----
    def handle(self, text, working=None):
        """Blocking; run in a worker thread. `working()` is called when a slow step starts."""
        t = (text or "").strip()
        self._skip_record = False
        r = self._handle_pending(t, working)
        if t and r is not None and r.text and not self._skip_record:
            self._record(t, r.text)
        return r

    def _record(self, user, reply):
        """Short memory of the last turns (fed to the model as context) + the full transcript (save_transcript)."""
        self.history = (self.history + [("user", user[:300]), ("assistant", reply[:400])])[-12:]
        self.transcript.append(("You", user))
        self.transcript.append(("Sparky", reply))
        del self.transcript[:-400]

    def _handle_pending(self, t, working):
        """Anything that isn't a yes drops a waiting plan (a decline just cancels; anything else is a fresh request)."""
        low = t.lower().strip(" .!")
        if not t:
            return Reply("")
        if YES_RE.match(low) or low in YES:
            return Reply("I don't have anything waiting. Tell me what to do first.") if not self.pending else self.run_pending()
        dropped = False
        if self.pending:
            self.pending, self.shutdown_after, dropped = None, False, True
            if (low in NO or DECLINE_RE.match(low)) and not re.search(r"\bshut ?down\b", low) and not _ABOUT_V6.search(low):
                return Reply("Okay, cancelled. Nothing was changed.")
        elif (low in NO or DECLINE_RE.match(low) and len(low.split()) <= 4) and not re.search(r"\bshut ?down\b", low) and not _ABOUT_V6.search(low):
            return Reply("Okay. Nothing was waiting to run.")
        r = self._handle(t, working)
        if dropped and r is not None:
            r.text = "(Dropped the earlier plan.)\n" + r.text
        return r

    def _can_you(self, t, low):
        """'can you X?' answers come from the real tool registry, never from the model."""
        m = re.match(r"(?:hey |ok |sparky[, ]+)?(?:can|could|would|will|do|are|is)\s+(?:you|sparky|it)\s+(?:also |actually |really |even )?(?:be able to |able to |know how to |support |have a way to |have a tool (?:to|for) )?(.+?)\??$", low)
        if not m and re.match(r"(?:is it possible|is there a way|do you have a tool|are you able)\b", low):
            m = re.match(r"(?:is it possible to|is there a way to|do you have a tool (?:to|for)|are you able to)\s+(.+?)\??$", low)
        if not m:
            return None
        rest = m.group(1)
        if re.search(r"\b(this|that|these|those|it|them|now|here|called|named|there|today|tonight)\b|[a-z]:[\\/]|[\\/]|\d|[\"']", rest):
            return None                       # a concrete request phrased politely: do it (with a plan), don't just describe it
        return Reply(capability_answer(rest), "idle")

    def _shutdown_tail(self, t):
        """'convert this and shut down when done' -> (text without the tail, True)."""
        m = re.search(r"[,;]?\s*(?:and\s+|then\s+)?(?:please\s+)?(?:shut ?down|power off|turn off)(?: the| my)?(?: pc| computer| machine| system)?\s+"
                      r"(?:when|after|once)\s+(?:it'?s |that'?s |this is |that is |it is |you(?:'re| are) )?(?:done|finished|complete[d]?|through|finish(?:es|ed)?|the job|it finishes)\s*$", t, re.I)
        if m and m.start() > 3:
            return t[:m.start()].strip(" ,;"), True
        return t, False

    _bare_text = None
    _bare_ambig = None

    def _bare_file(self, t):
        """'read rent.pdf' / 'copy lease.txt to the desktop' with a folder (or a file in it) selected: the file name alone means the
        file of that name in that folder. -> full path or None."""
        bd = os.path.dirname(self.path) if self.path and not os.path.isdir(self.path) else self.path
        if not bd or not os.path.isdir(bd):
            return None, False
        toks = [m.group(1) or m.group(2) for m in re.finditer(r'"([^"]+)"|\'([^\']+)\'', t)] + re.split(r"\s+", t)
        for tok in toks:
            tok = tok.strip(" ,;:!?\"'()")
            if re.fullmatch(r"[^\\/:*?\"<>|]+\.[A-Za-z0-9]{2,5}", tok):
                p = os.path.join(bd, tok)
                if os.path.isfile(p):
                    return p, False
        m = re.match(r"(?:please |can you |could you )?(?:read|summari[sz]e|open|hash|check|copy|move|duplicate|rename|show me|file hash of|checksum of)\s+(?:me )?"
                     r"(?P<ref>(?:the|my)\s+(?P<w>[a-z0-9][a-z0-9 _\-]{2,38}?))(?:\s+(?:file|doc|document|pdf))?(?=\s+(?:to|into|onto|in|as)\b|\s*$)", t.strip(" .?!"), re.I)
        if m and m.group("w").lower().strip() not in _NOT_FILE_WORDS:        # 'read the lease': the one file whose name has that word in it
            w = m.group("w").lower().strip()
            hits = [e.path for e in os.scandir(bd) if e.is_file() and w in os.path.splitext(e.name)[0].lower().replace("_", " ").replace("-", " ")]
            if len(hits) == 1:
                name = os.path.basename(hits[0])
                s0 = t.lower().find(m.group("ref").lower())
                self._bare_text = (t[:s0] + (f'"{name}"' if " " in name else name) + t[s0 + len(m.group("ref")):]) if s0 >= 0 else None
                return hits[0], True
            if len(hits) > 1:
                self._bare_ambig = sorted(os.path.basename(h) for h in hits)[:6]
        return None, False

    def _handle(self, t, working=None):
        t = strip_fillers(t)
        self._bare_text = self._bare_ambig = None
        bare, stem = (None, False) if _src_hit_list(t) else self._bare_file(t)
        if self._bare_ambig and not bare:
            return Reply("Which one? " + "; ".join(self._bare_ambig) + ". Say the full file name.", "error")
        if bare and not re.match(r"\s*(?:help|chat\b|ask\b)", t, re.I):
            saved = self.path
            self.path = bare               # for this one request only; the selection afterwards is whatever it was
            try:
                return self._handle_core(self._bare_text or t, working)
            finally:
                self.path = saved
        return self._handle_core(t, working)

    def _handle_core(self, t, working=None):
        low = t.lower().strip(" .!")
        mh = re.fullmatch(r"(?:help|tools|what can you do|what do you do|list tools|commands|\?)(?: (?:with|for|on|about))?\s*(.*)", low)
        if mh:
            return Reply(help_text(mh.group(1)))
        if re.fullmatch(r"copy( that| it| this| the (answer|result|reply))?( to (the )?clipboard)?", low):
            return Reply("Copied." if self.last_text else "I haven't said anything to copy yet.", clip=self.last_text or None)
        if re.search(r"\b(hide|close|stop|turn off|remove|dismiss)\b.*\b(monitor|vitals|meters?|gauges?)\b", low) and not re.search(r"\b(pc|computer)\b", low):
            return Reply("Live monitor off.", ui="monitor_off")
        if re.fullmatch(r"(?:please )?(?:(?:show|open|start|turn on|pop up|bring up|toggle|give me)(?: me)?(?: the| a| my)? )?(?:live |mini |pc |system )*(?:monitor|vitals|meters?|gauges?|dashboard)(?: panel| window)?", low):
            return Reply("Live monitor on. It refreshes every 2 seconds while the bubble is open; say 'hide monitor' to close it.", ui="monitor_on")
        mc = re.match(r"(?:chat|ask|hey sparky|sparky)\s*[:,]\s*(.+)", t, re.I | re.S)
        if mc:
            return self._chat(mc.group(1), working)
        if self.await_net:
            self.await_net = False
            try:
                tg = extras.parse_target(t.strip(" .")) if len(t) < 80 and not re.search(r"\s", t.strip()) else None
                if tg and tg["kind"] == "host" and not re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}|[\w\-]+\.[\w.\-]+", tg["host"]):
                    tg = None            # a bare word like 'thanks' is not an address
            except OpError:
                tg = None
            if tg:
                return self._run_now([validate({"op": "net_drive_check", "params": {"path": t.strip(" ."), "remember": True}})])
        t, want_shutdown = self._shutdown_tail(t)
        # typed paths: quoted, C:\x, "F: drive", Desktop/Downloads... The first mention that isn't a destination becomes the current file/folder.
        stripped = t
        found = paths.find_paths(t)
        src_hits = _src_hit_list(t, found)
        qm = re.search(r'"([^"]+)"|\'([^\']+)\'', t)
        if not src_hits and qm:
            cand = next(g for g in qm.groups() if g)
            if os.path.exists(cand):
                src_hits = [("path", cand, qm.start(), qm.end())]
        if src_hits:
            kind0, cand, s0, e0 = src_hits[0]            # find_paths ranks explicit paths first
            msg = self.set_path(cand)
            if msg:
                stripped = (t[:s0] + " " + t[e0:]).strip() or t
                if not re.search(r"[a-z]{3}", re.sub(r"\b(the|my|in|on|from|folder|drive|to|of)\b", "", stripped.lower())):
                    return Reply(msg)
        kind = kind_of(self.path) if self.path else None
        cy = self._can_you(t, low)
        if cy:
            return cy
        if re.fullmatch(r"(?:hi|hello|hey|yo|hiya|howdy|sup|good (?:morning|afternoon|evening))(?:,? (?:sparky|there))?", low):
            return Reply("Hi! Drop a file or folder on me, or type help to see what I can do.", "idle")
        if re.fullmatch(r"(?:thanks|thank you|thx|ty|thanks sparky|thank you sparky|cheers)(?: a lot| so much)?", low):
            return Reply("You're welcome.", "happy")
        if re.fullmatch(r"(?:please |pls )?(?:(?:make|take|add|write|save|jot|create) (?:me )?(?:a |an )?(?:quick |new )?note|quick note|note|note to self|write (?:this|that|it) down|jot (?:this |that |it )?down|note down)\s*[:\-,]?", low):
            return Reply("What should the note say? Try 'note: call the bank'.", "error")
        actions = parse_chain(t, kind)
        action = actions[0] if actions else parse(t, kind)
        if action is None and stripped != t:
            actions = parse_chain(stripped, kind)
            action = actions[0] if actions else parse(stripped, kind)
        used_ai = False
        err = None
        if action is None and self.cfg.get("use_llm", True):
            if working:
                working()
            info = None
            if self.path and kind in ("video", "audio"):
                try:
                    info = probe(self.path, self.cfg)
                except OpError:
                    info = None
            try:
                sel = (f"{kind} {self.path}" if self.path else None)
                result = llm.translate(t, kind, self.cfg, info, self.history, sel)
                if not isinstance(result, llm.ChatReply) and result is not None and not self._jf_ok(result, t):
                    userdata.log(f"llm: dropped Jellyfin mapping for {t[:80]!r} (no Jellyfin/TV/movie words)")
                    return self._remember(t, llm.chat(t, self.cfg, self.history, self.last_monitor or None))
                if isinstance(result, llm.ChatReply):
                    return self._remember(t, str(result))
                if isinstance(result, list):
                    actions, action, used_ai = result, result[0], True
                elif result is not None:
                    action, used_ai = result, True
                else:
                    userdata.log(f"llm: fallback chat for {t[:80]!r}")
                    return self._remember(t, llm.chat(t, self.cfg, self.history, self.last_monitor or None))
            except OpError as e:
                err = str(e)
                userdata.log(f"llm: {t[:80]!r} -> {e}")
                action = None
        if action is None and (re.match(r"(?:please |pls |can you |could you )?(?:delete|erase|trash|wipe|shred|get rid of|remove)\b", low) or
                               re.search(r"\b(?:update|upgrade|install|reinstall|flash|roll ?back)\b.*\b(?:drivers?|bios|firmware)\b|\b(?:drivers?|bios|firmware)\b.*\b(?:update|upgrade|install|reinstall|flash)\b", low)):
            return Reply(next(m for rx, m in NEVER if re.search(rx, low)), "idle")
        if action is None:
            return _miss(self.cfg, t, pending=bool(self.pending), plan_id=self.plan_id, err=err)
        if action.op not in NO_FILE_OPS and not self.path:
            return Reply("Drop a file or folder on me first (or use the File... button, or type a path like F:\\Documents).", "error")
        acts = actions if actions else [action]
        if all(_immediate(a) for a in acts):
            r = self._run_now(acts)
            if want_shutdown:
                r.text += "\n(I didn't shut down: that was a quick read-only answer, not a job. Say 'shut down the pc' if you want that.)"
            return r
        replaced = bool(self.pending)
        try:
            jobs, notes = build_jobs(self.path, actions if actions else action, self.cfg)
        except OpError as e:
            return Reply(str(e) + (" (Your earlier plan is still waiting.)" if replaced else ""), "error",
                         pending=replaced, plan_id=self.plan_id)
        if want_shutdown and any(j.action.op == "game_launch" for j in jobs):
            want_shutdown = False
            notes = ["I left out the shutdown: I can't tell when a game or emulator closes. Launch it now, and later say 'shut down in 2 hours' (or 30 minutes) to set a delay yourself."] + list(notes)
        if re.search(r"\b(delete|remove|erase|trash|get rid of)\b", low) and any(j.action.op == "move_duplicates" for j in jobs):
            notes = ["I never delete anything. This moves the extra copies into a _duplicates folder instead, and you can delete that folder yourself."] + list(notes)
        self.pending = (jobs, notes)
        self.shutdown_after = want_shutdown
        self.plan_id += 1
        lines = ["Here's what I'll do" + (" (the AI helper read your request):" if used_ai else ":")]
        if replaced:
            lines.insert(0, "(This replaces the earlier plan.)")
        for j in jobs[:6]:
            lines.append(j.preview())
        if len(jobs) > 6:
            lines.append(f"...and {len(jobs) - 6} more step(s).")
        lines += notes
        movers = any(j.moves for j in jobs)
        from .ops import LIBRARY_OPS
        if any(j.action.op == "shutdown_pc" for j in jobs):
            lines.append("Save your work first. Nothing is deleted.")
        else:
            lines.append("Nothing is deleted or overwritten." if not movers else
                         "Nothing is deleted; replaced originals go to the replaced-originals folder." if any(j.action.op in LIBRARY_OPS for j in jobs) else
                         "Nothing is deleted or overwritten; files are only moved, copied or renamed.")
        if want_shutdown:
            lines.append("When every step finishes OK, I'll shut the PC down (60 s warning; 'abort shutdown' stops it). If anything fails or you cancel, it stays on.")
        lines.append("Press Run, Enter, or say 'yes' to go. Anything else cancels it.")
        return Reply("\n".join(lines), "idle", pending=True, plan_id=self.plan_id)

    @staticmethod
    def _jf_ok(result, text):
        """A model-mapped Jellyfin step is only allowed when the request is about Jellyfin / the TV / movies."""
        ops = result if isinstance(result, list) else [result]
        if not any(a.op in JF_OPS for a in ops):
            return True
        return bool(re.search(r"\b(jellyfin|tv|television|chromecast|movies?|films?|shows?|episodes?|series|season|watch|stream|cast|living room|playing|playback|pause|resume)\b", text.lower()))

    def _remember(self, user, reply, state="idle"):
        self.last_text = reply
        return Reply(reply, state, pending=bool(self.pending), plan_id=self.plan_id)

    def _chat(self, text, working=None):
        if not self.cfg.get("use_llm", True):
            return Reply("Chat needs the local AI helper, and it's turned off in config.json.", "error")
        if working:
            working()
        try:
            return self._remember(text, llm.chat(text, self.cfg, self.history, self.last_monitor or None))
        except OpError as e:
            return Reply(str(e), "error", pending=bool(self.pending), plan_id=self.plan_id)

    def _run_now(self, acts):
        """Read-only helpers (PC status, calculator, scans...) run immediately: they change nothing."""
        outs, docs = [], []
        for a in acts:
            try:
                jobs, _ = build_jobs(self.path, a, self.cfg)
                for j in jobs[:20]:
                    outs.append(run_job(j, self.cfg, None, self.cancel))
                    if a.op == "read_file" and getattr(j, "data", {}).get("_ctx") and a.params.get("question"):
                        docs.append((a.params["question"], j.data["_ctx"], os.path.basename(j.data["path"])))
            except Cancelled:
                return Reply("Cancelled.")
            except OpError as e:
                self.await_net = str(e).startswith(extras.NET_ASK)
                return Reply(str(e), "error", pending=bool(self.pending), plan_id=self.plan_id)
            except Exception as ex:
                return Reply(f"Hit a snag ({type(ex).__name__}: {ex}).", "error", pending=bool(self.pending), plan_id=self.plan_id)
        text = "\n\n".join(outs)
        if docs and self.cfg.get("use_llm", True):          # answer from the document's best passages (model is only the reader)
            q, ctx, name = docs[0]
            ps = textread.passages(ctx, q, n=4, size=600)
            if ps:
                try:
                    text = llm.ask_doc(q, ps, self.cfg, name) + f"\n\n(From {name}; the best-matching passages are above the answer if you want to check.)"
                except OpError:
                    pass
        if any(a.op in ("pc_health", "pc_status", "pc_temps", "top_processes", "net_check", "why_slow", "net_drive_check") for a in acts):
            self.last_monitor = text
        r = self._remember("", text, "happy")
        return r

    def run_pending(self, progress=None):
        want = self.shutdown_after
        jobs = list(self.pending[0]) if self.pending else []
        r = self._run_pending(progress)
        for j in jobs:                                   # keep following the selected file/folder if the plan renamed or moved it
            for s, d in getattr(j, "moves", []) or []:
                if getattr(getattr(j, "action", None), "op", "") != "copy" and self.path and os.path.normcase(s) == os.path.normcase(self.path) and os.path.exists(d):
                    self.path = d
        self.last_text = r.text.split("\n", 1)[-1] if "\n" in r.text else r.text
        if want and r.state in ("happy",) and "Cancelled" not in r.text and "failed" not in r.text.split("\n")[0]:
            try:
                from . import sysops
                sysops.shutdown_now(60)
                r.text += "\nAll done, so I'm shutting the PC down in 60 seconds. Say 'abort shutdown' to stop it."
            except OpError as e:
                r.text += f"\n(I couldn't start the shutdown: {e})"
        self.shutdown_after = False
        self._skip_record = True
        self._record("(ran the plan)", r.text)
        return r

    def _run_pending(self, progress=None):
        if not self.pending:
            return Reply("Nothing waiting to run.")
        jobs, _ = self.pending
        self.pending = None
        self.cancel.clear()
        results, errors, outs = [], [], []
        n = len(jobs)
        cancelled = False
        for i, job in enumerate(jobs):
            if self.cancel.is_set():
                cancelled = True
                break
            cb = (lambda f, i=i: progress((i + f) / n)) if progress else None
            try:
                msg = run_job(job, self.cfg, cb, self.cancel)
                results.append(msg)
                if job.output and os.path.exists(job.output):
                    outs.append(job.output)
            except Cancelled:
                cancelled = True
                break
            except OpError as e:
                errors.append(f"{os.path.basename(job.input or 'task')}: {e}")
            except Exception as e:   # never crash the app on a bad file
                errors.append(f"{os.path.basename(job.input or 'task')}: unexpected problem ({type(e).__name__}: {e})")
        if progress:
            progress(1.0)
        if cancelled:
            msg = "Cancelled." + (f" {len(results)} of {n} file(s) were already done:\n" + "\n".join(results[:6]) if results else " Nothing was changed.")
            return Reply(msg, "idle", outputs=outs)
        if errors and not results:
            return Reply(random.choice(FAIL_QUIPS) + "\n" + "\n".join(errors), "error")
        head = random.choice(DONE_QUIPS) if not errors else f"Finished {len(results)} of {n}; {len(errors)} failed."
        body = "\n".join(results[:8])
        if len(results) > 8:
            body += f"\n...and {len(results) - 8} more."
        return Reply(head + "\n" + body + (("\n" + "\n".join(errors)) if errors else ""), "happy" if not errors else "error", outputs=outs)
