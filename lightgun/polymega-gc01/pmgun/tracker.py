"""Border tracker: find the white border quadrilateral in a gun-camera frame and
turn it into a screen coordinate for the point the gun is aimed at.

Pipeline (all original code, standard computer-vision steps):
  1. "whiteness" image  = min(B, G, R) per pixel  (saturated colours score low)
  2. threshold, find contours with holes (cv2.RETR_CCOMP)
  3. the border is a bright ring, so look for a large, convex, 4-cornered HOLE
     whose parent blob is not much bigger than the hole (a thin ring)
  4. undo lens distortion on the hole's edge points (1-parameter radial model),
     fit a straight line to each of the 4 sides, intersect -> 4 corners
  5. homography camera -> screen from those corners and the known on-screen
     rectangle of the border's inner edge
  6. push the calibrated "aim pixel" (where the barrel points in the camera
     image, near the centre) through the homography -> screen x, y
"""
import math

import cv2
import numpy as np


class OneEuro:
    """One-euro low-pass filter for a 2-D point (cuts jitter, keeps fast moves)."""

    def __init__(self, min_cutoff=1.5, beta=0.02, d_cutoff=1.0):
        self.min_cutoff, self.beta, self.d_cutoff = min_cutoff, beta, d_cutoff
        self.x = None
        self.dx = np.zeros(2)
        self.t = None

    @staticmethod
    def _alpha(cutoff, dt):
        tau = 1.0 / (2 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def reset(self):
        self.x = None

    def __call__(self, p, t):
        p = np.asarray(p, dtype=float)
        if self.x is None or self.t is None or t - self.t > 0.25 or t <= self.t:
            self.x, self.dx, self.t = p, np.zeros(2), t
            return p
        dt = t - self.t
        dx = (p - self.x) / dt
        ad = self._alpha(self.d_cutoff, dt)
        self.dx = ad * dx + (1 - ad) * self.dx
        cutoff = self.min_cutoff + self.beta * float(np.linalg.norm(self.dx))
        a = self._alpha(cutoff, dt)
        self.x = a * p + (1 - a) * self.x
        self.t = t
        return self.x


def order_corners(pts):
    """Order 4 points clockwise (image coords, y down) starting at the top-left,
    assuming the camera is rolled less than 45 degrees."""
    pts = np.asarray(pts, dtype=float).reshape(4, 2)
    c = pts.mean(axis=0)
    ang = np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0])
    pts = pts[np.argsort(ang)]                 # clockwise on screen (y down)
    best, best_dot = 0, -2.0
    for i in range(4):                         # the top edge is the one pointing most to +x
        e = pts[(i + 1) % 4] - pts[i]
        d = e[0] / (np.linalg.norm(e) + 1e-9)
        if d > best_dot:
            best, best_dot = i, d
    return np.roll(pts, -best, axis=0)


def _line_intersection(l1, l2):
    (p1, d1), (p2, d2) = l1, l2
    a = np.array([[d1[0], -d2[0]], [d1[1], -d2[1]]])
    det = np.linalg.det(a)
    if abs(det) < 1e-9:
        return None
    t = np.linalg.solve(a, p2 - p1)[0]
    return p1 + t * d1


def correction_terms(u, v, n):
    """Feature vector of the fine correction: n=3 affine, n=6 second order."""
    if n == 3:
        return np.array([u, v, 1.0])
    return np.array([u, v, 1.0, u * u, u * v, v * v])


class TrackResult:
    __slots__ = ("found", "corners", "H", "screen_xy", "raw_xy", "threshold", "hole_area", "edge_pts",
                 "mode", "near_edge", "corners_kind", "glow")

    def __init__(self):
        self.found = False
        self.corners = None      # 4x2, undistorted camera px, TL TR BR BL
        self.H = None            # camera(undistorted) -> screen
        self.screen_xy = None    # smoothed aim point on screen (px)
        self.raw_xy = None       # unsmoothed
        self.threshold = None
        self.hole_area = 0.0
        self.edge_pts = None     # (side point arrays) kept for lens calibration
        self.mode = None         # "hole" = border's inner edge, "outer" = fallback on its outer edge
        self.near_edge = False   # border within a few pixels of the camera frame edge: less reliable
        self.corners_kind = None # "inner" or "outer": which edge of the border `corners` describes
        self.glow = False        # border looks over-exposed (thicker than it should be)


