#!/usr/bin/env python3
"""Polymega light gun (GC01) system-wide driver: play real games with the gun.

Draws the border the gun's camera locks on to OVER whatever is on screen, turns
the point the gun is aimed at into an absolute mouse position, and turns the
gun's trigger, side buttons and stick into mouse buttons and keys.  Any game
that can be aimed with the mouse pointer can then be played with the gun.

  python gundriver.py                                  default profile, whole primary screen
  python gundriver.py --profile profiles/openraven.json
  python gundriver.py --dry-run                        show what would be sent, send nothing
  python gundriver.py --selftest                       no gun needed: simulated camera, checks the whole chain
  python gundriver.py --check                          report what is found (camera, serial port, calibration)
  python gundriver.py --calibrate                      calibration screen first, then the driver
  python gundriver.py --calibrate-if-needed            the same, only when there is no calibration yet

Calibration is per gun and screen, not per game: do it once and every profile uses
the same calibration.json (the demo writes the same file).  Stop the driver with Ctrl+C in its console window, or pause it
from the gun by holding the two buttons named in the profile's "pause_combo".
"""
import argparse
import collections
import json
import os
import sys
import threading
import time

import cv2
import numpy as np

from pmgun import calibration
from pmgun.camera import open_camera, restore_exposure, set_exposure
from pmgun.gunlink import GunLink
from pmgun.mouseout import KEYS, MOUSE_BUTTONS, desktop_rect, open_output
from pmgun.overlay import BORDER_COLORS, screen_size
from pmgun.overlaywin import BorderOverlay, find_window_rect, monitors, quit_hotkey_down, strips, window_state
from pmgun.paths import app_dir, tool_command
from pmgun.tracker import BorderTracker

HERE = app_dir()
VERSION = "0.6.0"
GAME_GONE_CHECKS = 12        # one-second looks without the game window before the driver stops by itself;
                             # long enough for a game that restarts itself as a new process

DEFAULT_PROFILE = {
    "name": "default",
    "window": None,              # Windows: follow the window whose title contains this text
    "aspect": "full",            # full, 16:9, 4:3 or W:H: shape of the game picture inside the screen
    "border": {"color": "white", "thickness": 0.035, "gutter": 0.012, "blackout": False},
    "buttons": {"trigger": "mouse:left", "b1": "mouse:right", "b2": "mouse:middle",
                "b3": "none", "b4": "none", "stick": "none"},
    "stick": {"up": "none", "down": "none", "left": "none", "right": "none", "threshold": 0.6},
    # hold_ms: how long the aim counts as on screen after the lock is lost near an edge of the picture
    # (the gun is leaving the screen).  dropout_ms: the same when it is lost in the middle of the picture,
    # which is far more likely a tracking dropout than the gun leaving.  edge_zone: width of "near an
    # edge" as a fraction of the picture's short side.
    "offscreen": {"trigger": None, "margin": 0.0, "hold_ms": 150, "dropout_ms": 500, "edge_dropout_ms": 1200,
                  "edge_zone": 0.10, "pointer": "hold"},
    "pause_combo": ["b3", "b4"],
    "smoothing": {"min_cutoff": 1.5, "beta": 0.02},
}


def load_profile(path):
    prof = json.loads(json.dumps(DEFAULT_PROFILE))
    if path:
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(prof.get(k), dict):
                prof[k].update(v)
            else:
                prof[k] = v
    for where in (prof["buttons"], {k: v for k, v in prof["stick"].items() if k != "threshold"},
                  {"trigger": prof["offscreen"].get("trigger")}):
        for name, action in where.items():
            check_action(action, name)
    return prof


def check_action(action, where=""):
    if action in (None, "none", "driver:pause", "driver:border"):
        return
    kind, _, name = str(action).partition(":")
    if (kind == "mouse" and name in MOUSE_BUTTONS) or (kind == "key" and name in KEYS):
        return
    raise SystemExit("profile: unknown action %r for %s (use mouse:left|right|middle|x1|x2, key:<name>, "
                     "driver:pause, driver:border or none; keys: %s)" % (action, where, " ".join(sorted(KEYS))))


def parse_aspect(text):
    if text in (None, "", "full"):
        return None
    a, _, b = str(text).partition(":")
    return float(a) / float(b) if b else float(a)


