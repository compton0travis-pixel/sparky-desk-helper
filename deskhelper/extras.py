"""v6 abilities: why-is-my-PC-slow sentence, temperature/fan alerts (off by default), PC snapshot report,
capture & clip organizer, network-drive check, reminders/notes ops, game & emulator launcher, driver inventory.

Rules kept from v5: nothing is deleted or overwritten (names get _2), system folders are refused, everything that
changes something shows a plan first, read-only answers run immediately, external commands are list-form with
short timeouts and only run when asked (alerts: only when switched on). Offline: nothing here ever claims a
driver or BIOS is 'latest'."""
import datetime
import difflib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time

from . import fsops, monitor, paths, reminders, userdata
from .media import IMAGE_EXT, IS_WIN, OpError, VIDEO_EXT, find_tool, fmt_size, probe, unique_path
from .runner import Job


def _job(action, summary, runner, details=None, moves=None, data=None, input=None, output=None):
    j = Job(input, action, output, summary, details=details, runner=runner, moves=moves)
    j.data = data or {}
    return j


def _one_line(s):
    return re.sub(r"\s+", " ", s).strip()


def _exe_name(n):
    n = os.path.basename(str(n))
    return n[:-4] if n.lower().endswith(".exe") else n


# =============================== 1. why is my PC slow / loud / hot ===============================
IDLE_NAMES = {"system idle process", "idle", "memory compression", "registry"}


def sample_procs(sample=0.5):
    """{name: {'cpu': % of whole machine, 'ram': bytes, 'io': bytes/s}} grouped by process name (one short on-demand sample)."""
    ps = monitor._ps()
    out = {}
    if not ps:
        tp = monitor.top_procs(8, 0.2)
        for n, b in tp["ram"]:
            out[n] = {"cpu": 0.0, "ram": b, "io": 0.0}
        return out
    procs, io0 = [], {}
    for p in ps.process_iter(["name"]):
        try:
            p.cpu_percent(None)
            try:
                c = p.io_counters()
                io0[p.pid] = c.read_bytes + c.write_bytes
            except Exception:
                pass
            procs.append(p)
        except Exception:
            pass
    time.sleep(sample)
    ncpu = ps.cpu_count() or 1
    for p in procs:
        try:
            nm = p.info.get("name") or "?"
            d = out.setdefault(nm, {"cpu": 0.0, "ram": 0, "io": 0.0})
            d["cpu"] += p.cpu_percent(None) / ncpu
            d["ram"] += p.memory_info().rss
            if p.pid in io0:
                c = p.io_counters()
                d["io"] += max(0, c.read_bytes + c.write_bytes - io0[p.pid]) / sample
        except Exception:
            continue
    return out


def gather_why():
    cpu_total, _ = monitor.cpu(0.3)
    used, total, _, _ = monitor.ram()
    g = monitor.gpus() or []
    d = {"cpu": cpu_total, "ram_pct": used / total * 100 if total else 0.0, "ram_used": used, "ram_total": total,
         "procs": sample_procs(0.5), "gpus": g, "gpu_procs": monitor.gpu_procs() if g else [], "cpu_temp": None}
    try:
        vals = [v for _, v in monitor.temps().get("cpu", [])]
        d["cpu_temp"] = max(vals) if vals else None
    except Exception:
        pass
    return d


def why_sentence(d):
    """Pure: readings -> ONE plain sentence naming the top culprit process and a suggestion."""
    procs = {k: v for k, v in (d.get("procs") or {}).items() if k.lower() not in IDLE_NAMES}
    top = lambda key: max(procs.items(), key=lambda kv: kv[1][key], default=(None, {key: 0}))
    cpu_n, cpu_v = top("cpu")
    ram_n, ram_v = top("ram")
    io_n, io_v = top("io")
    gpus = d.get("gpus") or []
    g = max(gpus, key=lambda x: x.get("util") or 0, default=None)
    gutil = (g or {}).get("util") or 0
    gtemp = max([x.get("temp") or 0 for x in gpus], default=0)
    fan = max([x.get("fan") or 0 for x in gpus], default=0)
    ctemp = d.get("cpu_temp") or 0
    cand = []
    cpu_total = d.get("cpu") or 0
    if cpu_n and cpu_total >= 50:
        cand.append((cpu_total / 70, f"{_exe_name(cpu_n)} is using {max(cpu_v['cpu'], 1):.0f}% of your CPU (the whole CPU is {cpu_total:.0f}% busy)",
                     "close or restart it, or end it in Task Manager if it's stuck"))
    if d.get("ram_pct", 0) >= 80 and ram_n:
        cand.append((d["ram_pct"] / 85, f"memory is {d['ram_pct']:.0f}% full and {_exe_name(ram_n)} holds the most ({fmt_size(ram_v['ram'])})",
                     "close it or restart it so Windows stops swapping to disk"))
    if gutil >= 75:
        gp = d.get("gpu_procs") or []
        who = _exe_name(max(gp, key=lambda p: p[2] or 0)[1]) if gp else None
        cand.append((gutil / 85, (f"{who} is keeping your GPU {gutil:.0f}% busy" if who else f"your GPU is {gutil:.0f}% busy (Windows doesn't tell me which app)"),
                     "close it or lower its graphics settings or frame-rate cap"))
    if io_n and io_v["io"] >= 30e6:
        cand.append((io_v["io"] / 40e6, f"{_exe_name(io_n)} is reading and writing about {fmt_size(io_v['io'])}/s on your drives",
                     "let it finish or pause it, since it is hogging the disk"))
    heat = max(gtemp / 83 if gtemp else 0, ctemp / 90 if ctemp else 0, fan / 85 if fan else 0)
    if heat >= 1:
        bits = []
        if gtemp >= 83:
            bits.append(f"GPU {gtemp:.0f} C")
        if ctemp >= 90:
            bits.append(f"CPU {ctemp:.0f} C")
        if fan >= 85:
            bits.append(f"fan at {fan:.0f}%")
        busiest = _exe_name(cpu_n) if cpu_n and cpu_v["cpu"] >= 5 else None
        cand.append((heat + 0.01, f"your PC is running hot and loud ({', '.join(bits)})" + (f", mostly while {busiest} is working" if busiest else ""),
                     "check airflow and dust, and close heavy programs"))
    if not cand:
        gt = f", GPU {gutil:.0f}%" if gpus else ""
        return (f"Nothing stands out right now (CPU {cpu_total:.0f}%, memory {d.get('ram_pct', 0):.0f}%{gt}), so it may be intermittent; "
                "ask me again while it's slow, or turn on the rolling log to catch it.")
    cand.sort(key=lambda c: -c[0])
    _, what, tip = cand[0]
    return _one_line(f"Mainly because {what}; {tip}.")


