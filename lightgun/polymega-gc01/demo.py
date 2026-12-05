#!/usr/bin/env python3
"""Polymega light gun (GC01) PC demo.

Draws the white border the gun's camera locks on to, tracks where the gun is
pointing, and shows a crosshair, a calibration routine and a small target game.

  python demo.py                 real gun (camera "CamE" + its FTDI serial port)
  python demo.py --sim           no gun: the mouse plays the gun through a simulated camera
  python demo.py --windowed      run in a 1280x720 window instead of fullscreen

Keys:  C calibrate   G target game   A play-area aspect (full / 16:9 / 4:3)
       [ ]  border thinner / thicker   B border colour   D camera view on/off
       V camera view size   X flip camera 180
       R reset calibration   S screenshot   H hover-fire on/off   Q / Esc quit
       SPACE or left mouse also fire

Gun controls:  trigger = fire   side button 1 = calibrate   2 = target game
               3 = camera view on/off   4 = camera view size   stick click = play area
In calibration, holding the gun steady on a target for about a second also
captures it.  Hover-fire (H) shoots a target the crosshair rests on for 0.25 s.
"""
import argparse
import csv
import math
import os
import random
import sys
import threading
import time

import cv2
import numpy as np

from pmgun import calibration
from pmgun.camera import open_camera, restore_exposure, set_exposure
from pmgun.gunlink import GunLink
from pmgun.overlay import ASPECTS, BORDER_COLORS, Layout, screen_size
from pmgun.simcam import SimCamera
from pmgun.paths import app_dir
from pmgun.tracker import BorderTracker

HERE = app_dir()
WIN = "Polymega Light Gun Demo"
VERSION = "0.6.0"

# BGR colours.  Nothing drawn inside the play area is near-white, so the picture
# can never be mistaken for the border.
C_HUD = (110, 200, 110)
C_DIM = (110, 110, 110)
C_WARN = (70, 70, 235)
C_CROSS = (60, 255, 60)
C_TARGET = (50, 50, 220)
C_RING = (40, 200, 235)
C_HIT = (60, 220, 60)
C_SHOT = (200, 130, 40)

# 9 calibration targets: centre first, then the corners and edge midpoints.
CAL_TARGETS = [(0.5, 0.5), (0.14, 0.17), (0.5, 0.17), (0.86, 0.17), (0.86, 0.5),
               (0.86, 0.83), (0.5, 0.83), (0.14, 0.83), (0.14, 0.5)]
CAL_TARGETS_QUICK = [(0.5, 0.5), (0.14, 0.17), (0.86, 0.17), (0.86, 0.83), (0.14, 0.83)]


def put(img, s, x, y, scale, color, thick=1):
    cv2.putText(img, s, (int(x), int(y)), cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), thick + 2, cv2.LINE_AA)
    cv2.putText(img, s, (int(x), int(y)), cv2.FONT_HERSHEY_SIMPLEX, scale, color, thick, cv2.LINE_AA)


class CameraWorker(threading.Thread):
    """Grabs frames (real camera or simulator) and runs the tracker on each."""

    def __init__(self, tracker, cap=None, sim=None, log_path=None, record_path=None):
        super().__init__(daemon=True)
        self.record_path, self.writer = record_path, None
        self.tracker, self.cap, self.sim = tracker, cap, sim
        self.latest = (0, None, 0.0)        # (sequence, TrackResult, time)
        self.frame = None
        self.want_frame = False
        self.fps = 0.0
        self.error = None
        self.stop_flag = False
        self.sim_screen = None
        self.sim_aim = None
        self.sim_pose = (1.5, 0.0, (0.0, 0.0))     # distance (screen widths), roll deg, offset
        self.log = None
        if log_path:
            self.log = csv.writer(open(log_path, "w", newline=""))
            self.log.writerow(["t", "found", "x", "y", "threshold", "hole_area",
                               "c0x", "c0y", "c1x", "c1y", "c2x", "c2y", "c3x", "c3y", "mode", "near_edge"])

    def run(self):
        seq, n, t_fps = 0, 0, time.time()
        fails = 0
        while not self.stop_flag:
            if self.cap is not None:
                ok, frame = self.cap.read()
                if not ok:
                    fails += 1
                    if fails > 30:
                        self.error = "camera stopped delivering frames"
                    time.sleep(0.02)
                    continue
                fails = 0
            else:
                if self.sim_screen is None or self.sim_aim is None:
                    time.sleep(0.01)
                    continue
                t0 = time.time()
                d, roll, off = self.sim_pose
                frame = self.sim.render(self.sim_screen, self.sim_aim, d, roll, off)
                time.sleep(max(0.0, 1 / 60.0 - (time.time() - t0)))
            t = time.time()
            if self.record_path:                    # raw camera frames, for offline tuning
                if self.writer is None:
                    self.writer = cv2.VideoWriter(self.record_path, cv2.VideoWriter_fourcc(*"MJPG"), 50,
                                                  (frame.shape[1], frame.shape[0]))
                self.writer.write(frame)
            res = self.tracker.track(frame, t)
            seq += 1
            self.latest = (seq, res, t)
            if self.want_frame:
                self.frame = self.tracker.prepare(frame)
            if self.log:
                row = [round(t, 4), int(res.found)]
                if res.found:
                    row += [round(res.raw_xy[0], 1), round(res.raw_xy[1], 1), res.threshold, int(res.hole_area)]
                    row += [round(v, 2) for v in res.corners.ravel()]
                    row += [res.mode, int(res.near_edge)]
                self.log.writerow(row)
            n += 1
            if t - t_fps >= 1.0:
                self.fps = n / (t - t_fps)
                n, t_fps = 0, t
        if self.writer is not None:
            self.writer.release()


