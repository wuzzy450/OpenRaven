"""Send the gun to the operating system as an absolute pointer plus buttons and keys.

Three back ends, one interface (move / button / key / close):

  WindowsOutput   user32 SendInput: absolute mouse moves over the whole virtual desktop,
                  mouse buttons, keyboard scan codes.  Needs nothing installed.
  UinputOutput    Linux /dev/uinput: creates a virtual absolute pointer (the same shape as a
                  graphics tablet or a virtual-machine mouse: ABS_X/ABS_Y + mouse buttons)
                  and a virtual keyboard.  Works under X11, Wayland and Gamescope because
                  it is a kernel input device, not an X11 trick.  Needs write access to
                  /dev/uinput (see linux/70-pmgun-lightgun.rules).
  DryOutput       records what would have been sent; used by --dry-run and the self-tests.

Coordinates given to move() are real pixels in desktop coordinates (the same ones the
border overlay uses).
"""
import os
import struct
import sys
import threading
import time

MOUSE_BUTTONS = ("left", "right", "middle", "x1", "x2")

# name -> (Windows virtual-key code, extended-key flag, Linux KEY_ code)
KEYS = {
    "esc": (0x1B, 0, 1), "enter": (0x0D, 0, 28), "space": (0x20, 0, 57), "tab": (0x09, 0, 15),
    "backspace": (0x08, 0, 14),
    "up": (0x26, 1, 103), "down": (0x28, 1, 108), "left": (0x25, 1, 105), "right": (0x27, 1, 106),
    "shift": (0xA0, 0, 42), "ctrl": (0xA2, 0, 29), "alt": (0xA4, 0, 56),
    "minus": (0xBD, 0, 12), "equal": (0xBB, 0, 13),
}
_LINUX_LETTERS = {"q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
                  "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
                  "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50}
for _c, _code in _LINUX_LETTERS.items():
    KEYS[_c] = (ord(_c.upper()), 0, _code)
for _i in range(10):
    KEYS[str(_i)] = (0x30 + _i, 0, 11 if _i == 0 else 1 + _i)
for _i in range(1, 13):
    KEYS["f%d" % _i] = (0x70 + _i - 1, 0, (59 + _i - 1) if _i <= 10 else (87 + _i - 11))


class DryOutput:
    """Remembers everything instead of sending it."""

    def __init__(self, echo=False):
        self.echo = echo
        self.pos = None
        self.moves = 0
        self.events = []            # (time, kind, name, down)
        self.held = set()

    def move(self, x, y):
        self.pos = (x, y)
        self.moves += 1

    def button(self, name, down):
        self._note("button", name, down)

    def key(self, name, down):
        self._note("key", name, down)

    def _note(self, kind, name, down):
        self.events.append((time.time(), kind, name, bool(down)))
        (self.held.add if down else self.held.discard)((kind, name))
        if self.echo:
            print("  [dry-run] %s %s %s at %s" % (kind, name, "DOWN" if down else "up",
                                                 None if self.pos is None else (int(self.pos[0]), int(self.pos[1]))))

    def close(self):
        pass


if sys.platform.startswith("win"):
    import ctypes
    import ctypes.wintypes as wt

    _u32 = ctypes.WinDLL("user32", use_last_error=True)

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                    ("dwExtraInfo", ctypes.c_size_t)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

    class _U(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wt.DWORD), ("u", _U)]

    _u32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    _u32.SendInput.restype = wt.UINT
    _u32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
    _u32.MapVirtualKeyW.restype = wt.UINT

    _MOVE, _ABS, _VDESK = 0x0001, 0x8000, 0x4000
    _BTN = {"left": (0x0002, 0x0004, 0), "right": (0x0008, 0x0010, 0), "middle": (0x0020, 0x0040, 0),
            "x1": (0x0080, 0x0100, 1), "x2": (0x0080, 0x0100, 2)}

    def desktop_rect():
        """(x, y, w, h) of the whole virtual desktop in real pixels."""
        from .overlay import screen_size
        screen_size()                       # makes the process DPI-aware
        g = _u32.GetSystemMetrics
        return g(76), g(77), g(78), g(79)

    class WindowsOutput:
        def __init__(self):
            self.vx, self.vy, self.vw, self.vh = desktop_rect()

        def _send(self, inp):
            if _u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
                raise OSError(ctypes.get_last_error(), "SendInput was blocked (is a window running as administrator in front?)")

        def move(self, x, y):
            inp = _INPUT(type=0)
            inp.mi.dx = int(round((x - self.vx) * 65535.0 / max(1, self.vw - 1)))
            inp.mi.dy = int(round((y - self.vy) * 65535.0 / max(1, self.vh - 1)))
            inp.mi.dwFlags = _MOVE | _ABS | _VDESK
            self._send(inp)

        def button(self, name, down):
            d, u, data = _BTN[name]
            inp = _INPUT(type=0)
            inp.mi.dwFlags = d if down else u
            inp.mi.mouseData = data
            self._send(inp)

        def key(self, name, down):
            vk, ext, _ = KEYS[name]
            inp = _INPUT(type=1)
            inp.ki.wScan = _u32.MapVirtualKeyW(vk, 0)
            inp.ki.dwFlags = 0x0008 | (0x0001 if ext else 0) | (0 if down else 0x0002)   # scan code (+extended, +key up)
            self._send(inp)

        def close(self):
            pass

