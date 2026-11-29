"""File and folder primitives the user (or the model) can combine: list, make folder, copy, move, rename,
write a text file, append a note, read a file, search, organize by content (with undo), save the chat.
Rules: never delete, never overwrite (names get _2, _3...), skip system folders, preview before anything changes."""
import datetime
import json
import os
import re
import shutil
import time

from . import paths, textread, userdata
from .media import Cancelled, OpError, fmt_size, unique_path
from .runner import Job

MAX_BATCH = 120
SKIP_FILES = {"desktop.ini", "thumbs.db", ".ds_store"}
TYPE_DIRS = {"Images": {"png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "heic", "svg"},
             "Videos": {"mp4", "mkv", "mov", "avi", "webm", "wmv", "flv", "m4v", "mpg", "mpeg"},
             "Audio": {"mp3", "wav", "flac", "ogg", "m4a", "aac", "opus", "wma"},
             "Documents": {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "csv", "rtf", "odt"},
             "Archives": {"zip", "rar", "7z", "tar", "gz"},
             "Installers": {"exe", "msi", "iso", "apk", "dmg"}}
WRITE_EXT = {"txt", "md", "csv", "log", "json"}


def _job(action, summary, runner, details=None, moves=None, input=None, output=None, data=None):
    j = Job(input, action, output, summary, details=details, runner=runner, moves=moves)
    j.data = data or {}
    return j


class Ctx:
    """Planning context for multi-step plans: paths earlier steps will create."""
    def __init__(self, base, cfg):
        self.base, self.cfg, self.virt = base, cfg, set()
        self.last = None      # the item an earlier step of this plan made or copied: what 'it' means

    def exists(self, p):
        return os.path.exists(p) or os.path.normcase(p) in self.virt

    def add(self, p):
        self.virt.add(os.path.normcase(p))

    def unique(self, p):
        if not self.exists(p):
            return p
        stem, e = os.path.splitext(p)
        i = 2
        while self.exists(f"{stem}_{i}{e}"):
            i += 1
        return f"{stem}_{i}{e}"


def _base_dir(base):
    if not base:
        return None
    return base if os.path.isdir(base) else os.path.dirname(base)


def _src(a, ctx, key="src", what="that"):
    v = a.params.get(key) or a.params.get("path")
    r = paths.resolve(v, ctx.base) if v else ctx.base
    if not r:
        raise OpError("Which file or folder? Drop it on me, or type its path (like F:\\Documents).")
    if not ctx.exists(r):
        raise OpError(f"I can't find {r}.")
    return r


def _newname_ok(n):
    return bool(n) and not re.search(r'[\\/:*?"<>|\x00-\x1f]', n) and n not in (".", "..") and len(n) <= 150


def _dest_for(dest, src, ctx):
    """-> (where it lands, folder this step has to create or None). Never an existing path."""
    d = paths.resolve(dest, ctx.base)
    name = os.path.basename(src.rstrip("\\/"))
    if os.path.isdir(d) or (os.path.normcase(d) in ctx.virt and not os.path.splitext(d)[1]):
        return ctx.unique(os.path.join(d, name)), None
    if re.search(r"[\\/]$", str(dest)) or not os.path.splitext(d)[1]:
        return ctx.unique(os.path.join(d, name)), d
    return ctx.unique(d), os.path.dirname(d)


# ======================= make_folder =======================
def mk_make_folder(base, a, cfg, ctx):
    raw = a.params["path"].strip()
    if re.match(r"[A-Za-z]:|[\\/]|~", raw) or paths.known_folder(re.split(r"[\\/]", raw)[0]):
        d = paths.resolve(raw, None)
    else:
        d = os.path.normpath(os.path.join(_base_dir(ctx.base) or paths.known_folder("desktop") or paths.home(), raw))
    paths.check_safe(d, cfg, "create a folder in")
    if ctx.exists(d):
        ctx.last = d
        return _job(a, f"Folder already exists: {d} (nothing to do)", _run_noop)
    ctx.add(d)
    ctx.last = d
    return _job(a, f"Make a new folder: {d}", _run_mkdir, data={"dir": d})


def _run_noop(job, cfg, progress, cancel):
    return "Nothing to do."


def _run_mkdir(job, cfg, progress, cancel):
    d = job.data["dir"]
    os.makedirs(d, exist_ok=True)
    return f"Made folder {d}"


# ======================= copy / move / rename =======================
def _tree_size(p, cap=20000):
    if os.path.isfile(p):
        return os.path.getsize(p), 1
    tot = n = 0
    for root, _, fs in os.walk(p):
        for f in fs:
            try:
                tot += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
            n += 1
        if n > cap:
            break
    return tot, n


TYPE_WORDS = {"pdf": {"pdf"}, "pdfs": {"pdf"}, "image": TYPE_DIRS["Images"], "images": TYPE_DIRS["Images"], "picture": TYPE_DIRS["Images"],
              "pictures": TYPE_DIRS["Images"], "photo": TYPE_DIRS["Images"], "photos": TYPE_DIRS["Images"], "video": TYPE_DIRS["Videos"],
              "videos": TYPE_DIRS["Videos"], "movies": TYPE_DIRS["Videos"], "music": TYPE_DIRS["Audio"], "audio": TYPE_DIRS["Audio"],
              "songs": TYPE_DIRS["Audio"], "document": TYPE_DIRS["Documents"], "documents": TYPE_DIRS["Documents"], "docs": TYPE_DIRS["Documents"],
              "archives": TYPE_DIRS["Archives"], "zips": {"zip"}, "text": {"txt", "md"}, "installers": TYPE_DIRS["Installers"]}


def _src_list(a, ctx):
    """One path, or every loose file of a type ('the pdfs', 'all photos') in the current folder."""
    v = (a.params.get("src") or "").strip()
    parts = [x for x in re.split(r"\s*(?:,|&|\band\b)\s*", v) if x]
    if len(parts) > 1 and not os.path.exists(paths.resolve(v, ctx.base) or "\0"):      # 'the pdfs and docx' -> both kinds
        import copy as _cp
        got, err = [], None
        for x in parts:
            b = _cp.copy(a)
            b.params = dict(a.params, src=x)
            try:
                got += [g for g in _src_list(b, ctx) if g not in got]
            except OpError as e:
                err = e
        if not got:
            raise err
        return got
    m = re.fullmatch(r"(?:all (?:of )?(?:the )?|the |every )?(?:\.)?([a-z0-9]{2,10}?)s?(?: files?)?", v, re.I) if v else None
    if m:
        w = m.group(1).lower()
        exts = TYPE_WORDS.get(w) or TYPE_WORDS.get(w + "s") or ({w} if w in {e for ex in TYPE_DIRS.values() for e in ex} | textread.TEXT_EXT else None)
        if exts and not os.path.exists(paths.resolve(v, ctx.base) or "\0"):
            bd = _base_dir(ctx.base)
            if not bd or not os.path.isdir(bd):
                raise OpError("Which folder are those in? Drop it on me or type its path.")
            fs = [e.path for e in sorted(os.scandir(bd), key=lambda e: e.name.lower()) if e.is_file() and not e.name.startswith(".") and textread.ext(e.name) in exts]
            if not fs:
                raise OpError(f"I don't see any {w} files directly in {bd}.")
            return fs
    return [_src(a, ctx)]


def mk_copy(base, a, cfg, ctx):
    srcs = _src_list(a, ctx)
    pairs, mk0, size, n = [], None, 0, 0
    for src in srcs:
        dst, mk = _dest_for(a.params["dest"], src, ctx)
        paths.check_safe(dst, cfg, "copy into")
        if os.path.isdir(src) and os.path.normcase(dst).startswith(os.path.normcase(src.rstrip("\\/")) + os.sep):
            raise OpError("I can't copy a folder into itself.")
        sz, nn = _tree_size(src) if os.path.exists(src) else (0, 1)
        size, n = size + sz, n + nn
        ctx.add(dst)
        ctx.last = dst
        pairs.append((src, dst))
        mk0 = mk0 or mk
    det = ["nothing is overwritten; the originals stay where they are"]
    if size > 2 * 1024 ** 3:
        det.append(f"heads-up: {fmt_size(size)} is a lot to copy; it'll take a while (you can cancel)")
    if mk0 and not ctx.exists(mk0):
        det.append(f"creates folder {mk0}")
        ctx.add(mk0)
    return _job(a, f"Copy {len(pairs)} item(s) ({n} file(s), {fmt_size(size)})", _run_copy, details=det, moves=pairs, data={"pairs": pairs})


def _copy_file(s, d, cancel):
    os.makedirs(os.path.dirname(d), exist_ok=True)
    if os.path.exists(d):
        raise OpError(f"{os.path.basename(d)} already exists; I won't overwrite it.")
    with open(s, "rb") as fi, open(d, "xb") as fo:
        while True:
            if cancel.is_set():
                fo.close()
                os.remove(d)    # only the half-written copy we just made
                raise Cancelled()
            b = fi.read(1 << 20)
            if not b:
                break
            fo.write(b)
    shutil.copystat(s, d, follow_symlinks=False)
    if os.path.getsize(s) != os.path.getsize(d):
        raise OpError(f"The copy of {os.path.basename(s)} didn't check out.")


def _copy_one(s, d, progress, cancel):
    if not os.path.exists(s):
        raise OpError(f"{s} is gone; nothing to copy.")
    d = unique_path(d)
    if os.path.isfile(s):
        _copy_file(s, d, cancel)
        return 1, d
    files = [os.path.join(r, f) for r, _, fs in os.walk(s) for f in fs]
    os.makedirs(d, exist_ok=True)
    for r, _, _ in os.walk(s):
        os.makedirs(os.path.join(d, os.path.relpath(r, s)), exist_ok=True)   # keeps empty folders too
    for i, f in enumerate(files):
        _copy_file(f, os.path.join(d, os.path.relpath(f, s)), cancel)
        progress(i / max(1, len(files)))
    return len(files), d


def _run_copy(job, cfg, progress, cancel, note=""):
    pairs, n, last, errs = job.data["pairs"], 0, None, []
    for i, (s, d) in enumerate(pairs):
        try:
            k, last = _copy_one(s, d, lambda f: progress((i + f) / len(pairs)), cancel)
            n += k
        except OpError as e:
            errs.append(str(e))
        progress((i + 1) / len(pairs))
    if not n and errs:
        raise OpError(errs[0])
    return f"Copied {n} file(s)" + (f" to {last}" if len(pairs) == 1 else f" ({len(pairs)} items)") + note + (("\n" + "\n".join(errs[:3])) if errs else "")


def mk_move(base, a, cfg, ctx):
    srcs = _src_list(a, ctx)
    pairs, mk0, cross = [], None, False
    for src in srcs:
        paths.check_safe(src, cfg, "move")
        paths.check_not_protected(src, "move")
        dst, mk = _dest_for(a.params["dest"], src, ctx)
        paths.check_safe(dst, cfg, "move into")
        if os.path.isdir(src) and os.path.normcase(dst).startswith(os.path.normcase(src.rstrip("\\/")) + os.sep):
            raise OpError("I can't move a folder into itself.")
        cross = cross or (os.path.isdir(src) and os.path.splitdrive(src)[0].lower() != os.path.splitdrive(dst)[0].lower())
        ctx.add(dst)
        ctx.last = dst
        pairs.append((src, dst))
        mk0 = mk0 or mk
    det = ["nothing is deleted or overwritten"]
    if cross:
        det.append("different drive: folders are copied and the original is left in place (I never delete)")
    if mk0 and not ctx.exists(mk0):
        det.append(f"creates folder {mk0}")
        ctx.add(mk0)
    return _job(a, f"Move {len(pairs)} item(s)", _run_move, details=det, moves=pairs, data={"pairs": pairs})


def _run_move(job, cfg, progress, cancel):
    from . import tools, library
    done, errs, last = 0, [], None
    for i, (s, d) in enumerate(job.data["pairs"]):
        try:
            if not os.path.exists(s):
                raise OpError(f"{s} is gone; nothing to move.")
            d = unique_path(d)
            if library.in_library(s, cfg) and os.path.isfile(s):
                library.check_not_playing(s)
            if os.path.isdir(s) and os.path.splitdrive(s)[0].lower() != os.path.splitdrive(d)[0].lower():
                _copy_one(s, d, lambda f: None, cancel)         # cross-drive folder: copy, keep the original
                errs.append(f"{os.path.basename(s)} copied to {d}; the original is still in place.")
            else:
                os.makedirs(os.path.dirname(d), exist_ok=True)
                if os.path.isdir(s):
                    os.rename(s, d)
                else:
                    tools._safe_move(s, d)
            done += 1
            last = d
        except OpError as e:
            errs.append(str(e))
        progress((i + 1) / len(job.data["pairs"]))
    if not done:
        raise OpError(errs[0] if errs else "Nothing was moved.")
    return f"Moved {done} item(s)" + (f" to {last}" if done == 1 else "") + (("\n" + "\n".join(errs[:3])) if errs else "")


def mk_rename(base, a, cfg, ctx):
    if (a.params.get("src") or a.params.get("path")):
        src = _src(a, ctx)
    elif ctx.last:
        src = ctx.last           # 'rename it' inside a chain: the thing the chain just made or copied, never the folder around it
    else:
        src = _src(a, ctx)
    paths.check_safe(src, cfg, "rename")
    paths.check_not_protected(src, "rename")
    nn = a.params["new_name"].strip()
    if not _newname_ok(nn):
        raise OpError("A new name can't contain \\ / : * ? \" < > |.")
    if not os.path.splitext(nn)[1] and not os.path.isdir(src):
        nn += os.path.splitext(src)[1]
    dst = ctx.unique(os.path.join(os.path.dirname(src.rstrip("\\/")), nn))
    ctx.add(dst)
    ctx.last = dst
    return _job(a, "Rename", _run_move, details=["nothing is overwritten"], moves=[(src, dst)], data={"pairs": [(src, dst)]})


# ======================= write_text_file / append_note =======================
def mk_write(base, a, cfg, ctx):
    p = a.params
    folder = paths.resolve(p["folder"], ctx.base) if p.get("folder") else (_base_dir(ctx.base) if ctx.base and os.path.isdir(ctx.base) else paths.known_folder("desktop") or paths.home())
    name = (p.get("name") or "Sparky note " + datetime.datetime.now().strftime("%Y-%m-%d %H-%M")).strip()
    if not _newname_ok(name):
        raise OpError("That file name has characters Windows won't allow.")
    e = textread.ext(name)
    if not e:
        name += ".txt"
    elif e not in WRITE_EXT:
        raise OpError("I only write plain text files (.txt, .md, .csv, .log, .json).")
    paths.check_safe(folder, cfg, "write a file in")
    dst = ctx.unique(os.path.join(folder, name))
    ctx.add(dst)
    return _job(a, f"Create a new text file ({len(p['text'])} characters)", _run_write,
                details=["never overwrites; it gets _2 if the name is taken"], output=dst, data={"dst": dst, "text": p["text"]})


def _run_write(job, cfg, progress, cancel):
    d = unique_path(job.data["dst"])
    os.makedirs(os.path.dirname(d), exist_ok=True)
    with open(d, "x", encoding="utf-8") as f:
        f.write(job.data["text"].rstrip("\n") + "\n")
    return f"Wrote {d}"


def mk_append(base, a, cfg, ctx):
    p = a.params
    f = paths.resolve(p["file"], ctx.base) if p.get("file") else os.path.join(paths.known_folder("documents") or paths.home(), "Sparky Notes.txt")
    if textread.ext(f) not in ("txt", "md"):
        raise OpError("I only add notes to .txt or .md files.")
    paths.check_safe(f, cfg, "write in")
    return _job(a, "Add a note (appends; existing text is kept)", _run_append, details=["" if os.path.exists(f) else "(the file will be created)"],
                output=f, data={"file": f, "text": p["text"]})


def _run_append(job, cfg, progress, cancel):
    f = job.data["file"]
    os.makedirs(os.path.dirname(f), exist_ok=True)
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(f"[{datetime.datetime.now():%Y-%m-%d %H:%M}] {job.data['text'].strip()}\n")
    return f"Added the note to {f}"


# ======================= save_transcript =======================
def mk_transcript(base, a, cfg, ctx):
    lines = cfg.get("_transcript")
    if not lines:
        raise OpError("We haven't talked yet, so there's nothing to save.")
    folder = paths.resolve(a.params["folder"], ctx.base) if a.params.get("folder") else (paths.known_folder("desktop") or paths.home())
    paths.check_safe(folder, cfg, "write a file in")
    dst = ctx.unique(os.path.join(folder, f"Sparky chat {datetime.datetime.now():%Y-%m-%d %H-%M}.txt"))
    ctx.add(dst)
    return _job(a, f"Save this conversation ({len(lines)} messages) as a text file", _run_transcript,
                output=dst, data={"dst": dst, "lines": lines})


def _run_transcript(job, cfg, progress, cancel):
    d = unique_path(job.data["dst"])
    lines = list(cfg.get("_transcript") or job.data["lines"])
    os.makedirs(os.path.dirname(d), exist_ok=True)
    with open(d, "x", encoding="utf-8") as f:
        f.write(f"Sparky conversation, saved {datetime.datetime.now():%Y-%m-%d %H:%M}\n\n")
        for who, t in lines:
            f.write(f"{who}: {t}\n\n")
    return f"Saved the conversation to {d}"


# ======================= list_dir =======================
def mk_list_dir(base, a, cfg, ctx):
    p = paths.resolve(a.params["path"], ctx.base) if a.params.get("path") else (_base_dir(ctx.base) if ctx.base else None)
    if not p:
        raise OpError("Which folder? Type a path like F:\\Documents, or say 'my desktop'.")
    return _job(a, f"List {p} (read-only)", _run_list, data={"dir": p})


def _run_list(job, cfg, progress, cancel):
    d = job.data["dir"]
    if not os.path.isdir(d):
        raise OpError(f"{d} isn't a folder I can open.")
    try:
        ents = sorted(os.scandir(d), key=lambda e: (not e.is_dir(), e.name.lower()))
    except OSError as e:
        raise OpError(f"Couldn't open {d} ({type(e).__name__}).")
    dirs = [e for e in ents if e.is_dir()]
    fs = [e for e in ents if not e.is_dir()]
    out = [f"{d}: {len(dirs)} folder(s), {len(fs)} file(s)"]
    for e in dirs[:25]:
        out.append(f"  [folder] {e.name}")
    for e in fs[:35]:
        try:
            out.append(f"  {e.name}  ({fmt_size(e.stat().st_size)})")
        except OSError:
            out.append(f"  {e.name}")
    more = len(dirs) + len(fs) - min(25, len(dirs)) - min(35, len(fs))
    if more > 0:
        out.append(f"  ...and {more} more")
    return "\n".join(out)


# ======================= read_file =======================
def mk_read(base, a, cfg, ctx):
    v = a.params.get("path")
    p = paths.resolve(v, ctx.base) if v else ctx.base
    if not p:
        raise OpError("Which file? Drop it on me or type its path.")
    return _job(a, f"Read {os.path.basename(p)} (read-only)", _run_read, data={"path": p, "question": a.params.get("question")})


def read_doc(p, question=None):
    """-> (header, text, meta). Raises OpError."""
    if os.path.isdir(p):
        names = [n for n in sorted(os.listdir(p)) if textread.readable(os.path.join(p, n))][:25]
        raise OpError(f"That's a folder. Which file in it?" + (("\n" + "\n".join("  " + n for n in names)) if names else " (I don't see any PDF, Word or text files in it.)"))
    if not os.path.isfile(p):
        raise OpError(f"I can't find {p}.")
    text, meta = textread.extract(p, max_pages=40 if question else 6)
    if not text:
        raise OpError(f"I opened {os.path.basename(p)} but found no readable text (scanned image PDF?). I can't OCR offline.")
    head = f"{os.path.basename(p)}"
    if "pages" in meta:
        head += f" ({meta['pages']} pages)"
    head += f", about {len(text.split())} words"
    return head, text, meta


def _run_read(job, cfg, progress, cancel):
    p, q = job.data["path"], job.data["question"]
    head, text, meta = read_doc(p, q)
    topic, _ = textread.classify(text, os.path.basename(p))
    job.data["_doc"] = (head, text)
    if q:
        ps = textread.passages(text, q)
        job.data["_ctx"] = text
        if ps:
            return head + f"\nMost relevant parts for \"{q}\":\n" + "\n---\n".join(x[:600] for x in ps)
        return head + f"\nI didn't find anything about \"{q}\" in the text I could read."
    title = textread.guess_title(text, p, meta)
    return head + (f"\nTitle: {title}" if title else "") + (f"\nLooks like: {topic}" if topic else "") + "\n\n" + text[:900] + ("..." if len(text) > 900 else "")


# ======================= search_files =======================
SKIP_DIRS = {"node_modules", ".git", "appdata", "$recycle.bin", "system volume information", "windows", "program files",
             "program files (x86)", "programdata", "__pycache__", ".venv", "site-packages"}


def default_roots(base=None):
    roots = [paths.known_folder(k) for k in ("desktop", "documents", "downloads")]
    if base:
        roots.append(_base_dir(base))
    out = []
    for r in roots:
        if r and os.path.isdir(r) and r not in out:
            out.append(r)
    return out


def mk_search(base, a, cfg, ctx):
    p = a.params
    where = paths.resolve(p["where"], ctx.base) if p.get("where") else None
    roots = [where] if where else default_roots(ctx.base)
    if not roots:
        raise OpError("I don't know where to look. Say 'search F:\\Documents for ...'.")
    return _job(a, f"Search {', '.join(roots)} for \"{p['query']}\" (read-only)", _run_search,
                data={"q": p["query"], "roots": roots, "content": p.get("content", True)})


def _has(w, text):
    """Word match that ignores plurals: 'taxes' finds 'tax', 'receipt' finds 'receipts'."""
    if w in text:
        return True
    for suf in ("es", "s"):
        if len(w) > 3 and w.endswith(suf) and w[:-len(suf)] in text:
            return True
    return False


def search(roots, query, content=True, budget=25.0, max_hits=25, reads=1500):
    q = textread.words(query) or query.lower().split()
    t0, hits, scanned, cread, stopped = time.time(), [], 0, 0, False
    for root in roots:
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d.lower() not in SKIP_DIRS and not d.startswith(".")]
            for fn in sorted(fns):
                if fn.startswith(".") or fn.lower() in SKIP_FILES:
                    continue
                scanned += 1
                fp = os.path.join(dp, fn)
                stem = os.path.splitext(fn)[0].lower().replace("_", " ").replace("-", " ")
                if all(_has(w, stem) for w in q):
                    hits.append((0, fp, "name match"))
                elif content and textread.readable(fp) and cread < reads:
                    try:
                        if os.path.getsize(fp) > 8_000_000:
                            continue
                        cread += 1
                        txt, _ = textread.extract(fp, max_pages=6, max_chars=40000)
                    except (OSError, OpError):
                        continue
                    low = txt.lower()
                    if all(_has(w, low) for w in q):
                        i = max(0, low.find(q[0]) if q[0] in low else low.find(q[0].rstrip('es') if q[0].endswith('es') else q[0].rstrip('s')))
                        snip = re.sub(r"\s+", " ", txt[max(0, i - 50): i + 110]).strip()
                        hits.append((1, fp, "...%s..." % snip))
                if len(hits) >= max_hits or time.time() - t0 > budget:
                    stopped = time.time() - t0 > budget
                    break
            if len(hits) >= max_hits or time.time() - t0 > budget:
                stopped = stopped or time.time() - t0 > budget
                break
    hits.sort(key=lambda h: h[0])
    return hits, scanned, cread, stopped


