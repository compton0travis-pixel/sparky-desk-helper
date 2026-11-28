"""Media Librarian jobs (safe-local ones). Hard rules, enforced in code:
- never delete: replaced files move to the mirrored replaced-originals folder and are logged
- write to a temp name, verify, then swap
- skip files Jellyfin says are playing (if the key is set; the preview warns when it isn't)
- protected folders are never touched; nothing here runs unless you confirm the preview."""
import datetime
import os
import re
import shutil
from collections import Counter

from . import jellyfin
from .media import (OpError, ext_of, fmt_size, fmt_time, probe, run_ffmpeg, stream_duration, unique_path)
from .ops import MOVING_OPS
from .runner import Job, bars_union, detect_crops

SIDECARS = {"srt", "ass", "sub", "idx", "ssa", "nfo"}


def _lib(cfg):
    return cfg.get("library", {})


# ---------- replaced-originals folder (config: library.death_row) ----------
def death_row_dest(src, root):
    drive, rest = os.path.splitdrive(os.path.abspath(src))
    rest = rest.lstrip("\\/")
    if not rest:
        raise OpError("Can't mirror that path into the replaced-originals folder.")
    if drive and ":" not in drive:   # UNC share
        rest = os.path.join(drive.strip("\\/").replace("\\", "_").replace("/", "_"), rest)
    return os.path.join(root, rest)


def move_to_death_row(src, cfg, reason):
    root = _lib(cfg).get("death_row")
    if not root:
        raise OpError("No replaced-originals folder is set. Add library.death_row in config.json, then try again.")
    dst = unique_path(death_row_dest(src, root))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    size = os.path.getsize(src)
    shutil.move(src, dst)
    if not os.path.isfile(dst) or os.path.getsize(dst) != size:
        raise OpError(f"Moving {os.path.basename(src)} to the replaced-originals folder didn't check out; stopping.")
    stamp = datetime.datetime.now().isoformat(timespec="seconds")
    with open(os.path.join(root, "_move-log.txt"), "a", encoding="utf-8") as f:
        f.write(f"{stamp} {src} -> {dst} ({reason})\n")
    return dst


def check_not_protected(path, cfg):
    parts = [p.lower() for p in re.split(r"[\\/]+", os.path.abspath(path))]
    for prot in _lib(cfg).get("protected", []):
        if prot.lower() in parts:
            raise OpError(f"'{prot}' is on the do-not-touch list; I won't change files there.")


def in_library(path, cfg):
    """True when the path is under the configured films folder (where Jellyfin may be streaming)."""
    root = os.path.normcase(os.path.abspath(_lib(cfg).get("films_dir", "") or "\0"))
    return os.path.normcase(os.path.abspath(path)).startswith(root)


def check_not_playing(path):
    """Raises if the file is playing or if playback can't be checked while a key is configured."""
    pl = jellyfin.is_playing(path)   # raises OpError if configured but unreachable
    if pl:
        raise OpError(f"{os.path.basename(path)} is playing right now; skipped.")


def _playing_note():
    return [] if jellyfin.configured() else ["Heads-up: Jellyfin key not set, so I can't check whether this is playing. Make sure nothing is."]


# ---------- verification ----------
def verify_swap(orig_info, new_path, cfg):
    """Duration within 2 s of original; video/audio stream durations within 0.5 s."""
    if not os.path.isfile(new_path) or os.path.getsize(new_path) < 1024:
        raise OpError("The new file is missing or tiny; keeping your original.")
    new = probe(new_path, cfg)
    if abs(new["duration"] - orig_info["duration"]) > 2.0:
        raise OpError(f"The new file's length ({fmt_time(new['duration'])}) differs from the original ({fmt_time(orig_info['duration'])}); keeping your original.")
    vd, ad = stream_duration(new["vstream"] or {}), stream_duration(new["astream"] or {})
    if vd and ad and abs(vd - ad) > 0.5:
        raise OpError("Video and audio lengths in the new file don't match; keeping your original.")
    if orig_info["has_audio"] and not new["has_audio"]:
        raise OpError("The new file lost its audio; keeping your original.")
    return new


def swap_in(orig, new_tmp, final, cfg, reason):
    """original -> replaced-originals folder (logged), then new -> final name. Restores the original on failure."""
    check_not_playing(orig)
    dr = move_to_death_row(orig, cfg, reason)
    try:
        if os.path.exists(final):
            raise OpError(f"{os.path.basename(final)} already exists; nothing was replaced.")
        os.replace(new_tmp, final)
    except Exception:
        shutil.move(dr, orig)
        raise
    return dr


