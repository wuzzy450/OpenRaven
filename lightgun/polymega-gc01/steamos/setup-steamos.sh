#!/usr/bin/env bash
# One-time set-up of the Polymega GC01 light gun for Open Raven on SteamOS. Run in Desktop Mode, in a
# terminal (Konsole), once per machine:
#
#   bash lightgun/polymega-gc01/steamos/setup-steamos.sh
#
# 1. A private Python environment in lightgun/polymega-gc01/.venv with numpy and OpenCV (from pypi.org,
#    the versions the driver was tested with). It lives next to the game, so it travels with an SD card
#    or USB drive. Nothing is installed into SteamOS's read-only system image.
#    Already there and working (same Python version)? Then it is kept as it is.
# 2. A udev rule (/etc/udev/rules.d/70-pmgun-lightgun.rules) so the logged-in user can open the gun's
#    serial port without root, with a 1 ms latency timer. Needs sudo once: on a Steam Deck set a password
#    first with `passwd`. /etc survives SteamOS updates. On another machine (Steam Machine) run this again:
#    the rule belongs to the machine, not to the card.
#
# Options: --python-only (skip the udev rule), --udev-only (skip the Python environment)
set -euo pipefail
HERE="$(cd -- "$(dirname -- "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
GUN="$(dirname "$HERE")"
DO_PY=1; DO_UDEV=1
case "${1:-}" in --python-only) DO_UDEV=0;; --udev-only) DO_PY=0;; esac
unset LD_PRELOAD

if [ "$DO_PY" = 1 ]; then
  cd "$GUN"
  if [ -x .venv/bin/python ] && .venv/bin/python -c 'import cv2, numpy' 2>/dev/null; then
    echo "== Python environment OK: $(.venv/bin/python -c 'import cv2, numpy, sys; print(sys.version.split()[0], "opencv", cv2.__version__, "numpy", numpy.__version__)')"
  else
    command -v python3 >/dev/null || { echo "python3 is missing (it is part of SteamOS)"; exit 1; }
    [ -d .venv ] && { echo "== the Python environment does not work here (made with another Python?): making it again"; rm -rf .venv; }
    echo "== creating $GUN/.venv"
    python3 -m venv .venv
    echo "== installing numpy and OpenCV into .venv (downloads about 80 MB from pypi.org)"
    .venv/bin/python -m pip install -q --upgrade pip
    # the versions the driver was tested with on Windows (requirements.txt); newer major versions untested
    .venv/bin/python -m pip install -q "numpy==2.4.4" "opencv-python==4.13.0.*" || \
      .venv/bin/python -m pip install -q -r requirements.txt
    .venv/bin/python -c 'import cv2, numpy; print("== installed opencv", cv2.__version__, "numpy", numpy.__version__)'
  fi
  echo "== self-test (simulated gun, no gun needed)"
  .venv/bin/python gundriver.py --profile profiles/openraven-steamos.json --selftest | tail -1
fi

if [ "$DO_UDEV" = 1 ]; then
  RULE=/etc/udev/rules.d/70-pmgun-lightgun.rules
  if [ -f "$RULE" ] && cmp -s "$HERE/70-pmgun-lightgun.rules" "$RULE"; then
    echo "== udev rule already installed"
  else
    echo "== installing the udev rule (asks for your password; no password yet on a Deck? run: passwd)"
    sudo install -m 644 "$HERE/70-pmgun-lightgun.rules" "$RULE"
    sudo udevadm control --reload
    sudo udevadm trigger --subsystem-match=tty --subsystem-match=usb-serial --subsystem-match=video4linux
    sudo modprobe ftdi_sio 2>/dev/null || true
  fi
fi

echo
echo "== done. If the gun was plugged in during set-up, unplug it and plug it back in. Then check:"
echo "   bash $HERE/gc01-openraven.sh check"
