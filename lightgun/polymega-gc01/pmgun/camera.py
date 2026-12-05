"""Find and open the gun's UVC camera by name (Windows DirectShow / Linux V4L2)."""
import glob
import os
import re
import subprocess
import sys

import cv2

GUN_CAMERA_NAME = "CamE"          # USB product string of the camera in the gun
GUN_CAMERA_USB_ID = (0x16D0, 0x1097)


def _dshow_names_powershell():
    """DirectShow enumerates video inputs in the same order as the PnP 'Camera'/'Image'
    device interface list for KSCATEGORY_VIDEO_CAMERA is NOT guaranteed, so this is
    only a fallback used for reporting."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-PnpDevice -PresentOnly -Class Camera,Image -ErrorAction SilentlyContinue | "
             "ForEach-Object { $_.FriendlyName }"],
            capture_output=True, text=True, timeout=20).stdout
        return [l.strip() for l in out.splitlines() if l.strip()]
    except Exception:
        return []


def _dshow_names_ffmpeg():
    """Ordered DirectShow video device names, if ffmpeg is on PATH."""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                           capture_output=True, text=True, timeout=20)
    except Exception:
        return None
    names = re.findall(r'"([^"]+)" \(video\)', r.stderr)
    return names or None


def find_camera_index(name=GUN_CAMERA_NAME):
    """Return the OpenCV capture index of the camera called `name`, or None."""
    if sys.platform.startswith("win"):
        names = _dshow_names_ffmpeg()
        if names is not None:
            for i, n in enumerate(names):
                if n.lower() == name.lower():
                    return i
            return None
        return None
    # Linux: match the V4L2 device name / USB id through sysfs
    for dev in sorted(glob.glob("/sys/class/video4linux/video*")):
        try:
            with open(os.path.join(dev, "name")) as f:
                devname = f.read().strip()
            with open(os.path.join(dev, "index")) as f:
                if f.read().strip() != "0":      # skip the metadata node
                    continue
        except OSError:
            continue
        if name.lower() in devname.lower():
            return int(re.sub(r"\D", "", os.path.basename(dev)))
    return None


def _try_open(index, width, height, fps):
    backend = cv2.CAP_DSHOW if sys.platform.startswith("win") else cv2.CAP_V4L2
    cap = cv2.VideoCapture(index, backend)
    if not cap.isOpened():
        return None
    # Ask for the 60 fps MJPEG mode.  These are stream-format negotiations, not
    # stored settings: the camera goes back to its defaults when unplugged.
    # Order matters: measured on Windows/DirectShow, size -> fps -> FOURCC gives
    # MJPG at ~58 fps, while FOURCC first silently stays on YUY2 at 30 fps.
    mjpg = cv2.VideoWriter_fourcc(*"MJPG")
    if not sys.platform.startswith("win"):
        cap.set(cv2.CAP_PROP_FOURCC, mjpg)      # V4L2 wants the format first
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    cap.set(cv2.CAP_PROP_FPS, fps)
    cap.set(cv2.CAP_PROP_FOURCC, mjpg)
    # Keep the queue short so read() returns a fresh frame.  On Linux (V4L2) one buffer halves the
    # frame rate: the kernel has nowhere to put the next frame while we hold the only buffer
    # (measured on SteamOS: 1 buffer = 30 fps, 2 buffers = 60 fps).
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1 if sys.platform.startswith("win") else 2)
    return cap


def set_exposure(cap, value):
    """EXPERIMENTAL, opt-in (--exposure): switch the camera to manual exposure with this value.
    A shorter exposure stops the border from glowing in the camera image, which is the main
    source of aiming error.  Units depend on the system: on Windows (DirectShow) the value is
    a power of two in seconds (-6 = 1/64 s, -8 = 1/256 s); on Linux (V4L2) it is in units of
    100 microseconds (e.g. 40 = 4 ms).  Returns what restore_exposure() needs.
    This is a normal UVC camera control, not a firmware setting, but it has not been tried on
    the gun yet: check the picture with demo.py (D key) the first time you use it."""
    saved = (cap.get(cv2.CAP_PROP_AUTO_EXPOSURE), cap.get(cv2.CAP_PROP_EXPOSURE))
    if not sys.platform.startswith("win"):
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)          # V4L2: 1 = manual, 3 = automatic
    cap.set(cv2.CAP_PROP_EXPOSURE, value)
    return saved


def restore_exposure(cap, saved):
    """Back to automatic exposure (and the previous value where the system reports one)."""
    auto, _ = saved
    if sys.platform.startswith("win"):
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)          # DirectShow: non-zero = automatic
    else:
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, auto if auto else 3)


def open_camera(name=GUN_CAMERA_NAME, index=None, width=640, height=480, fps=60):
    """Open the gun camera.  If the name cannot be resolved, probe indexes for a
    640x480 device that is not obviously a webcam (last resort)."""
    if index is None:
        index = find_camera_index(name)
    if index is not None:
        return _try_open(index, width, height, fps)
    return None
