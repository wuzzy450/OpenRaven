#!/usr/bin/env python3
"""Pretend to be the gun: write Open Raven's gun feed without a gun (for testing the game side).

    feed_test.py FEEDFILE [seconds] [--player N] [--fire]

The aim moves in a slow figure of eight over the picture. With --fire the trigger is pulled
for 0.2 s every 2 s, and the start button is pressed once after 3 s (joins player 1).
Uses only the standard library and pmgun/feedout.py, so it runs without numpy/OpenCV.
"""
import argparse
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pmgun.feedout import FeedOutput  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("feed")
ap.add_argument("seconds", nargs="?", type=float, default=60)
ap.add_argument("--player", type=int, default=1)
ap.add_argument("--fire", action="store_true")
a = ap.parse_args()

out = FeedOutput(a.feed, lambda: (0, 0, 1000, 1000), a.player)
print("feed_test: writing %s as player %d for %.0f s" % (a.feed, a.player, a.seconds), flush=True)
t0 = time.time()
started = False
try:
    while time.time() - t0 < a.seconds:
        t = time.time() - t0
        out.move(500 + 380 * math.sin(t * 0.8), 500 + 300 * math.sin(t * 1.6))
        if a.fire:
            if not started and t > 3:
                out.key("enter", True); time.sleep(0.15); out.key("enter", False)
                started = True
            out.button("left", (t % 2.0) < 0.2)
        time.sleep(0.02)
finally:
    out.close()
    print("feed_test: done", flush=True)
