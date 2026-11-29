"""PC-level helpers: crash/power-off explainer (Event Viewer), optional rolling log (off by default),
Chromecast Ultra playability check (ffprobe), shutdown with abort, drive usage, open a path, launch a known app."""
import csv
import datetime
import glob
import os
import re
import subprocess
import time

from . import fsops, paths, userdata
from .media import IS_WIN, OpError, fmt_size, kind_of, probe, VIDEO_EXT
from .runner import Job


def _job(action, summary, runner, details=None, moves=None, data=None, input=None, output=None):
    j = Job(input, action, output, summary, details=details, runner=runner, moves=moves)
    j.data = data or {}
    return j


def _sh(args, timeout=30):
    from . import tools
    return tools._sh(args, timeout)


# ======================= crash / power-off explainer =======================
BUGCHECKS = {
    "0x116": "the graphics driver stopped responding (video TDR failure)", "0x117": "the graphics driver stopped responding (video TDR timeout)",
    "0x119": "a video scheduler fault (GPU/driver)", "0x124": "a hardware error reported by WHEA (CPU, RAM, PCIe or motherboard)",
    "0x133": "a driver took too long (DPC watchdog), often storage or GPU drivers", "0x1a": "a memory-management fault (RAM or driver)",
    "0x3b": "a driver crashed in kernel mode", "0x50": "a bad memory page access (RAM or driver)", "0xa": "a driver touched memory it shouldn't",
    "0xd1": "a driver touched memory it shouldn't", "0x9f": "a driver failed a power state change", "0xef": "a critical process died",
    "0xc2": "a driver misused memory", "0x7e": "a system thread threw an unhandled error (driver)", "0x7a": "a disk read failed",
    "0x9c": "a machine-check (CPU hardware error)", "0xfc": "a bad memory page access", "0x139": "kernel data corruption (driver)",
}

EVENT_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';$s=(Get-Date).AddDays(-%d);"
    "$f=@(@{LogName='System';ProviderName='Microsoft-Windows-Kernel-Power';Id=41},"
    "@{LogName='System';ProviderName='EventLog';Id=6008},@{LogName='System';ProviderName='User32';Id=1074},"
    "@{LogName='System';ProviderName='Microsoft-Windows-WER-SystemErrorReporting';Id=1001},"
    "@{LogName='System';ProviderName='Microsoft-Windows-WHEA-Logger'},@{LogName='System';ProviderName='Display';Id=4101},"
    "@{LogName='System';ProviderName='nvlddmkm'},@{LogName='System';ProviderName='disk';Id=7,11,51,153},@{LogName='System';ProviderName='Ntfs';Id=55,98});"
    "foreach($q in $f){$q['StartTime']=$s;Get-WinEvent -FilterHashtable $q -MaxEvents 60|ForEach-Object{"
    "$m=($_.Message -replace '\\s+',' ');if($m.Length -gt 150){$m=$m.Substring(0,150)};$bc='';"
    "if($_.Id -eq 41 -and $_.Properties.Count -gt 0){$bc=('{0:x}' -f $_.Properties[0].Value)};"
    "$_.TimeCreated.ToString('s')+'|'+$_.Id+'|'+$_.ProviderName+'|'+$bc+'|'+$m}}")


def parse_events(text):
    out = []
    for ln in (text or "").splitlines():
        parts = ln.strip().split("|", 4)
        if len(parts) == 5 and re.match(r"\d{4}-\d\d-\d\dT", parts[0]):
            try:
                out.append({"t": datetime.datetime.fromisoformat(parts[0]), "id": int(parts[1]), "prov": parts[2],
                            "bc": parts[3].strip().lower(), "msg": parts[4]})
            except ValueError:
                pass
    out.sort(key=lambda e: e["t"])
    return out


def _kind(e):
    p, i = e["prov"].lower(), e["id"]
    if "kernel-power" in p and i == 41:
        return "power41"
    if p == "eventlog" and i == 6008:
        return "unexpected"
    if p == "user32":
        return "planned"
    if "wer-systemerrorreporting" in p:
        return "bugcheck"
    if "whea" in p:
        return "whea"
    if p in ("display", "nvlddmkm"):
        return "gpu"
    if p in ("disk", "ntfs"):
        return "disk"
    return "other"


