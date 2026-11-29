"""Timers, reminders and quick notes kept in one local JSON file so they survive restarts.

File: <user data dir>\\reminders.json (never inside the app folder). Alerts are shown by the UI as a Sparky bubble only:
no sound, no OS toast. Nothing is ever deleted from disk; a cancelled reminder is just marked cancelled.
Cheap by design: the UI asks pop_due() every ~80 ms, which is one float compare unless something is actually due."""
import datetime
import json
import os
import re
import threading
import time

from . import userdata
from .media import OpError

MAX_PENDING = 20
MAX_NOTES = 500
_lock = threading.RLock()
_db = None
_next_due = [float("inf")]


def _path():
    return os.path.join(userdata.user_dir(), "reminders.json")


def _reset():
    """Forget the in-memory copy (tests / user-dir change)."""
    global _db
    with _lock:
        _db = None
        _next_due[0] = float("inf")


def _load():
    global _db
    with _lock:
        if _db is None:
            try:
                with open(_path(), "r", encoding="utf-8") as f:
                    d = json.load(f)
                if not isinstance(d, dict):
                    d = {}
            except Exception:
                d = {}
            d.setdefault("items", [])
            d.setdefault("notes", [])
            d.setdefault("next_id", 1)
            _db = d
            _recalc()
        return _db


def _save():
    d = _load()
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, _path())
    _recalc()


def _recalc():
    due = [i["due"] for i in (_db or {}).get("items", []) if i.get("status") == "pending"]
    _next_due[0] = min(due) if due else float("inf")


def pending():
    with _lock:
        return sorted((i for i in _load()["items"] if i.get("status") == "pending"), key=lambda i: i["due"])


def fmt_when(due, now=None):
    now = now or time.time()
    d = datetime.datetime.fromtimestamp(due)
    n = datetime.datetime.fromtimestamp(now)
    clock = d.strftime("%I:%M %p").lstrip("0")
    if d.date() == n.date():
        return f"today at {clock}"
    if d.date() == n.date() + datetime.timedelta(days=1):
        return f"tomorrow at {clock}"
    return d.strftime("%a %b %d at ").replace(" 0", " ") + clock


def add(text, due, kind="reminder", now=None):
    """Add a pending item due at epoch `due`. Returns the item."""
    now = now or time.time()
    with _lock:
        d = _load()
        if len([i for i in d["items"] if i.get("status") == "pending"]) >= MAX_PENDING:
            raise OpError(f"That's a lot of reminders and timers already ({MAX_PENDING}). Say 'show my reminders' and cancel one first.")
        if due <= now:
            raise OpError("That time has already passed.")
        for i in d["items"]:       # the same reminder twice in a row is one reminder
            if i.get("status") == "pending" and i["text"].strip().lower() == (text or "Time's up!")[:120].strip().lower() and abs(i["due"] - float(due)) < 90:
                return dict(i, dup=True)
        item = {"id": d["next_id"], "text": (text or "Time's up!")[:120], "due": float(due), "created": now, "kind": kind, "status": "pending"}
        d["next_id"] += 1
        d["items"].append(item)
        d["items"] = [i for i in d["items"] if i.get("status") == "pending"] + [i for i in d["items"] if i.get("status") != "pending"][-60:]
        _save()
        return item


def pop_due(now=None, detail=False):
    """Mark due items done and return their labels (or full dicts with detail=True). Cheap when nothing is due."""
    now = now or time.time()
    if _db is not None and now < _next_due[0]:
        return []
    with _lock:
        d = _load()
        due = [i for i in d["items"] if i.get("status") == "pending" and i["due"] <= now]
        if not due:
            return []
        for i in due:
            i["status"] = "done"
            i["fired"] = now
        _save()
    out = []
    for i in sorted(due, key=lambda i: i["due"]):
        late = now - i["due"]
        label = i["text"] + (f" (was due {fmt_when(i['due'], now)})" if late > 90 else "")
        out.append(dict(i, label=label) if detail else label)
    return out


def cancel(n=None, match=None, everything=False):
    """Cancel by list number (1-based, as 'show my reminders' numbers them), by words in the text, or all. Returns cancelled items."""
    with _lock:
        pend = pending()
        if everything:
            hit = pend
        elif n is not None:
            if not 1 <= n <= len(pend):
                raise OpError(f"I don't have a reminder number {n}. Say 'show my reminders' to see them.")
            hit = [pend[n - 1]]
        elif match:
            words = [w for w in re.findall(r"[a-z0-9]+", match.lower()) if len(w) > 2]
            hit = [i for i in pend if words and all(w in i["text"].lower() for w in words)]
            if not hit:
                raise OpError(f"I couldn't find a reminder about '{match}'. Say 'show my reminders' to see them.")
            hit = hit[:1]
        else:
            raise OpError("Which reminder? Say 'cancel reminder 2' or 'cancel the reminder about the bank'.")
        for i in hit:
            i["status"] = "cancelled"
        if hit:
            _save()
        return hit


def list_text():
    pend = pending()
    if not pend:
        return "No reminders or timers are waiting."
    now = time.time()
    lines = [f"{k}. {i['text']}: {fmt_when(i['due'], now)}" for k, i in enumerate(pend, 1)]
    return "Waiting reminders and timers:\n" + "\n".join(lines) + "\nSay 'cancel reminder 2' to drop one."


# ---------------- quick notes ----------------
def add_note(text, now=None):
    with _lock:
        d = _load()
        if len(d["notes"]) >= MAX_NOTES:
            raise OpError(f"That's {MAX_NOTES} quick notes. Use 'write a note called ...' to make a text file instead.")
        n = {"id": d["next_id"], "text": text.strip()[:500], "t": now or time.time()}
        d["next_id"] += 1
        d["notes"].append(n)
        _save()
        return n


def notes(query=None, limit=15):
    with _lock:
        ns = list(_load()["notes"])
    if query:
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 1]
        ns = [n for n in ns if all(w in n["text"].lower() for w in words)]
    return ns[-limit:]


def notes_text(query=None):
    ns = notes(query)
    if not ns:
        return f"I have no quick notes about '{query}'." if query else "You have no quick notes yet. Say 'quick note: call the bank'."
    lines = [f"- {datetime.datetime.fromtimestamp(n['t']):%b %d}: {n['text']}" for n in ns]
    return ("Quick notes" + (f" about '{query}'" if query else " (newest last)") + ":\n" + "\n".join(lines) + f"\n(Kept in {_path()}.)")



# ---------------- time parsing (used by the rule parser) ----------------
def resolve_clock(hour, minute, ampm=None, day=None, now=None):
    """-> epoch of the next time that clock reads hour:minute. Without am/pm, picks the nearest upcoming reading."""
    now_dt = datetime.datetime.fromtimestamp(now or time.time())
    if not (0 <= minute < 60 and 0 <= hour <= 24):
        raise OpError("That doesn't look like a time of day.")
    hour = hour % 24 if hour == 24 else hour
    if ampm:
        hs = [hour % 12 + (12 if ampm == "pm" else 0)]
    elif hour == 0 or hour > 12:
        hs = [hour]
    else:
        hs = [hour % 12, hour % 12 + 12]
    base = now_dt.date() + (datetime.timedelta(days=1) if day == "tomorrow" else datetime.timedelta(0))
    cands = []
    for h in hs:
        for add_d in (0, 1):
            c = datetime.datetime.combine(base + datetime.timedelta(days=add_d), datetime.time(h, minute))
            if c > now_dt + datetime.timedelta(seconds=30):
                cands.append(c)
    if not cands:
        raise OpError("That time has already passed.")
    return min(cands).timestamp()
