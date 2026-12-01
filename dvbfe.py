"""Minimal DVB frontend access via Linux DVBv5 ioctls (stdlib only, x86_64/aarch64)."""
import ctypes
import fcntl
import os
import struct
import time

FE_SET_PROPERTY = 0x40106F52
FE_GET_PROPERTY = 0x80106F53
FE_READ_STATUS = 0x80046F45
FE_READ_SIGNAL_STRENGTH = 0x80026F47
FE_READ_SNR = 0x80026F48

DTV_TUNE, DTV_CLEAR, DTV_FREQUENCY, DTV_BANDWIDTH_HZ = 1, 2, 3, 5
DTV_DELIVERY_SYSTEM = 17
DTV_STAT_SIGNAL_STRENGTH, DTV_STAT_CNR = 62, 63
SYS_DVBT = 3

FE_HAS_SIGNAL, FE_HAS_CARRIER, FE_HAS_VITERBI, FE_HAS_SYNC, FE_HAS_LOCK = 1, 2, 4, 8, 16
FE_SCALE_NOT_AVAILABLE, FE_SCALE_DECIBEL, FE_SCALE_RELATIVE = 0, 1, 2

PROP_SIZE = 76      # sizeof(struct dtv_property), packed
UNION_OFF = 16


class Frontend:
    def __init__(self, path="/dev/dvb/adapter0/frontend0"):
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def close(self):
        os.close(self.fd)

    def _props(self, req, items):
        """items: list of (cmd, data). Returns the raw buffer after the ioctl."""
        n = len(items)
        buf = ctypes.create_string_buffer(PROP_SIZE * n)
        for i, (cmd, data) in enumerate(items):
            struct.pack_into("<I", buf, i * PROP_SIZE, cmd)
            struct.pack_into("<I", buf, i * PROP_SIZE + UNION_OFF, data)
        hdr = struct.pack("<I4xQ", n, ctypes.addressof(buf))
        fcntl.ioctl(self.fd, req, hdr)
        return buf

    def tune(self, freq_hz, bw_hz=8_000_000):
        self._props(FE_SET_PROPERTY, [
            (DTV_CLEAR, 0),
            (DTV_DELIVERY_SYSTEM, SYS_DVBT),
            (DTV_FREQUENCY, int(freq_hz)),
            (DTV_BANDWIDTH_HZ, int(bw_hz)),
            (DTV_TUNE, 0),
        ])

    def status(self):
        out = fcntl.ioctl(self.fd, FE_READ_STATUS, b"\0" * 4)
        return struct.unpack("<I", out)[0]

    def _stat(self, cmd):
        buf = self._props(FE_GET_PROPERTY, [(cmd, 0)])
        length = buf.raw[UNION_OFF]
        if length == 0:
            return None
        scale = buf.raw[UNION_OFF + 1]
        (val,) = struct.unpack_from("<q", buf, UNION_OFF + 2)
        if scale == FE_SCALE_DECIBEL:
            return ("dB", val / 1000.0)
        if scale == FE_SCALE_RELATIVE:
            return ("rel", (val & 0xFFFF) / 65535.0 * 100.0)
        return None

    def legacy_strength(self):
        try:
            out = fcntl.ioctl(self.fd, FE_READ_SIGNAL_STRENGTH, b"\0" * 2)
            return struct.unpack("<H", out)[0] / 65535.0 * 100.0
        except OSError:
            return None

    def measure(self, freq_hz, bw_hz=8_000_000, settle=0.6, lock_wait=1.2):
        """Tune and return a dict with strength/cnr/lock for this channel."""
        self.tune(freq_hz, bw_hz)
        time.sleep(settle)
        st = self.status()
        deadline = time.time() + lock_wait
        while st & FE_HAS_SIGNAL and not st & FE_HAS_LOCK and time.time() < deadline:
            time.sleep(0.15)
            st = self.status()
        if st & FE_HAS_LOCK:
            time.sleep(0.3)  # let stats refresh
        ss = self._stat(DTV_STAT_SIGNAL_STRENGTH)
        cnr = self._stat(DTV_STAT_CNR)
        return {
            "freq": int(freq_hz),
            "status": st,
            "lock": bool(st & FE_HAS_LOCK),
            "signal": bool(st & FE_HAS_SIGNAL),
            "strength_dbm": ss[1] if ss and ss[0] == "dB" else None,
            "strength_pct": ss[1] if ss and ss[0] == "rel" else self.legacy_strength(),
            "cnr_db": cnr[1] if cnr and cnr[0] == "dB" else None,
        }


if __name__ == "__main__":
    import sys
    fe = Frontend()
    for f in sys.argv[1:] or ["522"]:
        print(fe.measure(float(f) * 1e6))