def geometry(target, aspect, thickness, gutter):
    """Target rectangle (x0, y0, x1, y1) -> (outer, inner, gutter px) of the border.
    The border runs along the inside edge of the game picture, like a picture frame."""
    x0, y0, x1, y1 = target
    tw, th = x1 - x0, y1 - y0
    if aspect is None:
        aw, ah = tw, th
    else:
        aw = min(tw, int(round(th * aspect)))
        ah = min(th, int(round(aw / aspect)))
    ax, ay = x0 + (tw - aw) // 2, y0 + (th - ah) // 2
    t = max(4, int(round(thickness * min(aw, ah))))
    g = int(round(gutter * min(aw, ah)))
    outer = (ax, ay, ax + aw, ay + ah)
    inner = (ax + t, ay + t, ax + aw - t, ay + ah - t)
    return outer, inner, g


class FakeGun:
    """Stand-in for GunLink in the self-test."""

    def __init__(self):
        self.events = collections.deque()
        self.down = set()
        self.stick_xy = (0.0, 0.0)
        self.rate, self.error, self.open, self.replies = 0.0, None, True, 1

    def press(self, name, on):
        (self.down.add if on else self.down.discard)(name)
        self.events.append(("down" if on else "up", name, time.time()))

    def pressed(self, name):
        return name in self.down

    def stick(self):
        return self.stick_xy

    def status_text(self):
        return "simulated gun"

    def stop(self):
        pass


