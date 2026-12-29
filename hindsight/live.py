"""Live tuner: watches PHD2, judges settings by replay, changes them only when allowed."""
import json
import os
import statistics
import threading
import time
from . import dither, engine as en, slack
from .analysis import analyse, words
from .nina import Nina
from .phd2 import Client, PHD2Error

HOME = os.path.join(os.path.expanduser("~"), ".hindsight")
WINDOW = 600             # frames used for a decision
TRIAL_MIN, TRIAL_LEN = 60, 150
TURN_WALK = 120.0        # arcsec the turned dithers may shift the framing before one is let through
AX = ("ra", "dec")
NM = ("RA", "Dec")


def load(name, d):
    try:
        with open(os.path.join(HOME, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def save(name, v):
    os.makedirs(HOME, exist_ok=True)
    tmp = os.path.join(HOME, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(v, f, indent=1)
    os.replace(tmp, os.path.join(HOME, name))


class Live:
    def __init__(self, host="127.0.0.1", port=4400, imaging=None, nina=None):
        self.host, self.port, self.imaging = host, port, imaging or {}
        self.lock = threading.RLock()
        self.c = None
        self.mode = "advise"                  # "advise" never writes to PHD2
        self.status, self.state = "Waiting for PHD2", "Stopped"
        self.assist = False                   # steer Dec aggression while dithers settle
        self.log, self.todo = [], []
        self.subs, self.inbox = [], []
        self.painter = None
        self.led_by_nina = self.led_by_phd2 = self.seen = 0
        self.nina = Nina(nina[0], nina[1], lambda n, d: self.inbox.append((n, d))) if nina else None
        self.stop = self.working = False
        self.reset_night()

    def reset_night(self):
        self.frames, self.result, self.tally = [], None, []
        self.profile, self.scale, self.exposure, self.dec_mode = "", 1.0, 0.0, "Auto"
        self.algo, self.params, self.orig = ["", ""], [{}, {}], [{}, {}]
        self.epoch, self.trial, self.rest = [0, 0], [None, None], [0, 0]
        self.settling, self.brk, self.cloud, self.mass = False, True, 0, []
        self.count = self.scored = 0
        self.why = ["", ""]
        self.ready, self.aided_now, self.recover_marker = False, 0.0, getattr(self, "recover_marker", None)
        self.rate = {}
        self.dec_rate, self.angle, self.side = 0.0, None, ""
        self.sides, self.recalled = {}, set()
        self.mech, self.mech_at = [en.FREE, en.FREE], -999
        self.plan, self.dith, self.blc = None, False, []
        self.pending = [None, None]
        self.slack, self.watch, self.walk, self.geo, self.mir = slack.Slack(), None, 0.0, [], False
        self.turns = dict(dithers=0, stuck=0, turned=0, worked=0, unsettled=0)
        self.due, self.rounds, self.window = False, 0, False
        self.orig_algo = ["", ""]

    def say(self, kind, text):
        e = dict(t=time.strftime("%H:%M"), kind=kind, text=text)
        with self.lock:
            self.log.append(e)
            del self.log[:-300]
        try:
            os.makedirs(HOME, exist_ok=True)
            with open(os.path.join(HOME, "journal.txt"), "a", encoding="utf-8") as f:
                f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
        except OSError:
            pass

    # ------------------------------------------------------------ connection
    def run(self):
        self.recover_marker = load("assist.json", None)
        if self.nina:
            threading.Thread(target=self.nina.run, daemon=True).start()
        while not self.stop:
            try:
                self.c = Client(self.host, self.port)
            except OSError:
                self.status = "Waiting for PHD2 at %s" % self.host
                time.sleep(3)
                continue
            self.status = "Connected"
            self.working, self.brk = False, True
            try:
                self.setup()
                self.loop()
            except PHD2Error as e:
                self.say("warn", "Lost touch with PHD2: %s" % e)
            except Exception as e:            # keep the night going whatever happens
                self.say("warn", "Internal error, reconnecting: %r" % e)
            self.plan = None
            self.c.close()
            self.status = "Waiting for PHD2 at %s" % self.host
            time.sleep(2)

    def busy(self):
        return self.working or not self.c or self.c.events.qsize() > 0

    def ask(self, method, *p, default=None):
        try:
            return self.c.call(method, *p)
        except PHD2Error:
            if not self.c.alive:
                raise
            return default

    def read_settings(self):
        algo, params = ["", ""], [{}, {}]
        for i in (0, 1):
            algo[i] = str(self.ask("get_algo_param", AX[i], "algorithmName", default="") or "")
            cls = en.ALGOS.get(algo[i])
            if cls:
                p = {k: self.ask("get_algo_param", AX[i], k) for k in cls.keys}
                params[i] = {k: float(v) for k, v in p.items()} if None not in p.values() else {}
        return algo, params

    def setup(self):
        prof = self.ask("get_profile", default={}) or {}
        name = prof.get("name", "Default")
        scale = float(self.ask("get_pixel_scale", default=1.0) or 1.0)
        exp = (self.ask("get_exposure", default=0) or 0) / 1000.0
        dec = self.ask("get_dec_guide_mode", default="Auto") or "Auto"
        self.mend()
        if self.plan:                         # our own temporary changes, not the user's
            return
        algo, params = self.read_settings()
        with self.lock:
            if self.ready and (name, scale, exp) != (self.profile, self.scale, self.exposure):
                self.say("info", "Equipment, scale or exposure changed, so starting fresh")
                keep = (self.orig, self.orig_algo) if name == self.profile else None
                self.reset_night()
                if keep:                      # same rig: "your settings" are still the ones first seen
                    self.orig, self.orig_algo = keep
                    self.ready, self.algo, self.params = True, algo, params
            self.profile, self.scale, self.exposure, self.dec_mode = name, scale, exp, dec
            self.state = self.ask("get_app_state", default="Stopped") or "Stopped"
            fresh = not self.ready
            changed = algo != self.algo or params != self.params
            self.algo, self.params = algo, params
            if fresh:
                self.orig = [dict(p) for p in params]
                self.orig_algo = list(algo)
                self.ready = True
                self.say("info", "Connected to profile \u201c%s\u201d. Your starting settings are saved." % name)
                self.backup()
            elif changed:
                self.manual()
        self.check_side()

    def backup(self):
        b = load("originals.json", {})
        b.setdefault(self.profile, []).append(dict(when=time.strftime("%Y-%m-%d %H:%M"), algo=self.algo, params=self.orig))
        b[self.profile] = b[self.profile][-20:]
        try:
            save("originals.json", b)
        except OSError:
            self.say("warn", "Could not save a copy of your settings, so staying in advise mode")
            self.mode = "advise"

    def manual(self):
        """Someone else changed the settings: accept them and start judging afresh."""
        n = len(self.frames)
        self.epoch, self.trial, self.rest = [n, n], [None, None], [n + 60, n + 60]
        self.say("info", "Settings were changed in PHD2. Using those from now on.")

    # ------------------------------------------------------------ events
    def loop(self):
        while not self.stop:
            try:
                ev = self.c.events.get(timeout=1)
            except Exception:
                ev = None
            self.tick()
            while self.todo:
                fn = self.todo.pop(0)
                fn()
            if ev is None:
                continue
            if ev["Event"] == "_Closed":
                self.say("warn", "PHD2 closed the connection")
                return
            self.working = True
            self.event(ev)
            self.working = False

    def event(self, ev):
        k = ev["Event"]
        if k == "GuideStep":
            self.step(ev)
        elif k in ("SettleBegin", "Settling"):
            self.settling = True
        elif k == "SettleDone":
            self.turns["unsettled"] += bool(ev.get("Status"))
            self.settling, self.window = False, True   # the next sub is about to start: a good moment
        elif k == "GuidingDithered":
            self.brk = self.dith = True
            self.watch = slack.Watch(self.slack) if self.dec_mode.lower() == "auto" else None
            self.begin_assist()
        elif k in ("LockPositionSet", "StarLost", "StartGuiding", "Paused", "Resumed", "LockPositionLost"):
            self.brk = True
            if k == "StartGuiding":
                self.state, self.mass, self.settling = "Guiding", [], False
                self.slack, self.watch = slack.Slack(), None   # a slew moves the gears: forget the contacts
                self.check_side()
            elif k == "StarLost":
                self.end_assist()
                self.state = "LostLock"
            elif k == "Paused":
                self.state = "Paused"
        elif k == "StarSelected":
            self.mass, self.brk = [], True
        elif k == "AppState":
            self.state = ev.get("State", self.state)
        elif k in ("GuidingStopped", "LoopingExposures", "StartCalibration", "LoopingExposuresStopped"):
            self.state = dict(GuidingStopped="Stopped", LoopingExposures="Looping", StartCalibration="Calibrating").get(k, "Stopped")
            self.brk = True
            self.end_assist()
        elif k == "CalibrationDataFlipped":
            self.check_side()
        elif k == "ConfigurationChange":
            self.setup()

    def step(self, ev):
        self.state = "Guiding"
        mass, snr = ev.get("StarMass", 0) or 0, ev.get("SNR", 0) or 0
        ref = statistics.median(self.mass) if len(self.mass) >= 20 else 0
        dim = (ref and mass < .5 * ref) or (0 < snr < 6)
        self.cloud = self.cloud + 1 if dim else 0
        if self.cloud == 5:
            self.say("warn", "Star has faded, probably cloud. Holding settings.")
        if not dim or self.cloud > 200:
            self.mass = (self.mass + [mass])[-120:]

        def corr(ax):
            d, ms = ev.get(ax + "DistanceGuide", 0) or 0, ev.get(ax + "Duration", 0) or 0
            if ax == "DEC" and self.dec_rate:
                extra = ms - abs(d) / self.dec_rate
                if ms and extra > 30 and extra * self.dec_rate > .1:
                    self.blc = (self.blc + [extra])[-20:]   # PHD2 is adding its own backlash pulse
                return en.applied(d, ms, self.dec_rate)
            lim = ev.get("RALimited" if ax == "RA" else "DecLimited", False)
            if ms > 60 and d and not lim:
                self.rate[ax] = abs(d) / ms
            return en.applied(d, ms, self.rate.get(ax, 0) if lim else 0)
        f = en.Frame(ev.get("Time", 0), (ev.get("RADistanceRaw", 0), ev.get("DECDistanceRaw", 0)),
                     (corr("RA"), corr("DEC")), snr, mass, ok=not self.settling and not dim and not self.plan and not self.hold(),
                     brk=self.brk, dith=self.dith, wall=time.time(), aid=bool(self.plan) or self.mir, mir=self.mir)
        self.slack.add(f.e[1], f.c[1], f.brk)
        self.geo = (self.geo + [(ev.get("dx", 0), ev.get("dy", 0), f.e[0], f.e[1])])[-80:]
        self.brk = self.dith = self.mir = False
        if self.watch:
            self.look(f, dim)
        if self.plan:
            self.steer(f)
        with self.lock:
            self.frames.append(f)
        self.count += 1
        self.seen += 1
        if self.count % 30 == 0:
            self.due = True
        # Heavy sums wait until a dither is over: the assist must answer within one exposure
        if self.due and not self.plan and not self.settling:
            self.due = False
            self.decide()
            self.rounds += 1
            if (self.rounds % 3 == 0 or self.result is None) and not (self.painter and self.painter.is_alive()):
                self.painter = threading.Thread(target=self.refresh, daemon=True)
                self.painter.start()

    # ------------------------------------------------------------ dither assist
    def look(self, f, dim):
        """Follow a dither. When Dec is stuck and the other way is free, turn it round."""
        w = self.watch
        if dim:
            self.watch = None
            return
        turn = w.step(f.e[1], f.c[1])
        if w.turned:
            w.after += 1
            if abs(f.e[1]) < .5 * abs(w.d):
                self.turns["worked"] += 1
                self.watch = None
            elif w.after > 8:
                self.watch = None
            return
        if turn and self.assist and self.c.events.qsize() <= 1:
            d = f.e[1] + w.d
            if abs(self.walk + d) * self.scale > max(TURN_WALK, 2.2 * abs(w.d) * self.scale):
                self.say("info", "Dec is stuck, but turning more dithers round would shift your framing too far. Letting it cross.")
                w.k = 99
            elif self.shift_dec(d):
                self.walk += d
                w.turned, w.after = True, 0
                self.mir = True
                self.turns["turned"] += 1
        if w.k >= 13:
            self.turns["dithers"] += bool(w.d)
            self.turns["stuck"] += w.stuck and bool(w.d)
            self.watch = None
        elif w.turned:
            self.turns["dithers"] += 1
            self.turns["stuck"] += 1

    def shift_dec(self, d):
        """Move PHD2's lock position by d px along Dec only. -> True when done."""
        # Learn how camera x, y maps to RA and Dec from recent frames, so no sign or
        # rotation convention has to be assumed.
        g = [q for q in self.geo if q[0] or q[1]]
        sx, sy, xy = sum(q[0] ** 2 for q in g), sum(q[1] ** 2 for q in g), sum(q[0] * q[1] for q in g)
        det = sx * sy - xy * xy
        if len(g) < 20 or det <= 1e-6 * sx * sy:
            return False

        def fit(k):
            bx, by = sum(q[0] * q[k] for q in g), sum(q[1] * q[k] for q in g)
            return (bx * sy - by * xy) / det, (by * sx - bx * xy) / det
        r, p = fit(2), fit(3)
        miss = max(abs(r[0] * q[0] + r[1] * q[1] - q[2]) + abs(p[0] * q[0] + p[1] * q[1] - q[3]) for q in g)
        m = r[0] * p[1] - r[1] * p[0]
        if miss > .1 or abs(m) < .5:
            return False
        vx, vy = -r[1] * d / m, r[0] * d / m
        try:
            self.end_assist()
            at = self.c.call("get_lock_position", timeout=2)
            if not at or abs(d) > 15:
                return False
            self.c.call("set_lock_position", at[0] + vx, at[1] + vy, True, timeout=2)
            return True
        except PHD2Error as e:
            self.say("warn", "Could not turn the dither round: %s" % e)
            return False

    def assist_block(self):
        """Why the assist cannot run, or "" when it can."""
        if self.dec_mode.lower() != "auto":
            return "Needs Dec guiding set to Auto"
        return ""

    def eases(self):
        """Should aggression also be steered? Only for a small, steady gap."""
        return (dither.usable(self.algo[1], self.params[1]) and self.mech[1][0] * self.scale >= 1.0
                and not (len(self.blc) >= 3 and statistics.median(self.blc) * self.dec_rate > .15 * self.mech[1][0]))

    def begin_assist(self):
        if not self.assist or self.plan or self.assist_block() or not self.eases():
            return
        try:                                  # so a crash or power cut cannot leave a temporary value behind
            save("assist.json", dict(profile=self.profile, base=self.params[1]["aggression"]))
        except OSError:
            return
        g = en.Gear(self.mech[1])
        for f in self.frames[-1500:]:
            g.push(f.c[1])
        noise = en.jitter(en.segments(self.frames[-WINDOW:], 1, self.mech[1]))
        self.plan, self.aided_now = dither.Planner(g, self.params[1]["aggression"], noise), self.params[1]["aggression"]

    def steer(self, f):
        a = round(self.plan.step(f.e[1], f.c[1]), 2)
        if self.plan.done:
            return self.end_assist()
        if self.c.events.qsize() > 1:         # catching up: this answer is already out of date
            return
        if abs(a - self.aided_now) >= .03:
            try:
                self.c.call("set_algo_param", "dec", "aggression", a, timeout=2)
                self.aided_now = a
            except PHD2Error as e:
                self.say("warn", "Dither assist stopped: %s" % e)
                self.end_assist()

    def end_assist(self):
        if not self.plan:
            return
        base = self.plan.base
        for _ in range(3):
            try:
                self.c.call("set_algo_param", "dec", "aggression", base)
                if abs(self.c.call("get_algo_param", "dec", "aggression") - base) < 2e-3:
                    self.clear_marker()
                    break
            except PHD2Error:
                pass
        else:
            self.say("warn", "Could not put Dec aggression back to %d%%. Will retry on reconnect." % round(base * 100))
            self.recover_marker = load("assist.json", None)
        self.plan = None

    def clear_marker(self):
        self.recover_marker = None
        try:
            os.remove(os.path.join(HOME, "assist.json"))
        except OSError:
            pass

    def mend(self):
        """Undo a temporary Dec aggression left by a crash or lost connection."""
        m = self.recover_marker
        if self.plan or not m:
            return
        prof = (self.ask("get_profile", default={}) or {}).get("name")
        if prof == m.get("profile"):
            self.c.call("set_algo_param", "dec", "aggression", float(m["base"]))
            self.say("undo", "Put Dec aggression back to %d%% after an interrupted dither" % round(m["base"] * 100))
            self.clear_marker()

    def set_assist(self, on):
        if on != self.assist:
            self.assist = on
            self.say("info", "Dither assist is on" if on else "Dither assist is off")
            if not on:
                self.todo.append(self.end_assist)

    def finish(self):
        """Clean stop: leave no temporary value in PHD2."""
        if self.plan and self.c:
            self.end_assist()
        self.stop = True

    # ------------------------------------------------------------ N.I.N.A. and meridian flips
    def hold(self):
        n = self.nina
        return bool(n and n.connected and (n.focusing or n.flipping))

    def tick(self):
        while self.inbox:
            name, d = self.inbox.pop(0)
            if name == "_CONNECTED":
                self.say("info", "N.I.N.A. connected")
                self.check_side()
            elif name == "_LOST":
                self.say("info", "N.I.N.A. link lost. Carrying on with PHD2 alone.")
            elif name == "MOUNT-BEFORE-FLIP":
                self.say("info", "Meridian flip starting. Tuning is on hold.")
                self.end_assist()
                self.trial, self.pending = [None, None], [None, None]
            elif name == "MOUNT-AFTER-FLIP":
                self.check_side()
            elif name == "IMAGE-SAVE":
                self.sub(d.get("ImageStatistics") or {})
        for i in (0, 1):                      # changes that were waiting for a gap between subs
            p = self.pending[i]
            if p and len(self.frames) - p["at"] > 400:
                self.pending[i] = None
            elif p and not self.plan and not self.settling and (self.window or not (self.nina and self.nina.connected and self.nina.exposing)):
                self.pending[i] = None
                self.apply(i, p["params"], p["gain"])

        if not self.plan:
            self.window = False

    def sub(self, s):
        if str(s.get("ImageType", "LIGHT")).upper() != "LIGHT":
            return
        t = float(s.get("ExposureTime") or 0)
        a, b = self.nina.window(t)
        e = [f.e[0] ** 2 + f.e[1] ** 2 for f in self.frames[-4000:] if a <= f.wall <= b]

        def num(k):
            v = s.get(k)
            return float(v) if isinstance(v, (int, float)) and v == v else 0.0
        self.subs = (self.subs + [dict(t=time.strftime("%H:%M"), exp=t, filter=str(s.get("Filter") or ""), hfr=num("HFR"),
                                       stars=int(num("Stars")), rms=en.rms(e) * self.scale if len(e) >= 3 else 0.0, side=self.side)])[-400:]

    def check_side(self):
        """Notice a meridian flip from N.I.N.A.'s pier side or PHD2's calibration turning by half a circle."""
        cal = self.ask("get_calibration_data", default={}) or {}
        ang, known = cal.get("xAngle"), (self.nina.side if self.nina and self.nina.connected else "")
        self.dec_rate = float(cal.get("yRate") or 0) / 1000
        turned = False
        if ang is not None:
            if self.angle is not None:
                turned = abs(abs((ang - self.angle + 180) % 360 - 180) - 180) < 25
            self.angle = ang
        old, now = self.side, time.time()
        # PHD2 and N.I.N.A. report the same flip at different moments, and the user may
        # recalibrate afterwards. Whichever speaks first moves us; the other is then expected.
        if turned:
            if now - self.led_by_nina < 1800:
                self.led_by_nina = 0
                return
            if known and old in ("East", "West") and known != old:
                new = known
            else:
                new = {"East": "West", "West": "East", "after flip": ""}.get(old, "after flip")
                self.led_by_phd2 = now
        elif known and old in ("East", "West") and known != old:
            if now - self.led_by_phd2 < 60:
                return
            new, self.led_by_nina = known, now
        else:
            if known:
                self.side = known             # first time we learn the side: same data
            return
        self.change_side(new)

    def change_side(self, new):
        self.end_assist()
        with self.lock:
            self.sides[self.side] = dict(frames=self.frames, params=[dict(p) for p in self.params])
            back = self.sides.get(new)
            self.frames = back["frames"] if back else []
            n = len(self.frames)
            self.side, self.brk, self.settling = new, True, False
            self.epoch, self.trial, self.pending = [n, n], [None, None], [None, None]
            self.rest, self.scored, self.mech_at = [n, n], n, -999   # backlash is kept until re-measured
            self.result, self.count = None, 0
            self.recalled = set()
            self.slack, self.watch, self.walk = slack.Slack(), None, 0.0
        self.say("info", "Meridian flip: now on the %s side. Judging this side on its own data." % new if new in ("East", "West")
                 else "Meridian flip seen. Judging this side of the pier on its own data.")

    # ------------------------------------------------------------ memory between nights
    def memo(self, i):
        side = self.side if self.side in ("East", "West") else "any"
        return "|".join((self.profile, side, NM[i], self.algo[i], "%.2f" % self.exposure))

    def learn(self, i):
        try:
            m = load("learned.json", {})
            m[self.memo(i)] = dict(params=self.params[i], when=time.strftime("%Y-%m-%d"))
            save("learned.json", m)
        except OSError:
            pass

    def recall(self, i):
        """In auto mode, begin with what worked last time, on trial like any other change."""
        if i in self.recalled:
            return False
        self.recalled.add(i)
        m = load("learned.json", {}).get(self.memo(i))
        p = m and m.get("params")
        if not p or set(p) != set(self.params[i]) or all(abs(p[k] - self.params[i][k]) < 1e-3 for k in p):
            return False
        old = dict(self.params[i])
        if self.write(i, p):
            self.say("change", "%s: starting from what worked on %s: %s." % (NM[i], m.get("when", "an earlier night"), words(p, old)))
            self.trial[i] = dict(old=old, at=self.epoch[i])
            return True
        return False

    def apply(self, i, p, gain):
        old = dict(self.params[i])
        if self.write(i, p):
            self.say("change", "%s: %s. Expected about %d%% better." % (NM[i], words(p, old), round(gain * 100)))
            self.trial[i] = dict(old=old, at=self.epoch[i])

    # ------------------------------------------------------------ judgement
    def measure(self):
        """Gap and lag, refreshed now and then. Kept through a flip: same gears."""
        n = len(self.frames)
        if n - self.mech_at >= 60 or self.mech_at < 0:
            self.mech_at = n
            for i in (0, 1):
                if i and self.dec_mode.lower() == "off":
                    continue
                m = en.mechanics(self.frames[-2000:], i)
                if i:                         # wide, on-and-off slack is not a fixed gap
                    q = slack.summary(self.frames)
                    if q and q["size"]:
                        self.mech[1] = en.FREE
                        continue
                if m != en.FREE:
                    mine = self.frames[max(self.epoch[i], n - WINDOW):]
                    self.mech[i] = en.trusted(mine, i, self.algo[i], self.params[i], m)
        return self.mech

    def tunable(self, i):
        if self.algo[i] not in en.ALGOS or not self.params[i]:
            return "%s is left alone" % ({"GaussianProcess": "PPEC"}.get(self.algo[i], self.algo[i]) or "This axis")
        if i and self.dec_mode.lower() != "auto":
            return "Dec guiding is set to %s, so it is left alone" % self.dec_mode
        return ""

    def decide(self):
        if self.plan or self.hold():
            return
        n, mech = len(self.frames), self.measure()
        for i in (0, 1):
            g = mech[i]
            why = self.tunable(i)
            if why:
                self.why[i] = why
                continue
            if self.cloud:
                self.why[i] = "Waiting for the star to brighten"
                continue
            tr = self.trial[i]
            if tr:
                segs = en.segments(self.frames[tr["at"]:], i, g)
                new, old = en.actual(segs), en.replay(segs, self.algo[i], tr["old"], g)
                if len(new) < TRIAL_MIN:
                    self.why[i] = "Checking the last change (%d of %d frames)" % (len(new), TRIAL_LEN)
                    continue
                r = en.rms(new) / (en.rms(old) or 1)
                if r > 1.03 and en.confidence(new, old, 12) > .85:
                    self.say("undo", "%s: put back %s. The last change was %d%% worse on the same sky." % (NM[i], words(tr["old"], self.params[i]), round((r - 1) * 100)))
                    self.write(i, tr["old"])
                    self.trial[i], self.rest[i] = None, n + 400
                    continue
                if len(new) < TRIAL_LEN:
                    self.why[i] = "Checking the last change (%d of %d frames)" % (len(new), TRIAL_LEN)
                    continue
                if r < 1:
                    self.say("keep", "%s: change kept. It guided %d%% tighter than the old settings would have." % (NM[i], round((1 - r) * 100)))
                else:
                    self.say("keep", "%s: change kept, no real difference." % NM[i])
                self.trial[i] = None
                self.learn(i)
            if self.mode == "auto" and self.recall(i):
                continue
            if self.pending[i]:
                self.why[i] = "Change ready, waiting for the end of this sub"
                continue
            if n < self.rest[i]:
                self.why[i] = "Letting things settle before judging again"
                continue
            segs = en.segments(self.frames[-WINDOW:], i, g)
            mine = en.segments(self.frames[max(self.epoch[i], n - WINDOW):], i, g)
            act = en.actual(mine)
            if len(act) < TRIAL_MIN:
                self.why[i] = "Collecting data (%d of %d frames)" % (len(act), TRIAL_MIN)
                continue
            # The present settings must replay correctly over their own stretch
            if abs(en.rms(en.replay(mine, self.algo[i], self.params[i], g)) / (en.rms(act) or 1) - 1) > .12:
                self.why[i] = "Replay does not match what the mount did, so holding"
                continue
            a = self.advice(segs, i, g)
            self.why[i] = a["why"]
            if a["params"] and self.mode == "auto":
                if self.nina and self.nina.connected and self.nina.exposing:
                    self.pending[i] = dict(params=a["params"], gain=a["gain"], at=n)
                else:
                    self.apply(i, a["params"], a["gain"])
        self.score(mech)

    def advice(self, segs, i, g):
        # advise() compares with what happened, which may span two sets of settings,
        # so give it a window as if the present settings had run throughout.
        act, now = en.actual(segs), en.replay(segs, self.algo[i], self.params[i], g)
        if len(act) >= en.MIN_SCORED and self.epoch[i] > len(self.frames) - WINDOW:
            return en.advise(segs, self.algo[i], self.params[i], g, check=False)
        return en.advise(segs, self.algo[i], self.params[i], g)

    def score(self, mech):
        """Running tally: what happened against what your own settings would have done."""
        while len(self.frames) - self.scored >= 100:
            fr = self.frames[self.scored:self.scored + 100]
            self.scored += 100
            a = o = 0.0
            for i in (0, 1):
                segs = en.segments(fr, i, mech[i])
                if not segs:
                    a = 0
                    break
                sq = en.actual(segs)
                x = en.rms(sq)
                y = x
                if not self.tunable(i) and self.orig[i] and self.algo[i] == self.orig_algo[i] and self.params[i] != self.orig[i]:
                    y = en.rms(en.replay(segs, self.algo[i], self.orig[i], mech[i]))
                a, o = a + x * x, o + y * y
            if a:
                self.tally.append([time.strftime("%H:%M"), a ** .5 * self.scale, o ** .5 * self.scale])

    def head(self):
        """Index of the first frame guided with settings sent now (some may still be queued)."""
        return len(self.frames) + self.c.events.qsize()

    def write(self, i, p):
        """Send settings, then read them back. -> True when PHD2 holds what we asked for."""
        self.end_assist()                     # never mix a lasting change with a temporary one
        before = dict(self.params[i])
        try:
            for k, v in p.items():
                if abs(before.get(k, 1e9) - v) > 1e-9:
                    self.c.call("set_algo_param", AX[i], k, v)
        except PHD2Error as e:
            self.say("warn", "%s: PHD2 refused a change (%s)" % (NM[i], e))
        _, now = self.read_settings()
        self.params[i] = now[i] or before
        self.epoch[i] = self.head()
        return all(abs(self.params[i].get(k, 1e9) - v) < 2e-3 for k, v in p.items())

    # ------------------------------------------------------------ for the page
    def restore(self):
        def go():
            self.end_assist()                 # first, so no temporary value is read as yours
            self.pending, self.recalled = [None, None], {0, 1}
            for i in (0, 1):
                if self.orig[i] and self.algo[i] == self.orig_algo[i]:
                    self.write(i, self.orig[i])
                    self.trial[i], self.rest[i] = None, len(self.frames) + 60
            self.mode = "advise"
            self.say("undo", "Your starting settings are back. Switched to advise mode.")
        self.todo.append(go)

    def set_mode(self, m):
        if m in ("advise", "auto") and m != self.mode:
            self.mode = m
            self.say("info", "Auto-tune is on" if m == "auto" else "Auto-tune is off. Hindsight will only advise.")

    def refresh(self):
        with self.lock:
            fr = self.frames[-1500:]
        try:
            self.result = analyse(fr, self.scale, self.exposure, self.algo, self.params, self.dec_mode, self.imaging, list(self.mech),
                                  statistics.median(self.blc) if len(self.blc) >= 3 else 0.0, self.dec_rate, self.subs)
        except Exception as e:
            self.result = dict(error="Analysis failed: %r" % e)

    def snapshot(self):
        with self.lock:
            fr = self.frames[-300:]
            return dict(status=self.status, connected=bool(self.c and self.c.alive), state=self.state, mode=self.mode,
                        profile=self.profile, exposure=self.exposure, algo=self.algo, params=self.params, orig=self.orig,
                        settling=self.settling, cloud=self.cloud >= 5, why=self.why, log=self.log[-60:][::-1],
                        tally=self.tally[-150:], result=self.result, frames=len(self.frames),
                        assist=dict(on=self.assist, block=self.assist_block() if self.ready else "", busy=bool(self.plan or (self.watch and self.settling)), **self.turns),
                        side=self.side, subs=self.subs[-40:][::-1],
                        nina=dict(connected=self.nina.connected, exposing=self.nina.exposing, focusing=self.nina.focusing,
                                  flipping=self.nina.flipping, to_flip=self.nina.to_flip) if self.nina else None,
                        live=[[round(f.e[0] * self.scale, 2), round(f.e[1] * self.scale, 2), f.ok] for f in fr])
