"""Drive the real UI under Xvfb, run a request end-to-end, save a screenshot. xvfb-run -a python tests/ui_shot.py OUT.png"""
import os, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DESKHELPER_HOME"] = tempfile.mkdtemp()
from deskhelper.config import load_config
from deskhelper.ui import App
from PIL import ImageGrab
out = sys.argv[1]
cfg = load_config(); cfg["use_llm"] = False
app = App(cfg)
r = app.root
def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        r.update(); time.sleep(0.02)
V = sys.argv[2]
r.geometry("+600+40"); pump(0.5)
app.open_bubble(); pump(0.5)
app.say(app.engine.set_path(V) or "?"); app._after_path()
app.entry.insert(0, "slow to half speed"); app.send(); pump(1.0)
shot_plan = out.replace(".png", "_plan.png")
ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(shot_plan)
app._enter(); 
for _ in range(100):
    pump(0.2)
    if not app.busy: break
pump(0.4)
ImageGrab.grab(xdisplay=os.environ["DISPLAY"]).save(out)
print("busy", app.busy, "state", app.state, "last:", app.chat.get("end-8l", "end").strip()[:200].replace("\n"," | "))