class Driver:
    def __init__(self, a, prof):
        self.a, self.prof = a, prof
        self.lock = threading.RLock()     # buttons, pause and idle are changed from two threads
        self.blocked_t = 0.0
        self.stop_flag = False
        self.paused = False
        self.idle = False                # the game window is closed or not in front: border hidden, nothing sent
        self.game_seen = False
        self.game_gone = 0
        self.near_edge_aim = True        # the last locked aim was near an edge of the picture (or outside it)
        self.border_on = not a.no_overlay
        self.onscreen = False
        self.aim = None                  # last on-screen aim (desktop px)
        self.last_lock_t = 0.0
        self.active = {}                 # control name -> action currently held down
        self.stick_state = {}
        self.combo_t = None
        self.stats = collections.Counter()
        self.out = self.gun = self.overlay = self.cap = None
        self.exposure_saved = None

        cal_path = a.calibration or os.path.join(HERE, "calibration.json")
        self.cal_found = os.path.exists(cal_path)
        cal = calibration.load(cal_path)
        self.tracker = BorderTracker(k1=cal["k1"], aim_px=cal["aim_px"], corner_roll=cal["corner_roll"],
                                     rotate=cal["rotate"])
        self.tracker.corr = cal.get("corr")
        sm = prof["smoothing"]
        self.tracker.filter.min_cutoff, self.tracker.filter.beta = sm["min_cutoff"], sm["beta"]
        self.color = a.border_color or prof["border"]["color"]
        self.tracker.border_color = self.color
        self.target = None
        self.set_target(self.find_target())

    # ---- geometry
    def find_target(self):
        a = self.a
        if a.rect:
            x, y, w, h = (int(v) for v in a.rect.split(","))
            return (x, y, x + w, y + h)
        title = a.window or self.prof.get("window")
        if title:
            r = find_window_rect(title)
            if r is not None:
                r = self.clip_to_desktop(r)      # e.g. a fullscreen window one pixel taller than the screen
                if r[2] - r[0] >= 200 and r[3] - r[1] >= 150:
                    return r
        mons = monitors()
        if mons:
            return mons[min(len(mons) - 1, max(0, a.monitor))]
        sw, sh = screen_size()
        return (0, 0, sw, sh)

    @staticmethod
    def clip_to_desktop(r):
        dx, dy, dw, dh = desktop_rect()
        return (max(r[0], dx), max(r[1], dy), min(r[2], dx + dw), min(r[3], dy + dh))

    def set_target(self, target):
        if target == self.target:
            return False
        b = self.prof["border"]
        self.target = target
        self.outer, self.inner, self.gutter = geometry(
            target, parse_aspect(self.a.aspect or self.prof["aspect"]),
            self.a.border if self.a.border is not None else b["thickness"],
            self.a.gutter if self.a.gutter is not None else b["gutter"])
        self.tracker.set_screen_quad(*self.inner, outer=self.outer)
        self.tracker.last_threshold = None
        return True

    def rects(self):
        bgr = BORDER_COLORS[self.color]
        blackout = self.target if (self.a.blackout or self.prof["border"].get("blackout")) else None
        return strips(self.outer, self.inner, (bgr[2], bgr[1], bgr[0]), self.gutter, blackout)

    # ---- actions
    def do(self, action, down):
        if action in (None, "none"):
            return
        kind, _, name = action.partition(":")
        if kind == "driver":
            if down and name == "pause":
                self.set_paused(not self.paused)
            elif down and name == "border":
                self.border_on = not self.border_on
                self.show_border()
            return
        if self.paused or self.idle:
            return
        try:
            (self.out.button if kind == "mouse" else self.out.key)(name, down)
        except OSError as e:
            self.output_blocked(e)
            return
        self.stats["sent"] += 1

    def output_blocked(self, err):
        """Windows refuses injected input while a window running as administrator (or the secure
        desktop) is in front.  Say so now and then, and carry on."""
        if time.time() - self.blocked_t > 5.0:
            self.blocked_t = time.time()
            print("input refused by Windows: %s" % err)

    def release_all(self):
        with self.lock:
            for name, action in list(self.active.items()):
                self.do(action, False)
            self.active.clear()

    def set_paused(self, on):
        with self.lock:
            if on:
                self.release_all()
            self.paused = on
            self.show_border()
        print("driver %s" % ("PAUSED (border hidden, mouse left alone)" if on else "running"))

    def handle_control(self, name, down, table):
        with self.lock:
            if down:
                action = table.get(name, "none")
                off = self.prof["offscreen"].get("trigger")
                if name == "trigger" and off and not self.onscreen:
                    action = off                         # shot fired while aiming off the screen
                    self.stats["offscreen_shots"] += 1
                if (self.paused or self.idle) and not str(action).startswith("driver:"):
                    return                               # nothing goes out, so nothing to release later
                self.active[name] = action
                self.do(action, True)
            else:
                self.do(self.active.pop(name, None), False)

    def button_loop(self):
        """Gun buttons and stick -> mouse buttons and keys.  Own thread so a press does not
        wait for the next camera frame."""
        prof, gun = self.prof, self.gun
        combo = prof.get("pause_combo") or []
        dirs = {k: v for k, v in prof["stick"].items() if k != "threshold"}
        thr = prof["stick"].get("threshold", 0.6)
        while not self.stop_flag:
            try:
                while gun.events:
                    ev, name, _ = gun.events.popleft()
                    self.handle_control(name, ev == "down", prof["buttons"])
                if any(v not in (None, "none") for v in dirs.values()):
                    sx, sy = gun.stick()
                    want = {"left": sx < -thr, "right": sx > thr, "up": sy > thr, "down": sy < -thr}
                    for d, on in want.items():
                        if on != self.stick_state.get(d, False):
                            self.stick_state[d] = on
                            self.handle_control("stick_" + d, on, {"stick_" + d: dirs.get(d, "none")})
                if quit_hotkey_down():
                    print("Ctrl+Alt+Q: driver stopping")
                    self.stop_flag = True
                    self.release_all()                    # do not wait for the camera loop to notice
                    if self.overlay:
                        self.overlay.set_visible(False)
                    break
                if len(combo) >= 2 and all(gun.pressed(c) for c in combo):
                    self.combo_t = self.combo_t or time.time()
                    if self.combo_t and time.time() - self.combo_t > 1.5:
                        self.combo_t = float("inf")           # once per hold
                        self.set_paused(not self.paused)
                else:
                    self.combo_t = None
            except Exception as e:                        # one bad event must not end the button thread
                if time.time() - self.blocked_t > 5.0:
                    self.blocked_t = time.time()
                    print("button handling error: %s: %s" % (type(e).__name__, e))
            time.sleep(0.002)

    def show_border(self):
        if self.overlay:
            self.overlay.set_visible(self.border_on and not self.paused and not self.idle)

    def set_idle(self, on, why=""):
        if on == self.idle:
            return
        with self.lock:
            if on:
                self.release_all()
            self.idle = on
            self.show_border()
        if not self.a.quiet:
            print("border hidden, mouse left alone: %s" % why if on else "game window in front: border on")

    def follow_game(self):
        """Once a second: hide the border while the profile's game window is closed or behind another
        window, and stop the driver when the game has been closed.  Returns False to stop."""
        title = self.a.window or self.prof.get("window")
        if not title or self.a.stay_open or self.a.rect:
            return True
        st = window_state(title)
        if st == "unknown":
            return True
        if st is None:
            if self.game_seen:
                self.game_gone += 1
                if self.game_gone >= GAME_GONE_CHECKS:
                    print("the game window has been closed for %d s: driver stopping" % GAME_GONE_CHECKS)
                    return False
            self.set_idle(True, "waiting for the game window (%s)" % title)
        else:
            self.game_seen, self.game_gone = True, 0
            self.set_idle(not st, "another window is in front of the game")
        return True

    def frame_in_view(self, frame):
        """With no lock: is light of the border's colour in the camera picture at all?  When the gun is
        flicked away from the screen the lock goes in the middle of the picture (motion blur), and the
        next frames show the room, not the screen: that is "off screen", not a tracking dropout."""
        v = self.tracker.score_image(self.tracker.prepare(frame))
        level = 200 if self.color == "white" else 22
        return float(np.count_nonzero(v >= level)) >= 0.003 * v.size

    # ---- tracking -> pointer
    def on_frame(self, frame, t):
        res = self.tracker.track(frame, t)
        off = self.prof["offscreen"]
        x0, y0, x1, y1 = self.outer
        m = off.get("margin", 0.0) * min(x1 - x0, y1 - y0)
        self.stats["frames"] += 1
        if res.found:
            self.stats["locked"] += 1
            x, y = res.screen_xy
            inside = (x0 - m) <= x < (x1 + m) and (y0 - m) <= y < (y1 + m)
            if inside:
                self.last_lock_t = t
                self.aim = (min(x1 - 1, max(x0, x)), min(y1 - 1, max(y0, y)))
                ez = off.get("edge_zone", 0.10) * min(x1 - x0, y1 - y0)
                # near an edge of the picture, or the border is about to leave the camera's view:
                # a lock lost from here most likely means the gun has turned away from the screen
                self.near_edge_aim = min(x - x0, x1 - x, y - y0, y1 - y) < ez or bool(res.near_edge)
            else:
                self.near_edge_aim = True            # the border is in view and the aim is outside it
            self.onscreen = inside or (t - self.last_lock_t) * 1000.0 < off.get("hold_ms", 150)
        else:
            # Lock lost.  From the middle of the picture that is a tracking dropout: keep the aim
            # and keep firing there for a while instead of turning the trigger into "off screen".
            # No lock.  Border colour nowhere in the camera picture: the gun points away (hold_ms).
            # Still in the picture: a dropout.  In the middle the aim is held for dropout_ms; near a
            # side of the screen for edge_dropout_ms, because from close up the far side of the
            # border leaves the camera's view there while the gun is still aimed at the screen.
            if not self.frame_in_view(frame):
                hold = off.get("hold_ms", 150)
            else:
                hold = off.get("edge_dropout_ms", 1200) if self.near_edge_aim else off.get("dropout_ms", 500)
            self.onscreen = (t - self.last_lock_t) * 1000.0 < hold
        if self.paused or self.idle or self.aim is None:
            return res
        try:
            if res.found and self.onscreen:
                self.out.move(*self.aim)
            elif not self.onscreen and off.get("pointer") == "corner":
                self.out.move(x1 - 2, y1 - 2)
        except OSError as e:
            self.output_blocked(e)
        return res

    # ---- running with the real gun
    def run(self):
        a = self.a
        print("Polymega light gun driver %s   profile: %s" % (VERSION, self.prof["name"]))
        if not self.cal_found:
            print("NOTE: no calibration yet, aim will be rough. Start the driver with --calibrate to fix that.")
        self.cap = open_camera(a.camera_name, a.camera_index)
        if self.cap is None or not self.cap.isOpened():
            raise SystemExit("Gun camera %r not found. Is the gun plugged in?" % a.camera_name)
        if a.exposure is not None:
            self.exposure_saved = set_exposure(self.cap, a.exposure)
        self.gun = FakeGun() if a.no_serial else GunLink(baud=a.baud).start()
        if a.feed and not a.dry_run:
            from pmgun.feedout import FeedOutput
            self.out = FeedOutput(a.feed, lambda: self.outer, a.feed_player)
            print("sending the gun to Open Raven's gun feed %s as player %d (the system pointer is left alone)" % (a.feed, a.feed_player))
        else:
            self.out = open_output(dry=a.dry_run, echo=a.dry_run)
        self.follow_game()                               # idle (frame hidden) until the game window is in front
        if not a.no_overlay:
            ov = BorderOverlay(self.rects())
            ov.visible = self.border_on and not self.paused and not self.idle
            self.overlay = ov.start()
            if self.overlay.error:
                print("border overlay failed (%s); continuing without it" % self.overlay.error)
        threading.Thread(target=self.button_loop, daemon=True).start()
        if a.control_stdin:
            threading.Thread(target=self.stdin_loop, daemon=True).start()
        x0, y0, x1, y1 = self.outer
        print("border around %d,%d - %d,%d (%s)%s.  Ctrl+Alt+Q anywhere, or Ctrl+C here, stops the driver." % (
            x0, y0, x1, y1, self.color, "  DRY RUN: nothing is sent" if a.dry_run else ""))
        if a.run:
            start_program(a.run)
        t_start = t_status = t_target = time.time()
        t_save, n_saved = 0.0, 0
        if a.save_frames:
            import cv2
            os.makedirs(a.save_frames, exist_ok=True)
        fails = 0
        try:
            while not self.stop_flag:
                tp0 = time.perf_counter()
                ok, frame = self.cap.read()
                tp1 = time.perf_counter()
                now = time.time()
                if not ok:
                    fails += 1
                    if fails > 100:
                        raise SystemExit("the gun's camera stopped delivering frames (unplugged?)")
                    time.sleep(0.02)
                    continue
                fails = 0
                res = self.on_frame(frame, now)
                self.stats["ms_read"] += 1000.0 * (tp1 - tp0)
                self.stats["ms_track"] += 1000.0 * (time.perf_counter() - tp1)
                if a.save_frames and now - t_save >= 0.5 and n_saved < 2400:
                    t_save, n_saved = now, n_saved + 1
                    cv2.imwrite(os.path.join(a.save_frames, "f%04d_%s.jpg" % (n_saved, "lock" if res.found else "nolock")), frame)
                if now - t_target > 1.0 and not a.rect:          # follow the game window if it moves
                    t_target = now
                    if not self.follow_game():
                        break
                    if self.set_target(self.find_target()) and self.overlay:
                        self.overlay.set_rects(self.rects())
                if not a.quiet and now - t_status >= 2.0:
                    n = max(1, self.stats["frames"])
                    print("%s  lock %3.0f%%  %s  cam %2.0f fps  %s" % (
                        "PAUSED " if self.paused else "IDLE   " if self.idle else ("ON SCREEN " if self.onscreen else "off screen"),
                        100.0 * self.stats["locked"] / n,
                        "aim %5d,%5d" % (self.aim[0], self.aim[1]) if self.aim else "aim     -,    -",
                        n / (now - t_status),
                        ("glare " if res.glow else "") + ("edge-of-view " if res.near_edge else "") + self.gun.status_text())
                        + ("   read %.0f ms, track %.0f ms a frame" % (self.stats["ms_read"] / n, self.stats["ms_track"] / n)
                           if a.save_frames else ""))
                    self.stats["frames"] = self.stats["locked"] = self.stats["ms_read"] = self.stats["ms_track"] = 0
                    t_status = now
                if a.seconds and now - t_start > a.seconds:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def stdin_loop(self):
        """--control-stdin: a line saying quit, or the pipe closing, stops the driver cleanly."""
        try:
            for line in sys.stdin:
                if line.strip().lower() in ("quit", "stop", "exit"):
                    break
        except (OSError, ValueError):
            pass
        self.stop_flag = True

    def shutdown(self):
        self.stop_flag = True
        time.sleep(0.01)
        try:
            self.release_all()
        except Exception:
            pass
        if self.overlay:
            self.overlay.close()
        if self.cap is not None:
            if self.exposure_saved is not None:
                restore_exposure(self.cap, self.exposure_saved)
            self.cap.release()
        if self.gun:
            self.gun.stop()
        if self.out:
            self.out.close()
        print("driver stopped")


