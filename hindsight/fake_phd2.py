"""Stand-in for PHD2: same protocol, simulated mount. For demo mode and tests."""
import json
import math
import socket
import threading
import time
from .engine import ALGOS
from .simulator import Mount

SCALE = 2.6


class FakePHD2:
    def __init__(self, speed=10.0, port=0, dither=70, mount=None, ra=None, dec=None):
        self.speed, self.dither = speed, dither
        self.m = mount or Mount(seed=5, dt=2.0, seeing=.12, pe=2.0, wander=.015, slack=43.0, lag=(0, .2), drift=(.002, .002))
        self.algo = ["Hysteresis", "ResistSwitch"]
        self.p = [ra or dict(aggression=.45, hysteresis=.3, minMove=.25), dec or dict(aggression=1.0, minMove=.1, fastSwitch=1.0)]
        self.alg = [ALGOS[a](p) for a, p in zip(self.algo, self.p)]
        self.lock, self.clients, self.stop, self.fade = threading.RLock(), [], False, False
        self.angle, self.on_dither, self.on_settled, self.writes = 12.5, lambda: None, lambda: None, []
        self.lockpos, self.turns = [600.0, 500.0], []
        self.gate = None                      # tests: return True to make the mount wait
        self.srv = socket.create_server(("127.0.0.1", port))
        self.port = self.srv.getsockname()[1]
        for f in (self._accept, self._guide):
            threading.Thread(target=f, daemon=True).start()

    def send(self, m):
        d = (json.dumps(m) + "\r\n").encode()
        for c in list(self.clients):
            try:
                c.sendall(d)
            except OSError:
                self.clients.remove(c)

    def _accept(self):
        while not self.stop:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            c.sendall(b'{"Event":"Version","PHDVersion":"2.6.13","MsgVersion":1}\r\n{"Event":"AppState","State":"Guiding"}\r\n')
            self.clients.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            for line in c.makefile("r"):
                q = json.loads(line)
                r = dict(jsonrpc="2.0", id=q["id"])
                try:
                    r["result"] = self.rpc(q["method"], q.get("params", []))
                except KeyError:
                    r["error"] = dict(code=1, message="could not get param")
                with self.lock:
                    c.sendall((json.dumps(r) + "\r\n").encode())
        except (OSError, ValueError):
            pass

    def rpc(self, m, a):
        if m in ("get_algo_param", "set_algo_param"):
            i = ("ra", "dec").index(a[0])
            if a[1] == "algorithmName":
                return self.algo[i]
            if m[0] == "g":
                return self.p[i][a[1]]
            with self.lock:
                self.p[i][a[1]]
                self.p[i][a[1]] = a[2]
                self.writes.append((i, a[1], a[2]))
                setattr(self.alg[i], dict(aggression="a", hysteresis="h", minMove="m", fastSwitch="fast")[a[1]], a[2])
            self.send({"Event": "ConfigurationChange"})
            return 0
        if m == "get_lock_position":
            return list(self.lockpos)
        if m == "set_lock_position":
            with self.lock:
                vx, vy = a[0] - self.lockpos[0], a[1] - self.lockpos[1]
                self.lockpos = [a[0], a[1]]
                self.m.pos[0] -= vx * self.cs + vy * self.sn
                self.m.pos[1] -= -vx * self.sn + vy * self.cs
                self.turns.append((vx, vy))
            self.send({"Event": "LockPositionSet", "X": a[0], "Y": a[1]})
            return 0
        if m == "get_calibration_data":
            return dict(calibrated=True, xAngle=self.angle, xRate=2.5, yAngle=self.angle + 90, yRate=2.5)
        return dict(get_profile=dict(id=1, name="Demo rig"), get_pixel_scale=SCALE, get_exposure=2000,
                    get_dec_guide_mode="Auto", get_app_state="Guiding")[m]

    def flip(self):
        """Meridian flip: guiding stops, calibration turns 180 degrees, Dec error changes sign, guiding restarts."""
        with self.lock:
            self.send({"Event": "GuidingStopped"})
            self.angle = (self.angle + 180) % 360
            self.m.rate = (self.m.rate[0], -self.m.rate[1])
            self.m.path, self.m.pos = self.m._path(), [0.0, 0.0]
            self.send({"Event": "CalibrationDataFlipped", "Mount": "Demo"})
            self.send({"Event": "StartGuiding"})

    fresh = False
    cs, sn = math.cos(.5), math.sin(.5)
    sent = 0

    def _guide(self):
        k = settle = 0
        while not self.stop:
            time.sleep(self.m.dt / self.speed)
            if self.gate and self.gate():
                continue
            with self.lock:
                k += 1
                if self.dither and k % self.dither == 0:
                    for i in (0, 1):
                        self.m.pos[i] += self.m.r.uniform(-4, 4)
                    self.on_dither()
                    self.fresh = True
                    self.send({"Event": "GuidingDithered", "dx": 1, "dy": 1})
                    self.send({"Event": "SettleBegin"})
                    settle = 8
                e = self.m.measure()
                # like PHD2's fast recenter: the first move after a dither is the full distance
                c = list(e) if self.fresh else [a.step(x) for a, x in zip(self.alg, e)]
                self.fresh = False
                ev = dict(Event="GuideStep", Frame=k, Time=round(self.m.t, 3), Mount="Demo", dx=round(e[0] * self.cs - e[1] * self.sn, 3),
                          dy=round(e[0] * self.sn + e[1] * self.cs, 3), RADistanceRaw=round(e[0], 3),
                          DECDistanceRaw=round(e[1], 3), RADistanceGuide=round(c[0], 3), DECDistanceGuide=round(c[1], 3),
                          StarMass=200 if self.fade else 1000 + self.m.r.gauss(0, 40), SNR=28)
                for n, x in (("RA", c[0]), ("DEC", c[1])):
                    if x:
                        ev[n + "Duration"] = max(1, round(abs(x) * 400))
                self.sent += 1
                self.send(ev)
                if settle:
                    settle -= 1
                    if not settle:
                        self.on_settled()
                    self.send({"Event": "SettleDone", "Status": 0} if not settle else {"Event": "Settling", "Distance": 1})
                for i in (0, 1):
                    self.m.correct(i, c[i])
                self.m.tick()

    def close(self):
        self.stop = True
        self.srv.close()
