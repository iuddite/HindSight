"""Dec after dithers: measure the trouble, and steer PHD2 through it.

What goes wrong: a dither asks Dec to reverse. The first pulses only turn the
gears across the backlash gap, so the star does not move and PHD2 keeps pushing.
When the gears finally engage, the pulses still in the pipeline carry the star
past the target, and Dec has to cross the gap again to come back.

Planner fixes it with the one control PHD2 gives us between frames, Dec
aggression: full strength while crossing the gap, then off while the mount
catches up, then gentle until settled.
"""
from .engine import ALGOS, FREE, Gear, rms
import random

LONGEST = 20             # frames the planner may stay in charge
LOOK = 40                # frames examined after a dither


class Planner:
    def __init__(self, gear, base, noise):
        self.g = Gear((gear.gap, gear.lag), gear.at, gear.pipe)
        self.base, self.noise = base, max(noise, .05)
        self.k = self.calm = 0
        self.done = False

    def step(self, e, c):
        """After a frame with offset e and correction c -> aggression for the next frame."""
        g, self.k = self.g, self.k + 1
        nxt = e - g.push(c)                   # where the star should be next frame
        need = nxt - g.pipe                   # what is left once the lag has played out
        self.calm = self.calm + 1 if abs(need) < 2.5 * self.noise and abs(e) < 3 * self.noise else 0
        if self.calm >= 3 or self.k >= LONGEST:
            self.done = True
            return self.base
        if abs(nxt) < 2 * self.noise + .1:
            return self.base * .5
        if abs(need) < self.noise:
            return 0.0
        # Aim a little short of the measured gap: arriving gently beats overshooting
        want = need + .85 * ((g.gap - g.at) if need > 0 else -g.at)
        return max(0.0, min(1.0, want / nxt))


def usable(algo, params):
    return algo in ("ResistSwitch", "Hysteresis") and "aggression" in params


def recover(e0, c0, gear, algo, params, noise, drift=0.0, assist=False, n=LOOK, seed=0):
    """Imitate a recovery from offset e0 with first move c0."""
    r, a, g = random.Random(seed), ALGOS[algo](params), Gear((gear.gap, gear.lag), gear.at, gear.pipe)
    for _ in range(10):
        a.step(r.gauss(0, noise))
    p = Planner(gear, params["aggression"], noise) if assist else None
    pos, out = e0, []
    for k in range(n):
        x = pos + (r.gauss(0, noise) if k else 0.0)
        out.append(x)
        c = c0 if k == 0 else a.step(x)
        pos += drift - g.push(c)
        if p and not p.done:
            a.a = p.step(x, c)
    return out


def judge(e, tol, hold=6):
    """-> (frames until Dec has come inside tol and stays there for `hold` frames, overshoot px).
    Same idea as N.I.N.A.'s settle test. Later wander is ordinary guiding, not the dither."""
    s = 1 if e[0] > 0 else -1
    run, settle = 0, len(e)
    for k in range(len(e)):
        q = e[k:k + 2]
        run = run + 1 if abs(sum(q) / len(q)) <= tol else 0
        if run == hold:
            settle = k - hold + 1
            break
    return settle, max(0.0, max(-s * x for x in e[:25]))


def episodes(frames, mech=FREE):
    """Each Dec dither found in the data: how it went, and the gear state it started from."""
    fs, out = list(frames), []
    gear, st = Gear(mech), []
    for f in fs:
        st.append((gear.at, gear.pipe))
        gear.push(f.c[1])
    for i, f in enumerate(fs):
        if not f.dith:
            continue
        # the frame in flight when the dither came may still show the old position
        j = i if abs(f.e[1]) >= 1 or i + 1 >= len(fs) else i + 1
        run = []
        for q in fs[j:j + LOOK]:
            if q.brk and not q.mir and q is not fs[j] and q is not fs[i]:
                break
            run.append(q)
        if len(run) < 20 or abs(run[0].e[1]) < 1.0:
            continue
        e, s = [], 1                          # a turned dither comes in from the other side
        for q in run:
            s = -s if q.mir else s
            e.append(s * q.e[1])
        out.append(dict(at=j, e=e, c0=run[0].c[1], state=st[j], aid=any(q.aid for q in run[:8]), t=run[0].wall))
    return out


def study(frames, mech, algo, params, noise):
    """Summary of real recoveries, and what the assist would have done with the same dithers."""
    eps, tol = episodes(frames, mech), max(.6, 3 * noise)
    if not eps:
        return None

    def summary(runs):
        q = [judge(e, tol) for e in runs]
        n = len(q)
        return dict(n=n, settle=sum(x[0] for x in q) / n, over=sum(x[1] for x in q) / n,
                    rms=rms([v * v for e in runs for v in e[6:]])) if n else None
    r = dict(tol=tol, plain=summary([x["e"] for x in eps if not x["aid"]]), aided=summary([x["e"] for x in eps if x["aid"]]),
             traces=[[round(v, 2) for v in x["e"]] + [x["aid"]] for x in eps[-24:]])
    if usable(algo, params) and mech != FREE:
        def imit(assist):
            return summary([recover(x["e"][0], x["c0"], Gear(mech, *x["state"]), algo, params, noise, 0.0, assist, len(x["e"]), i)
                            for i, x in enumerate(eps)])
        r["model"], r["assist"] = imit(False), imit(True)
    return r