def mk_why_slow(base, a, cfg, ctx):
    return _job(a, "Find what is slowing, heating or loading the PC (read-only)", _run_why)


def _run_why(job, cfg, progress, cancel):
    return why_sentence(gather_why())


# =============================== 2. temperature & fan alerts (OFF by default) ===============================
ALERT_DEFAULTS = {"enabled": False, "cpu_temp": 90, "gpu_temp": 85, "fan_pct": 95, "cooldown_min": 20, "check_s": 60}


def alert_cfg(cfg):
    ac = dict(ALERT_DEFAULTS)
    ac.update({k: v for k, v in (cfg.get("alerts") or {}).items() if k in ALERT_DEFAULTS})
    return ac


def alerts_enabled(cfg):
    return bool(alert_cfg(cfg).get("enabled"))


def read_alert_sources(ac, state, now=None):
    """Light reads only: one nvidia-smi call; CPU temp (PowerShell/LibreHardwareMonitor) at most every 3 min, every 15 min if unreadable."""
    now = now or time.time()
    r = {"gpu_temp": None, "fan": None, "cpu_temp": None}
    try:
        g = monitor.gpus() or []
    except Exception:
        g = []
    ts = [x["temp"] for x in g if x.get("temp") is not None]
    fs = [x["fan"] for x in g if x.get("fan") is not None]
    r["gpu_temp"], r["fan"] = (max(ts) if ts else None), (max(fs) if fs else None)
    if ac.get("cpu_temp"):
        last = state.get("cpu_probe_t", 0)
        wait = 180 if state.get("cpu_probe_val") is not None else 900
        if now - last >= wait:
            state["cpu_probe_t"] = now
            try:
                vals = [v for _, v in monitor.temps().get("cpu", [])]
                state["cpu_probe_val"] = max(vals) if vals else None
            except Exception:
                state["cpu_probe_val"] = None
        r["cpu_temp"] = state.get("cpu_probe_val")
    return r


def evaluate_alerts(readings, ac, state, now=None):
    """Pure: -> list of bubble texts. A kind that fired is silent for cooldown_min minutes."""
    now = now or time.time()
    if not ac.get("enabled"):
        return []
    last = state.setdefault("last", {})
    cool = float(ac.get("cooldown_min", 20)) * 60
    out = []
    for kind, val, lim, text in (("cpu_temp", readings.get("cpu_temp"), ac.get("cpu_temp"), "Heads up: your CPU is at {v:.0f} C (your limit is {l:.0f} C)."),
                                 ("gpu_temp", readings.get("gpu_temp"), ac.get("gpu_temp"), "Heads up: your GPU is at {v:.0f} C (your limit is {l:.0f} C)."),
                                 ("fan", readings.get("fan"), ac.get("fan_pct"), "Heads up: a GPU fan is at {v:.0f}% (your limit is {l:.0f}%).")):
        if val is None or not lim or val < lim:
            continue
        if now - last.get(kind, 0) < cool:
            continue
        last[kind] = now
        out.append(text.format(v=val, l=lim) + " Say 'why is my pc hot' for the likely cause, or 'turn off temp alerts' to stop these.")
    return out


def alert_check(cfg, state, now=None):
    """What the UI's background tick calls, only when alerts are on. Returns bubble texts."""
    ac = alert_cfg(cfg)
    if not ac["enabled"]:
        return []
    return evaluate_alerts(read_alert_sources(ac, state, now), ac, state, now)


def alerts_summary(cfg):
    ac = alert_cfg(cfg)
    return (f"Temperature and fan alerts are {'ON' if ac['enabled'] else 'OFF'}. Limits: CPU {ac['cpu_temp']:g} C, GPU {ac['gpu_temp']:g} C, GPU fan {ac['fan_pct']:g}%; "
            f"at most one bubble per kind every {ac['cooldown_min']} min. They appear as a small bubble by Sparky: no popup window, no sound. "
            "Change them with e.g. 'turn on temp alerts' or 'alert me when the gpu hits 80'.")


def mk_alerts(base, a, cfg, ctx):
    p = a.params
    sets = {k: p[k] for k in ("cpu_temp", "gpu_temp", "fan_pct", "cooldown_min") if k in p}
    act = p.get("action") or ("set" if sets else "status")
    if act == "status":
        return _job(a, "Show the temperature alert settings", lambda j, c, pr, cn: alerts_summary(c))
    new = {"action": act, "set": sets}
    ac = alert_cfg(cfg)
    ac.update(sets)
    if act in ("on", "off"):
        ac["enabled"] = act == "on"
    det = [f"CPU {ac['cpu_temp']:g} C, GPU {ac['gpu_temp']:g} C, GPU fan {ac['fan_pct']:g}%, one bubble per kind per {ac['cooldown_min']} min",
           "shown as a small bubble beside Sparky: no popup window, no sound, no Windows toast",
           "while ON I check about once a minute (one nvidia-smi call; CPU temp needs LibreHardwareMonitor); while OFF I do nothing"]
    title = {"on": "Turn temperature and fan alerts ON", "off": "Turn temperature and fan alerts OFF", "set": "Change the alert limits"}[act]
    return _job(a, title, _run_alerts, details=det, data=new)


def _run_alerts(job, cfg, progress, cancel):
    from .config import save_value
    ac = alert_cfg(cfg)
    ac.update(job.data["set"])
    if job.data["action"] in ("on", "off"):
        ac["enabled"] = job.data["action"] == "on"
    cfg["alerts"] = ac
    save_value("alerts", ac, cfg.get("_app_dir"))
    return alerts_summary(cfg)