def _run_search(job, cfg, progress, cancel):
    d = job.data
    hits, scanned, cread, stopped = search(d["roots"], d["q"], d["content"])
    if not hits:
        return f"No files matched \"{d['q']}\" (checked {scanned} files, read the text of {cread})." + (" I stopped early to keep things light." if stopped else "")
    out = [f"Found {len(hits)} for \"{d['q']}\" (checked {scanned} files, read the text of {cread}):"]
    for _, fp, why in hits:
        out.append(f"  {fp}\n      {why}")
    if stopped:
        out.append("(Stopped early to keep things light; narrow it with a folder.)")
    return "\n".join(out)


# ======================= smart_organize / undo =======================
def _type_dir(fn):
    e = textread.ext(fn)
    return next((k for k, v in TYPE_DIRS.items() if e in v), "Other")


def undo_dir():
    d = os.path.join(userdata.user_dir(), "undo")
    os.makedirs(d, exist_ok=True)
    return d


def _loose(folder):
    fs, subs = [], []
    for e in sorted(os.scandir(folder), key=lambda e: e.name.lower()):
        if e.name.startswith(".") or e.name.lower() in SKIP_FILES:
            continue
        (subs if e.is_dir() else fs).append(e.path if not e.is_dir() else e.name)
    return fs, subs


