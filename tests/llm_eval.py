"""Optional: score a real Ollama model on unusual phrasings (rules can't parse these). python tests/llm_eval.py"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from deskhelper import llm
from deskhelper.config import load_config
CASES = [("make it half as fast please", "speed", {"factor": 0.5}), ("could you drag this out to be twice as slow", "speed", {"factor": 0.5}),
         ("square crop for instagram", "crop_aspect", {"ratio": "1:1"}), ("shrink it so I can email it, 10 megs max", "compress", {"target_mb": 10}),
         ("just give me the sound", "extract_audio", {}), ("turn it into a gif from 5s to 9s", "gif", {"start": 5, "end": 9}),
         ("flip it upside down", "flip", {"direction": "vertical"}), ("I want it sideways, clockwise", "rotate", {"degrees": 90}),
         ("make it small enough for 720p", "resize", {"short_side": 720}), ("get rid of the first 5 seconds", "trim", {"start": 5}),
         ("zoom way in on the middle, 3x", "zoom", {"factor": 3}), ("save it as a jpeg", "convert", {"format": "jpg"}),
         ("make a webm out of this", "convert", {"format": "webm"}), ("only keep the first 10 seconds", "trim", {"end": 10}),
         ("mirror it left to right", "flip", {"direction": "horizontal"}), ("cut out the black stripes top and bottom", "crop_black_bars", {}),
         ("make the audio an mp3", "extract_audio", {"format": "mp3"}), ("fit it in a vertical phone screen", "crop_aspect", {"ratio": "9:16"}),
         ("make it 4x slower", "speed", {"factor": 0.25}), ("scale it down to half size", "resize", {"percent": 50})]
cfg = load_config(); ok = 0
print("status:", llm.status(cfg))
for text, op, params in CASES:
    try:
        a = llm.translate(text, "video", cfg)
        good = a is not None and a.op == op and all(abs(float(a.params.get(k, -1)) - v) < 1e-6 if isinstance(v, (int, float)) else a.params.get(k) == v for k, v in params.items())
    except Exception as e:
        a, good = repr(e), False
    ok += good
    print("OK  " if good else "MISS", text, "->", a)
print(f"{ok}/{len(CASES)}")