def selftest(a, prof):
    """Whole chain without a gun: a simulated camera looks at a simulated desktop that shows a
    bright game picture with the driver's own border on it; a scripted gun aims and shoots; the
    output goes to a recorder.  Checks pointer accuracy and the button / off-screen logic."""
    from pmgun.simcam import SimCamera
    sw, sh = (int(v) for v in a.selftest_size.lower().split("x"))
    a.rect, a.dry_run, a.no_overlay = "0,0,%d,%d" % (sw, sh), True, True
    prof["offscreen"]["trigger"] = prof["offscreen"].get("trigger") or "mouse:right"
    d = Driver(a, prof)
    d.tracker.k1, d.tracker.aim_px, d.tracker.corner_roll, d.tracker.corr = 0.24, np.array([320.0, 240.0]), 0, None
    d.out = open_output(dry=True)
    d.gun = FakeGun()
    # the "desktop": a bright busy picture, then the border strips exactly as the overlay would draw them
    rng = np.random.default_rng(5)
    desk = np.zeros((sh, sw, 3), np.uint8)
    desk[:] = np.linspace(230, 70, sh).astype(np.uint8)[:, None, None]
    for _ in range(40):
        c = (int(rng.integers(0, sw)), int(rng.integers(0, sh)))
        cv2.circle(desk, c, int(sh * 0.05), tuple(int(v) for v in rng.integers(40, 255, 3)), -1)
    for x, y, w, h, rgb in d.rects():
        desk[y:y + h, x:x + w] = (rgb[2], rgb[1], rgb[0])
    cam = SimCamera(k1=0.25, k2=-0.03, bloom=0.5, vignette=0.4, noise=4.0, crosstalk=0.1, scale=min(1.0, 960.0 / sw))
    threading.Thread(target=d.button_loop, daemon=True).start()
    x0, y0, x1, y1 = d.outer
    errs, t, problems = [], 100.0, []

    def step(aim, n=1):
        nonlocal t
        for _ in range(n):
            t += 1 / 60.0
            d.on_frame(cam.render(desk, aim, 1.4, 4.0, (0.1, 0.05)), t)

    def wait_buttons():
        time.sleep(0.08)

    # 1. sweep: pointer must follow the true aim point
    for i in range(240):
        ph = i * 0.05
        aim = (x0 + (0.5 + 0.42 * np.sin(ph)) * (x1 - x0), y0 + (0.5 + 0.40 * np.sin(1.7 * ph)) * (y1 - y0))
        step(aim)
        if i > 20 and d.out.pos is not None:
            errs.append(float(np.hypot(d.out.pos[0] - aim[0], d.out.pos[1] - aim[1])))
    errs = np.array(errs)
    lock = d.stats["locked"] / max(1, d.stats["frames"])
    if lock < 0.95:
        problems.append("lock rate only %.0f%%" % (100 * lock))
    if errs.mean() > 0.012 * sw:      # includes the smoothing filter's lag during the fast sweep
        problems.append("pointer error mean %.1f px" % errs.mean())
    # steady aim: no smoothing lag, this is the real accuracy figure
    still = []
    for fx, fy in ((0.5, 0.5), (0.1, 0.12), (0.9, 0.12), (0.9, 0.88), (0.1, 0.88)):
        aim = (x0 + fx * (x1 - x0), y0 + fy * (y1 - y0))
        step(aim, 30)
        still.append(float(np.hypot(d.out.pos[0] - aim[0], d.out.pos[1] - aim[1])))
    if max(still) > 0.006 * sw:
        problems.append("steady pointer error up to %.1f px" % max(still))
    # 2. trigger on screen -> the profile's trigger action, pressed then released
    centre = ((x0 + x1) / 2, (y0 + y1) / 2)
    step(centre, 20)
    n0 = len(d.out.events)
    d.gun.press("trigger", True); wait_buttons(); d.gun.press("trigger", False); wait_buttons()
    want = prof["buttons"]["trigger"].partition(":")[::2]
    got = [(e[1], e[2], e[3]) for e in d.out.events[n0:]]
    if got != [(want[0] if want[0] == "key" else "button", want[1], True),
               (want[0] if want[0] == "key" else "button", want[1], False)]:
        problems.append("on-screen trigger sent %r" % (got,))
    def pull():
        n0 = len(d.out.events)
        d.gun.press("trigger", True); wait_buttons(); d.gun.press("trigger", False); wait_buttons()
        return [(e[1], e[2], e[3]) for e in d.out.events[n0:]]

    def pair(action):
        kind, _, name = action.partition(":")
        return [("key" if kind == "key" else "button", name, True), ("key" if kind == "key" else "button", name, False)]

    # 3a. tracking dropout in the middle of the picture (0.2 s of frames with no border): the aim is
    #     held and the trigger still fires
    half = cam.render(desk, centre, 1.4, 4.0, (0.1, 0.05))
    half[:, 330:] = 0                                # the screen is in view but half of it is hidden
    for _ in range(12):
        t += 1 / 60.0
        d.on_frame(half, t)
    if pull() != pair(prof["buttons"]["trigger"]) or not d.onscreen:
        problems.append("a short tracking dropout turned the trigger into the off-screen action")
    # 3c. flick away: the lock goes in the middle of the picture and the camera then sees the room only
    step(centre, 20)
    room = np.full((480, 640, 3), 14, np.uint8)
    for _ in range(15):
        t += 1 / 60.0
        d.on_frame(room, t)
    if pull() != pair(prof["offscreen"]["trigger"]) or d.onscreen:
        problems.append("a flick away from the screen was not taken as off screen")
    # 3b. aim just past the edge with the border still in view: off screen at once
    step(centre, 20)
    step((centre[0], y0 - 0.15 * (y1 - y0)), 15)
    if pull() != pair(prof["offscreen"]["trigger"]) or d.onscreen:
        problems.append("aiming just past the edge was not taken as off screen")
    step(centre, 20)
    # 3. aim far off the screen (border leaves the camera's view), pull the trigger -> off-screen action,
    #    and the pointer must stay where it last was on screen
    pos_before = d.out.pos
    for _ in range(45):
        step((x1 + 3.0 * (x1 - x0), centre[1]))
    n0 = len(d.out.events)
    d.gun.press("trigger", True); wait_buttons(); d.gun.press("trigger", False); wait_buttons()
    want = prof["offscreen"]["trigger"].partition(":")[::2]
    got = [(e[1], e[2], e[3]) for e in d.out.events[n0:]]
    if got != [("key" if want[0] == "key" else "button", want[1], True),
               ("key" if want[0] == "key" else "button", want[1], False)]:
        problems.append("off-screen trigger sent %r" % (got,))
    if d.onscreen:
        problems.append("still marked on-screen while aiming away")
    if d.out.pos != pos_before:
        problems.append("pointer moved while off-screen")
    # 4. pause: nothing may be sent, held buttons are released
    step(centre, 20)
    d.gun.press("trigger", True); wait_buttons()
    d.set_paused(True)
    held = set(d.out.held)
    n0, moves0 = len(d.out.events), d.out.moves
    d.gun.press("trigger", False); d.gun.press("b1", True); wait_buttons(); d.gun.press("b1", False); wait_buttons()
    step(centre, 10)
    if held or len(d.out.events) != n0 or d.out.moves != moves0:
        problems.append("output while paused (held %r)" % (held,))
    d.set_paused(False)
    d.stop_flag = True
    print("self-test (%dx%d, profile %s): lock %.0f%%, pointer error moving %.1f px mean (includes smoothing lag), "
          "steady %.1f px mean / %.1f px worst = %.2f%% of width, %d button events"
          % (sw, sh, prof["name"], 100 * lock, errs.mean(), np.mean(still), max(still),
             100 * max(still) / sw, len(d.out.events)))
    for p in problems:
        print("  PROBLEM: " + p)
    print("PASS" if not problems else "FAIL")
    return 0 if not problems else 1


