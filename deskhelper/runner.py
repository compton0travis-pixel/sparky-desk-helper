"""Deterministic tool layer: builds previewable jobs and runs them (ffmpeg / Pillow only)."""
import os
import re
import shutil
import tempfile
import threading
from collections import Counter

from PIL import Image, ImageOps

from .media import (Cancelled, OpError, even, ext_of, find_tool, fmt_size, fmt_time, kind_of, probe, require_tool,
                    run_capture, run_ffmpeg, unique_path)
from .ops import COMPOSABLE_OPS, FS_OPS, FOLDER_OPS, JF_OPS, LIBRARY_OPS, NO_FILE_OPS, SPEC, TOOL_OPS, AUDIO_OUT, friendly

VIDEO_TARGETS = {"mp4", "mkv", "webm", "mov", "avi", "gif"}
IMAGE_TARGETS = {"png", "jpg", "webp", "bmp", "tiff", "gif"}
NATIVE_VIDEO_OUT = {"mp4", "mkv", "mov", "avi", "webm"}
MAX_BATCH = 500


class Job:
    def __init__(self, input, action, output=None, summary="", details=None, runner=None, moves=None):
        self.input, self.action, self.output = input, action, output
        self.summary, self.details = summary, details or []
        self.runner = runner or run_generic
        self.moves = moves or []      # (src, dst) pairs shown in the preview for file-moving ops

    def preview(self):
        lines = [self.summary]
        if self.input:
            lines.append(f"  file:   {os.path.basename(self.input)}")
        if self.output:
            lines.append(f"  output: {self.output}")
        lines += ["  " + d for d in self.details]
        for s, d in self.moves[:8]:
            if os.path.dirname(s) == os.path.dirname(d):
                lines.append(f"  {os.path.basename(s)}  ->  {os.path.basename(d)}")
            else:
                lines.append(f"  move:   {s}\n      ->  {d}")
        if len(self.moves) > 8:
            lines.append(f"  ...and {len(self.moves) - 8} more")
        return "\n".join(lines)


# ---------- geometry helpers (shared by video and image) ----------
def aspect_rect(w, h, a, b):
    if w * b > h * a:
        ch, cw = h, int(h * a / b)
    else:
        cw, ch = w, int(w * b / a)
    cw, ch = even(min(cw, w)), even(min(ch, h))
    return cw, ch, (w - cw) // 2 // 2 * 2, (h - ch) // 2 // 2 * 2


