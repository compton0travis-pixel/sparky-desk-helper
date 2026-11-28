"""Character loader: sheet.png + sheet.json (frame size, animations: row/frames/fps/loop)."""
import json
import os

from PIL import Image, ImageDraw

STATES = ("idle", "working", "happy", "error")
ALIASES = {"working": ("working", "thinking", "busy"), "happy": ("happy", "done", "success"),
           "error": ("error", "confused", "fail"), "idle": ("idle", "stand")}


class Anim:
    def __init__(self, frames, fps, loop):
        self.frames, self.fps, self.loop = frames, max(1, fps), loop


class Character:
    def __init__(self, name, anims, size):
        self.name, self.anims, self.size = name, anims, size

    def anim(self, state):
        for k in ALIASES.get(state, (state,)):
            if k in self.anims:
                return self.anims[k]
        return self.anims["idle"]


def _scale(im, s):
    return im.resize((im.width * s, im.height * s), Image.NEAREST)


def load_character(folder, scale=2):
    """Load a character folder. Raises on a broken folder (callers fall back to the placeholder)."""
    jp = os.path.join(folder, "sheet.json")
    if not os.path.isfile(jp):
        cands = [f for f in os.listdir(folder) if f.endswith(".json")]
        if not cands:
            raise FileNotFoundError("no sheet.json")
        jp = os.path.join(folder, cands[0])
    with open(jp, "r", encoding="utf-8-sig") as f:
        meta = json.load(f)
    fw = int(meta.get("frame_width") or meta["frame_size"][0])
    fh = int(meta.get("frame_height") or meta["frame_size"][1])
    sheet = Image.open(os.path.join(folder, meta.get("image", "sheet.png"))).convert("RGBA")
    anims = {}
    for name, a in (meta.get("animations") or meta.get("states") or {}).items():
        row, n = int(a.get("row", 0)), int(a.get("frames", 4))
        fr = []
        for i in range(n):
            box = (i * fw, row * fh, (i + 1) * fw, (row + 1) * fh)
            if box[2] <= sheet.width and box[3] <= sheet.height:
                fr.append(_scale(sheet.crop(box), scale))
        if fr:
            anims[name] = Anim(fr, int(a.get("fps", 6)), bool(a.get("loop", True)))
    if "idle" not in anims:
        raise ValueError("character has no idle animation")
    return Character(meta.get("character", os.path.basename(folder)), anims, (fw * scale, fh * scale))


def placeholder(scale=2):
    """Plain drawn paperclip used only if no character folder loads."""
    def frame(dy, eyes):
        im = Image.new("RGBA", (32, 40), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        c = (150, 160, 175, 255)
        d.rounded_rectangle((8, 4 + dy, 24, 36 + dy), 7, outline=c, width=3)
        d.rounded_rectangle((12, 10 + dy, 20, 30 + dy), 4, outline=c, width=2)
        d.rectangle((12, 15 + dy, 14, 17 + dy), fill=eyes)
        d.rectangle((18, 15 + dy, 20, 17 + dy), fill=eyes)
        return _scale(im, scale)
    ink = (30, 30, 40, 255)
    anims = {"idle": Anim([frame(0, ink), frame(1, ink)], 2, True),
             "working": Anim([frame(0, ink), frame(2, ink)], 6, True),
             "happy": Anim([frame(0, ink), frame(-2, ink)], 6, False),
             "error": Anim([frame(0, (200, 40, 40, 255)), frame(1, (200, 40, 40, 255))], 4, True)}
    return Character("placeholder", anims, (32 * scale, 40 * scale))


def list_characters(chars_dir):
    if not os.path.isdir(chars_dir):
        return []
    return sorted(d for d in os.listdir(chars_dir) if os.path.isfile(os.path.join(chars_dir, d, "sheet.json")))


def load_or_placeholder(chars_dir, name, scale=2):
    try:
        return load_character(os.path.join(chars_dir, name), scale)
    except Exception:
        return placeholder(scale)
