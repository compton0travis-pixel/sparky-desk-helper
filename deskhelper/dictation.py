"""Optional offline push-to-talk dictation (faster-whisper, CPU int8). Everything is imported lazily so the
app runs fine when the packages or the model are missing. The model loads on first use and unloads when idle."""
import gc
import os
import threading
import time

SAMPLE_RATE = 16000


def deps_status():
    """(ok, reason)"""
    try:
        import numpy  # noqa
        import faster_whisper  # noqa
    except Exception:
        return False, "Dictation isn't installed (run Setup.bat and say yes to dictation)."
    try:
        import sounddevice  # noqa
    except Exception:
        return False, "No microphone driver (sounddevice) available."
    return True, ""


class Dictation:
    def __init__(self, cfg, on_status=None):
        self.cfg = cfg
        self.dc = cfg.get("dictation", {})
        self.on_status = on_status or (lambda s: None)
        self.model = None
        self.lock = threading.Lock()
        self._stream = None
        self._chunks = []
        self._last_use = 0.0
        self._timer = None
        self.recording = False

    def available(self):
        return self.dc.get("enabled", True) and deps_status()[0]

    def reason(self):
        if not self.dc.get("enabled", True):
            return "Dictation is turned off in config.json."
        return deps_status()[1]

    # ---- model ----
    def _load(self):
        from faster_whisper import WhisperModel
        root = os.path.join(self.cfg.get("_app_dir", "."), "models", "whisper")
        os.makedirs(root, exist_ok=True)
        name = self.dc.get("model", "base.en")
        try:   # prefer the local copy so it works with no internet
            return WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=int(self.dc.get("threads", 4)),
                                download_root=root, local_files_only=True)
        except Exception:
            self.on_status("Downloading the speech model (one time)...")
            return WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=int(self.dc.get("threads", 4)),
                                download_root=root)

    def transcribe(self, audio):
        """audio: float32 numpy mono 16 kHz. Returns text."""
        with self.lock:
            if self.model is None:
                self.model = self._load()
            self._last_use = time.time()
            segs, _ = self.model.transcribe(audio, language=self.dc.get("language", "en") or None, beam_size=1,
                                            vad_filter=False, condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in segs).strip()
            self._last_use = time.time()
        self._schedule_unload()
        return text

    def _schedule_unload(self):
        if self._timer:
            self._timer.cancel()
        self._timer = threading.Timer(float(self.dc.get("idle_unload_s", 60)) + 1, self.unload_if_idle)
        self._timer.daemon = True
        self._timer.start()

    def unload_if_idle(self):
        with self.lock:
            if self.model is not None and time.time() - self._last_use >= float(self.dc.get("idle_unload_s", 60)):
                self.model = None
                gc.collect()

    # ---- recording ----
    def start(self):
        import numpy as np
        import sounddevice as sd
        if self.recording:
            return
        self._chunks = []

        def cb(indata, frames, t, status):
            self._chunks.append(indata[:, 0].copy())
        self._stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32", callback=cb)
        self._stream.start()
        self.recording = True
        self._t0 = time.time()
        self._np = np

    def stop(self):
        """Stop recording and return audio (or None if too short)."""
        if not self.recording:
            return None
        self.recording = False
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:
            pass
        if not self._chunks:
            return None
        audio = self._np.concatenate(self._chunks)[: SAMPLE_RATE * int(self.dc.get("max_seconds", 30))]
        return audio if len(audio) > SAMPLE_RATE * 0.4 else None


def read_wav(path):
    """Read a PCM16 mono/stereo wav into float32 mono 16 kHz (no extra deps beyond numpy)."""
    import wave

    import numpy as np
    with wave.open(path, "rb") as w:
        ch, sr, n = w.getnchannels(), w.getframerate(), w.getnframes()
        data = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    if sr != SAMPLE_RATE:
        idx = np.linspace(0, len(data) - 1, int(len(data) * SAMPLE_RATE / sr))
        data = np.interp(idx, np.arange(len(data)), data).astype(np.float32)
    return data
