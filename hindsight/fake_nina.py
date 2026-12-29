"""Stand-in for N.I.N.A.'s Advanced API plugin. For demo mode and tests."""
import base64
import hashlib
import json
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeNina:
    """Takes back-to-back subs between the fake PHD2's dithers, and can flip on request."""

    def __init__(self, phd2, port=0, auto=True):
        self.p, self.side, self.exposing, self.subs, self.socks = phd2, "pierWest", False, 0, []
        me = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path == "/v2/socket":
                    k = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                    self.send_response(101)
                    for a, b in (("Upgrade", "websocket"), ("Connection", "Upgrade"),
                                 ("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(k.encode()).digest()).decode())):
                        self.send_header(a, b)
                    self.end_headers()
                    self.wfile.flush()
                    me.socks.append(self.wfile)
                    while not me.p.stop:
                        time.sleep(.2)
                    return
                r = dict(IsExposing=me.exposing) if "camera" in self.path else dict(SideOfPier=me.side, TimeToMeridianFlip=1.5)
                b = json.dumps(dict(Response=r, Error="", StatusCode=200, Success=True, Type="API")).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        if auto:
            phd2.on_dither = self.sub_done
            phd2.on_settled = lambda: setattr(self, "exposing", True)

    def event(self, name, **k):
        d = json.dumps(dict(Response=dict(k, Event=name), Error="", StatusCode=200, Success=True, Type="Socket")).encode()
        h = bytes([0x81, len(d)]) if len(d) < 126 else bytes([0x81, 126]) + struct.pack(">H", len(d))
        for s in list(self.socks):
            try:
                s.write(h + d)
                s.flush()
            except (OSError, ValueError):
                self.socks.remove(s)

    def sub_done(self):
        self.exposing = False
        self.subs += 1
        r = self.p.m.r
        self.event("IMAGE-SAVE", ImageStatistics=dict(ExposureTime=80 * self.p.m.dt / self.p.speed, ImageType="LIGHT", Filter="L",
                                                      HFR=round(2.1 + r.gauss(0, .08), 2), Stars=int(900 + r.gauss(0, 60))))

    def flip(self):
        self.exposing = False
        self.event("MOUNT-BEFORE-FLIP")
        self.p.flip()
        self.side = "pierEast" if self.side == "pierWest" else "pierWest"
        self.event("MOUNT-AFTER-FLIP")