# ---------- job factory ----------
def make_job(path, action, cfg):
    op = action.op
    if path:
        check_not_protected(path, cfg)
    if op == "drive_space":
        return Job(None, action, None, "Check free space on the library drives", runner=_run_drive_space)
    if op == "jf_refresh":
        return Job(None, action, None, "Ask Jellyfin to rescan the library (beta)", runner=_run_jf_refresh,
                   details=[] if jellyfin.configured() else ["Jellyfin isn't set up yet; I'll ask for the address and key."])
    if op in ("probe", "detect_bars", "verify_upscale"):
        label = {"probe": "Check this file (read-only)", "detect_bars": "Look for black bars (read-only)",
                 "verify_upscale": "Verify this upscale (read-only)"}[op]
        return Job(path, action, None, label, runner={"probe": _run_probe, "detect_bars": _run_detect, "verify_upscale": _run_verify}[op])
    if op in ("fix_audio_compat", "fix_aspect"):
        stem = os.path.splitext(path)[0]
        tmp = stem + ".fix.mkv"
        final = stem + ".mkv"
        what = ("Fix audio for Chromecast: re-encode Opus/DTS audio, keep video as-is" if op == "fix_audio_compat"
                else f"Fix display aspect to {action.params['ratio']} (no re-encode)")
        root = (_lib(cfg).get("death_row") or "").strip()
        if not root:
            raise OpError("No replaced-originals folder is set. Add library.death_row in config.json (a folder for originals after a fix), then try again.")
        return Job(path, action, final, what + " (replaces the original)",
                   details=[f"works on a temp file first ({os.path.basename(tmp)}), checks length, then swaps",
                            "original goes to the replaced-originals folder (not deleted) and is logged"] + _playing_note(),
                   runner=_run_fix, moves=[(path, death_row_dest(path, root))])
    if op == "organize_films":
        return _organize_job(path, action, cfg)
    raise OpError(f"Unknown library op {op}")


# ---------- probe ----------
def classify(h):
    return "SD" if h < 720 else ("4K" if h >= 2160 else "HD")


def probe_report(path, cfg):
    info = probe(path, cfg)
    v, a = info["vstream"], info["astream"]
    lines, flags = [], []
    if v:
        h = info["height"]
        lines.append(f"{info['width']}x{h} ({classify(h)}), {v.get('codec_name')}, {fmt_time(info['duration'])}")
        if v.get("codec_name") == "av1":
            flags.append("AV1 video (Chromecast Ultra can't decode it; Jellyfin will transcode)")
        sar = v.get("sample_aspect_ratio")
        if sar == "1:1" and info["width"] == 720 and info["height"] in (480, 576):
            flags.append("SAR 1:1 on a DVD-size picture (may look squished; try 'fix aspect 16:9')")
        m = re.match(r"(\d+)/(\d+)", v.get("r_frame_rate", "") or "")
        if m and int(m.group(2)) and int(m.group(1)) / int(m.group(2)) > 240:
            flags.append(f"broken timestamps (frame rate {v.get('r_frame_rate')})")
    if a:
        lines.append(f"audio: {a.get('codec_name')}, {a.get('channels', '?')} ch")
        if a.get("codec_name") in ("opus",):
            flags.append("Opus audio (no sound on Chromecast Ultra; try 'fix audio for chromecast')")
        if (a.get("codec_name") or "").startswith("dts"):
            flags.append("DTS audio (try 'fix audio for chromecast')")
    vd, ad = stream_duration(v or {}), stream_duration(a or {})
    if vd and ad and abs(vd - ad) > 1:
        flags.append(f"video and audio lengths differ by {abs(vd - ad):.1f}s")
    return info, lines, flags


def _run_probe(job, cfg, progress, cancel):
    info, lines, flags = probe_report(job.input, cfg)
    out = [os.path.basename(job.input)] + lines
    out += ["Flags: " + "; ".join(flags)] if flags else ["No problems spotted."]
    return "\n".join(out)


