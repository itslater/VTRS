import logging
import os
import queue
import subprocess
import tempfile
import threading
import re

from gpiozero import DigitalOutputDevice

log = logging.getLogger("audio")

_ABBREV = {   # matched case-insensitively
    r"\bSt\b": "Street", r"\bRd\b": "Road", r"\bAve\b": "Avenue",
    r"\bDr\b": "Drive", r"\bLn\b": "Lane", r"\bBlvd\b": "Boulevard",
    r"\bHwy\b": "Highway", r"\bCt\b": "Court", r"\bPkwy\b": "Parkway",
}

_DIRECTIONS = {   # uppercase only, and not next to an apostrophe
    r"(?<![\w'])N(?![\w'])": "North", r"(?<![\w'])S(?![\w'])": "South",
    r"(?<![\w'])E(?![\w'])": "East",  r"(?<![\w'])W(?![\w'])": "West",
}

def speakable(text):
    for pattern, word in _ABBREV.items():
        text = re.sub(pattern, word, text, flags=re.IGNORECASE)
    for pattern, word in _DIRECTIONS.items():
        text = re.sub(pattern, word, text)
    return text

class FrontQueue(queue.Queue):
    def put_front(self, items):
        """Insert items at the front, keeping their order. Atomic."""
        with self.mutex:
            for item in reversed(items):
                self.queue.appendleft(item)
            self.unfinished_tasks += len(items)
            self.not_empty.notify(len(items))

class AudioPlayer:
    """Plays sound files and spoken text one at a time on its own thread.
    Optionally drives an enable pin high while audio is playing."""

    def __init__(self, device=None, player="aplay", voice="en-us", speed=150,
                 enable_pin=None, active_high=True, lead_s=0.15, tail_s=0.3,
                 pin_factory=DigitalOutputDevice):
        self.device = device
        self.player = player
        self.voice = voice
        self.speed = speed
        self.enable_pin = enable_pin
        self.active_high = active_high
        self.lead_s = lead_s          # wait after raising the pin, before sound starts
        self.tail_s = tail_s          # hold the pin after sound ends (also bridges back-to-back sounds)
        self._pin_factory = pin_factory
        self._out = None
        self._keyed = False
        self._pin_lock = threading.Lock()
        self._q = FrontQueue()
        self._proc = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        if self.enable_pin is not None:
            self._out = self._pin_factory(self.enable_pin,
                                          active_high=self.active_high,
                                          initial_value=False)
        self._thread.start()

    def play(self, path, interrupt=False, front=False, preempt=False):
        self._submit([("file", path)], interrupt, front, preempt)

    def play_sequence(self, items, interrupt=False, front=False, preempt=False):
        """items: [("file", path), ("tts", text), ...] queued as one unit, in order."""
        self._submit(list(items), interrupt, front, preempt)
    
    def say(self, text, interrupt=False, front=False, preempt=False):
        self._submit([("tts", text)], interrupt, front, preempt)

    def stop(self):
        self._stop.set()
        self._kill_current()
        if self._thread.is_alive():
            self._thread.join(timeout=3)
        if self._out is not None:
            with self._pin_lock:
                self._out.off()
                self._out.close()
                self._out = None
                self._keyed = False

    # ---- pin control (called only from the audio thread, and from stop()) ----
    def _key(self, on):
        if self._out is None or on == self._keyed:
            return
        with self._pin_lock:
            if self._out is None:
                return
            if on:
                self._out.on()
            else:
                self._out.off()
            self._keyed = on
        if on and self.lead_s:
            self._stop.wait(self.lead_s)

    # ---- internals ----
    def _submit(self, items, interrupt, front, preempt):
        if interrupt:                       # old behavior: drop the queue, cut the current sound
            with self._q.mutex:
                self._q.queue.clear()
            for it in items:
                self._q.put(it)
            self._kill_current()
        elif front:                         # go to the head of the line, keep everything else
            self._q.put_front(items)
            if preempt:
                self._kill_current()        # also cut the sound that's playing right now
        else:
            for it in items:
                self._q.put(it)

    def _kill_current(self):
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()

    def _synthesize(self, text, out_path):
        subprocess.run(
            ["espeak-ng", "-v", self.voice, "-s", str(self.speed), "--stdin", "-w", out_path],
            input=speakable(text), text=True, check=True, timeout=15,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def _play_file(self, path):
        cmd = [self.player, "-q"]
        if self.device:
            cmd += ["-D", self.device]
        cmd.append(path)
        with self._lock:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            proc = self._proc
        try:
            proc.wait(timeout=120.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            log.error("aplay timed out")

    def _run(self):
        try:
            while not self._stop.is_set():
                try:
                    kind, value = self._q.get(timeout=1.0)
                except queue.Empty:
                    continue
                tmp_path = None
                try:
                    if kind == "tts":
                        fd, tmp_path = tempfile.mkstemp(suffix=".wav")
                        os.close(fd)
                        self._synthesize(value, tmp_path)   # pin stays low while synthesizing
                        path = tmp_path
                    else:
                        path = value
                    self._key(True)
                    self._play_file(path)
                except Exception:
                    log.exception("Audio failed for %s %r", kind, value)
                finally:
                    with self._lock:
                        self._proc = None
                    if tmp_path and os.path.exists(tmp_path):
                        os.remove(tmp_path)

                # Lower the pin only if nothing else is waiting, after a short tail
                if self._q.empty():
                    self._stop.wait(self.tail_s)
                    if self._q.empty():
                        self._key(False)
        finally:
            self._key(False)    # always leave the pin low when the thread exits