def plan_organize(folder, by="content", rename=False, budget=12.0, ctx=None):
    """-> (moves[(src,dst)], summary dict). Content first, type categories as the fallback."""
    files, subs = _loose(folder)
    if not files:
        if subs:
            raise OpError(f"Nothing to sort in {folder}: it has no loose files, only {len(subs)} subfolder(s) "
                          f"({', '.join(subs[:4])}{'...' if len(subs) > 4 else ''}). I only sort loose files and never reshuffle subfolders. "
                          "Point me at one of them if you want that one sorted.")
        raise OpError(f"{folder} is empty, so there's nothing to organize.")
    batch, rest = files[:MAX_BATCH], max(0, len(files) - MAX_BATCH)
    ctx = ctx or Ctx(folder, {})
    moves, counts, by_content, by_type, read_fail, t0, renamed = [], {}, 0, 0, 0, time.time(), 0
    for fp in batch:
        fn = os.path.basename(fp)
        topic, newname = None, None
        if by in ("content", "none") and textread.readable(fp) and time.time() - t0 < budget:
            try:
                if os.path.getsize(fp) < 40_000_000:
                    txt, meta = textread.extract(fp, max_pages=2, max_chars=6000)
                    topic, _ = textread.classify(txt, fn)
                    if rename and txt:
                        t = textread.guess_title(txt, fp, meta)
                        stem = os.path.splitext(fn)[0]
                        if t and len(t) >= 6 and t.lower() != stem.lower():
                            newname = t + os.path.splitext(fn)[1]
            except OpError:
                read_fail += 1
        if topic:
            sub, by_content = topic, by_content + 1
        else:
            sub, by_type = _type_dir(fn), by_type + 1
            if sub == "Documents" and by == "content":
                sub = "Other documents"
        if by == "none":
            sub = ""
        if by == "none" and not newname:
            continue
        dst = ctx.unique(os.path.join(folder, sub, newname or fn))
        ctx.add(dst)
        if newname:
            renamed += 1
        moves.append((fp, dst))
        counts[sub] = counts.get(sub, 0) + 1
    if not moves:
        raise OpError(f"None of the {len(batch)} file(s) in {folder} has readable text to name them from (I can read PDF, Word and text files; images/video/audio have no text to read). "
                      "Try 'organize this folder by type' instead.")
    return moves, {"counts": counts, "content": by_content, "type": by_type, "rest": rest, "read_fail": read_fail,
                   "renamed": renamed, "subs": len(subs), "timed_out": time.time() - t0 >= budget}