# ---------- fixes (verify, then swap) ----------
def _run_fix(job, cfg, progress, cancel):
    inp, a = job.input, job.action
    check_not_protected(inp, cfg)
    check_not_playing(inp)
    info = probe(inp, cfg)
    stem = os.path.splitext(inp)[0]
    tmp = stem + ".fix.mkv"
    final = stem + ".mkv"
    if os.path.exists(tmp):
        raise OpError(f"{os.path.basename(tmp)} is already there from an earlier run; I won't overwrite it. Move it away and retry.")
    if final != inp and os.path.exists(final):
        raise OpError(f"{os.path.basename(final)} already exists next to it; nothing changed.")
    if a.op == "fix_audio_compat":
        ac = (info["astream"] or {}).get("codec_name", "")
        if not info["has_audio"]:
            raise OpError("No audio track to fix.")
        if ac not in ("opus",) and not ac.startswith("dts"):
            return f"{os.path.basename(inp)} already has {ac} audio; nothing to fix."
        ch = int((info["astream"] or {}).get("channels") or 2)
        acodec = ["-c:a", "eac3", "-b:a", "640k"] if ch > 2 else ["-c:a", "aac", "-b:a", "256k"]
        args = ["-i", inp, "-map", "0:v:0", "-map", "0:a", "-map", "0:s?", "-c", "copy"] + acodec + ["-f", "matroska", "-y", tmp]
        reason = "chromecast audio fix"
    else:
        args = ["-i", inp, "-map", "0", "-c", "copy", "-aspect", a.params["ratio"], "-f", "matroska", "-y", tmp]
        reason = f"aspect fix {a.params['ratio']}"
    try:
        run_ffmpeg(args, cfg, info["duration"], progress, cancel)
        verify_swap(info, tmp, cfg)
        dr = swap_in(inp, tmp, final, cfg, reason)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)     # only our own temp file
    return f"Fixed: {os.path.basename(final)}. Original moved to {dr}"


# ---------- detect bars ----------
def _run_detect(job, cfg, progress, cancel):
    info = probe(job.input, cfg)
    crops = detect_crops(job.input, info, cfg)
    if not crops:
        return "Couldn't detect anything (video too short or fully dark)."
    w, h = info["width"], info["height"]
    commons = [Counter(s).most_common(1)[0][0] for s in crops]
    consistent = len(set(commons)) == 1
    lines = [f"Source {w}x{h}. Most common crop per sample point:"]
    lines += [f"  sample {i + 1}: crop={c[0]}:{c[1]}:{c[2]}:{c[3]}" for i, c in enumerate(commons)]
    if commons[0][0] >= w - 3 and commons[0][1] >= h - 3 and consistent:
        lines.append("No baked-in bars.")
    elif consistent:
        lines.append(f"Consistent. Suggested crop={commons[0][0]}:{commons[0][1]}:{commons[0][2]}:{commons[0][3]} (you decide; I did not change the file).")
    else:
        lines.append("Inconsistent between samples: leave it uncropped (partial letterboxing).")
    return "\n".join(lines)


# ---------- verify upscale ----------
TAGS = re.compile(r"\.(realcugan|realesrgan|fix)(\.\d+)?$", re.I)


def _run_verify(job, cfg, progress, cancel):
    path = job.input
    info, _, flags = probe_report(path, cfg)
    res, bad = [], []
    size = os.path.getsize(path)
    res.append(f"size {fmt_size(size)}" + ("" if size > 3 * 1024 * 1024 else "  <- too small (failed stub?)"))
    if size <= 3 * 1024 * 1024:
        bad.append("file is only a few MB or less")
    v, a = info["vstream"], info["astream"]
    vd, ad = stream_duration(v or {}), stream_duration(a or {})
    if vd and ad:
        ok = abs(vd - ad) <= 0.5
        res.append(f"video {fmt_time(vd)} vs audio {fmt_time(ad)}" + ("" if ok else "  <- mismatch"))
        if not ok:
            bad.append("video/audio length mismatch (known Video2X timebase bug; stream-copy fix needed)")
    m = re.match(r"(\d+)/(\d+)", (v or {}).get("r_frame_rate", "") or "")
    if m and int(m.group(2)) and int(m.group(1)) / int(m.group(2)) > 240:
        bad.append(f"frame rate looks broken ({v['r_frame_rate']})")
    stem = TAGS.sub("", os.path.splitext(os.path.basename(path))[0])
    folder = os.path.dirname(path)
    orig = next((os.path.join(folder, n) for n in sorted(os.listdir(folder))
                 if n != os.path.basename(path) and os.path.splitext(n)[0] == stem and ext_of(n) in ("mkv", "mp4", "avi", "mov", "m4v", "mpg")), None)
    if orig:
        od = probe(orig, cfg)["duration"]
        ok = abs(od - info["duration"]) <= 2
        res.append(f"original {os.path.basename(orig)}: {fmt_time(od)} vs {fmt_time(info['duration'])}" + ("" if ok else "  <- mismatch"))
        if not ok:
            bad.append("length differs from the original by more than 2 s")
    else:
        res.append("original not found next to it, so length wasn't compared")
    verdict = "PASS" if not bad else "FAIL: " + "; ".join(bad)
    return "\n".join([os.path.basename(path)] + res + [verdict, "Swapping it in for the original is your call; I only checked."])