else:
    import fcntl

    _EV_SYN, _EV_KEY, _EV_ABS = 0, 1, 3
    _ABS_X, _ABS_Y = 0, 1
    _BTN_CODES = {"left": 0x110, "right": 0x111, "middle": 0x112, "x1": 0x113, "x2": 0x114}
    _UI_SET_EVBIT, _UI_SET_KEYBIT, _UI_SET_ABSBIT = 0x40045564, 0x40045565, 0x40045567
    _UI_DEV_CREATE, _UI_DEV_DESTROY = 0x5501, 0x5502
    _BUS_VIRTUAL = 0x06
    ABS_MAX_VALUE = 65535

    def desktop_rect():
        """(x, y, w, h) of the X11 desktop, or the primary screen if X11 is not reachable."""
        try:
            from .overlaywin import x11_screen_size
            w, h = x11_screen_size()
            return 0, 0, w, h
        except Exception:
            from .overlay import screen_size
            w, h = screen_size()
            return 0, 0, w, h

    def _uinput_device(name, keys, absolute):
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
        for k in keys:
            fcntl.ioctl(fd, _UI_SET_KEYBIT, k)
        absmax = [0] * 64
        if absolute:
            fcntl.ioctl(fd, _UI_SET_EVBIT, _EV_ABS)
            for axis in (_ABS_X, _ABS_Y):
                fcntl.ioctl(fd, _UI_SET_ABSBIT, axis)
                absmax[axis] = ABS_MAX_VALUE
        # struct uinput_user_dev: name[80], input_id (bus, vendor, product, version), ff_effects_max,
        # absmax[64], absmin[64], absfuzz[64], absflat[64].  The classic set-up call; every kernel has it.
        # 0x1209:0x0001 is the pid.codes test id, i.e. "no real product".
        dev = struct.pack("80sHHHHi", name.encode()[:79], _BUS_VIRTUAL, 0x1209, 0x0001, 1, 0)
        dev += struct.pack("64i", *absmax) + struct.pack("64i", *([0] * 64)) * 3
        os.write(fd, dev)
        fcntl.ioctl(fd, _UI_DEV_CREATE)
        return fd

    class UinputOutput:
        def __init__(self, desktop=None):
            self.vx, self.vy, self.vw, self.vh = desktop or desktop_rect()
            self.lock = threading.Lock()
            self.ptr = _uinput_device("pmgun light gun pointer", list(_BTN_CODES.values()), True)
            self.kbd = _uinput_device("pmgun light gun keys", sorted({v[2] for v in KEYS.values()}), False)
            time.sleep(0.3)                 # give the desktop a moment to pick the new devices up

        def _emit(self, fd, events):
            data = b""
            for etype, code, value in list(events) + [(_EV_SYN, 0, 0)]:
                data += struct.pack("llHHi", 0, 0, etype, code, int(value))
            with self.lock:
                os.write(fd, data)

        def move(self, x, y):
            nx = min(ABS_MAX_VALUE, max(0, round((x - self.vx) * ABS_MAX_VALUE / max(1, self.vw - 1))))
            ny = min(ABS_MAX_VALUE, max(0, round((y - self.vy) * ABS_MAX_VALUE / max(1, self.vh - 1))))
            self._emit(self.ptr, [(_EV_ABS, _ABS_X, nx), (_EV_ABS, _ABS_Y, ny)])

        def button(self, name, down):
            self._emit(self.ptr, [(_EV_KEY, _BTN_CODES[name], 1 if down else 0)])

        def key(self, name, down):
            self._emit(self.kbd, [(_EV_KEY, KEYS[name][2], 1 if down else 0)])

        def close(self):
            for fd in (self.ptr, self.kbd):
                try:
                    fcntl.ioctl(fd, _UI_DEV_DESTROY)
                    os.close(fd)
                except OSError:
                    pass


def open_output(dry=False, echo=False):
    """The right back end for this machine."""
    if dry:
        return DryOutput(echo=echo)
    if sys.platform.startswith("win"):
        return WindowsOutput()
    return UinputOutput()