# =============================== system facts (shared by 4 and 25) ===============================
SPECS_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';$o=Get-CimInstance Win32_OperatingSystem;"
    "$cv=Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion';$b=Get-CimInstance Win32_BIOS;"
    "$bb=Get-CimInstance Win32_BaseBoard;$cs=Get-CimInstance Win32_ComputerSystem;$c=Get-CimInstance Win32_Processor|Select-Object -First 1;"
    "[pscustomobject]@{os=$o.Caption;build=$o.BuildNumber;ubr=$cv.UBR;disp=$cv.DisplayVersion;arch=$o.OSArchitecture;"
    "bios_vendor=$b.Manufacturer;bios_ver=$b.SMBIOSBIOSVersion;bios_date=$(if($b.ReleaseDate){$b.ReleaseDate.ToString('yyyy-MM-dd')});"
    "board=(($bb.Manufacturer+' '+$bb.Product).Trim());model=(($cs.Manufacturer+' '+$cs.Model).Trim());ram=$cs.TotalPhysicalMemory;"
    "cpu=$c.Name;cores=$c.NumberOfCores;threads=$c.NumberOfLogicalProcessors;"
    "gpus=@(Get-CimInstance Win32_VideoController|ForEach-Object{[pscustomobject]@{name=$_.Name;driver=$_.DriverVersion;"
    "date=$(if($_.DriverDate){$_.DriverDate.ToString('yyyy-MM-dd')})}})}|ConvertTo-Json -Compress -Depth 4")
DRIVERS_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';Get-CimInstance Win32_PnPSignedDriver|Where-Object{$_.DriverVersion -and $_.DeviceName -and "
    "($_.DeviceClass -in 'DISPLAY','NET','MEDIA','HDC','SCSIADAPTER','BLUETOOTH','SYSTEM','USB')}|ForEach-Object{[pscustomobject]@{"
    "n=$_.DeviceName;c=$_.DeviceClass;m=$_.Manufacturer;v=$_.DriverVersion;d=$(if($_.DriverDate){$_.DriverDate.ToString('yyyy-MM-dd')})}}|"
    "ConvertTo-Json -Compress")
EVT_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';$s=(Get-Date).AddDays(-%d);Get-WinEvent -FilterHashtable @{LogName='System','Application';Level=1,2;StartTime=$s} "
    "-MaxEvents 30|ForEach-Object{$m=($_.Message -replace '\\s+',' ');if($m.Length -gt 160){$m=$m.Substring(0,160)};"
    "$_.TimeCreated.ToString('s')+'|'+$_.Id+'|'+$_.ProviderName+'||'+$m}")


def _json_list(text):
    try:
        d = json.loads(text) if text and text.strip() else []
    except ValueError:
        return []
    return [d] if isinstance(d, dict) else [x for x in d if isinstance(x, dict)] if isinstance(d, list) else []


def parse_specs(text):
    rows = _json_list(text)
    if not rows:
        return {}
    d = rows[0]
    g = d.get("gpus")
    d["gpus"] = [g] if isinstance(g, dict) else [x for x in (g or []) if isinstance(x, dict)]
    return d


def parse_drivers(text):
    return [{"name": str(r.get("n") or ""), "cls": str(r.get("c") or "").upper(), "maker": str(r.get("m") or ""),
             "ver": str(r.get("v") or ""), "date": str(r.get("d") or "")} for r in _json_list(text) if r.get("n") and r.get("v")]


def gather_specs():
    if IS_WIN:
        return parse_specs(monitor._powershell(SPECS_SCRIPT, 40))
    d = {"os": platform.platform(), "arch": platform.machine(), "cpu": platform.processor() or platform.machine(), "threads": os.cpu_count(), "gpus": []}
    try:
        ps = monitor._ps()
        d["ram"] = ps.virtual_memory().total if ps else None
    except Exception:
        pass
    return d


def nvidia_driver():
    from . import tools
    exe = tools._nvsmi()
    if not exe:
        return None
    rc, out, _ = monitor._sh([exe, "--query-gpu=name,driver_version", "--format=csv,noheader"], 8)
    if rc != 0:
        return None
    rows = [[x.strip() for x in ln.split(",")] for ln in out.strip().splitlines() if "," in ln]
    return rows[0][1] if rows else None


def windows_build(s):
    if not s.get("build"):
        return s.get("os") or "unknown"
    ub = f".{s['ubr']}" if s.get("ubr") not in (None, "") else ""
    return f"{s.get('os', 'Windows')} {s.get('disp') or ''} (build {s['build']}{ub})".replace("  ", " ")


def gpu_lines(s, nv=None):
    out = []
    for g in s.get("gpus") or []:
        line = f"{g.get('name', 'GPU')}: driver {g.get('driver') or 'unknown'}" + (f" ({g['date']})" if g.get("date") else "")
        if nv and "nvidia" in str(g.get("name", "")).lower():
            line += f"; NVIDIA reports driver {nv}"
        out.append(line)
    if not out and nv:
        out.append(f"NVIDIA GPU: driver {nv}")
    return out


# =============================== 4. one-file PC snapshot ===============================
def render_snapshot(s, temps, vols, smart, events, nv=None, now=None, days=7):
    now = now or datetime.datetime.now()
    L = [f"Sparky PC snapshot: {now:%Y-%m-%d %H:%M}", "(Read-only report. Nothing on the PC was changed. Versions are what is installed, not whether newer ones exist.)", ""]
    L.append("== Specs ==")
    if s:
        if s.get("model"):
            L.append(f"Computer: {s['model']}")
        if s.get("board"):
            L.append(f"Motherboard: {s['board']}")
        if s.get("cpu"):
            L.append(f"CPU: {str(s['cpu']).strip()}" + (f" ({s.get('cores')} cores, {s.get('threads')} threads)" if s.get("cores") else ""))
        if s.get("ram"):
            L.append(f"RAM: {fmt_size(float(s['ram']))}")
    else:
        L.append("(couldn't read the hardware list)")
    L += ["", "== Windows ==", windows_build(s or {}) + (f", {s['arch']}" if s and s.get("arch") else ""), "",
          "== BIOS ==", (f"{s.get('bios_vendor', '')} version {s.get('bios_ver')} ({s.get('bios_date') or 'date unknown'})".strip()
                        if s and s.get("bios_ver") else "(not readable)"), "", "== Graphics ==" ]
    L += gpu_lines(s or {}, nv) or ["(no GPU info)"]
    L += ["", "== Temperatures =="]
    tl = [f"{n}: {v:.0f} C" for key in ("cpu", "gpu", "disk", "other") for n, v in (temps or {}).get(key, [])]
    L += tl or [((temps or {}).get("cpu_note") or "No temperature sensors are readable (LibreHardwareMonitor would expose CPU temps).")]
    L += ["", "== Disk usage =="]
    for mp, free, total in vols or []:
        L.append(f"{mp} - {fmt_size(free)} free of {fmt_size(total)} ({(total - free) / total * 100:.0f}% used)" if total else f"{mp} - unreadable")
    for d in smart or []:
        L.append(f"Drive health: {d['name']}: {d['health']}" + (f", {d['temp']} C" if d.get("temp") else "") + (f", {d['hours']} power-on hours" if d.get("hours") else ""))
    L += ["", f"== Event Viewer errors, last {days} days (System + Application, critical/error) =="]
    if not events:
        L.append("None found." if IS_WIN else "(Event Viewer is Windows only.)")
    else:
        counts = {}
        for e in events:
            counts[(e["prov"], e["id"])] = counts.get((e["prov"], e["id"]), 0) + 1
        L.append("Most frequent: " + "; ".join(f"{p} #{i} x{n}" for (p, i), n in sorted(counts.items(), key=lambda x: -x[1])[:5]))
        for e in events[-15:]:
            L.append(f"{e['t']:%m-%d %H:%M}  {e['prov']} #{e['id']}: {e['msg']}")
    return "\n".join(L) + "\n"