def mk_smart(base, a, cfg, ctx):
    v = a.params.get("path")
    folder = paths.resolve(v, ctx.base) if v else (ctx.base if ctx.base and os.path.isdir(ctx.base) else None)
    if not folder:
        raise OpError("Which folder should I organize? Drop it on me or type a path like F:\\Documents.")
    if not os.path.isdir(folder):
        raise OpError(f"{folder} isn't a folder.")
    paths.check_safe(folder, cfg, "reorganize")
    by = a.params.get("by", "content")
    rename = bool(a.params.get("rename", False))
    moves, info = plan_organize(folder, by, rename, ctx=ctx)
    cs = ", ".join(f"{k} ({n})" for k, n in sorted(info["counts"].items(), key=lambda x: -x[1])[:8])
    how = "by what's inside them" if by == "content" else "by file type" if by == "type" else "(renamed in place from their contents)"
    if by == "none":
        cs = f"{len(moves)} rename(s), no folders"
    det = [f"folders: {cs}", "dry-run preview: nothing moves until you confirm; subfolders are not touched", "you can undo it afterwards: say 'undo last organize'"]
    if by == "content":
        det.append(f"{info['content']} sorted by reading their contents, {info['type']} by file type (no clear topic, or not readable)")
    if info["renamed"]:
        det.append(f"{info['renamed']} will also be renamed from their contents (shown below)")
    if info["timed_out"]:
        det.append("reading took a while, so the rest of this batch is sorted by type")
    if info["rest"]:
        det.append(f"batch limit: {info['rest']} more loose file(s) stay for the next batch (say 'organize the next batch')")
    return _job(a, (f"Sort {len(moves)} file(s) in {folder} into {len(info['counts'])} folder(s) {how}" if by != "none" else f"Rename {len(moves)} file(s) in {folder} {how}"), _run_organize, details=det, moves=moves,
                data={"folder": folder, "moves": moves})


