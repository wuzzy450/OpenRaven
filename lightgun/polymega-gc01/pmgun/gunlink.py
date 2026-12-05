"""Serial link to the gun's FTDI port: polls the gun's input state.

Protocol as measured on the real gun (2026-12-04), 115200 baud 8N1:

  host -> gun   one command byte.  Only ONE command is used here:
                  01   read input state
  gun -> host   [command] [payload length] [payload ...]
                  01 03 <buttons> <stick X> <stick Y>
                  E0 00  = "unknown command" (seen for AA, 65, BB, E0)

  buttons bit mask         stick (8-bit, raw)
    0x10 trigger             X: ~35 left .. ~119 centre .. ~194 right
    0x01 side button 1       Y: ~46 down .. ~122 centre .. ~210 up
    0x02 side button 2
    0x08 side button 3     Side buttons are numbered in the order they were
    0x04 side button 4     pressed during the capture; which physical
    0x40 stick click       button each one is still has to be noted down.
    0x20, 0x80 never seen

The gun never sends anything on its own, so it has to be polled.  Through the
stock FTDI COM-port driver the poll rate is about 63 Hz, limited by the driver's
16 ms latency timer.

Other command bytes exist (02 is accepted silently, 03 takes six parameter bytes
and acknowledges with 03 00) but their meaning is unknown and they are never sent.
"""
import collections
import threading
import time

from .serialport import SerialPort, find_gun_port

CMD_READ_STATE = b"\x01"

BUTTONS = collections.OrderedDict([
    (0x10, "trigger"),
    (0x01, "b1"),
    (0x02, "b2"),
    (0x08, "b3"),
    (0x04, "b4"),
    (0x40, "stick"),
])

STICK_CENTER = (119, 122)
STICK_RANGE = (78.0, 82.0)       # raw counts from centre to full deflection (x, y)


def stick_norm(x, y, deadzone=0.12):
    """Raw stick bytes -> (-1..1, -1..1), right and up positive."""
    nx = max(-1.0, min(1.0, (x - STICK_CENTER[0]) / STICK_RANGE[0]))
    ny = max(-1.0, min(1.0, (y - STICK_CENTER[1]) / STICK_RANGE[1]))
    if abs(nx) < deadzone:
        nx = 0.0
    if abs(ny) < deadzone:
        ny = 0.0
    return nx, ny


class GunLink:
    def __init__(self, port=None, baud=115200, log_path=None):
        self.port = port or find_gun_port()
        self.baud = baud
        self.log_path = log_path
        self.buttons = 0                    # current bit mask
        self.stick_raw = STICK_CENTER
        self.events = collections.deque()   # ("down"|"up", name, time)
        self.rate = 0.0                     # polls per second
        self.replies = 0
        self.bad = 0
        self.error = None
        self.reopened = 0                   # times the port was opened again after failing
        self.open = False
        self._stop = False
        self._thread = None

    def start(self):
        if not self.port:
            self.error = "gun serial port not found"
            return self
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop = True
        if self._thread:
            self._thread.join(timeout=1.0)

    def pressed(self, name):
        for bit, n in BUTTONS.items():
            if n == name:
                return bool(self.buttons & bit)
        return False

    def stick(self):
        return stick_norm(*self.stick_raw)

    def _run(self):
        """Poll the gun.  If the port fails (hung up by another program, a USB hiccup, the gun
        unplugged and plugged back in), release the buttons, close it and open it again."""
        log = open(self.log_path, "a") if self.log_path else None
        try:
            while not self._stop:
                try:
                    self._poll(log)
                except OSError as e:
                    self.error = str(e)
                if self._stop:
                    break
                if self.buttons:
                    self._update(0, *self.stick_raw, now=time.time())
                time.sleep(0.5)
                self.port = find_gun_port() or self.port   # it may come back as another ttyUSBn
        finally:
            if log:
                log.close()

    def _poll(self, log):
        sp = SerialPort(self.port, self.baud, dtr=True, rts=True, timeout_ms=2)
        self.open = True
        if self.error:
            self.error = None
            self.reopened += 1
        n, t_rate = 0, time.time()
        try:
            while not self._stop:
                sp.write(CMD_READ_STATE)
                t0 = time.time()
                r = b""
                while len(r) < 5 and time.time() - t0 < 0.06:
                    r += sp.read(16)
                now = time.time()
                if len(r) == 5 and r[0] == 0x01 and r[1] == 0x03:
                    self._update(r[2], r[3], r[4], now)
                    self.replies += 1
                    n += 1
                    if log:
                        log.write("%.4f %02X %d %d\n" % (now, r[2], r[3], r[4]))
                else:
                    self.bad += 1
                    time.sleep(0.02)
                    sp.read(256)                      # drop anything half-received and resync
                if now - t_rate >= 1.0:
                    self.rate = n / (now - t_rate)
                    n, t_rate = 0, now
        finally:
            self.open = False
            sp.close()

    def _update(self, buttons, x, y, now):
        changed = buttons ^ self.buttons
        if changed:
            for bit, name in BUTTONS.items():
                if changed & bit:
                    self.events.append(("down" if buttons & bit else "up", name, now))
        self.buttons = buttons
        self.stick_raw = (x, y)

    def status_text(self):
        if self.error:
            return "gun serial: %s" % self.error
        if not self.open:
            return "gun serial: opening %s" % self.port
        if self.replies == 0:
            return "gun serial %s: no answer to the state poll" % self.port
        return "gun serial %s: %.0f polls/s   buttons %02X   stick %3d,%3d%s" % (
            self.port, self.rate, self.buttons, self.stick_raw[0], self.stick_raw[1],
            "   (reopened %dx)" % self.reopened if self.reopened else "")