def box_rect(w, h, p):
    cw, ch = p["w"], p["h"]
    if cw > w or ch > h:
        raise OpError(f"That crop ({cw}x{ch}) is bigger than the file ({w}x{h}).")
    x = p.get("x", (w - cw) // 2)
    y = p.get("y", (h - ch) // 2)
    if x + cw > w or y + ch > h:
        raise OpError(f"That crop at {x},{y} falls outside the {w}x{h} picture.")
    return cw, ch, x, y


def zoom_rect(w, h, p):
    f = p.get("factor", 2.0)
    cw, ch = even(w / f), even(h / f)
    x = int(min(max(p.get("cx", 0.5) * w - cw / 2, 0), w - cw)) // 2 * 2
    y = int(min(max(p.get("cy", 0.5) * h - ch / 2, 0), h - ch)) // 2 * 2
    return cw, ch, x, y


def resize_dims(w, h, p):
    if "short_side" in p:
        s = p["short_side"]
        nw, nh = (s, h * s / w) if w <= h else (w * s / h, s)
    elif "width" in p:
        nw, nh = p["width"], h * p["width"] / w
    elif "height" in p:
        nw, nh = w * p["height"] / h, p["height"]
    else:
        nw, nh = w * p["percent"] / 100, h * p["percent"] / 100
    return even(round(nw)), even(round(nh))


def _tag(x):
    return f"{x:g}".replace(".", "p")


def out_suffix(a):
    p, op = a.params, a.op
    return {
        "crop_aspect": lambda: "_crop" + p["ratio"].replace(":", "x"),
        "crop_box": lambda: f"_crop{p['w']}x{p['h']}",
        "crop_black_bars": lambda: "_nobars",
        "zoom": lambda: f"_zoom{_tag(p['factor'])}x",
        "speed": lambda: f"_speed{_tag(p['factor'])}x",
        "resize": lambda: ("_" + str(p["short_side"]) + "p") if "short_side" in p else
        ("_w%d" % p["width"]) if "width" in p else ("_h%d" % p["height"]) if "height" in p else f"_{_tag(p['percent'])}pct",
        "rotate": lambda: f"_rot{p['degrees']}",
        "flip": lambda: "_flip" + p["direction"][0].upper(),
        "compress": lambda: "_small",
        "trim": lambda: "_trim",
        "gif": lambda: "_clip",
        "convert": lambda: "",
        "extract_audio": lambda: "",
    }[op]()


def out_ext(inp, kind, a):
    e = ext_of(inp)
    e = {"jpeg": "jpg", "tif": "tiff"}.get(e, e)
    if a.op in ("convert", "extract_audio"):
        return a.params["format"] if a.op == "convert" else a.params.get("format", "mp3")
    if a.op == "gif":
        return "gif"
    if kind == "video":
        return e if e in NATIVE_VIDEO_OUT and e != "gif" else "mp4"
    if kind == "audio":
        return e if e in AUDIO_OUT else "mp3"
    if kind == "image":
        return "jpg" if a.op == "compress" and e not in ("webp",) else (ext_of(inp) if e != "tiff" else "tiff")
    return e


def describe(a, kind):
    p, op = a.params, a.op
    if op == "convert":
        return f"Convert to {p['format'].upper()}"
    if op == "crop_aspect":
        return f"Crop to {p['ratio']} (centred)"
    if op == "crop_box":
        where = f" at {p['x']},{p['y']}" if "x" in p else " (centred)"
        return f"Crop to {p['w']}x{p['h']}{where}"
    if op == "crop_black_bars":
        return "Detect and crop off black bars"
    if op == "zoom":
        return f"Zoom {p['factor']:g}x on " + ("the centre" if (p['cx'], p['cy']) == (0.5, 0.5) else f"point {p['cx']:g},{p['cy']:g}")
    if op == "speed":
        return f"Change speed to {p['factor']:g}x" + (" (slower)" if p["factor"] < 1 else " (faster)")
    if op == "resize":
        if "short_side" in p:
            return f"Resize so the short side is {p['short_side']}px"
        if "width" in p:
            return f"Resize to {p['width']}px wide"
        if "height" in p:
            return f"Resize to {p['height']}px tall"
        return f"Resize to {p['percent']:g}%"
    if op == "extract_audio":
        return f"Extract audio as {p['format'].upper()}"
    if op == "gif":
        r = f"{fmt_time(p.get('start', 0))} to {fmt_time(p['end'])}" if "end" in p else f"from {fmt_time(p.get('start', 0))}"
        return f"Make a GIF ({r}, {p['fps']} fps, {p['width']}px wide)"
    if op == "rotate":
        return f"Rotate {p['degrees']} degrees clockwise"
    if op == "flip":
        return f"Flip {p['direction']}ly" if p["direction"] == "horizontal" else "Flip vertically"
    if op == "compress":
        return f"Compress to under {p['target_mb']:g} MB" if "target_mb" in p else "Compress (smaller file, similar look)"
    if op == "trim":
        return f"Keep {fmt_time(p.get('start', 0))} to {fmt_time(p['end']) if 'end' in p else 'the end'}"
    return SPEC[op][2]


def check_applicable(action, kind, inp):
    """Raise OpError with a friendly message if the op can't run on this kind of file."""
    kinds = SPEC[action.op][0]
    if kind not in kinds:
        raise OpError(f"I can't {friendly(action.op)} {'an' if kind[0] in 'aeiou' else 'a'} {kind} file ({os.path.basename(inp)}).")
    if action.op == "convert":
        f = action.params["format"]
        ok = {"video": VIDEO_TARGETS | AUDIO_OUT, "audio": AUDIO_OUT, "image": IMAGE_TARGETS}[kind]
        if f not in ok:
            raise OpError(f"Can't convert a {kind} file to {f.upper()}.")
        if ext_of(inp) in (f, {"jpg": "jpeg", "tiff": "tif"}.get(f, f)):
            raise OpError(f"{os.path.basename(inp)} is already {f.upper()}.")


# ---------- planning ----------
def kind_after(kind, a):
    if a.op == "convert":
        return "audio" if a.params["format"] in AUDIO_OUT else ("image" if kind == "image" else "video")
    return "audio" if a.op == "extract_audio" else kind


def _readable(fp, kind, cfg):
    """Fail early (at plan time) on corrupt/unreadable files."""
    if kind in ("video", "audio"):
        probe(fp, cfg)
    elif kind == "image":
        try:
            with Image.open(fp) as im:
                im.verify()
        except Exception:
            raise OpError(f"{os.path.basename(fp)} doesn't look like a readable image.")


def _chain_job(fp, actions, cfg):
    kind, fake, suffix, steps = kind_of(fp), fp, "", []
    for a in actions:
        if a.op in LIBRARY_OPS or a.op in TOOL_OPS:
            raise OpError("Library and toolbox jobs can't be chained with other steps; do them one at a time.")
        check_applicable(a, kind, fake)
        e = out_ext(fake, kind, a)
        suffix += out_suffix(a)
        steps.append((a, kind, e))
        kind, fake = kind_after(kind, a), "x." + e
    final = unique_path(os.path.splitext(fp)[0] + suffix + "." + steps[-1][2])
    j = Job(fp, actions[0], final, " then ".join(describe(a, k) for a, k, _ in steps), runner=_run_chain,
            details=[f"step {i + 1}: {describe(a, k)}" for i, (a, k, _) in enumerate(steps)])
    j.steps = steps
    return j


def _run_chain(job, cfg, progress, cancel):
    n = len(job.steps)
    if os.path.exists(job.output):
        raise OpError(f"{os.path.basename(job.output)} appeared in the meantime; I won't overwrite it. Try again.")
    tmp = tempfile.mkdtemp(prefix="dh_chain_")
    cur = job.input
    try:
        for i, (a, k, e) in enumerate(job.steps):
            out = job.output if i == n - 1 else os.path.join(tmp, f"step{i + 1}.{e}")
            run_generic(Job(cur, a, out), cfg, lambda f, i=i: progress((i + f) / n), cancel)
            cur = out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return f"{os.path.basename(job.output)} ({fmt_size(os.path.getsize(job.output))})"


_KIND_WORDS = {"video": "video", "audio": "audio", "image": "image", "pdf": "PDF", "zip": "zip", "folder": "folder", "unknown": "other"}


def _nothing_fits(path, names, action):
    """Say WHY nothing in the folder fits, instead of a bare 'nothing fits'."""
    need = sorted(SPEC[action.op][0] - {"none"})
    want = " / ".join(_KIND_WORDS.get(k, k) for k in need) or "matching"
    have = Counter(_KIND_WORDS.get(kind_of(os.path.join(path, n)), "other") for n in names)
    subs = [n for n in os.listdir(path) if os.path.isdir(os.path.join(path, n)) and not n.startswith(".")]
    if not names:
        why = f"'{os.path.basename(path)}' has no loose files" + (f", only {len(subs)} subfolder(s) (I don't dig into subfolders for this)" if subs else " at all")
    else:
        mix = ", ".join(f"{n} {k}" for k, n in have.most_common(4))
        why = f"'{os.path.basename(path)}' has {len(names)} file(s) ({mix}), but none of them is a {want} file"
    extra = " Try 'organize this folder' to sort what's inside by topic, or 'list this folder'." if action.op in ("pdf_text", "pdf_info", "convert") and names else ""
    return f"The {friendly(action.op)} needs {want} files. {why}.{extra}"


def build_jobs(path, action, cfg):
    """-> (jobs, notes). `action` is one Action or a list (chained steps). `path` is a file or folder
    (None for no-file ops)."""
    from . import library
    notes = []
    chain = None
    if isinstance(action, (list, tuple)):
        chain = list(action) if len(action) > 1 else None
        action = action[0]
    from . import jellyfin, tools
    full = list(chain) if chain else [action]
    if action.op in JF_OPS or any(a.op in JF_OPS for a in full):
        if not all(a.op in JF_OPS or a.op == "jf_refresh" for a in full):
            raise OpError("Jellyfin jobs can't be mixed with file jobs; do them one at a time.")
        return jellyfin.build_jobs(full, cfg)
    if any(a.op in FS_OPS for a in full):
        from . import extras, fsops, sysops
        if len(full) > 1 and not all(a.op in COMPOSABLE_OPS for a in full):
            raise OpError("Those steps can't go in one plan (reading and system steps run on their own). Do them one at a time.")
        ctx = fsops.Ctx(path, cfg)
        mk = {**fsops.MAKERS, **sysops.MAKERS, **extras.MAKERS}
        return [mk[a.op](path, a, cfg, ctx) for a in full], notes
    if action.op in NO_FILE_OPS:
        return [(tools if action.op in TOOL_OPS else library).make_job(None, action, cfg)], notes
    if not path or not os.path.exists(path):
        raise OpError("Pick a file or folder first (drop it on me or use the buttons).")
    if chain and any(a.op in TOOL_OPS for a in chain):
        raise OpError("Toolbox jobs can't be chained with other steps; do them one at a time.")
    if action.op in FOLDER_OPS and action.op in TOOL_OPS:
        if not os.path.isdir(path):
            raise OpError(f"'{friendly(action.op)}' works on a whole folder. Drop a folder on me or use the Folder... button.")
        return [tools.make_job(path, action, cfg)], notes
    if os.path.isdir(path):
        names = sorted(n for n in os.listdir(path) if not n.startswith(".") and os.path.isfile(os.path.join(path, n)))
        files, skipped = [], 0
        for n in names:
            fp = os.path.join(path, n)
            k = kind_of(fp)
            if action.only and ext_of(fp) not in action.only:
                skipped += 1
                continue
            if k not in SPEC[action.op][0]:
                skipped += 1
                continue
            if action.op == "convert" and ext_of(fp) == action.params["format"]:
                skipped += 1
                continue
            files.append(fp)
        if not files:
            raise OpError(_nothing_fits(path, names, action))
        if len(files) > MAX_BATCH:
            raise OpError(f"That folder has {len(files)} matching files; the limit is {MAX_BATCH} per batch.")
        if skipped:
            notes.append(f"Skipping {skipped} file(s) that don't fit.")
        targets = files
    else:
        targets = [path]
    jobs = []
    planned = set()
    batch = len(targets) > 1 or os.path.isdir(path)
    unreadable = 0
    for fp in targets:
        k = kind_of(fp)
        if action.op != "organize_films":
            try:
                _readable(fp, k, cfg)
            except OpError:
                if not batch:
                    raise
                unreadable += 1
                continue
        if chain:
            jobs.append(_chain_job(fp, chain, cfg))
            continue
        if action.op in LIBRARY_OPS:
            jobs.append(library.make_job(fp, action, cfg))
            continue
        check_applicable(action, k, fp)
        if action.op in TOOL_OPS:
            jobs.append(tools.make_job(fp, action, cfg))
            continue
        out = os.path.splitext(fp)[0] + out_suffix(action) + "." + out_ext(fp, k, action)
        out = unique_path(out)
        base = out
        i = 2
        while out in planned:  # two inputs mapping to one name in a batch
            out = os.path.splitext(base)[0] + f"_{i}" + os.path.splitext(base)[1]
            i += 1
        planned.add(out)
        jobs.append(Job(fp, action, out, describe(action, k)))
    if unreadable:
        notes.append(f"Skipping {unreadable} file(s) that aren't readable media.")
    if not jobs:
        raise OpError("None of those files are readable media.")
    return jobs, notes


# ---------- execution ----------
def run_job(job, cfg, progress=None, cancel=None):
    """Run one job; returns a short result message. Raises OpError on failure."""
    return job.runner(job, cfg, progress or (lambda f: None), cancel or threading.Event())


def run_generic(job, cfg, progress, cancel):
    a, inp, out = job.action, job.input, job.output
    kind = kind_of(inp)
    existed = os.path.exists(out)
    try:
        if kind == "image":
            _run_image(inp, out, a)
        else:
            _run_av(inp, out, a, kind, cfg, progress, cancel)
    except BaseException:
        if not existed and os.path.exists(out):   # never leave a half-written file behind (only ours)
            try:
                os.remove(out)
            except OSError:
                pass
        raise
    if not os.path.isfile(out) or os.path.getsize(out) == 0:
        raise OpError("The tool finished but no output file appeared.")
    return f"{os.path.basename(out)} ({fmt_size(os.path.getsize(out))})"


# ----- images (Pillow) -----
def _flatten(im):
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[3])
        return bg
    return im.convert("RGB")


def _save_image(im, out, quality=92):
    e = ext_of(out)
    if e in ("jpg", "jpeg"):
        _flatten(im).save(out, "JPEG", quality=quality, optimize=True, subsampling=0 if quality > 90 else 2)
    elif e == "png":
        im.save(out, "PNG", optimize=True)
    elif e == "webp":
        im.save(out, "WEBP", quality=quality)
    elif e == "gif":
        im.convert("RGBA").save(out, "GIF")
    elif e == "bmp":
        _flatten(im).save(out, "BMP")
    elif e in ("tif", "tiff"):
        im.save(out, "TIFF")
    else:
        raise OpError(f"Can't write .{e} images.")


def black_bars_box(im, thresh=24):
    g = im.convert("L").point(lambda p: 255 if p > thresh else 0)
    return g.getbbox()


def _run_image(inp, out, a):
    try:
        im = Image.open(inp)
        im.load()
    except Exception as e:
        raise OpError(f"Couldn't open that image: {e}")
    im = ImageOps.exif_transpose(im)
    w, h = im.size
    p, op = a.params, a.op
    if op in ("crop_aspect", "crop_box", "zoom", "crop_black_bars"):
        if op == "crop_aspect":
            a_, b_ = map(int, p["ratio"].split(":"))
            cw, ch, x, y = aspect_rect(w, h, a_, b_)
        elif op == "crop_box":
            cw, ch, x, y = box_rect(w, h, p)
        elif op == "zoom":
            cw, ch, x, y = zoom_rect(w, h, p)
        else:
            bb = black_bars_box(im)
            if not bb or (bb[2] - bb[0] >= w - 2 and bb[3] - bb[1] >= h - 2):
                raise OpError("No black bars found on this image.")
            x, y, cw, ch = bb[0], bb[1], bb[2] - bb[0], bb[3] - bb[1]
        im = im.crop((x, y, x + cw, y + ch))
        if op == "zoom":
            im = im.resize((w, h), Image.LANCZOS)
    elif op == "resize":
        nw, nh = resize_dims(w, h, p)
        im = im.resize((nw, nh), Image.LANCZOS)
    elif op == "rotate":
        im = im.transpose({90: Image.ROTATE_270, 180: Image.ROTATE_180, 270: Image.ROTATE_90}[p["degrees"]])
    elif op == "flip":
        im = im.transpose(Image.FLIP_LEFT_RIGHT if p["direction"] == "horizontal" else Image.FLIP_TOP_BOTTOM)
    elif op == "convert":
        pass
    elif op == "compress":
        return _compress_image(im, out, p)
    else:
        raise OpError(f"{friendly(op)} isn't available for images.")
    _save_image(im, out)


def _compress_image(im, out, p):
    target = p.get("target_mb")
    if target is None:
        _save_image(im, out, quality=72)
        return
    limit = int(target * 1024 * 1024)
    cur = im
    for _ in range(6):
        lo, hi, best = 20, 95, None
        while lo <= hi:
            q = (lo + hi) // 2
            _save_image(cur, out, quality=q)
            if os.path.getsize(out) <= limit:
                best, lo = q, q + 1
            else:
                hi = q - 1
        if best is not None:
            _save_image(cur, out, quality=best)
            return
        cur = cur.resize((max(16, int(cur.width * 0.8)), max(16, int(cur.height * 0.8))), Image.LANCZOS)
    if os.path.exists(out):
        os.remove(out)
    raise OpError(f"Couldn't get that image under {target:g} MB without making it tiny.")


# ----- audio / video (ffmpeg) -----
def _acodec(ext):
    return {"mp3": ["-c:a", "libmp3lame", "-q:a", "2"], "wav": ["-c:a", "pcm_s16le"], "flac": ["-c:a", "flac"],
            "ogg": ["-c:a", "libvorbis", "-q:a", "5"], "m4a": ["-c:a", "aac", "-b:a", "192k"],
            "aac": ["-c:a", "aac", "-b:a", "192k"]}[ext]


def _vcodec(ext):
    if ext in ("mp4", "mov", "mkv"):
        return (["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"],
                ["-c:a", "aac", "-b:a", "160k"] + (["-movflags", "+faststart"] if ext != "mkv" else []))
    if ext == "webm":
        return (["-c:v", "libvpx-vp9", "-crf", "33", "-b:v", "0", "-deadline", "good", "-cpu-used", "4", "-row-mt", "1"],
                ["-c:a", "libopus", "-b:a", "128k"])
    if ext == "avi":
        return ["-c:v", "mpeg4", "-q:v", "3"], ["-c:a", "libmp3lame", "-q:a", "4"]
    raise OpError(f"Can't write .{ext} video.")


def atempo_chain(f):
    parts = []
    while f < 0.5:
        parts.append("atempo=0.5")
        f /= 0.5
    while f > 2.0:
        parts.append("atempo=2.0")
        f /= 2.0
    parts.append(f"atempo={f:.4f}")
    return ",".join(parts)


def detect_crops(path, info, cfg, samples=3):
    """Run cropdetect at a few points. Returns list of per-sample lists of (w,h,x,y)."""
    exe = require_tool("ffmpeg", cfg)
    dur = info["duration"] or 10
    win = 10 if dur > 12 else max(dur, 1)
    starts = [0] if dur <= 12 else [dur * f for f in (0.15, 0.5, 0.8)][:samples]
    out = []
    for s in starts:
        rc, so, se = run_capture([exe, "-hide_banner", "-nostdin", "-v", "info", "-ss", f"{s:.2f}", "-i", path, "-t", f"{win:.1f}",
                                  "-an", "-vf", "cropdetect=24:2:0", "-f", "null", "-"], cfg, timeout=180)
        found = [tuple(int(v) for v in m) for m in re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", se)]
        found = found[2:] if len(found) > 4 else found  # skip warm-up frames
        if found:
            out.append(found)
    return out


def bars_union(crops, w, h):
    """Conservative crop that never cuts content seen in any sample, or None if no bars."""
    allc = [c for s in crops for c in s]
    if not allc:
        return None
    x0 = min(c[2] for c in allc)
    y0 = min(c[3] for c in allc)
    x1 = max(c[2] + c[0] for c in allc)
    y1 = max(c[3] + c[1] for c in allc)
    cw, ch = even(x1 - x0), even(y1 - y0)
    if cw >= w - 3 and ch >= h - 3:
        return None
    return cw, ch, x0 // 2 * 2, y0 // 2 * 2


def _run_av(inp, out, a, kind, cfg, progress, cancel):
    info = probe(inp, cfg)
    p, op = a.params, a.op
    if kind == "video" and not info["has_video"]:
        raise OpError("That file has no video stream.")
    w, h, dur = info["width"], info["height"], info["duration"]
    oext = ext_of(out)
    pre, vf, af, extra, est = [], [], [], [], dur
    audio_only_out = oext in AUDIO_OUT

    if op == "extract_audio" or (op == "convert" and audio_only_out):
        if not info["has_audio"]:
            raise OpError("There's no audio track in that file.")
        run_ffmpeg(["-i", inp, "-vn", "-map", "0:a:0"] + _acodec(oext) + ["-n", out], cfg, dur, progress, cancel)
        return
    if op == "gif" or (op == "convert" and oext == "gif"):
        start = p.get("start", 0.0) if op == "gif" else 0.0
        end = p.get("end") if op == "gif" else None
        end = min(end, dur) if end else dur
        if start >= dur:
            raise OpError(f"That file is only {fmt_time(dur)} long; the GIF start is past the end.")
        length = end - start
        if length > 60:
            raise OpError("That's over 60 seconds. Tell me a time range for the GIF, like 'make a gif of 0:10-0:15'.")
        fps, gw = (p.get("fps", 12), min(p.get("width", 480), w)) if op == "gif" else (12, min(480, w))
        graph = f"fps={fps},scale={gw}:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4"
        run_ffmpeg(["-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", inp, "-an", "-filter_complex", graph, "-loop", "0", "-n", out],
                   cfg, length, progress, cancel)
        return

    if kind == "video":
        if op in ("crop_aspect", "crop_box", "zoom", "crop_black_bars"):
            if op == "crop_aspect":
                a_, b_ = map(int, p["ratio"].split(":"))
                cw, ch, x, y = aspect_rect(w, h, a_, b_)
            elif op == "crop_box":
                cw, ch, x, y = box_rect(w, h, p)
                cw, ch = even(cw), even(ch)
            elif op == "zoom":
                cw, ch, x, y = zoom_rect(w, h, p)
            else:
                r = bars_union(detect_crops(inp, info, cfg), w, h)
                if not r:
                    raise OpError("No black bars found in that video.")
                cw, ch, x, y = r
            vf.append(f"crop={cw}:{ch}:{x}:{y}")
            if op == "zoom":
                vf.append(f"scale={even(w)}:{even(h)}:flags=lanczos")
        elif op == "resize":
            nw, nh = resize_dims(w, h, p)
            vf.append(f"scale={nw}:{nh}:flags=lanczos")
        elif op == "rotate":
            vf.append({90: "transpose=1", 180: "hflip,vflip", 270: "transpose=2"}[p["degrees"]])
        elif op == "flip":
            vf.append("hflip" if p["direction"] == "horizontal" else "vflip")
        elif op == "speed":
            vf.append(f"setpts=PTS/{p['factor']}")
            af.append(atempo_chain(p["factor"]))
            est = dur / p["factor"]
        elif op == "trim":
            pass
        elif op == "compress":
            return _compress_video(inp, out, p, info, cfg, progress, cancel)
        elif op == "convert":
            pass
        else:
            raise OpError(f"{friendly(op)} isn't available for video.")
        if op == "trim":
            pre, est = _trim_args(p, dur)
        if ext_of(inp) == "gif":
            vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
        vopts, aopts = _vcodec(oext)
        cmd = pre + ["-i", inp]
        if vf:
            cmd += ["-vf", ",".join(vf)]
        if info["has_audio"]:
            if af:
                cmd += ["-af", ",".join(af)]
            cmd += aopts
        else:
            cmd += ["-an"]
        run_ffmpeg(cmd + vopts + ["-n", out], cfg, est, progress, cancel)
        return

    # audio-only input
    if op == "speed":
        run_ffmpeg(["-i", inp, "-vn", "-af", atempo_chain(p["factor"])] + _acodec(oext if oext in AUDIO_OUT else "mp3") + ["-n", out],
                   cfg, dur / p["factor"], progress, cancel)
    elif op == "trim":
        pre, est = _trim_args(p, dur)
        run_ffmpeg(pre + ["-i", inp, "-vn"] + _acodec(oext) + ["-n", out], cfg, est, progress, cancel)
    elif op == "convert":
        run_ffmpeg(["-i", inp, "-vn"] + _acodec(oext) + ["-n", out], cfg, dur, progress, cancel)
    else:
        raise OpError(f"{friendly(op)} isn't available for audio.")


def _trim_args(p, dur):
    start, end = p.get("start", 0.0), p.get("end", None)
    if start >= dur:
        raise OpError(f"That file is only {fmt_time(dur)} long; the start is past the end.")
    end = min(end, dur) if end else dur
    return ["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}"], end - start


def _compress_video(inp, out, p, info, cfg, progress, cancel):
    dur, w, h = info["duration"], info["width"], info["height"]
    if "target_mb" not in p:
        vopts, aopts = _vcodec("mp4" if ext_of(out) != "mkv" else "mkv")
        vopts = [x if x != "20" else "28" for x in vopts]
        run_ffmpeg(["-i", inp, "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"] + (aopts if info["has_audio"] else ["-an"]) + vopts + ["-n", out],
                   cfg, dur, progress, cancel)
        return
    if dur <= 0:
        raise OpError("Can't tell how long that video is, so I can't aim for a size.")
    limit = p["target_mb"] * 1024 * 1024
    a_kbps = 96 if info["has_audio"] else 0
    total = limit * 8 / dur * 0.93 / 1000       # kbit/s available
    v_kbps = total - a_kbps
    if v_kbps < 40:
        raise OpError(f"{p['target_mb']:g} MB is too small for {fmt_time(dur)} of video. Try a bigger size or trim it first.")
    fps = info.get("fps") or 30
    bpp = v_kbps * 1000 / max(1, w * h * fps)
    scale = ""
    short = min(w, h)
    if bpp < 0.03 and short > 480:
        scale = "scale=-2:480" if w >= h else "scale=480:-2"
    elif bpp < 0.05 and short > 720:
        scale = "scale=-2:720" if w >= h else "scale=720:-2"
    tmp = out + ".part.mp4"
    try:
        for attempt in range(3):
            kb = int(v_kbps * (0.85 ** attempt))
            cmd = ["-i", inp, "-vf", scale or "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-preset", "veryfast",
                   "-b:v", f"{kb}k", "-maxrate", f"{int(kb * 1.3)}k", "-bufsize", f"{kb * 2}k", "-pix_fmt", "yuv420p"]
            cmd += (["-c:a", "aac", "-b:a", f"{a_kbps}k"] if a_kbps else ["-an"]) + ["-f", "mp4", "-movflags", "+faststart", "-y", tmp]
            run_ffmpeg(cmd, cfg, dur, lambda f: progress((attempt + f) / 3), cancel)
            if os.path.getsize(tmp) <= limit:
                os.replace(tmp, out)
                return
        raise OpError(f"Couldn't get under {p['target_mb']:g} MB after 3 tries. Try a larger target or trim first.")
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
