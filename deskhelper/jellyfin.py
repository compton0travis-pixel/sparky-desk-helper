"""Optional Jellyfin API helper (beta). URL and key live in user.json, never in the app folder.
The key is only ever sent in the Authorization header and is never printed or logged.

Remote playback is a small set of primitives (search, episodes, devices, play, control, open)
that the local model can compose into a plan. Nothing here runs until the user confirms, except
the read-only lookups used to build that plan."""
import json
import os
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

from . import userdata
from .media import IS_WIN, OpError, fmt_time, run_capture
from .runner import Job

TICKS = 10_000_000
ITEM_TYPES = {"movie": "Movie", "series": "Series", "episode": "Episode", "audio": "Audio"}


def configured():
    u = userdata.load()
    return bool(u.get("jellyfin_url") and u.get("jellyfin_key"))


def _require():
    if not configured():
        raise OpError("Jellyfin isn't set up yet. Use the tray/right-click menu: 'Jellyfin setup...'.")


def _req(method, path, timeout=8, query=None, body=None):
    u = userdata.load()
    url, key = u.get("jellyfin_url", "").rstrip("/"), u.get("jellyfin_key", "")
    if not url or not key:
        raise OpError("Jellyfin isn't set up yet. Use the tray/right-click menu: 'Jellyfin setup...'.")
    if query:
        path = path + ("&" if "?" in path else "?") + urllib.parse.urlencode(query, doseq=True)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f'MediaBrowser Token="{key}"', "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise OpError(f"Jellyfin said HTTP {e.code} for {path.split('?')[0]}.")
    except OpError:
        raise
    except Exception as e:
        raise OpError(f"Couldn't reach Jellyfin ({type(e).__name__}). Is the server running?")


def _norm(p):
    return os.path.normcase(os.path.normpath(str(p))).replace("\\", "/").lower()


def playing_paths():
    sessions = _req("GET", "/Sessions")
    out = []
    for s in sessions if isinstance(sessions, list) else []:
        item = s.get("NowPlayingItem") or {}
        if item.get("Path"):
            out.append(_norm(item["Path"]))
    return out


def is_playing(path):
    """True/False, or None when Jellyfin isn't configured. Raises OpError if configured but unreachable
    (callers treat that as 'don't touch the file')."""
    if not configured():
        return None
    return _norm(path) in playing_paths()


def refresh_library():
    if playing_paths():
        raise OpError("Someone is watching something right now, so I won't trigger a full library scan. Try again later.")
    _req("POST", "/Library/Refresh")
    return "Asked Jellyfin to rescan the library."


# ---------- title / device matching ----------
def _norm_title(s):
    s = re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()
    if s.startswith("the "):
        s = s[4:]
    return s


def fuzzy_score(query, name):
    import difflib
    q, n = _norm_title(query), _norm_title(name)
    if not q or not n:
        return 0.0
    r = difflib.SequenceMatcher(None, q, n).ratio()
    if q == n:
        return 1.0
    if q in n or n in q:
        r = max(r, 0.92 if min(len(q), len(n)) >= 4 else 0.8)
    qt, nt = set(q.split()), set(n.split())
    if qt and qt <= nt:
        r = max(r, 0.85)
    return r


def fuzzy_pick(query, items, name_of, cutoff=0.55):
    """Return (best_item, score, runners_up)."""
    ranked = sorted(((fuzzy_score(query, name_of(it)), it) for it in items), key=lambda x: -x[0])
    if not ranked or ranked[0][0] < cutoff:
        return None, 0.0, ranked[:5]
    return ranked[0][1], ranked[0][0], ranked[:5]


def _label_item(it):
    if not it:
        return "that title"
    name = it.get("Name") or "Untitled"
    year = it.get("ProductionYear")
    typ = it.get("Type") or ""
    if typ == "Episode":
        s, e = it.get("ParentIndexNumber"), it.get("IndexNumber")
        show = it.get("SeriesName") or ""
        se = f" S{s:02d}E{e:02d}" if s and e else ""
        return f"{show}{se} – {name}".strip(" –")
    return f"{name} ({year})" if year else name


