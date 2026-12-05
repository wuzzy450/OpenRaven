"""Tiny dependency-free serial port (Windows ctypes / POSIX termios).

Only what the gun link needs: open at a baud rate, 8N1, non-blocking-ish read,
write, DTR/RTS control, and locating the gun's FTDI port by USB id.
"""
import glob
import os
import sys

GUN_SERIAL_USB_ID = (0x0403, 0x6015)   # FTDI FT231X inside the gun

if sys.platform.startswith("win"):
    import ctypes
    import ctypes.wintypes as wt
    import winreg

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.restype = wt.HANDLE
    _k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                 wt.DWORD, wt.DWORD, wt.HANDLE]
    _k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    _k32.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.EscapeCommFunction.argtypes = [wt.HANDLE, wt.DWORD]
    _k32.PurgeComm.argtypes = [wt.HANDLE, wt.DWORD]
    _k32.GetCommModemStatus.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]

    class _DCB(ctypes.Structure):
        _fields_ = [("DCBlength", wt.DWORD), ("BaudRate", wt.DWORD), ("flags", wt.DWORD),
                    ("wReserved", wt.WORD), ("XonLim", wt.WORD), ("XoffLim", wt.WORD),
                    ("ByteSize", ctypes.c_ubyte), ("Parity", ctypes.c_ubyte), ("StopBits", ctypes.c_ubyte),
                    ("XonChar", ctypes.c_char), ("XoffChar", ctypes.c_char), ("ErrorChar", ctypes.c_char),
                    ("EofChar", ctypes.c_char), ("EvtChar", ctypes.c_char), ("wReserved1", wt.WORD)]

    class _COMMTIMEOUTS(ctypes.Structure):
        _fields_ = [("ReadIntervalTimeout", wt.DWORD), ("ReadTotalTimeoutMultiplier", wt.DWORD),
                    ("ReadTotalTimeoutConstant", wt.DWORD), ("WriteTotalTimeoutMultiplier", wt.DWORD),
                    ("WriteTotalTimeoutConstant", wt.DWORD)]

    _k32.GetCommState.argtypes = [wt.HANDLE, ctypes.POINTER(_DCB)]
    _k32.SetCommState.argtypes = [wt.HANDLE, ctypes.POINTER(_DCB)]
    _k32.SetCommTimeouts.argtypes = [wt.HANDLE, ctypes.POINTER(_COMMTIMEOUTS)]

    class SerialPort:
        def __init__(self, port, baud, dtr=True, rts=True, timeout_ms=20):
            path = port if port.startswith("\\\\") else "\\\\.\\" + port
            h = _k32.CreateFileW(path, 0xC0000000, 0, None, 3, 0, None)
            if h == wt.HANDLE(-1).value:
                raise OSError(ctypes.get_last_error(), "cannot open %s" % port)
            self.h = h
            self.port = port
            self.set_baud(baud, dtr, rts)
            to = _COMMTIMEOUTS(0xFFFFFFFF, 0xFFFFFFFF, timeout_ms, 0, 500)  # wait up to timeout for 1st byte
            _k32.SetCommTimeouts(h, ctypes.byref(to))
            _k32.PurgeComm(h, 0x000C)  # clear rx/tx buffers

        def set_baud(self, baud, dtr=True, rts=True):
            dcb = _DCB()
            dcb.DCBlength = ctypes.sizeof(_DCB)
            _k32.GetCommState(self.h, ctypes.byref(dcb))
            dcb.BaudRate = baud
            dcb.ByteSize, dcb.Parity, dcb.StopBits = 8, 0, 0
            # fBinary=1; fDtrControl (bits 4-5) and fRtsControl (bits 12-13): 0=off 1=on; no flow control
            dcb.flags = 0x0001 | ((1 if dtr else 0) << 4) | ((1 if rts else 0) << 12)
            if not _k32.SetCommState(self.h, ctypes.byref(dcb)):
                raise OSError(ctypes.get_last_error(), "SetCommState failed (baud %d)" % baud)

        def read(self, n=4096):
            buf = ctypes.create_string_buffer(n)
            got = wt.DWORD(0)
            if not _k32.ReadFile(self.h, buf, n, ctypes.byref(got), None):
                raise OSError(ctypes.get_last_error(), "ReadFile failed")
            return buf.raw[:got.value]

        def write(self, data):
            got = wt.DWORD(0)
            if not _k32.WriteFile(self.h, bytes(data), len(data), ctypes.byref(got), None):
                raise OSError(ctypes.get_last_error(), "WriteFile failed")
            return got.value

        def modem_status(self):
            """Input lines as a dict (CTS, DSR, RI, DCD)."""
            st = wt.DWORD(0)
            _k32.GetCommModemStatus(self.h, ctypes.byref(st))
            v = st.value
            return {"CTS": bool(v & 0x10), "DSR": bool(v & 0x20), "RI": bool(v & 0x40), "DCD": bool(v & 0x80)}

        def close(self):
            if self.h:
                _k32.CloseHandle(self.h)
                self.h = None

    def find_gun_port(usb_id=GUN_SERIAL_USB_ID):
        """COM port name of the FTDI converter with the given VID/PID, or None."""
        vid, pid = usb_id
        key = r"SYSTEM\CurrentControlSet\Enum\FTDIBUS"
        found = []
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                for i in range(winreg.QueryInfoKey(k)[0]):
                    name = winreg.EnumKey(k, i)
                    if ("VID_%04X+PID_%04X" % (vid, pid)) not in name.upper():
                        continue
                    try:
                        with winreg.OpenKey(k, name + r"\0000\Device Parameters") as p:
                            found.append(winreg.QueryValueEx(p, "PortName")[0])
                    except OSError:
                        pass
        except OSError:
            return None
        # keep only ports that are present right now
        present = set()
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
                for i in range(winreg.QueryInfoKey(k)[1]):
                    present.add(winreg.EnumValue(k, i)[1])
        except OSError:
            pass
        for p in found:
            if p in present:
                return p
        return None