def desktop_dir():
    return paths.known_folder("desktop") or paths.home()


def snapshot_path(now=None):
    now = now or datetime.datetime.now()
    return unique_path(os.path.join(desktop_dir(), f"Sparky PC Snapshot {now:%Y-%m-%d_%H%M}.txt"))


def mk_snapshot(base, a, cfg, ctx):
    out = snapshot_path()
    return _job(a, f"Save a PC snapshot report to {out}", _run_snapshot, output=out,
                details=["one text file: specs, Windows build, BIOS, GPU driver, temperatures if readable, disk usage, recent Event Viewer errors",
                         "read-only on the PC; the only thing created is this new file (never overwrites)"], data={"out": out})


def _run_snapshot(job, cfg, progress, cancel):
    from . import sysops
    ex = {}
    steps = [("specs", gather_specs), ("nv", nvidia_driver), ("temps", monitor.temps), ("vols", monitor.volumes), ("smart", monitor.drive_health)]
    if IS_WIN:
        steps.append(("events", lambda: sysops.parse_events(monitor._powershell(EVT_SCRIPT % 7, 60))))
    for i, (k, fn) in enumerate(steps):
        try:
            ex[k] = fn()
        except Exception:
            ex[k] = None
        if progress:
            progress((i + 1) / (len(steps) + 1))
    txt = render_snapshot(ex.get("specs") or {}, ex.get("temps"), ex.get("vols"), ex.get("smart"), ex.get("events") or [], ex.get("nv"))
    out = unique_path(job.data["out"])
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "x", encoding="utf-8") as f:
        f.write(txt)
    return f"Saved your PC snapshot to {out}"


# =============================== 11. capture & clip organizer ===============================
CAP_GENERIC = {"captures", "capture", "videos", "video", "obs", "recordings", "recording", "clips", "screenshots", "gameplay", "nvidia", "shadowplay",
               "desktop", "replays", "replay", "pictures", "media", "game clips", "by game", "shorts candidates", "unsorted"}
_DATE_RES = (re.compile(r"(?P<y>20\d\d)[.\-_](?P<m>\d\d)[.\-_](?P<d>\d\d)"), re.compile(r"(?P<m>\d\d)[._\-](?P<d>\d\d)[._\-](?P<y>20\d\d)"))
CAP_EXT = (VIDEO_EXT | IMAGE_EXT) - {"gif", "ts"}


def parse_capture_name(fn, parent=None):
    """'Apex Legends 2026.01.05 - 20.11.03.12.DVR.mp4' -> ('Apex Legends', date(2026,1,5)). Game None when the name has none (OBS: '2026-01-05 20-11-03.mkv')."""
    stem = os.path.splitext(fn)[0]
    date, game = None, None
    for rx in _DATE_RES:
        m = rx.search(stem)
        if m:
            try:
                date = datetime.date(int(m.group("y")), int(m.group("m")), int(m.group("d")))
            except ValueError:
                continue
            game = stem[:m.start()]
            break
    if game is None:
        game = ""
    game = re.sub(r"^(?:replay|screenshot|capture|clip|recording)\b[\s_\-.]*", "", game.strip(" _-.,"), flags=re.I).strip(" _-.,")
    game = re.sub(r"[<>:\"/\\|?*]", "", game).strip(" .")
    if len(game) < 2 or game.lower() in CAP_GENERIC or re.fullmatch(r"[\d\W_]+", game):
        game = ""
    if not game and parent and parent.lower() not in CAP_GENERIC and len(parent) >= 2:
        game = re.sub(r"[<>:\"/\\|?*]", "", parent).strip(" .")
    return (game or None), date


def capture_roots(cfg, ctx_base=None, given=None):
    cc = cfg.get("captures") or {}
    if given:
        return [given]
    if ctx_base and os.path.isdir(ctx_base):
        return [ctx_base]
    roots = [paths.resolve(d) for d in (cc.get("dirs") or []) if d]
    if roots:
        return roots
    vids = paths.known_folder("videos")
    guess = [os.path.join(vids, "Captures")] if vids else []
    return [g for g in guess if os.path.isdir(g)]