def _session_names(s):
    names = [s.get("DeviceName") or "", s.get("Client") or "", s.get("DeviceId") or ""]
    ep = s.get("RemoteEndPoint") or ""
    if ep:
        names.append(ep)
        names.append(ep.split(":")[0])
    return [n for n in names if n]


def _session_label(s):
    name = s.get("DeviceName") or s.get("Client") or "device"
    ep = (s.get("RemoteEndPoint") or "").split(":")[0]
    if ep and ep not in name:
        return f"{name} ({ep})"
    return name


# ---------- primitives ----------
def search_items(query="", typ="all", genre=None, random=False, limit=8):
    _require()
    q = {"Recursive": "true", "Limit": str(int(limit or 8)),
         "Fields": "Path,RunTimeTicks,Genres,ProductionYear,SeriesName,IndexNumber,ParentIndexNumber"}
    if typ and typ != "all" and typ in ITEM_TYPES:
        q["IncludeItemTypes"] = ITEM_TYPES[typ]
    if query:
        q["searchTerm"] = query
    if genre:
        q["Genres"] = genre
    if random:
        q["SortBy"] = "Random"
    data = _req("GET", "/Items", query=q) or {}
    items = data.get("Items") if isinstance(data, dict) else data
    return list(items or [])


def pick_item(query, typ="all", genre=None, random=False):
    items = search_items(query, typ, genre, random=random, limit=15)
    if not items:
        raise OpError(f"I couldn't find anything in Jellyfin matching '{query or typ or genre}'."
                      if (query or typ or genre) else "Jellyfin didn't return any titles.")
    if random and not query:
        return secrets.choice(items)
    if query:
        best, score, _ = fuzzy_pick(query, items, lambda i: i.get("Name") or "")
        if best is None and typ in (None, "all", "series", "episode"):
            best, score, _ = fuzzy_pick(query, items, lambda i: (i.get("SeriesName") or "") + " " + (i.get("Name") or ""))
        if best is None:
            names = ", ".join((i.get("Name") or "?") for i in items[:5])
            raise OpError(f"I couldn't find a close match for '{query}' in Jellyfin. Closest: {names}." if names else
                          f"I couldn't find anything in Jellyfin matching '{query}'.")
        return best
    return items[0]


def get_episodes(series, random=False, next_up=False, limit=8):
    show = pick_item(series, typ="series")
    sid = show.get("Id")
    if not sid:
        raise OpError(f"Jellyfin didn't give an id for {_label_item(show)}.")
    if next_up:
        data = _req("GET", "/Shows/NextUp", query={"SeriesId": sid, "Limit": str(int(limit or 8)),
                                                    "Fields": "Path,RunTimeTicks,SeriesName,IndexNumber,ParentIndexNumber"}) or {}
        eps = list((data.get("Items") if isinstance(data, dict) else data) or [])
        if not eps:
            raise OpError(f"No 'next up' episode for {_label_item(show)}. The series may be finished, or nothing has been watched yet.")
        return show, (secrets.choice(eps) if random else eps[0]), eps
    data = _req("GET", f"/Shows/{urllib.parse.quote(str(sid))}/Episodes",
                query={"Fields": "Path,RunTimeTicks,SeriesName,IndexNumber,ParentIndexNumber"}) or {}
    eps = list((data.get("Items") if isinstance(data, dict) else data) or [])
    if not eps:
        raise OpError(f"I couldn't find episodes for {_label_item(show)}.")
    return show, (secrets.choice(eps) if random else eps[0]), eps[: max(1, int(limit or 8))]


def list_sessions():
    _require()
    sessions = _req("GET", "/Sessions")
    return list(sessions or []) if isinstance(sessions, list) else []


