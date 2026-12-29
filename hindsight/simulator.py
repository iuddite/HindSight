"""A pretend mount with known faults. Used by the tests and by demo mode."""
import math
import random
from .engine import ALGOS, Frame, Gear


class SlackGear:
    """A wide gap that only sometimes matters: in some spells the axis follows the gear
    both ways, in others a reversal has to cross the whole gap."""

    def __init__(self, gap, lag, r, stay=.75, stick=.45, soft=.6):
        self.g, self.r, self.stay, self.stick = Gear((gap, lag), 0.0), r, stay, stick
        self.soft, self.z = soft, 0.0         # small moves always get through, like a slight spring
        self.follow, self.quiet = True, 0

    def push(self, c):
        if abs(c) < 1.0:
            self.quiet += 1
        else:                                 # a new spell can only begin with a new dither
            if self.quiet > 10 and self.r.random() > self.stay:
                self.follow = self.r.random() > self.stick
            self.quiet = 0
        if self.follow:
            self.g.pipe += c
            m = self.g.pipe * (1 - self.g.lag)
            self.g.pipe -= m
            return m
        z = min(max(self.z + c, 0.0), self.soft)
        give, self.z = z - self.z, z
        return give + self.g.push(c - give)


class Mount:
    """Periodic error, drift, wander, backlash and seeing, all in guide px."""

    def __init__(self, seed=1, dt=2.0, seeing=0.18, pe=1.6, period=478.7, drift=(0.002, 0.004),
                 wander=0.03, backlash=(0.0, 0.0), lag=(0.0, 0.0), slack=0.0):
        self.r = random.Random(seed)
        self.__dict__.update(dt=dt, seeing=seeing, pe=pe, period=period, rate=drift,
                             wander=wander, gear=[Gear((b, l)) for b, l in zip(backlash, lag)])
        self.t, self.pos, self.w = 0.0, [0.0, 0.0], [0.0, 0.0]
        if slack:
            self.gear[1] = SlackGear(slack, lag[1], random.Random(seed + 99))
        self.path = self._path()

    def _path(self):
        s = [0.0, 0.0]
        w = 2 * math.pi / self.period
        s[0] = self.pe * (math.sin(w * self.t) + .25 * math.sin(2 * w * self.t + 1)
                          + .10 * math.sin(2 * math.pi * self.t / 122 + 2))
        return [s[i] + self.rate[i] * self.t + self.w[i] for i in (0, 1)]

    def correct(self, axis, c):
        self.pos[axis] -= self.gear[axis].push(c)

    def tick(self, dt=None):
        self.t += dt or self.dt
        for i in (0, 1):
            self.w[i] += self.r.gauss(0, self.wander)
        new = self._path()
        for i in (0, 1):
            self.pos[i] += new[i] - self.path[i]
        self.path = new

    def measure(self):
        # longer exposures average the seeing out
        s = self.seeing * math.sqrt(2.0 / self.dt)
        return tuple(p + self.r.gauss(0, s) for p in self.pos)


def run(mount, algos, n, dither=0, da=3.0):
    """Guide for n frames; algos = ((name, params), (name, params) or None for Dec off)."""
    alg = [ALGOS[a[0]](a[1]) if a else None for a in algos]
    out, settle, brk = [], 0, True
    for k in range(n):
        if dither and k and k % dither == 0:
            for i in (0, 1):
                if alg[i]:
                    mount.pos[i] += mount.r.uniform(-da, da)
            settle, brk = 8, True
        e = mount.measure()
        c = [a.step(x) if a else 0.0 for a, x in zip(alg, e)]
        out.append(Frame(mount.t, e, tuple(c), 30, 1000, ok=settle == 0, brk=brk, dith=brk and k > 0))
        brk = False
        settle = max(0, settle - 1)
        for i in (0, 1):
            mount.correct(i, c[i])
        mount.tick()
    return out
