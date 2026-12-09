"""Calibration file: lens k1, aim pixel, camera rotation, fine correction.
Old files are kept in backups/."""
import json
import os
import shutil
import time

import numpy as np

DEFAULT = {"k1": 0.0, "aim_px": None, "rotate": 0, "corner_roll": 0, "cam_size": [640, 480],
           "corr": None, "note": ""}


def fit_correction(pred, target, inner_rect, min_points=6):
    """Least-squares affine map that moves the tracker's answers (`pred`, screen px) onto the
    calibration targets (`target`).  Works in border-normalised coordinates (0..1 across the
    border's inner edge) so the result still applies after the play area or resolution changes.

    Two models are tried: affine (2x3) and, with 9 or more points, second order (2x6), which can
    also follow a curved monitor.  Each is scored by leave-one-out testing, i.e. by how well it
    predicts a target it was not fitted to, so a model that merely memorises the points loses.

    Returns (matrix as nested list or None, corrected errors in px).  None when there are too few
    points, when the correction would stretch or shift the picture implausibly, or when it does
    not clearly beat the uncorrected result."""
    pred, target = np.asarray(pred, dtype=float), np.asarray(target, dtype=float)
    err0 = np.linalg.norm(pred - target, axis=1)
    if inner_rect is None or len(pred) < min_points:
        return None, err0
    x0, y0, x1, y1 = inner_rect
    size = np.array([x1 - x0, y1 - y0], dtype=float)
    org = np.array([x0, y0], dtype=float)
    uv = (pred - org) / size
    T = (target - org) / size

    def solve(Pm, Tm):
        return np.linalg.lstsq(Pm, Tm, rcond=None)[0].T

    best = (0.85 * err0.mean(), None, err0)                       # a model has to beat this
    for n in (3, 6):
        if n == 6 and len(pred) < 9:
            continue
        if n == 3:
            P = np.column_stack([uv, np.ones(len(uv))])
        else:
            P = np.column_stack([uv, np.ones(len(uv)), uv[:, 0] ** 2, uv[:, 0] * uv[:, 1], uv[:, 1] ** 2])
        A = solve(P, T)
        if np.abs(A[:, :2] - np.eye(2)).max() > 0.35 or np.abs(A[:, 2]).max() > 0.15 \
                or (n == 6 and np.abs(A[:, 3:]).max() > 0.35):
            continue
        loo = []
        for i in range(len(P)):
            keep = np.arange(len(P)) != i
            fit_i = solve(P[keep], T[keep])
            loo.append(np.linalg.norm((fit_i @ P[i] - T[i]) * size))
        score = float(np.mean(loo)) * (1.0 if n == 3 else 1.15)   # prefer the simpler model when close
        if score < best[0]:
            best = (score, A.tolist(), np.linalg.norm((P @ A.T - T) * size, axis=1))
    return best[1], best[2]


def load(path):
    cal = dict(DEFAULT)
    try:
        with open(path) as f:
            cal.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cal


def save(path, cal):
    if os.path.exists(path):
        bdir = os.path.join(os.path.dirname(os.path.abspath(path)), "backups")
        os.makedirs(bdir, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(os.path.getmtime(path)))
        shutil.copy2(path, os.path.join(bdir, "calibration-%s.json" % stamp))
    cal = dict(cal)
    cal["saved"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(path, "w") as f:
        json.dump(cal, f, indent=2)
