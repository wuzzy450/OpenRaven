"""Border overlay drawn on top of other programs (so a game needs no border of its own).

The border is a handful of plain coloured strip windows: always on top, without a
title bar, never taking keyboard focus and letting mouse clicks fall through to the
game underneath.  No third-party packages are used.

  Windows   Win32 layered pop-up windows through ctypes.
  Linux     X11 override-redirect windows through ctypes/libX11, made click-through with
            the XFixes input shape.  Each window also carries the GAMESCOPE_EXTERNAL_OVERLAY
            property, which asks Valve's Gamescope compositor (Steam Deck Game Mode) to
            draw it over the game.  The Linux side has not been run on real hardware yet.

A fullscreen game must be a borderless window for any overlay to show; exclusive
fullscreen bypasses the desktop.  (Open Raven's fullscreen is a borderless window.)

Usage:
    ov = BorderOverlay([(x, y, w, h, (r, g, b)), ...]).start()
    ov.set_rects([...])      # move / recolour
    ov.set_visible(False)
    ov.close()
"""
import queue
import sys
import threading
import time


def strips(outer, inner, color, gutter=0, blackout=None):
    """Rectangles (x, y, w, h, rgb) that draw a border between `outer` and `inner`
    (each x0, y0, x1, y1), an optional black gutter of `gutter` px inside it, and
    optional black bars between `blackout` (x0, y0, x1, y1) and `outer`."""
    out = []

    def ring(o, i, rgb):
        ox0, oy0, ox1, oy1 = (int(round(v)) for v in o)
        ix0, iy0, ix1, iy1 = (int(round(v)) for v in i)
        for x, y, w, h in ((ox0, oy0, ox1 - ox0, iy0 - oy0), (ox0, iy1, ox1 - ox0, oy1 - iy1),
                           (ox0, iy0, ix0 - ox0, iy1 - iy0), (ix1, iy0, ox1 - ix1, iy1 - iy0)):
            if w > 0 and h > 0:
                out.append((x, y, w, h, rgb))

    if blackout is not None:
        ring(blackout, outer, (0, 0, 0))
    ring(outer, inner, color)
    if gutter > 0:
        ring(inner, (inner[0] + gutter, inner[1] + gutter, inner[2] - gutter, inner[3] - gutter), (0, 0, 0))
    return out


class _Base:
    def __init__(self, rects):
        self.rects = list(rects)
        self.visible = True
        self.error = None
        self._q = queue.Queue()
        self._ready = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run_safe, daemon=True)
        self._thread.start()
        self._ready.wait(5.0)
        return self

    def _run_safe(self):
        try:
            self._run()
        except Exception as e:              # the driver keeps working without a border
            self.error = "%s: %s" % (type(e).__name__, e)
        finally:
            self._ready.set()

    def set_rects(self, rects):
        self._q.put(("rects", list(rects)))

    def set_visible(self, on):
        self._q.put(("visible", bool(on)))

    def close(self):
        self._q.put(("close", None))
        if self._thread:
            self._thread.join(timeout=2.0)


