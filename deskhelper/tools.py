"""Expansion toolset: shorts/media extras, images, PDF, files, read-only PC helper, quick utils.
Every op here is whitelisted in ops.SPEC and validated. Nothing deletes or overwrites; moving ops show a
dry-run preview. Heavy dependencies (pypdf) are imported only when used."""
import ast
import datetime
import hashlib
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageEnhance

from . import library
from .media import IS_WIN, OpError, ext_of, even, fmt_size, fmt_time, kind_of, probe, run_capture, run_ffmpeg, unique_path
from .runner import Job, _acodec, _flatten, _save_image, _vcodec

MAX_FILES = 5000
TIMERS = []                    # unused since v6 (timers live in reminders.json); kept so old callers don't break
_tlock = threading.Lock()


def _job(path, action, out, summary, runner, details=None, moves=None):
    return Job(path, action, out, summary, details=details, runner=runner, moves=moves)


def pop_due_timers(now=None):
    """Labels of timers/reminders that are due (they live in reminders.json, so they survive restarts)."""
    from . import reminders
    return reminders.pop_due(now)


def _need_pdf():
    try:
        import pypdf
        return pypdf
    except ImportError:
        raise OpError("PDF tools need the 'pypdf' package. Run Setup.bat (or Run.bat once) while online.")


def _files(folder, kinds=None, recursive=False, hidden=False):
    out = []
    for root, dirs, fs in os.walk(folder):
        dirs[:] = [d for d in dirs if hidden or not d.startswith(".")] if recursive else []
        for f in sorted(fs):
            if f.startswith(".") and not hidden:
                continue
            p = os.path.join(root, f)
            if kinds is None or kind_of(p) in kinds:
                out.append(p)
        if len(out) > MAX_FILES:
            raise OpError(f"That's more than {MAX_FILES} files; pick a smaller folder.")
    return out


# =============== planning ===============
def make_job(path, action, cfg):
    op = action.op
    if path and op in ("bulk_rename", "move_duplicates", "organize_files", "unzip"):
        library.check_not_protected(path, cfg)
    return _MAKERS[op](path, action, cfg)


# ---- per-file AV ----
def _suffixed(path, suffix, ext=None):
    return unique_path(os.path.splitext(path)[0] + suffix + "." + (ext or ext_of(path)))


def _av_ext(path):
    e = ext_of(path)
    return e if e in ("mp4", "mkv", "mov", "avi", "webm") else "mp4"


def _mk_shorts(path, a, cfg):
    p = a.params
    rng = (f"{fmt_time(p.get('start', 0))} to {fmt_time(p['end'])}" if "end" in p else
           f"from {fmt_time(p['start'])}" if "start" in p else "first 60 s (or whole clip if shorter)")
    return _job(path, a, _suffixed(path, "_short", "mp4"), f"Make a vertical Short ({p['mode']}-fill, 1080x1920, {rng})", _run_shorts)


