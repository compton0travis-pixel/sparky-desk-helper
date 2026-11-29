"""UI regression tests under Xvfb: xvfb-run -a -s "-screen 0 1000x900x24" python tests/ui_test.py"""
import os, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DESKHELPER_HOME"] = tempfile.mkdtemp()
from deskhelper.config import load_config
from deskhelper.media import find_tool
from deskhelper.ui import App
from PIL import ImageGrab

cfg = load_config(); cfg["use_llm"] = False
T = tempfile.mkdtemp(); P = F = 0
def check(n, c, x=""):
    global P, F
    if c: P += 1
    else: F += 1; print("FAIL", n, x)
def ff(*a): subprocess.run([find_tool("ffmpeg", cfg), "-v", "error", "-y", *a], check=True)
short = os.path.join(T, "short.mp4"); long_ = os.path.join(T, "long.mp4")
ff("-f", "lavfi", "-i", "testsrc=size=640x360:rate=24:duration=3", "-pix_fmt", "yuv420p", short)
ff("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=90", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", long_)
app = App(cfg); r = app.root
def pump(sec):
    end = time.time() + sec
    while time.time() < end: r.update(); time.sleep(0.02)
def wait(cond, sec=30):
    end = time.time() + sec
    while time.time() < end and not cond(): pump(0.1)
    return cond()
def chat_text(): return app.chat.get("1.0", "end")
def say_and_wait(text):
    app.entry.delete(0, "end"); app.entry.insert(0, text); app.send(); wait(lambda: not app.busy, 30); pump(0.2)

# 1: bubble attaches to Sparky on first open (above and below), with a tail
RY = int(r.winfo_screenheight() * 0.6)      # low enough that the bubble fits above Sparky on any screen size
for ry, side in ((RY, "above"), (40, "below")):
    app.close_bubble(); r.geometry(f"+600+{ry}"); pump(0.3)
    app.open_bubble(); pump(0.6)
    bx, by, bw, bh = app.bub.winfo_rootx(), app.bub.winfo_rooty(), app.bub.winfo_width(), app.bub.winfo_height()
    sx, sy, sw_, sh_ = r.winfo_x(), r.winfo_y(), r.winfo_width(), r.winfo_height()
    near = (by + bh) <= sy + 4 and (by + bh) >= sy - 8 if side == "above" else abs(by - (sy + sh_)) <= 8
    check(f"bubble attached {side} Sparky on first open", near and (bx, by) != (0, 0) and bx + bw >= sx, f"bub={bx},{by},{bw},{bh} sparky={sx},{sy},{sw_},{sh_}")
    check(f"tail drawn {side}", (app.tail_bot if side == "above" else app.tail_top).winfo_ismapped())
    if side == "above":
        ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save("/workspace/desk_helper_shots/ui_v2.png")
r.geometry(f"+600+{RY}"); app.close_bubble(); app.open_bubble(); pump(0.5)

# 9: empty send, folder chip
app.entry.delete(0, "end"); app.send()
check("empty Send nudges instead of silently ignoring", "Type what" in app.status.cget("text"))
d = os.path.join(T, "fold"); os.makedirs(d); app.engine.set_path(d); app._after_path()
check("folder chip says Folder:", app.file_lbl.cget("text").startswith("Folder: fold"), app.file_lbl.cget("text"))
app.engine.set_path(short); app._after_path()

# 2: stale Run/Cancel buttons are retired and inert
say_and_wait("rotate 90"); old = app.engine.plan_id
check("one live button group after plan 1", len(app.live) == 1)
say_and_wait("flip horizontally")
check("old buttons removed when a new plan appears", len(app.live) == 1 and app.engine.plan_id == old + 1)
app.cancel_run(old); app.run_pending(old)
check("old plan's Cancel/Run do nothing to the current plan", app.engine.pending is not None and not app.busy)
say_and_wait("blorp")
check("stray text while a plan waits drops the plan (README: anything else cancels)", app.engine.pending is None and "Dropped the earlier plan" in chat_text())
say_and_wait("rotate 90"); say_and_wait("cancel"); check("typed cancel drops waiting plan", app.engine.pending is None and len(app.live) == 0)

# 3: cancel while running (typed) -> 'Cancelled', not a failure
app.engine.set_path(long_); app._after_path()
say_and_wait("slow to half speed"); out_expected = app.engine.pending[0][0].output
app._enter(); pump(1.5)
check("Running... shows its own Cancel button", app.busy and len(app.live) == 1)
app.entry.insert(0, "cancel"); app.send()
check("cancel accepted while busy", wait(lambda: not app.busy, 30))
pump(0.3); txt = chat_text()
check("cancel shown as Cancelled, not failure", "Cancelled." in txt and "didn't work" not in txt and "Hit a snag" not in txt, txt[-300:])
check("no partial file after cancel", not os.path.exists(out_expected))
check("buttons gone after cancel", len(app.live) == 0)
# 3b: Cancel button
app.engine.set_path(long_); say_and_wait("slow to half speed"); app._enter(); pump(1.2)
app.cancel_running(); wait(lambda: not app.busy, 30); pump(0.3)
check("Cancel button also works", "Cancelled." in chat_text().split("Running...")[-1])
# 5: chain through the UI
app.engine.set_path(short); say_and_wait("crop to 1:1 and convert to mkv")
check("chain plan shown in chat", "step 2" in chat_text()); app._enter(); wait(lambda: not app.busy, 60); pump(0.3)
check("chain finished", os.path.exists(os.path.join(T, "short_crop1x1.mkv")))

# 6 (v6): reminder + alert bubbles: non-modal, no focus grab, no sound, alerts idle unless enabled
from deskhelper import extras, reminders
import threading
reminders._reset(); reminders.add("ui test reminder", time.time() + 0.3); pump(1.0)
check("reminder fires as a bubble beside Sparky (and in the chat log)", app._toast is not None and app._toast.winfo_exists() and "Reminder: ui test reminder" in chat_text())
lbls = [w for w in app._toast.winfo_children()[0].winfo_children() if w.winfo_class() == "Label"]
check("bubble text is the reminder", lbls and "ui test reminder" in lbls[0].cget("text"))
check("bubble is a borderless non-modal overlay (never grabs input)", app._toast.overrideredirect() and app._toast.grab_current() is None)
lbls[0].event_generate("<Button-1>"); pump(0.3)
check("clicking the bubble dismisses it", not app._toast.winfo_exists())
n0 = threading.active_count(); app.cfg["alerts"] = {"enabled": False}; app._alert_last = 0.0
for _ in range(3):
    app._alert_tick()
pump(0.3)
check("alerts OFF: the tick starts no worker thread and sends nothing", threading.active_count() <= n0 and app._alert_last == 0.0 and app.q.empty())
seen = []; orig = extras.alert_check; extras.alert_check = lambda cfg, st, now=None: seen.append(1) or ["Heads up: your GPU is at 90 C (your limit is 85 C)."]
app.cfg["alerts"] = {"enabled": True, "check_s": 15}; app._alert_tick(); wait(lambda: app._toast is not None and app._toast.winfo_exists() and "GPU is at 90" in chat_text(), 5); pump(0.3)
check("alerts ON: one background look -> a Sparky bubble, not a window or toast", seen == [1] and app._toast.winfo_exists() and "GPU is at 90" in chat_text())
app._alert_tick(); pump(0.2)
check("alerts ON: respects check_s (no second look straight away)", seen == [1])
extras.alert_check = orig; app.cfg["alerts"] = {"enabled": False}
src = open(os.path.join(ROOT, "deskhelper", "ui.py"), encoding="utf-8").read()
check("no sound anywhere in the UI", "bell(" not in src and "winsound" not in src)
print(f"UI PASS {P} FAIL {F}")
sys.exit(1 if F else 0)