# ---------- organize ----------
SCENE = re.compile(r"^(?P<title>.+?)[.\s_\-\(\[]+(?P<year>(?:19|20)\d{2})(?=[.\s_\)\]\-]|$)")
EPISODE = re.compile(r"\bS\d{1,2}E\d{1,3}\b|\b\d{1,2}x\d{2}\b", re.I)
TAG_KEEP = re.compile(r"\.(realesrgan|realcugan)(\.\d+)?$", re.I)


def parse_scene(filename):
    """-> (title, year, tag) or (None, reason)."""
    stem = os.path.splitext(filename)[0]
    if EPISODE.search(stem):
        return None, "looks like a TV episode; needs your OK on show/season"
    tag = ""
    m = TAG_KEEP.search(stem)
    if m:
        tag, stem = m.group(0), stem[:m.start()]
    m = SCENE.match(stem)
    if not m:
        return None, "can't read a title and year"
    title = re.sub(r"[._]+", " ", m.group("title")).strip(" -")
    title = re.sub(r"\s+", " ", title)
    if not re.search(r"[A-Za-z]", title) or len(title) < 2:
        return None, "can't read a title and year"
    if title.islower():
        title = title.title()
    title = re.sub(r'[<>:"/\\|?*]', "", title)
    return (title, m.group("year"), tag), None


def _organize_job(path, action, cfg):
    films = (_lib(cfg).get("films_dir") or "").strip()
    if not films:
        raise OpError("No films folder is set. Add library.films_dir in config.json (the folder where you keep movies), then try again.")
    name = os.path.basename(path)
    parsed, why = parse_scene(name)
    if not parsed:
        return Job(path, action, None, f"Leave {name}: {why}", runner=lambda *a: f"Skipped {name}: {why}.")
    title, year, tag = parsed
    folder = os.path.join(films, f"{title} ({year})")
    base = f"{title} ({year}){tag}"
    dst = os.path.join(folder, base + "." + ext_of(path))
    if os.path.abspath(path) == os.path.abspath(dst):
        return Job(path, action, None, f"{name} is already organised.", runner=lambda *a: "Already organised.")
    moves = [(path, dst)]
    stem = os.path.splitext(path)[0]
    for sc in sorted(os.listdir(os.path.dirname(path))):
        if os.path.splitext(sc)[0] == os.path.splitext(name)[0] and ext_of(sc) in SIDECARS:
            moves.append((os.path.join(os.path.dirname(path), sc), os.path.join(folder, base + "." + ext_of(sc))))
    job = Job(path, action, dst, f"Move into Films as '{title} ({year})'", moves=moves,
              details=["dry-run preview: nothing moves until you confirm"] + _playing_note(), runner=_run_organize)
    return job


def _run_organize(job, cfg, progress, cancel):
    check_not_protected(job.input, cfg)
    check_not_playing(job.input)
    done = []
    for src, dst in job.moves:
        if os.path.exists(dst):
            raise OpError(f"{os.path.basename(dst)} already exists in that folder; nothing overwritten.")
    for src, dst in job.moves:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        size = os.path.getsize(src)
        shutil.move(src, dst)
        if os.path.getsize(dst) != size:
            raise OpError("A move didn't check out; stopping.")
        done.append(dst)
    return f"Moved to {os.path.dirname(done[0])}"


# ---------- drive space / jellyfin ----------
def _library_drives(cfg):
    """Configured library drives, or every attached drive if the list is empty."""
    drives = [d for d in (_lib(cfg).get("drives") or []) if d]
    if drives:
        return drives
    out = []
    try:
        import psutil
        for p_ in psutil.disk_partitions(all=False):
            if os.name == "nt" and "cdrom" in (p_.opts or "").lower():
                continue
            out.append(p_.mountpoint)
    except ImportError:
        if os.name == "nt":
            out = [f"{c}:\\" for c in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.exists(f"{c}:\\")]
        elif os.path.exists("/"):
            out = ["/"]
    return out


def _run_drive_space(job, cfg, progress, cancel):
    lines = []
    for d in _library_drives(cfg):
        if os.path.exists(d):
            u = shutil.disk_usage(d)
            lines.append(f"{d.rstrip(chr(92))}  {fmt_size(u.free)} free of {fmt_size(u.total)} ({u.used / u.total:.0%} used)")
    dr = (_lib(cfg).get("death_row") or "").strip()
    if dr and os.path.isdir(dr):
        total = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(dr) for f in fs)
        lines.append(f"The replaced-originals folder holds {fmt_size(total)} (I never empty it; that needs your OK).")
    return "\n".join(lines) or "None of the library drives are connected."


def _run_jf_refresh(job, cfg, progress, cancel):
    return jellyfin.refresh_library()
