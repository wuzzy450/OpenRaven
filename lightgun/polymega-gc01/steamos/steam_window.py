#!/usr/bin/env python3
"""Show the gun's calibration screen in Steam Gaming Mode.

Gamescope only shows windows that carry STEAM_GAME = the running app's id. A program started
from a non-Steam shortcut does not get it by itself, so this labels every X11 window that belongs
to the given process or one of its children, until that process ends.

    steam_window.py <pid> <steam app id>

Needs xdotool and xprop (both part of SteamOS). Does nothing harmful outside Gaming Mode.
"""
import os
import subprocess
import sys
import time

root = int(sys.argv[1])
app = int(sys.argv[2]) & 0xFFFFFFFF
env = os.environ.copy()
env.pop("LD_PRELOAD", None)


def run(*args):
    return subprocess.run(args, env=env, text=True, capture_output=True, timeout=2)


def family(pid):
    """pid and all of its descendants."""
    kids = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            ppid = int(open("/proc/%s/stat" % d).read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        kids.setdefault(ppid, []).append(int(d))
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        out.append(p)
        todo.extend(kids.get(p, []))
    return out


done = set()
while True:
    try:
        os.kill(root, 0)
    except ProcessLookupError:
        break
    except PermissionError:
        pass
    try:
        for pid in family(root):
            for win in run("xdotool", "search", "--pid", str(pid)).stdout.split():
                if win in done:
                    continue
                r = run("xprop", "-id", win, "-f", "STEAM_GAME", "32c", "-set", "STEAM_GAME", str(app))
                if r.returncode == 0:
                    done.add(win)
                    print("STEAM_GAME=%d on window %s (pid %d)" % (app, win, pid), flush=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(e, flush=True)
    time.sleep(0.3)
