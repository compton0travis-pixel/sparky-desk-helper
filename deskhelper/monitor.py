"""Read-only PC monitoring: CPU (total + per core), RAM, GPU (nvidia-smi), temperatures (LibreHardwareMonitor /
OpenHardwareMonitor WMI, else nvidia-smi + an honest 'CPU temp unavailable'), disks (+ Windows drive health),
network (rates + TCP ping), top processes, uptime and Kernel-Power 41 crashes.

Nothing here changes anything. psutil is used when installed (lazy import); stdlib fallbacks keep it working
without it. External commands are list-form, short-timeout, and run only when a report is asked for; the live
mini-monitor uses `snapshot_light()` (psutil counters + one nvidia-smi call, no PowerShell)."""
import json
import os
import shutil
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from .media import IS_WIN, OpError, fmt_size

WHATS = ("all", "status", "cpu", "ram", "gpu", "temps", "disks", "network", "processes", "uptime", "crashes", "why")
_cache = {}
_lock = threading.Lock()


def _ps():
    try:
        import psutil
        return psutil
    except ImportError:
        return None


def _cached(key, ttl, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def _sh(args, timeout=20):
    from . import tools
    return tools._sh(args, timeout)


def _powershell(script, timeout=25):
    rc, out, _ = _sh(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout)
    return out if rc == 0 else ""


# ---------------- CPU / RAM / uptime ----------------
def cpu(interval=0.3):
    """(total %, [per-core %]) with a short blocking sample."""
    ps = _ps()
    if ps:
        per = ps.cpu_percent(interval=interval, percpu=True)
        return (sum(per) / len(per) if per else 0.0), per
    from . import tools
    t = tools._cpu_load()
    return (t if t is not None else 0.0), []


def ram():
    """(used_bytes, total_bytes, swap_used, swap_total)"""
    ps = _ps()
    if ps:
        m, s = ps.virtual_memory(), ps.swap_memory()
        return m.total - m.available, m.total, s.used, s.total
    from . import tools
    tot, avail = tools._mem()
    return tot - avail, tot, 0, 0


def uptime_s():
    ps = _ps()
    if ps:
        return time.time() - ps.boot_time()
    from . import tools
    return tools._uptime()


def fmt_uptime(s):
    return f"{int(s // 86400)}d {int(s % 86400 // 3600)}h {int(s % 3600 // 60)}m"


# ---------------- GPU ----------------
GPU_FIELDS = "name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw,power.limit,fan.speed"


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_gpu_csv(out):
    gpus = []
    for ln in (out or "").strip().splitlines():
        p = [x.strip() for x in ln.split(",")]
        if len(p) >= 6:
            p += [""] * (8 - len(p))
            gpus.append({"name": p[0], "temp": _num(p[1]), "util": _num(p[2]), "mem_used": _num(p[3]), "mem_total": _num(p[4]),
                         "power": _num(p[5]), "power_limit": _num(p[6]), "fan": _num(p[7])})
    return gpus


def gpus(ttl=0):
    from . import tools
    exe = tools._nvsmi()
    if not exe:
        return None

    def go():
        rc, out, _ = _sh([exe, f"--query-gpu={GPU_FIELDS}", "--format=csv,noheader,nounits"], 8)
        return parse_gpu_csv(out) if rc == 0 else []
    return _cached("gpu", ttl, go) if ttl else go()


def parse_gpu_procs(out):
    procs = []
    for ln in (out or "").strip().splitlines():
        p = [x.strip() for x in ln.split(",")]
        if len(p) >= 3 and p[0].isdigit():
            procs.append((int(p[0]), os.path.basename(p[1].replace("\\", "/")), _num(p[2])))
    return procs


def gpu_procs():
    from . import tools
    exe = tools._nvsmi()
    if not exe:
        return []
    rc, out, _ = _sh([exe, "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"], 8)
    return parse_gpu_procs(out) if rc == 0 else []


# ---------------- temperatures ----------------
LHM_SCRIPT = ("$ErrorActionPreference='SilentlyContinue';foreach($ns in 'root/LibreHardwareMonitor','root/OpenHardwareMonitor')"
              "{$s=Get-CimInstance -Namespace $ns -ClassName Sensor -Filter \"SensorType='Temperature'\";"
              "if($s){$s|Select-Object Name,Value,Identifier|ConvertTo-Json -Compress;break}}")
ACPI_SCRIPT = ("$ErrorActionPreference='SilentlyContinue';(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature|"
               "ForEach-Object{[math]::Round($_.CurrentTemperature/10-273.15,1)}) -join ','")


def parse_lhm(text):
    """JSON from the LibreHardwareMonitor/OpenHardwareMonitor Sensor class -> {'cpu': [(name, C)], 'gpu': [...], 'disk': [...], 'other': [...]}"""
    out = {"cpu": [], "gpu": [], "disk": [], "other": []}
    try:
        data = json.loads(text) if text and text.strip() else []
    except ValueError:
        return out
    if isinstance(data, dict):
        data = [data]
    for s in data:
        try:
            name, val, ident = str(s.get("Name", "")), float(s.get("Value")), str(s.get("Identifier", "")).lower()
        except (TypeError, ValueError):
            continue
        if not (-40 < val < 150):
            continue
        key = ("cpu" if any(k in ident for k in ("/intelcpu", "/amdcpu", "/cpu")) else
               "gpu" if "gpu" in ident else "disk" if any(k in ident for k in ("/hdd", "/nvme", "/ssd")) else "other")
        out[key].append((name, val))
    return out


def temps():
    """{'cpu': [(name, C)], 'gpu': [...], 'disk': [...], 'source': str, 'cpu_note': str|None}"""
    res = {"cpu": [], "gpu": [], "disk": [], "other": [], "source": "", "cpu_note": None}
    ps = _ps()
    if IS_WIN:
        lhm = parse_lhm(_powershell(LHM_SCRIPT, 25))
        if any(lhm.values()):
            res.update(lhm)
            res["source"] = "LibreHardwareMonitor"
        else:
            acpi = _powershell(ACPI_SCRIPT, 20).strip()
            vals = [_num(v) for v in acpi.split(",") if _num(v) is not None and 0 < _num(v) < 130]
            if vals:
                res["other"] = [("ACPI thermal zone", v) for v in vals]
                res["source"] = "Windows ACPI"
    elif ps and hasattr(ps, "sensors_temperatures"):
        try:
            for name, entries in (ps.sensors_temperatures() or {}).items():
                for e in entries:
                    if e.current:
                        res["cpu" if name in ("coretemp", "k10temp", "cpu_thermal") else "other"].append((e.label or name, float(e.current)))
            if res["cpu"] or res["other"]:
                res["source"] = "kernel sensors"
        except Exception:
            pass
    if not res["gpu"]:
        for g in gpus() or []:
            if g["temp"] is not None:
                res["gpu"].append((g["name"], g["temp"]))
                res["source"] = (res["source"] + " + " if res["source"] else "") + "nvidia-smi"
    if not res["cpu"]:
        res["cpu_note"] = ("CPU temp unavailable: Windows doesn't expose it by itself. Run LibreHardwareMonitor "
                           "(or OpenHardwareMonitor) in the background and I'll read it." if IS_WIN else "CPU temp unavailable on this system.")
    return res


# ---------------- disks ----------------
SMART_SCRIPT = ("$ErrorActionPreference='SilentlyContinue';Get-PhysicalDisk|ForEach-Object{$r=$_|Get-StorageReliabilityCounter;"
                "[pscustomobject]@{Name=$_.FriendlyName;Health=[string]$_.HealthStatus;Media=[string]$_.MediaType;"
                "GB=[math]::Round($_.Size/1GB);Temp=$r.Temperature;Wear=$r.Wear;Hours=$r.PowerOnHours}}|ConvertTo-Json -Compress")


def parse_smart(text):
    try:
        data = json.loads(text) if text and text.strip() else []
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [{"name": str(d.get("Name") or "disk"), "health": str(d.get("Health") or "Unknown"), "media": str(d.get("Media") or ""),
             "gb": d.get("GB"), "temp": d.get("Temp"), "wear": d.get("Wear"), "hours": d.get("Hours")} for d in data if isinstance(d, dict)]


def drive_health():
    if not IS_WIN:
        return []
    return _cached("smart", 600, lambda: parse_smart(_powershell(SMART_SCRIPT, 30)))


def volumes():
    from . import tools
    out = []
    for d in tools._drives():
        try:
            u = shutil.disk_usage(d)
            out.append((d.rstrip("\\"), u.free, u.total))
        except OSError:
            pass
    return out


# ---------------- network ----------------
_net = {"t": 0.0, "up": 0, "down": 0}


def net_rates():
    """(up_bytes_s, down_bytes_s) since the previous call; (None, None) on the first call or without psutil."""
    ps = _ps()
    if not ps:
        return None, None
    c, now = ps.net_io_counters(), time.time()
    prev = dict(_net)
    _net.update(t=now, up=c.bytes_sent, down=c.bytes_recv)
    if not prev["t"]:
        return None, None
    dt = max(0.001, now - prev["t"])
    return max(0, c.bytes_sent - prev["up"]) / dt, max(0, c.bytes_recv - prev["down"]) / dt


def ping(host="1.1.1.1", port=53, timeout=2.0):
    """TCP connect time in ms (no ICMP, no admin needed), or None."""
    t = time.perf_counter()
    try:
        socket.create_connection((host, port), timeout).close()
        return (time.perf_counter() - t) * 1000
    except OSError:
        return None


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "unknown"


def _rate(b):
    return "-" if b is None else fmt_size(b) + "/s"


# ---------------- processes ----------------
def top_procs(n=6, sample=0.5):
    """({'cpu': [(name, %)], 'ram': [(name, bytes)]}). Groups by name; CPU% is of the whole machine."""
    ps = _ps()
    cpus, rams = {}, {}
    if ps:
        procs = []
        for p in ps.process_iter(["name"]):
            try:
                p.cpu_percent(None)
                procs.append(p)
            except Exception:
                pass
        time.sleep(sample)
        ncpu = ps.cpu_count() or 1
        for p in procs:
            try:
                nm = p.info.get("name") or "?"
                cpus[nm] = cpus.get(nm, 0.0) + p.cpu_percent(None) / ncpu
                rams[nm] = rams.get(nm, 0) + p.memory_info().rss
            except Exception:
                continue
    else:
        from . import tools
        import re
        if IS_WIN:
            import csv
            rc, out, _ = tools._sh(["tasklist", "/FO", "CSV", "/NH"], 20)
            for row in csv.reader(out.splitlines()):
                if len(row) >= 5:
                    rams[row[0]] = rams.get(row[0], 0) + int(re.sub(r"\D", "", row[4]) or 0) * 1024
        else:
            rc, out, _ = tools._sh(["ps", "-eo", "comm=,rss="], 20)
            for ln in out.splitlines():
                parts = ln.rsplit(None, 1)
                if len(parts) == 2 and parts[1].isdigit():
                    rams[parts[0]] = rams.get(parts[0], 0) + int(parts[1]) * 1024
    if not rams:
        raise OpError("Couldn't read the process list.")
    return {"cpu": sorted(((k, v) for k, v in cpus.items() if v >= 0.1), key=lambda x: -x[1])[:n],
            "ram": sorted(rams.items(), key=lambda x: -x[1])[:n]}


# ---------------- crashes ----------------
def crashes(days=30):
    from . import tools
    if not IS_WIN:
        return None, []
    job = SimpleNamespace(action=SimpleNamespace(params={"days": days}))
    text = tools._run_kernel_power(job, {}, None, None)
    import re
    m = re.search(r": (\d+) in the last", text)
    cnt = int(m.group(1)) if m else 0
    return cnt, ([text.split("Most recent: ")[1]] if "Most recent: " in text else [])


# ---------------- report sections (each returns (lines, flags)) ----------------
def _sec_cpu(ctx):
    tot, per = ctx["cpu"]
    lines = [f"CPU: {tot:.0f}% busy" + (f" across {len(per)} threads" if per else "")]
    if per:
        row = "  ".join(f"{i}:{v:.0f}" for i, v in enumerate(per[:32]))
        lines.append("Per core %: " + row + (" ..." if len(per) > 32 else ""))
    flags = [f"CPU is at {tot:.0f}%"] if tot >= 90 else []
    return lines, flags


def _sec_ram(ctx):
    used, tot, su, st = ctx["ram"]
    lines = [f"RAM: {fmt_size(used)} used of {fmt_size(tot)} ({used / tot:.0%})"]
    if st:
        lines.append(f"Swap/page file: {fmt_size(su)} of {fmt_size(st)}")
    return lines, ([f"RAM is {used / tot:.0%} full"] if used / tot >= 0.9 else [])


def _sec_gpu(ctx):
    g = ctx["gpu"]
    if g is None:
        return ["GPU: nvidia-smi not found (it comes with the NVIDIA driver), so I can't read GPU load."], []
    if not g:
        return ["GPU: nvidia-smi didn't answer."], []
    lines, flags = [], []
    for x in g:
        bits = [f"{x['util']:.0f}% load" if x["util"] is not None else None,
                f"VRAM {x['mem_used']:.0f}/{x['mem_total']:.0f} MB" if x["mem_used"] is not None and x["mem_total"] else None,
                f"{x['temp']:.0f}\u00b0C" if x["temp"] is not None else None,
                (f"{x['power']:.0f}" + (f"/{x['power_limit']:.0f}" if x["power_limit"] else "") + " W") if x["power"] is not None else None,
                f"fan {x['fan']:.0f}%" if x["fan"] is not None else None]
        lines.append(f"GPU {x['name']}: " + ", ".join(b for b in bits if b))
        if x["temp"] is not None and x["temp"] >= 83:
            flags.append(f"GPU is hot ({x['temp']:.0f}\u00b0C)")
        if x["mem_total"] and x["mem_used"] / x["mem_total"] >= 0.95:
            flags.append("GPU memory is nearly full")
    return lines, flags


def _sec_gpu_procs(ctx):
    procs = ctx.get("gpu_procs") or []
    if not procs:
        return ["GPU processes: none reported. (On Windows, nvidia-smi often can't list games and browsers; "
                "Task Manager > Details > 'GPU' column shows them.)"], []
    ps = _ps()
    lines = ["Using the GPU:"]
    for pid, name, mem in sorted(procs, key=lambda x: -(x[2] or 0))[:8]:
        lines.append(f"  {name} (pid {pid})" + (f"  {mem:.0f} MB VRAM" if mem is not None else ""))
    return lines, []


def _sec_temps(ctx):
    t = ctx["temps"]
    lines, flags = [], []
    if t["cpu"]:
        main = max(v for _, v in t["cpu"])
        lines.append(f"CPU temp: {main:.0f}\u00b0C" + (f" (hottest of {len(t['cpu'])} sensors, {t['source']})" if len(t["cpu"]) > 1 else f" ({t['source']})"))
        if main >= 90:
            flags.append(f"CPU is hot ({main:.0f}\u00b0C)")
    else:
        lines.append(t["cpu_note"] or "CPU temp unavailable.")
    for n, v in t["gpu"]:
        lines.append(f"GPU temp: {v:.0f}\u00b0C ({n})")
        if v >= 83:
            flags.append(f"GPU is hot ({v:.0f}\u00b0C)")
    if t["disk"]:
        lines.append("Drive temps: " + ", ".join(f"{n} {v:.0f}\u00b0C" for n, v in t["disk"][:4]))
    if not t["cpu"] and t["other"]:
        lines.append("Board sensors: " + ", ".join(f"{v:.0f}\u00b0C" for _, v in t["other"][:4]))
    return lines, flags


def _sec_disks(ctx):
    lines, flags = [], []
    for name, free, total in ctx["volumes"]:
        pct = (total - free) / total if total else 0
        lines.append(f"{name} {fmt_size(free)} free of {fmt_size(total)} ({pct:.0%} used)")
        if total and free / total < 0.10:
            flags.append(f"{name} is nearly full")
    h = ctx["smart"]
    if h:
        for d in h:
            bits = [d["health"]]
            if d["temp"] not in (None, ""):
                bits.append(f"{d['temp']}\u00b0C")
            if d["wear"] not in (None, ""):
                bits.append(f"{d['wear']}% worn")
            if d["hours"] not in (None, ""):
                bits.append(f"{d['hours']} h on")
            lines.append(f"Drive {d['name']} ({d['media']} {d['gb']} GB): " + ", ".join(bits))
            if d["health"].lower() not in ("healthy", "unknown", ""):
                flags.append(f"drive {d['name']} reports {d['health']}")
    elif IS_WIN:
        lines.append("Drive health: Windows didn't report it (may need admin; smartctl would give full SMART).")
    return lines, flags


def _sec_net(ctx):
    lines, flags = [], []
    ms = ctx["ping"]
    if ms is None:
        lines.append("Internet: not reachable (offline mode still works for everything here)")
        flags.append("no internet")
    else:
        lines.append(f"Internet: reachable, ping {ms:.0f} ms (TCP to 1.1.1.1)")
        if ms > 150:
            flags.append(f"ping is slow ({ms:.0f} ms)")
    up, down = ctx["net_rates"]
    if up is not None:
        lines.append(f"Network now: \u2191 {_rate(up)}  \u2193 {_rate(down)}")
    lines.append(f"This PC's local address: {ctx['ip']}")
    return lines, flags


def _sec_procs(ctx, sort="both"):
    t = ctx["procs"]
    lines = []
    if sort in ("both", "ram"):
        lines.append("Using the most memory:")
        lines += [f"  {fmt_size(v):>9}  {k}" for k, v in t["ram"]]
    if sort in ("both", "cpu") and t["cpu"]:
        lines.append("Using the most CPU:")
        lines += [f"  {v:5.1f}%  {k}" for k, v in t["cpu"]]
    elif sort == "cpu":
        lines.append("Nothing is using noticeable CPU right now.")
    return lines, []


def _sec_uptime(ctx):
    return [f"Uptime: {fmt_uptime(ctx['uptime'])}"], []


def _sec_crashes(ctx):
    cnt, recent = ctx["crashes"]
    if cnt is None:
        return ["Crashes: Kernel-Power events are in the Windows System log, so I can only read them on Windows."], []
    lines = [f"Kernel-Power 41 (unexpected shutdown/restart): {cnt} in the last 30 days"]
    if recent:
        lines.append("Most recent: " + recent[0])
    return lines, ([f"{cnt} unexpected shutdown(s) in 30 days"] if cnt else [])


NEEDS = {"cpu": {"cpu"}, "ram": {"ram"}, "gpu": {"gpu", "gpu_procs"}, "temps": {"temps"}, "disks": {"volumes", "smart"},
         "network": {"ping", "net_rates", "ip"}, "processes": {"procs"}, "uptime": {"uptime"}, "crashes": {"crashes"}}
PLAN = {"status": ["cpu", "ram", "gpu_short", "uptime", "disks_short"],
        "all": ["cpu", "ram", "gpu", "temps", "disks", "network", "processes", "uptime", "crashes"]}
GATHER = {"cpu": lambda: cpu(0.3), "ram": ram, "gpu": lambda: gpus(), "gpu_procs": gpu_procs, "temps": temps,
          "volumes": volumes, "smart": drive_health, "ping": ping, "net_rates": net_rates, "ip": local_ip,
          "procs": lambda: top_procs(6, 0.5), "uptime": uptime_s, "crashes": lambda: crashes(30)}


def _gather(keys):
    keys = list(keys)
    if "net_rates" in keys:
        net_rates()                       # prime the counters; the second read (after the other probes) gives a rate
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {k: ex.submit(GATHER[k]) for k in keys if k != "net_rates"}
        ctx = {}
        for k, f in futs.items():
            try:
                ctx[k] = f.result(timeout=60)
            except Exception:
                ctx[k] = {"cpu": (0.0, []), "ram": (0, 1, 0, 0), "temps": {"cpu": [], "gpu": [], "disk": [], "other": [], "source": "",
                          "cpu_note": "CPU temp unavailable."}, "procs": {"cpu": [], "ram": []}, "crashes": (None, []),
                          "ping": None, "uptime": 0, "volumes": [], "smart": [], "gpu_procs": [], "gpu": [], "ip": "unknown"}.get(k)
    if "net_rates" in keys:
        ctx["net_rates"] = net_rates()
    return ctx


SECTIONS = {"cpu": _sec_cpu, "ram": _sec_ram, "gpu": lambda c: _merge(_sec_gpu(c), _sec_gpu_procs(c)), "temps": _sec_temps,
            "disks": _sec_disks, "network": _sec_net, "processes": _sec_procs, "uptime": _sec_uptime, "crashes": _sec_crashes}


def _merge(a, b):
    return a[0] + b[0], a[1] + b[1]


def report(what="all", sort="both"):
    """Conversational, read-only text report. `what`: all|status|cpu|ram|gpu|temps|disks|network|processes|uptime|crashes."""
    if what not in WHATS:
        raise OpError(f"I can report on: {', '.join(WHATS)}.")
    if what == "status":
        secs = ["cpu", "ram", "gpu", "uptime", "disks"]
    elif what in ("all", "why"):
        secs = PLAN["all"]
    else:
        secs = [what]
    need = set()
    for s in secs:
        need |= NEEDS[s]
    if what == "status":
        need -= {"smart", "gpu_procs"}
    ctx = _gather(need)
    lines, flags = [], []
    for s in secs:
        if what == "status" and s == "cpu":
            tot, _ = ctx["cpu"]
            ls, fl = [f"CPU: {tot:.0f}% busy"], _sec_cpu(ctx)[1]
        elif what == "status" and s == "gpu":
            ls, fl = _sec_gpu(ctx)
        elif s == "processes":
            ls, fl = _sec_procs(ctx, sort)
        elif what == "status" and s == "disks":
            ls, fl = _sec_disks(dict(ctx, smart=[]))
        else:
            ls, fl = SECTIONS[s](ctx)
        lines += ls
        flags += fl
    if what in ("all", "status", "why"):
        head = ("Your PC looks healthy." if not flags else "Heads up: " + "; ".join(flags) + ".")
        if what == "why":
            head = why_lines(ctx, flags) + [""] 
            lines[0:0] = head
            return "\n".join(lines)
        lines.insert(0, head)
    elif flags:
        lines.append("Note: " + "; ".join(flags) + ".")
    return "\n".join(lines)


def why_lines(ctx, flags):
    """Plain-language 'why is it slow / hot' lead-in built only from the readings in ctx."""
    out, causes = [], []
    procs = ctx.get("procs") or {"cpu": [], "ram": []}
    tot = (ctx.get("cpu") or (0, []))[0]
    used, total, _, _ = ctx.get("ram") or (0, 1, 0, 0)
    if tot >= 70 and procs["cpu"]:
        causes.append(f"The CPU is busy ({tot:.0f}%), mostly {procs['cpu'][0][0]} ({procs['cpu'][0][1]:.0f}%).")
    if total and used / total >= 0.85 and procs["ram"]:
        causes.append(f"Memory is nearly full ({used / total * 100:.0f}%), and {procs['ram'][0][0]} uses the most ({fmt_size(procs['ram'][0][1])}); Windows may be swapping to disk.")
    for g in ctx.get("gpu") or []:
        if g["util"] is not None and g["util"] >= 85:
            causes.append(f"The GPU is working hard ({g['util']:.0f}% load).")
        if g["temp"] is not None and g["temp"] >= 83:
            causes.append(f"The GPU is hot ({g['temp']:.0f} C); check fans/airflow and that nothing heavy runs in the background.")
    t = ctx.get("temps") or {}
    for n, v in (t.get("cpu") or []):
        if v >= 90:
            causes.append(f"CPU temperature is {v:.0f} C ({n}).")
            break
    for mp, usedv, tt in ctx.get("volumes") or []:
        if tt and (tt - usedv) / tt < 0.10:
            causes.append(f"Drive {mp} is almost full, which slows Windows down.")
    cnt = (ctx.get("crashes") or (None, []))[0]
    if cnt:
        causes.append(f"{cnt} unexpected shutdown(s) recently; say 'why did my pc crash' for the Event Viewer breakdown.")
    if not (t.get("cpu") or []) and not causes:
        causes_note = " (CPU temperature isn't readable without LibreHardwareMonitor running, so I can't rule out CPU heat.)"
    else:
        causes_note = ""
    if causes:
        out.append("Here's what I can see:")
        out += ["- " + c for c in causes]
    else:
        out.append("Nothing obvious: CPU, memory, GPU, temperatures and disks all look normal right now, so it may be something intermittent. "
                   "Try again while it's slow, or turn on the rolling log ('turn on the rolling log') to catch it." + causes_note)
    out.append("")
    out.append("Full readings:")
    return out


# ---------------- live mini-monitor (cheap) ----------------
def snapshot_light():
    """One fast sample for the 2-second panel: no PowerShell, no process scan. Safe to call from a worker thread."""
    ps = _ps()
    d = {"cpu": None, "ram": None, "gpu": None, "vram": None, "gtemp": None, "up": None, "down": None, "cores": 0}
    if ps:
        per = ps.cpu_percent(interval=None, percpu=True)
        if per:
            d["cpu"], d["cores"] = sum(per) / len(per), len(per)
        m = ps.virtual_memory()
        d["ram"] = m.percent
        d["up"], d["down"] = net_rates()
    else:
        used, tot, _, _ = ram()
        d["ram"] = used / tot * 100
    g = gpus(ttl=2.0)
    if g:
        x = g[0]
        d["gpu"], d["gtemp"] = x["util"], x["temp"]
        if x["mem_total"]:
            d["vram"] = x["mem_used"] / x["mem_total"] * 100
    return d


def prime():
    """Start psutil's non-blocking counters so the first live sample isn't 0."""
    ps = _ps()
    if ps:
        ps.cpu_percent(interval=None, percpu=True)
        net_rates()