def explain_events(events, samples=None, days=30):
    """Pure: events (parse_events) + optional rolling-log rows -> plain explanation."""
    kinds = {}
    for e in events:
        kinds.setdefault(_kind(e), []).append(e)
    crashes = kinds.get("power41", [])
    out = []
    if not crashes and not kinds.get("bugcheck"):
        out.append(f"Windows logged no unexpected shutdowns or blue screens in the last {days} day(s).")
    else:
        out.append(f"{len(crashes)} unexpected shutdown/restart(s) in the last {days} day(s) (Kernel-Power 41).")
    for c in crashes[-5:]:
        t = c["t"]
        prior = [e for e in events if _kind(e) in ("whea", "gpu", "disk") and datetime.timedelta(0) <= t - e["t"] <= datetime.timedelta(minutes=10)]
        bc = c["bc"].lstrip("0") or "0"
        if bc != "0":
            why = BUGCHECKS.get("0x" + bc, "an unrecognised stop code")
            line = f"- {t:%b %d %H:%M}: blue screen 0x{bc}: {why}."
        elif any(_kind(e) == "bugcheck" for e in events if abs((e["t"] - t).total_seconds()) < 900):
            line = f"- {t:%b %d %H:%M}: a blue screen was recorded just after (see the stop code in Event Viewer)."
        else:
            line = f"- {t:%b %d %H:%M}: power loss or hard reset: no blue screen was recorded, so Windows never got to write a reason."
        if prior:
            names = sorted({("GPU driver timeout" if _kind(e) == "gpu" else "hardware error (WHEA)" if _kind(e) == "whea" else "disk error") for e in prior})
            line += " In the 10 minutes before: " + ", ".join(names) + "."
        if samples:
            win = [r for r in samples if datetime.timedelta(0) <= t - r["t"] <= datetime.timedelta(minutes=5)]
            if win:
                gt = [r["gtemp"] for r in win if r.get("gtemp") is not None]
                gl = [r["gpu"] for r in win if r.get("gpu") is not None]
                bits = [f"CPU up to {max(r['cpu'] for r in win if r.get('cpu') is not None):.0f}%"] if any(r.get("cpu") is not None for r in win) else []
                if gl:
                    bits.append(f"GPU load up to {max(gl):.0f}%")
                if gt:
                    bits.append(f"GPU temp up to {max(gt):.0f} C")
                if bits:
                    line += " My rolling log, last 5 min before: " + ", ".join(bits) + "."
        out.append(line)
    if kinds.get("gpu"):
        out.append(f"{len(kinds['gpu'])} GPU driver timeout/reset event(s): the graphics driver hung and recovered. Typical causes: heavy GPU load, an unstable overclock, a driver bug, or heat.")
    if kinds.get("whea"):
        out.append(f"{len(kinds['whea'])} WHEA hardware error(s): the CPU, RAM or a PCIe device reported a fault. Worth checking RAM and overclock/XMP settings.")
    if kinds.get("disk"):
        out.append(f"{len(kinds['disk'])} disk/file-system error event(s): check cables and drive health (say 'drive health').")
    if kinds.get("planned"):
        out.append(f"{len(kinds['planned'])} planned restart/shutdown(s) (updates or you), which are normal.")
    if crashes and all((c["bc"].lstrip("0") or "0") == "0" for c in crashes) and not kinds.get("bugcheck"):
        out.append("Hard power-offs with no blue screen usually mean power delivery (PSU, power strip, loose cable), a protective thermal/power cut-off, "
                   "or a hardware fault that kills power instantly. Say 'turn on the rolling log' and I'll note load and temperatures every minute, "
                   "so the next one comes with clues.")
    out.append("(I only read what Windows recorded; nothing is changed.)")
    return "\n".join(out)


def rolling_path():
    return os.path.join(userdata.user_dir(), "rolling.csv")


def rolling_enabled():
    return bool(userdata.load().get("rolling_log", False))