def _run_organize(job, cfg, progress, cancel):
    from . import tools, library
    folder, moves = job.data["folder"], job.data["moves"]
    done, errs, created = [], [], []
    try:
        for i, (s, d) in enumerate(moves):
            if cancel.is_set():
                raise Cancelled()
            try:
                if not os.path.isfile(s):
                    raise OpError(f"{os.path.basename(s)} isn't there any more; skipped.")
                if library.in_library(s, cfg):
                    library.check_not_playing(s)
                d = unique_path(d)
                dd = os.path.dirname(d)
                if not os.path.isdir(dd):
                    os.makedirs(dd)
                    created.append(dd)
                tools._safe_move(s, d)
                done.append((s, d))
            except OpError as e:
                errs.append(str(e))
            except OSError as e:
                errs.append(f"{os.path.basename(s)}: {type(e).__name__}")
            progress(i / max(1, len(moves)))
    finally:
        if done:
            fn = os.path.join(undo_dir(), f"organize_{datetime.datetime.now():%Y%m%d_%H%M%S}.json")
            with open(fn, "w", encoding="utf-8") as f:
                json.dump({"folder": folder, "moves": done, "created": created}, f)
    msg = f"Sorted {len(done)} of {len(moves)} file(s). Say 'undo last organize' to put them back."
    return msg + (("\n" + "\n".join(errs[:4])) if errs else "")


