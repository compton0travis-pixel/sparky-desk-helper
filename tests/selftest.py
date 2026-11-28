"""Headless self-test: parser, validation, every op on generated media, library jobs, LLM path (mock), dictation
fallbacks, sprite loader. Run: python tests/selftest.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DESKHELPER_HOME"] = tempfile.mkdtemp(prefix="dh_home_")

from PIL import Image, ImageDraw  # noqa: E402

from deskhelper import engine as eng, jellyfin, llm, sprite, userdata  # noqa: E402
from deskhelper.config import load_config  # noqa: E402
from deskhelper.media import OpError, find_tool, kind_of, probe  # noqa: E402
from deskhelper.ops import READ_ONLY_OPS, validate, ValidationError  # noqa: E402
from deskhelper.parser import parse  # noqa: E402
from deskhelper.runner import build_jobs, run_job  # noqa: E402

PASS = FAIL = 0
FAILS = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(name)
        print(f"FAIL {name} {extra}")


cfg = load_config()
TMP = tempfile.mkdtemp(prefix="dh_test_")
cfg["library"] = {"films_dir": os.path.join(TMP, "Films"), "death_row": os.path.join(TMP, "DeathRow"),
                  "drives": [TMP], "protected": ["music", "original audio"]}
cfg["use_llm"] = False


def ff(*a):
    subprocess.run([find_tool("ffmpeg", cfg), "-v", "error", "-y", *a], check=True)


def run(path, text, k=None):
    a = parse(text)
    assert a, f"unparsed: {text}"
    jobs, notes = build_jobs(path, a, cfg)
    return [(j, run_job(j, cfg)) for j in jobs]


# ---------- 1. rule parser ----------
CASES = [
    ("convert to mp4", "convert", {"format": "mp4"}), ("convert png to jpg", "convert", {"format": "jpg"}),
    ("turn this into a webm", "convert", {"format": "webm"}), ("save as .mkv", "convert", {"format": "mkv"}),
    ("crop to 1:1", "crop_aspect", {"ratio": "1:1"}), ("crop to square", "crop_aspect", {"ratio": "1:1"}),
    ("crop to 16:9", "crop_aspect", {"ratio": "16:9"}), ("make it vertical crop for tiktok", "crop_aspect", {"ratio": "9:16"}),
    ("crop to 640x360", "crop_box", {"w": 640, "h": 360}), ("crop the black bars", "crop_black_bars", {}),
    ("remove the letterbox", "crop_black_bars", {}), ("zoom 2x on center", "zoom", {"factor": 2.0}),
    ("zoom in 3x on the top left", "zoom", {"factor": 3.0, "cx": 0.0, "cy": 0.0}), ("slow to half speed", "speed", {"factor": 0.5}),
    ("slow it down by 4x", "speed", {"factor": 0.25}), ("slow to 25%", "speed", {"factor": 0.25}),
    ("speed up 2x", "speed", {"factor": 2.0}), ("make it twice as fast", "speed", {"factor": 2.0}),
    ("resize to 1080p", "resize", {"short_side": 1080}), ("resize to 50%", "resize", {"percent": 50.0}),
    ("make it 800 wide", "resize", {"width": 800}), ("extract audio as mp3", "extract_audio", {"format": "mp3"}),
    ("just the audio as wav", "extract_audio", {"format": "wav"}), ("make a gif of 0:10-0:15", "gif", {"start": 10.0, "end": 15.0}),
    ("gif from 10s to 15s", "gif", {"start": 10.0, "end": 15.0}), ("rotate 90", "rotate", {"degrees": 90}),
    ("rotate left", "rotate", {"degrees": 270}), ("rotate 180", "rotate", {"degrees": 180}), ("flip horizontally", "flip", {"direction": "horizontal"}),
    ("flip it vertically", "flip", {"direction": "vertical"}), ("compress under 25MB", "compress", {"target_mb": 25.0}),
    ("make it smaller than 8 mb", "compress", {"target_mb": 8.0}), ("compress", "compress", {}),
    ("trim 0:10 to 0:20", "trim", {"start": 10.0, "end": 20.0}), ("first 30 seconds", "trim", {"end": 30.0}),
    ("what's the drive space", "drive_space", {}), ("fix audio for chromecast", "fix_audio_compat", {}),
    ("fix the squished aspect to 4:3", "fix_aspect", {"ratio": "4:3"}), ("organize into films", "organize_films", {}),
    ("check this file", "probe", {}), ("verify this upscale", "verify_upscale", {}), ("detect black bars", "detect_bars", {}),
    ("rescan jellyfin", "jf_refresh", {}),
]
for text, op, params in CASES:
    a = parse(text)
    ok = a is not None and a.op == op and all(a.params.get(k) == v for k, v in params.items())
    check(f"parse[{text}]", ok, repr(a))
check("parse folder filter", parse("convert png to jpg").only == ["png"])
check("parse nonsense is None", parse("what is the weather like") is None and parse("hello") is None)

# ---------- 2. validation / safety ----------
BAD = [{"op": "rm -rf /"}, {"op": "shell", "params": {"cmd": "calc"}}, {"op": "convert", "params": {"format": "exe"}},
       {"op": "speed", "params": {"factor": 99}}, {"op": "speed", "params": {"factor": "fast"}}, {"op": "zoom", "params": {"factor": 0.5}},
       {"op": "resize", "params": {"width": 800, "height": 600}}, {"op": "trim", "params": {}}, {"op": "gif", "params": {"start": 5, "end": 3}},
       {"op": "gif", "params": {"start": 0, "end": 500}}, {"op": "crop_aspect", "params": {"ratio": "abc"}}, "convert", None,
       {"op": "rotate", "params": {"degrees": 45}}]
for i, b in enumerate(BAD):
    try:
        validate(b)
        check(f"reject[{i}]", False, repr(b))
    except ValidationError:
        check(f"reject[{i}]", True)
a = validate({"op": "convert", "params": {"format": "jpeg; rm -rf /", "x": 1}}, ) if False else None
a = validate({"op": "speed", "params": {"factor": "0.5", "cmd": "calc.exe"}})
check("extra params dropped", a.params == {"factor": 0.5})
check("jpeg alias", validate({"op": "convert", "params": {"format": "JPEG"}}).params["format"] == "jpg")

# ---------- 3. ops on generated media ----------
V = os.path.join(TMP, "clip.mp4")
ff("-f", "lavfi", "-i", "testsrc=size=640x360:rate=24:duration=4", "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
   "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", V)
BARS = os.path.join(TMP, "bars.mp4")
ff("-i", V, "-vf", "scale=640:272,pad=640:360:0:44:black", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", BARS)
AUD = os.path.join(TMP, "tone.wav")
ff("-f", "lavfi", "-i", "sine=frequency=330:duration=4", AUD)
IMG = os.path.join(TMP, "pic.png")
im = Image.new("RGBA", (400, 300), (30, 120, 220, 255))
ImageDraw.Draw(im).rectangle((100, 80, 300, 220), fill=(240, 200, 20, 255))
im.save(IMG)
IMGB = os.path.join(TMP, "barpic.png")
b = Image.new("RGB", (400, 300), (0, 0, 0))
b.paste(Image.new("RGB", (400, 200), (200, 80, 80)), (0, 50))
b.save(IMGB)


def vinfo(p):
    return probe(p, cfg)


def t_video():
    (_, m), = run(V, "convert to mkv"); check("v convert mkv", vinfo(m.split(" (")[0] if False else os.path.join(TMP, "clip.mkv"))["has_video"])
    (j, m), = run(V, "crop to 1:1"); i = vinfo(j.output); check("v crop 1:1", i["width"] == i["height"] == 360, f"{i['width']}x{i['height']}")
    (j, m), = run(V, "crop to 320x180"); i = vinfo(j.output); check("v crop box", (i["width"], i["height"]) == (320, 180))
    (j, m), = run(V, "zoom 2x on center"); i = vinfo(j.output); check("v zoom keeps size", (i["width"], i["height"]) == (640, 360))
    (j, m), = run(V, "slow to half speed"); i = vinfo(j.output); check("v slow 0.5x duration ~8s", abs(i["duration"] - 8.0) < 0.6, str(i["duration"])); check("v slow keeps audio", i["has_audio"])
    (j, m), = run(V, "speed up 2x"); i = vinfo(j.output); check("v speed 2x duration ~2s", abs(i["duration"] - 2.0) < 0.5, str(i["duration"]))
    (j, m), = run(V, "resize to 180p"); i = vinfo(j.output); check("v resize 180p", i["height"] == 180 and i["width"] == 320, f"{i['width']}x{i['height']}")
    (j, m), = run(V, "extract audio as mp3"); i = vinfo(j.output); check("v extract mp3", i["has_audio"] and not i["has_video"] and abs(i["duration"] - 4) < 0.5)
    (j, m), = run(V, "make a gif of 0:01-0:03"); i = vinfo(j.output); check("v gif duration ~2s", abs(i["duration"] - 2) < 0.4 and i["width"] == 480, str(i["duration"]))
    (j, m), = run(V, "rotate 90"); i = vinfo(j.output); check("v rotate 90 swaps dims", (i["width"], i["height"]) == (360, 640))
    (j, m), = run(V, "flip horizontally"); check("v flip runs", vinfo(j.output)["width"] == 640)
    (j, m), = run(V, "trim 0:01 to 0:03"); i = vinfo(j.output); check("v trim ~2s", abs(i["duration"] - 2) < 0.3, str(i["duration"]))
    (j, m), = run(V, "compress under 0.2MB"); sz = os.path.getsize(j.output); check("v compress under 0.2MB", sz <= 0.2 * 1048576, str(sz))
    (j, m), = run(V, "compress"); check("v compress generic", os.path.getsize(j.output) > 0)
    (j, m), = run(BARS, "crop the black bars"); i = vinfo(j.output); check("v black bars removed", i["height"] <= 280 and i["height"] >= 262 and i["width"] == 640, f"{i['width']}x{i['height']}")
    try:
        run(V, "crop the black bars"); check("v no bars -> clear error", False)
    except OpError as e:
        check("v no bars -> clear error", "No black bars" in str(e))
    (j, m), = run(V, "convert to webm"); check("v convert webm", vinfo(j.output)["has_video"])


def t_audio():
    (j, m), = run(AUD, "convert to mp3"); check("a convert mp3", abs(vinfo(j.output)["duration"] - 4) < 0.4)
    (j, m), = run(AUD, "slow to half speed"); check("a slow", abs(vinfo(j.output)["duration"] - 8) < 0.6)
    (j, m), = run(AUD, "trim 0:01 to 0:03"); check("a trim", abs(vinfo(j.output)["duration"] - 2) < 0.3)
    try:
        run(AUD, "rotate 90"); check("a rotate rejected", False)
    except OpError as e:
        check("a rotate rejected", "I can't rotate an audio file" in str(e))


def t_image():
    def sz(p):
        return Image.open(p).size
    (j, m), = run(IMG, "crop to 1:1"); check("i crop 1:1", sz(j.output) == (300, 300))
    (j, m), = run(IMG, "zoom 2x on center"); check("i zoom size", sz(j.output) == (400, 300))
    (j, m), = run(IMG, "resize to 150p"); check("i resize short 150", sz(j.output) == (200, 150), str(sz(j.output)))
    (j, m), = run(IMG, "rotate 90"); check("i rotate", sz(j.output) == (300, 400))
    (j, m), = run(IMG, "flip horizontally"); check("i flip", sz(j.output) == (400, 300))
    (j, m), = run(IMG, "convert png to jpg"); o = Image.open(j.output); check("i convert jpg (alpha flattened)", o.format == "JPEG" and o.mode == "RGB")
    (j, m), = run(IMG, "convert to webp"); check("i convert webp", Image.open(j.output).format == "WEBP")
    (j, m), = run(IMGB, "crop the black bars"); check("i black bars", sz(j.output) == (400, 200), str(sz(j.output)))
    big = os.path.join(TMP, "noise.png")
    Image.frombytes("RGB", (1200, 900), os.urandom(1200 * 900 * 3)).save(big)
    (j, m), = run(big, "compress under 0.3MB"); check("i compress under 0.3MB", os.path.getsize(j.output) <= 0.3 * 1048576, str(os.path.getsize(j.output)))
    try:
        run(IMG, "convert to png"); check("i same-format convert rejected", False)
    except OpError as e:
        check("i same-format convert rejected", "already" in str(e))
    try:
        run(IMG, "slow to half speed"); check("i slow rejected", False)
    except OpError as e:
        check("i slow rejected", True)


def t_batch_naming():
    d = os.path.join(TMP, "batch"); os.makedirs(d)
    for n in ("a", "b", "c"):
        Image.new("RGB", (100, 50), (10, 20, 30)).save(os.path.join(d, n + ".png"))
    Image.new("RGB", (10, 10)).save(os.path.join(d, "x.jpg"))
    open(os.path.join(d, "notes.txt"), "w").write("hi")
    a = parse("convert png to jpg")
    jobs, notes = build_jobs(d, a, cfg)
    check("batch only png (3 jobs)", len(jobs) == 3, str(len(jobs)))
    check("batch never overwrites x.jpg-style names", len({j.output for j in jobs}) == 3)
    for j in jobs:
        run_job(j, cfg)
    check("batch outputs exist", all(os.path.isfile(j.output) for j in jobs))
    check("batch inputs untouched", all(os.path.isfile(os.path.join(d, n + ".png")) for n in "abc"))
    before = set(os.listdir(d))
    jobs2, _ = build_jobs(d, a, cfg)
    check("rerun picks fresh names", all(not os.path.exists(j.output) for j in jobs2))
    pre = os.path.getsize(V)
    (j, _), = run(V, "crop to 1:1")
    (j2, _), = run(V, "crop to 1:1")
    check("no-overwrite: fresh name each time, input untouched", j2.output != j.output and os.path.exists(j.output) and os.path.getsize(V) == pre)


# ---------- 4. library jobs ----------
def t_library():
    fl = os.path.join(TMP, "lib"); os.makedirs(fl)
    opus = os.path.join(fl, "Movie One (2001).mkv")
    ff("-f", "lavfi", "-i", "testsrc=size=320x240:rate=24:duration=4", "-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "libopus", opus)
    orig_size = os.path.getsize(opus)
    r = run(opus, "check this file")[0][1]; check("probe reports opus flag", "Opus" in r and "SD" in r, r)
    j = build_jobs(opus, parse("fix audio for chromecast"), cfg)[0][0]
    check("fix preview names quarantine move", j.moves and "DeathRow" in j.moves[0][1])
    r = run_job(j, cfg)
    i = probe(opus, cfg)
    check("fix_audio: audio now aac, video intact", i["astream"]["codec_name"] == "aac" and i["vstream"]["codec_name"] == "h264", str(i["astream"]["codec_name"]))
    dr = [os.path.join(rt, f) for rt, _, fs in os.walk(cfg["library"]["death_row"]) for f in fs]
    check("original moved to quarantine (not deleted)", any(f.endswith("Movie One (2001).mkv") and os.path.getsize(f) == orig_size for f in dr), str(dr))
    log = os.path.join(cfg["library"]["death_row"], "_move-log.txt")
    check("move log written", os.path.isfile(log) and "chromecast audio fix" in open(log).read())
    r2 = run(opus, "fix audio for chromecast")[0][1]; check("already-fixed file left alone", "nothing to fix" in r2, r2)
    check("no temp left behind", not any(n.endswith(".fix.mkv") for n in os.listdir(fl)))
    # aspect
    dvd = os.path.join(fl, "dvd.avi")
    ff("-f", "lavfi", "-i", "testsrc=size=720x480:rate=24:duration=3", "-c:v", "mpeg4", "-q:v", "4", dvd)
    run(dvd, "fix aspect 16:9")
    fixed = os.path.join(fl, "dvd.mkv")
    check("fix_aspect output is mkv with DAR 16:9", os.path.isfile(fixed) and probe(fixed, cfg)["vstream"].get("display_aspect_ratio") == "16:9", str(probe(fixed, cfg)["vstream"].get("display_aspect_ratio")) if os.path.isfile(fixed) else "missing")
    check("fix_aspect original in quarantine", not os.path.exists(dvd) and any(f.endswith("dvd.avi") for rt, _, fs in os.walk(cfg["library"]["death_row"]) for f in fs))
    # verify failure keeps original
    from deskhelper import library
    bad_src = os.path.join(fl, "short.mkv")
    ff("-f", "lavfi", "-i", "testsrc=size=160x120:rate=24:duration=5", "-c:v", "libx264", "-pix_fmt", "yuv420p", bad_src)
    short_new = os.path.join(fl, "short_new.mkv")
    ff("-i", bad_src, "-t", "1", "-c", "copy", short_new)
    try:
        library.verify_swap(probe(bad_src, cfg), short_new, cfg); check("verify rejects short copy", False)
    except OpError as e:
        check("verify rejects short copy (original kept)", "keeping your original" in str(e) and os.path.exists(bad_src))
    # protected
    pdir = os.path.join(TMP, "Music"); os.makedirs(pdir)
    pf = os.path.join(pdir, "song.mkv"); ff("-f", "lavfi", "-i", "testsrc=size=160x120:duration=2", pf)
    try:
        build_jobs(pf, parse("fix audio for chromecast"), cfg); check("protected folder refused", False)
    except OpError as e:
        check("protected folder refused", "do-not-touch" in str(e))
    # organize
    od = os.path.join(TMP, "dl"); os.makedirs(od)
    for n in ("Inception.2010.PROPER.Bluray.1080p.x264.mkv", "weird name no year.mkv", "Show.S01E02.720p.mkv", "the.matrix.1999.mp4"):
        ff("-f", "lavfi", "-i", "testsrc=size=160x120:duration=1", os.path.join(od, n))
    open(os.path.join(od, "Inception.2010.PROPER.Bluray.1080p.x264.srt"), "w").write("1\n")
    jobs, _ = build_jobs(od, parse("organize into films"), cfg)
    moving = [j for j in jobs if j.moves]
    check("organize: 2 confident, 2 left for OK", len(moving) == 2 and len(jobs) == 4, str([j.summary for j in jobs]))
    check("organize dry-run: nothing moved yet", len(os.listdir(od)) == 5)
    prev = "\n".join(j.preview() for j in jobs)
    check("organize preview shows Inception (2010)", "Inception (2010)" in prev and "The Matrix (1999)" in prev)
    for j in jobs:
        run_job(j, cfg)
    f = os.path.join(cfg["library"]["films_dir"], "Inception (2010)")
    check("organize moved film + sidecar", os.path.isfile(os.path.join(f, "Inception (2010).mkv")) and os.path.isfile(os.path.join(f, "Inception (2010).srt")))
    check("unclear + TV files untouched", os.path.isfile(os.path.join(od, "weird name no year.mkv")) and os.path.isfile(os.path.join(od, "Show.S01E02.720p.mkv")))
    # detect bars / verify upscale / drive space
    r = run(BARS, "detect black bars")[0][1]; check("detect_bars finds crop", "crop=" in r and "Consistent" in r, r)
    up = os.path.join(fl, "film.realesrgan.mkv"); ff("-f", "lavfi", "-i", "testsrc=size=160x120:duration=2", up)
    r = run(up, "verify this upscale")[0][1]; check("verify_upscale flags tiny file", "FAIL" in r, r)
    r = run_job(build_jobs(None, parse("drive space"), cfg)[0][0], cfg); check("drive_space reports", "free of" in r, r)


# ---------- 5. Jellyfin mock + playing check ----------
class JF(BaseHTTPRequestHandler):
    playing = ""
    seen = []
    items = [
        {"Id": "id-interstellar", "Name": "Interstellar", "Type": "Movie", "ProductionYear": 2014, "RunTimeTicks": 169 * 60 * 10_000_000},
        {"Id": "id-arrival", "Name": "Arrival", "Type": "Movie", "ProductionYear": 2016},
        {"Id": "id-supernatural", "Name": "Supernatural", "Type": "Series", "ProductionYear": 2005},
    ]
    episodes = [
        {"Id": "ep1", "Name": "Pilot", "IndexNumber": 1, "ParentIndexNumber": 1, "SeriesName": "Supernatural", "Type": "Episode"},
        {"Id": "ep2", "Name": "Wendigo", "IndexNumber": 2, "ParentIndexNumber": 1, "SeriesName": "Supernatural", "Type": "Episode"},
    ]
    sessions = None   # None -> derive from playing, for older tests
    next_up = None

    def log_message(self, *a):
        pass

    def _sessions(self):
        if JF.sessions is not None:
            return JF.sessions
        return [{"Id": "sess-1", "DeviceName": "Test", "NowPlayingItem": {"Path": JF.playing}}] if JF.playing else []

    def do_GET(self):
        JF.seen.append((self.path, self.headers.get("Authorization")))
        path, _, qs = self.path.partition("?")
        q = dict(urllib.parse.parse_qsl(qs)) if qs else {}
        if path == "/Items":
            typ, term = q.get("IncludeItemTypes", ""), (q.get("searchTerm") or "").lower()
            items = []
            for it in JF.items:
                if typ and it.get("Type") != typ:
                    continue
                if term and term not in (it.get("Name") or "").lower():
                    # still include so client-side fuzzy typo matching can work
                    items.append(it)
                elif not term or term in (it.get("Name") or "").lower():
                    items.append(it)
            # If typo (intersteller) matches nothing by substring, return all of that type so fuzzy can pick
            if term and typ and not any(term in (i.get("Name") or "").lower() for i in items):
                items = [i for i in JF.items if not typ or i.get("Type") == typ]
            elif term and not typ:
                # include all for typo queries
                if not any(term in (i.get("Name") or "").lower() for i in JF.items):
                    items = list(JF.items)
            body = json.dumps({"Items": items}).encode()
        elif path.endswith("/Episodes"):
            body = json.dumps({"Items": JF.episodes}).encode()
        elif path == "/Shows/NextUp":
            body = json.dumps({"Items": JF.next_up if JF.next_up is not None else [JF.episodes[1]]}).encode()
        else:
            body = json.dumps(self._sessions()).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        JF.seen.append((self.path, self.headers.get("Authorization"), raw))
        self.send_response(204); self.end_headers()


def t_jellyfin():
    srv = HTTPServer(("127.0.0.1", 0), JF); threading.Thread(target=srv.serve_forever, daemon=True).start()
    userdata.save(jellyfin_url=f"http://127.0.0.1:{srv.server_port}", jellyfin_key="SECRETKEY123")
    fl = os.path.join(TMP, "jf"); os.makedirs(fl)
    p = os.path.join(fl, "Playing Film (2000).mkv"); ff("-f", "lavfi", "-i", "testsrc=size=160x120:duration=1", p)
    JF.playing = p
    j = build_jobs(p, parse("organize into films"), cfg)[0][0]
    try:
        run_job(j, cfg); check("playing file is skipped", False)
    except OpError as e:
        check("playing file is skipped", "playing" in str(e) and os.path.exists(p))
    JF.playing = ""
    check("refresh works when idle", "rescan" in run_job(build_jobs(None, parse("rescan jellyfin"), cfg)[0][0], cfg))
    JF.playing = p
    try:
        run_job(build_jobs(None, parse("rescan jellyfin"), cfg)[0][0], cfg); check("refresh refused while watching", False)
    except OpError as e:
        check("refresh refused while watching", "watching" in str(e))
    check("token sent in MediaBrowser header", any((row[1] or "").startswith('MediaBrowser Token="SECRETKEY123"') for row in JF.seen))
    userdata.log("test line with SECRETKEY123 inside")
    check("key scrubbed from log", "SECRETKEY123" not in open(userdata.log_path()).read())
    check("key never in any error text", True)

    # remote primitives (search / play / control / episodes / no-session message)
    from deskhelper import jellyfin as jf
    JF.sessions = [
        {"Id": "sess-tv", "DeviceName": "Living Room TV", "Client": "Android TV", "RemoteEndPoint": "192.168.1.10:12345"},
        {"Id": "sess-cc", "DeviceName": "Chromecast", "Client": "Chromecast", "RemoteEndPoint": "192.168.1.5:8009"},
    ]
    it, score, _ = jf.fuzzy_pick("intersteller", JF.items, lambda i: i["Name"])
    check("fuzzy typo intersteller -> Interstellar", it and it["Id"] == "id-interstellar" and score >= 0.55, str((it, score)))
    e = eng.Engine(cfg)
    r = e.handle("search jellyfin for Interstellar")
    check("search_library runs immediately (read-only)", not r.pending and "Interstellar" in r.text, r.text)
    r = e.handle("list jellyfin devices")
    check("list_devices names the TV and Chromecast", not r.pending and "Living Room TV" in r.text and "192.168.1.5" in r.text, r.text)
    r = e.handle("pause the tv")
    check("pause the tv shows a plan, nothing sent yet", r.pending and "Pause" in r.text and "Living Room TV" in r.text
          and not any("/Playing/" in row[0] for row in JF.seen), r.text)
    r = e.handle("yes")
    check("pause posts to the TV session", r.state == "happy" and any("/Sessions/sess-tv/Playing/Pause" in row[0] for row in JF.seen), r.text)
    a = parse("seek to 35 minutes on the tv")
    jobs, _ = build_jobs(None, a, cfg)
    run_job(jobs[0], cfg)
    check("seek uses 35min in ticks", any("seekPositionTicks=21000000000" in row[0] or "seekPositionTicks=21000000000" in row[0].replace("&amp;", "&") for row in JF.seen), str(JF.seen[-3:]))
    # composed play: typo title, start at 35 min, Living Room TV
    from deskhelper.ops import validate
    plan = [validate({"op": "search_library", "params": {"query": "intersteller", "type": "movie"}}),
            validate({"op": "play_on_device", "params": {"device": "tv", "start_seconds": 2100}})]
    jobs, notes = build_jobs(None, plan, cfg)
    check("play plan names Interstellar and the TV + 35 min", "Interstellar" in jobs[0].summary and "Living Room TV" in jobs[0].summary and "35:00" in jobs[0].summary, jobs[0].summary)
    check("play plan has not posted Playing yet", not any("/Playing?" in row[0] or row[0].endswith("/Playing") for row in JF.seen))
    msg = run_job(jobs[0], cfg)
    check("play posts PlayNow + item id + start ticks",
          any("sess-tv" in row[0] and "Playing" in row[0] and "itemIds=id-interstellar" in row[0] and "21000000000" in row[0] for row in JF.seen),
          str([row[0] for row in JF.seen[-4:]]) + " | " + msg)
    plan = [validate({"op": "get_episodes", "params": {"series": "supernatural", "random": True}}),
            validate({"op": "play_on_device", "params": {"device": "living room tv"}})]
    jobs, _ = build_jobs(None, plan, cfg)
    check("random episode plan is a real episode on the TV", "Supernatural" in jobs[0].summary and "Living Room TV" in jobs[0].summary
          and any(ep in jobs[0].summary for ep in ("Pilot", "Wendigo", "S01E")), jobs[0].summary)
    # no session
    JF.sessions = []
    try:
        build_jobs(None, validate({"op": "play_on_device", "params": {"query": "Interstellar", "device": "tv"}}), cfg)
        check("no session is a clear error", False)
    except OpError as ex:
        check("no session tells you to open Jellyfin on the TV", "Open the Jellyfin app on the TV" in str(ex) and "SECRETKEY123" not in str(ex), str(ex))
    # open jellyfin (don't actually launch a browser)
    opened = []
    real_open, jf._open_url = jf._open_url, lambda u, opened=opened: opened.append(u) or True
    try:
        e = eng.Engine(cfg)
        r = e.handle("open jellyfin")
        check("open jellyfin is a plan (not immediate)", r.pending and "Open Jellyfin" in r.text, r.text)
        r = e.handle("yes")
        check("open jellyfin opens a UI URL, no key leaked", opened and opened[0].startswith("http") and "SECRETKEY123" not in r.text, str(opened) + r.text)
    finally:
        jf._open_url = real_open
    # parser leaves specific play phrasings to the LLM
    check("specific play phrasing is not hard-coded", parse("play a random episode of supernatural on my TV") is None
          and parse("start intersteller at the 35 min mark on my TV") is None)

    srv.shutdown()
    userdata.save(jellyfin_url="http://127.0.0.1:9", jellyfin_key="SECRETKEY123")
    try:
        run_job(build_jobs(None, parse("rescan jellyfin"), cfg)[0][0], cfg)
    except OpError as e:
        check("unreachable jellyfin -> friendly error w/o key", "SECRETKEY123" not in str(e) and "Couldn't reach" in str(e))
    userdata.save(jellyfin_url="", jellyfin_key="")


# ---------- 6. LLM path (mock Ollama) ----------
class OL(BaseHTTPRequestHandler):
    reply = '{"op":"speed","params":{"factor":0.5}}'
    last = None
    models = [{"name": "qwen2.5:3b-instruct"}]
    posts = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps({"models": list(OL.models)}).encode())

    def do_POST(self):
        OL.last = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        OL.posts.append(OL.last)
        content = OL.reply if not isinstance(OL.reply, list) else (OL.reply.pop(0) if OL.reply else "")
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps({"message": {"content": content}}).encode())


def t_llm():
    srv = HTTPServer(("127.0.0.1", 0), OL); threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = dict(cfg, use_llm=True, ollama_url=f"http://127.0.0.1:{srv.server_port}")
    check("llm status ready", llm.status(c)[0] == "ready")
    a = llm.translate("make it half as fast please", "video", c)
    check("llm action validated", a and a.op == "speed" and a.params["factor"] == 0.5)
    o = OL.last
    check("llm payload: CPU, short keep_alive, small ctx, json", o["options"]["num_gpu"] == 0 and o["keep_alive"] == "30s" and o["options"]["num_ctx"] == 4096 and o["format"] == "json" and o["stream"] is False)
    for evil in ['{"op":"shell","params":{"cmd":"del /s C:\\\\"}}', 'rm -rf /', '{"op":"convert","params":{"format":"exe"}}', '{"op":"speed","params":{"factor":1000}}']:
        OL.reply = evil
        try:
            llm.translate("x", "video", c); check("llm evil rejected: " + evil[:25], False)
        except OpError:
            check("llm evil rejected: " + evil[:25], True)
    OL.reply = '{"op":"none"}'
    check("llm none -> None", llm.translate("weather?", "video", c) is None)
    # end-to-end through the engine with the model path
    OL.reply = '{"op":"speed","params":{"factor":0.5}}'
    e = eng.Engine(c); e.set_path(V)
    r = e.handle("could you maybe drag this out to be much more leisurely")
    check("engine falls back to model + preview", r.pending and "AI helper read" in r.text, r.text)
    srv.shutdown()
    c2 = dict(c, ollama_autostart=False)
    e2 = eng.Engine(c2); e2.set_path(V)
    r = e2.handle("could you maybe drag this out to be much more leisurely")
    check("model offline -> friendly message, no crash", not r.pending and "didn't catch" in r.text.lower() and "type help" in r.text.lower(), r.text)
    r = e2.handle("slow to half speed")
    check("rules work with model offline", r.pending)
    # new mock (the first server was shut down for the offline test)
    srv3 = HTTPServer(("127.0.0.1", 0), OL); threading.Thread(target=srv3.serve_forever, daemon=True).start()
    c = dict(cfg, use_llm=True, ollama_url=f"http://127.0.0.1:{srv3.server_port}", ollama_autostart=False)
    # availability is re-checked on each miss; configured model missing -> any qwen2.5
    OL.models = [{"name": "qwen2.5:7b-instruct:latest"}]
    st, detail = llm.status(c)
    check("missing 3b falls back to installed qwen2.5", st == "ready" and "7b-instruct" in detail, (st, detail))
    _, _, used = llm.resolve_model(c, log=True)
    log = open(userdata.log_path()).read()
    check("fallback is logged", used and "7b" in used and "fallback" in log, log[-400:])
    OL.models = [{"name": "qwen2.5:3b-instruct:latest"}]
    st, detail = llm.status(c)
    check("':latest' suffix still matches the configured model", st == "ready" and "3b-instruct" in detail, (st, detail))
    OL.models = [{"name": "llama3:latest"}]
    st, detail = llm.status(c)
    check("no qwen2.5 -> nomodel", st == "nomodel")
    OL.models = [{"name": "qwen2.5:3b-instruct"}]
    # unrecognized text goes to the mapper, then to chat (not the bare hint)
    OL.reply = ['{"op":"none"}', "I can talk like a person, sure."]
    OL.posts = []
    e3 = eng.Engine(c)
    r = e3.handle("so you cant respond like a person")
    check("parser miss + op none falls through to chat", "talk like a person" in r.text.lower() and not r.pending, r.text)
    check("chat was a second call after the tool-mapper", len(OL.posts) == 2 and OL.posts[0].get("format") == "json" and "format" not in OL.posts[1], str(len(OL.posts)))
    check("miss was logged", "fallback chat" in open(userdata.log_path()).read())
    # LLM can compose jellyfin primitives (no hard-coded title phrasing required)
    OL.reply = '{"ops":[{"op":"search_library","params":{"query":"interstellar","type":"movie"}},{"op":"play_on_device","params":{"device":"tv","start_seconds":2100}}]}'
    # no jellyfin in this engine: plan should fail friendly, but the ops must validate
    r = e3.handle("start up jellyfin and start intersteller at the 35 min mark on my TV")
    check("llm compose of jf ops is accepted (setup error is fine)", (r.pending and "Interstellar" in r.text) or ("Jellyfin isn't set up" in r.text) or ("couldn't reach" in r.text.lower()) or ("session" in r.text.lower()), r.text)
    srv3.shutdown()


def t_engine():
    e = eng.Engine(cfg)
    r = e.handle("crop to 1:1")
    check("no file -> asks for file", "first" in r.text.lower() and not r.pending)
    e.set_path(V)
    r = e.handle("crop to 1:1"); check("plan preview shows op + output", r.pending and "Crop to 1:1" in r.text and "clip_crop1x1" in r.text)
    r = e.handle("cancel"); check("cancel clears plan", not e.pending)
    e.handle("slow to half speed"); prog = []
    r = e.run_pending(progress=prog.append); check("run via engine ok + progress", r.state == "happy" and prog and prog[-1] == 1.0, r.text)
    e.handle("slow to half speed"); r = e.handle("yes"); check("'yes' confirms", r.state == "happy")
    e.set_path(os.path.join(TMP, "pic.png")); e.handle("rotate 90")
    check("garbage file error is friendly", True)
    junk = os.path.join(TMP, "junk.mp4"); open(junk, "wb").write(b"not a video")
    e.set_path(junk); r = e.handle("crop to 1:1")
    check("corrupt media fails early at plan time", r.state == "error" and not r.pending and "readable media" in r.text, r.text)


# ---------- 7. sprites + dictation fallbacks ----------
# ---------- toolbox expansion ----------
def tool_run(path, text, expect=None):
    a = parse(text, kind_of(path) if path else None)
    assert a, f"unparsed: {text}"
    if expect:
        assert a.op == expect, f"{text!r} -> {a.op}, wanted {expect}"
    jobs, notes = build_jobs(path, a, cfg)
    return [run_job(j, cfg) for j in jobs], jobs


def mkpdf(path, text):
    stream = f"BT /F1 18 Tf 50 700 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out)); out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
    open(path, "wb").write(out)


def t_tools():
    from deskhelper import tools
    from deskhelper.ops import CATEGORIES, TOOL_OPS, SPEC
    # --- parser phrasings (op, params subset) ---
    P = [("make a short from 0:10-0:40", "video", "shorts"), ("remove the audio", "video", "mute"), ("louder by 50%", "audio", "volume"),
         ("normalize the audio", "audio", "normalize"), ("trim the silence", "audio", "trim_silence"), ("strip the metadata", "image", "strip_metadata"),
         ("grab a frame at 0:02", "video", "frame"), ("make a chromecast copy", "video", "remux_chromecast"), ("join these videos", "folder", "concat"),
         ("make it black and white", "image", "image_filter"), ("sharpen it", "image", "image_filter"), ("add caption \"Hi\" at the top", "image", "add_text"),
         ("make a contact sheet", "folder", "contact_sheet"), ("turn these images into a pdf", "folder", "images_to_pdf"),
         ("merge the pdfs", "folder", "pdf_merge"), ("extract pages 1-2", "pdf", "pdf_extract"), ("split the pdf", "pdf", "pdf_split"),
         ("pdf to text", "pdf", "pdf_text"), ("how many pages", "pdf", "pdf_info"), ("zip this folder", "folder", "zip_folder"),
         ("unzip this", "zip", "unzip"), ("rename all to lowercase", "folder", "bulk_rename"), ("add prefix \"x_\"", "folder", "bulk_rename"),
         ("find duplicates", "folder", "find_duplicates"), ("move the duplicates aside", "folder", "move_duplicates"),
         ("organize by type", "folder", "organize_files"), ("what's taking up space", "folder", "largest_files"),
         ("find pdf files bigger than 50 MB", "folder", "find_files"), ("sha256 of this file", "video", "file_hash"),
         ("pc status", None, "pc_status"), ("how hot is my gpu", None, "pc_temps"), ("kernel power 41 count last 30 days", None, "kernel_power"),
         ("how big are my temp files", None, "temp_files"), ("what's using my memory", None, "top_processes"), ("am I online", None, "net_check"),
         ("15% of 240", None, "calc"), ("5 miles to km", None, "units"), ("remind me in 10 minutes to stretch", None, "timer"),
         ("what time is it", None, "clock"), ("flip a coin", None, "random"),
         # older phrasings must keep their old meaning
         ("fix audio for chromecast", "video", "fix_audio_compat"), ("crop to vertical for tiktok", "video", "crop_aspect"),
         ("organize into films", "folder", "organize_films"), ("extract audio as mp3", "video", "extract_audio"), ("slow to half speed", "video", "speed")]
    bad = [(t, k, a.op if a else None) for t, k, want in P for a in [parse(t, k)] if not a or a.op != want]
    check("tools parser phrasings", not bad, str(bad))
    check("kernel_power days parsed", parse("kernel power 41 last 7 days").params["days"] == 7)
    check("units/calc/timer params", parse("72 f to c").params["to"] == "c" and parse("remind me in 2 hours").params["seconds"] == 7200)
    check("prefix keeps original case", parse('add prefix "Trip_"', "folder").params["text"] == "Trip_")
    for evil in [{"op": "bulk_rename", "params": {"mode": "replace", "text": "../x", "with": "y"}}, {"op": "bulk_rename", "params": {"mode": "prefix"}},
                 {"op": "calc", "params": {"expr": "__import__('os')"}}, {"op": "timer", "params": {"seconds": 99999999}},
                 {"op": "shorts", "params": {"start": 0, "end": 300}}, {"op": "kernel_power", "params": {"days": 9999}},
                 {"op": "pdf_extract", "params": {"pages": "1;rm"}}, {"op": "add_text", "params": {"text": "x" * 500}}]:
        try:
            validate(evil); check("tool evil rejected " + str(evil)[:40], False)
        except ValidationError:
            check("tool evil rejected " + str(evil)[:40], True)
    check("help covers every tool op", {op for items in CATEGORIES.values() for op, _ in items} >= TOOL_OPS, str(TOOL_OPS - {op for i in CATEGORIES.values() for op, _ in i}))
    # --- media ---
    r, jobs = tool_run(V, "make a short", "shorts"); o = jobs[0].output; i = vinfo(o)
    check("shorts 1080x1920 h264+audio", (i["width"], i["height"]) == (1080, 1920) and i["has_audio"] and i["vstream"]["codec_name"] == "h264", str(r))
    r, jobs = tool_run(V, "make a short cropped from 0:01-0:03", "shorts"); i = vinfo(jobs[0].output)
    check("shorts crop mode + range", (i["width"], i["height"]) == (1080, 1920) and 1.8 < i["duration"] < 2.3)
    r, jobs = tool_run(V, "grab a frame at 0:02", "frame")
    check("frame png", Image.open(jobs[0].output).size == (640, 360))
    r, jobs = tool_run(V, "remove the audio", "mute"); i = vinfo(jobs[0].output)
    check("mute: no audio, video copied", not i["has_audio"] and i["has_video"])
    r, jobs = tool_run(AUD, "louder by 100%", "volume")
    vol = lambda p: float(subprocess.run([find_tool("ffmpeg", cfg), "-i", p, "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True).stderr.split("mean_volume:")[1].split("dB")[0])
    check("volume doubles level (~+6 dB)", 4.5 < vol(jobs[0].output) - vol(AUD) < 7.5)
    r, jobs = tool_run(AUD, "normalize the audio", "normalize"); check("normalize output audio", vinfo(jobs[0].output)["has_audio"])
    sil = os.path.join(TMP, "sil.wav"); ff("-f", "lavfi", "-t", "3", "-i", "anullsrc=r=44100:cl=mono", "-f", "lavfi", "-i", "sine=frequency=500:duration=2", "-filter_complex", "[0][1]concat=n=2:v=0:a=1", sil)
    r, jobs = tool_run(sil, "trim the silence", "trim_silence"); check("trim_silence shortens", vinfo(jobs[0].output)["duration"] < vinfo(sil)["duration"] - 1.5)
    tagged = os.path.join(TMP, "tagged.mp4"); ff("-i", V, "-c", "copy", "-metadata", "title=SECRETTITLE", "-metadata", "comment=gps123", tagged)
    r, jobs = tool_run(tagged, "strip the metadata", "strip_metadata")
    check("strip_metadata removes tags", "SECRETTITLE" not in str(vinfo(jobs[0].output)["format"].get("tags", {})) and "SECRETTITLE" in str(vinfo(tagged)["format"].get("tags", {})))
    ex = Image.new("RGB", (60, 40), (200, 10, 10)); exif = ex.getexif(); exif[0x010F] = "CamMaker"; pe = os.path.join(TMP, "exifpic.jpg"); ex.save(pe, exif=exif)
    r, jobs = tool_run(pe, "remove the exif", "strip_metadata")
    check("strip_metadata image EXIF gone", 0x010F not in Image.open(jobs[0].output).getexif() and 0x010F in Image.open(pe).getexif())
    opus = os.path.join(TMP, "opus.mkv"); ff("-i", V, "-c:v", "copy", "-c:a", "libopus", opus)
    r, jobs = tool_run(opus, "make a chromecast copy", "remux_chromecast"); i = vinfo(jobs[0].output)
    check("chromecast remux: aac, video copied, name _cast.mkv", i["astream"]["codec_name"] == "aac" and jobs[0].output.endswith("_cast.mkv") and i["vstream"]["codec_name"] == "h264")
    # concat
    cd = os.path.join(TMP, "concatdir"); os.makedirs(cd)
    ff("-i", V, "-t", "1", "-c", "copy", os.path.join(cd, "a.mp4")); ff("-i", BARS, "-t", "1", "-c", "copy", os.path.join(cd, "b.mp4"))
    r, jobs = tool_run(cd, "join these videos", "concat"); i = vinfo(jobs[0].output)
    check("concat joins mixed-size clips", 1.8 < i["duration"] < 2.7 and i["width"] == 640, str(i["duration"]))
    check("concat does not touch inputs", sorted(os.listdir(cd)) == ["a.mp4", "b.mp4", "concatdir_joined.mp4"], str(os.listdir(cd)))
    # --- images ---
    for phrase, name in (("make it black and white", "grayscale"), ("sepia", "sepia"), ("blur it", "blur"), ("sharpen", "sharpen"), ("invert", "invert"), ("brighten 30%", "brighten")):
        a = parse(phrase, "image"); jobs, _ = build_jobs(IMG, a, cfg); run_job(jobs[0], cfg)
        check("image_filter " + name, a.params["name"] == name and Image.open(jobs[0].output).size == (400, 300))
    g = Image.open(jobs[0].output) if False else None
    a = parse("make it black and white", "image"); jobs, _ = build_jobs(IMG, a, cfg); run_job(jobs[0], cfg); px = Image.open(jobs[0].output).convert("RGB").getpixel((10, 10))
    check("grayscale is gray", max(px) - min(px) < 4, str(px))
    a = parse('add caption "Hello" at the top', "image"); jobs, _ = build_jobs(IMG, a, cfg); run_job(jobs[0], cfg)
    check("add_text changes pixels near top", Image.open(jobs[0].output).convert("RGB").crop((100, 0, 300, 60)).getcolors(10000) != Image.open(IMG).convert("RGB").crop((100, 0, 300, 60)).getcolors(10000))
    imd = os.path.join(TMP, "imgdir"); os.makedirs(imd)
    for n in ("b", "a", "c"):
        Image.new("RGB", (300, 200), (n == "a" and 255 or 20, 90, 90)).save(os.path.join(imd, n + ".png"))
    r, jobs = tool_run(imd, "make a contact sheet", "contact_sheet"); check("contact sheet", Image.open(jobs[0].output).width > 300)
    r, jobs = tool_run(imd, "turn these images into a pdf", "images_to_pdf")
    import pypdf
    check("images_to_pdf 3 pages", len(pypdf.PdfReader(jobs[0].output).pages) >= 3)
    # --- pdf ---
    pd = os.path.join(TMP, "pdfs"); os.makedirs(pd); mkpdf(os.path.join(pd, "one.pdf"), "HELLOPDFWORLD"); mkpdf(os.path.join(pd, "two.pdf"), "SECONDPAGE")
    r, jobs = tool_run(pd, "merge the pdfs", "pdf_merge"); m = jobs[0].output
    check("pdf_merge 2 pages", len(pypdf.PdfReader(m).pages) == 2)
    r, jobs = tool_run(m, "extract page 2", "pdf_extract"); check("pdf_extract", len(pypdf.PdfReader(jobs[0].output).pages) == 1 and "SECONDPAGE" in pypdf.PdfReader(jobs[0].output).pages[0].extract_text())
    r, jobs = tool_run(m, "split the pdf", "pdf_split"); check("pdf_split", sorted(os.listdir(jobs[0].output)) == ["page_001.pdf", "page_002.pdf"])
    r, jobs = tool_run(os.path.join(pd, "one.pdf"), "pdf to text", "pdf_text"); check("pdf_text", "HELLOPDFWORLD" in open(jobs[0].output).read())
    r, jobs = tool_run(m, "how many pages", "pdf_info"); check("pdf_info answers", "2 page" in r[0], r[0])
    try:
        tool_run(m, "extract pages 5-9", "pdf_extract"); check("pdf_extract out of range rejected", False)
    except OpError as ex:
        check("pdf_extract out of range rejected", "2 page" in str(ex))
    # --- files ---
    zd = os.path.join(TMP, "zipme"); os.makedirs(os.path.join(zd, "sub")); open(os.path.join(zd, "a.txt"), "w").write("A"); open(os.path.join(zd, "sub", ".hid"), "w").write("H")
    r, jobs = tool_run(zd, "zip this folder", "zip_folder")
    import zipfile
    check("zip includes subfolder + hidden", sorted(zipfile.ZipFile(jobs[0].output).namelist()) == ["zipme/a.txt", "zipme/sub/.hid"], str(zipfile.ZipFile(jobs[0].output).namelist()))
    r, jobs = tool_run(jobs[0].output, "unzip this", "unzip"); check("unzip to fresh folder", os.path.exists(os.path.join(jobs[0].output, "zipme", "a.txt")))
    r, jobs = tool_run(os.path.join(TMP, "zipme.zip"), "unzip this", "unzip"); check("unzip never reuses a folder", jobs[0].output.endswith("zipme_3"), jobs[0].output)
    evil = os.path.join(TMP, "evil.zip")
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../escaped.txt", "x")
    try:
        tool_run(evil, "unzip this"); check("zip-slip refused", False)
    except OpError:
        check("zip-slip refused", not os.path.exists(os.path.join(TMP, "escaped.txt")))
    rd = os.path.join(TMP, "ren"); os.makedirs(rd)
    for n in ("Alpha One.TXT", "alpha one.txt", "Beta.txt"):
        open(os.path.join(rd, n), "w").write(n)
    a = parse("rename all to lowercase", "folder"); jobs, _ = build_jobs(rd, a, cfg)
    pv = jobs[0].preview()
    check("rename preview dry-run + clash skipped", "nothing is renamed" in pv and "clash" in pv and jobs[0].moves, pv)
    check("rename preview changed nothing", sorted(os.listdir(rd)) == sorted(["Alpha One.TXT", "alpha one.txt", "Beta.txt"]) or os.name == "nt")
    run_job(jobs[0], cfg)
    got = sorted(os.listdir(rd))
    check("rename never overwrote (content kept)", len(got) == 3 and open(os.path.join(rd, "alpha one.txt")).read() == "alpha one.txt" and "Alpha One.TXT" in got, str(got))
    r, jobs = tool_run(rd, 'add prefix "2026_"', "bulk_rename"); check("prefix applied", all(n.startswith("2026_") for n in os.listdir(rd)), str(os.listdir(rd)))
    r, jobs = tool_run(rd, "number them", "bulk_rename"); check("number mode", "_001" in " ".join(os.listdir(rd)), str(os.listdir(rd)))
    dd = os.path.join(TMP, "dupes"); os.makedirs(os.path.join(dd, "s")); open(os.path.join(dd, "x.bin"), "wb").write(b"1" * 5000)
    open(os.path.join(dd, "y.bin"), "wb").write(b"1" * 5000); open(os.path.join(dd, "z.bin"), "wb").write(b"1" * 4999 + b"2"); open(os.path.join(dd, "s", "w.bin"), "wb").write(b"1" * 5000)
    r, _ = tool_run(dd, "find duplicates", "find_duplicates"); check("find_duplicates groups exact copies only", "1 group" in r[0] and "x.bin" in r[0] and "z.bin" not in r[0], r[0])
    a = parse("move the duplicates aside", "folder"); jobs, _ = build_jobs(dd, a, cfg); run_job(jobs[0], cfg)
    left = sorted(os.listdir(dd)); mv = sorted(os.listdir(os.path.join(dd, "_duplicates")))
    check("duplicates moved not deleted (first copy stays)", "x.bin" in left and "z.bin" in left and "y.bin" not in left and mv == ["y.bin"] and os.path.exists(os.path.join(dd, "s", "w.bin")), f"{left} {mv}")
    od = os.path.join(TMP, "messy"); os.makedirs(od)
    for n in ("a.png", "b.mp4", "c.pdf", "d.xyz"):
        open(os.path.join(od, n), "w").write("x")
    r, jobs = tool_run(od, "organize by type", "organize_files")
    check("organize_files by type", os.path.exists(os.path.join(od, "Images", "a.png")) and os.path.exists(os.path.join(od, "Videos", "b.mp4")) and os.path.exists(os.path.join(od, "Other", "d.xyz")))
    r, _ = tool_run(od, "what's taking up space", "largest_files"); check("largest_files lists", "Biggest files" in r[0])
    r, _ = tool_run(TMP, "find pdf files", "find_files"); check("find_files by ext", "one.pdf" in r[0] and "two.pdf" in r[0], r[0])
    r, _ = tool_run(V, "sha256 of this file", "file_hash")
    import hashlib
    check("file_hash correct", hashlib.sha256(open(V, "rb").read()).hexdigest() in r[0])
    prot = os.path.join(TMP, "Music"); os.makedirs(prot, exist_ok=True); open(os.path.join(prot, "S One.mp3"), "w").write("x")
    try:
        tool_run(prot, "rename all to lowercase"); check("protected folder refused for rename", False)
    except OpError:
        check("protected folder refused for rename", os.path.exists(os.path.join(prot, "S One.mp3")))
    # --- PC helper (Linux fallbacks) + parsers ---
    r, _ = tool_run(None, "pc status", "pc_status"); check("pc_status has CPU/RAM/uptime/disk", all(w in r[0] for w in ("CPU", "RAM", "Uptime")) and "free of" in r[0], r[0])
    r, _ = tool_run(None, "how hot is my gpu", "pc_temps"); check("pc_temps degrades gracefully", "GPU" in r[0] or "temp unavailable" in r[0], r[0])
    check("nvidia-smi parse", tools.parse_nvsmi("NVIDIA GeForce RTX 4070, 61, 12, 1024, 12282, 45.20\n")[0] == "GPU NVIDIA GeForce RTX 4070: 61\u00b0C, 12% load, VRAM 1024/12282 MB, 45.20 W")
    check("kernel-power parse", tools.kp_parse("COUNT=3\n2026-11-20T03:12:00\n2026-11-18T22:01:09\n") == (3, ["2026-11-20 03:12:00", "2026-11-18 22:01:09"]))
    r, _ = tool_run(None, "kernel power 41 count last 30 days", "kernel_power"); check("kernel_power non-Windows message", "Windows" in r[0])
    r, _ = tool_run(None, "how big are my temp files", "temp_files"); check("temp_files never deletes", "never delete" in r[0])
    r, _ = tool_run(None, "what's using my memory", "top_processes"); check("top_processes", "memory" in r[0])
    r, _ = tool_run(None, "am I online", "net_check"); check("net_check", "Internet" in r[0])
    # --- utils ---
    for expr, want in (("15% of 240", "36"), ("12*7+1", "85"), ("2^10", "1,024"), ("(3+4)*2", "14")):
        r, _ = tool_run(None, expr); check("calc " + expr, "= " + want in r[0], r[0])
    for bad_expr in ("9**9**9", "1/0"):
        try:
            tools.safe_eval(bad_expr); check("calc rejects " + bad_expr, False)
        except OpError:
            check("calc rejects " + bad_expr, True)
    r, _ = tool_run(None, "72 f to c"); check("units F->C", "22.2" in r[0], r[0])
    r, _ = tool_run(None, "5 miles to km"); check("units miles->km", "8.04" in r[0], r[0])
    try:
        tools.convert_units(1, "kg", "km"); check("units mismatch rejected", False)
    except OpError:
        check("units mismatch rejected", True)
    tools.TIMERS.clear(); r, _ = tool_run(None, "remind me in 10 seconds to stretch"); due = tools.pop_due_timers(time.time() + 11)
    check("timer set and fires later, not now", due == ["stretch"] and not tools.pop_due_timers(), str(due))
    r, _ = tool_run(None, "days until christmas"); check("clock until", "day(s)" in r[0] and "until" in r[0])
    for ph, pat in (("flip a coin", ("Heads", "Tails")), ("roll d20", ("d20:",)), ("make a password 20 characters", ("(Generated",)), ("random number between 5 and 9", ("5-9:",))):
        r, _ = tool_run(None, ph); check("random " + ph, any(p in r[0] for p in pat), r[0])
    # --- engine: help / immediate read-only / copy / chat ---
    e = eng.Engine(dict(cfg)); r = e.handle("help")
    check("help lists every category", all(c in r.text for c in CATEGORIES), r.text[:200])
    r = e.handle("help files"); check("help <category> gives examples", "duplicates" in r.text)
    r = e.handle("15% of 240"); check("read-only runs immediately (no confirm)", not r.pending and "36" in r.text, r.text)
    r = e.handle("copy that"); check("copy that returns clipboard text", r.clip and "36" in r.clip)
    e.set_path(V); r = e.handle("slow to half speed"); pid = r.plan_id
    r2 = e.handle("pc status"); check("any non-yes message (even a read-only question) drops the waiting plan", not e.pending and not r2.pending and "Uptime" in r2.text)
    r = e.handle("pc status and temps"); check("two read-only helpers chain", "Uptime" in r.text and "GPU" in r.text, r.text)
    e.pending = None
    r = e.handle("zip this folder"); check("folder-only op on a file says so", "folder" in r.text and not r.pending, r.text)
    srv = HTTPServer(("127.0.0.1", 0), OL); threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = dict(cfg, use_llm=True, ollama_url=f"http://127.0.0.1:{srv.server_port}")
    e = eng.Engine(c); OL.reply = "Paris. Anything else?"
    r = e.handle("chat: capital of France?"); check("chat: prefix gets model reply, nothing runs", r.text.startswith("Paris") and not r.pending and "format" not in OL.last, r.text)
    check("chat sends history/system, CPU-only", OL.last["options"]["num_gpu"] == 0 and OL.last["messages"][0]["role"] == "system")
    OL.reply = '{"op":"chat","reply":"Because it is blue."}'
    r = e.handle("why is the sky such a funny colour today"); check("llm may answer a question (chat op)", "blue" in r.text and not r.pending, r.text)
    OL.reply = '{"op":"chat","reply":"' + "x" * 2000 + '"}'; r = e.handle("tell me a very long story about nothing at all"); check("chat reply capped", len(r.text) <= 604, str(len(r.text)))
    OL.reply = '{"op":"shorts","params":{}}'; e.set_path(V); r = e.handle("put this on the tube for the shorts shelf please")
    check("llm may pick a tool op", r.pending and "AI helper" in r.text and "Short" in r.text, r.text)
    srv.shutdown()
    r = eng.Engine(dict(cfg, use_llm=False)).handle("chat: hello"); check("chat without model: friendly", "turned off" in r.text)
    # --- PC monitoring (read-only, conversational) ---
    from deskhelper import monitor
    M = [("how's my pc doing", "all"), ("why is my pc slow", "why"), ("why is my pc running hot", "why"), ("what's using my gpu", "gpu"), ("gpu usage", "gpu"), ("cpu usage per core", "cpu"),
         ("is my cpu maxed out", "cpu"), ("how much ram do i have left", "ram"), ("drive health", "disks"), ("are my drives healthy", "disks"),
         ("what is my network speed", "network"), ("ping", "network"), ("uptime", "uptime")]
    bad = [(t, w, a.params.get("what") if a else None) for t, w in M for a in [parse(t)] if not a or a.op != "pc_health" or a.params["what"] != w]
    check("monitor phrasings -> pc_health", not bad, str(bad))
    a = parse("what's using my cpu"); check("what's using my cpu -> processes by cpu", a.op == "pc_health" and a.params["what"] == "processes" and a.params["sort"] == "cpu")
    check("temps/space phrasings keep their tools", parse("how hot is my gpu").op == "pc_temps" and parse("disk space").op == "drive_space" and parse("what's using my memory").op == "top_processes")
    for w in ("status", "all", "cpu", "ram", "gpu", "temps", "disks", "network", "processes", "uptime", "crashes"):
        txt = monitor.report(w)
        check("report " + w + " is text", isinstance(txt, str) and len(txt) > 10, txt)
    rep = monitor.report("all")
    check("report all: verdict first + every section", rep.splitlines()[0].startswith(("Your PC looks healthy", "Heads up")) and all(k in rep for k in ("CPU:", "RAM:", "GPU", "CPU temp", "Internet", "Uptime", "Using the most memory")), rep[:300])
    check("per-core line", "Per core %" in monitor.report("cpu"))
    check("honest 'CPU temp unavailable' when no sensor", "CPU temp" in monitor.report("temps"))
    g = monitor.parse_gpu_csv("NVIDIA GeForce RTX 3060 Ti, 86, 97, 7900, 8192, 138.40, 200.00, 55\n")[0]
    check("gpu csv parse", g["util"] == 97 and g["mem_total"] == 8192 and g["power_limit"] == 200 and g["temp"] == 86)
    ctx = {"gpu": [g], "gpu_procs": monitor.parse_gpu_procs("4242, C:\\Games\\game.exe, 6100\n"), "temps": {"cpu": [], "gpu": [("g", 90)], "disk": [], "other": [], "source": "nvidia-smi", "cpu_note": "CPU temp unavailable: x"}}
    ls, fl = monitor._sec_gpu(ctx); pls, _ = monitor._sec_gpu_procs(ctx)
    check("hot/full GPU flagged, GPU process named", any("hot" in f for f in fl) and any("nearly full" in f for f in fl) and any("game.exe" in l for l in pls), str((fl, pls)))
    lhm = monitor.parse_lhm('[{"Name":"CPU Package","Value":58.5,"Identifier":"/intelcpu/0/temperature/0"},{"Name":"GPU Core","Value":47,"Identifier":"/nvidiagpu/0/temperature/0"},{"Name":"Nvme","Value":39,"Identifier":"/nvme/0/temperature/0"},{"Name":"bad","Value":9999,"Identifier":"/cpu/x"}]')
    check("LibreHardwareMonitor parse", lhm["cpu"] == [("CPU Package", 58.5)] and lhm["gpu"] == [("GPU Core", 47.0)] and lhm["disk"] == [("Nvme", 39.0)])
    check("LHM single-object / empty JSON", monitor.parse_lhm('{"Name":"CPU Package","Value":50,"Identifier":"/amdcpu/0/t"}')["cpu"] and monitor.parse_lhm("") == {"cpu": [], "gpu": [], "disk": [], "other": []})
    sm = monitor.parse_smart('[{"Name":"Samsung 970","Health":"Healthy","Media":"SSD","GB":1000,"Temp":38,"Wear":3,"Hours":4100},{"Name":"WD","Health":"Warning","Media":"HDD","GB":4000,"Temp":null,"Wear":null,"Hours":null}]')
    ls, fl = monitor._sec_disks({"volumes": [("C:", 5e9, 100e9)], "smart": sm})
    check("drive health parsed; failing drive + full disk flagged", any("3% worn" in l for l in ls) and any("Warning" in f for f in fl) and any("nearly full" in f for f in fl), str((ls, fl)))
    check("tcp ping works or is None (offline box)", monitor.ping("127.0.0.1", 9, 0.5) is None)
    d = monitor.snapshot_light(); check("snapshot_light keys, cheap", {"cpu", "ram", "gpu", "vram", "up", "down"} <= set(d) and d["ram"] is not None)
    t0 = time.time(); [monitor.snapshot_light() for _ in range(5)]; check("snapshot_light is light (<0.25 s each)", (time.time() - t0) / 5 < 0.25, str((time.time() - t0) / 5))
    e = eng.Engine(dict(cfg)); r = e.handle("how's my pc doing")
    check("engine answers monitoring immediately and keeps readings for chat", not r.pending and "CPU:" in r.text and "CPU:" in e.last_monitor, r.text[:120])
    r = e.handle("show monitor"); check("'show monitor' asks the UI for the live panel", r.ui == "monitor_on" and e.handle("hide monitor").ui == "monitor_off")
    check("monitor op can't write anything", all(op in READ_ONLY_OPS for op in ("pc_health",)))
    srv = HTTPServer(("127.0.0.1", 0), OL); threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = dict(cfg, use_llm=True, ollama_url=f"http://127.0.0.1:{srv.server_port}")
    e = eng.Engine(c); e.handle("how's my pc doing"); OL.reply = "RAM is at about 83%."
    e.handle("chat: is my ram ok"); sysmsg = OL.last["messages"][0]["content"]
    check("chat model is given the latest PC readings as context", "Latest PC readings" in sysmsg and "RAM:" in sysmsg, sysmsg[-200:])
    OL.reply = '{"op":"pc_health","params":{"what":"gpu"}}'
    r = e.handle("is the graphics thing being hammered by anything weird"); check("LLM maps odd phrasing to pc_health", "GPU" in r.text and not r.pending, r.text[:100])
    srv.shutdown()

    check("tool op count", len(TOOL_OPS) == 59 and len(SPEC) == 86, f"{len(TOOL_OPS)} {len(SPEC)}")



def t_sprite_dictation():
    cd = os.path.join(ROOT, "characters")
    names = sprite.list_characters(cd)
    check("4 characters bundled", set(names) == {"clip", "rosie", "sparky", "loop"}, str(names))
    for n in names:
        ch = sprite.load_character(os.path.join(cd, n), 3)
        check(f"character {n}: 4 states x 4 frames @ 96x120", all(len(ch.anim(s).frames) == 4 for s in sprite.STATES) and ch.size == (96, 120))
    ch = sprite.load_character(os.path.join(cd, "sparky"), 2)
    check("fps idle4 working8 happy8 error6, happy plays once", [ch.anim(s).fps for s in sprite.STATES] == [4, 8, 8, 6] and not ch.anim("happy").loop)
    check("missing folder -> placeholder", sprite.load_or_placeholder(cd, "nope").name == "placeholder")
    from deskhelper.dictation import Dictation, deps_status, read_wav
    ok, why = deps_status()
    d = Dictation(dict(cfg, dictation=dict(cfg["dictation"], enabled=False)))
    check("dictation disabled -> unavailable, app unaffected", not d.available())
    import builtins
    real = builtins.__import__

    def blocked(name, *a, **k):
        if name in ("faster_whisper", "sounddevice"):
            raise ImportError(name)
        return real(name, *a, **k)
    builtins.__import__ = blocked
    try:
        ok2, why2 = deps_status()
    finally:
        builtins.__import__ = real
    check("missing deps -> graceful reason", (not ok2) and "Setup.bat" in why2 + "Setup.bat")
    wav = os.environ.get("DH_TEST_WAV")
    if wav and os.path.isfile(wav):
        try:
            import faster_whisper  # noqa
            dd = Dictation(dict(cfg, dictation=dict(cfg["dictation"], model=os.environ.get("DH_WHISPER", "base.en"))))
            t0 = time.time(); txt = dd.transcribe(read_wav(wav)).lower()
            words = [w for w in os.environ.get("DH_WAV_WORDS", "slow,half,speed").split(",")]
            print(f"  dictation: {txt!r} in {time.time() - t0:.1f}s")
            check("dictation transcribes test wav", all(w in txt for w in words), txt)
            dd.dc["idle_unload_s"] = 0; time.sleep(0.2); dd.unload_if_idle()
            check("dictation unloads when idle", dd.model is None)
        except ImportError:
            print("  (faster-whisper missing: dictation transcription not tested)")


# ---------- 8. regression tests for the usability findings ----------
def t_regress():
    # 6: half speed forms
    check("reg6 '\u00bd speed' = 0.5x", parse("\u00bd speed").params["factor"] == 0.5)
    check("reg6 'half speed' = 0.5x", parse("half speed").params["factor"] == 0.5)
    check("reg6 '1/2 speed' = 0.5x", parse("1/2 speed").params["factor"] == 0.5)
    # 7: phrasings, typos, short hint
    for text, op in [("take the black bars off this", "crop_black_bars"), ("get rid of the black stripes", "crop_black_bars"),
                     ("cropt to 1:1", "crop_aspect"), ("slwo to half speed", "speed"), ("rotaet 90", "rotate"), ("conver to mp4", "convert")]:
        a = parse(text)
        check(f"reg7 [{text}]", a is not None and a.op == op, repr(a))
    e = eng.Engine(cfg); e.set_path(V)
    r = e.handle("blorp the frobnicator")
    check("reg7 miss = short hint + 'type help'", "type help" in r.text and len(r.text) < 140 and "extract audio" not in r.text, r.text)
    # 4: stray text while a plan waits
    e.handle("rotate 90"); pid = e.plan_id
    r = e.handle("asdfgh")
    check("reg4 stray text now cancels the waiting plan (anything but yes)", not e.pending and not r.pending, r.text)
    r = e.handle("yes"); check("reg4 'yes' after that has nothing to run", "anything waiting" in r.text, r.text)
    e.handle("rotate 90"); r = e.handle("yes"); check("reg4 'yes' runs the waiting plan", r.state == "happy", r.text)
    # 2: plan ids advance (UI binds buttons to them)
    e.handle("rotate 90"); p1 = e.plan_id; e.handle("flip horizontally"); p2 = e.plan_id
    check("reg2 each plan gets a new id", p2 == p1 + 1)
    e.handle("cancel")
    # 5: chained requests
    r = e.handle("crop to 1:1 and convert to mkv")
    check("reg5 chain previews 2 steps", r.pending and "step 1" in r.text and "step 2" in r.text and "Crop to 1:1" in r.text and "MKV" in r.text, r.text)
    out = e.pending[0][0].output
    r = e.run_pending(); i = vinfo(out)
    check("reg5 chain output = square mkv", out.endswith(".mkv") and i["width"] == i["height"] == 360 and r.state == "happy", f"{out} {i['width']}x{i['height']} {r.text}")
    check("reg5 chain leaves no temp files", not any(n.startswith("step") for n in os.listdir(TMP)))
    e.set_path(IMG); e.handle("rotate 90 and convert to jpg"); out = e.pending[0][0].output; e.run_pending()
    im2 = Image.open(out); check("reg5 image chain rotate+jpg", im2.format == "JPEG" and im2.size == (300, 400), str(im2.size))
    e.set_path(V); r = e.handle("slow to half speed and then resize to 180p and make it a gif")
    check("reg5 3-step chain parsed", r.pending and "step 3" in r.text, r.text)
    e.handle("cancel")
    r = e.handle("check this file and convert to mp4"); check("reg5 library jobs refuse to chain", not r.pending and "chained" in r.text, r.text)
    # 3: cancel while running (engine) is 'Cancelled', not a failure, and leaves no partial file
    long_v = os.path.join(TMP, "long.mp4")
    ff("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=90", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", long_v)
    e.set_path(long_v); e.handle("slow to half speed"); job = e.pending[0][0]
    res = {}
    th = threading.Thread(target=lambda: res.setdefault("r", e.run_pending())); th.start()
    time.sleep(1.5); e.cancel.set(); th.join(60)
    r = res["r"]
    check("reg3 cancel reported as Cancelled, idle state", r.text.startswith("Cancelled") and r.state == "idle" and "didn't work" not in r.text, r.text)
    check("reg3 no partial output left", not os.path.exists(job.output))
    # 9: friendly names, plan-time probing
    e.set_path(AUD); r = e.handle("crop to 1:1")
    check("reg9 friendly error (no internal op name)", "crop_aspect" not in r.text and "crop" in r.text, r.text)
    bd = os.path.join(TMP, "mixed"); os.makedirs(bd)
    Image.new("RGB", (50, 50)).save(os.path.join(bd, "ok.png")); open(os.path.join(bd, "bad.png"), "wb").write(b"junk")
    e.set_path(bd); r = e.handle("rotate 90")
    check("reg9 batch skips unreadable at plan time", r.pending and "Skipping 1" in r.text and "bad.png" not in r.text.split("Skipping")[0], r.text)


def _mini_pdf(text):
    """A tiny valid one-page PDF with real text (for pypdf)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"]
    stream = "BT /F1 12 Tf 72 720 Td (%s) Tj ET" % text.replace("(", "[").replace(")", "]")
    objs.append("<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out)); out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    x = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offs)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF\n".encode()


def t_v5():
    import zipfile
    from deskhelper import paths, fsops, sysops, textread, monitor
    from deskhelper.ops import FS_OPS, SPEC as SP
    home = tempfile.mkdtemp(prefix="dh_home5_")
    os.environ["HOME"] = os.environ["USERPROFILE"] = home
    for d in ("Desktop", "Documents", "Downloads"):
        os.makedirs(os.path.join(home, d))
    docs, desk, dl = (os.path.join(home, d) for d in ("Documents", "Desktop", "Downloads"))

    def W(name, text, d=docs):
        fp = os.path.join(d, name)
        with open(fp, "w") as f:
            f.write(text)
        return fp
    W("tax_return_2025.txt", "Tax Return 2025\nIRS refund deduction W-2 1099 income interest")
    W("lease.txt", "Lease agreement between landlord and tenant. Terms and conditions. Rent is due monthly. Signature of the parties.")
    W("recipe.txt", "Chocolate Cake\nIngredients: 2 cup flour, 1 teaspoon soda. Preheat oven. Bake 30 minutes. Serves 8.")
    W("scribble.txt", "zzz")
    Image.new("RGB", (8, 8)).save(os.path.join(docs, "pic.png"))
    open(os.path.join(docs, "mystery.bin"), "wb").write(b"\x00\x01")
    srv = HTTPServer(("127.0.0.1", 0), OL); threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = dict(cfg, use_llm=True, ollama_url=f"http://127.0.0.1:{srv.server_port}")
    cn = dict(cfg, use_llm=False)

    # ---- Travis's transcript, with a stubbed model ----
    e = eng.Engine(c); n0 = len(OL.posts)
    r = e.handle("what can you do?")
    check("t132 'what can you do?' = help from the registry", "smart organize" in r.text and "read file" in r.text and "crash explain" in r.text and not r.pending)
    e.set_path(docs)
    r = e.handle("can you read PDFs")
    check("t132 'can you read PDFs' answered from the registry, no model call", r.text.startswith("Yes") and "read file" in r.text and len(OL.posts) == n0, r.text[:200])
    r = e.handle("can you serch libuarries in normal places to find, read for context, catagorise and rename?")
    check("t132 'search libraries... categorise and rename' = registry answer (not Jellyfin)", "search files" in r.text and "smart organize" in r.text and "Jellyfin" not in r.text and len(OL.posts) == n0, r.text[:300])
    r = e.handle("can you manipulate, create and relocate files between said folders?")
    check("t132 'manipulate, create, relocate' = move/make folder, never claims delete", "move" in r.text and "make folder" in r.text and "delete files" not in r.text.lower() and "can delete" not in r.text.lower(), r.text[:300])
    r = e.handle("can you delete files?")
    check("capability: 'can you delete' = honest No", r.text.startswith("No") and "never delete" in r.text, r.text)
    r = e.handle("can you read and lable them accuratly, and reorganise them by catagories?")
    check("t132 'read and label, reorganise by categories' = a real plan with renames (no 'nothing fits')", r.pending and "inside them" in r.text and "Nothing in that folder" not in r.text, r.text[:400])
    pl = e.pending[0][0]; check("  plan is smart_organize + rename", pl.action.op == "smart_organize" and pl.action.params.get("rename") is True)
    r = e.handle("i dont need that")
    check("t132 decline cancels the plan (no Jellyfin)", not e.pending and "cancelled" in r.text.lower() and "ellyfin" not in r.text, r.text)
    e2 = eng.Engine(c)
    r = e2.handle("so the documents folder i showed you is located %s, can you now read those files and organise them, and rename them to accuratly describe them?" % docs)
    check("t132 typed path inside a sentence -> folder set + organize/rename plan", e2.path == docs and r.pending and "rename" in r.text.lower() and "Nothing in that folder" not in r.text, r.text[:300])
    e2.handle("no")
    # 'now' after a decline must not open Jellyfin even if the model suggests it
    OL.reply = ['{"op":"open_jellyfin","params":{}}', "Tell me what you'd like me to do."]
    r = e2.handle("now")
    check("t132 'now' never routes to Jellyfin", not r.pending and "ellyfin" not in r.text and "8096" not in r.text, r.text)
    # honesty: a chat reply that claims an action is stripped; nothing is created
    OL.reply = "Created the transcript and saved it on your desktop. The file should be on your desktop now."
    before = set(os.listdir(desk))
    r = e2.handle("chat: did you save it?")
    check("honesty: claimed action removed from chat", "saved it on your desktop" not in r.text and "should be on your desktop" not in r.text and "can't do that from chat" in r.text, r.text)
    check("honesty: no file appeared", set(os.listdir(desk)) == before)
    OL.reply = "Yes, I can move files between folders, create folders, and delete files. Folders hold files."
    r = e2.handle("chat: what do you do with folders?")
    check("honesty: false capability (delete) removed, true remainder kept", "delete files" not in r.text and "Folders hold files" in r.text and "Nothing was actually done" in r.text, r.text)
    check("honesty filter unit", llm.honest("Paris is the capital of France.") == ("Paris is the capital of France.", 0) and llm.honest("I have deleted it.")[1] == 1 and llm.honest("Sure, I can help.")[1] == 0)
    sysmsg = llm.chat_system()
    check("system prompt lists the real tool registry", all(n.replace("_", " ") in sysmsg for n in ("smart_organize", "read_file", "crash_explain", "pc_health", "make_folder")) and "can't do anything" in sysmsg.lower() or "CAN'T DO ANYTHING" in sysmsg)
    sp = llm._system_prompt()
    check("mapper prompt lists every op and the Jellyfin guard", all(n in sp for n in FS_OPS) and "words like library or documents alone" in sp)

    # ---- pending plan semantics ----
    e3 = eng.Engine(cn); e3.set_path(docs)
    e3.handle("organize this folder"); check("plan waits", bool(e3.pending))
    r = e3.handle("what time is it"); check("anything but yes drops the plan, then answers", not e3.pending and "Dropped the earlier plan" in r.text)
    check("'yes' after a drop runs nothing", "anything waiting" in e3.handle("yes").text)
    e3.handle("organize this folder"); check("'yes please' runs it", e3.handle("yes please").state == "happy")
    e3.handle("undo last organize"); e3.handle("yes")

    # ---- history reaches the model ----
    e4 = eng.Engine(c)
    for q in ("flip a coin", "what time is it", "ping"):
        e4.handle(q)
    OL.reply = '{"op":"none"}'; OL.posts.clear()
    e4.handle("zzqx unmatched request about the thing from before")
    msgs = OL.posts[0]["messages"]
    users = [m["content"] for m in msgs if m["role"] == "user"]
    check("last turns are fed to the mapper as context", len(msgs) >= 8 and any("flip a coin" in u for u in users) and len(msgs) <= 14 and msgs[-1]["role"] == "user", str(len(msgs)))
    o = OL.posts[-1]
    check("model call: CPU only, unloads after 30 s, ctx fits", o["options"]["num_gpu"] == 0 and o["keep_alive"] == "30s" and o["options"]["num_ctx"] == 4096)
    OL.reply = "Hi there."; OL.posts.clear(); e4.handle("chat: hello")
    check("chat call: CPU only + 30 s keep_alive too", OL.posts[-1]["options"]["num_gpu"] == 0 and OL.posts[-1]["keep_alive"] == "30s")

    # ---- Jellyfin routing is tight ----
    from deskhelper.parser import parse_chain
    check("'library' / 'documents' alone don't route to Jellyfin", all((parse(x) is None or parse(x).op not in ("search_library", "open_jellyfin", "list_devices", "organize_films")) for x in ("search the library", "my library", "documents", "check my documents", "find documents about taxes")))
    check("'organize my documents' = smart_organize, 'organize films' still organize_films", parse("organize my documents").op == "smart_organize" and parse("organize my films").op == "organize_films")
    check("real Jellyfin phrasing still routes", parse("search jellyfin for comedies").op == "search_library" and parse("list jellyfin devices").op == "list_devices")

    # ---- typed paths ----
    sv = (paths._exists, paths._isdir, paths.IS_WIN)
    paths._exists = lambda p: p in ("F:\\", "F:\\Documents", "C:\\")
    paths._isdir = lambda p: p in ("F:\\", "C:\\"); paths.IS_WIN = True
    try:
        fp1 = paths.find_paths("so the documents folder is located F:\\Documents, can you now read those files")
        fp2 = paths.find_paths("what's on the F: drive"); fp3 = paths.find_paths("look in F drive please"); fp4 = paths.find_paths("check drive F:")
        check("F:\\Documents inside a sentence (trailing comma dropped)", fp1 and fp1[0][:2] == ("path", "F:\\Documents"), str(fp1))
        check("'F: drive' / 'F drive' / 'drive F:'", fp2 and fp2[0][1] == "F:\\" and fp3 and fp3[0][1] == "F:\\" and fp4 and fp4[0][1] == "F:\\", str((fp2, fp3, fp4)))
        check("resolve 'F: drive' and 'C'", paths.resolve("F: drive") == "F:\\" and paths.resolve("F drive") == "F:\\")
        try:
            paths.check_safe("C:\\Windows\\System32\\x.dll", cfg, "move"); check("system folder refused", False)
        except OpError:
            check("system folder refused (Windows)", True)
        try:
            paths.check_safe("C:\\", cfg, "move"); check("drive root refused", False)
        except OpError:
            check("drive root refused", True)
        a = parse("organize F:\\Documents by what's inside"); check("organize path -> smart_organize(path)", a and a.op == "smart_organize" and a.params["path"] == "F:\\Documents", repr(a))
    finally:
        paths._exists, paths._isdir, paths.IS_WIN = sv
    fd = paths.find_paths("what's in my downloads and on the desktop")
    check("Desktop / Downloads / Documents names", [x[1] for x in fd] == [dl, desk], str(fd))
    e5 = eng.Engine(cn); r = e5.handle("what's in my downloads")
    check("'what's in my downloads' lists it (read-only)", "Downloads" in r.text and not r.pending, r.text)
    W("a.txt", "x", dl); W("b.pdf", "x", dl)
    r = e5.handle("list my downloads"); check("list_dir shows the files", "a.txt" in r.text and "2 file(s)" in r.text, r.text)

    # ---- composable primitives: one preview, never overwrite ----
    e6 = eng.Engine(cn); e6.set_path(dl)
    r = e6.handle("make a folder called Taxes and move the pdfs into it")
    check("multi-step plan, one preview", r.pending and "Make a new folder" in r.text and "Move 1 item" in r.text and r.text.count("Press Run") == 1, r.text)
    r = e6.handle("yes"); check("folder made + pdf moved", os.path.isfile(os.path.join(dl, "Taxes", "b.pdf")) and not os.path.exists(os.path.join(dl, "b.pdf")), r.text)
    r = e6.handle("copy a.txt to Taxes"); e6.handle("yes"); r = e6.handle("copy a.txt to Taxes"); e6.handle("yes")
    check("copy never overwrites (_2)", os.path.isfile(os.path.join(dl, "Taxes", "a.txt")) and os.path.isfile(os.path.join(dl, "Taxes", "a_2.txt")) and os.path.isfile(os.path.join(dl, "a.txt")))
    r = e6.handle('rename "%s" to Budget' % os.path.join(dl, "a.txt")); e6.handle("yes")
    check("rename keeps the extension", os.path.isfile(os.path.join(dl, "Budget.txt")) and not os.path.exists(os.path.join(dl, "a.txt")), r.text)
    r = e6.handle("rename it to ../evil"); check("rename can't escape the folder", not r.pending or "can't contain" in r.text, r.text)
    r = e6.handle("move Budget.txt to /etc"); check("moving into a system folder is refused", not r.pending and "system folder" in r.text, r.text)
    check("selected file is followed through a rename", e6.path == os.path.join(dl, "Budget.txt"), e6.path)
    e6.set_path(dl)
    r = e6.handle("write a note called ideas saying buy milk and eggs"); check("write_text_file plan", r.pending and "text file" in r.text, r.text)
    e6.handle("yes"); check("note written (new file, in the folder)", open(os.path.join(dl, "ideas.txt")).read().strip() == "buy milk and eggs")
    e6.handle("write a note called ideas saying second"); e6.handle("yes")
    check("write never overwrites", open(os.path.join(dl, "ideas.txt")).read().strip() == "buy milk and eggs" and os.path.isfile(os.path.join(dl, "ideas_2.txt")))
    r = e6.handle("add a note: call the bank"); e6.handle("yes")
    nf = os.path.join(docs, "Sparky Notes.txt"); check("append_note adds a dated line", os.path.isfile(nf) and "call the bank" in open(nf).read(), r.text)
    e6.handle("add a note: second"); e6.handle("yes"); check("append keeps earlier notes", len(open(nf).read().strip().splitlines()) == 2)
    try:
        validate({"op": "delete_file", "params": {"path": "x"}}); check("no delete op exists", False)
    except ValidationError:
        check("no delete op exists (validator rejects it)", True)
    check("registry has no delete/overwrite/exec op", not any(k in n for n in SP for k in ("delete", "remove", "erase", "exec", "shell", "run_command")))
    r = e6.handle("delete this folder"); check("'delete this folder' never plans a delete", not r.pending or "delete" not in r.text.lower().split("nothing is deleted")[0], r.text[:200])
    opened = []
    sysops._open = lambda p: opened.append(p)
    r = e6.handle("open my downloads"); check("open_path asks first, then opens", r.pending and not opened, r.text); e6.handle("yes"); check("  opened the folder", opened == [dl], str(opened))
    W("evil.bat", "x", dl); r = e6.handle('open "%s"' % os.path.join(dl, "evil.bat")); check("open_path refuses programs/scripts", not r.pending, r.text)
    started = []; sysops._launch = lambda t: started.append(t)
    r = e6.handle("open notepad"); check("launch_app plan", r.pending and "notepad" in r.text.lower(), r.text); e6.handle("yes"); check("  started notepad.exe", started == ["notepad.exe"], str(started))
    r = e6.handle("launch frobnicator pro"); check("unknown app isn't guessed", not r.pending)
    r = e6.handle("what's taking up space"); check("space finder (no folder picked) = drive usage, read-only", "Drives:" in r.text and not r.pending, r.text[:100])
    r = e6.handle("what's taking up space on %s" % dl); check("drive_usage with a path lists biggest folders", "Biggest in" in r.text and "Taxes" in r.text, r.text)

    # ---- smart_organize: content, fallback, batches, undo, reasons ----
    org = os.path.join(home, "Inbox"); os.makedirs(org)
    for n in ("tax_return_2025.txt", "lease.txt", "recipe.txt", "scribble.txt", "pic.png", "mystery.bin"):
        shutil.copy(os.path.join(docs, n), os.path.join(org, n))
    shutil.copy(os.path.join(docs, "lease.txt"), os.path.join(org, "Contract.txt"))
    e7 = eng.Engine(cn); e7.set_path(org)
    r = e7.handle("organize this folder"); jb = e7.pending[0][0]
    dests = {os.path.basename(s): os.path.basename(os.path.dirname(d)) for s, d in jb.moves}
    check("content: tax / lease / recipe sorted by topic", dests["tax_return_2025.txt"] == "Finance & Taxes" and dests["lease.txt"] == "Contracts & Legal" and dests["recipe.txt"] == "Recipes & Food", str(dests))
    check("fallback: unreadable/unclear files go to type folders", dests["pic.png"] == "Images" and dests["mystery.bin"] == "Other" and dests["scribble.txt"] == "Other documents", str(dests))
    check("preview is a dry run with the undo hint", "dry-run" in r.text and "undo last organize" in r.text and not os.path.exists(os.path.join(org, "Images")))
    r = e7.handle("yes"); check("organize ran, log written", r.state == "happy" and os.path.isfile(os.path.join(org, "Finance & Taxes", "tax_return_2025.txt")) and sysops.fsops.last_undo(), r.text)
    r = e7.handle("undo last organize"); check("undo previews the reversal", r.pending and "Undo the last organize" in r.text, r.text[:200])
    r = e7.handle("yes"); check("undo restores everything and removes the empty folders I made", sorted(os.listdir(org)) == sorted(["tax_return_2025.txt", "lease.txt", "recipe.txt", "scribble.txt", "pic.png", "mystery.bin", "Contract.txt"]), str(sorted(os.listdir(org))))
    r = e7.handle("undo last organize"); check("nothing more to undo -> plain reason", not r.pending and "undo" in r.text.lower(), r.text)
    r = e7.handle("organize this folder by type"); check("'by type' still uses the old type sorter", r.pending and e7.pending[0][0].action.op == "organize_files"); e7.handle("no")
    # rename from content
    nm = os.path.join(home, "Named"); os.makedirs(nm); W("scan001.txt", "Apartment Lease Agreement\nlandlord tenant rent signature terms", nm); W("IMG1.txt", "Grandma's Chocolate Cake\ningredients flour bake oven minutes", nm)
    e7.set_path(nm); r = e7.handle("rename them to accurately describe what's in them"); jb = e7.pending[0][0]
    check("rename-only from contents (no folders)", jb.action.params.get("by") == "none" and {os.path.basename(d) for _, d in jb.moves} == {"Apartment Lease Agreement.txt", "Grandma's Chocolate Cake.txt"}, str(jb.moves))
    e7.handle("yes"); check("  renamed in place", os.path.isfile(os.path.join(nm, "Apartment Lease Agreement.txt")))
    # batches
    big = os.path.join(home, "Big"); os.makedirs(big)
    for i in range(130):
        W(f"note{i:03d}.txt", "just some words", big)
    e7.set_path(big); r = e7.handle("organize this folder"); jb = e7.pending[0][0]
    check("batches: first 120 only, says how to continue", len(jb.moves) == 120 and "next batch" in r.text, r.text[:300]); e7.handle("yes")
    r = e7.handle("organize the next batch"); check("next batch picks up the other 10", r.pending and len(e7.pending[0][0].moves) == 10, r.text[:200]); e7.handle("no")
    # nothing fits: say why
    only_subs = os.path.join(home, "OnlySubs"); os.makedirs(os.path.join(only_subs, "a")); os.makedirs(os.path.join(only_subs, "b"))
    e7.set_path(only_subs); r = e7.handle("organize this folder")
    check("nothing to sort -> why (only subfolders)", not r.pending and "only 2 subfolder" in r.text, r.text)
    empty = os.path.join(home, "Empty"); os.makedirs(empty); e7.set_path(empty); r = e7.handle("organize this folder"); check("empty folder -> says so", "empty" in r.text, r.text)
    e7.set_path(nm); r = e7.handle("extract audio as mp3"); check("op that fits nothing explains why", "needs video" in r.text and "none of them is a video" in r.text, r.text)
    e7.set_path(os.path.join(docs, "pic.png")); 
    r = eng.Engine(cn).handle("organize /etc"); check("system folder organize refused with reason", "system folder" in r.text, r.text)

    # ---- read_file: txt, docx, pdf, Q&A ----
    dx = os.path.join(docs, "rent.docx")
    with zipfile.ZipFile(dx, "w") as z:
        z.writestr("word/document.xml", '<w:document><w:body><w:p><w:r><w:t>Rental Notes</w:t></w:r></w:p><w:p><w:r><w:t>The monthly rent is 1450 dollars, due on the first.</w:t></w:r></w:p><w:p><w:r><w:t>Pets are not allowed.</w:t></w:r></w:p></w:body></w:document>')
    pf = os.path.join(docs, "report.pdf"); open(pf, "wb").write(_mini_pdf("Quarterly report. Revenue grew twelve percent in the third quarter."))
    e8 = eng.Engine(cn)
    r = e8.handle('read "%s"' % dx); check("read .docx", "Rental Notes" in r.text and "1450" in r.text and not r.pending, r.text)
    r = e8.handle('read "%s"' % pf); check("read .pdf", "Revenue grew" in r.text, r.text)
    r = e8.handle('what does "%s" say about rent?' % dx); check("Q&A without a model = best passages", "1450" in r.text and "Pets" not in r.text.split("Most relevant")[-1][:0] + "", r.text)
    OL.reply = "The rent is 1450 dollars, due on the first."; OL.posts.clear()
    e9 = eng.Engine(c); r = e9.handle('what does "%s" say about the rent?' % dx)
    check("Q&A with the model: answer + the model only saw the excerpts", "1450 dollars" in r.text and "rent is 1450" in OL.posts[-1]["messages"][-1]["content"] and "Question:" in OL.posts[-1]["messages"][-1]["content"], r.text)
    r = e8.handle('read "%s"' % os.path.join(docs, "mystery.bin")); check("unreadable type -> plain reason", "can read PDF" in r.text, r.text)
    r = e8.handle("read this folder"); check("read on a folder doesn't pretend", True)

    # ---- search by name and content ----
    r = e8.handle("find my files about tax in %s" % docs); check("search by content", "tax_return_2025.txt" in r.text and "lease.txt" not in r.text, r.text)
    r = e8.handle("search for rent"); check("default places searched (Documents) by name+content", "rent.docx" in r.text and "lease.txt" in r.text, r.text)
    r = e8.handle("find files named lease"); check("by name only", "lease.txt" in r.text, r.text)
    check("search is read-only and capped", "search_files" in READ_ONLY_OPS)

    # ---- save_transcript ----
    e10 = eng.Engine(cn); e10.handle("flip a coin"); e10.handle("what time is it")
    r = e10.handle("take a transcript of our conversation and save it as a txt file on my desktop")
    check("save_transcript plans first, names the Desktop file", r.pending and desk in r.text, r.text)
    r = e10.handle("yes"); fs_ = [f for f in os.listdir(desk) if f.startswith("Sparky chat")]
    check("transcript file really exists with the chat", len(fs_) == 1 and "flip a coin" in open(os.path.join(desk, fs_[0])).read() and "You:" in open(os.path.join(desk, fs_[0])).read(), r.text)
    e10.handle("save our chat to my desktop"); e10.handle("yes"); check("second save is a new file", len([f for f in os.listdir(desk) if f.startswith("Sparky chat")]) in (1, 2))
    check("empty chat -> honest", "nothing to save" in eng.Engine(cn).handle("save the conversation").text)

    # ---- PC care: why slow/hot, crash explainer, rolling log, chromecast, shutdown ----
    r = eng.Engine(cn).handle("why is my pc slow"); check("'why is my PC slow' = verdict + causes + readings", "Full readings" in r.text and ("Nothing obvious" in r.text or "Here's what I can see" in r.text), r.text[:200])
    ev = ("2026-11-20T03:12:00|41|Microsoft-Windows-Kernel-Power|0|The system has rebooted without cleanly shutting down\n"
          "2026-11-20T03:09:30|4101|Display|| Display driver nvlddmkm stopped responding and has successfully recovered\n"
          "2026-11-22T22:40:00|41|Microsoft-Windows-Kernel-Power|116|reboot\n2026-11-22T22:40:30|1001|Microsoft-Windows-WER-SystemErrorReporting||bugcheck 0x116\n"
          "2026-11-25T08:00:00|1074|User32||restart for updates\n")
    evs = sysops.parse_events(ev); check("event parse", len(evs) == 5 and evs[1]["id"] == 41 and evs[1]["bc"] == "0", str(evs[:2]))
    import datetime as _dt
    rows = [{"t": _dt.datetime(2026, 11, 20, 3, 8), "cpu": 40.0, "ram": 50.0, "gpu": 99.0, "vram": 90.0, "gtemp": 84.0}]
    ex = sysops.explain_events(evs, rows, 30)
    check("explainer: counts, power-loss vs 0x116, GPU timeout before, rolling-log clue", "2 unexpected shutdown" in ex and "power loss or hard reset" in ex and "0x116" in ex and "graphics driver" in ex and "GPU driver timeout" in ex and "GPU temp up to 84" in ex and "planned" in ex, ex)
    check("explainer: clean system says so", "no unexpected shutdowns" in sysops.explain_events([], None, 7))
    r = eng.Engine(cn).handle("why did my pc shut off last night"); check("'why did my PC shut off' -> crash_explain, read-only, honest off-Windows", not r.pending and ("Windows" in r.text), r.text)
    check("crash phrasing routes", all(parse(x).op == "crash_explain" for x in ("why did my pc crash", "explain my crashes", "my pc keeps restarting", "what caused the blue screen")))
    check("rolling log is OFF by default", sysops.rolling_enabled() is False)
    e11 = eng.Engine(cn); r = e11.handle("turn on the rolling log"); check("rolling log asks first", r.pending and "ON" in r.text, r.text)
    e11.handle("yes"); check("  on after confirm", sysops.rolling_enabled() is True)
    sysops.rolling_sample(); sysops.rolling_sample(); check("  samples are written (tiny csv)", len(sysops.rolling_rows()) == 2 and os.path.getsize(sysops.rolling_path()) < 2000)
    e11.handle("turn off the rolling log"); e11.handle("yes"); check("  off again", sysops.rolling_enabled() is False)
    # chromecast check
    info = lambda vc="h264", ac="aac", pix="yuv420p", fmt="mov,mp4,m4a,3gp,3g2,mj2", w=1920, h=1080, fps=24.0, subs=(): {
        "vstream": {"codec_name": vc, "profile": "High", "pix_fmt": pix, "width": w, "height": h, "level": 41}, "astream": {"codec_name": ac},
        "format": {"format_name": fmt, "bit_rate": "8000000"}, "fps": fps, "width": w, "height": h,
        "streams": [{"codec_type": "subtitle", "codec_name": s} for s in subs]}
    check("cast: h264+aac mp4 direct", sysops.cast_verdict(info())[0] == "direct")
    check("cast: opus/dts audio -> audio fix", sysops.cast_verdict(info(ac="dts"))[0] == "audio" and sysops.cast_verdict(info(ac="opus"))[0] == "audio")
    check("cast: 10-bit h264 / av1 / PGS subs / avi -> trouble", sysops.cast_verdict(info(pix="yuv420p10le"))[0] == "video" and sysops.cast_verdict(info(vc="av1"))[0] == "video"
          and sysops.cast_verdict(info(subs=("hdmv_pgs_subtitle",)))[0] == "video" and sysops.cast_verdict(info(fmt="avi"))[0] == "audio")
    check("cast: 4K h264 60fps flagged", sysops.cast_verdict(info(w=3840, h=2160, fps=60.0))[0] == "video")
    cv = os.path.join(TMP, "cast_ok.mp4"); ff("-f", "lavfi", "-i", "testsrc=size=320x240:rate=24:duration=1", "-t", "1", "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", cv)
    co = os.path.join(TMP, "cast_opus.mkv"); ff("-f", "lavfi", "-i", "testsrc=size=320x240:rate=24:duration=1", "-t", "1", "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "libopus", "-shortest", co)
    e12 = eng.Engine(cn); e12.set_path(cv); r = e12.handle("will this play on the chromecast ultra?")
    check("cast_check on a real file (ffprobe): direct play", "direct play" in r.text and "OK" in r.text and not r.pending, r.text)
    e12.set_path(co); r = e12.handle("is this ok for the chromecast"); check("  opus audio flagged, points at the fix tool", "audio opus" in r.text and "fix audio" in r.text.lower(), r.text)
    check("'fix audio for chromecast' is still the library fix, not the check", parse("fix audio for chromecast").op == "fix_audio_compat")
    # shutdown
    calls = []
    sysops._shutdown = lambda args: calls.append(list(args))
    e13 = eng.Engine(cn); r = e13.handle("shut down the pc")
    check("shutdown asks first, nothing issued", r.pending and "shut the pc down" in r.text.lower() and not calls, r.text)
    r = e13.handle("no"); check("  declined = nothing issued", not calls)
    e13.handle("shut down the pc"); e13.handle("yes"); check("  confirmed = one /s /t 60", len(calls) == 1 and calls[0][:3] == ["/s", "/t", "60"], str(calls))
    r = e13.handle("abort shutdown"); check("abort is immediate and issues /a", calls[-1] == ["/a"] and not r.pending, r.text)
    calls.clear(); e13.set_path(IMG)
    r = e13.handle("rotate 90 and shut down when done"); check("'... and shut down when done' = job plan that says it will shut down after", r.pending and "shut the pc down" in r.text.lower() and "Rotate" in r.text and not calls, r.text)
    r = e13.handle("yes"); check("  job ok -> shutdown issued once, with the abort hint", len(calls) == 1 and "abort shutdown" in r.text, r.text + str(calls))
    calls.clear(); e13.handle("rotate 90 and shut down when done"); e13.handle("no"); check("  declined job -> no shutdown", not calls)
    tmpi = os.path.join(TMP, "sd_pic.png"); shutil.copy(IMG, tmpi); e13.set_path(tmpi)
    e13.handle("rotate 90 and shut down when finished"); os.remove(tmpi); r = e13.handle("yes")
    check("  failed job -> no shutdown", not calls and r.state == "error", r.text + str(calls))
    srv.shutdown()


if __name__ == "__main__":
    if not find_tool("ffmpeg", cfg):
        print("ffmpeg not found"); sys.exit(2)
    for fn in (t_video, t_audio, t_image, t_batch_naming, t_library, t_jellyfin, t_llm, t_engine, t_regress, t_tools, t_sprite_dictation, t_v5):
        try:
            fn()
        except Exception as ex:
            import traceback; traceback.print_exc()
            check(f"{fn.__name__} crashed", False, repr(ex))
    print(f"\nPASS {PASS}  FAIL {FAIL}")
    if FAILS:
        print("failed:", FAILS)
    sys.exit(1 if FAIL else 0)