def check(a, prof):
    """Report what the driver can find, without opening the overlay or sending anything."""
    from pmgun.camera import find_camera_index
    from pmgun.serialport import find_gun_port
    ok = True
    idx = a.camera_index if a.camera_index is not None else find_camera_index(a.camera_name)
    print("gun camera %r: %s" % (a.camera_name, "found (index %s)" % idx if idx is not None else "NOT FOUND"))
    port = find_gun_port()
    print("gun serial port: %s" % (port or "NOT FOUND"))
    ok = ok and idx is not None and port is not None
    cal_path = a.calibration or os.path.join(HERE, "calibration.json")
    if os.path.exists(cal_path):
        cal = calibration.load(cal_path)
        print("calibration: %s (saved %s, fine correction %s)" % (cal_path, cal.get("saved", "?"),
                                                                  "on" if cal.get("corr") else "off"))
    else:
        print("calibration: none yet (start the driver with --calibrate)")
    print("desktop: %s   monitors (use --monitor N): %s" % (
        desktop_rect(), "  ".join("%d: %d,%d-%d,%d" % ((i,) + r) for i, r in enumerate(monitors()))))
    if not sys.platform.startswith("win"):
        w = os.access("/dev/uinput", os.W_OK)
        print("/dev/uinput writable: %s" % ("yes" if w else "NO (run linux/setup.sh)"))
        ok = ok and w
        if port:
            r = os.access(port, os.R_OK | os.W_OK)
            print("%s readable/writable: %s" % (port, "yes" if r else "NO (run linux/setup.sh)"))
            ok = ok and r
    print("profile %s: %s" % (prof["name"], json.dumps(prof["buttons"])))
    return 0 if ok else 1


