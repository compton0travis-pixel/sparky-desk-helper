"""Sparky overlay + Windows-XP-style messenger bubble (tkinter)."""
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog

from PIL import Image, ImageTk

from . import __version__, extras, llm, reminders, sprite, userdata
from .dictation import Dictation
from .engine import GREETING, NO, YES, Engine, Reply
from .media import IS_WIN

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except Exception:  # drag-and-drop is optional
    TkinterDnD = None
    DND_FILES = None

KEY = "#FF00FF"            # colour made see-through on Windows
FALLBACK_BG = "#C9D6F2"    # where transparency isn't available (e.g. Linux test run)
FONT = ("Tahoma", 9)
FONT_B = ("Tahoma", 9, "bold")
FONT_S = ("Tahoma", 8)
TAIL = 14
XP_BLUE, XP_BLUE_DARK, XP_BEIGE = "#0A5BE0", "#0831D9", "#ECE9D8"
VK = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10}


def vk_code(name):
    name = name.lower()
    if name in VK:
        return VK[name]
    if name.startswith("f") and name[1:].isdigit():
        return 0x70 + int(name[1:]) - 1
    return ord(name.upper()[0])


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.engine = Engine(cfg)
        self.q = queue.Queue()
        self.user = userdata.load()
        self.root = TkinterDnD.Tk() if TkinterDnD else tk.Tk()
        self.root.title("Sparky")
        self.can_transparent = False
        self.busy = False
        self.live = []              # frames holding the currently-live Run/Cancel buttons
        self.dragged = False
        self.state, self.idx = "idle", 0
        self.chars_dir = os.path.join(cfg["_app_dir"], cfg.get("characters_dir", "characters"))
        self.char_name = self.user.get("character") or cfg.get("character", "sparky")
        self._setup_overlay()
        self._setup_bubble()
        self.dict = Dictation(cfg, on_status=lambda s: self.q.put(("status", s)))
        self._setup_hotkeys()
        self._setup_tray()
        self.root.after(80, self._poll)
        self.root.after(30000, self._rolling_tick)
        self._alert_state, self._alert_last, self._alert_busy, self._toast = {}, 0.0, False, None
        self.root.after(8000, self._alert_tick)
        self.root.after(150, self._tick)
        self.root.after(3000, self._keep_on_top)
        self.say(GREETING)
        threading.Thread(target=self._startup_status, daemon=True).start()

    # ---------- overlay (Sparky) ----------
    def _load_char(self):
        self.char = sprite.load_or_placeholder(self.chars_dir, self.char_name, int(self.cfg.get("sprite_scale", 2)) + 1)
        bg = KEY if self.can_transparent else FALLBACK_BG
        self.photos = {}
        for st in sprite.STATES:
            a = self.char.anim(st)
            frames = []
            for fr in a.frames:
                base = Image.new("RGBA", fr.size, bg)
                # hard alpha edge: pixel art, and colour-keyed transparency has no partial alpha
                mask = fr.split()[3].point(lambda v: 255 if v >= 128 else 0)
                base.paste(fr, (0, 0), mask)
                frames.append(ImageTk.PhotoImage(base.convert("RGB")))
            self.photos[st] = frames

    def _setup_overlay(self):
        r = self.root
        r.overrideredirect(True)
        if self.cfg.get("always_on_top", True):
            r.attributes("-topmost", True)
        if IS_WIN:
            try:
                r.attributes("-transparentcolor", KEY)
                self.can_transparent = True
            except tk.TclError:
                pass
        self._load_char()
        bg = KEY if self.can_transparent else FALLBACK_BG
        r.configure(bg=bg)
        w, h = self.char.size
        self.canvas = tk.Canvas(r, width=w, height=h, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self.canvas.pack()
        self.img_item = self.canvas.create_image(0, 0, anchor="nw", image=self.photos["idle"][0])
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        x, y = self.user.get("pos", [sw - w - 40, sh - h - 90])
        x, y = max(0, min(int(x), sw - w)), max(0, min(int(y), sh - h))
        r.geometry(f"{w}x{h}+{x}+{y}")
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Button-3>", self._menu_popup)
        if TkinterDnD:
            self._register_drop(self.canvas)

    def _register_drop(self, widget):
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:
            pass

    def _on_drop(self, event):
        try:
            paths = list(self.root.tk.splitlist(event.data))
        except Exception:
            paths = [event.data]
        if not paths:
            return
        msg = self.engine.set_path(paths[0])
        if len(paths) > 1:
            msg = (msg or "") + f"\n(I take one file or one folder at a time, so I used the first of {len(paths)}. Drop a folder to batch.)"
        self._after_path()
        self.open_bubble()
        self.say(msg or "I couldn't find that file.")

    def _press(self, e):
        self._p0 = (e.x_root, e.y_root, self.root.winfo_x(), self.root.winfo_y())
        self.dragged = False

    def _drag(self, e):
        x0, y0, wx, wy = self._p0
        dx, dy = e.x_root - x0, e.y_root - y0
        if abs(dx) + abs(dy) > 4:
            self.dragged = True
        if self.dragged:
            self.root.geometry(f"+{wx + dx}+{wy + dy}")
            self._place_bubble()

    def _release(self, e):
        if self.dragged:
            userdata.save(pos=[self.root.winfo_x(), self.root.winfo_y()])
        else:
            self.toggle_bubble()

    # ---------- animation ----------
    def set_state(self, st):
        if st != self.state:
            self.state, self.idx = st, 0

    def _tick(self):
        a = self.char.anim(self.state)
        frames = self.photos.get(self.state) or self.photos["idle"]
        if self.idx >= len(frames):
            if a.loop:
                self.idx = 0
            else:           # play-once animations (happy) return to idle
                self.state, self.idx = "idle", 0
                a = self.char.anim("idle")
                frames = self.photos["idle"]
        self.canvas.itemconfigure(self.img_item, image=frames[self.idx])
        self.idx += 1
        self.root.after(int(1000 / a.fps), self._tick)

    # ---------- bubble ----------
    def _xp_btn(self, parent, text, cmd, primary=False, width=None):
        return tk.Button(parent, text=text, command=cmd, font=FONT_S if not primary else ("Tahoma", 8, "bold"), width=width,
                         bg="#2B71E8" if primary else "#F4F2E8", fg="white" if primary else "black",
                         activebackground="#5B97F0" if primary else "#FFFFFF", relief="raised", bd=2, padx=6, pady=1,
                         cursor="hand2")

    def _setup_bubble(self):
        b = self.bub = tk.Toplevel(self.root)
        b.overrideredirect(True)
        b.attributes("-topmost", True)
        tailbg = FALLBACK_BG
        if self.can_transparent:
            try:
                b.attributes("-transparentcolor", KEY)
                tailbg = KEY
            except tk.TclError:
                pass
        b.configure(bg=tailbg)
        b.withdraw()
        self.bub_visible = False
        self.mon_on, self.mon_job, self.mon_busy, self.mon_ticks = False, None, False, 0
        b.columnconfigure(0, weight=1)
        b.rowconfigure(1, weight=1)
        self.tail_top = tk.Canvas(b, height=TAIL, bg=tailbg, highlightthickness=0, bd=0, width=360)
        self.tail_bot = tk.Canvas(b, height=TAIL, bg=tailbg, highlightthickness=0, bd=0, width=360)
        self.tail_top.grid(row=0, column=0, sticky="ew")
        self.tail_bot.grid(row=2, column=0, sticky="ew")
        frame = tk.Frame(b, bg=XP_BLUE_DARK, padx=3, pady=3)
        frame.grid(row=1, column=0, sticky="nsew")
        b.bind("<Map>", lambda e: self.bub.after(10, self._place_bubble) if e.widget is self.bub else None)
        title = tk.Canvas(frame, height=26, highlightthickness=0, bd=0, width=360)
        title.pack(fill="x")
        for i in range(26):   # Luna-style gradient
            t = i / 25
            c = "#%02x%02x%02x" % (int(0x3A + (0x00 - 0x3A) * t * 0.6), int(0x8F + (0x4F - 0x8F) * t), int(0xFF + (0xD8 - 0xFF) * t))
            title.create_line(0, i, 4000, i, fill=c)
        title.create_text(10, 13, text=f"Sparky  -  Desk Helper", anchor="w", fill="white", font=("Tahoma", 9, "bold"))
        cx = title.create_rectangle(0, 0, 0, 0)
        title.delete(cx)
        close = tk.Label(title, text="x", font=("Tahoma", 8, "bold"), fg="white", bg="#D9532B", width=2, cursor="hand2",
                         relief="raised", bd=1)
        title.create_window(344, 13, window=close)
        close.bind("<Button-1>", lambda e: self.close_bubble())
        body = tk.Frame(frame, bg=XP_BEIGE)
        body.pack(fill="both", expand=True)
        wrap = tk.Frame(body, bg="white", bd=2, relief="sunken")
        wrap.pack(fill="both", expand=True, padx=6, pady=(6, 4))
        self.chat = tk.Text(wrap, width=44, height=17, wrap="word", font=FONT, bg="white", bd=0, padx=4, pady=4,
                            state="disabled", cursor="arrow", spacing1=1, spacing3=2)
        sb = tk.Scrollbar(wrap, command=self.chat.yview)
        self.chat.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.chat.pack(side="left", fill="both", expand=True)
        self.chat.tag_configure("hdr_bot", font=("Tahoma", 8, "bold"), foreground="#1D4DB2", lmargin1=4, spacing1=6)
        self.chat.tag_configure("bot", background="#FFFFE1", lmargin1=10, lmargin2=10, rmargin=36, font=FONT)
        self.chat.tag_configure("hdr_user", font=("Tahoma", 8, "bold"), foreground="#555555", justify="right", rmargin=4, spacing1=6)
        self.chat.tag_configure("user", background="#CFE3FB", justify="right", lmargin1=36, lmargin2=36, rmargin=10, font=FONT)
        row = tk.Frame(body, bg=XP_BEIGE)
        row.pack(fill="x", padx=6)
        self.file_lbl = tk.Label(row, text="No file yet - drop one on Sparky", font=FONT_S, bg=XP_BEIGE, anchor="w", fg="#333")
        self.file_lbl.pack(side="left", fill="x", expand=True)
        self._row_files = row
        self._xp_btn(row, "Monitor", self.toggle_monitor).pack(side="right", padx=(3, 0))
        self._xp_btn(row, "Folder...", self.browse_folder).pack(side="right", padx=(3, 0))
        self._xp_btn(row, "File...", self.browse_file).pack(side="right")
        self._build_monitor(body)
        row2 = tk.Frame(body, bg=XP_BEIGE)
        row2.pack(fill="x", padx=6, pady=4)
        self.entry = tk.Entry(row2, font=FONT, relief="sunken", bd=2)
        self.entry.pack(side="left", fill="x", expand=True, ipady=3)
        self.mic = self._xp_btn(row2, "Mic", None, width=5)
        self.mic.pack(side="left", padx=(4, 0))
        self.send_btn = self._xp_btn(row2, "Send", self.send, primary=True, width=6)
        self.send_btn.pack(side="left", padx=(4, 0))
        self.prog = tk.Canvas(body, height=12, bg="white", highlightthickness=1, highlightbackground="#7F9DB9")
        self.prog.pack(fill="x", padx=6)
        self.status = tk.Label(body, text="", font=FONT_S, bg=XP_BEIGE, anchor="w", fg="#444")
        self.status.pack(fill="x", padx=6, pady=(2, 4))
        self.entry.bind("<Return>", self._enter)
        self.mic.bind("<ButtonPress-1>", lambda e: self.ptt_down())
        self.mic.bind("<ButtonRelease-1>", lambda e: self.ptt_up())
        if TkinterDnD:
            for w in (b, self.chat, self.entry, self.file_lbl):
                self._register_drop(w)

    def _place_bubble(self):
        """Attach the bubble to Sparky (above him if there's room, else below) and aim the tail at him."""
        if not self.bub_visible:
            return
        self.root.update_idletasks()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        rx, ry, rw, rh = self.root.winfo_x(), self.root.winfo_y(), self.root.winfo_width(), self.root.winfo_height()
        bw = max(self.bub.winfo_reqwidth(), 360)
        bh_body = self.bub.winfo_reqheight() - (TAIL if self.tail_top.winfo_ismapped() else 0) - (TAIL if self.tail_bot.winfo_ismapped() else 0)
        bh = bh_body + TAIL
        above = ry >= bh + 4
        if above:
            self.tail_top.grid_remove()
            self.tail_bot.grid()
            y = ry - bh - 2
        else:
            self.tail_bot.grid_remove()
            self.tail_top.grid()
            y = min(ry + rh + 2, max(0, sh - bh))
        x = max(0, min(rx + rw - bw, sw - bw))
        tx = max(20, min(rx + rw // 2 - x, bw - 20))
        for cv, pts in ((self.tail_bot, (tx - 10, 0, tx + 10, 0, tx, TAIL)), (self.tail_top, (tx - 10, TAIL, tx + 10, TAIL, tx, 0))):
            cv.delete("all")
            cv.create_polygon(*pts, fill=XP_BLUE_DARK, outline=XP_BLUE_DARK)
        self.bub.geometry(f"{bw}x{bh}+{x}+{max(0, y)}")

    def open_bubble(self):
        if not self.bub_visible:
            self.bub_visible = True
            self._place_bubble()            # set position while still hidden...
            self.bub.deiconify()
            self.bub.lift()
            self.bub.update_idletasks()
            self._place_bubble()            # ...and again once it is mapped (geometry can be lost on map)
            self.bub.after(40, self._place_bubble)
            self.bub.after(160, self._place_bubble)
        self.bub.after(60, lambda: (self.bub.focus_force(), self.entry.focus_set()))
        if self.mon_on:
            self._mon_start()

    def close_bubble(self):
        self.bub.withdraw()
        self.bub_visible = False
        self._mon_stop()                    # the live monitor only polls while the bubble is open

    def _rolling_tick(self):
        """Optional rolling load/temperature log: off by default; one tiny sample a minute only while enabled."""
        delay = 60000
        try:
            from . import sysops
            if sysops.rolling_enabled():
                threading.Thread(target=lambda: self._rolling_once(sysops), daemon=True).start()
        except Exception:
            pass
        self.root.after(delay, self._rolling_tick)

    @staticmethod
    def _rolling_once(sysops):
        try:
            sysops.rolling_sample()
        except Exception as ex:
            userdata.log(f"rolling log: {type(ex).__name__}")

    # ---------- v6: alert bubble (reminders and temperature/fan alerts) ----------
    def alert_bubble(self, text, state="happy", secs=14):
        """A small non-modal bubble beside Sparky: never takes keyboard focus, no sound, no OS toast. Click it to dismiss.
        The text is also added to the chat log so nothing is lost if you miss it."""
        self.say(text)
        self.set_state(state)
        try:
            if self._toast is not None:
                self._toast.destroy()
        except Exception:
            pass
        try:
            w = tk.Toplevel(self.root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.configure(bg=XP_BLUE_DARK)
            inner = tk.Frame(w, bg="#FFFFE1", padx=8, pady=6)
            inner.pack(padx=2, pady=2)
            lbl = tk.Label(inner, text=text, bg="#FFFFE1", font=FONT, wraplength=280, justify="left")
            lbl.pack()
            for wd in (w, inner, lbl):
                wd.bind("<Button-1>", lambda e, w=w: w.destroy())
            w.update_idletasks()
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            rx, ry, rw = self.root.winfo_x(), self.root.winfo_y(), self.root.winfo_width()
            bw, bh = w.winfo_reqwidth(), w.winfo_reqheight()
            x = max(0, min(rx + rw - bw, sw - bw))
            y = ry - bh - 4 if ry >= bh + 8 else min(ry + self.root.winfo_height() + 4, max(0, sh - bh))
            w.geometry(f"+{x}+{y}")
            self._toast = w
            w.after(secs * 1000, lambda w=w: w.winfo_exists() and w.destroy())
        except Exception as ex:
            userdata.log(f"alert bubble: {type(ex).__name__}")

    def _alert_tick(self):
        """Temperature/fan alerts: OFF unless config alerts.enabled is true. While off this is one dict lookup every 5 s."""
        try:
            ac = extras.alert_cfg(self.cfg)
            if ac["enabled"] and not self._alert_busy and time.time() - self._alert_last >= max(15, float(ac["check_s"])):
                self._alert_last, self._alert_busy = time.time(), True
                threading.Thread(target=self._alert_once, daemon=True).start()
        except Exception:
            pass
        self.root.after(5000, self._alert_tick)

    def _alert_once(self):
        try:
            for m in extras.alert_check(self.cfg, self._alert_state):
                self.q.put(("alert", m))
        except Exception as ex:
            userdata.log(f"alerts: {type(ex).__name__}")
        finally:
            self._alert_busy = False

    # ---------- live mini-monitor (read-only; ~2 s refresh only while the bubble is open) ----------
    MON_ROWS = (("cpu", "CPU"), ("ram", "RAM"), ("gpu", "GPU"), ("vram", "VRAM"))

    def _build_monitor(self, body):
        self.mon = tk.Frame(body, bg=XP_BEIGE, bd=2, relief="groove")
        self.mon_bars = {}
        for key, label in self.MON_ROWS:
            r = tk.Frame(self.mon, bg=XP_BEIGE)
            r.pack(fill="x", padx=4, pady=1)
            tk.Label(r, text=label, width=5, anchor="w", font=FONT_S, bg=XP_BEIGE).pack(side="left")
            cv = tk.Canvas(r, height=11, width=170, bg="white", highlightthickness=1, highlightbackground="#7F9DB9")
            cv.pack(side="left", padx=3)
            lb = tk.Label(r, text="-", width=15, anchor="w", font=FONT_S, bg=XP_BEIGE)
            lb.pack(side="left")
            self.mon_bars[key] = (cv, lb)
        self.mon_net = tk.Label(self.mon, text="Net: -", anchor="w", font=FONT_S, bg=XP_BEIGE)
        self.mon_net.pack(fill="x", padx=4, pady=(0, 2))

    def toggle_monitor(self, on=None):
        on = (not self.mon_on) if on is None or not isinstance(on, bool) else on
        if on == self.mon_on:
            return
        self.mon_on = on
        if on:
            self.mon.pack(fill="x", padx=6, pady=(0, 4), before=self._row_files)
            if self.bub_visible:
                self._mon_start()
        else:
            self._mon_stop()
            self.mon.pack_forget()
        self.bub.after(30, self._place_bubble)

    def _mon_start(self):
        if self.mon_job is None and self.mon_on and self.bub_visible:
            try:
                from . import monitor
                monitor.prime()
            except Exception:
                pass
            self.mon_job = self.root.after(400, self._mon_tick)

    def _mon_stop(self):
        if self.mon_job is not None:
            try:
                self.root.after_cancel(self.mon_job)
            except Exception:
                pass
            self.mon_job = None

    def _mon_tick(self):
        self.mon_job = None
        if not (self.mon_on and self.bub_visible):
            return
        if not self.mon_busy:
            self.mon_busy = True

            def work():
                try:
                    from . import monitor
                    self.q.put(("mon", monitor.snapshot_light()))
                except Exception as ex:
                    userdata.log(f"monitor: {type(ex).__name__}")
                    self.q.put(("mon", None))
            threading.Thread(target=work, daemon=True).start()
        self.mon_job = self.root.after(2000, self._mon_tick)

    def _mon_draw(self, d):
        self.mon_busy = False
        self.mon_ticks += 1
        if not d or not self.mon_on:
            return
        vals = {"cpu": (d.get("cpu"), f"{d['cpu']:.0f}%" + (f" ({d['cores']} thr)" if d.get("cores") else "") if d.get("cpu") is not None else "n/a"),
                "ram": (d.get("ram"), f"{d['ram']:.0f}%" if d.get("ram") is not None else "n/a"),
                "gpu": (d.get("gpu"), (f"{d['gpu']:.0f}%" + (f"  {d['gtemp']:.0f}\u00b0C" if d.get("gtemp") is not None else "")) if d.get("gpu") is not None else "no NVIDIA GPU"),
                "vram": (d.get("vram"), f"{d['vram']:.0f}%" if d.get("vram") is not None else "n/a")}
        for key, (pct, text) in vals.items():
            cv, lb = self.mon_bars[key]
            cv.delete("all")
            if pct is not None:
                col = "#3A8FFF" if pct < 75 else "#F0A020" if pct < 90 else "#D9532B"
                cv.create_rectangle(0, 0, int(168 * max(0, min(100, pct)) / 100), 12, fill=col, width=0)
            lb.configure(text=text)

        def r(b):
            return "-" if b is None else (f"{b / 1048576:.1f} MB/s" if b >= 1048576 else f"{b / 1024:.0f} KB/s")
        self.mon_net.configure(text=f"Net:  up {r(d.get('up'))}   down {r(d.get('down'))}")

    def toggle_bubble(self):
        self.close_bubble() if self.bub_visible else self.open_bubble()

    # ---------- chat ----------
    def say(self, text, who="bot", actions=None):
        c = self.chat
        c.configure(state="normal")
        c.insert("end", ("Sparky says:\n" if who == "bot" else "You say:\n"), "hdr_bot" if who == "bot" else "hdr_user")
        c.insert("end", " " + text.strip() + " \n", who)
        if actions:
            self._retire_actions()          # only the newest buttons are ever live
            f = tk.Frame(c, bg="white")
            for label, cmd, primary in actions:
                self._xp_btn(f, label, cmd, primary).pack(side="left", padx=(10, 4), pady=3)
            c.window_create("end", window=f)
            c.insert("end", "\n")
            self.live.append(f)
        c.configure(state="disabled")
        c.see("end")

    def _retire_actions(self):
        for f in self.live:
            try:
                f.destroy()
            except tk.TclError:
                pass
        self.live = []

    def _enter(self, e=None):
        if not self.entry.get().strip() and self.engine.pending and not self.busy:
            self.run_pending()
        else:
            self.send()
        return "break"

    def send(self):
        text = self.entry.get().strip()
        if not text:
            self.status.configure(text="Type what you'd like me to do, e.g. 'crop to 1:1' (or type help).")
            return
        self.entry.delete(0, "end")
        self.say(text, "user")
        if self.busy:
            low = text.lower().strip(" .!")
            if low in NO:
                self.cancel_running()
            else:
                self.say("Still working on it. Say 'cancel' to stop.")
            return
        self.busy = True
        self.set_state("working")

        def work():
            try:
                rep = self.engine.handle(text, working=lambda: self.q.put(("status", "Thinking (local AI)...")))
            except Exception as ex:
                userdata.log(f"handle error: {type(ex).__name__}: {ex}")
                from .engine import Reply
                rep = Reply(f"Something went wrong ({type(ex).__name__}).", "error")
            self.q.put(("reply", rep))
        threading.Thread(target=work, daemon=True).start()

    def run_pending(self, pid=None):
        if pid is not None and pid != self.engine.plan_id:
            return                           # a button from an old plan
        if self.busy or not self.engine.pending:
            return
        self.busy = True
        self.set_state("working")
        self.say("Running...", "bot", actions=[("Cancel", self.cancel_running, False)])

        def work():
            rep = self.engine.run_pending(progress=lambda f: self.q.put(("progress", f)))
            self.q.put(("done", rep))
        threading.Thread(target=work, daemon=True).start()

    def cancel_run(self, pid=None):
        """Cancel button on a plan (not yet running)."""
        if pid is not None and pid != self.engine.plan_id:
            return
        if not self.busy and self.engine.pending:
            self.engine.pending = None
            self._retire_actions()
            self.say("Okay, cancelled.")

    def cancel_running(self):
        if self.busy:
            self.engine.cancel.set()
            self.status.configure(text="Cancelling...")
            self.say("Cancelling...")

    def _draw_progress(self, f):
        self.prog.delete("all")
        w = self.prog.winfo_width() - 4
        n = int(max(0, min(1, f)) * w / 10)
        for i in range(n):
            self.prog.create_rectangle(2 + i * 10, 2, 2 + i * 10 + 7, 10, fill="#2FBE2F", outline="")

    def _after_path(self):
        p = self.engine.path
        self.file_lbl.configure(text=(("Folder: " if os.path.isdir(p) else "File: ") + os.path.basename(p)) if p else "No file yet - drop one on Sparky")

    def browse_file(self):
        p = filedialog.askopenfilename(parent=self.bub, title="Pick a file")
        if p:
            self.say(self.engine.set_path(p) or "Couldn't open that.")
            self._after_path()

    def browse_folder(self):
        p = filedialog.askdirectory(parent=self.bub, title="Pick a folder (batch)")
        if p:
            self.say(self.engine.set_path(p) or "Couldn't open that.")
            self._after_path()

    def _open_folder(self, path):
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        try:
            if IS_WIN:
                os.startfile(folder)  # noqa
        except Exception:
            pass

    # ---------- queue pump ----------
    def _poll(self):
        try:
            for lbl in reminders.pop_due():          # cheap: one float compare unless something is due
                self.alert_bubble("Reminder: " + lbl, "happy")
        except Exception:
            pass
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "reply":
                    self.busy = False
                    self.set_state(val.state if val.state != "idle" else "idle")
                    acts = [("Run", lambda p=val.plan_id: self.run_pending(p), True),
                            ("Cancel", lambda p=val.plan_id: self.cancel_run(p), False)] if val.pending else None
                    if not acts:
                        self._retire_actions()
                    if val.text:
                        self.say(val.text, actions=acts)
                    if getattr(val, "ui", None):
                        self.toggle_monitor(val.ui == "monitor_on")
                    if getattr(val, "clip", None):
                        self.root.clipboard_clear()
                        self.root.clipboard_append(val.clip)
                    self._after_path()
                    self.status.configure(text="")
                    if self.bub_visible:
                        self.entry.focus_set()
                elif kind == "done":
                    self.busy = False
                    self._retire_actions()
                    self._draw_progress(0)
                    self.set_state(val.state)
                    acts = [("Open folder", lambda p=val.outputs[0]: self._open_folder(p), False)] if val.outputs and IS_WIN else None
                    self.say(val.text, actions=acts)
                elif kind == "alert":
                    self.alert_bubble(val, "error")
                elif kind == "mon":
                    self._mon_draw(val)
                elif kind == "progress":
                    self._draw_progress(val)
                elif kind == "status":
                    self.status.configure(text=val)
                elif kind == "dictated":
                    self.busy = False if not self.engine.pending else self.busy
                    self.set_state("idle")
                    self.status.configure(text="")
                    if val:
                        cur = self.entry.get()
                        self.entry.insert("end", (" " if cur and not cur.endswith(" ") else "") + val)
                        self.open_bubble()
                    else:
                        self.status.configure(text="Didn't catch any speech.")
                elif kind == "toggle":
                    self.toggle_visible()
                elif kind == "quit":
                    self.quit()
                elif kind == "ptt_down":
                    self.ptt_down()
                elif kind == "ptt_up":
                    self.ptt_up()
        except queue.Empty:
            pass
        self.root.after(80, self._poll)

    def _keep_on_top(self):
        if self.cfg.get("always_on_top", True) and self.root.state() != "withdrawn":
            self.root.attributes("-topmost", True)
            if self.bub_visible:
                self.bub.attributes("-topmost", True)
        self.root.after(3000, self._keep_on_top)

    def _startup_status(self):
        st, detail = llm.status(self.cfg)
        ai = {"ready": f"AI helper ready ({detail}, CPU)" if self.cfg.get("force_cpu", True) else f"AI helper ready ({detail})",
              "nomodel": "AI helper: " + detail, "offline": "AI helper offline (common requests still work)",
              "disabled": "AI helper off"}[st]
        mic = "Mic: hold " + self.cfg["dictation"].get("hotkey", "F9") if self.dict.available() else "Mic unavailable"
        self.q.put(("status", f"{ai}  |  {mic}"))

    # ---------- dictation ----------
    def ptt_down(self):
        if getattr(self, "_stop_job", None):
            self.root.after_cancel(self._stop_job)
            self._stop_job = None
            return                      # key auto-repeat: still held
        if self.dict.recording or self.busy:
            return
        if not self.dict.available():
            self.open_bubble()
            self.say(self.dict.reason() + " Typing works fine.")
            return
        try:
            self.dict.start()
        except Exception as ex:
            userdata.log(f"mic error {type(ex).__name__}: {ex}")
            self.say("I couldn't open the microphone. Check the default input device in Windows sound settings.")
            return
        self.mic.configure(text="Listening", bg="#E24B3B", fg="white")
        self.status.configure(text="Listening... let go when you're done.")

    def ptt_up(self):
        if not self.dict.recording:
            return
        self._stop_job = self.root.after(150, self._ptt_stop)

    def _ptt_stop(self):
        self._stop_job = None
        self.mic.configure(text="Mic", bg="#F4F2E8", fg="black")
        audio = self.dict.stop()
        if audio is None:
            self.status.configure(text="Too short; hold the button while you talk.")
            return
        self.status.configure(text="Transcribing...")
        self.busy = True
        self.set_state("working")

        def work():
            try:
                text = self.dict.transcribe(audio)
            except Exception as ex:
                userdata.log(f"dictation error {type(ex).__name__}: {ex}")
                self.q.put(("status", "Dictation failed (speech model missing? run Setup.bat while online)."))
                text = ""
            self.q.put(("dictated", text))
        threading.Thread(target=work, daemon=True).start()

    # ---------- hotkeys / tray / menu ----------
    def _setup_hotkeys(self):
        self.can_restore = False
        self._hk = {}
        dc = self.cfg["dictation"]
        self.root.bind_all(f"<KeyPress-{dc.get('hotkey', 'F9')}>", lambda e: self.ptt_down())
        self.root.bind_all(f"<KeyRelease-{dc.get('hotkey', 'F9')}>", lambda e: self.ptt_up())
        if not IS_WIN:
            return
        try:
            import ctypes
            self._gaks = ctypes.windll.user32.GetAsyncKeyState
            self._toggle_keys = [vk_code(k) for k in self.cfg.get("toggle_hotkey", "ctrl+alt+s").split("+")]
            self._ptt_key = vk_code(dc.get("hotkey", "F9")) if dc.get("global_hotkey", True) else None
            self.can_restore = True
            self._was = {"toggle": False, "ptt": False}
            self.root.after(60, self._poll_keys)
        except Exception:
            self._gaks = None

    def _poll_keys(self):
        try:
            down = lambda vk: bool(self._gaks(vk) & 0x8000)
            tg = all(down(k) for k in self._toggle_keys)
            if tg and not self._was["toggle"]:
                self.q.put(("toggle", None))
            self._was["toggle"] = tg
            if self._ptt_key:
                p = down(self._ptt_key)
                if p and not self._was["ptt"]:
                    self.q.put(("ptt_down", None))
                elif not p and self._was["ptt"]:
                    self.q.put(("ptt_up", None))
                self._was["ptt"] = p
        except Exception:
            return
        self.root.after(40, self._poll_keys)

    def toggle_visible(self):
        if self.root.state() == "withdrawn":
            self.root.deiconify()
            self.root.attributes("-topmost", True)
        else:
            self.close_bubble()
            self.root.withdraw()

    def _setup_tray(self):
        self.tray = None
        try:
            import pystray
            img = self.char.anim("idle").frames[0].convert("RGBA")
            menu = pystray.Menu(
                pystray.MenuItem("Show / hide Sparky", lambda: self.q.put(("toggle", None)), default=True),
                pystray.MenuItem("Quit", lambda: self.q.put(("quit", None))))
            self.tray = pystray.Icon("DeskHelper", img, "Sparky (Desk Helper)", menu)
            self.tray.run_detached()
            self.can_restore = True
        except Exception:
            self.tray = None

    def _menu_popup(self, e):
        m = tk.Menu(self.root, tearoff=0, font=FONT)
        m.add_command(label="Open / close chat", command=self.toggle_bubble)
        cm = tk.Menu(m, tearoff=0, font=FONT)
        var = tk.StringVar(value=self.char_name)
        for n in sprite.list_characters(self.chars_dir) or [self.char_name]:
            cm.add_radiobutton(label=n.capitalize(), variable=var, value=n, command=lambda n=n: self.set_character(n))
        m.add_cascade(label="Character", menu=cm)
        top = tk.BooleanVar(value=self.cfg.get("always_on_top", True))
        m.add_checkbutton(label="Always on top", variable=top, command=lambda: self._set_top(top.get()))
        m.add_command(label="Jellyfin setup (beta)...", command=self.jellyfin_setup)
        m.add_command(label="Open log", command=self._open_log)
        if self.can_restore:
            m.add_command(label="Hide Sparky", command=self.toggle_visible)
        m.add_separator()
        m.add_command(label="Quit", command=self.quit)
        m.tk_popup(e.x_root, e.y_root)

    def _set_top(self, on):
        self.cfg["always_on_top"] = on
        self.root.attributes("-topmost", on)
        self.bub.attributes("-topmost", on)

    def set_character(self, name):
        self.char_name = name
        userdata.save(character=name)
        self._load_char()
        w, h = self.char.size
        self.canvas.configure(width=w, height=h)
        self.root.geometry(f"{w}x{h}+{self.root.winfo_x()}+{self.root.winfo_y()}")
        self.state, self.idx = "idle", 0
        self._place_bubble()

    def jellyfin_setup(self):
        self.open_bubble()
        url = simpledialog.askstring("Jellyfin setup (beta)", "Server address (e.g. http://localhost:8096):",
                                     parent=self.bub, initialvalue=userdata.load().get("jellyfin_url", "http://localhost:8096"))
        if not url:
            return
        key = simpledialog.askstring("Jellyfin setup (beta)", "API key (stored only on this PC, never shown):",
                                     parent=self.bub, show="*")
        if key:
            userdata.save(jellyfin_url=url.strip(), jellyfin_key=key.strip())
            self.say("Saved. Jellyfin checks (is it playing? / rescan) are on now. The key is never displayed or logged.")

    def _open_log(self):
        try:
            if IS_WIN:
                os.startfile(userdata.log_path())  # noqa
        except Exception:
            pass

    def quit(self):
        try:
            if self.tray:
                self.tray.stop()
        finally:
            self.root.destroy()

    def run(self):
        self.root.mainloop()