def plan_captures(root, cfg, ctx, what="all", budget=12.0, batch=120):
    cc = cfg.get("captures") or {}
    sorted_name, shorts_name, max_s = cc.get("sorted_folder") or "By Game", cc.get("shorts_folder") or "Shorts Candidates", float(cc.get("shorts_max_s") or 60)
    skip_dirs = {sorted_name.lower(), shorts_name.lower()}
    files = []
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError:
        raise OpError(f"I can't read {root}.")
    for e in entries:
        if e.name.startswith("."):
            continue
        if e.is_file():
            files.append((e.path, None))
        elif e.is_dir() and e.name.lower() not in skip_dirs:
            try:
                files += [(f.path, e.name) for f in sorted(os.scandir(e.path), key=lambda f: f.name.lower()) if f.is_file() and not f.name.startswith(".")]
            except OSError:
                pass
    files = [(p, par) for p, par in files if os.path.splitext(p)[1].lower().lstrip(".") in CAP_EXT]
    if not files:
        raise OpError(f"I found no captures (videos or screenshots) in {root}, or its game subfolders.")
    rest = max(0, len(files) - batch)
    files = files[:batch]
    ffprobe = find_tool("ffprobe", cfg) if what in ("all", "shorts") else None
    t0, moves, counts, games, nshort, noprobe = time.time(), [], {}, {}, 0, 0
    for p, par in files:
        fn = os.path.basename(p)
        ext = os.path.splitext(fn)[1].lower().lstrip(".")
        game, date = parse_capture_name(fn, par)
        if date is None:
            try:
                date = datetime.date.fromtimestamp(os.path.getmtime(p))
            except OSError:
                date = datetime.date.today()
        if what in ("all", "shorts") and ext in VIDEO_EXT:
            if not ffprobe:
                noprobe += 1
            elif time.time() - t0 < budget:
                try:
                    if probe(p, cfg).get("duration", 999) <= max_s:
                        dst = ctx.unique(os.path.join(root, shorts_name, fn))
                        ctx.add(dst)
                        moves.append((p, dst))
                        nshort += 1
                        continue
                except OpError:
                    pass
        if what in ("all", "sort"):
            key = (game or "Other captures")
            key = games.setdefault(key.lower(), key)
            dst = ctx.unique(os.path.join(root, sorted_name, key, f"{date:%Y-%m}", fn))
            ctx.add(dst)
            moves.append((p, dst))
            counts[key] = counts.get(key, 0) + 1
    if not moves:
        raise OpError("None of those captures fit: " + ("no clip is short enough to be a Shorts candidate." if what == "shorts" else "nothing to move."))
    return moves, {"counts": counts, "shorts": nshort, "rest": rest, "noprobe": noprobe, "timed_out": time.time() - t0 >= budget,
                   "sorted": sorted_name, "shorts_name": shorts_name, "max_s": max_s}


def mk_capture(base, a, cfg, ctx):
    v = a.params.get("path")
    given = paths.resolve(v, ctx.base) if v else None
    roots = capture_roots(cfg, ctx.base, given)
    if not roots:
        raise OpError("Which folder holds your captures? Say e.g. 'organize my captures in F:\\OBS' (OBS, ShadowPlay or Game Bar folder), "
                      "or put the folders in config.json under captures > dirs.")
    what = a.params.get("what", "all")
    root = roots[0]
    if not os.path.isdir(root):
        raise OpError(f"{root} isn't a folder.")
    paths.check_safe(root, cfg, "reorganize")
    moves, info = plan_captures(root, cfg, ctx, what)
    det = []
    if info["counts"]:
        det.append("by game: " + ", ".join(f"{k} ({n})" for k, n in sorted(info["counts"].items(), key=lambda x: -x[1])[:8])
                   + f"  -> {info['sorted']}\\<game>\\<year-month>")
    if info["shorts"]:
        det.append(f"{info['shorts']} Shorts candidate(s) (videos up to {info['max_s']:.0f} s) gathered into {info['shorts_name']}")
    if info["noprobe"]:
        det.append(f"ffprobe wasn't found, so {info['noprobe']} video(s) couldn't be checked for Shorts length")
    det += ["dry-run preview: nothing moves until you confirm; nothing is deleted or overwritten (clashing names get _2)",
            "emptied game subfolders stay where they are", "you can undo it afterwards: say 'undo last organize'"]
    if info["rest"]:
        det.append(f"batch limit: {info['rest']} more capture(s) stay for the next batch")
    if info["timed_out"]:
        det.append("checking clip lengths took a while, so the rest of this batch is sorted by game only")
    return _job(a, f"Organize {len(moves)} capture(s) in {root} by game and date", fsops._run_organize, details=det, moves=moves,
                data={"folder": root, "moves": moves})


# =============================== 18. router / network drive check ===============================
NET_TIMEOUT = 8          # seconds before an unreachable share is given up on (tests shorten it)
NET_ASK = "I don't have a router or network drive to check yet."
_UNC = re.compile(r"^\\\\([^\\/\s]+)(?:[\\/]+([^\\/].*))?$")


def parse_target(s):
    """-> {'kind': 'unc'|'drive'|'path'|'host', 'host', 'path', 'label'} or raises OpError."""
    s = str(s or "").strip().strip("\"'")
    m = _UNC.match(s)
    if m:
        host, share = m.group(1), (m.group(2) or "").rstrip("\\/")
        return {"kind": "unc", "host": host, "path": f"\\\\{host}\\{share}" if share else None, "label": s}
    m = re.fullmatch(r"([A-Za-z]):[\\/]?|([A-Za-z])\s*drive", s, re.I)
    if m:
        letter = (m.group(1) or m.group(2)).upper()
        return {"kind": "drive", "host": None, "path": letter + ":\\", "label": f"{letter}:"}
    m = re.match(r"([A-Za-z]):[\\/]", s)
    if m:
        return {"kind": "drive", "host": None, "path": s, "label": f"{m.group(1).upper()}:"}
    if os.path.isabs(s):
        return {"kind": "path", "host": None, "path": s, "label": s}
    m = re.fullmatch(r"(?:https?://)?((?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9][A-Za-z0-9\-.]{0,60})(?::\d+)?(?:/.*)?", s)
    if m:
        return {"kind": "host", "host": m.group(1), "path": None, "label": m.group(1)}
    raise OpError("That doesn't look like a network path. Try \\\\NAS\\share, a drive letter like Z:, or an address like 192.168.1.1.")


def _tcp(host, port, timeout=2.0):
    """ms to connect, or None (replaced in tests)."""
    t = time.perf_counter()
    try:
        socket.create_connection((host, port), timeout).close()
        return (time.perf_counter() - t) * 1000
    except OSError:
        return None


def _with_timeout(fn, seconds):
    """Run fn in a daemon thread; an unreachable Windows share can hang for ages, so give up after `seconds`."""
    box = {}

    def go():
        try:
            box["v"] = fn()
        except Exception as ex:
            box["e"] = ex
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise TimeoutError()
    if "e" in box:
        raise box["e"]
    return box["v"]


def _disk_usage(p):
    return shutil.disk_usage(p)


