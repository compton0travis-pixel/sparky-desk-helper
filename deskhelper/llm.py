"""Optional small local model (Ollama HTTP API). It only translates a request into one JSON action
from the fixed whitelist; the result is validated by ops.validate() and never run as a command."""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request

from . import userdata
from .media import IS_WIN, OpError
from .ops import FILTERS, FS_OPS, JF_OPS, LIBRARY_OPS, RENAME_MODES, SPEC, TOOL_OPS, ValidationError, validate

_started = {"t": 0}


class ChatReply(str):
    """A conversational answer from the model (display only; never executed)."""


_CLAIM_VERBS = (r"created|saved|moved|copied|renamed|deleted|removed|opened|written|wrote|organi[sz]ed|sorted|made|sent|installed|launched|started|"
                r"set up|scheduled|transcribed|exported|downloaded|uploaded|finished|completed|cleaned|emptied|backed up|wiped|formatted|shut down|turned off|restarted")
_ING = r"creating|saving|moving|copying|renaming|deleting|removing|opening|writing|organi[sz]ing|sorting|making|sending|installing|launching|starting|exporting|downloading|backing up"
CLAIM = re.compile(
    r"\bi(?:'ve|\s+have|\s+had)?\s+(?:just\s+|now\s+|already\s+|successfully\s+)?(?:" + _CLAIM_VERBS + r")\b"
    r"|\bi(?:'ll|\s+will|\s+can\s+now)\s+(?:go\s+ahead\s+and\s+)?(?:create|save|move|copy|rename|delete|remove|open|write|organi[sz]e|sort|make|send|install|launch|start|set up|schedule|export|take|do|handle|transcribe|download|clean)\b"
    r"|\bi(?:'m|\s+am)\s+(?:now\s+)?(?:" + _ING + r")\b"
    r"|\b(?:has|have|is|are|should be|will be|was|were)\s+(?:now\s+|already\s+)?(?:been\s+)?(?:saved|created|moved|copied|renamed|deleted|opened|written|on your desktop|in your (?:desktop|documents|downloads|folder))\b"
    r"|\bi(?:'ve|\s+have|\s+had)?\s+(?:just\s+|now\s+|already\s+|successfully\s+)?(?:set|turned|switched|enabled|disabled|added|noted|updated|fixed|changed|ran|run|checked|rebooted|stored|logged|recorded|killed|closed|cancell?ed|cleared|put|scanned|restored|reset|paused|stopped|muted|configured|applied|installed)\b"
    r"|\bi(?:'ll|\s+will|\s+shall)\s+(?:go\s+ahead\s+and\s+|now\s+|just\s+)?(?:restart|reboot|shut|turn|switch|enable|disable|set|add|remind|update|fix|change|run|check|close|kill|clear|cancel|note|log|record|scan|reset|pause|stop|mute|configure|apply|ping|alert|notify|let you know|tell you when|watch|monitor|keep an eye)\b"
    r"|\byes,?\s+i\s+(?:did|have|do|already|just)\b|\bi\s+(?:did|have)\s+(?:that|it|so)\b|\bi\s+already\s+(?:did|have|took|ran|set)\b"
    r"|\bhere(?:'s|\s+is)\s+your\s+(?:file|transcript|document|copy)\b|\bon your desktop\b|\bonce you(?:'ve|\s+have)?\s+finished\b|\ball set\b|\b(?:done|finished)\s*[.!]",
    re.I)
CAN_LIE = re.compile(
    r"\b(?:i\s+can|i'm\s+able\s+to|i\s+am\s+able\s+to|i\s+will\s+be\s+able\s+to|yes,?\s+i\s+can)\b.*?\b(?:delete|erase|overwrite|format|install|uninstall|browse|search the web|go online|access the internet|email|download|registry|change (?:your )?(?:system )?settings|take (?:a )?screenshots?|watch your screen)\b", re.I)
DRIVER_CLAIM = re.compile(
    r"\b(?:drivers?|firmware|bios|gpu|graphics|nvidia|amd|intel|windows|software)\b[^.!?\n]*?\b(?:up[- ]to[- ]date|up2date|(?:the )?latest|newest|most recent|fully updated|current version|no (?:newer|updates?))\b"
    r"|\b(?:up[- ]to[- ]date|(?:the )?latest|newest|most recent)\b[^.!?\n]*?\b(?:drivers?|firmware|bios)\b", re.I)
