#!/usr/bin/env python3
"""Web server for the DVB-T signal map.

  python3 server.py [--port 8073] [--device /dev/dvb/adapter0/frontend0]

Endpoints
  GET /                      the page
  GET /api/channels          Italian DVB-T channel plan
  GET /api/scan?mode=tv      SSE stream, one event per channel
  GET /api/scan?mode=sweep&start=170&stop=870&step=4   free sweep (MHz)
  GET /api/watch?freq=MHz    SSE stream of live readings on one frequency
"""
import argparse
import json
import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dvbfe import Frontend

ROOT = Path(__file__).resolve().parent / "static"

# Italian plan: VHF band III uses its own lettered channels (7 MHz), UHF 21-48 at 8 MHz
# (49-60 were released to 5G in 2022; kept as an option for older antennas/areas).
VHF_IT = [("D", 177.5), ("E", 186.0), ("F", 194.5), ("G", 203.5),
          ("H", 212.5), ("H1", 219.5), ("H2", 226.5)]


def channel_plan(include_5g=False):
    chans = [{"name": n, "freq": f, "bw": 7, "band": "VHF"} for n, f in VHF_IT]
    last = 60 if include_5g else 48
    for ch in range(21, last + 1):
        chans.append({"name": str(ch), "freq": 306.0 + 8 * ch, "bw": 8, "band": "UHF"})
    return chans


class Tuner:
    """Serialises access to the single frontend."""

    def __init__(self, device):
        self.device = device
        self.lock = threading.Lock()
        self.fe = None

    def open(self):
        if self.fe is None:
            self.fe = Frontend(self.device)
        return self.fe

    def measure(self, freq_mhz, bw_mhz=8, samples=3):
        fe = self.open()
        r = fe.measure(freq_mhz * 1e6, bw_mhz * 1e6)
        vals = [r["strength_pct"]] if r["strength_pct"] is not None else []
        for _ in range(samples - 1):
            time.sleep(0.12)
            v = fe.legacy_strength()
            if v is not None:
                vals.append(v)
        r["strength_pct"] = round(statistics.median(vals), 1) if vals else None
        r.pop("freq", None)  # Hz; callers use freq_mhz / their own MHz freq
        r["freq_mhz"] = freq_mhz
        return r


class Handler(BaseHTTPRequestHandler):
    tuner: Tuner = None

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse_start(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def _sse(self, event, data):
        self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/api/channels":
            return self._json(channel_plan(q.get("5g") == "1"))
        if url.path == "/api/scan":
            return self.scan(q)
        if url.path == "/api/watch":
            return self.watch(q)
        return self.static(url.path)

    def static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        f = (ROOT / name).resolve()
        if ROOT not in f.parents or not f.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript",
                 ".css": "text/css"}.get(f.suffix, "application/octet-stream")
        body = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _acquire(self):
        if not self.tuner.lock.acquire(blocking=False):
            self._json({"error": "La chiavetta è occupata da un'altra scansione"}, 409)
            return False
        return True

    def scan(self, q):
        if q.get("mode") == "sweep":
            start, stop = float(q.get("start", 170)), float(q.get("stop", 870))
            step = max(1.0, float(q.get("step", 4)))
            bw = float(q.get("bw", 8))
            points, f = [], start
            while f <= stop + 1e-9:
                points.append({"name": f"{f:g}", "freq": round(f, 3), "bw": bw, "band": "sweep"})
                f += step
        else:
            points = channel_plan(q.get("5g") == "1")
        if not self._acquire():
            return
        try:
            self._sse_start()
            self._sse("start", {"count": len(points), "points": points})
            for i, p in enumerate(points):
                r = self.tuner.measure(p["freq"], p["bw"])
                self._sse("point", {**p, **r, "index": i})
            self._sse("done", {})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError as e:
            try:
                self._sse("fail", {"error": str(e)})
            except OSError:
                pass
        finally:
            self.tuner.lock.release()

    def watch(self, q):
        freq = float(q.get("freq", 522))
        bw = float(q.get("bw", 8))
        if not self._acquire():
            return
        try:
            self._sse_start()
            fe = self.tuner.open()
            r = self.tuner.measure(freq, bw)
            self._sse("point", {**r, "t": time.time()})
            while True:
                time.sleep(0.4)
                st = fe.status()
                v = fe.legacy_strength()
                self._sse("point", {"freq_mhz": freq, "t": time.time(), "status": st,
                                    "lock": bool(st & 16), "signal": bool(st & 1),
                                    "strength_pct": None if v is None else round(v, 1)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError as e:
            try:
                self._sse("fail", {"error": str(e)})
            except OSError:
                pass
        finally:
            self.tuner.lock.release()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8073)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--device", default="/dev/dvb/adapter0/frontend0")
    a = ap.parse_args()
    Handler.tuner = Tuner(a.device)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    print(f"Mappa segnale DVB-T su http://localhost:{a.port}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()
