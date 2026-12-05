"""Send the gun straight to Open Raven (Linux / SteamOS) instead of to the system pointer.

Open Raven's input library (rio2pad.so) reads a small "gun feed" file when it is started
with RIO2PAD_GUNFEED=<file>.  This back end writes that file, so the gun plays its own
player and never moves the desktop pointer.  That matters on SteamOS:

  - Gaming Mode (Gamescope) needs no extra input device or pointer mapping, and
  - the mouse stays free for a second player, for example a Steam Controller whose gyro
    is set to "mouse" in Steam Input (Open Raven gives the mouse to the player whose
    gamepad was used last while a gun is live).

Same interface as the other back ends in mouseout.py: move(x, y) in desktop pixels,
button(name, down), key(name, down), close().  Desktop pixels are turned into 0..1
across the game picture with the rectangle the driver gives (its border's outer edge).

File layout (32 bytes, little endian), read by openraven/rio2pad.c poll_gunfeed():
  u32 magic (the bytes "GRUN"), u32 seq, i32 player (1..4), u32 flags (1 = aim valid),
  f32 x, f32 y, u32 buttons (1 fire, 2 reload, 4 grenade, 8 start, 16 coin), u32 seq again
A heartbeat thread bumps seq 100 times a second; Open Raven drops the gun (and releases
its buttons) when seq stops changing for half a second, e.g. when the driver is stopped.
"""
import os
import struct
import threading
import time

MAGIC = 0x4E555247          # b"GRUN" as a little-endian u32
FMT = "<IIiIffII"
FIRE, RELOAD, GRENADE, START, COIN = 1, 2, 4, 8, 16

# Profile actions -> feed buttons.  Mouse buttons are Open Raven's own mouse mapping
# (left fire, right reload, middle grenade); keys are its keyboard mapping.
BUTTON_BITS = {"left": FIRE, "right": RELOAD, "middle": GRENADE}
KEY_BITS = {"enter": START, "1": START, "space": FIRE, "r": RELOAD, "g": GRENADE, "5": COIN}


class FeedOutput:
    def __init__(self, path, rect_fn, player=1, rate_hz=100):
        """path: the feed file (normally on a tmpfs, e.g. /run/user/<uid>/openraven-gunfeed).
        rect_fn: returns (x0, y0, x1, y1), the game picture in the same pixels as move()."""
        self.path, self.rect_fn, self.player = path, rect_fn, int(player)
        self.x = self.y = 0.5
        self.valid = 0
        self.buttons = 0
        self.seq = 0
        self.ignored = set()
        self.lock = threading.Lock()
        tmp = path + ".new"
        fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        os.write(fd, b"\0" * struct.calcsize(FMT))
        os.replace(tmp, path)            # readers never see a half-made file
        self.fd = fd
        self.stop_flag = False
        self._write()
        self.period = 1.0 / rate_hz
        self.thread = threading.Thread(target=self._beat, name="gunfeed", daemon=True)
        self.thread.start()

    def _write(self):
        with self.lock:
            self.seq = (self.seq + 1) & 0xFFFFFFFF or 1
            data = struct.pack(FMT, MAGIC, self.seq, self.player, self.valid,
                               float(self.x), float(self.y), self.buttons, self.seq)
            os.pwrite(self.fd, data, 0)

    def _beat(self):
        while not self.stop_flag:
            time.sleep(self.period)
            if self.stop_flag:
                break
            try:
                self._write()
            except OSError:
                pass

    def move(self, x, y):
        x0, y0, x1, y1 = self.rect_fn()
        w, h = max(1, x1 - x0), max(1, y1 - y0)
        self.x = min(1.0, max(0.0, (x - x0) / w))
        self.y = min(1.0, max(0.0, (y - y0) / h))
        self.valid = 1
        self._write()

    def _set(self, bit, down, name):
        if not bit:
            if name not in self.ignored:
                self.ignored.add(name)
                print("gun feed: %s is not an Open Raven control here, ignored" % name)
            return
        self.buttons = (self.buttons | bit) if down else (self.buttons & ~bit)
        self._write()

    def button(self, name, down):
        self._set(BUTTON_BITS.get(name, 0), down, "mouse:" + name)

    def key(self, name, down):
        self._set(KEY_BITS.get(name, 0), down, "key:" + name)

    def close(self):
        self.stop_flag = True
        self.buttons = 0
        try:
            self._write()
        except OSError:
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except OSError:
            pass
