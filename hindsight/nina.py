"""Link to N.I.N.A. through its Advanced API plugin (HTTP and WebSocket, port 1888).

Read-only: Hindsight listens to N.I.N.A. and never commands it.
"""
import base64
import json
import os
import socket
import struct
import threading
import time
import urllib.request


class WebSocket:
    """Just enough of RFC 6455 to listen for text messages."""

    def __init__(self, host, port, path):
        self.s = socket.create_connection((host, port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall(("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)).encode())
        self.f = self.s.makefile("rb")
        if b" 101 " not in self.f.readline():
            raise OSError("no WebSocket")
        while self.f.readline().strip():
            pass
        self.s.settimeout(None)

    def _exact(self, n):
        b = self.f.read(n)
        if b is None or len(b) < n:
            raise OSError("closed")
        return b

    def messages(self):
        buf = b""
        while True:
            a, b = self._exact(2)
            n = b & 127
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            if n > 8 << 20:
                raise OSError("message too big")
            mask = self._exact(4) if b & 128 else None
            d = self._exact(n)
            if mask:
                d = bytes(x ^ mask[i % 4] for i, x in enumerate(d))
            op = a & 15
            if op == 8:
                return
            if op == 9:                       # ping -> pong (client frames must be masked)
                m = os.urandom(4)
                self.s.sendall(bytes([0x8A, 128 | (len(d) & 127)]) + m + bytes(x ^ m[i % 4] for i, x in enumerate(d[:125])))
            elif op in (0, 1):
                buf += d
                if a & 128:
                    yield buf.decode("utf-8", "replace")
                    buf = b""

    def close(self):
        try:
            self.s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.s.close()


class Nina:
    def __init__(self, host="127.0.0.1", port=1888, on_event=None, poll=2.0):
        self.host, self.port, self.poll, self.on_event = host, port, poll, on_event or (lambda name, d: None)
        self.connected = self.exposing = self.focusing = self.flipping = False
        self.side, self.to_flip = "", None
        self.start, self.done = 0.0, []       # exposure being taken; finished ones (start, end)
        self.mark = 0.0
        self.stop = False

    def run(self):
        threading.Thread(target=self._listen, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path):
            with opener.open("http://%s:%d/v2/api/%s" % (self.host, self.port, path), timeout=4) as r:
                j = json.loads(r.read(4 << 20))
            return j.get("Response") if isinstance(j.get("Response"), dict) else {}
        while not self.stop:
            try:
                cam, mnt = get("equipment/camera/info"), get("equipment/mount/info")
                now, ex = time.time(), bool(cam.get("IsExposing"))
                if ex and not self.exposing:
                    self.start = now
                elif self.exposing and not ex:
                    self.done = (self.done + [(self.start, now)])[-6:]
                self.exposing = ex
                side = str(mnt.get("SideOfPier") or "").lower()
                self.side = "East" if "east" in side or side == "0" else "West" if "west" in side or side == "1" else ""
                t = mnt.get("TimeToMeridianFlip")
                self.to_flip = float(t) if isinstance(t, (int, float)) and 0 < t < 24 else None
                if not self.connected:
                    self.connected = True
                    self.on_event("_CONNECTED", {})
            except (OSError, ValueError):
                if self.connected:
                    self.connected = self.exposing = self.focusing = self.flipping = False
                    self.side, self.to_flip = "", None
                    self.on_event("_LOST", {})
            # never stay on hold for ever if the closing event is missed
            if (self.focusing or self.flipping) and time.time() - self.mark > 1200:
                self.focusing = self.flipping = False
            time.sleep(self.poll)

    def _listen(self):
        while not self.stop:
            ws = None
            try:
                ws = WebSocket(self.host, self.port, "/v2/socket")
                for m in ws.messages():
                    try:
                        d = json.loads(m).get("Response")
                    except (ValueError, AttributeError):
                        continue
                    if isinstance(d, dict) and d.get("Event"):
                        self._event(str(d["Event"]), d)
            except OSError:
                pass
            if ws:
                ws.close()
            time.sleep(4)

    def _event(self, name, d):
        if name == "AUTOFOCUS-STARTING":
            self.focusing, self.mark = True, time.time()
        elif name in ("AUTOFOCUS-FINISHED", "ERROR-AF"):
            self.focusing = False
        elif name == "MOUNT-BEFORE-FLIP":
            self.flipping, self.mark = True, time.time()
        elif name == "MOUNT-AFTER-FLIP":
            self.flipping = False
        self.on_event(name, d)

    def window(self, seconds):
        """Clock times of the finished exposure this saved image came from."""
        for a, b in reversed(self.done):
            if abs((b - a) - seconds) < max(3 * self.poll, .15 * seconds):
                return a, b
        now = time.time()
        return now - seconds - 5, now - 3
