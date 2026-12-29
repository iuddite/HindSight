"""Hindsight: start the tuner and its web page."""
import argparse
import json
import os
import secrets
import socket
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from . import __version__, logfile
from .analysis import analyse
from .live import Live, load, save

HERE = getattr(sys, "_MEIPASS", None)
PAGE = os.path.join(HERE, "hindsight", "ui.html") if HERE else os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")
MAX_LOG = 80 * 1024 * 1024


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))           # sends nothing, only picks the network card
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def make_handler(live, key, hosts):
    sessions = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, kind="application/json"):
            b = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            for k, v in (("Content-Type", kind + "; charset=utf-8"), ("Content-Length", str(len(b))), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def allowed(self):
            # Host check stops other web pages reaching us by DNS tricks; the custom
            # header stops them posting to us; the key guards access over the network.
            if (self.headers.get("Host") or "").rsplit(":", 1)[0] not in hosts:
                self.send(403, dict(error="Unknown host"))
            elif key and not secrets.compare_digest(self.headers.get("X-Hindsight") or "", key):
                self.send(401, dict(error="Open the full address shown in the Hindsight window, including the part after #."))
            elif self.command == "POST" and self.headers.get("X-Hindsight") is None:
                self.send(403, dict(error="Missing header"))
            else:
                return True
            return False

        def do_GET(self):
            if self.path.split("?")[0] == "/":
                with open(PAGE, "rb") as f:
                    return self.send(200, f.read(), "text/html")
            if not self.allowed():
                return
            if self.path == "/api/state":
                return self.send(200, dict(live.snapshot(), version=__version__, imaging=live.imaging))
            self.send(404, dict(error="Not found"))

        def do_POST(self):
            if not self.allowed():
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_LOG:
                return self.send(413, dict(error="That file is too big."))
            body = self.rfile.read(n)
            try:
                if self.path == "/api/log":
                    sessions[:] = logfile.parse(body.decode("utf-8", "replace"))
                    return self.send(200, [dict(title=s.title, frames=len(s.frames), profile=s.profile, mount=s.mount) for s in sessions])
                d = json.loads(body or b"{}")
                if self.path == "/api/session":
                    s = sessions[int(d["i"])]
                    r = analyse(s.frames, s.scale, s.exposure / 1000, s.algo, s.params, s.dec_mode, live.imaging, blc=s.blc, dec_rate=s.rate[1], settles=(s.settles, s.settle_fails))
                    return self.send(200, dict(r, changes=s.changes))
                if self.path == "/api/mode":
                    live.set_mode(d.get("mode"))
                elif self.path == "/api/assist":
                    live.set_assist(bool(d.get("on")))
                elif self.path == "/api/restore":
                    live.restore()
                elif self.path == "/api/imaging":
                    v = {k: min(1e5, max(0.0, float(d.get(k) or 0))) for k in ("focal", "pixel")}
                    live.imaging = v
                    save("imaging.json", v)
                else:
                    return self.send(404, dict(error="Not found"))
                self.send(200, dict(ok=True))
            except (ValueError, KeyError, IndexError, TypeError):
                self.send(400, dict(error="Could not read that."))
            except Exception as e:
                self.send(500, dict(error="Something went wrong: %r" % e))
    return H


def main(argv=None):
    a = argparse.ArgumentParser(prog="hindsight", description="Tunes PHD2 by replaying other settings over the same sky.")
    a.add_argument("--phd2", default="127.0.0.1", metavar="ADDRESS", help="computer running PHD2 (default: this one)")
    a.add_argument("--phd2-port", type=int, default=4400)
    a.add_argument("--nina", default="", metavar="ADDRESS", help="computer running N.I.N.A. (default: same as PHD2)")
    a.add_argument("--nina-port", type=int, default=1888)
    a.add_argument("--port", type=int, default=8137, help="port for the web page")
    a.add_argument("--lan", action="store_true", help="let phones and other computers on your network open the page")
    a.add_argument("--auto", action="store_true", help="start with auto-tune on")
    a.add_argument("--assist", action="store_true", help="start with dither assist on")
    a.add_argument("--demo", action="store_true", help="use a simulated mount at 10x speed, no PHD2 needed")
    a.add_argument("--no-browser", action="store_true")
    o = a.parse_args(argv)
    if o.demo:
        from .fake_phd2 import FakePHD2
        from .fake_nina import FakeNina
        fake = FakePHD2()
        o.phd2, o.phd2_port = "127.0.0.1", fake.port
        o.nina, o.nina_port = "127.0.0.1", FakeNina(fake).port
    live = Live(o.phd2, o.phd2_port, load("imaging.json", {}), nina=(o.nina or o.phd2, o.nina_port))
    if o.assist:
        live.set_assist(True)
    if o.auto:
        live.set_mode("auto")
    ip = lan_ip() if o.lan else "127.0.0.1"
    key = secrets.token_urlsafe(6) if o.lan else ""
    try:
        srv = ThreadingHTTPServer(("0.0.0.0" if o.lan else "127.0.0.1", o.port),
                                  make_handler(live, key, {"127.0.0.1", "localhost", ip}))
    except OSError:
        sys.exit("Port %d is in use. Is Hindsight already running? Otherwise add --port 8138." % o.port)
    srv.daemon_threads = True
    threading.Thread(target=live.run, daemon=True).start()
    tail = "/" + ("#" + key if key else "")
    print("Hindsight %s\n\n  On this computer:  http://127.0.0.1:%d%s" % (__version__, o.port, tail))
    if o.lan:
        print("  On your phone:     http://%s:%d%s" % (ip, o.port, tail))
    print("\nLeave this window open. Press Ctrl+C to quit (PHD2 keeps its present settings).", flush=True)
    if not o.no_browser:
        webbrowser.open("http://127.0.0.1:%d%s" % (o.port, tail))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        live.finish()


if __name__ == "__main__":
    main()