def _mapped_unc(letter):
    """Server behind a mapped drive letter (Windows only), or None."""
    if not IS_WIN:
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.c_ulong(1024)
        if ctypes.windll.mpr.WNetGetConnectionW(f"{letter}:", buf, ctypes.byref(n)) == 0:
            return buf.value
    except Exception:
        pass
    return None


def check_target(target):
    t = parse_target(target) if isinstance(target, str) else target
    lines, host = [], t.get("host")
    if t["kind"] == "drive":
        unc = _mapped_unc(t["label"][0])
        if unc:
            m = _UNC.match(unc)
            host = m.group(1) if m else None
            t = dict(t, label=f"{t['label']} ({unc})")
    if host:
        ports = (445, 139) if t["kind"] in ("unc", "drive") else (80, 443, 53, 445, 22)
        try:
            socket.gethostbyname(host)
            dns = True
        except OSError:
            dns = False
        hit = next(((p, ms) for p in ports for ms in [_tcp(host, p)] if ms is not None), None) if dns else None
        if hit:
            lines.append(f"{t['label']}: reachable (answered on port {hit[0]} in {hit[1]:.0f} ms).")
        elif not dns:
            lines.append(f"{t['label']}: I can't find '{host}' on the network (name lookup failed).")
        else:
            lines.append(f"{t['label']}: NOT reachable (no answer on port {', '.join(map(str, ports))}). Check the device is on and on the same network.")
        reach = bool(hit)
    else:
        reach = None
    if t["kind"] == "host":
        return "\n".join(lines) + "\n(An address has no disk to measure; give me a share like \\\\NAS\\media or a mapped drive like Z: to see free space.)"
    if t["kind"] == "unc" and not t["path"]:
        return "\n".join(lines) + f"\nGive me the share name too (for example \\\\{host}\\media) and I'll read its free space."
    if reach is False:
        return "\n".join(lines) + "\nSo I can't read its free space right now."
    try:
        u = _with_timeout(lambda: _disk_usage(t["path"]), NET_TIMEOUT)
    except TimeoutError:
        lines.append(f"Reading {t['path']} timed out after {NET_TIMEOUT} s; the share may be asleep or disconnected.")
    except OSError:
        lines.append(f"I couldn't read {t['path']}: it may be disconnected, or it needs a login (open it once in File Explorer).")
    else:
        pct = u.used / u.total * 100 if u.total else 0
        lines.append(f"Space: {fmt_size(u.free)} free of {fmt_size(u.total)} ({pct:.0f}% used)" + ("; nearly full." if u.total and u.free < u.total * 0.1 else "."))
        if reach is None:
            lines.insert(0, f"{t['label']}: reachable.")
    return "\n".join(lines)


def net_targets(cfg, given=None):
    if given:
        return [given]
    v = cfg.get("network_drive")
    return [x for x in (v if isinstance(v, list) else [v]) if x]


def mk_net_drive(base, a, cfg, ctx):
    ts = net_targets(cfg, a.params.get("path"))
    if not ts:
        raise OpError(NET_ASK + " Tell me its path, for example \\\\NAS\\media, a mapped drive like Z:, or the router's address like 192.168.1.1. "
                      "(Say 'and remember it' to save it, or set network_drive in config.json.)")
    for t in ts:
        parse_target(t)
    return _job(a, "Check the network drive / router (read-only)", _run_net_drive, data={"targets": ts, "remember": bool(a.params.get("remember")) and bool(a.params.get("path"))})


def _run_net_drive(job, cfg, progress, cancel):
    out = [check_target(t) for t in job.data["targets"]]
    if job.data["remember"]:
        from .config import save_value
        cfg["network_drive"] = job.data["targets"][0]
        save_value("network_drive", cfg["network_drive"], cfg.get("_app_dir"))
        out.append(f"I'll remember {cfg['network_drive']} (config.json: network_drive).")
    return "\n\n".join(out)


# =============================== 19. reminders & quick notes ===============================
def mk_reminder(base, a, cfg, ctx):
    return _job(a, "Reminders", _run_reminder, data={"p": dict(a.params)})


def _run_reminder(job, cfg, progress, cancel):
    p = job.data["p"]
    act = p.get("action", "add")
    if act == "list":
        return reminders.list_text()
    if act == "cancel":
        hit = reminders.cancel(n=int(p["n"]) if p.get("n") else None, match=p.get("text"), everything=bool(p.get("all")))
        if not hit:
            return "There was nothing to cancel."
        return "Cancelled: " + "; ".join(i["text"] for i in hit) + "."
    text = p.get("text") or "Reminder"
    if p.get("at"):
        if len(p["at"]) > 5:
            try:
                due = datetime.datetime.strptime(p["at"], "%Y-%m-%d %H:%M").timestamp()
            except ValueError:
                raise OpError("That date or time doesn't look right.")
        else:
            hh, mm = int(p["at"][:2]), int(p["at"][3:])
            due = reminders.resolve_clock(hh, mm, "am" if hh < 12 else "pm", p.get("day"))
    elif p.get("seconds"):
        due = time.time() + float(p["seconds"])
    else:
        raise OpError("When? Say e.g. 'remind me at 5pm to call mom' or 'remind me in 20 minutes'.")
    it = reminders.add(text, due, kind="reminder")
    if it.get("dup"):
        return f"You already have that one: {it['text']}, {reminders.fmt_when(it['due'])}. I didn't add it twice."
    return f"Okay, I'll remind you {reminders.fmt_when(it['due'])}: {it['text']}. It shows as a bubble by me, with no sound, and it survives a restart."


def mk_note(base, a, cfg, ctx):
    return _job(a, "Quick notes", _run_note, data={"p": dict(a.params)})


def _run_note(job, cfg, progress, cancel):
    p = job.data["p"]
    act = p.get("action", "add")
    if act == "list":
        return reminders.notes_text()
    if act == "search":
        return reminders.notes_text(p.get("query") or p.get("text"))
    if not p.get("text"):
        raise OpError("What should the note say? Try 'quick note: call the bank'.")
    n = reminders.add_note(p["text"])
    return f"Noted: {n['text']}"


# =============================== 22. game & emulator launcher ===============================
KNOWN_EMULATORS = {"pcsx2", "rpcs3", "dolphin", "ppsspp", "duckstation", "cemu", "yuzu", "ryujinx", "retroarch", "project64", "mame", "citra", "melonds",
                   "desmume", "snes9x", "mgba", "xemu", "xenia", "redream", "flycast", "bizhawk", "mesen"}