class BorderTracker:
    def __init__(self, cam_size=(640, 480), k1=0.0, aim_px=None, rotate=0, corner_roll=0, min_area_frac=0.015):
        self.cam_w, self.cam_h = cam_size
        self.rotate = rotate            # 0/90/180/270: rotate frames before tracking
        self.corner_roll = int(corner_roll) % 4
        self.k1 = float(k1)
        self.set_cam_size(cam_size)
        self.aim_px = np.array(aim_px if aim_px is not None else self.center, dtype=float)
        self.min_area_frac = min_area_frac
        self.screen_quad = None         # 4x2 screen px of the border's inner edge, TL TR BR BL
        self.outer_quad = None          # same for the border's outer edge (fallback)
        self.inner_rect = None
        self.corr = None                # optional 2x3 affine correction in border-normalised coordinates
        self.subpixel = True
        self.allow_outer = True
        self.border_color = "white"     # white, blue, green, red, magenta, cyan, yellow
        self.legacy_thresholds = False  # True = build 0.4.0's threshold order (for comparisons only)
        self.edge_margin = 14.0         # px: closer than this to the frame edge counts as "near edge"
        self.last_threshold = None
        self.filter = OneEuro()

    def set_cam_size(self, cam_size):
        self.cam_w, self.cam_h = cam_size
        self.center = np.array([self.cam_w / 2.0, self.cam_h / 2.0])
        self.rn = math.hypot(self.cam_w, self.cam_h) / 2.0

    def set_screen_quad(self, x0, y0, x1, y1, outer=None):
        """Screen rectangle of the border's inner edge; `outer` = (x0, y0, x1, y1) of its outer edge."""
        self.inner_rect = (float(x0), float(y0), float(x1), float(y1))
        self.screen_quad = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], dtype=np.float32)
        if outer is not None:
            a, b, c, d = outer
            self.outer_quad = np.array([[a, b], [c, b], [c, d], [a, d]], dtype=np.float32)
        else:
            self.outer_quad = None

    # ---- lens model: x_u = c + (x_d - c) * (1 + k1 * r_d^2), r normalised by half diagonal
    def undistort(self, pts, k1=None):
        k1 = self.k1 if k1 is None else k1
        pts = np.asarray(pts, dtype=float)
        if k1 == 0.0:
            return pts
        d = pts - self.center
        r2 = (d * d).sum(axis=-1, keepdims=True) / (self.rn * self.rn)
        return self.center + d * (1.0 + k1 * r2)

    def prepare(self, frame):
        if self.rotate == 90:
            frame = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
        elif self.rotate == 180:
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        elif self.rotate == 270:
            frame = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
        h, w = frame.shape[:2]
        if (w, h) != (self.cam_w, self.cam_h):
            self.set_cam_size((w, h))
        return frame

    # ---- detection
    def score_image(self, frame):
        """8-bit image that is bright only where the frame shows the border colour.
        white: min(B,G,R).  A pure colour: that channel minus the strongest other one, so
        white or grey picture content scores zero and cannot merge with a coloured border."""
        if frame.ndim == 2:
            return frame
        b, g, r = cv2.split(frame)
        c = self.border_color
        if c == "blue":
            return cv2.subtract(b, cv2.max(g, r))
        if c == "green":
            return cv2.subtract(g, cv2.max(b, r))
        if c == "red":
            return cv2.subtract(r, cv2.max(b, g))
        if c == "magenta":
            return cv2.subtract(cv2.min(b, r), g)
        if c == "cyan":
            return cv2.subtract(cv2.min(b, g), r)
        if c == "yellow":
            return cv2.subtract(cv2.min(g, r), b)
        return cv2.min(cv2.min(b, g), r)

    def _candidates(self, mask):
        """Quad-like bright blobs (outer edges) and quad-like holes (inner edges) in a mask.
        Returns (holes, outers), each a list of (area, points, 4 approx corners), largest first."""
        contours, hier = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
        if hier is None:
            return [], []
        hier = hier[0]
        min_area = self.min_area_frac * self.cam_w * self.cam_h
        holes, outers = [], []
        for i, c in enumerate(contours):
            if len(c) < 40:
                continue
            parent = hier[i][3]
            is_hole = parent >= 0
            area = cv2.contourArea(c)
            if area < min_area:
                continue
            hull = cv2.convexHull(c)
            harea = cv2.contourArea(hull)
            if harea <= 0:
                continue
            if is_hole:
                if area / harea < 0.85:
                    continue
                parea = cv2.contourArea(contours[parent])
                if parea <= 0 or area / parea < 0.30:      # ring must be reasonably thin
                    continue
                src = c
            else:
                if area / harea < 0.80:
                    continue
                # A blob cut off by the edge of the camera picture is a border that is partly out
                # of view (or something else entirely): its outline is not the border's outline.
                x, y, w, h = cv2.boundingRect(c)
                if x <= 1 or y <= 1 or x + w >= self.cam_w - 1 or y + h >= self.cam_h - 1:
                    continue
                area = harea                                # outer edge: dents from the room do not matter
            peri = cv2.arcLength(hull, True)
            approx = None
            for eps in (0.02, 0.035, 0.05, 0.08):
                a = cv2.approxPolyDP(hull, eps * peri, True)
                if len(a) == 4:
                    approx = a.reshape(4, 2).astype(float)
                    break
            if approx is None:
                continue
            pts = c.reshape(-1, 2).astype(float)
            (holes if is_hole else outers).append((area, pts, order_corners(approx)))
        holes.sort(key=lambda x: -x[0])
        outers.sort(key=lambda x: -x[0])
        return holes[:3], outers[:3]

    def _side_points(self, pts, corners):
        """Split hole-edge points into the 4 sides (corner zones excluded)."""
        sides = []
        for k in range(4):
            a, b = corners[k], corners[(k + 1) % 4]
            d = b - a
            length = float(np.linalg.norm(d))
            if length < 8:
                return None
            u = d / length
            rel = pts - a
            t = rel @ u
            perp = np.abs(rel @ np.array([-u[1], u[0]]))
            sel = (t > 0.12 * length) & (t < 0.88 * length) & (perp < max(5.0, 0.08 * length))
            if int(sel.sum()) < 8:
                return None
            sides.append(pts[sel])
        return sides

    def _refine_sides(self, gray, sides, corners, outer=False):
        """Move each edge point to the sub-pixel position of the steepest brightness step
        across the edge.  That position does not depend on the threshold that happened to
        find the border, which removes most frame-to-frame jitter."""
        centre = corners.mean(axis=0)
        ts = np.arange(-4.0, 4.01, 0.5, dtype=np.float32)
        out = []
        worst = 1.0
        for k, pts in enumerate(sides):
            a, b = corners[k], corners[(k + 1) % 4]
            u = (b - a) / (np.linalg.norm(b - a) + 1e-9)
            n = np.array([-u[1], u[0]])
            if (0.5 * (a + b) - centre) @ n < 0:
                n = -n                                    # n points away from the quad centre
            if len(pts) > 64:
                pts = pts[np.linspace(0, len(pts) - 1, 64).astype(int)]
            mx = (pts[:, 0:1] + ts[None, :] * n[0]).astype(np.float32)
            my = (pts[:, 1:2] + ts[None, :] * n[1]).astype(np.float32)
            prof = cv2.remap(gray, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            g = np.diff(prof, axis=1)                     # brightness step going outward
            if outer:
                g = -g                                    # outer edge: bright -> dark going outward
            i = np.argmax(g, axis=1)
            rows = np.arange(len(pts))
            gm = g[rows, i]
            ok = (i > 0) & (i < g.shape[1] - 1) & (gm > 6.0)
            ii = np.clip(i, 1, g.shape[1] - 2)
            gl, gr = g[rows, ii - 1], g[rows, ii + 1]
            den = gl - 2 * gm + gr
            off = 0.5 * (gl - gr) / np.where(np.abs(den) > 1e-6, den, np.inf)
            t_edge = ts[ii] + 0.25 + 0.5 * np.clip(off, -1, 1)
            new = pts + t_edge[:, None] * n[None, :]
            worst = min(worst, float(ok.mean()))       # a real border edge is a crisp step on EVERY side
            if int(ok.sum()) < 8:
                out.append(pts)                           # keep the pixel-level points for this side
            else:
                out.append(new[ok])
        return out, worst

    def _is_frame(self, v, thr, sides, corners, thick, hole=False):
        """Is this edge really one edge of a FRAME of the expected thickness?
        Outer edge (hole=False): there must be a bright band just inside it and something
        darker beyond the band on a fair part of its length, so a bright filled shape (a white
        wall in the game picture, a window in the room) is not taken for the border.
        Inner edge (hole=True): a bright band just outside it and darkness beyond the band on
        every side, so a dark area that is merely surrounded by bright things is not taken
        for the inside of the border."""
        centre = corners.mean(axis=0)
        h, w = v.shape[:2]
        band_ok = dark_in = total = 0
        worst_side = 1.0
        for k, pts in enumerate(sides):
            a, b = corners[k], corners[(k + 1) % 4]
            u = (b - a) / (np.linalg.norm(b - a) + 1e-9)
            n = np.array([-u[1], u[0]])
            if ((0.5 * (a + b) - centre) @ n > 0) != hole:
                n = -n                                    # n points across the band: inward for an outer edge
            if len(pts) > 24:
                pts = pts[np.linspace(0, len(pts) - 1, 24).astype(int)]
            pb = np.rint(pts + n * (0.5 * thick)).astype(int)
            pi = np.rint(pts + n * (1.7 * thick + 1.0)).astype(int)
            for p in (pb, pi):
                np.clip(p[:, 0], 0, w - 1, out=p[:, 0])
                np.clip(p[:, 1], 0, h - 1, out=p[:, 1])
            band = v[pb[:, 1], pb[:, 0]].astype(np.float32)
            inside = v[pi[:, 1], pi[:, 0]].astype(np.float32)
            band_ok += int((band >= 0.7 * thr).sum())
            dark = int((inside < 0.6 * band).sum())
            dark_in += dark
            worst_side = min(worst_side, dark / max(1, len(pts)))
            total += len(pts)
        if total == 0 or band_ok < 0.8 * total:
            return False
        return worst_side >= 0.3 if hole else dark_in >= 0.25 * total

    def _near_frame_edge(self, sides):
        m = self.edge_margin
        for s in sides:
            if s[:, 0].min() < m or s[:, 1].min() < m or s[:, 0].max() > self.cam_w - 1 - m \
                    or s[:, 1].max() > self.cam_h - 1 - m:
                return True
        return False

    def _fit_corners(self, sides, k1=None):
        lines = []
        for s in sides:
            u = self.undistort(s, k1).astype(np.float32)
            vx, vy, x0, y0 = cv2.fitLine(u, cv2.DIST_HUBER, 0, 0.01, 0.01).ravel()
            lines.append((np.array([x0, y0], dtype=float), np.array([vx, vy], dtype=float)))
        corners = []
        for k in range(4):
            p = _line_intersection(lines[k - 1], lines[k])
            if p is None:
                return None
            corners.append(p)
        return np.array(corners)

    def _fit(self, gray, cand, outer):
        """Candidate -> (corners_undistorted, refined sides, near_frame_edge, sharp_fraction)."""
        area, pts, approx = cand
        sides = self._side_points(pts, approx)
        if sides is None:
            return None
        near = self._near_frame_edge(sides)
        sharp = 1.0
        if self.subpixel and gray is not None:
            sides, sharp = self._refine_sides(gray, sides, approx, outer)
        corners = self._fit_corners(sides)
        if corners is None:
            return None
        corners = order_corners(corners)
        if not cv2.isContourConvex(corners.astype(np.float32).reshape(-1, 1, 2)):
            return None
        return corners, sides, near, sharp

    @staticmethod
    def _inside(inner, outer):
        poly = np.asarray(outer, dtype=np.float32).reshape(-1, 1, 2)
        return all(cv2.pointPolygonTest(poly, (float(x), float(y)), False) >= 0 for x, y in inner)

    def _aspect_ok(self, corners, quad):
        """Does this camera quad have roughly the shape of the given screen rectangle?"""
        c = np.roll(corners, -self.corner_roll, axis=0)
        w = np.linalg.norm(c[1] - c[0]) + np.linalg.norm(c[2] - c[3])
        h = np.linalg.norm(c[2] - c[1]) + np.linalg.norm(c[3] - c[0])
        expect = (quad[1][0] - quad[0][0]) / max(1e-6, (quad[3][1] - quad[0][1]))
        return h > 1e-6 and 0.55 <= (w / h) / expect <= 1.8

    def find_quad(self, frame, now=None):
        """Locate the border.  Returns a dict or None:
             mode   "both"  outer and inner edge found and they agree (best)
                    "outer" outer edge only: bright picture has merged with the inner edge
                    "hole"  inner edge only (no usable outer edge)
             inner / outer   4x2 undistorted corners (or None)
        `frame` must already be through prepare()."""
        v = self.score_image(frame)
        v = cv2.GaussianBlur(v, (3, 3), 0)
        gray = v.astype(np.float32) if self.subpixel else None
        otsu, _ = cv2.threshold(v, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        tried = []
        # High thresholds first: on an over-exposed border they hug the true edge, while a low
        # one (Otsu can pick one when the picture is busy) lands out in the glow around it.
        order = (otsu, 200, 150, 110, 80, 55) if self.legacy_thresholds else (225, 190, otsu, 150, 110, 80, 55)
        floor = 40
        if self.border_color != "white" and not self.legacy_thresholds and frame.ndim == 3:
            # A coloured border's score is "its channel minus the strongest other one".  A real camera
            # that over-exposes washes the colour out, so the score can peak far below 255: add
            # thresholds measured against this frame's own brightest scores, and let them go lower
            # than for white (grey and white picture content scores about zero here anyway).
            peak = float(np.percentile(v, 99.7))
            if peak >= 30:
                order = order + (0.7 * peak, 0.45 * peak)
                floor = 22
        for t in (self.last_threshold,) + order:
            if t is None:
                continue
            t = int(max(floor, min(250, t)))
            if any(abs(t - x) < 8 for x in tried):
                continue
            tried.append(t)
            holes, outers = self._candidates((v >= t).astype(np.uint8))
            hole_fits = [(h, self._fit(gray, h, False)) for h in holes]
            hole_fits = [(h, f) for h, f in hole_fits if f is not None]
            best = None
            if self.allow_outer and self.outer_quad is not None:
                for o in outers:
                    fo = self._fit(gray, o, True)
                    if fo is None or fo[3] < 0.5 or not self._aspect_ok(fo[0], self.outer_quad):
                        continue            # not a crisp, screen-shaped bright rectangle
                    # where the inner edge should be if this really is our border
                    Hi = np.linalg.inv(self.homography_for(fo[0], quad=self.outer_quad))
                    pred = cv2.perspectiveTransform(self.screen_quad.reshape(-1, 1, 2).astype(np.float64), Hi).reshape(4, 2)
                    tol = max(3.0, 0.035 * math.sqrt(o[0]))
                    # border thickness as the camera sees it (corner-to-corner, so about 1.4 x)
                    loose = max(tol, float(np.linalg.norm(pred - fo[0], axis=1).mean()))
                    match = near_match = None
                    for h, fh in hole_fits:
                        d = np.linalg.norm(pred[:, None, :] - fh[0][None, :, :], axis=2).min(axis=1)
                        if d.max() <= tol:
                            match = (h, fh)
                            break
                        if near_match is None and d.max() <= 2.5 * loose and fh[3] >= 0.6 \
                                and self._aspect_ok(fh[0], self.screen_quad) and self._inside(fh[0], fo[0]):
                            near_match = (h, fh)
                    glow = False
                    if match is None and near_match is not None:
                        # The border looks thicker than it should: an over-exposed border glows,
                        # which pushes its outer edge out and its inner edge in.  Using both edges
                        # and averaging cancels that, where either edge alone would be biased.
                        match, glow = near_match, True
                    if match is not None:
                        h, fh = match
                        best = {"mode": "both", "inner": fh[0], "outer": fo[0], "area": h[0],
                                "sides": fh[1], "near": fo[2] or fh[2], "glow": glow}
                        break
                    if best is None and self._is_frame(v, t, fo[1], fo[0], loose / 1.414):
                        best = {"mode": "outer", "inner": None, "outer": fo[0], "area": o[0],
                                "sides": None, "near": fo[2]}
            hole_fits = [(h, f) for h, f in hole_fits if f[3] >= 0.5]
            if best is None and hole_fits and t < 150 and self.outer_quad is not None:
                # A lock this dim is only trusted if it looks like a frame all the way round.
                scale = math.sqrt(max(hole_fits[0][0][0], 1.0) / max(1.0, float(
                    (self.inner_rect[2] - self.inner_rect[0]) * (self.inner_rect[3] - self.inner_rect[1]))))
                thick = (self.inner_rect[0] - float(self.outer_quad[0][0])) * scale
                hole_fits = [(h, f) for h, f in hole_fits if self._is_frame(v, t, f[1], f[0], max(1.5, thick), hole=True)]
            if best is None and hole_fits:
                h, fh = hole_fits[0]
                best = {"mode": "hole", "inner": fh[0], "outer": None, "area": h[0], "sides": fh[1], "near": fh[2]}
            if best is not None:
                best["thr"] = t
                self.last_threshold = t
                return best
        self.last_threshold = None
        return None

    def apply_correction(self, xy):
        """Calibration's fine correction, defined in border-normalised coordinates so it
        survives a change of play area or resolution.  `corr` is 2x3 (affine) or 2x6
        (second order, which can also follow a curved monitor)."""
        if self.corr is None or self.inner_rect is None:
            return xy
        x0, y0, x1, y1 = self.inner_rect
        u = (xy[0] - x0) / (x1 - x0)
        v = (xy[1] - y0) / (y1 - y0)
        c = np.asarray(self.corr, dtype=float)
        uu, vv = c @ correction_terms(u, v, c.shape[1])
        return np.array([x0 + uu * (x1 - x0), y0 + vv * (y1 - y0)])

    def track(self, frame, t=None, smooth=True):
        """Full step: frame -> TrackResult with the screen coordinate of the aim point."""
        res = TrackResult()
        frame = self.prepare(frame)
        q = self.find_quad(frame, t) if self.screen_quad is not None else None
        if q is None:
            self.filter.reset()
            return res
        aim = np.array([self.aim_px[0], self.aim_px[1], 1.0])
        pts = []
        for corners, quad in ((q["inner"], self.screen_quad), (q["outer"], self.outer_quad)):
            if corners is None:
                continue
            H = self.homography_for(corners, quad=quad)
            p = H @ aim
            if abs(p[2]) < 1e-9:
                continue
            pts.append(p[:2] / p[2])
            if res.H is None:
                res.H, res.corners = H, corners
                res.corners_kind = "inner" if corners is q["inner"] else "outer"
        if not pts:
            return res
        raw = self.apply_correction(np.mean(pts, axis=0))    # inner and outer estimates averaged
        res.found = True
        res.threshold, res.hole_area, res.edge_pts = q["thr"], q["area"], q["sides"]
        res.mode, res.near_edge, res.glow = q["mode"], q["near"], bool(q.get("glow"))
        res.raw_xy = raw
        res.screen_xy = self.filter(raw, t) if (smooth and t is not None) else raw
        return res

    def homography_for(self, corners, roll=None, quad=None):
        """Camera -> screen homography.  `corner_roll` (0..3) says which detected corner is
        the screen's top-left: 0 = camera upright, 2 = camera mounted upside down, 1/3 = sideways."""
        roll = self.corner_roll if roll is None else roll
        c = np.roll(np.asarray(corners, dtype=np.float32), -roll, axis=0)
        return cv2.getPerspectiveTransform(c, self.screen_quad if quad is None else quad)

    def camera_point_for(self, H, screen_xy):
        """Inverse map: which (undistorted) camera pixel looks at screen_xy.  Used by calibration."""
        p = np.linalg.inv(H) @ np.array([screen_xy[0], screen_xy[1], 1.0])
        return p[:2] / p[2]

    # ---- lens calibration (plumb-line): pick k1 that makes the border sides straightest
    def estimate_k1(self, side_sets, lo=-0.3, hi=1.2):
        """side_sets: list of [4 arrays of distorted edge points].  Returns (k1, rms_before, rms_after)."""
        def cost(k1):
            tot, n = 0.0, 0
            for sides in side_sets:
                for s in sides:
                    u = self.undistort(s, k1)
                    c = u.mean(axis=0)
                    _, sv, _ = np.linalg.svd(u - c, full_matrices=False)
                    length = sv[0] / math.sqrt(len(u)) * math.sqrt(12.0) + 1e-9   # ~ side length
                    tot += (sv[1] / math.sqrt(len(u)) / length) ** 2
                    n += 1
            return math.sqrt(tot / max(n, 1))

        if not side_sets:
            return self.k1, 0.0, 0.0
        base = cost(0.0)
        ks = np.linspace(lo, hi, 61)
        costs = [cost(k) for k in ks]
        i = int(np.argmin(costs))
        a, b = ks[max(i - 1, 0)], ks[min(i + 1, len(ks) - 1)]
        for _ in range(30):                     # golden-section refine
            m1 = b - 0.618 * (b - a)
            m2 = a + 0.618 * (b - a)
            if cost(m1) < cost(m2):
                b = m2
            else:
                a = m1
        k = 0.5 * (a + b)
        return float(k), base, cost(k)