def last_undo():
    d = undo_dir()
    logs = sorted(f for f in os.listdir(d) if f.startswith("organize_") and f.endswith(".json"))
    return os.path.join(d, logs[-1]) if logs else None


def mk_undo(base, a, cfg, ctx):
    fn = last_undo()
    if not fn:
        raise OpError("I don't have a sort to undo. (Only organizes I did and logged can be undone.)")
    with open(fn, encoding="utf-8") as f:
        log = json.load(f)
    moves = [(d, s) for s, d in reversed(log["moves"]) if os.path.exists(d) and not os.path.exists(s)]
    gone = len(log["moves"]) - len(moves)
    if not moves:
        raise OpError("Nothing left to undo: those files were already moved again or are gone.")
    det = ["puts every file back where it was; nothing is deleted or overwritten"]
    if gone:
        det.append(f"{gone} file(s) have been moved or renamed since, so I'll leave those alone")
    return _job(a, f"Undo the last organize ({len(moves)} file(s) back into {log['folder']})", _run_undo, details=det, moves=moves,
                data={"log": fn, "moves": moves, "created": log.get("created", [])})


def _run_undo(job, cfg, progress, cancel):
    from . import tools
    n, errs = 0, []
    for d, s in job.data["moves"]:
        try:
            if os.path.exists(d) and not os.path.exists(s):
                tools._safe_move(d, s)
                n += 1
        except (OpError, OSError) as e:
            errs.append(str(e))
    for c in sorted(job.data["created"], key=len, reverse=True):
        try:
            os.rmdir(c)            # only folders I made, and only if now empty
        except OSError:
            pass
    try:
        os.replace(job.data["log"], job.data["log"] + ".undone")
    except OSError:
        pass
    return f"Put {n} file(s) back." + (("\n" + "\n".join(errs[:3])) if errs else "")


MAKERS = {"make_folder": mk_make_folder, "copy": mk_copy, "move": mk_move, "rename": mk_rename, "write_text_file": mk_write,
          "append_note": mk_append, "save_transcript": mk_transcript, "list_dir": mk_list_dir, "read_file": mk_read,
          "search_files": mk_search, "smart_organize": mk_smart, "undo_organize": mk_undo}