GAME_EXT = {"iso", "bin", "cue", "chd", "cso", "rvz", "gcm", "gcz", "wbfs", "nsp", "xci", "nds", "gba", "gb", "gbc", "sfc", "smc", "nes", "z64", "n64", "v64",
            "pbp", "elf", "wad", "3ds", "cia", "zip", "7z", "rom", "gen", "md", "sms", "gg", "pce", "a26", "lnk"}
_known = {"emus": set(KNOWN_EMULATORS), "games": set()}


def register(cfg):
    """Tell the rule parser which emulator/game names exist (built-in emulator names + the user's config)."""
    g = cfg.get("games") or {}
    _known["emus"] = set(KNOWN_EMULATORS) | {k.lower() for k in (g.get("emulators") or {})}
    _known["games"] = {k.lower() for k in (g.get("list") or {})}


def known_names():
    return _known["emus"], _known["games"]


def _ci_get(d, name):
    n = name.strip().lower()
    for k, v in (d or {}).items():
        if k.lower() == n:
            return k, v
    return None, None


def _norm_words(s):
    return re.findall(r"[a-z0-9]+", s.lower())


def _acronym(stem):
    ws = [w for w in _norm_words(stem) if w not in ("of", "the", "and", "a")]
    return "".join(w if w.isdigit() else w[0] for w in ws)


def find_game_file(games_dir, query, exts=None):
    """Best file under games_dir (2 levels) for the query words; ambiguity raises with the options."""
    exts = {e.lower().lstrip(".") for e in (exts or GAME_EXT)}
    q = _norm_words(query)
    cands, n = [], 0
    for dp, dns, fns in os.walk(games_dir):
        if dp[len(games_dir):].count(os.sep) >= 2:
            dns[:] = []
        for fn in fns:
            n += 1
            if n > 5000:
                break
            if os.path.splitext(fn)[1].lower().lstrip(".") in exts:
                cands.append(os.path.join(dp, fn))
    full = [c for c in cands if all(w in _norm_words(os.path.splitext(os.path.basename(c))[0]) for w in q)]
    if not full:
        stems = {os.path.splitext(os.path.basename(c))[0]: c for c in cands}
        m = difflib.get_close_matches(" ".join(q), [s.lower() for s in stems], 3, 0.75)
        full = [c for s, c in stems.items() if s.lower() in m]
    if not full:                       # acronyms and run-together names: 'gt4' -> Gran Turismo 4, 'godofwar' -> God of War
        key = "".join(q)
        full = [c for c in cands if key and key in (_acronym(os.path.splitext(os.path.basename(c))[0]), "".join(_norm_words(os.path.splitext(os.path.basename(c))[0])))]
    if not full:
        raise OpError(f"I couldn't find a game matching '{query}' in {games_dir}.")
    exact = [c for c in full if _norm_words(os.path.splitext(os.path.basename(c))[0]) == q]
    if exact:
        return exact[0]
    if len(full) > 1:
        full.sort(key=lambda c: len(os.path.basename(c)))
        if len(full) > 1 and len(os.path.basename(full[1])) - len(os.path.basename(full[0])) < 4:
            raise OpError("Which one? " + "; ".join(os.path.splitext(os.path.basename(c))[0] for c in full[:5]) + ". Say the full title.")
    return full[0]


def resolve_launch(cfg, name, game=None):
    """-> {'exe', 'args', 'label', 'file'}; only things the user configured can ever be launched."""
    g = cfg.get("games") or {}
    emus, lst = g.get("emulators") or {}, g.get("list") or {}
    ek, emu = _ci_get(emus, name)
    gk, entry = _ci_get(lst, name)
    if not emu and not entry:
        known = sorted(set(emus) | set(lst))
        raise OpError(f"'{name}' isn't in my game list yet." + (f" I know: {', '.join(known)}." if known else
                      " Add your games and emulators in config.json under \"games\" (see the README: emulators > exe/args/games_dir, list > exe/file)."))
    file_ = None
    if entry and not emu:
        base = dict(_ci_get(emus, entry.get("emulator", ""))[1] or {}) if entry.get("emulator") else {}
        base["exe"] = entry.get("exe") or base.get("exe", "")
        if "args" in entry:
            base["args"] = entry["args"]
        file_, label, emu = entry.get("file"), gk, base
        if not base["exe"]:
            raise OpError(f"'{gk}' has no exe set in config.json (set exe, or emulator).")
    else:
        label = ek
        if game:
            ge = _ci_get(lst, game)[1]
            if ge and ge.get("file") and (ge.get("emulator", "").lower() in ("", ek.lower())):
                file_ = ge["file"]
                label = f"{ek} with {_ci_get(lst, game)[0]}"
            elif emu.get("games_dir"):
                gd = paths.resolve(emu["games_dir"])
                if not os.path.isdir(gd):
                    raise OpError(f"{ek}'s games_dir ({gd}) isn't reachable right now.")
                file_ = find_game_file(gd, game, emu.get("exts"))
                label = f"{ek} with {os.path.splitext(os.path.basename(file_))[0]}"
            else:
                raise OpError(f"I don't know where {ek}'s games are. Set games > emulators > {ek} > games_dir in config.json, or add the game under games > list.")
    exe = str(emu.get("exe") or "")
    if not exe.lower().endswith(".exe") or not os.path.isfile(exe):
        raise OpError(f"The program path for '{label}' isn't set or isn't there ({exe or 'blank'}). Fix it in config.json under games.")
    if file_ and not os.path.isfile(file_):
        raise OpError(f"The game file isn't there: {file_}")
    args = emu.get("args", ["{game}"] if file_ else [])
    out = []
    for x in args if isinstance(args, list) else []:
        x = str(x)
        if "{game}" in x:
            if not file_:
                continue
            x = x.replace("{game}", file_)
        out.append(x)
    return {"exe": exe, "args": out, "label": label, "file": file_}