else:
    import fcntl
    import select
    import struct
    import termios

    class SerialPort:
        def __init__(self, port, baud, dtr=True, rts=True, timeout_ms=20):
            self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            self.port = port
            # Exclusive use (TIOCEXCL): other programs' opens now fail with EBUSY.  Without it, a
            # program that probes serial ports from its own session without O_NOCTTY (Wine/Proton's
            # COM port scan does, e.g. a Proton app starting in Gaming Mode) makes the port its
            # controlling terminal; when it exits the kernel hangs the port up and every read here
            # fails with EIO.  Harmless if refused.
            try:
                fcntl.ioctl(self.fd, termios.TIOCEXCL)
            except OSError:
                pass
            self.timeout = timeout_ms / 1000.0
            self.set_baud(baud, dtr, rts)
            self._low_latency()
            termios.tcflush(self.fd, termios.TCIOFLUSH)

        def _low_latency(self):
            """Ask the FTDI driver to hand over received bytes at once instead of after its
            16 ms timer (ASYNC_LOW_LATENCY).  Host-side driver setting only; nothing is written
            to the gun.  Harmless if the driver refuses."""
            try:
                buf = bytearray(fcntl.ioctl(self.fd, 0x541E, bytes(72)))      # TIOCGSERIAL
                flags = struct.unpack_from("i", buf, 16)[0]
                struct.pack_into("i", buf, 16, flags | 0x2000)
                fcntl.ioctl(self.fd, 0x541F, bytes(buf))                      # TIOCSSERIAL
            except OSError:
                pass

        def set_baud(self, baud, dtr=True, rts=True):
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0
            attrs[1] = 0
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] = 0
            speed = getattr(termios, "B%d" % baud)
            attrs[4] = attrs[5] = speed
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            for bit, on in ((termios.TIOCM_DTR, dtr), (termios.TIOCM_RTS, rts)):
                fcntl.ioctl(self.fd, termios.TIOCMBIS if on else termios.TIOCMBIC, struct.pack("I", bit))

        def read(self, n=4096):
            r, _, _ = select.select([self.fd], [], [], self.timeout)
            if not r:
                return b""
            try:
                return os.read(self.fd, n)
            except BlockingIOError:
                return b""

        def write(self, data):
            return os.write(self.fd, bytes(data))

        def modem_status(self):
            v = struct.unpack("I", fcntl.ioctl(self.fd, termios.TIOCMGET, b"\0\0\0\0"))[0]
            return {"CTS": bool(v & termios.TIOCM_CTS), "DSR": bool(v & termios.TIOCM_DSR),
                    "RI": bool(v & termios.TIOCM_RI), "DCD": bool(v & termios.TIOCM_CD)}

        def close(self):
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None

    def find_gun_port(usb_id=GUN_SERIAL_USB_ID):
        vid, pid = usb_id
        for tty in sorted(glob.glob("/sys/class/tty/ttyUSB*")):
            dev = os.path.realpath(os.path.join(tty, "device"))
            for _ in range(4):
                dev = os.path.dirname(dev)
                try:
                    with open(os.path.join(dev, "idVendor")) as f:
                        v = int(f.read(), 16)
                    with open(os.path.join(dev, "idProduct")) as f:
                        p = int(f.read(), 16)
                except OSError:
                    continue
                if (v, p) == (vid, pid):
                    return "/dev/" + os.path.basename(tty)
                break
        return None