class Tee:
    """--save-frames: everything printed also goes to driver.log in that folder."""
    def __init__(self, stream, path):
        self.stream, self.file = stream, open(path, "a", encoding="utf-8")

    def write(self, text):
        self.stream.write(text)
        self.file.write(text)
        self.file.flush()

    def flush(self):
        self.stream.flush()


def start_program(command):
    """--run: start the game (or its launcher) in its own console window."""
    import subprocess
    path = command.strip().strip('"')
    cwd = os.path.dirname(path) if os.path.isfile(path) else None
    cmd = '"%s"' % path if cwd is not None else command
    try:
        subprocess.Popen(cmd, shell=True, cwd=cwd or None,
                         creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        print("started %s" % path)
    except OSError as e:
        print("could not start %s: %s" % (command, e))


def run_calibration(a, prof):
    """Full-screen calibration (the demo's calibration screen), then back to the driver."""
    import subprocess
    cmd = tool_command("demo") + ["--start", "calibrate", "--exit-after-cal",
           "--camera-name", a.camera_name, "--baud", str(a.baud),
           "--border-color", a.border_color or prof["border"].get("color", "white")]
    if a.camera_index is not None:
        cmd += ["--camera-index", str(a.camera_index)]
    if a.exposure is not None:
        cmd += ["--exposure", str(a.exposure)]
    if a.save_frames:                 # fault finding: keep what the calibration saw as well
        os.makedirs(a.save_frames, exist_ok=True)
        cmd += ["--log", os.path.join(a.save_frames, "calibration.csv"),
                "--record", os.path.join(a.save_frames, "calibration.avi")]
    print("Calibration: shoot each target as it appears (Esc cancels).")
    return subprocess.call(cmd)


def main():
    ap = argparse.ArgumentParser(description="Polymega light gun system-wide driver")
    ap.add_argument("--profile", help="JSON profile (see profiles/); default: profiles/default.json")
    ap.add_argument("--rect", help="x,y,w,h in desktop pixels: where the game picture is (default: primary screen)")
    ap.add_argument("--monitor", type=int, default=0, help="which monitor: 0 = primary (see --check for the list)")
    ap.add_argument("--window", help="Windows: put the border around the window whose title contains this text")
    ap.add_argument("--aspect", help="full, 16:9, 4:3 or W:H (overrides the profile)")
    ap.add_argument("--border", type=float, help="border thickness as a fraction of the picture's short side")
    ap.add_argument("--gutter", type=float, help="black gap inside the border, same unit (0 = none)")
    ap.add_argument("--border-color", choices=list(BORDER_COLORS))
    ap.add_argument("--blackout", action="store_true", help="black out the screen outside the game picture")
    ap.add_argument("--no-overlay", action="store_true", help="draw no border (the game draws its own)")
    ap.add_argument("--dry-run", action="store_true", help="print mouse/key actions instead of sending them")
    ap.add_argument("--feed", metavar="FILE",
                    help="Linux / SteamOS: write the gun into Open Raven's gun feed file (RIO2PAD_GUNFEED) instead of moving "
                         "the system pointer; use with --no-overlay (the game draws the border) and --rect = the game picture")
    ap.add_argument("--feed-player", type=int, default=1, choices=(1, 2, 3, 4), help="player the gun plays with --feed (default 1)")
    ap.add_argument("--calibrate", action="store_true", help="run the calibration screen first, then start the driver")
    ap.add_argument("--calibrate-if-needed", action="store_true", help="the same, but only when there is no calibration yet")
    ap.add_argument("--calibration", help="calibration file (default calibration.json next to this script)")
    ap.add_argument("--camera-name", default="CamE")
    ap.add_argument("--camera-index", type=int)
    ap.add_argument("--exposure", type=float, help="set the gun camera's exposure by hand (experimental, see README)")
    ap.add_argument("--no-serial", action="store_true", help="aim only, no buttons")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--seconds", type=float, help="stop after this many seconds")
    ap.add_argument("--control-stdin", action="store_true", help="stop cleanly when 'quit' arrives on standard input (used by the launcher)")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--run", metavar="PROGRAM",
                    help="start this program (the game) as soon as the driver is running")
    ap.add_argument("--stay-open", action="store_true",
                    help="keep the border up and the driver running whether or not the profile's game window is open and in front")
    ap.add_argument("--save-frames", metavar="DIR",
                    help="fault finding: save two camera frames a second into DIR (they show the room; keep them private)")
    ap.add_argument("--selftest", action="store_true", help="simulated run, no gun and nothing sent")
    ap.add_argument("--selftest-size", default="1920x1080")
    ap.add_argument("--check", action="store_true", help="report what is found and exit")
    a = ap.parse_args()
    if a.feed:
        import signal          # stopped by its launcher: run the normal shutdown (releases the gun's buttons)
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    if not a.profile and os.path.exists(os.path.join(HERE, "profiles", "default.json")):
        a.profile = os.path.join(HERE, "profiles", "default.json")
    prof = load_profile(a.profile)
    if a.save_frames and not (a.selftest or a.check):
        os.makedirs(a.save_frames, exist_ok=True)
        sys.stdout = Tee(sys.stdout, os.path.join(a.save_frames, "driver.log"))
    if a.selftest:
        return selftest(a, prof)
    if a.check:
        return check(a, prof)
    cal_path = a.calibration or os.path.join(HERE, "calibration.json")
    if a.calibrate or (a.calibrate_if_needed and not os.path.exists(cal_path)):
        if a.calibration:
            raise SystemExit("--calibrate writes calibration.json next to this script; do not combine it with --calibration")
        before = os.path.getmtime(cal_path) if os.path.exists(cal_path) else None
        rc = run_calibration(a, prof)
        if rc != 0 or not os.path.exists(cal_path):
            print("Calibration was not finished; the driver was not started.")
            return 1
        if os.path.getmtime(cal_path) == before:
            print("Calibration was cancelled; using the earlier calibration.")
    Driver(a, prof).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