def pick_session(device=None):
    sessions = list_sessions()
    if not sessions:
        want = f" on {device}" if device else ""
        raise OpError(
            f"I don't see any active Jellyfin session{want}. Open the Jellyfin app on the TV "
            "(or cast to it once from the phone or computer) so it shows up as a target, then ask me again."
        )
    if not device:
        if len(sessions) == 1:
            return sessions[0]
        labels = ", ".join(_session_label(s) for s in sessions[:6])
        raise OpError(f"There are several devices ({labels}). Say which one, e.g. 'on the living room TV'.")
    q = device
    # "my TV" / "the tv" / "chromecast"
    q = re.sub(r"^(the|my|our)\s+", "", q.strip(), flags=re.I)
    best, score, _ = fuzzy_pick(q, sessions, lambda s: " ".join(_session_names(s)))
    # generic "tv" should prefer a device whose name contains tv
    if _norm_title(q) in {"tv", "television"}:
        tvs = [s for s in sessions if "tv" in " ".join(_session_names(s)).lower()]
        if len(tvs) == 1:
            return tvs[0]
        if tvs and (best is None or "tv" not in " ".join(_session_names(best)).lower()):
            return tvs[0]
    if best is None:
        labels = ", ".join(_session_label(s) for s in sessions[:6])
        raise OpError(
            f"I don't see a Jellyfin session matching '{device}'. "
            f"What's connected: {labels}. If the TV isn't listed, open Jellyfin on it (or cast once from the app) and try again."
        )
    return best


def play(item_id, session_id, start_seconds=None):
    q = {"playCommand": "PlayNow", "itemIds": item_id}
    if start_seconds:
        q["startPositionTicks"] = str(int(float(start_seconds) * TICKS))
    _req("POST", f"/Sessions/{urllib.parse.quote(str(session_id))}/Playing", query=q)
    return "Playing."


def control(session_id, action, start_seconds=None):
    sid = urllib.parse.quote(str(session_id))
    if action == "pause":
        _req("POST", f"/Sessions/{sid}/Playing/Pause")
        return "Paused."
    if action in ("resume", "unpause"):
        _req("POST", f"/Sessions/{sid}/Playing/Unpause")
        return "Resumed."
    if action == "stop":
        _req("POST", f"/Sessions/{sid}/Playing/Stop")
        return "Stopped."
    if action == "seek":
        if start_seconds is None:
            raise OpError("Seek needs a time, e.g. 'seek to 35 minutes'.")
        _req("POST", f"/Sessions/{sid}/Playing/Seek",
             query={"seekPositionTicks": str(int(float(start_seconds) * TICKS))})
        return f"Jumped to {fmt_time(start_seconds)}."
    raise OpError(f"I don't have a '{action}' playback command.")


# ---------- open the local UI ----------
_open_url = webbrowser.open   # tests may replace this


def default_ui_url():
    u = (userdata.load().get("jellyfin_url") or "").rstrip("/")
    return u or "http://127.0.0.1:8096"


def ui_reachable(url=None, timeout=1.2):
    url = url or default_ui_url()
    try:
        p = urllib.parse.urlparse(url)
        host, port = p.hostname or "127.0.0.1", p.port or (443 if p.scheme == "https" else 80)
        if p.scheme in ("http", "") and (p.port == 8096 or not p.port) and not p.path.strip("/"):
            port = p.port or 8096
        s = socket.create_connection((host, port), timeout)
        s.close()
        return True
    except OSError:
        return False