_CANT = re.compile(r"\b(?:can'?t|cannot|can not|don'?t|do not|unable|not able|won'?t|no way to|i have no)\b", re.I)
HONEST_FALLBACK = ("I can't do that from chat. I only act through my tools, and each one shows you a plan first, so nothing happens unless you see it and say yes. "
                   "Ask for it directly (for example 'save our chat to my desktop'), or type help to see what I can really do.")


def honest(reply):
    """Post-filter for model chat. No tool ran, so drop any sentence that claims an action happened or promises one,
    and any claim of a capability I don't have. Returns (clean text, removed_count)."""
    parts = re.split(r"(?<=[.!?])\s+|\n+", str(reply).strip())
    keep, dropped = [], 0
    for sent in parts:
        if sent and (CLAIM.search(sent) or CAN_LIE.search(sent) or (DRIVER_CLAIM.search(sent) and not _CANT.search(sent))):
            dropped += 1
        elif sent:
            keep.append(sent)
    text = " ".join(keep).strip()
    if dropped and not text:
        return HONEST_FALLBACK, dropped
    if dropped:
        text += " (Nothing was actually done: I only act through my tools, with a plan you confirm first.)"
    return text, dropped


def clean_reply(s, limit=600):
    s = "".join(c for c in str(s) if c == "\n" or c >= " ")
    s = s.strip()
    s, _ = honest(s)
    return (s[:limit].rstrip() + "...") if len(s) > limit else s