if sys.platform.startswith("win"):
    import ctypes
    import ctypes.wintypes as wt

    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _g32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wt.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HANDLE),
                    ("hCursor", wt.HANDLE), ("hbrBackground", wt.HANDLE), ("lpszMenuName", wt.LPCWSTR),
                    ("lpszClassName", wt.LPCWSTR)]

    _u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _u32.DefWindowProcW.restype = _LRESULT
    _u32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    _u32.RegisterClassW.restype = wt.ATOM
    _u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, wt.HWND, wt.HANDLE, wt.HINSTANCE, wt.LPVOID]
    _u32.CreateWindowExW.restype = wt.HWND
    _u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    _u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _u32.DestroyWindow.argtypes = [wt.HWND]
    _u32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.DWORD, ctypes.c_ubyte, wt.DWORD]
    _u32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    _u32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    _u32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    _g32.CreateSolidBrush.argtypes = [wt.DWORD]
    _g32.CreateSolidBrush.restype = wt.HANDLE
    _k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    _k32.GetModuleHandleW.restype = wt.HINSTANCE

    _u32.IsWindowVisible.argtypes = [wt.HWND]
    _u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _u32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _u32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    _u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _u32.GetWindowThreadProcessId.restype = wt.DWORD
    _k32.GetCurrentProcessId.restype = wt.DWORD
    _u32.GetForegroundWindow.restype = wt.HWND
    _u32.IsIconic.argtypes = [wt.HWND]
    _u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _u32.GetAsyncKeyState.restype = ctypes.c_short
    _ENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    _u32.EnumWindows.argtypes = [_ENUMPROC, wt.LPARAM]

    _EX = 0x00000008 | 0x00000080 | 0x08000000 | 0x00000020 | 0x00080000   # topmost, tool window, no-activate, transparent to clicks, layered
    _WS_POPUP = 0x80000000
    _HWND_TOPMOST = wt.HWND(-1)
    _defproc = _WNDPROC(lambda h, m, w, l: _u32.DefWindowProcW(h, m, w, l))
    _classes = {}

    def _class_for(rgb):
        if rgb not in _classes:
            name = "PmgunBorder_%02x%02x%02x" % rgb
            wc = _WNDCLASSW()
            wc.lpfnWndProc = _defproc
            wc.hInstance = _k32.GetModuleHandleW(None)
            wc.hbrBackground = _g32.CreateSolidBrush(rgb[0] | (rgb[1] << 8) | (rgb[2] << 16))
            wc.lpszClassName = name
            if not _u32.RegisterClassW(ctypes.byref(wc)):
                raise OSError(ctypes.get_last_error(), "RegisterClassW failed")
            _classes[rgb] = name
        return _classes[rgb]

    class BorderOverlay(_Base):
        def _make(self):
            from .overlay import screen_size
            screen_size()                                   # DPI awareness: rectangles are real pixels
            wins = []
            for x, y, w, h, rgb in self.rects:
                hwnd = _u32.CreateWindowExW(_EX, _class_for(tuple(rgb)), "pmgun border", _WS_POPUP,
                                            int(x), int(y), int(w), int(h), None, None,
                                            _k32.GetModuleHandleW(None), None)
                if not hwnd:
                    raise OSError(ctypes.get_last_error(), "CreateWindowExW failed")
                _u32.SetLayeredWindowAttributes(hwnd, 0, 255, 2)
                if self.visible:
                    _u32.ShowWindow(hwnd, 4)                # show without activating
                wins.append(hwnd)
            return wins

        def _run(self):
            wins = self._make()
            self._ready.set()
            msg = wt.MSG()
            last_top = 0.0
            while True:
                while _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    _u32.TranslateMessage(ctypes.byref(msg))
                    _u32.DispatchMessageW(ctypes.byref(msg))
                try:
                    cmd, arg = self._q.get(timeout=0.05)
                except queue.Empty:
                    cmd = None
                if cmd == "close":
                    break
                if cmd == "rects":
                    for h in wins:
                        _u32.DestroyWindow(h)
                    self.rects = arg
                    wins = self._make()
                elif cmd == "visible":
                    self.visible = arg
                    for h in wins:
                        _u32.ShowWindow(h, 4 if arg else 0)
                now = time.time()
                if self.visible and now - last_top > 0.5:   # a game that grabs the top spot gets overtaken again
                    last_top = now
                    for h in wins:
                        _u32.SetWindowPos(h, _HWND_TOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
            for h in wins:
                _u32.DestroyWindow(h)

    def monitors():
        """Monitor rectangles (x0, y0, x1, y1) in real pixels, primary first."""
        from .overlay import screen_size
        screen_size()
        out = []
        proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HANDLE, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

        def cb(hmon, hdc, rc, _):
            r = rc.contents
            out.append((r.left, r.top, r.right, r.bottom))
            return True

        _u32.EnumDisplayMonitors.argtypes = [wt.HDC, ctypes.c_void_p, proc, wt.LPARAM]
        _u32.EnumDisplayMonitors(None, None, proc(cb), 0)
        out.sort(key=lambda r: (r[0] != 0 or r[1] != 0, r[0], r[1]))     # the primary monitor starts at 0,0
        return out

    _OWN_PID = _k32.GetCurrentProcessId()
    _CONSOLE_CLASSES = ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "PseudoConsoleWindow")

    def _find_window(title_part):
        """First visible top-level window whose title contains `title_part` (case-insensitive).
        Console windows are skipped: a game's launcher console often carries the game's name."""
        found = []
        want = title_part.lower()

        def cb(hwnd, _):
            if _u32.IsWindowVisible(hwnd):
                # Never ask one of this program's own windows for its title: that is a message to
                # the thread that owns it (the border overlay), and the caller would wait for that
                # thread to answer.  With eight border strips that stalled the camera loop for up
                # to 0.4 s on every look.  The class name needs no message.
                cls = ctypes.create_unicode_buffer(128)
                _u32.GetClassNameW(hwnd, cls, 128)
                if cls.value.startswith("PmgunBorder_") or cls.value in _CONSOLE_CLASSES:
                    return True
                pid = wt.DWORD(0)
                _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == _OWN_PID:
                    return True
                buf = ctypes.create_unicode_buffer(256)
                _u32.GetWindowTextW(hwnd, buf, 256)
                if want in buf.value.lower() and not buf.value.startswith("pmgun"):
                    found.append(hwnd)
                    return False
            return True

        _u32.EnumWindows(_ENUMPROC(cb), 0)
        return found[0] if found else None

    def window_state(title_part):
        """None when no such window is open, else True/False: is it the window in front?"""
        hwnd = _find_window(title_part)
        if hwnd is None:
            return None
        return bool(_u32.GetForegroundWindow() == hwnd and not _u32.IsIconic(hwnd))

    def quit_hotkey_down():
        """Ctrl+Alt+Q held, wherever the keyboard focus is."""
        return all(_u32.GetAsyncKeyState(vk) & 0x8000 for vk in (0x11, 0x12, 0x51))

    def find_window_rect(title_part):
        """Client area (x0, y0, x1, y1) in desktop pixels of the first visible top-level window
        whose title contains `title_part` (case-insensitive), or None."""
        found = [_find_window(title_part)]
        if found[0] is None:
            return None
        rc = wt.RECT()
        pt = wt.POINT(0, 0)
        if not _u32.GetClientRect(found[0], ctypes.byref(rc)) or rc.right <= 0 or rc.bottom <= 0:
            return None
        _u32.ClientToScreen(found[0], ctypes.byref(pt))
        return pt.x, pt.y, pt.x + rc.right, pt.y + rc.bottom

