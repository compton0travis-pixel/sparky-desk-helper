"""UI under Xvfb: help, an instant read-only answer, a firing timer, and a rename plan. Screenshot to argv[1]."""
import os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DESKHELPER_HOME"] = tempfile.mkdtemp()
from deskhelper.config import load_config
from deskhelper.ui import App
from deskhelper import tools
from PIL import ImageGrab
cfg = load_config(); cfg["use_llm"] = False
app = App(cfg); r = app.root
def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        r.update(); time.sleep(0.02)
def ask(t):
    app.entry.insert(0, t); app.send()
    for _ in range(100):
        pump(0.1)
        if not app.busy: break
d = tempfile.mkdtemp(prefix="Holiday_")
for n in ("IMG 001.JPG", "IMG 002.JPG", "Notes Final.TXT"): open(os.path.join(d, n), "w").write("x")
r.geometry("+560+30"); pump(0.4); app.open_bubble(); pump(0.4)
ask("pc status"); ask("remind me in 1 second to stretch"); pump(1.6)
app.say(app.engine.set_path(d) or "?"); app._after_path()
ask("rename all to lowercase"); pump(0.5)
# live mini-monitor: polls only while open, stops when the bubble closes
ask("show monitor"); t0 = app.mon_ticks; pump(5.2)
ticks_open = app.mon_ticks - t0
shown = bool(app.mon.winfo_ismapped()); label = app.mon_bars["ram"][1].cget("text")
ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(sys.argv[1].replace(".png", "_monitor.png"))
app.close_bubble(); pump(0.5); t1 = app.mon_ticks; pump(4.5)
print("monitor: shown", shown, "| ticks while open", ticks_open, "(want 2-3) | RAM label", label, "| ticks after close", app.mon_ticks - t1, "(want 0) | job cleared", app.mon_job is None)
app.open_bubble(); pump(3.0); print("monitor resumes on reopen:", app.mon_ticks > t1)
errs = [w for w in ("Timer: stretch",) if w not in app.chat.get("1.0", "end")]
print("timer shown:", not errs, "| plan pending:", bool(app.engine.pending), "| files untouched:", sorted(os.listdir(d)))
ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(sys.argv[1])
