"""Screen layout and border rendering.

The gun's camera needs a bright rectangular frame to lock on to.  We draw a
white border around a play area, with a thin black gutter inside it so that
bright picture content can never merge with the border.
"""
import sys

import numpy as np

WHITE = (255, 255, 255)

# BGR border colours.  White is the classic choice; a pure colour keeps the border
# separate from bright picture content (the Polymega console itself uses blue).
BORDER_COLORS = {
    "white": (255, 255, 255), "blue": (255, 0, 0), "green": (0, 255, 0), "red": (0, 0, 255),
    "magenta": (255, 0, 255), "cyan": (255, 255, 0), "yellow": (0, 255, 255),
}

ASPECTS = [("full", None), ("16:9", 16 / 9), ("4:3", 4 / 3)]


def screen_size():
    """Primary monitor size in real pixels."""
    if sys.platform.startswith("win"):
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
        u = ctypes.windll.user32
        return u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    try:
        from .overlaywin import monitors
        m = monitors()
        if m:
            return m[0][2] - m[0][0], m[0][3] - m[0][1]
    except Exception:
        pass
    try:
        import tkinter
        r = tkinter.Tk()
        r.withdraw()
        s = (r.winfo_screenwidth(), r.winfo_screenheight())
        r.destroy()
        return s
    except Exception:
        return 1920, 1080


class Layout:
    def __init__(self, screen_w, screen_h, aspect=None, border_frac=0.035, gutter_frac=0.012, color="white"):
        self.color = color
        self.sw, self.sh = int(screen_w), int(screen_h)
        self.aspect = aspect
        self.border_frac = border_frac
        self.gutter_frac = gutter_frac
        self.recompute()

    def recompute(self):
        sw, sh = self.sw, self.sh
        if self.aspect is None:
            aw, ah = sw, sh
        else:
            aw = min(sw, int(round(sh * self.aspect)))
            ah = min(sh, int(round(aw / self.aspect)))
        ax, ay = (sw - aw) // 2, (sh - ah) // 2
        t = max(4, int(round(self.border_frac * min(aw, ah))))
        g = max(2, int(round(self.gutter_frac * min(aw, ah))))
        self.outer = (ax, ay, ax + aw, ay + ah)                       # outer edge of the white border
        self.inner = (ax + t, ay + t, ax + aw - t, ay + ah - t)       # inner edge (tracker reference)
        self.play = (ax + t + g, ay + t + g, ax + aw - t - g, ay + ah - t - g)
        self.thickness, self.gutter = t, g

    def render_base(self, play_color=(28, 24, 22)):
        img = np.zeros((self.sh, self.sw, 3), np.uint8)
        x0, y0, x1, y1 = self.outer
        img[y0:y1, x0:x1] = BORDER_COLORS.get(self.color, WHITE)
        x0, y0, x1, y1 = self.inner
        img[y0:y1, x0:x1] = 0
        x0, y0, x1, y1 = self.play
        img[y0:y1, x0:x1] = play_color
        return img

    def play_point(self, fx, fy):
        """Fractional position inside the play area -> screen px."""
        x0, y0, x1, y1 = self.play
        return (x0 + fx * (x1 - x0), y0 + fy * (y1 - y0))

    def in_play(self, x, y):
        x0, y0, x1, y1 = self.play
        return x0 <= x < x1 and y0 <= y < y1
