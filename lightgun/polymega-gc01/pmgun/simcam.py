"""Synthetic gun camera, for testing the tracker without the gun (and on any OS).

Models a pinhole camera in front of a flat screen, aimed at a chosen screen
point, with roll, off-axis position and the same 1-parameter radial lens
distortion model the tracker uses.  By construction the camera's principal
point looks exactly at `aim`, which gives ground truth for accuracy tests.
"""
import math

import cv2
import numpy as np


class SimCamera:
    def __init__(self, cam_size=(640, 480), hfov_deg=75.0, k1=0.25, noise=3.0, scale=0.5,
                 k2=0.0, bloom=0.0, vignette=0.0, gain=1.0, crosstalk=0.0):
        self.crosstalk = crosstalk  # how much each colour channel leaks into the others (real sensors do)
        self.w, self.h = cam_size
        self.f = (self.w / 2.0) / math.tan(math.radians(hfov_deg) / 2.0)
        self.k1 = k1
        self.k2 = k2                # extra r^4 lens term the tracker does NOT model (realism test)
        self.bloom = bloom          # glow around bright areas, like an over-exposed screen
        self.vignette = vignette    # darkening toward the frame corners (0..1)
        self.gain = gain
        self.noise = noise
        self.scale = scale          # screen image is sampled from a downscaled copy for speed
        self.center = np.array([self.w / 2.0, self.h / 2.0])
        self.rn = math.hypot(self.w, self.h) / 2.0
        ys, xs = np.mgrid[0:self.h, 0:self.w].astype(np.float64)
        d = np.stack([xs - self.center[0], ys - self.center[1]], axis=-1)
        r2 = (d * d).sum(axis=-1, keepdims=True) / (self.rn * self.rn)
        self._und = self.center + d * (1.0 + self.k1 * r2 + self.k2 * r2 * r2)   # undistorted coords of every sensor pixel
        self._vig = (1.0 - self.vignette * np.clip(r2, 0, 1)).astype(np.float32)
        self.rng = np.random.default_rng(1)

    def homography(self, screen_wh, aim, distance, roll_deg=0.0, offset=(0.0, 0.0)):
        """Screen px -> undistorted camera px.  `distance` and `offset` are in screen-widths:
        the camera sits at (screen centre + offset) and `distance` in front of the screen."""
        sw, sh = screen_wh
        cam = np.array([sw / 2.0 + offset[0] * sw, sh / 2.0 + offset[1] * sw, -distance * sw])
        target = np.array([aim[0], aim[1], 0.0])
        z = target - cam
        z /= np.linalg.norm(z)
        up = np.array([0.0, 1.0, 0.0])           # screen y is down, camera y is down
        x = np.cross(up, z)
        x /= np.linalg.norm(x)
        y = np.cross(z, x)
        r = math.radians(roll_deg)
        xr = math.cos(r) * x + math.sin(r) * y
        yr = -math.sin(r) * x + math.cos(r) * y
        R = np.stack([xr, yr, z])                # world -> camera
        t = -R @ cam
        K = np.array([[self.f, 0, self.center[0]], [0, self.f, self.center[1]], [0, 0, 1.0]])
        return K @ np.column_stack([R[:, 0], R[:, 1], t])

    def render(self, screen_img, aim, distance=1.2, roll_deg=0.0, offset=(0.0, 0.0), ambient=12):
        sh, sw = screen_img.shape[:2]
        H = self.homography((sw, sh), aim, distance, roll_deg, offset)
        Hi = np.linalg.inv(H)
        pts = self._und.reshape(-1, 2)
        ph = np.column_stack([pts, np.ones(len(pts))]) @ Hi.T
        sx = (ph[:, 0] / ph[:, 2]).reshape(self.h, self.w)
        sy = (ph[:, 1] / ph[:, 2]).reshape(self.h, self.w)
        behind = (ph[:, 2].reshape(self.h, self.w) * np.sign(Hi[2, 2] if Hi[2, 2] != 0 else 1)) <= 0
        if self.scale == 1.0:
            small = screen_img
        elif getattr(self, "_src", None) is screen_img:
            small = self._small                    # same (static) screen as last time
        else:
            small = cv2.resize(screen_img, None, fx=self.scale, fy=self.scale, interpolation=cv2.INTER_AREA)
            self._src, self._small = screen_img, small
        mx = (sx * self.scale).astype(np.float32)
        my = (sy * self.scale).astype(np.float32)
        mx[behind] = -10
        out = cv2.remap(small, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                        borderValue=(ambient, ambient, ambient))
        out = cv2.GaussianBlur(out, (3, 3), 0)
        if self.bloom or self.vignette or self.gain != 1.0 or self.noise or self.crosstalk:
            f = out.astype(np.float32)
            if self.crosstalk:
                f = f * (1.0 - 2 * self.crosstalk) + f.sum(axis=2, keepdims=True) * self.crosstalk
            f *= self.gain
            if self.bloom:
                f += self.bloom * cv2.GaussianBlur(f, (0, 0), 5.0)
            if self.vignette:
                f *= self._vig
            if self.noise:
                f += self.rng.normal(0, self.noise, f.shape).astype(np.float32)
            out = np.clip(f, 0, 255).astype(np.uint8)
        return out