def _run_shorts(job, cfg, progress, cancel):
    a, inp, out = job.action, job.input, job.output
    info = probe(inp, cfg)
    p = a.params
    dur = info["duration"]
    start = p.get("start", 0.0)
    end = p.get("end") or min(dur, start + 60)
    end = min(end, dur, start + 60)
    if start >= dur:
        raise OpError(f"That video is only {fmt_time(dur)} long.")
    length = end - start
    w, h = info["width"], info["height"]
    if p["mode"] == "crop":
        if w * 16 > h * 9:
            cw, ch = even(h * 9 / 16), h
        else:
            cw, ch = w, even(w * 16 / 9)
        graph = f"[0:v]crop={cw}:{ch}:{(w - cw) // 2 // 2 * 2}:{(h - ch) // 2 // 2 * 2},scale=1080:1920:flags=lanczos,setsar=1,format=yuv420p[v]"
    else:
        graph = ("[0:v]split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:5[bg];"
                 "[b]scale=1080:1920:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p[v]")
    cmd = ["-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", inp, "-filter_complex", graph, "-map", "[v]"]
    if info["has_audio"]:
        cmd += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "160k"]
    run_ffmpeg(cmd + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-movflags", "+faststart", "-n", out], cfg, length, progress, cancel)
    return f"{os.path.basename(out)} ({fmt_size(os.path.getsize(out))}, {fmt_time(length)})"


def _mk_frame(path, a, cfg):
    return _job(path, a, _suffixed(path, "_frame", "png"),
                "Save a frame as PNG" + (f" at {fmt_time(a.params['at'])}" if "at" in a.params else " (from the middle)"), _run_frame)


def _run_frame(job, cfg, progress, cancel):
    info = probe(job.input, cfg)
    at = job.action.params.get("at", info["duration"] / 2)
    if at >= info["duration"]:
        raise OpError(f"That video is only {fmt_time(info['duration'])} long.")
    run_ffmpeg(["-ss", f"{at:.2f}", "-i", job.input, "-frames:v", "1", "-n", job.output], cfg)
    return os.path.basename(job.output)


def _mk_mute(path, a, cfg):
    return _job(path, a, _suffixed(path, "_mute", _av_ext(path)), "Remove the audio (video copied, not re-encoded)", _run_mute)


def _run_mute(job, cfg, progress, cancel):
    info = probe(job.input, cfg)
    if not info["has_audio"]:
        raise OpError("There's no audio in that video.")
    run_ffmpeg(["-i", job.input, "-map", "0:v", "-c:v", "copy", "-an", "-n", job.output], cfg, info["duration"], progress, cancel)
    return os.path.basename(job.output)


def _audio_filter_job(suffix, label):
    def mk(path, a, cfg):
        k = kind_of(path)
        ext = _av_ext(path) if k == "video" else (ext_of(path) if ext_of(path) in ("mp3", "wav", "flac", "ogg", "m4a", "aac") else "mp3")
        return _job(path, a, _suffixed(path, suffix(a), ext), label(a), _run_audio_filter)
    return mk


def _run_audio_filter(job, cfg, progress, cancel):
    a, inp, out = job.action, job.input, job.output
    info = probe(inp, cfg)
    if not info["has_audio"]:
        raise OpError("There's no audio to work on in that file.")
    if a.op == "volume":
        flt = f"volume={a.params['factor']:.3f}"
    elif a.op == "normalize":
        flt = "loudnorm=I=-16:TP=-1.5:LRA=11"
    else:
        flt = "silenceremove=start_periods=1:start_threshold=-50dB:stop_periods=-1:stop_duration=1:stop_threshold=-50dB"
    oext = ext_of(out)
    if kind_of(inp) == "video":
        aopts = _vcodec(oext)[1]
        cmd = ["-i", inp, "-map", "0:v", "-map", "0:a", "-c:v", "copy", "-af", flt] + [x for x in aopts if x != "-movflags" and x != "+faststart"]
    else:
        cmd = ["-i", inp, "-vn", "-af", flt] + _acodec(oext if oext in ("mp3", "wav", "flac", "ogg", "m4a", "aac") else "mp3")
    run_ffmpeg(cmd + ["-n", out], cfg, info["duration"], progress, cancel)
    return f"{os.path.basename(out)} ({fmt_size(os.path.getsize(out))})"


def _mk_strip(path, a, cfg):
    return _job(path, a, _suffixed(path, "_clean"), "Make a copy with metadata/EXIF/GPS removed", _run_strip)


def _run_strip(job, cfg, progress, cancel):
    inp, out = job.input, job.output
    if kind_of(inp) == "image":
        im = Image.open(inp)
        im.load()
        if im.mode not in ("RGB", "RGBA", "L"):
            im = im.convert("RGBA" if "transparency" in im.info or im.mode in ("LA", "PA") else "RGB")
        clean = Image.new(im.mode, im.size)
        clean.paste(im)
        _save_image(clean, out, 95)
    else:
        run_ffmpeg(["-i", inp, "-map", "0", "-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy", "-n", out], cfg,
                   probe(inp, cfg)["duration"], progress, cancel)
    return os.path.basename(out)


def _mk_cast(path, a, cfg):
    return _job(path, a, _suffixed(path, "_cast", "mkv"),
                "Make a Chromecast-safe MKV copy (video copied, audio fixed if needed; original untouched)", _run_cast)


def _run_cast(job, cfg, progress, cancel):
    inp, out = job.input, job.output
    info = probe(inp, cfg)
    vc = (info["vstream"] or {}).get("codec_name", "")
    if vc not in ("h264", "hevc"):
        raise OpError(f"The video is {vc or 'unknown'}, which Chromecast Ultra can't play. That needs a re-encode, which I don't do automatically.")
    cmd = ["-i", inp, "-map", "0:v:0"]
    if info["has_audio"]:
        ac = info["astream"].get("codec_name", "")
        ch = int(info["astream"].get("channels") or 2)
        cmd += ["-map", "0:a"]
        acodec = ["-c:a", "copy"] if ac in ("aac", "ac3", "eac3", "mp3") else (["-c:a", "eac3", "-b:a", "640k"] if ch > 2 else ["-c:a", "aac", "-b:a", "256k"])
    else:
        acodec = []
    if ext_of(inp) == "mkv":
        cmd += ["-map", "0:s?"]
    run_ffmpeg(cmd + ["-c", "copy"] + acodec + ["-n", out], cfg, info["duration"], progress, cancel)
    return f"{os.path.basename(out)} ({fmt_size(os.path.getsize(out))})"


# ---- folder: concat ----
def _mk_concat(path, a, cfg):
    _need_folder(path)
    vids = _files(path, {"video"})
    auds = _files(path, {"audio"})
    items = vids if vids and not auds else auds if auds and not vids else None
    if not items:
        raise OpError("I need a folder with only videos or only audio files to join.")
    if len(items) < 2 or len(items) > 20:
        raise OpError("I can join between 2 and 20 files at once.")
    ext = "mp4" if items is vids else "mp3"
    out = unique_path(os.path.join(path, os.path.basename(path.rstrip("\\/")) + "_joined." + ext))
    j = _job(path, a, out, f"Join {len(items)} {'videos' if items is vids else 'audio files'} in name order",
             _run_concat, details=[os.path.basename(i) for i in items[:8]] + (["..."] if len(items) > 8 else []))
    j.items = items
    return j


def _run_concat(job, cfg, progress, cancel):
    items, out = job.items, job.output
    infos = [probe(i, cfg) for i in items]
    total = sum(i["duration"] for i in infos)
    video = kind_of(items[0]) == "video"
    ins, parts = [], []
    if video:
        W, H = even(infos[0]["width"]), even(infos[0]["height"])
        with_audio = all(i["has_audio"] for i in infos)
        for n, f in enumerate(items):
            ins += ["-i", f]
            parts.append(f"[{n}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v{n}]")
            if with_audio:
                parts.append(f"[{n}:a]aresample=48000,aformat=channel_layouts=stereo[a{n}]")
        feed = "".join(f"[v{n}]" + (f"[a{n}]" if with_audio else "") for n in range(len(items)))
        graph = ";".join(parts) + f";{feed}concat=n={len(items)}:v=1:a={1 if with_audio else 0}[v]" + ("[a]" if with_audio else "")
        cmd = ins + ["-filter_complex", graph, "-map", "[v]"] + (["-map", "[a]", "-c:a", "aac", "-b:a", "160k"] if with_audio else ["-an"])
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    else:
        for n, f in enumerate(items):
            ins += ["-i", f]
            parts.append(f"[{n}:a]aresample=44100,aformat=channel_layouts=stereo[a{n}]")
        graph = ";".join(parts) + ";" + "".join(f"[a{n}]" for n in range(len(items))) + f"concat=n={len(items)}:v=0:a=1[a]"
        cmd = ins + ["-filter_complex", graph, "-map", "[a]"] + _acodec("mp3")
    run_ffmpeg(cmd + ["-n", out], cfg, total, progress, cancel)
    return f"{os.path.basename(out)} ({fmt_size(os.path.getsize(out))}, {fmt_time(total)})"


# ---- images ----
def _mk_filter(path, a, cfg):
    n = a.params["name"]
    return _job(path, a, _suffixed(path, "_" + n.replace("_", "")), f"Apply '{n.replace('_', ' ')}' filter" + (f" (amount {a.params['amount']:g})" if "amount" in a.params else ""), _run_filter)


def _run_filter(job, cfg, progress, cancel):
    p = job.action.params
    im = ImageOps.exif_transpose(Image.open(job.input))
    im.load()
    alpha = im.split()[3] if im.mode in ("RGBA", "LA") else None
    rgb = im.convert("RGB")
    n, amt = p["name"], p.get("amount")
    if n == "grayscale":
        rgb = ImageOps.grayscale(rgb).convert("RGB")
    elif n == "sepia":
        g = ImageOps.grayscale(rgb)
        rgb = ImageOps.colorize(g, "#2b1a0a", "#f4e2c0", mid="#9a7b52")
    elif n == "blur":
        rgb = rgb.filter(ImageFilter.GaussianBlur(amt or 3))
    elif n == "sharpen":
        rgb = rgb.filter(ImageFilter.UnsharpMask(radius=2, percent=int(150 * (amt or 1)), threshold=2))
    elif n == "invert":
        rgb = ImageOps.invert(rgb)
    elif n == "auto_contrast":
        rgb = ImageOps.autocontrast(rgb, cutoff=1)
    elif n == "brighten":
        rgb = ImageEnhance.Brightness(rgb).enhance(amt or 1.3)
    elif n == "darken":
        rgb = ImageEnhance.Brightness(rgb).enhance(1 / max(1.01, amt or 1.4))
    elif n == "contrast":
        rgb = ImageEnhance.Contrast(rgb).enhance(amt or 1.4)
    if alpha is not None:
        rgb = rgb.convert("RGBA")
        rgb.putalpha(alpha)
    _save_image(rgb, job.output)
    return os.path.basename(job.output)


def _mk_text(path, a, cfg):
    return _job(path, a, _suffixed(path, "_caption"), f"Stamp caption \"{a.params['text']}\" ({a.params['position']})", _run_text)


def _font(px):
    for name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default(px)


def _run_text(job, cfg, progress, cancel):
    p = job.action.params
    im = ImageOps.exif_transpose(Image.open(job.input))
    im.load()
    base = im.convert("RGBA")
    d = ImageDraw.Draw(base)
    px = max(10, int(base.height * p["size"] / 100))
    f = _font(px)
    box = d.textbbox((0, 0), p["text"], font=f, stroke_width=max(1, px // 14))
    tw, th = box[2] - box[0], box[3] - box[1]
    while tw > base.width * 0.95 and px > 10:
        px -= 2
        f = _font(px)
        box = d.textbbox((0, 0), p["text"], font=f, stroke_width=max(1, px // 14))
        tw, th = box[2] - box[0], box[3] - box[1]
    x = (base.width - tw) // 2 - box[0]
    m = int(base.height * 0.04)
    y = {"top": m, "center": (base.height - th) // 2, "bottom": base.height - th - m}[p["position"]] - box[1]
    d.text((x, y), p["text"], font=f, fill="white", stroke_width=max(1, px // 14), stroke_fill="black")
    _save_image(base if ext_of(job.output) == "png" else base.convert("RGB"), job.output)
    return os.path.basename(job.output)


def _need_folder(path):
    if not path or not os.path.isdir(path):
        raise OpError("That one works on a folder. Drop a folder on me (or use the Folder... button).")


def _mk_contact(path, a, cfg):
    _need_folder(path)
    imgs = _files(path, {"image"})
    if not imgs:
        raise OpError("No images in that folder.")
    j = _job(path, a, unique_path(os.path.join(path, os.path.basename(path.rstrip("\\/")) + "_contact_sheet.jpg")),
             f"Make a contact sheet of {min(len(imgs), 100)} image(s)", _run_contact)
    j.items = imgs[:100]
    return j


def _run_contact(job, cfg, progress, cancel):
    cols, tw = 5, 240
    thumbs = []
    for f in job.items:
        try:
            im = ImageOps.exif_transpose(Image.open(f))
            im.thumbnail((tw, tw))
            thumbs.append(_flatten(im))
        except Exception:
            continue
    if not thumbs:
        raise OpError("None of those images could be opened.")
    rows = -(-len(thumbs) // cols)
    sheet = Image.new("RGB", (cols * (tw + 8) + 8, rows * (tw + 8) + 8), (236, 233, 216))
    for i, t in enumerate(thumbs):
        sheet.paste(t, (8 + (i % cols) * (tw + 8) + (tw - t.width) // 2, 8 + (i // cols) * (tw + 8) + (tw - t.height) // 2))
    sheet.save(job.output, "JPEG", quality=88)
    return f"{os.path.basename(job.output)} ({len(thumbs)} images)"


def _mk_img2pdf(path, a, cfg):
    _need_folder(path)
    imgs = _files(path, {"image"})
    if not imgs:
        raise OpError("No images in that folder.")
    if len(imgs) > 300:
        raise OpError("That's more than 300 images; use a smaller folder.")
    j = _job(path, a, unique_path(os.path.join(path, os.path.basename(path.rstrip("\\/")) + ".pdf")),
             f"Combine {len(imgs)} image(s) into one PDF, in name order", _run_img2pdf)
    j.items = imgs
    return j


def _run_img2pdf(job, cfg, progress, cancel):
    pages = []
    for f in job.items:
        pages.append(_flatten(ImageOps.exif_transpose(Image.open(f))))
    pages[0].save(job.output, "PDF", save_all=True, append_images=pages[1:], resolution=150)
    return f"{os.path.basename(job.output)} ({len(pages)} pages)"


# ---- PDF ----
def _mk_pdf_merge(path, a, cfg):
    _need_folder(path)
    pdfs = _files(path, {"pdf"})
    if len(pdfs) < 2:
        raise OpError("I need at least 2 PDFs in that folder.")
    j = _job(path, a, unique_path(os.path.join(path, os.path.basename(path.rstrip("\\/")) + "_merged.pdf")),
             f"Merge {len(pdfs)} PDFs in name order", _run_pdf_merge)
    j.items = pdfs
    return j


def _run_pdf_merge(job, cfg, progress, cancel):
    pypdf = _need_pdf()
    w = pypdf.PdfWriter()
    n = 0
    for f in job.items:
        r = pypdf.PdfReader(f)
        for pg in r.pages:
            w.add_page(pg)
            n += 1
    with open(job.output, "wb") as fh:
        w.write(fh)
    return f"{os.path.basename(job.output)} ({n} pages)"


def _page_list(spec, total):
    pages = []
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        lo, hi = int(lo), int(hi or lo)
        if lo < 1 or hi < lo or hi > total:
            raise OpError(f"That PDF has {total} page(s); '{part}' doesn't fit.")
        pages += list(range(lo, hi + 1))
    return pages


def _mk_pdf_extract(path, a, cfg):
    return _job(path, a, _suffixed(path, "_p" + a.params["pages"].replace(",", "_")), f"New PDF with pages {a.params['pages']}", _run_pdf_extract)


def _run_pdf_extract(job, cfg, progress, cancel):
    pypdf = _need_pdf()
    r = pypdf.PdfReader(job.input)
    w = pypdf.PdfWriter()
    for n in _page_list(job.action.params["pages"], len(r.pages)):
        w.add_page(r.pages[n - 1])
    with open(job.output, "wb") as fh:
        w.write(fh)
    return os.path.basename(job.output)


def _mk_pdf_split(path, a, cfg):
    out = unique_path(os.path.splitext(path)[0] + "_pages")
    return _job(path, a, out, "Split into one PDF per page (new folder)", _run_pdf_split)


def _run_pdf_split(job, cfg, progress, cancel):
    pypdf = _need_pdf()
    r = pypdf.PdfReader(job.input)
    if len(r.pages) > 500:
        raise OpError("That PDF has more than 500 pages; extract a range instead.")
    os.makedirs(job.output)
    for i, pg in enumerate(r.pages, 1):
        w = pypdf.PdfWriter()
        w.add_page(pg)
        with open(os.path.join(job.output, f"page_{i:03d}.pdf"), "wb") as fh:
            w.write(fh)
    return f"{len(r.pages)} pages in {job.output}"


def _mk_pdf_text(path, a, cfg):
    return _job(path, a, unique_path(os.path.splitext(path)[0] + ".txt"), "Extract the text into a .txt", _run_pdf_text)


def _run_pdf_text(job, cfg, progress, cancel):
    pypdf = _need_pdf()
    r = pypdf.PdfReader(job.input)
    text = "\n\n".join((pg.extract_text() or "") for pg in r.pages)
    if not text.strip():
        raise OpError("No text found (it may be a scanned image, which needs OCR; I don't have that).")
    with open(job.output, "w", encoding="utf-8") as fh:
        fh.write(text)
    return f"{os.path.basename(job.output)} ({len(text)} characters)"


def _run_pdf_info(job, cfg, progress, cancel):
    pypdf = _need_pdf()
    r = pypdf.PdfReader(job.input)
    md = r.metadata or {}
    lines = [os.path.basename(job.input), f"{len(r.pages)} page(s), {fmt_size(os.path.getsize(job.input))}"]
    pg = r.pages[0]
    lines.append(f"page size {float(pg.mediabox.width):.0f}x{float(pg.mediabox.height):.0f} pt")
    for k in ("/Title", "/Author", "/Creator"):
        if md.get(k):
            lines.append(f"{k[1:]}: {str(md[k])[:80]}")
    lines.append("encrypted" if r.is_encrypted else "not encrypted")
    return "\n".join(lines)


# ---- files ----
def _mk_zip(path, a, cfg):
    _need_folder(path)
    return _job(path, a, unique_path(path.rstrip("\\/") + ".zip"), "Zip the folder (original stays)", _run_zip)


def _run_zip(job, cfg, progress, cancel):
    files = _files(job.input, None, True, True)
    with zipfile.ZipFile(job.output, "w", zipfile.ZIP_DEFLATED) as z:
        for i, f in enumerate(files):
            z.write(f, os.path.relpath(f, os.path.dirname(job.input.rstrip("\\/"))))
            progress(i / max(1, len(files)))
    return f"{os.path.basename(job.output)} ({len(files)} files, {fmt_size(os.path.getsize(job.output))})"


def _mk_unzip(path, a, cfg):
    return _job(path, a, unique_path(os.path.splitext(path)[0]), "Extract into a new folder (nothing overwritten)", _run_unzip)


def _run_unzip(job, cfg, progress, cancel):
    try:
        z = zipfile.ZipFile(job.input)
    except zipfile.BadZipFile:
        raise OpError("That doesn't look like a valid zip file.")
    infos = z.infolist()
    if len(infos) > 20000 or sum(i.file_size for i in infos) > 10 * 1024 ** 3:
        raise OpError("That archive is unusually big (over 20,000 files or 10 GB); I won't unpack it.")
    root = os.path.realpath(job.output)
    os.makedirs(root)
    for i in infos:
        dest = os.path.realpath(os.path.join(root, i.filename))
        if not (dest == root or dest.startswith(root + os.sep)):
            shutil.rmtree(root, ignore_errors=True)
            raise OpError("That zip tries to write outside its folder; I refused to unpack it.")
    z.extractall(root)
    return f"{len(infos)} entries into {job.output}"


_BADCHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _rename_target(name, mode, p, idx, total, mtime):
    stem, ext = os.path.splitext(name)
    t, w = p.get("text", ""), p.get("with", "")
    if mode == "lower":
        stem, ext = stem.lower(), ext.lower()
    elif mode == "upper":
        stem = stem.upper()
    elif mode == "title":
        stem = stem.title()
    elif mode == "spaces_to_underscores":
        stem = stem.replace(" ", "_")
    elif mode == "underscores_to_spaces":
        stem = re.sub(r"[_.]+", " ", stem).strip()
    elif mode == "clean":
        stem = re.sub(r"[._]+", " ", stem)
        stem = re.sub(r"\s*[\[(]?(720p|1080p|2160p|4k|x264|x265|h264|hevc|bluray|brrip|webrip|web-dl|hdrip|dvdrip|aac|ac3)[\])]?", "", stem, flags=re.I)
        stem = re.sub(r"\s+", " ", stem).strip(" -")
    elif mode == "prefix":
        stem = t + stem
    elif mode == "suffix":
        stem = stem + t
    elif mode == "replace":
        stem = stem.replace(t, w)
    elif mode == "number":
        stem = f"{t or stem}_{idx:0{max(3, len(str(total)))}d}" if t or True else stem
    elif mode == "date_prefix":
        stem = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d") + " " + stem
    stem = _BADCHARS.sub("", stem).strip().rstrip(".")
    return (stem + ext) if stem else name


def _mk_rename(path, a, cfg):
    _need_folder(path)
    files = _files(path)
    if not files:
        raise OpError("That folder has no files.")
    if len(files) > 2000:
        raise OpError("That's more than 2000 files; do a smaller folder.")
    p = a.params
    plan, taken = [], {os.path.normcase(f) for f in files}
    skipped = 0
    for i, f in enumerate(files, 1):
        new = _rename_target(os.path.basename(f), p["mode"], p, i, len(files), os.path.getmtime(f))
        dst = os.path.join(os.path.dirname(f), new)
        if new == os.path.basename(f):
            continue
        if os.path.normcase(dst) in taken and os.path.normcase(dst) != os.path.normcase(f):
            skipped += 1                       # would clash with another file: never overwrite
            continue
        taken.discard(os.path.normcase(f))
        taken.add(os.path.normcase(dst))
        plan.append((f, dst))
    if not plan:
        raise OpError("Nothing would change with that rule." + (f" ({skipped} would clash with existing names.)" if skipped else ""))
    j = _job(path, a, None, f"Rename {len(plan)} file(s): {p['mode'].replace('_', ' ')}" + (f" '{p['text']}'" if p.get("text") else ""),
             _run_moves, details=["dry-run preview: nothing is renamed until you confirm"] + ([f"{skipped} file(s) skipped: the new name would clash"] if skipped else []),
             moves=plan)
    return j


def _safe_move(src, dst):
    if os.path.normcase(src) == os.path.normcase(dst) and src != dst:   # case-only rename on Windows
        tmp = src + ".dhtmp"
        os.rename(src, tmp)
        os.rename(tmp, dst)
        return
    if os.path.exists(dst):
        raise OpError(f"{os.path.basename(dst)} already exists; I won't overwrite it.")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    size = os.path.getsize(src)
    shutil.move(src, dst)
    if os.path.getsize(dst) != size:
        raise OpError("A move didn't check out; stopped.")


def _run_moves(job, cfg, progress, cancel):
    done = 0
    errs = []
    for i, (s, d) in enumerate(job.moves):
        try:
            if library.in_library(s, cfg):
                library.check_not_playing(s)
            _safe_move(s, d)
            done += 1
        except OpError as e:
            errs.append(str(e))
        progress(i / len(job.moves))
    msg = f"Done: {done} of {len(job.moves)} file(s) moved/renamed."
    return msg + (("\n" + "\n".join(errs[:4])) if errs else "")


def _hash_file(path, algo="sha1", partial=None):
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        if partial:
            h.update(f.read(partial))
        else:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    return h.hexdigest()


def _dupe_groups(folder, recursive):
    by_size = {}
    for f in _files(folder, None, recursive):
        try:
            sz = os.path.getsize(f)
        except OSError:
            continue
        if sz > 0:
            by_size.setdefault(sz, []).append(f)
    groups = []
    for sz, fs in by_size.items():
        if len(fs) < 2:
            continue
        by_part = {}
        for f in fs:
            by_part.setdefault(_hash_file(f, "sha1", 65536), []).append(f)
        for fs2 in by_part.values():
            if len(fs2) < 2:
                continue
            by_full = {}
            for f in fs2:
                by_full.setdefault(_hash_file(f, "sha1"), []).append(f)
            groups += [sorted(g, key=lambda x: (os.path.getmtime(x), x)) for g in by_full.values() if len(g) > 1]
    return groups


def _run_find_dupes(job, cfg, progress, cancel):
    groups = _dupe_groups(job.input, job.action.params.get("recursive", False))
    if not groups:
        return "No duplicate files found."
    wasted = sum(os.path.getsize(g[0]) * (len(g) - 1) for g in groups)
    lines = [f"{len(groups)} group(s) of identical files, {fmt_size(wasted)} wasted:"]
    for g in groups[:8]:
        lines.append("  " + " = ".join(os.path.basename(x) for x in g[:4]) + (" ..." if len(g) > 4 else ""))
    if len(groups) > 8:
        lines.append(f"  ...and {len(groups) - 8} more group(s)")
    lines.append("Say 'move the duplicates aside' to put the extra copies in a _duplicates folder.")
    return "\n".join(lines)


def _mk_move_dupes(path, a, cfg):
    _need_folder(path)
    groups = _dupe_groups(path, a.params.get("recursive", False))
    if not groups:
        raise OpError("No duplicate files found.")
    dd = os.path.join(path, "_duplicates")
    plan = []
    for g in groups:
        for extra in g[1:]:
            if os.path.dirname(extra).startswith(dd):
                continue
            plan.append((extra, unique_path(os.path.join(dd, os.path.basename(extra)))))
    if not plan:
        raise OpError("The only duplicates are already in _duplicates.")
    wasted = sum(os.path.getsize(s) for s, _ in plan)
    return _job(path, a, None, f"Move {len(plan)} extra copy/copies ({fmt_size(wasted)}) into _duplicates (first copy of each stays; nothing deleted)",
                _run_moves, details=["dry-run preview: nothing moves until you confirm"], moves=plan)


TYPE_DIRS = {"Images": {"png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "heic", "svg"},
             "Videos": {"mp4", "mkv", "mov", "avi", "webm", "wmv", "flv", "m4v", "mpg", "mpeg"},
             "Audio": {"mp3", "wav", "flac", "ogg", "m4a", "aac", "opus", "wma"},
             "Documents": {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "csv", "rtf", "odt"},
             "Archives": {"zip", "rar", "7z", "tar", "gz"},
             "Installers": {"exe", "msi", "iso", "apk", "dmg"}}


def _mk_organize(path, a, cfg):
    _need_folder(path)
    by = a.params.get("by", "type")
    plan = []
    for f in _files(path):
        if by == "type":
            e = ext_of(f)
            sub = next((k for k, v in TYPE_DIRS.items() if e in v), "Other")
        else:
            sub = datetime.datetime.fromtimestamp(os.path.getmtime(f)).strftime("%Y-%m")
        plan.append((f, unique_path(os.path.join(path, sub, os.path.basename(f)))))
    if not plan:
        raise OpError("That folder has no loose files to sort.")
    return _job(path, a, None, f"Sort {len(plan)} loose file(s) into subfolders by {by}", _run_moves,
                details=["dry-run preview: nothing moves until you confirm", "subfolders are not touched"], moves=plan)


def _run_largest(job, cfg, progress, cancel):
    sizes, tops, n = [], {}, 0
    t0 = time.time()
    for root, dirs, fs in os.walk(job.input):
        for f in fs:
            p = os.path.join(root, f)
            try:
                s = os.path.getsize(p)
            except OSError:
                continue
            sizes.append((s, p))
            top = os.path.relpath(p, job.input).split(os.sep)[0]
            tops[top] = tops.get(top, 0) + s
            n += 1
        if n > 200000 or time.time() - t0 > 20:
            break
    sizes.sort(reverse=True)
    lines = [f"{n} files scanned, {fmt_size(sum(tops.values()))} total. Biggest files:"]
    lines += [f"  {fmt_size(s):>9}  {os.path.relpath(p, job.input)}" for s, p in sizes[:10]]
    big = sorted(((v, k) for k, v in tops.items() if os.path.isdir(os.path.join(job.input, k))), reverse=True)[:6]
    if big:
        lines.append("Biggest folders:")
        lines += [f"  {fmt_size(v):>9}  {k}" for v, k in big]
    return "\n".join(lines)


def _run_find_files(job, cfg, progress, cancel):
    p = job.action.params
    name = p.get("name", "").lower()
    ext = p.get("ext", "").lower().lstrip(".")
    cutoff = time.time() - p["newer_days"] * 86400 if "newer_days" in p else None
    hits = []
    for f in _files(job.input, None, True):
        if name and name not in os.path.basename(f).lower():
            continue
        if ext and ext_of(f) != ext:
            continue
        try:
            st = os.stat(f)
        except OSError:
            continue
        if "min_mb" in p and st.st_size < p["min_mb"] * 1048576:
            continue
        if cutoff and st.st_mtime < cutoff:
            continue
        hits.append((st.st_mtime, st.st_size, f))
    if not hits:
        return "Nothing matched."
    hits.sort(reverse=True)
    lines = [f"{len(hits)} match(es), newest first:"]
    lines += [f"  {fmt_size(s):>9}  {os.path.relpath(f, job.input)}" for _, s, f in hits[:15]]
    if len(hits) > 15:
        lines.append(f"  ...and {len(hits) - 15} more")
    return "\n".join(lines)


def _run_hash(job, cfg, progress, cancel):
    algo = job.action.params.get("algo", "sha256")
    return f"{algo.upper()} of {os.path.basename(job.input)}:\n{_hash_file(job.input, algo)}"


# ---- read-only PC helper ----
def _sh(args, timeout=30):
    try:
        rc, out, err = run_capture(args, {}, timeout=timeout, low_priority=False)
        return rc, out, err
    except (OSError, subprocess.TimeoutExpired):
        return 1, "", ""


def _mem():
    if IS_WIN:
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong), ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                        ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("tx", ctypes.c_ulonglong), ("ax", ctypes.c_ulonglong),
                        ("ae", ctypes.c_ulonglong)]
        m = MS()
        m.l = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return m.tp, m.ap
    d = {}
    with open("/proc/meminfo") as f:
        for ln in f:
            k, _, v = ln.partition(":")
            d[k] = int(v.split()[0]) * 1024
    return d["MemTotal"], d.get("MemAvailable", d["MemFree"])


def _uptime():
    if IS_WIN:
        import ctypes
        k = ctypes.windll.kernel32
        k.GetTickCount64.restype = ctypes.c_ulonglong
        return k.GetTickCount64() / 1000
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def _cpu_load():
    try:
        if IS_WIN:
            import ctypes
            from ctypes import wintypes

            def t():
                i, k, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
                ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
                v = lambda x: (x.dwHighDateTime << 32) | x.dwLowDateTime
                return v(i), v(k) + v(u)
            i1, t1 = t(); time.sleep(0.4); i2, t2 = t()
            return 100.0 * (1 - (i2 - i1) / max(1, t2 - t1))

        def rd():
            with open("/proc/stat") as f:
                v = [int(x) for x in f.readline().split()[1:]]
            return v[3] + v[4], sum(v)
        i1, t1 = rd(); time.sleep(0.4); i2, t2 = rd()
        return 100.0 * (1 - (i2 - i1) / max(1, t2 - t1))
    except Exception:
        return None


def _drives():
    if IS_WIN:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        out = []
        for i in range(26):
            if mask & (1 << i):
                root = f"{chr(65 + i)}:\\"
                if ctypes.windll.kernel32.GetDriveTypeW(root) in (2, 3):   # removable/fixed; skip network (can hang)
                    out.append(root)
        return out
    return ["/"]


def _run_pc_status(job, cfg, progress, cancel):
    from . import monitor
    return monitor.report("status")


def _nvsmi():
    for c in (shutil.which("nvidia-smi"), r"C:\Windows\System32\nvidia-smi.exe", r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
        if c and os.path.isfile(c):
            return c
    return None


def parse_nvsmi(out):
    lines = []
    for ln in out.strip().splitlines():
        p = [x.strip() for x in ln.split(",")]
        if len(p) >= 6:
            lines.append(f"GPU {p[0]}: {p[1]}\u00b0C, {p[2]}% load, VRAM {p[3]}/{p[4]} MB, {p[5]} W")
    return lines


def _run_temps(job, cfg, progress, cancel):
    from . import monitor
    return monitor.report("temps")


def kp_parse(out):
    cnt, times = 0, []
    for ln in out.splitlines():
        ln = ln.strip()
        if ln.startswith("COUNT="):
            cnt = int(ln[6:] or 0)
        elif re.match(r"\d{4}-\d{2}-\d{2}T", ln):
            times.append(ln.replace("T", " "))
    return cnt, times


def _run_kernel_power(job, cfg, progress, cancel):
    days = int(job.action.params.get("days", 30))
    if not IS_WIN:
        return "Kernel-Power events are in the Windows System log, so this only works on Windows."
    ps = ("$ErrorActionPreference='SilentlyContinue';$s=(Get-Date).AddDays(-%d);"
          "$e=Get-WinEvent -FilterHashtable @{LogName='System';ProviderName='Microsoft-Windows-Kernel-Power';Id=41;StartTime=$s};"
          "if($e){'COUNT='+@($e).Count;$e|Select-Object -First 5|ForEach-Object{$_.TimeCreated.ToString('s')}}else{'COUNT=0'}" % days)
    rc, out, err = _sh(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], 90)
    if rc != 0 and "COUNT=" not in out:
        raise OpError("Couldn't read the System event log (PowerShell failed).")
    cnt, times = kp_parse(out)
    msg = f"Kernel-Power 41 (unexpected shutdown/restart): {cnt} in the last {days} day(s)."
    if times:
        msg += "\nMost recent: " + ", ".join(times)
    return msg


def _run_temp_files(job, cfg, progress, cancel):
    dirs = {tempfile.gettempdir()}
    if IS_WIN:
        dirs.add(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Temp"))
    lines, t0 = [], time.time()
    for d in sorted(dirs):
        total = n = 0
        for root, _, fs in os.walk(d):
            for f in fs:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                    n += 1
                except OSError:
                    pass
            if n > 100000 or time.time() - t0 > 12:
                break
        lines.append(f"{d}: {fmt_size(total)} in {n} files" + (" (partial count)" if time.time() - t0 > 12 else ""))
    lines.append("I never delete anything. To clear them use Windows Settings > Storage > Temporary files.")
    return "\n".join(lines)


def _run_top_processes(job, cfg, progress, cancel):
    from . import monitor
    return monitor.report("processes", "both")


def _run_net_check(job, cfg, progress, cancel):
    from . import monitor
    return monitor.report("network")


def _run_pc_health(job, cfg, progress, cancel):
    from . import monitor
    p = job.action.params
    return monitor.report(p.get("what", "all"), p.get("sort", "both"))


# ---- quick utils ----
_ALLOWED = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod,
            ast.FloorDiv, ast.USub, ast.UAdd)


def safe_eval(expr):
    e = expr.replace("^", "**")
    e = re.sub(r"(\d+(?:\.\d+)?)\s*%\s*of\s*", r"(\1/100)*", e)
    e = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", e)
    tree = ast.parse(e.strip(), mode="eval")

    def ev(n):
        if not isinstance(n, _ALLOWED):
            raise OpError("I only do simple arithmetic.")
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant):
            if not isinstance(n.value, (int, float)):
                raise OpError("I only do simple arithmetic.")
            return n.value
        if isinstance(n, ast.UnaryOp):
            v = ev(n.operand)
            return -v if isinstance(n.op, ast.USub) else v
        l, r = ev(n.left), ev(n.right)
        if isinstance(n.op, ast.Pow):
            if abs(r) > 100 or abs(l) > 1e6:
                raise OpError("That power is too big for me.")
            return l ** r
        if isinstance(n.op, ast.Add):
            return l + r
        if isinstance(n.op, ast.Sub):
            return l - r
        if isinstance(n.op, ast.Mult):
            return l * r
        if r == 0:
            raise OpError("Can't divide by zero.")
        return l / r if isinstance(n.op, ast.Div) else l % r if isinstance(n.op, ast.Mod) else l // r
    try:
        return ev(tree)
    except (SyntaxError, RecursionError):
        raise OpError("I couldn't read that as arithmetic.")


def _run_calc(job, cfg, progress, cancel):
    v = safe_eval(job.action.params["expr"])
    return f"{job.action.params['expr'].strip()} = {v:,.10g}"


UNITS = {  # name -> (group, factor to base)
    **{k: ("len", v) for k, v in {"mm": 0.001, "cm": 0.01, "m": 1, "km": 1000, "in": 0.0254, "inch": 0.0254, "inches": 0.0254, "ft": 0.3048,
                                  "feet": 0.3048, "foot": 0.3048, "yd": 0.9144, "mi": 1609.344, "mile": 1609.344, "miles": 1609.344}.items()},
    **{k: ("mass", v) for k, v in {"mg": 1e-6, "g": 0.001, "kg": 1, "oz": 0.0283495, "lb": 0.453592, "lbs": 0.453592, "pound": 0.453592, "pounds": 0.453592}.items()},
    **{k: ("data", v) for k, v in {"b": 1, "kb": 1024, "mb": 1024 ** 2, "gb": 1024 ** 3, "tb": 1024 ** 4}.items()},
    **{k: ("time", v) for k, v in {"sec": 1, "min": 60, "mins": 60, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600, "day": 86400, "days": 86400}.items()},
    **{k: ("vol", v) for k, v in {"ml": 0.001, "l": 1, "liter": 1, "litre": 1, "gal": 3.78541, "gallon": 3.78541, "cup": 0.236588}.items()},
    **{k: ("temp", 0) for k in ("c", "f", "k", "\u00b0c", "\u00b0f", "celsius", "fahrenheit", "kelvin")},
}


def convert_units(v, a, b):
    a, b = a.lower(), b.lower()
    if a not in UNITS or b not in UNITS or UNITS[a][0] != UNITS[b][0]:
        raise OpError(f"I can't convert {a} to {b}.")
    g = UNITS[a][0]
    if g == "temp":
        ca = {"c": "c", "\u00b0c": "c", "celsius": "c", "f": "f", "\u00b0f": "f", "fahrenheit": "f", "k": "k", "kelvin": "k"}
        a2, b2 = ca[a], ca[b]
        c = v if a2 == "c" else (v - 32) * 5 / 9 if a2 == "f" else v - 273.15
        return c if b2 == "c" else c * 9 / 5 + 32 if b2 == "f" else c + 273.15
    return v * UNITS[a][1] / UNITS[b][1]


def _run_units(job, cfg, progress, cancel):
    p = job.action.params
    r = convert_units(p["value"], p["from"], p["to"])
    return f"{p['value']:g} {p['from']} = {r:,.6g} {p['to']}"


def _run_timer(job, cfg, progress, cancel):
    from . import reminders
    p = job.action.params
    reminders.add(p.get("label", "Time's up!"), time.time() + p["seconds"], kind="timer")
    s = int(p["seconds"])
    return f"Timer set for {fmt_time(s) if s >= 60 else str(s) + ' s'}" + (f" ({p['label']})" if "label" in p else "") + ". I'll show a bubble when it's done (no sound), even if I'm restarted."


def _run_clock(job, cfg, progress, cancel):
    now = datetime.datetime.now()
    msg = now.strftime("It's %I:%M %p on %A, %B %d, %Y.").replace(" 0", " ")
    if job.action.params.get("until"):
        try:
            d = datetime.date.fromisoformat(job.action.params["until"])
        except ValueError:
            raise OpError("That date doesn't look right (use YYYY-MM-DD).")
        n = (d - now.date()).days
        msg += f"\n{abs(n)} day(s) {'until' if n >= 0 else 'since'} {d.isoformat()}."
    return msg


def _run_random(job, cfg, progress, cancel):
    p = job.action.params
    k = p["kind"]
    if k == "coin":
        return "Heads." if secrets.randbelow(2) else "Tails."
    if k == "dice":
        sides = int(p.get("a") or 6)
        if not 2 <= sides <= 1000:
            raise OpError("Dice need 2 to 1000 sides.")
        return f"d{sides}: {secrets.randbelow(sides) + 1}"
    if k == "number":
        lo, hi = int(p.get("a") if p.get("a") is not None else 1), int(p.get("b") if p.get("b") is not None else 100)
        if hi < lo:
            lo, hi = hi, lo
        return f"{lo}-{hi}: {lo + secrets.randbelow(hi - lo + 1)}"
    if k == "uuid":
        return str(uuid.uuid4())
    n = int(p.get("a") or 16)
    if not 8 <= n <= 64:
        raise OpError("Passwords can be 8 to 64 characters.")
    alpha = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%&*?"
    return "".join(secrets.choice(alpha) for _ in range(n)) + "\n(Generated locally; copy it now, I don't store it.)"


def _mk_simple(label_fn):
    return lambda path, a, cfg: _job(path, a, None, label_fn(a), _RUNNERS[a.op])


_RUNNERS = {"pdf_info": _run_pdf_info, "find_duplicates": _run_find_dupes, "largest_files": _run_largest, "find_files": _run_find_files,
            "file_hash": _run_hash, "pc_status": _run_pc_status, "pc_temps": _run_temps, "kernel_power": _run_kernel_power,
            "temp_files": _run_temp_files, "top_processes": _run_top_processes, "net_check": _run_net_check, "pc_health": _run_pc_health, "calc": _run_calc,
            "units": _run_units, "timer": _run_timer, "clock": _run_clock, "random": _run_random}
_LBL = {"pdf_info": "Read the PDF's properties", "find_duplicates": "Scan for duplicate files (read-only)",
        "largest_files": "Find the biggest files and folders (read-only)", "find_files": "Search the folder (read-only)",
        "file_hash": "Compute a checksum", "pc_status": "Check CPU, RAM, uptime and disks", "pc_temps": "Read GPU/CPU temperatures",
        "kernel_power": "Count Kernel-Power 41 events in the System log (read-only)", "temp_files": "Measure the Temp folders (read-only)",
        "top_processes": "List what's using the most memory", "net_check": "Check the internet connection",
        "pc_health": "Check how the PC is doing (read-only)",
        "calc": "Calculate", "units": "Convert units", "timer": "Set a timer", "clock": "Check the time/date", "random": "Pick something random"}
_MAKERS = {
    "shorts": _mk_shorts, "frame": _mk_frame, "mute": _mk_mute, "concat": _mk_concat, "strip_metadata": _mk_strip,
    "remux_chromecast": _mk_cast, "image_filter": _mk_filter, "add_text": _mk_text, "contact_sheet": _mk_contact,
    "images_to_pdf": _mk_img2pdf, "pdf_merge": _mk_pdf_merge, "pdf_extract": _mk_pdf_extract, "pdf_split": _mk_pdf_split,
    "pdf_text": _mk_pdf_text, "zip_folder": _mk_zip, "unzip": _mk_unzip, "bulk_rename": _mk_rename,
    "move_duplicates": _mk_move_dupes, "organize_files": _mk_organize,
    "volume": _audio_filter_job(lambda a: f"_vol{a.params['factor']:g}x".replace(".", "p"), lambda a: f"Change volume to {a.params['factor']:g}x"),
    "normalize": _audio_filter_job(lambda a: "_norm", lambda a: "Normalize loudness (-16 LUFS)"),
    "trim_silence": _audio_filter_job(lambda a: "_nosilence", lambda a: "Trim silence from the start and long gaps"),
}
for _op, _lbl in _LBL.items():
    _MAKERS[_op] = _mk_simple(lambda a, _l=_lbl: _l)