def _try_start_server():
    """Best-effort start of a local Jellyfin process/service. Never throws on failure."""
    tried = []
    if IS_WIN:
        for args, label in ((["sc", "start", "JellyfinServer"], "JellyfinServer service"),
                            (["net", "start", "JellyfinServer"], "JellyfinServer service")):
            try:
                rc, out, err = run_capture(args, {}, timeout=8, low_priority=False)
                tried.append(label)
                if rc == 0 or "already" in (out + err).lower():
                    return tried, True
            except Exception:
                tried.append(label)
        for exe in (os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Jellyfin", "Server", "jellyfin.exe"),
                    os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Jellyfin", "Server", "jellyfin.exe")):
            if os.path.isfile(exe):
                tried.append(exe)
                try:
                    import subprocess
                    kw = {"creationflags": 0x08000000} if IS_WIN else {}
                    subprocess.Popen([exe], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
                    return tried, True
                except Exception:
                    pass
    else:
        for cmd in (["systemctl", "--user", "start", "jellyfin"], ["jellyfin"]):
            exe = cmd[0]
            import shutil
            if shutil.which(exe):
                tried.append(exe)
                try:
                    import subprocess
                    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return tried, True
                except Exception:
                    pass
    return tried, False


# ---------- planning / running ----------
def _fmt_search(items, header):
    if not items:
        return header + "\nNothing matched."
    lines = [header]
    for it in items[:12]:
        lines.append("  " + _label_item(it) + (f"  [{it.get('Type')}]" if it.get("Type") else ""))
    if len(items) > 12:
        lines.append(f"  ...and {len(items) - 12} more")
    return "\n".join(lines)


def _run_search(job, cfg, progress, cancel):
    p = job.action.params
    items = search_items(p.get("query") or "", p.get("type") or "all", p.get("genre"), p.get("random", False), p.get("limit") or 8)
    who = p.get("query") or p.get("genre") or (p.get("type") if p.get("type") != "all" else "the library")
    return _fmt_search(items, f"Jellyfin matches for '{who}':")


def _run_episodes(job, cfg, progress, cancel):
    p = job.action.params
    show, pick, eps = get_episodes(p["series"], p.get("random", False), p.get("next", False), p.get("limit") or 8)
    if p.get("random"):
        return f"Random episode of {_label_item(show)}: {_label_item(pick)}.\nSay 'play that on the TV' (or name a device) when you want it on a screen."
    if p.get("next"):
        return f"Next up for {_label_item(show)}: {_label_item(pick)}."
    return _fmt_search(eps, f"Episodes of {_label_item(show)} (first {len(eps)}):")


def _run_devices(job, cfg, progress, cancel):
    sessions = list_sessions()
    if not sessions:
        return ("No active Jellyfin sessions. Open the Jellyfin app on the TV "
                "(or cast to it once from the phone or computer) so it shows up as a target.")
    lines = [f"{len(sessions)} device(s) connected to Jellyfin:"]
    for s in sessions:
        now = s.get("NowPlayingItem")
        extra = f" — playing {_label_item(now)}" if now else ""
        lines.append("  " + _session_label(s) + extra)
    return "\n".join(lines)


def _run_play(job, cfg, progress, cancel):
    r = job.resolved
    play(r["item_id"], r["session_id"], r.get("start_seconds"))
    where, title = r["device_label"], r["item_label"]
    start = r.get("start_seconds")
    return f"Playing {title} on {where}" + (f", from {fmt_time(start)}" if start else "") + "."


def _run_control(job, cfg, progress, cancel):
    r = job.resolved
    return control(r["session_id"], r["action"], r.get("start_seconds")) + f" ({r['device_label']})"


def _run_open(job, cfg, progress, cancel):
    url = job.action.params.get("url") or default_ui_url()
    started = False
    if not ui_reachable(url):
        _try_start_server()
        started = True
        for _ in range(8):
            time.sleep(0.4)
            if ui_reachable(url):
                break
    try:
        _open_url(url)
    except Exception as e:
        raise OpError(f"Couldn't open a browser at {url} ({type(e).__name__}).")
    if started and ui_reachable(url):
        return f"Started Jellyfin and opened {url}."
    if started:
        return (f"Opened {url}, but the server still isn't answering. "
                "Start Jellyfin on this PC if it isn't a service, then refresh the page.")
    return f"Opened {url}."


def _resolve_play(actions):
    """Walk a short list of primitives and bind a concrete play/control target."""
    found = None
    series = None
    random_pick = False
    device = None
    start = None
    typ = "all"
    genre = None
    query = None
    item_id = None
    ctrl = None
    open_it = False
    for a in actions:
        p = a.params
        if a.op == "search_library":
            query = p.get("query") or query
            typ = p.get("type") or typ
            genre = p.get("genre") or genre
            random_pick = p.get("random", False) or random_pick
            found = pick_item(query or "", typ, genre, random=random_pick)
        elif a.op == "get_episodes":
            series, found, _ = get_episodes(p["series"], p.get("random", False), p.get("next", False), p.get("limit") or 8)
            random_pick = p.get("random", False) or random_pick
        elif a.op == "play_on_device":
            device = p.get("device") or device
            start = p["start_seconds"] if "start_seconds" in p else start
            item_id = p.get("item_id") or item_id
            query = p.get("query") or query
            typ = p.get("type") or typ
            random_pick = p.get("random", False) or random_pick
            if p.get("item_id") and not found:
                found = {"Id": p["item_id"], "Name": p.get("query") or "that title"}
        elif a.op == "control_device":
            ctrl = p["action"]
            device = p.get("device") or device
            start = p["start_seconds"] if "start_seconds" in p else start
        elif a.op == "open_jellyfin":
            open_it = True
        elif a.op == "list_devices":
            pass
    if item_id and not found:
        found = {"Id": item_id, "Name": query or "that title"}
    if found is None and query:
        if typ == "episode" or random_pick and typ == "series":
            series, found, _ = get_episodes(query, random=random_pick, next_up=False)
        else:
            found = pick_item(query, typ, genre, random=random_pick)
    return {"found": found, "device": device, "start": start, "ctrl": ctrl, "open": open_it,
            "random": random_pick, "series": series}


def build_jobs(actions, cfg):
    """Turn one or more Jellyfin primitives into previewable jobs. Read-only lookups run now
    so the plan can name the real title and device; playback waits for confirmation."""
    actions = list(actions)
    notes = []
    # a plan that only reads (search / list / episodes without play or control) is a single runner job
    mutating = [a for a in actions if a.op in ("play_on_device", "control_device", "open_jellyfin")]
    if not mutating:
        jobs = []
        for a in actions:
            if a.op == "search_library":
                q = a.params.get("query") or a.params.get("genre") or "the library"
                jobs.append(Job(None, a, None, f"Search Jellyfin for '{q}' (read-only)", runner=_run_search))
            elif a.op == "get_episodes":
                kind = "next up" if a.params.get("next") else ("a random episode" if a.params.get("random") else "episodes")
                jobs.append(Job(None, a, None, f"Look up {kind} of {a.params['series']} (read-only)", runner=_run_episodes))
            elif a.op == "list_devices":
                jobs.append(Job(None, a, None, "List devices with an active Jellyfin session (read-only)", runner=_run_devices))
        if not jobs:
            raise OpError("I didn't get a Jellyfin action I can run.")
        return jobs, notes

    info = _resolve_play(actions)
    jobs = []
    if info["open"] and not (info["found"] or info["ctrl"]):
        url = default_ui_url()
        up = ui_reachable(url)
        jobs.append(Job(None, actions[-1], None,
                        f"Open Jellyfin at {url}" + (" (server looks like it's running)" if up else
                        " (the server isn't answering; I'll try to start it, then open the page)"),
                        runner=_run_open, details=[] if up else ["If it still doesn't load, start Jellyfin on this PC yourself."]))
        return jobs, notes

    session = pick_session(info["device"])
    if info["ctrl"] and not info["found"]:
        a = next(a for a in actions if a.op == "control_device")
        j = Job(None, a, None,
                f"{info['ctrl'].capitalize()} playback on {_session_label(session)}" +
                (f" at {fmt_time(info['start'])}" if info["ctrl"] == "seek" and info["start"] is not None else ""),
                runner=_run_control)
        j.resolved = {"session_id": session.get("Id"), "device_label": _session_label(session),
                      "action": info["ctrl"], "start_seconds": info["start"]}
        if not j.resolved["session_id"]:
            raise OpError("That Jellyfin session didn't include an id; I won't guess.")
        return [j], notes

    if not info["found"] or not info["found"].get("Id"):
        raise OpError("I need a title to play. Try 'play <name> on the TV', or search Jellyfin first.")
    start = info["start"]
    label = _label_item(info["found"])
    where = _session_label(session)
    summary = f"Play {label} on {where}" + (f", starting at {fmt_time(start)}" if start else "")
    if info["random"]:
        notes.append("This one was picked at random from what matched.")
    a = next((a for a in actions if a.op == "play_on_device"), actions[-1])
    j = Job(None, a, None, summary, runner=_run_play,
            details=["I'll send this to the existing Jellyfin session on that device.",
                     "Nothing in your library is changed."])
    j.resolved = {"item_id": info["found"]["Id"], "item_label": label,
                  "session_id": session.get("Id"), "device_label": where, "start_seconds": start}
    if not j.resolved["session_id"]:
        raise OpError("That Jellyfin session didn't include an id; I won't guess.")
    return [j], notes