else:
    import ctypes
    import ctypes.util

    class _XSetWindowAttributes(ctypes.Structure):
        _fields_ = [("background_pixmap", ctypes.c_ulong), ("background_pixel", ctypes.c_ulong),
                    ("border_pixmap", ctypes.c_ulong), ("border_pixel", ctypes.c_ulong),
                    ("bit_gravity", ctypes.c_int), ("win_gravity", ctypes.c_int), ("backing_store", ctypes.c_int),
                    ("backing_planes", ctypes.c_ulong), ("backing_pixel", ctypes.c_ulong),
                    ("save_under", ctypes.c_int), ("event_mask", ctypes.c_long),
                    ("do_not_propagate_mask", ctypes.c_long), ("override_redirect", ctypes.c_int),
                    ("colormap", ctypes.c_ulong), ("cursor", ctypes.c_ulong)]

    def _xlib():
        x = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XDefaultScreen.argtypes = [ctypes.c_void_p]
        x.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XRootWindow.restype = ctypes.c_ulong
        x.XDisplayWidth.argtypes = x.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XCreateWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
                                    ctypes.c_uint, ctypes.c_uint, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p,
                                    ctypes.c_ulong, ctypes.POINTER(_XSetWindowAttributes)]
        x.XCreateWindow.restype = ctypes.c_ulong
        for f in ("XMapRaised", "XRaiseWindow", "XUnmapWindow", "XDestroyWindow"):
            getattr(x, f).argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x.XFlush.argtypes = [ctypes.c_void_p]
        x.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x.XInternAtom.restype = ctypes.c_ulong
        x.XChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        return x

    def x11_screen_size():
        x = _xlib()
        d = x.XOpenDisplay(None)
        if not d:
            raise OSError("cannot open the X11 display (is DISPLAY set?)")
        s = x.XDefaultScreen(d)
        size = (x.XDisplayWidth(d, s), x.XDisplayHeight(d, s))
        x.XCloseDisplay(d)
        return size

    class BorderOverlay(_Base):
        def _make(self, x, d, root, xfixes):
            wins = []
            for rx, ry, w, h, rgb in self.rects:
                at = _XSetWindowAttributes()
                at.background_pixel = (rgb[0] << 16) | (rgb[1] << 8) | rgb[2]
                at.override_redirect = 1
                win = x.XCreateWindow(d, root, int(rx), int(ry), int(w), int(h), 0, 0, 1, None,
                                      (1 << 1) | (1 << 9), ctypes.byref(at))   # CWBackPixel | CWOverrideRedirect
                one = ctypes.c_ulong(1)
                x.XChangeProperty(d, win, x.XInternAtom(d, b"GAMESCOPE_EXTERNAL_OVERLAY", 0), 6, 32, 0,
                                  ctypes.byref(one), 1)                         # type XA_CARDINAL, replace
                if xfixes is not None:                                           # empty input shape = click-through
                    region = xfixes.XFixesCreateRegion(d, None, 0)
                    xfixes.XFixesSetWindowShapeRegion(d, win, 2, 0, 0, region)
                    xfixes.XFixesDestroyRegion(d, region)
                if self.visible:
                    x.XMapRaised(d, win)
                wins.append(win)
            x.XFlush(d)
            return wins

        def _run(self):
            x = _xlib()
            d = x.XOpenDisplay(None)
            if not d:
                raise OSError("cannot open the X11 display (is DISPLAY set?)")
            root = x.XRootWindow(d, x.XDefaultScreen(d))
            xfixes = None
            try:
                xfixes = ctypes.CDLL(ctypes.util.find_library("Xfixes") or "libXfixes.so.3")
                xfixes.XFixesCreateRegion.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
                xfixes.XFixesCreateRegion.restype = ctypes.c_ulong
                xfixes.XFixesSetWindowShapeRegion.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                                              ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
                xfixes.XFixesDestroyRegion.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            except OSError:
                xfixes = None
            wins = self._make(x, d, root, xfixes)
            self._ready.set()
            last_top = 0.0
            while True:
                try:
                    cmd, arg = self._q.get(timeout=0.1)
                except queue.Empty:
                    cmd = None
                if cmd == "close":
                    break
                if cmd == "rects":
                    for w in wins:
                        x.XDestroyWindow(d, w)
                    self.rects = arg
                    wins = self._make(x, d, root, xfixes)
                elif cmd == "visible":
                    self.visible = arg
                    for w in wins:
                        (x.XMapRaised if arg else x.XUnmapWindow)(d, w)
                    x.XFlush(d)
                now = time.time()
                if self.visible and now - last_top > 0.5:
                    last_top = now
                    for w in wins:
                        x.XRaiseWindow(d, w)
                    x.XFlush(d)
            for w in wins:
                x.XDestroyWindow(d, w)
            x.XFlush(d)
            x.XCloseDisplay(d)

    def monitors():
        """Monitor rectangles (x0, y0, x1, y1), primary first: from `xrandr --listmonitors`
        when it is installed, otherwise the whole X11 screen as one monitor."""
        import re
        import subprocess
        out = []
        try:
            txt = subprocess.run(["xrandr", "--listmonitors"], capture_output=True, text=True, timeout=5).stdout
            for line in txt.splitlines():
                m = re.search(r"\s(\+?\*?)\S*\s+(\d+)/\d+x(\d+)/\d+\+(\d+)\+(\d+)", line)
                if m:
                    w, h, x, y = (int(m.group(i)) for i in (2, 3, 4, 5))
                    out.append(("*" not in m.group(1), (x, y, x + w, y + h)))
        except Exception:
            out = []
        if out:
            return [r for _, r in sorted(out, key=lambda e: e[0])]
        w, h = x11_screen_size()
        return [(0, 0, w, h)]

    def find_window_rect(title_part):
        """Not implemented on Linux yet: use --monitor or --rect."""
        return None

    def window_state(title_part):
        """Not implemented on Linux yet: the driver then never waits for or follows a game window."""
        return "unknown"

    def quit_hotkey_down():
        return False