def _get(cfg, path, timeout=1.5):
    with urllib.request.urlopen(cfg["ollama_url"].rstrip("/") + path, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _bare(name):
    n = (name or "").strip().lower()
    return n[:-7] if n.endswith(":latest") else n


def _tag_names(tags):
    out = []
    for m in tags.get("models") or []:
        for k in ("name", "model"):
            n = (m.get(k) or "").strip()
            if n and n not in out:
                out.append(n)
    return out


def _same_model(want, name):
    a, b = _bare(want), _bare(name)
    return a == b or b.startswith(a + "-") or a.startswith(b + "-")


def _pick_qwen(names):
    q = [n for n in names if _bare(n).startswith("qwen2.5")]
    def rank(n):
        s = _bare(n)
        if "3b-instruct" in s:
            return 0
        if "7b-instruct" in s:
            return 1
        if "instruct" in s:
            return 2
        return 3
    return sorted(q, key=rank)[0] if q else None


def resolve_model(cfg, log=False):
    """Re-check Ollama now (never trust a startup-only result).
    Returns (status, detail, resolved_model_or_None). If the configured model is missing,
    fall back to any installed qwen2.5. Optionally logs the decision (no secrets)."""
    if not cfg.get("use_llm", True):
        if log:
            userdata.log("llm: disabled (use_llm is off)")
        return "disabled", "AI helper is turned off in config.json", None
    want = (cfg.get("model") or "").strip()
    try:
        tags = _get(cfg, "/api/tags", timeout=1.5)
        names = _tag_names(tags)
    except Exception as e:
        msg = f"Ollama isn't running ({type(e).__name__})"
        if log:
            userdata.log(f"llm: offline want={want} err={type(e).__name__}")
        return "offline", "Ollama isn't running", None
    chosen, why = None, ""
    for n in names:
        if _same_model(want, n):
            chosen, why = n, "configured"
            break
    if not chosen:
        fb = _pick_qwen(names)
        if fb:
            chosen, why = fb, f"fallback (configured {want} isn't pulled)"
    if chosen:
        cfg["_resolved_model"] = chosen
        if log:
            userdata.log(f"llm: ready using={chosen} {why} want={want} installed={len(names)}")
        return "ready", chosen, chosen
    detail = f"model {want} isn't pulled yet (run: ollama pull {want})" if want else "no model is pulled yet"
    if log:
        userdata.log(f"llm: nomodel want={want} installed={names[:8]}")
    return "nomodel", detail, None


def status(cfg):
    """('ready'|'nomodel'|'offline'|'disabled', detail). Re-checks /api/tags every call (1.5s timeout)."""
    st, detail, _ = resolve_model(cfg, log=False)
    return st, detail


def autostart(cfg):
    """Start `ollama serve` hidden if the binary exists and nothing answers. Returns True if it came up."""
    if not cfg.get("ollama_autostart", True):
        return False
    exe = shutil.which("ollama")
    if not exe or time.time() - _started["t"] < 20:
        return False
    _started["t"] = time.time()
    kw = {"creationflags": 0x08000000 | 0x00004000} if IS_WIN else {}
    try:
        subprocess.Popen([exe, "serve"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    except Exception:
        return False
    for _ in range(20):
        time.sleep(0.5)
        if status(cfg)[0] != "offline":
            return True
    return False


def _system_prompt():
    lines = []
    for name, (kinds, params, help_) in SPEC.items():
        if name in LIBRARY_OPS:
            continue
        ps = ", ".join(f"{k}{'' if req else '?'}" for k, (_, req, _) in params.items())
        lines.append(f'- {name}({ps})' + (f': {help_}' if name not in TOOL_OPS or name in JF_OPS or name in FS_OPS else ""))
    return (
        "You turn a user's request into ONE JSON action. Output only JSON: "
        '{"op": <name>, "params": {...}}. If it is a general question or chit-chat, output {"op":"chat","reply":"<short answer, 2 sentences max>"}. '
        'If it is a task none of the ops fit, output {"op": "none"}.\n'
        "Allowed ops (params ending in ? are optional):\n" + "\n".join(lines) + "\n"
        "Rules: times are seconds as numbers. speed factor 0.5 = half speed, 2 = double. resize uses short_side for "
        "'1080p'. ratio looks like \"16:9\". rotate degrees are clockwise 90/180/270. bulk_rename modes: "
        + ", ".join(sorted(RENAME_MODES)) + ". image_filter names: " + ", ".join(sorted(FILTERS)) + ". Never output commands.\n"
        "Examples:\n"
        'make it half as fast -> {"op":"speed","params":{"factor":0.5}}\n'
        'square crop for instagram -> {"op":"crop_aspect","params":{"ratio":"1:1"}}\n'
        'shrink it so I can email it, 10 megs max -> {"op":"compress","params":{"target_mb":10}}\n'
        'just give me the sound -> {"op":"extract_audio","params":{"format":"mp3"}}\n'
        'turn it into a gif from 5s to 9s -> {"op":"gif","params":{"start":5,"end":9}}\n'
        'how is my pc doing -> {"op":"pc_health","params":{"what":"all"}}\n'
        'what is using my gpu -> {"op":"pc_health","params":{"what":"gpu"}}\n'
        'is my cpu maxed out -> {"op":"pc_health","params":{"what":"cpu"}}\n'
        'are my drives healthy -> {"op":"pc_health","params":{"what":"disks"}}\n'
        'put this on youtube shorts -> {"op":"shorts","params":{}}\n'
        'make the filenames all lowercase -> {"op":"bulk_rename","params":{"mode":"lower"}}\n'
        'ding me in a quarter hour -> {"op":"timer","params":{"seconds":900}}\n'
        'what is the capital of France -> {"op":"chat","reply":"Paris."}\nFor Jellyfin, compose one or more of: search_library(query?, type=movie|series|episode|audio|all?, genre?, random?, limit?), get_episodes(series, random?, next?, limit?), list_devices(), play_on_device(item_id?, query?, device?, start_seconds?, type?, random?), control_device(action=pause|resume|stop|seek, device?, start_seconds?), open_jellyfin(). Use {"ops":[...]} when more than one step is needed. Never invent item ids; leave item_id out and set query/series. start_seconds is seconds from the start (35 minutes = 2100).\nplay interstellar at 35 minutes on the tv -> {"ops":[{"op":"search_library","params":{"query":"interstellar","type":"movie"}},{"op":"play_on_device","params":{"device":"tv","start_seconds":2100}}]}\na random episode of supernatural on the living room tv -> {"ops":[{"op":"get_episodes","params":{"series":"supernatural","random":true}},{"op":"play_on_device","params":{"device":"living room tv"}}]}\npause the tv -> {"op":"control_device","params":{"action":"pause","device":"tv"}}\nFiles: paths may be like F:\\Documents or a known folder name (desktop, downloads, documents); omit path when the user already picked a file/folder (see Selected). Several steps -> {"ops":[...]} (one plan, one confirmation).\nmake a folder called Taxes on my desktop and move the pdfs into it -> {"ops":[{"op":"make_folder","params":{"path":"desktop\\\\Taxes"}},{"op":"move","params":{"src":"pdfs","dest":"desktop\\\\Taxes"}}]}\norganize F:\\Documents by what is in them and rename them -> {"op":"smart_organize","params":{"path":"F:\\\\Documents","rename":true}}\nwhat does this say about rent -> {"op":"read_file","params":{"question":"what does it say about rent"}}\nfind my files about taxes -> {"op":"search_files","params":{"query":"taxes"}}\nwhy did my pc shut off last night -> {"op":"crash_explain","params":{}}\nwill this play on the chromecast -> {"op":"cast_check","params":{}}\nshut down when you finish -> {"op":"shutdown_pc","params":{}}\nmy fans are screaming and everything lags -> {"op":"why_slow","params":{}}\nturn on temperature alerts -> {"op":"alerts","params":{"action":"on"}}\nwarn me if the gpu goes over 80 -> {"op":"alerts","params":{"action":"on","gpu_temp":80}}\nsave a full report of my pc to the desktop -> {"op":"pc_snapshot","params":{}}\nsort my obs recordings by game -> {"op":"capture_organize","params":{"what":"sort"}}\nis my nas reachable and how full is it -> {"op":"net_drive_check","params":{}}\nremind me tomorrow at 9am to call the dentist -> {"op":"reminder","params":{"action":"add","text":"call the dentist","at":"09:00","day":"tomorrow"}}\nwhat reminders do I have -> {"op":"reminder","params":{"action":"list"}}\njot down that the wifi password is on the fridge -> {"op":"quick_note","params":{"action":"add","text":"the wifi password is on the fridge"}}\nstart pcsx2 with god of war -> {"op":"game_launch","params":{"name":"pcsx2","game":"god of war"}}\nwhich gpu driver version do I have -> {"op":"driver_inventory","params":{}}\nJellyfin ops ONLY when the user mentions Jellyfin, the TV/Chromecast, movies, shows or episodes; words like library or documents alone are about files, not Jellyfin.\nYou cannot delete or overwrite anything, browse the web or run commands. Never claim you did something; only ops do things, and the user confirms them first.\nIf the request is conversation or a question, always use {"op":"chat","reply":"..."}; use {"op":"none"} only when you truly cannot help.'
    )


def _registry_names():
    return ", ".join(sorted(n.replace("_", " ") for n in SPEC if n not in LIBRARY_OPS))


def chat_system():
    return ("You are Sparky, a friendly little desktop helper living on the user's Windows PC. Reply in at most 3 short sentences, "
            "plain text. You run offline, so you cannot browse the web or know today's news. "
            "IN CHAT YOU CAN'T DO ANYTHING: you cannot create, save, move, open or delete files or run anything here. Never say or imply you did, "
            "will do, or have done an action; never say a file is on the desktop. Actions only happen through your tools, which show a plan first and "
            "need the user's yes. You never delete or overwrite files. Your real tools are: " + _registry_names() + ". "
            "If asked whether you can do something, answer only from that list; if nothing fits say you can't yet. "
            "Tell the user how to ask for it (for example 'organize F:\\Documents by what's in them', 'save our chat to my desktop', or type help).")


CHAT_SYSTEM = chat_system()


def build_payload(text, kind, cfg, info=None, history=(), selected=None):
    ctx = f"File type: {kind or 'none selected'}."
    if selected:
        ctx += f" Selected: {selected[:160]}."
    if info:
        ctx += f" Size {info.get('width')}x{info.get('height')}, {info.get('duration', 0):.0f}s."
    hist = [{"role": r, "content": c[:220]} for r, c in list(history)[-6:] if c]
    return {"model": cfg.get("_resolved_model") or cfg["model"], "stream": False, "format": "json", "keep_alive": cfg.get("keep_alive", "30s"),
            "options": _opts(cfg, 200),
            "messages": [{"role": "system", "content": _system_prompt()}] + hist +
                        [{"role": "user", "content": f"{ctx}\nRequest: {text[:300]}"}]}


def _opts(cfg, predict):
    opts = {"temperature": 0, "num_ctx": int(cfg.get("num_ctx", 3072)), "num_thread": int(cfg.get("llm_threads", 4)),
            "num_predict": predict}
    if cfg.get("force_cpu", True):
        opts["num_gpu"] = 0
    return opts


def _ready(cfg):
    st, detail, model = resolve_model(cfg, log=True)
    if st == "offline" and autostart(cfg):
        st, detail, model = resolve_model(cfg, log=True)
    if st != "ready":
        raise OpError(f"AI helper unavailable: {detail}.")
    return model


def _post(cfg, payload):
    req = urllib.request.Request(cfg["ollama_url"].rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=cfg.get("llm_timeout_s", 90)) as r:
        return json.loads(r.read())["message"]["content"]


def chat(text, cfg, history=(), context=None):
    """Plain conversation with the local model (display only). Raises OpError if unavailable."""
    _ready(cfg)
    sysmsg = CHAT_SYSTEM + (("\nLatest PC readings from your own read-only monitor (may be a bit old; use them to answer PC questions, "
                             "don't invent numbers):\n" + context[:900]) if context else "")
    msgs = [{"role": "system", "content": sysmsg}] + [{"role": r, "content": c} for r, c in list(history)[-6:]] + \
           [{"role": "user", "content": text[:500]}]
    payload = {"model": cfg.get("_resolved_model") or cfg["model"], "stream": False, "keep_alive": cfg.get("keep_alive", "30s"), "options": {**_opts(cfg, 200), "temperature": 0.5},
               "messages": msgs}
    try:
        out = clean_reply(_post(cfg, payload))
    except Exception:
        raise OpError("The AI helper didn't answer. Try again in a moment.")
    return out or "I don't have an answer for that."


def ask_doc(question, passages, cfg, name="the document"):
    """Answer a question from passages of a document the user asked about (display only)."""
    _ready(cfg)
    ctx = "\n---\n".join(passages)[:2600]
    payload = {"model": cfg.get("_resolved_model") or cfg["model"], "stream": False, "keep_alive": cfg.get("keep_alive", "30s"),
               "options": {**_opts(cfg, 220), "temperature": 0.1},
               "messages": [{"role": "system", "content": "Answer the question using ONLY the excerpts from the user's document. "
                             "If the excerpts don't contain the answer, say so. At most 4 short sentences, plain text. Do not claim to have done any action."},
                            {"role": "user", "content": f"Excerpts from {name}:\n{ctx}\n\nQuestion: {question[:300]}"}]}
    try:
        return clean_reply(_post(cfg, payload), 700)
    except Exception:
        raise OpError("The AI helper didn't answer.")


def translate(text, kind, cfg, info=None, history=(), selected=None):
    """Return a validated Action, a ChatReply, or None if the model says nothing fits.
    Raises OpError with a friendly message if the model is unavailable or answers badly."""
    _ready(cfg)
    try:
        obj = json.loads(_post(cfg, build_payload(text, kind, cfg, info, history, selected)))
    except Exception:
        raise OpError("The AI helper's answer wasn't usable. Try rephrasing.")
    if isinstance(obj, dict) and obj.get("op") in ("none", None) and not obj.get("ops"):
        userdata.log("llm: translate -> none")
        return None
    if isinstance(obj, dict) and obj.get("op") == "chat":
        r = clean_reply(obj.get("reply", ""))
        userdata.log("llm: translate -> chat")
        return ChatReply(r) if r else None
    try:
        if isinstance(obj, dict) and isinstance(obj.get("ops"), list):
            steps = obj["ops"][:5]
            if not steps:
                return None
            acts = [validate(x, "model") for x in steps]
            userdata.log("llm: translate -> " + ",".join(a.op for a in acts))
            return acts if len(acts) > 1 else acts[0]
        a = validate(obj, "model")
        userdata.log("llm: translate -> " + a.op)
        return a
    except ValidationError as e:
        userdata.log(f"llm: translate rejected ({e})")
        raise OpError(f"The AI helper suggested something I won't run ({e}). Try rephrasing.")