def rolling_sample():
    """Append one light sample (no PowerShell). Keeps the file around 2 MB. Returns True if written."""
    from . import monitor
    d = monitor.snapshot_light()
    p = rolling_path()
    new = not os.path.exists(p)
    with open(p, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "cpu", "ram", "gpu", "vram", "gtemp"])
        w.writerow([datetime.datetime.now().isoformat(timespec="seconds")] + [("" if d.get(k) is None else round(d[k], 1)) for k in ("cpu", "ram", "gpu", "vram", "gtemp")])
    try:
        if os.path.getsize(p) > 2_000_000:       # my own log: trim to the newest lines
            with open(p, encoding="utf-8") as f:
                lines = f.readlines()
            with open(p, "w", encoding="utf-8") as f:
                f.writelines(lines[:1] + lines[-6000:])
    except OSError:
        pass
    return True


def rolling_rows():
    p = rolling_path()
    rows = []
    if not os.path.exists(p):
        return rows
    try:
        with open(p, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                try:
                    rows.append({"t": datetime.datetime.fromisoformat(r["time"]),
                                 **{k: (float(r[k]) if r.get(k) not in (None, "") else None) for k in ("cpu", "ram", "gpu", "vram", "gtemp")}})
                except (ValueError, KeyError):
                    pass
    except OSError:
        pass
    return rows


def mk_crash(base, a, cfg, ctx):
    return _job(a, "Explain recent crashes and power-offs from Event Viewer (read-only)", _run_crash, data={"days": int(a.params.get("days", 30))})


def _run_crash(job, cfg, progress, cancel):
    days = job.data["days"]
    if not IS_WIN:
        return "Crash history lives in the Windows Event Viewer, so I can only read it on Windows."
    rc, out, err = _sh(["powershell", "-NoProfile", "-NonInteractive", "-Command", EVENT_SCRIPT % days], 90)
    if rc != 0 and "|" not in out:
        raise OpError("Couldn't read the System event log (PowerShell failed).")
    txt = explain_events(parse_events(out), rolling_rows(), days)
    state = "on" if rolling_enabled() else "off"
    return txt + f"\nRolling load/temperature log: {state}."


def mk_rolling(base, a, cfg, ctx):
    if a.params["action"] == "status":
        return _job(a, "Rolling log status", lambda job, cfg, progress, cancel: f"The rolling log is {'ON' if rolling_enabled() else 'OFF'}. ('turn on the rolling log' / 'turn off the rolling log' changes it.)")
    on = a.params["action"] == "on"
    det = ([f"every 60 s: CPU, RAM, GPU load and GPU temp written to {rolling_path()}", "tiny (about 100 KB a day), trimmed at 2 MB, only runs while Sparky is open",
            "no PowerShell, no extra load; say 'turn off the rolling log' any time"] if on else ["stops sampling; the existing log file is kept"])
    return _job(a, f"Turn the rolling log {'ON' if on else 'OFF'}", _run_rolling, details=det, data={"on": on})


def _run_rolling(job, cfg, progress, cancel):
    userdata.save(rolling_log=bool(job.data["on"]))
    return "Rolling log is ON. I'll note load and temperatures once a minute while I'm running." if job.data["on"] else "Rolling log is OFF."


# ======================= Chromecast Ultra check =======================
CAST_VIDEO_OK = {"h264", "hevc", "vp9", "vp8"}
CAST_AUDIO_OK = {"aac", "mp3", "ac3", "eac3", "vorbis", "flac"}
CAST_AUDIO_TRANSCODE = {"opus", "dts", "truehd", "pcm_s16le", "pcm_s24le", "mlp", "wmav2", "wmapro", "dca"}
CAST_CONTAINERS = {"mp4", "m4v", "mov", "matroska", "webm"}


def cast_verdict(info):
    """Pure: probe() info -> (verdict, [reasons]). 'direct' | 'audio' | 'video'."""
    reasons, vt, at = [], False, False
    v, a = info.get("vstream") or {}, info.get("astream") or {}
    fmt = (info.get("format") or {}).get("format_name", "")
    if not v:
        return "video", ["no video stream"]
    vc = v.get("codec_name", "?")
    if vc not in CAST_VIDEO_OK:
        vt = True
        reasons.append(f"video codec {vc} isn't supported by Chromecast Ultra")
    else:
        prof = (v.get("profile") or "").lower()
        bits = str(v.get("bits_per_raw_sample") or "")
        pix = v.get("pix_fmt", "")
        if vc == "h264":
            if "10" in pix or "high 10" in prof or "4:2:2" in prof or "4:4:4" in prof or bits == "10":
                vt = True
                reasons.append("10-bit/4:2:2 H.264 isn't supported (needs 8-bit 4:2:0)")
            lv = v.get("level")
            if isinstance(lv, int) and lv > 52:
                vt = True
                reasons.append(f"H.264 level {lv/10:.1f} is above what it supports (5.2)")
        if vc == "hevc" and ("rext" in prof or "4:4:4" in prof or "4:2:2" in prof):
            vt = True
            reasons.append("this HEVC profile isn't supported")
    w, h = int(v.get("width", 0) or 0), int(v.get("height", 0) or 0)
    if w > 3840 or h > 2160:
        vt = True
        reasons.append(f"{w}x{h} is above 4K")
    fps = info.get("fps")
    if fps and fps > 61:
        vt = True
        reasons.append(f"{fps:.0f} fps is too high")
    elif fps and fps > 31 and w * h > 1920 * 1088 and vc == "h264":
        vt = True
        reasons.append("4K H.264 above 30 fps isn't supported")
    try:
        br = float((info.get("format") or {}).get("bit_rate") or 0) / 1e6
    except ValueError:
        br = 0
    if br > 45:
        vt = True
        reasons.append(f"bitrate {br:.0f} Mbps is very high")
    if a:
        ac = (a.get("codec_name") or "?").lower()
        if ac in CAST_AUDIO_TRANSCODE or ac.startswith("dts") or ac.startswith("pcm"):
            at = True
            reasons.append(f"audio {ac} needs converting (Jellyfin transcodes it; the 'fix audio for chromecast' tool makes it permanent)")
        elif ac not in CAST_AUDIO_OK:
            at = True
            reasons.append(f"audio {ac} may not play")
    else:
        reasons.append("no audio track")
    subs = [s for s in info.get("streams", []) if s.get("codec_type") == "subtitle"]
    if any((s.get("codec_name") or "") in ("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "pgssub") for s in subs):
        vt = True
        reasons.append("picture-based subtitles (PGS/DVD) force Jellyfin to burn them in, which means a video transcode when they're on")
    if not any(c in fmt for c in CAST_CONTAINERS):
        at = True
        reasons.append(f"container '{fmt.split(',')[0]}' isn't a direct-play container (needs a quick remux to MKV/MP4)")
    return ("video" if vt else "audio" if at else "direct"), reasons


def mk_cast(base, a, cfg, ctx):
    v = a.params.get("path")
    p = paths.resolve(v, ctx.base) if v else ctx.base
    if not p or not os.path.exists(p):
        raise OpError("Which video? Drop it on me, or a folder of them, or type a path.")
    return _job(a, f"Check Chromecast Ultra playability of {os.path.basename(p) or p} (read-only)", _run_cast, data={"path": p})


def _run_cast(job, cfg, progress, cancel):
    p = job.data["path"]
    files = [p] if os.path.isfile(p) else [os.path.join(dp, f) for dp, _, fs in os.walk(p) for f in sorted(fs) if kind_of(f) == "video"][:40]
    if not files:
        raise OpError("I don't see any video files there.")
    lines, tally = [], {"direct": 0, "audio": 0, "video": 0}
    for f in files:
        try:
            info = probe(f, cfg)
            vd, why = cast_verdict(info)
        except OpError as e:
            lines.append(f"? {os.path.basename(f)}: {e}")
            continue
        tally[vd] += 1
        tag = {"direct": "OK, direct play", "audio": "plays after an audio/container conversion", "video": "will NOT direct play (video transcode)"}[vd]
        v, au = info.get("vstream") or {}, info.get("astream") or {}
        lines.append(f"{'+' if vd == 'direct' else '~' if vd == 'audio' else '-'} {os.path.basename(f)}: {tag} "
                     f"[{v.get('codec_name', '?')} {info.get('width')}x{info.get('height')}, audio {au.get('codec_name', 'none')}]")
        lines += [f"    {r}" for r in why[:4]]
    head = f"{len(files)} file(s): {tally['direct']} direct play, {tally['audio']} need audio/container work, {tally['video']} would transcode video."
    return head + "\n" + "\n".join(lines[:60]) + "\n(Based on Google's documented Chromecast Ultra formats and this library's own rules. I can't test on the device itself.)"


# ======================= shutdown =======================
def _shutdown(args):
    """The one place a shutdown command is issued (tests replace this)."""
    if not IS_WIN:
        raise OpError("Shutting down is only wired up for Windows.")
    rc, out, err = _sh(["shutdown"] + args, 15)
    if rc != 0:
        raise OpError("Windows refused the shutdown command: " + (err or out).strip()[:120])


def shutdown_now(delay=60):
    _shutdown(["/s", "/t", str(int(delay)), "/c", "Sparky: shutting down. Say 'abort shutdown' to cancel."])


def mk_shutdown(base, a, cfg, ctx):
    d = int(a.params.get("delay", 60))
    when = f"{d // 3600} h {d % 3600 // 60} min" if d >= 3600 else f"{d // 60} min" if d >= 120 and d % 60 == 0 else f"{d} seconds"
    return _job(a, f"Shut the PC down in {when}", _run_shutdown, data={"delay": d},
                details=["unsaved work in other programs can be lost", f"it starts in {when}; say 'abort shutdown' to stop it"])


def _run_shutdown(job, cfg, progress, cancel):
    shutdown_now(job.data["delay"])
    return f"Shutting down in {job.data['delay']} seconds. Say 'abort shutdown' to stop it." if job.data["delay"] < 120 else \
        f"Shutdown is set for {job.data['delay'] // 60} min from now. Say 'abort shutdown' to stop it."


def mk_abort(base, a, cfg, ctx):
    return _job(a, "Cancel a pending shutdown", _run_abort)


def _run_abort(job, cfg, progress, cancel):
    try:
        _shutdown(["/a"])
    except OpError as e:
        if "1116" in str(e) or "not in progress" in str(e).lower():
            return "There was no shutdown in progress."
        raise
    return "Shutdown cancelled."


# ======================= drive_usage =======================
def drives():
    out = []
    try:
        import psutil
        for p in psutil.disk_partitions(all=False):
            if IS_WIN and "cdrom" in (p.opts or "").lower():
                continue
            try:
                u = psutil.disk_usage(p.mountpoint)
                out.append((p.mountpoint, u.used, u.total))
            except OSError:
                pass
    except ImportError:
        import shutil
        for mp in (["%s:\\" % c for c in "CDEFGHIJKLMNOPQRSTUVWXYZ"] if IS_WIN else ["/"]):
            if os.path.exists(mp):
                u = shutil.disk_usage(mp)
                out.append((mp, u.used, u.total))
    return out


def top_folders(root, budget=15.0, limit=8):
    t0, sizes, partial = time.time(), {}, False
    try:
        tops = [e for e in os.scandir(root)]
    except OSError:
        return [], True
    loose = 0
    for e in tops:
        if e.is_file(follow_symlinks=False):
            try:
                loose += e.stat().st_size
            except OSError:
                pass
            continue
        if e.name.lower() in ("$recycle.bin", "system volume information", "windows", "proc", "sys"):
            continue
        tot = 0
        for dp, _, fs in os.walk(e.path):
            for f in fs:
                try:
                    tot += os.path.getsize(os.path.join(dp, f))
                except OSError:
                    pass
            if time.time() - t0 > budget:
                partial = True
                break
        sizes[e.name] = tot
        if partial:
            break
    rows = sorted(sizes.items(), key=lambda x: -x[1])[:limit]
    if loose:
        rows.append(("(loose files)", loose))
    return rows, partial


def mk_drive_usage(base, a, cfg, ctx):
    v = a.params.get("path")
    p = paths.resolve(v, ctx.base) if v else None
    return _job(a, "Check drive space" + (f" and what's biggest in {p}" if p else "") + " (read-only, never deletes)", _run_drive_usage, data={"path": p})


def _run_drive_usage(job, cfg, progress, cancel):
    out = ["Drives:"]
    for mp, used, total in drives():
        pct = used / total * 100 if total else 0
        out.append(f"  {mp}  {fmt_size(total - used)} free of {fmt_size(total)} ({pct:.0f}% used)" + ("  <- nearly full" if total and total - used < total * 0.1 else ""))
    p = job.data["path"]
    if p:
        if not os.path.isdir(p):
            raise OpError(f"{p} isn't a folder.")
        rows, partial = top_folders(p)
        out.append(f"\nBiggest in {p}:")
        out += [f"  {fmt_size(sz):>9}  {n}" for n, sz in rows] or ["  (nothing found)"]
        if partial:
            out.append("  (stopped early to keep things light; numbers are partial)")
        out.append("I never delete anything; this is just a map of where the space went.")
    else:
        out.append("Say 'what's taking up space on F:' to see the biggest folders on one.")
    return "\n".join(out)


# ======================= open_path / launch_app =======================
BAD_OPEN = {"exe", "bat", "cmd", "com", "msi", "ps1", "vbs", "vbe", "js", "jse", "wsf", "scr", "lnk", "reg", "hta", "jar", "dll", "cpl", "msc"}


def _open(path):
    """Open with the default app (tests replace this)."""
    if IS_WIN:
        os.startfile(path)      # noqa: S606 (path validated: exists, not a program)
    else:
        raise OpError("Opening files is only wired up for Windows.")


def mk_open(base, a, cfg, ctx):
    v = a.params.get("path")
    p = paths.resolve(v, ctx.base) if v else ctx.base
    if not p or not ctx.exists(p):
        raise OpError("I can't find that. Type its path, or say 'my downloads'.")
    if os.path.isfile(p) and fsops.textread.ext(p) in BAD_OPEN:
        raise OpError("I won't open programs or scripts from here. Open it yourself if you trust it.")
    return _job(a, f"Open {p}", _run_open, data={"path": p})


def _run_open(job, cfg, progress, cancel):
    _open(job.data["path"])
    return f"Opened {job.data['path']}."


APPS = {"notepad": "notepad.exe", "calculator": "calc.exe", "calc": "calc.exe", "paint": "mspaint.exe", "file explorer": "explorer.exe",
        "explorer": "explorer.exe", "task manager": "taskmgr.exe", "snipping tool": "snippingtool.exe", "control panel": "control.exe",
        "device manager": "devmgmt.msc", "resource monitor": "resmon.exe", "settings": "ms-settings:", "disk management": "diskmgmt.msc",
        "event viewer": "eventvwr.msc", "wordpad": "write.exe"}


def start_menu_match(name):
    n = name.lower().strip()
    roots = [os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), r"Microsoft\Windows\Start Menu\Programs"),
             os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs")]
    best = None
    for r in roots:
        if r and os.path.isdir(r):
            for dp, _, fs in os.walk(r):
                for f in fs:
                    if f.lower().endswith(".lnk") and n in f.lower()[:-4]:
                        if best is None or len(f) < len(os.path.basename(best)):
                            best = os.path.join(dp, f)
    return best


def _launch(target):
    """Start a program (tests replace this). Never goes through a shell."""
    if not IS_WIN:
        raise OpError("Launching apps is only wired up for Windows.")
    if target.endswith((".lnk",)) or ":" in target and not target.lower().endswith(".exe"):
        os.startfile(target)    # noqa: S606 (a Start Menu shortcut I found, or an ms-settings: link)
    elif target.endswith(".msc"):
        subprocess.Popen(["mmc.exe", target])
    else:
        subprocess.Popen([target])


def resolve_app(name):
    n = re.sub(r"^(the|my|a)\s+", "", name.lower().strip()).strip()
    if n in APPS:
        return APPS[n], n
    if IS_WIN:
        m = start_menu_match(n)
        if m:
            return m, os.path.basename(m)[:-4]
    return None, n


def mk_launch(base, a, cfg, ctx):
    t, n = resolve_app(a.params["name"])
    if not t:
        raise OpError(f"I don't know an app called '{n}'. I can open Windows tools (Notepad, Calculator, Task Manager, Settings...) and anything with a Start Menu shortcut.")
    return _job(a, f"Open the app: {n}", _run_launch, data={"target": t, "name": n})


def _run_launch(job, cfg, progress, cancel):
    _launch(job.data["target"])
    return f"Started {job.data['name']}."


MAKERS = {"crash_explain": mk_crash, "rolling_log": mk_rolling, "cast_check": mk_cast, "shutdown_pc": mk_shutdown, "abort_shutdown": mk_abort,
          "drive_usage": mk_drive_usage, "open_path": mk_open, "launch_app": mk_launch}