class App:
    def __init__(self, a):
        self.a = a
        if a.size:
            sw, sh = (int(v) for v in a.size.lower().split("x"))
        elif a.windowed:
            sw, sh = 1280, 720
        else:
            sw, sh = screen_size()
        self.sw, self.sh = sw, sh
        self.s = sh / 1080.0
        self.aspect_i = [n for n, _ in ASPECTS].index(a.aspect) if a.aspect in [n for n, _ in ASPECTS] else 0
        self.layout = Layout(sw, sh, ASPECTS[self.aspect_i][1], border_frac=a.border, color=a.border_color)
        self.cal_targets = CAL_TARGETS_QUICK if a.quick_cal else CAL_TARGETS
        self.cal_path = os.path.join(HERE, "calibration-sim.json" if a.sim else "calibration.json")
        cal = calibration.load(self.cal_path)
        self.tracker = BorderTracker(k1=cal["k1"], aim_px=cal["aim_px"], corner_roll=cal["corner_roll"],
                                     rotate=a.rotate if a.rotate is not None else cal["rotate"])
        self.tracker.corr = cal.get("corr")
        self.tracker.border_color = a.border_color
        cap = sim = None
        if a.sim:
            sim = SimCamera(k1=a.sim_k1, scale=min(1.0, 960.0 / sw))
        else:
            cap = open_camera(a.camera_name, a.camera_index)
            if cap is None or not cap.isOpened():
                raise SystemExit("Gun camera %r not found. Is the gun plugged in? (Use --sim to run without it.)"
                                 % a.camera_name)
            self.exposure_saved = set_exposure(cap, a.exposure) if a.exposure is not None else None
        self.worker = CameraWorker(self.tracker, cap, sim, a.log, a.record)
        self.worker.sim_pose = (a.sim_distance, a.sim_roll, (0.0, 0.0))
        self.gun = None if (a.sim or a.no_serial) else GunLink(baud=a.baud).start()
        self.mode = "aim"
        self.debug = a.debug
        self.worker.want_frame = self.debug
        self.mouse_xy = (sw // 2, sh // 2)
        self.clicks = 0
        self.shots = []                 # recent shot marks in aim mode
        self.message = ("", 0.0)
        self.last_seq = 0
        self.t_start = time.time()
        self.frames = 0
        self.canvas = None
        self.trigger_flash = 0.0
        self.hover = bool(a.hover)
        self.inset_i = ["small", "medium", "large"].index(a.view_size)
        self.rebuild()

    # ---- helpers
    def rebuild(self):
        self.layout.recompute()
        self.base = self.layout.render_base()
        self.tracker.set_screen_quad(*self.layout.inner, outer=self.layout.outer)
        self.tracker.border_color = self.layout.color
        self.tracker.last_threshold = None
        self.worker.sim_screen = self.base

    def say(self, text, secs=3.0):
        self.message = (text, time.time() + secs)

    def on_mouse(self, event, x, y, flags, param):
        self.mouse_xy = (x, y)
        if event == cv2.EVENT_LBUTTONDOWN:
            self.clicks += 1

    def current_aim(self):
        seq, res, t = self.worker.latest
        if res is None or not res.found or time.time() - t > 0.25:
            return None, res, seq
        return res.screen_xy, res, seq

    # ---- calibration
    def start_calibration(self):
        self.mode = "calibrate"
        self.cal = {"phase": "lens", "t0": time.time(), "sets": [], "shots": [], "i": 0,
                    "collect": None, "result": None, "hist": [], "unsteady_t": time.time(),
                    "t_target": time.time(), "last_capture": None}

    def cal_update(self, canvas, res, seq, fired):
        c, lay, s = self.cal, self.layout, self.s
        x0, y0, x1, y1 = lay.play
        cx = (x0 + x1) / 2
        new = seq != self.last_seq and res is not None and res.found
        if c["phase"] == "lens":
            el = time.time() - c["t0"]
            if new and res.edge_pts is not None and seq % 2 == 0 and len(c["sets"]) < 60:
                c["sets"].append(res.edge_pts)
            put(canvas, "CALIBRATION 1/2: slowly sweep the gun around the whole screen",
                cx - 520 * s, y0 + 120 * s, 1.0 * s, C_HUD, 2)
            put(canvas, "keep the white border in the camera's view   (%d samples)" % len(c["sets"]),
                cx - 520 * s, y0 + 165 * s, 0.8 * s, C_DIM, 1)
            w = int(600 * s)
            cv2.rectangle(canvas, (int(cx - w / 2), int(y0 + 200 * s)), (int(cx + w / 2), int(y0 + 220 * s)), C_DIM, 1)
            cv2.rectangle(canvas, (int(cx - w / 2), int(y0 + 200 * s)),
                          (int(cx - w / 2 + w * min(1, el / 5.0)), int(y0 + 220 * s)), C_HUD, -1)
            if el >= 5.0:
                if len(c["sets"]) >= 12:
                    k1, before, after = self.tracker.estimate_k1(c["sets"][::max(1, len(c["sets"]) // 25)])
                    if after < 0.9 * before and abs(k1) < 1.1:
                        self.tracker.k1 = k1
                        c["lens"] = "lens k1 = %.3f (edge straightness %.4f -> %.4f)" % (k1, before, after)
                    else:
                        c["lens"] = "lens: no clear distortion found, k1 kept at %.3f" % self.tracker.k1
                else:
                    c["lens"] = "lens: too few border sightings, k1 kept at %.3f" % self.tracker.k1
                c["phase"] = "targets"
                c["t_target"] = c["unsteady_t"] = time.time()
                c["hist"] = []
        elif c["phase"] == "targets":
            tgt = lay.play_point(*self.cal_targets[c["i"]])
            r = int(34 * s)
            cv2.circle(canvas, (int(tgt[0]), int(tgt[1])), r, C_RING, max(2, int(3 * s)))
            cv2.circle(canvas, (int(tgt[0]), int(tgt[1])), max(3, int(5 * s)), C_TARGET, -1)
            put(canvas, "CALIBRATION 2/2: aim the gun's sights at the target and PULL THE TRIGGER (or hold steady 1 s)  (%d / %d)"
                % (c["i"] + 1, len(self.cal_targets)), cx - 760 * s, y1 - 110 * s, 0.9 * s, C_HUD, 2)
            put(canvas, c.get("lens", ""), cx - 760 * s, y1 - 70 * s, 0.7 * s, C_DIM, 1)
            now = time.time()
            # hands-free capture: gun held steady (camera-space corner motion < 4 px) for 0.9 s
            kind = res.corners_kind if (res is not None and res.found) else c.get("kind")
            if new:
                if kind != c.get("kind"):               # tracker switched between the border's inner and outer edge
                    c["hist"], c["kind"], c["unsteady_t"] = [], kind, now
                    if c["collect"] is not None:
                        c["collect"]["corners"] = []
                c["hist"].append((now, res.corners))
            c["hist"] = [h for h in c["hist"] if now - h[0] <= 1.0]
            recent = [h[1] for h in c["hist"] if now - h[0] <= 0.3]
            if len(recent) < 5 or np.abs(np.array(recent) - np.mean(recent, axis=0)).max() >= 4.0:
                c["unsteady_t"] = now
            if c["last_capture"] is not None and recent:
                if np.abs(recent[-1] - c["last_capture"]).max() > 25.0:
                    c["last_capture"] = None                 # the gun has moved on to the next target
                else:
                    c["unsteady_t"] = now
            if now - c["t_target"] < (2.5 if c["i"] == 0 else 0.6):
                c["unsteady_t"] = now
            held = now - c["unsteady_t"]
            if held > 0.05:
                cv2.ellipse(canvas, (int(tgt[0]), int(tgt[1])), (int(r * 1.5), int(r * 1.5)), -90, 0,
                            int(360 * min(1.0, held / 0.9)), C_HIT, max(3, int(5 * s)))
            captured = None
            if held >= 0.9 and c["collect"] is None:
                captured = np.mean([h[1] for h in c["hist"] if now - h[0] <= 0.8], axis=0)
            if fired and c["collect"] is None:
                c["collect"] = {"corners": [], "t0": time.time()}
            if c["collect"] is not None:
                if new:
                    c["collect"]["corners"].append(res.corners)
                if len(c["collect"]["corners"]) >= 6:
                    captured = np.mean(c["collect"]["corners"], axis=0)
                    c["collect"] = None
            if captured is not None:
                c["shots"].append((tgt, captured, c.get("kind") or "inner"))
                c["last_capture"] = captured
                c["i"] += 1
                c["t_target"] = c["unsteady_t"] = now
                c["hist"] = []
                self.trigger_flash = now
                if c["i"] >= len(self.cal_targets):
                    self.cal_finish()
            if c["collect"] is not None and now - c["collect"]["t0"] > 1.5:
                c["collect"] = None
                self.say("Border not visible to the gun - shot ignored, try again", 2.5)
        else:  # done
            for i, line in enumerate(c["result"]):
                put(canvas, line, cx - 520 * s, y0 + (140 + 45 * i) * s, 0.85 * s, C_HUD, 2 if i == 0 else 1)
            if fired or time.time() - c["t0"] > 6:
                if self.a.exit_after_cal:
                    self.exit_now = True
                elif self.a.then_game:
                    self.start_game()
                else:
                    self.mode = "aim"

    def cal_finish(self):
        c, trk = self.cal, self.tracker

        def quad_of(kind):
            return trk.outer_quad if (kind == "outer" and trk.outer_quad is not None) else trk.screen_quad

        best = None
        for roll in range(4):
            pts = np.array([trk.camera_point_for(trk.homography_for(cs, roll, quad_of(kind)), tgt)
                            for tgt, cs, kind in c["shots"]])
            med = np.median(pts, axis=0)
            spread = float(np.sqrt(((pts - med) ** 2).sum(axis=1).mean()))
            if best is None or spread < best[0]:
                best = (spread, roll, med)
        spread, roll, med = best
        trk.corner_roll, trk.aim_px, trk.corr = roll, med, None
        tgts, preds = [], []
        for tgt, cs, kind in c["shots"]:
            p = trk.homography_for(cs, quad=quad_of(kind)) @ np.array([med[0], med[1], 1.0])
            preds.append(p[:2] / p[2])
            tgts.append(tgt)
        tgts, preds = np.array(tgts, dtype=float), np.array(preds)
        errs = np.linalg.norm(preds - tgts, axis=1)
        corr, errs2 = calibration.fit_correction(preds, tgts, trk.inner_rect)
        fit_line = "fit error at the %d targets: mean %.0f px, worst %.0f px  (screen is %d px wide)" % (
            len(errs), errs.mean(), errs.max(), self.sw)
        if corr is not None:
            trk.corr = corr
            fit_line += "   after fine correction: mean %.0f px, worst %.0f px" % (errs2.mean(), errs2.max())
        calibration.save(self.cal_path, {
            "k1": trk.k1, "aim_px": [float(med[0]), float(med[1])], "rotate": trk.rotate,
            "corner_roll": roll, "cam_size": [trk.cam_w, trk.cam_h],
            "corr": None if corr is None else [[round(float(v), 6) for v in row] for row in corr],
            "residual_px": [round(float(e), 1) for e in errs],
            "residual_corrected_px": None if corr is None else [round(float(e), 1) for e in errs2],
            "screen": [self.sw, self.sh]})
        orient = {0: "upright", 1: "rotated 90", 2: "upside down", 3: "rotated 270"}[roll]
        c["result"] = ["CALIBRATION SAVED",
                       "camera orientation: %s    aim pixel: (%.1f, %.1f) of %dx%d"
                       % (orient, med[0], med[1], trk.cam_w, trk.cam_h),
                       c.get("lens", ""),
                       fit_line,
                       "continuing in a few seconds (SPACE to skip)"]
        c["phase"], c["t0"] = "done", time.time()
        trk.filter.reset()

    # ---- game
    def start_game(self):
        self.mode = "game"
        self.game = {"t0": time.time(), "len": self.a.game_seconds, "score": 0, "hits": 0, "shots": 0,
                     "escaped": 0, "target": None, "fx": [], "over": False, "on_since": None}
        self.spawn_target()

    def spawn_target(self):
        g = self.game
        x0, y0, x1, y1 = self.layout.play
        pad = 0.07 * (y1 - y0)
        ix, iy, iw, ih, _ = self.inset_rect()
        for _ in range(50):                     # never spawn a target under the camera view
            p = self.layout.play_point(random.uniform(0.1, 0.9), random.uniform(0.2, 0.85))
            if not (self.debug and ix - pad < p[0] < ix + iw + pad and iy - pad < p[1] < iy + ih + pad):
                break
        g["target"] = (p, time.time())

    def game_update(self, canvas, aim, fired):
        g, lay, s = self.game, self.layout, self.s
        x0, y0, x1, y1 = lay.play
        now = time.time()
        rad = int(0.055 * (y1 - y0))
        left = g["len"] - (now - g["t0"])
        if not g["over"] and left <= 0:
            g["over"], g["t_over"] = True, now
        if g["over"]:
            cx = (x0 + x1) / 2
            acc = 100.0 * g["hits"] / g["shots"] if g["shots"] else 0.0
            put(canvas, "TIME UP", cx - 150 * s, y0 + 300 * s, 2.0 * s, C_RING, 3)
            put(canvas, "score %d    hits %d / %d shots (%.0f%%)    escaped %d"
                % (g["score"], g["hits"], g["shots"], acc, g["escaped"]), cx - 470 * s, y0 + 380 * s, 1.0 * s, C_HUD, 2)
            put(canvas, "trigger = play again     C = calibrate     Q = quit", cx - 400 * s, y0 + 440 * s, 0.8 * s, C_DIM, 1)
            if fired and now - g["t_over"] > 1.0:
                self.start_game()
            return
        (tx, ty), born = g["target"]
        life = 2.5
        if now - born > life:
            g["escaped"] += 1
            self.spawn_target()
            (tx, ty), born = g["target"]
        k = 1.0 - 0.45 * (now - born) / life            # target shrinks as it ages
        r = max(8, int(rad * k))
        cv2.circle(canvas, (int(tx), int(ty)), r, C_RING, -1)
        cv2.circle(canvas, (int(tx), int(ty)), int(r * 0.68), C_TARGET, -1)
        cv2.circle(canvas, (int(tx), int(ty)), int(r * 0.25), C_RING, -1)
        if self.hover and not fired:
            # no readable trigger yet: resting the crosshair on the target for 0.25 s fires
            if aim is not None and math.hypot(aim[0] - tx, aim[1] - ty) <= r:
                g["on_since"] = g["on_since"] or now
                if now - g["on_since"] >= 0.25:
                    fired, g["on_since"] = True, None
                    self.trigger_flash = now
            else:
                g["on_since"] = None
        if fired:
            g["shots"] += 1
            if aim is not None and math.hypot(aim[0] - tx, aim[1] - ty) <= r:
                g["hits"] += 1
                g["score"] += 100 + int(100 * max(0.0, 1 - (now - born) / life))
                g["fx"].append(((tx, ty), now, True))
                self.spawn_target()
            elif aim is not None:
                g["fx"].append((tuple(aim), now, False))
        g["fx"] = [f for f in g["fx"] if now - f[1] < 0.35]
        for (fx, fy), t0, hit in g["fx"]:
            rr = int((20 + 160 * (now - t0)) * s)
            cv2.circle(canvas, (int(fx), int(fy)), rr, C_HIT if hit else C_WARN, max(2, int(3 * s)))
        put(canvas, "SCORE %d   HITS %d/%d   TIME %02d" % (g["score"], g["hits"], g["shots"], max(0, int(left + 0.99))),
            x0 + 30 * s, y0 + 60 * s, 1.1 * s, C_RING, 2)
        if self.hover:
            put(canvas, "hover-fire ON: hold the crosshair on a target to shoot it (H turns this off)",
                x0 + 30 * s, y0 + 100 * s, 0.65 * s, C_DIM, 1)

    # ---- drawing
    def draw_crosshair(self, canvas, aim, hot):
        x, y, s = int(aim[0]), int(aim[1]), self.s
        r, gap, ln = int(22 * s), int(8 * s), int(40 * s)
        col = C_WARN if hot else C_CROSS
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            p1 = (x + dx * gap, y + dy * gap)
            p2 = (x + dx * ln, y + dy * ln)
            cv2.line(canvas, p1, p2, (0, 0, 0), max(4, int(5 * s)), cv2.LINE_AA)
            cv2.line(canvas, p1, p2, col, max(2, int(2 * s)), cv2.LINE_AA)
        cv2.circle(canvas, (x, y), r, (0, 0, 0), max(4, int(5 * s)), cv2.LINE_AA)
        cv2.circle(canvas, (x, y), r, col, max(2, int(2 * s)), cv2.LINE_AA)
        cv2.circle(canvas, (x, y), max(2, int(3 * s)), col, -1)

    def draw_hud(self, canvas, aim, res):
        lay, s = self.layout, self.s
        x0, y0, x1, y1 = lay.play
        y = y1 - 16 * s
        trk = self.tracker
        lines = []
        if self.gun is not None:
            lines.append((self.gun.status_text(), C_DIM))
        elif self.a.sim:
            lines.append(("SIMULATED GUN: the mouse is the gun (camera model k1=%.2f, roll=%g deg)"
                          % (self.a.sim_k1, self.a.sim_roll), C_DIM))
        found = res is not None and res.found
        lines.append(("camera %.0f fps   threshold %s   lock on %s   k1 %.3f   aim px (%.0f, %.0f)   orientation %d   fine correction %s   border %d px %s   area %s"
                      % (self.worker.fps, res.threshold if found else "-",
                         {"both": "both edges", "outer": "outer edge", "hole": "inner edge"}.get(res.mode, "-") if found else "-",
                         trk.k1, trk.aim_px[0], trk.aim_px[1], trk.corner_roll, "on" if trk.corr is not None else "off",
                         lay.thickness, lay.color, ASPECTS[self.aspect_i][0]), C_DIM))
        if found and res.glow and aim is not None:
            lines.append(("border looks over-exposed to the gun's camera (glow): lower the screen brightness a little for best accuracy", C_DIM))
        if found and res.near_edge and aim is not None:
            lines.append(("border is at the edge of the gun's view: step back a little, or press A for a smaller play area", C_RING))
        if self.worker.error:
            lines.append((self.worker.error, C_WARN))
        if aim is None:
            lines.append(("NO BORDER LOCK - point the gun at the screen (the whole border must be in its view)", C_WARN))
        else:
            fx = (aim[0] - x0) / (x1 - x0)
            fy = (aim[1] - y0) / (y1 - y0)
            off = "" if (0 <= fx <= 1 and 0 <= fy <= 1) else "   OFF SCREEN"
            lines.append(("LOCKED   aim %4d, %4d px   (%.1f%%, %.1f%%)%s" % (aim[0], aim[1], 100 * fx, 100 * fy, off), C_HUD))
        for text, col in lines:
            put(canvas, text, x0 + 20 * s, y, 0.6 * s, col, 1)
            y -= 28 * s
        if self.mode == "aim":
            put(canvas, "POLYMEGA LIGHT GUN - PC DEMO %s" % VERSION, x0 + 30 * s, y0 + 60 * s, 1.1 * s, C_HUD, 2)
            put(canvas, "C calibrate   G game   A area   [ ] border   B colour   D camera view   V view size   X flip   H hover-fire   R reset   Q quit    gun: 1 calibrate  2 game  3 view  4 size  stick-click area",
                x0 + 30 * s, y0 + 100 * s, 0.65 * s, C_DIM, 1)
        msg, until = self.message
        if msg and time.time() < until:
            put(canvas, msg, x0 + 30 * s, y0 + 150 * s, 0.85 * s, C_RING, 2)
        # gun controls: trigger, four side buttons, stick click, stick position
        hot = time.time() - self.trigger_flash < 0.15
        gun = self.gun
        labels = [("TRIG", "trigger"), ("1", "b1"), ("2", "b2"), ("3", "b3"), ("4", "b4"), ("STK", "stick")]
        bx = x1 - 470 * s
        for label, name in labels:
            on = (gun is not None and gun.pressed(name)) or (name == "trigger" and hot)
            w = (70 if len(label) > 1 else 44) * s
            cv2.rectangle(canvas, (int(bx), int(y0 + 30 * s)), (int(bx + w), int(y0 + 70 * s)),
                          C_WARN if on else C_DIM, -1 if on else 1)
            put(canvas, label, bx + 8 * s, y0 + 58 * s, 0.6 * s, (0, 0, 0) if on else C_DIM, 1)
            bx += w + 8 * s
        r = int(22 * s)
        cx_, cy_ = int(x1 - 50 * s), int(y0 + 50 * s)
        cv2.circle(canvas, (cx_, cy_), r, C_DIM, 1)
        if gun is not None:
            nx, ny = gun.stick()
            cv2.circle(canvas, (int(cx_ + nx * r), int(cy_ - ny * r)), max(3, int(5 * s)), C_HUD, -1)

    INSET_SIZES = (0.16, 0.30, 0.48)        # fraction of the play area's height

    def inset_rect(self):
        """Where the camera view goes: (x, y, w, h, brightness).  Bottom-right normally;
        during calibration it is small, dim and parked at the right edge between the
        targets, so it can never cover one."""
        x0, y0, x1, y1 = self.layout.play
        ph = y1 - y0
        m = int(20 * self.s)
        if self.mode == "calibrate":
            h = int(ph * self.INSET_SIZES[0])
            w = int(h * 4 / 3)
            return x1 - w - m, (y0 + y1) // 2 - h // 2, w, h, 0.30
        h = int(ph * self.INSET_SIZES[self.inset_i])
        w = int(h * 4 / 3)
        return x1 - w - m, y1 - h - m, w, h, 0.55

    def draw_camera_inset(self, canvas, res):
        """Live camera view.  Drawn BEFORE targets and crosshair so they are always on top.
        It must never look like the border to the tracker.  White border: tinted dim blue with
        the red channel at zero, which can never count as white.  Coloured border: plain dim
        grey with grey markings, which scores zero for every border colour."""
        f = self.worker.frame
        if f is None:
            return
        px, py, w, h, gain = self.inset_rect()
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) if f.ndim == 3 else f
        view = np.zeros((g.shape[0], g.shape[1], 3), np.uint8)
        if self.tracker.border_color == "white":
            view[:, :, 0] = (g * gain).astype(np.uint8)
            view[:, :, 1] = (g * gain * 0.55).astype(np.uint8)
            line, mark = (0, 110, 230), (0, 200, 200)
        else:
            view[:] = (g * gain * 0.8).astype(np.uint8)[:, :, None]
            line, mark = (150, 150, 150), (190, 190, 190)
        if res is not None and res.found:
            # corners are in undistorted coordinates; close enough for a preview
            cv2.polylines(view, [res.corners.astype(np.int32).reshape(-1, 1, 2)], True, line, 2)
            c0 = res.corners[self.tracker.corner_roll]
            cv2.circle(view, (int(c0[0]), int(c0[1])), 7, line, -1)   # screen top-left
        a = self.tracker.aim_px
        cv2.drawMarker(view, (int(a[0]), int(a[1])), mark, cv2.MARKER_CROSS, 22, 2)
        view = cv2.resize(view, (w, h), interpolation=cv2.INTER_AREA)
        canvas[py:py + h, px:px + w] = view
        cv2.rectangle(canvas, (px, py), (px + w, py + h), (90, 60, 0), 1)

    def capture_frame(self, canvas, now):
        """--capture-video: write what the demo shows to a video file, about 30 frames a second."""
        a = self.a
        if getattr(self, "_vid", None) is None:
            w = int(self.sw * a.capture_scale) // 2 * 2
            h = int(self.sh * a.capture_scale) // 2 * 2
            self._vid_size, self._vid_next = (w, h), now
            self._vid = cv2.VideoWriter(a.capture_video, cv2.VideoWriter_fourcc(*"mp4v"), 30, (w, h))
        while now >= self._vid_next:                 # keeps the video in real time whatever the frame rate
            self._vid.write(cv2.resize(canvas, self._vid_size, interpolation=cv2.INTER_AREA))
            self._vid_next += 1 / 30.0
            if now - self._vid_next > 0.5:
                self._vid_next = now

    # ---- main loop
    def autopilot(self, t):
        """Scripted run for --sim --autopilot: sweep, calibrate, play."""
        lay = self.layout
        if not hasattr(self, "_ap"):
            self._ap = {"stage": 0, "t": t, "fire_at": None}
        ap = self._ap
        fire = False
        if self.mode == "aim":
            ph = t * 1.3
            self.worker.sim_aim = lay.play_point(0.5 + 0.38 * math.sin(ph), 0.5 + 0.36 * math.sin(1.7 * ph))
            if ap["stage"] == 0 and t - ap["t"] > 1.5:
                self.start_calibration()
                ap["stage"] = 1
            elif ap["stage"] == 1 and t - ap["t"] > 1.0:
                self.start_game()
                ap["stage"] = 2
        elif self.mode == "calibrate":
            c = self.cal
            if c["phase"] == "lens":
                ph = t * 2.0
                self.worker.sim_aim = lay.play_point(0.5 + 0.3 * math.sin(ph), 0.5 + 0.3 * math.sin(1.7 * ph))
            elif c["phase"] == "targets":
                tgt = lay.play_point(*self.cal_targets[c["i"]])
                if self.worker.sim_aim != tgt:
                    self.worker.sim_aim, ap["fire_at"] = tgt, t + 0.5
                elif ap["fire_at"] and t >= ap["fire_at"] and c["collect"] is None:
                    fire, ap["fire_at"] = True, t + 1.0
            else:
                ap["t"] = t
                if t - c["t0"] > 2.0:
                    fire = True
        elif self.mode == "game" and not self.game["over"]:
            tgt = self.game["target"][0]
            if self.worker.sim_aim != tgt:
                self.worker.sim_aim, ap["fire_at"] = tgt, t + 0.45
            elif ap["fire_at"] and t >= ap["fire_at"]:
                fire, ap["fire_at"] = True, t + 0.45
        return fire

    def run(self):
        a = self.a
        if a.headless:
            pass                                    # no window: automated tests only
        else:
            cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
            if a.windowed or a.size:
                cv2.resizeWindow(WIN, self.sw, self.sh)
            else:
                cv2.setWindowProperty(WIN, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)
            cv2.setMouseCallback(WIN, self.on_mouse)
        self.worker.start()
        if a.start == "game":
            self.start_game()
        elif a.start == "calibrate":
            self.start_calibration()
        while True:
            now = time.time()
            fired = False
            if a.sim:
                if a.autopilot:
                    fired = self.autopilot(now - self.t_start)
                else:
                    self.worker.sim_aim = self.mouse_xy
            canvas = self.base.copy()
            aim, res, seq = self.current_aim()
            if self.clicks:
                fired, self.clicks = True, 0
            gun_key = -1
            if self.gun is not None:
                while self.gun.events:
                    ev, name, _ = self.gun.events.popleft()
                    if ev != "down":
                        continue
                    if name == "trigger":
                        fired = True
                    else:                       # side buttons and stick click act as hotkeys
                        gun_key = ord({"b1": "c", "b2": "g", "b3": "d", "b4": "v", "stick": "a"}[name])
            self.frames += 1
            if a.headless:
                time.sleep(0.008)
                key = -1
            else:
                cv2.imshow(WIN, self.canvas if self.canvas is not None else canvas)
                key = cv2.waitKeyEx(1)
            k = key & 0xFF if key != -1 else gun_key
            if k == 32:
                fired = True
            if fired:
                self.trigger_flash = now

            if self.debug:
                self.draw_camera_inset(canvas, res)     # underneath everything else
            if self.mode == "calibrate":
                self.cal_update(canvas, res, seq, fired)
            elif self.mode == "game":
                self.game_update(canvas, aim, fired)
            else:
                if fired and aim is not None:
                    self.shots.append((int(aim[0]), int(aim[1])))
                    self.shots = self.shots[-25:]
                for i, (sx, sy) in enumerate(self.shots):
                    cv2.circle(canvas, (sx, sy), int(9 * self.s), C_SHOT, -1)
                    cv2.circle(canvas, (sx, sy), int(9 * self.s), (0, 0, 0), 1)
            self.draw_hud(canvas, aim, res)
            if aim is not None and not (self.mode == "calibrate" and self.cal["phase"] != "done"):
                self.draw_crosshair(canvas, aim, now - self.trigger_flash < 0.15)
            self.canvas = canvas
            self.last_seq = seq
            if a.capture_video:
                self.capture_frame(canvas, now)

            if k in (27, ord("q"), ord("Q")):
                break
            elif k in (ord("c"), ord("C")):
                self.start_calibration()
            elif k in (ord("g"), ord("G")):
                self.start_game()
            elif k in (ord("a"), ord("A")):
                self.aspect_i = (self.aspect_i + 1) % len(ASPECTS)
                self.layout.aspect = ASPECTS[self.aspect_i][1]
                self.rebuild()
                self.say("play area: %s" % ASPECTS[self.aspect_i][0])
            elif k in (ord("["), ord("]")):
                f = self.layout.border_frac + (0.005 if k == ord("]") else -0.005)
                self.layout.border_frac = min(0.12, max(0.01, f))
                self.rebuild()
            elif k in (ord("b"), ord("B")):
                names = list(BORDER_COLORS)
                self.layout.color = names[(names.index(self.layout.color) + 1) % len(names)]
                self.rebuild()
                self.say("border colour: %s" % self.layout.color)
            elif k in (ord("d"), ord("D")):
                self.debug = not self.debug
                self.worker.want_frame = self.debug
            elif k in (ord("v"), ord("V")):
                self.inset_i = (self.inset_i + 1) % len(self.INSET_SIZES)
                self.debug = True
                self.worker.want_frame = True
                self.say("camera view: %s" % ("small", "medium", "large")[self.inset_i])
            elif k in (ord("x"), ord("X")):
                self.tracker.corner_roll = (self.tracker.corner_roll + 2) % 4
                self.tracker.filter.reset()
                self.say("camera orientation flipped 180 (calibration will also detect this)")
            elif k in (ord("h"), ord("H")):
                self.hover = not self.hover
                self.say("hover-fire %s" % ("ON" if self.hover else "OFF"))
            elif k in (ord("r"), ord("R")):
                self.tracker.k1, self.tracker.corner_roll, self.tracker.corr = 0.0, 0, None
                self.tracker.aim_px = self.tracker.center.copy()
                self.say("calibration reset (not saved)")
            elif k in (ord("s"), ord("S")):
                p = os.path.join(HERE, "captures", "screenshot_%s.png" % time.strftime("%Y%m%d-%H%M%S"))
                os.makedirs(os.path.dirname(p), exist_ok=True)
                cv2.imwrite(p, canvas)
                self.say("saved " + p)
            elif k == 27:
                break
            if getattr(self, "exit_now", False):
                break
            if a.seconds and now - self.t_start > a.seconds:
                break
            if not a.headless:
                try:
                    if cv2.getWindowProperty(WIN, cv2.WND_PROP_VISIBLE) < 1:
                        break
                except cv2.error:
                    break
        if a.screenshot and self.canvas is not None:
            cv2.imwrite(a.screenshot, self.canvas)
        if a.save_frame and self.worker.frame is not None:
            cv2.imwrite(a.save_frame, self.worker.frame)
        if getattr(self, "_vid", None) is not None:
            self._vid.release()
            print("video saved: %s" % a.capture_video)
        self.worker.stop_flag = True
        self.worker.join(timeout=1.0)
        if self.worker.cap is not None:
            if getattr(self, "exposure_saved", None) is not None:
                restore_exposure(self.worker.cap, self.exposure_saved)
            self.worker.cap.release()
        if self.gun is not None:
            self.gun.stop()
        cv2.destroyAllWindows()
        dt = time.time() - self.t_start
        print("ran %.1fs, %d display frames (%.0f fps), camera %.0f fps" % (dt, self.frames, self.frames / dt, self.worker.fps))
        if self.mode == "game":
            g = self.game
            print("game: score %d hits %d shots %d escaped %d" % (g["score"], g["hits"], g["shots"], g["escaped"]))
        trk = self.tracker
        print("calibration: k1 %.3f aim_px (%.1f, %.1f) corner_roll %d fine correction %s"
              % (trk.k1, trk.aim_px[0], trk.aim_px[1], trk.corner_roll, "on" if trk.corr is not None else "off"))
        if self.mode != "aim" and getattr(self, "cal", None) and self.cal.get("result"):
            print("  " + self.cal["result"][3])


def main():
    ap = argparse.ArgumentParser(description="Polymega light gun PC demo")
    ap.add_argument("--sim", action="store_true", help="no gun: simulate the gun camera, mouse = aim")
    ap.add_argument("--autopilot", action="store_true", help="with --sim: scripted sweep, calibration and game")
    ap.add_argument("--sim-k1", type=float, default=0.25)
    ap.add_argument("--sim-roll", type=float, default=0.0, help="simulated camera roll in degrees (180 = upside down)")
    ap.add_argument("--sim-distance", type=float, default=1.5, help="simulated distance in screen widths")
    ap.add_argument("--windowed", action="store_true")
    ap.add_argument("--size", help="WxH window size (implies windowed)")
    ap.add_argument("--aspect", default="full", choices=[n for n, _ in ASPECTS])
    ap.add_argument("--border", type=float, default=0.035, help="border thickness as a fraction of the play area's short side")
    ap.add_argument("--border-color", default="white", choices=list(BORDER_COLORS),
                    help="white is the default; a pure colour (blue, green...) can lock better in a bright room")
    ap.add_argument("--quick-cal", action="store_true", help="calibrate with 5 targets instead of 9")
    ap.add_argument("--camera-name", default="CamE")
    ap.add_argument("--camera-index", type=int)
    ap.add_argument("--rotate", type=int, choices=[0, 90, 180, 270])
    ap.add_argument("--no-serial", action="store_true")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--debug", action="store_true", help="start with the camera view on")
    ap.add_argument("--view-size", choices=["small", "medium", "large"], default="medium", help="camera view size")
    ap.add_argument("--hover", action="store_true", help="game: resting the crosshair on a target also shoots it")
    ap.add_argument("--start", choices=["aim", "calibrate", "game"], default="aim")
    ap.add_argument("--then-game", action="store_true", help="start the target game when calibration finishes")
    ap.add_argument("--exit-after-cal", action="store_true", help="quit when calibration has been saved (used by gundriver.py --calibrate)")
    ap.add_argument("--game-seconds", type=float, default=30)
    ap.add_argument("--log", help="CSV file for per-frame tracking data")
    ap.add_argument("--record", help="save the raw camera video here (.avi, MJPG) for offline tuning; shows the room, keep private")
    ap.add_argument("--capture-video", help="record what the demo shows to this .mp4 file (the camera view shows the room: turn it off with D if that matters)")
    ap.add_argument("--capture-scale", type=float, default=0.5, help="size of the recorded video relative to the screen")
    ap.add_argument("--exposure", type=float, help="set the gun camera's exposure by hand (experimental, see README)")
    ap.add_argument("--seconds", type=float, help="quit after this many seconds")
    ap.add_argument("--headless", action="store_true", help="no window (automated tests; use with --sim --autopilot --seconds)")
    ap.add_argument("--screenshot", help="save the last displayed frame here on exit")
    ap.add_argument("--save-frame", help="save the last camera frame here on exit (needs --debug)")
    a = ap.parse_args()
    App(a).run()


if __name__ == "__main__":
    main()