def controllers():
    """(count, how). XInput first (Xbox-type pads, no PowerShell); then a Windows device query for DualSense/DualShock/generic pads."""
    if not IS_WIN:
        return 0, "controller detection is Windows only"
    n = 0
    try:
        import ctypes

        class XS(ctypes.Structure):
            _fields_ = [("pkt", ctypes.c_ulong), ("buttons", ctypes.c_ushort), ("lt", ctypes.c_ubyte), ("rt", ctypes.c_ubyte),
                        ("lx", ctypes.c_short), ("ly", ctypes.c_short), ("rx", ctypes.c_short), ("ry", ctypes.c_short)]
        xi = None
        for dll in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
            try:
                xi = getattr(ctypes.windll, dll)
                break
            except OSError:
                continue
        if xi:
            st = XS()
            n = sum(1 for i in range(4) if xi.XInputGetState(i, ctypes.byref(st)) == 0)
    except Exception:
        n = 0
    if n:
        return n, "XInput"
    out = monitor._powershell("$ErrorActionPreference='SilentlyContinue';(Get-PnpDevice -PresentOnly -Class HIDClass,XboxComposite|Where-Object{$_.FriendlyName -match "
                              "'game controller|gamepad|xbox|dualshock|dualsense|wireless controller|joystick|pro controller'}|Select-Object -ExpandProperty FriendlyName) -join '|'", 20).strip()
    names = [x for x in out.split("|") if x]
    return len(names), ("device list: " + ", ".join(names[:2])) if names else "none found"


def _launch_proc(exe, args):
    """Start the program (tests replace this). Never through a shell."""
    kw = {"creationflags": 0x00000008 | 0x00000200} if IS_WIN else {"start_new_session": True}
    subprocess.Popen([exe] + list(args), cwd=os.path.dirname(exe) or None, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)


def controller_line(cfg):
    if (cfg.get("games") or {}).get("controller_check", True) is False:
        return None
    n, how = controllers()
    return f"controller: {n} connected ({how})" if n else "WARNING: no controller detected. Plug in or switch on your pad (or ignore this if you play with keyboard and mouse)"


def mk_game(base, a, cfg, ctx):
    r = resolve_launch(cfg, a.params["name"], a.params.get("game"))
    det = [f"program: {r['exe']}" + (f"  args: {' '.join(r['args'])}" if r["args"] else "")]
    cl = controller_line(cfg)
    if cl:
        det.append(cl)
    det.append("only programs and games you listed in config.json can be launched; nothing is changed or deleted")
    return _job(a, f"Launch {r['label']}", _run_game, details=det, data={"r": r})


def _run_game(job, cfg, progress, cancel):
    r = job.data["r"]
    _launch_proc(r["exe"], r["args"])
    cl = controller_line(cfg)
    return f"Started {r['label']}." + (f"\n({cl})" if cl else "")


# =============================== 25. driver & version inventory (read-only, offline) ===============================
CHIPSET_RE = re.compile(r"chipset|smbus|pci express root|\blpc\b|management engine|serial io|\bgna\b|platform|host bridge|thermal|gpio|amd .*(psp|gpio|i2c)|ryzen|intel.*(dtt|dptf)", re.I)
VIRT_RE = re.compile(r"virtual|miniport|\bwan\b|tunnel|loopback|teredo|isatap|vmware|hyper-v|vpn|remote|kernel debug|bluetooth device|\bpan\b|wi-?fi direct", re.I)


def group_drivers(rows):
    groups = {"Graphics": [], "Network": [], "Audio": [], "Storage controllers": [], "Chipset / platform": [], "Bluetooth": []}
    seen = set()
    for r in rows:
        n, cls = r["name"], r["cls"]
        key = (n, r["ver"])
        if key in seen or VIRT_RE.search(n):
            continue
        g = ("Graphics" if cls == "DISPLAY" else "Network" if cls == "NET" else "Audio" if cls == "MEDIA" else
             "Storage controllers" if cls in ("HDC", "SCSIADAPTER") and re.search(r"nvm|sata|ahci|raid|storage|usb", n, re.I) else
             "Bluetooth" if cls == "BLUETOOTH" and re.search(r"intel|realtek|broadcom|qualcomm|mediatek|radio|adapter", n, re.I) else
             "Chipset / platform" if cls in ("SYSTEM", "USB") and CHIPSET_RE.search(n) else None)
        if g:
            seen.add(key)
            groups[g].append(r)
    return {k: v[:6] for k, v in groups.items() if v}


def render_inventory(s, drivers, nv=None):
    s = s or {}
    L = ["Installed versions on this PC (read-only):", "", f"Windows: {windows_build(s)}" + (f", {s['arch']}" if s.get("arch") else "")]
    if s.get("bios_ver"):
        L.append(f"BIOS: {s.get('bios_vendor', '')} {s['bios_ver']} ({s.get('bios_date') or 'date unknown'})".replace("  ", " "))
    if s.get("board") or s.get("model"):
        L.append(f"Board: {s.get('board') or s.get('model')}")
    gl = gpu_lines(s, nv)
    if gl:
        L += ["", "GPU driver:"] + [f"  {x}" for x in gl]
    for grp, rs in group_drivers(drivers or []).items():
        L += ["", grp + ":"] + [f"  {r['name']}: {r['ver']}" + (f" ({r['date']})" if r["date"] else "") for r in rs]
    if not drivers and IS_WIN:
        L.append("\n(Windows didn't return a driver list.)")
    L += ["", "I'm offline, so I can only tell you what is installed, not whether newer versions exist. Check your GPU/motherboard maker's site or Windows Update for that. I never install or change drivers."]
    return "\n".join(L)


def mk_drivers(base, a, cfg, ctx):
    return _job(a, "List driver and BIOS versions (read-only)", _run_drivers)


def _run_drivers(job, cfg, progress, cancel):
    if not IS_WIN:
        s = gather_specs()
        return ("Driver, chipset and BIOS versions come from Windows, so on this system I can only tell you: " + (s.get("os") or "unknown") +
                ". I'm offline, so I don't guess about newer versions.")
    s = gather_specs()
    drv = parse_drivers(monitor._powershell(DRIVERS_SCRIPT, 60))
    return render_inventory(s, drv, nvidia_driver())


MAKERS = {"why_slow": mk_why_slow, "alerts": mk_alerts, "pc_snapshot": mk_snapshot, "capture_organize": mk_capture, "net_drive_check": mk_net_drive,
          "reminder": mk_reminder, "quick_note": mk_note, "game_launch": mk_game, "driver_inventory": mk_drivers}
