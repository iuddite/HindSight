"""Hindsight engine: rebuild what the mount did, then replay other settings over it.

Every guide frame gives the star's offset e[k] and the correction c[k] PHD2 sent.
Adding all earlier corrections back,
        u[k] = e[k] + (c[0] + ... + c[k-1])
is the path the star would have taken with no guiding: mount error plus seeing.
Any settings can then be run over u, so rivals are judged on the SAME sky.
Corrections first pass through the mount's measured mechanics: a backlash gap,
and a lag, because gears keep moving for a frame or so after a big pulse.
Pure standard library, so it runs on old laptops and mini PCs.
"""
import math
import random
from statistics import median

WARM = 10          # frames used to fill an algorithm's memory before scoring
MIN_SEG = WARM + 15


# ---------------------------------------------------------------- PHD2 algorithms
# Behaviour follows PHD2's guide_algorithm_*.cpp; tests check it on real logs.
class Hysteresis:
    name = "Hysteresis"
    keys = ("aggression", "hysteresis", "minMove")

    def __init__(self, p):
        self.a, self.h, self.m = p["aggression"], p["hysteresis"], p["minMove"]
        self.last = 0.0

    def step(self, x):
        r = ((1.0 - self.h) * x + self.h * self.last) * self.a
        if -self.m < x < self.m:
            r = 0.0
        self.last = r
        return r


class ResistSwitch:
    name = "ResistSwitch"
    keys = ("aggression", "minMove", "fastSwitch")

    def __init__(self, p):
        self.a, self.m, self.fast = p["aggression"], p["minMove"], p.get("fastSwitch", 1)
        self.hist = [0.0] * 10
        self.side = 0

    def step(self, x):
        h, m = self.hist, self.m
        h.append(x)
        del h[0]
        if -m < x < m:
            return 0.0
        sx = (x > 0) - (x < 0)
        if self.fast and sx != self.side and abs(x) > 3.0 * m:
            self.side = 0
            h[:] = [0.0] * 7 + [x] * 3
        votes = 0
        for v in h:
            if v > m:
                votes += 1
            elif v < -m:
                votes -= 1
        sv = (votes > 0) - (votes < 0)
        if self.side == 0 or self.side == -sv:
            if abs(votes) < 3 or abs(h[9] + h[8] + h[7]) <= abs(h[0] + h[1] + h[2]):
                return 0.0
            self.side = sv
        return x * self.a if self.side == sx else 0.0


def _slope(v):
    n = len(v)
    mx, my = (n - 1) / 2.0, sum(v) / n
    return sum((i - mx) * (y - my) for i, y in enumerate(v)) / (n * (n * n - 1) / 12.0)


class Lowpass2:
    name = "Lowpass2"
    keys = ("aggressiveness", "minMove")          # aggressiveness is in percent

    def __init__(self, p):
        self.a, self.m = p["aggressiveness"] / 100.0, p["minMove"]
        self.hist, self.rej = [], 0

    def step(self, x):
        h = self.hist
        h.append(x)
        if len(h) > 10:
            del h[0]
        n = len(h)
        if n < 4:
            r = x * self.a
        elif abs(x) > 4.0 * self.m:
            r = x * self.a
            self.hist, self.rej = [], 0
        else:
            r = _slope(h) * n * self.a
            if x * r < 0:
                r = 0.0
        if abs(r) > abs(x):
            r = x * self.a
            self.rej += 1
            if self.rej > 3:
                self.hist, self.rej = [], 0
        else:
            self.rej = 0
        return 0.0 if abs(x) < self.m else r


class Lowpass:
    name = "Lowpass"
    keys = ("slopeWeight", "minMove")

    def __init__(self, p):
        self.w, self.m = p["slopeWeight"], p["minMove"]
        self.hist = [0.0] * 10

    def step(self, x):
        h = self.hist
        h.append(x)
        med = median(h)
        del h[0]
        r = med + self.w * _slope(h)
        if abs(r) > abs(x):
            r = x
        return 0.0 if abs(x) < self.m else r


ALGOS = {c.name: c for c in (Hysteresis, ResistSwitch, Lowpass2, Lowpass)}


# ---------------------------------------------------------------- data
class Frame:
    __slots__ = ("t", "e", "c", "snr", "mass", "ok", "brk", "dith", "wall", "aid", "mir")

    def __init__(self, t, e, c, snr=0.0, mass=0.0, ok=True, brk=False, dith=False, wall=0.0, aid=False, mir=False):
        self.t, self.e, self.c = t, e, c      # e, c: (ra, dec) in guide-camera px
        self.snr, self.mass = snr, mass
        self.ok = ok                          # False while settling / clouded
        self.mir = mir                        # first after we turned a dither round
        self.dith, self.wall, self.aid = dith, wall, aid   # first after a dither; clock time; assist was on
        self.brk = brk                        # lock point moved or frames lost before this one


def applied(dist, dur, rate):
    """Correction really sent, in px. dur in ms, rate in px/ms (0 = unknown).
    The pulse length is the truth: it can be shorter than asked (max-duration
    limit) or longer (PHD2's own backlash compensation)."""
    if dur <= 0 or dist == 0:
        return 0.0
    return math.copysign(dur * rate if rate > 0 else abs(dist), dist)


class Gear:
    """How one axis turns pulses into movement: a gap to cross, then a lag."""
    __slots__ = ("gap", "lag", "at", "pipe")

    def __init__(self, mech, at=None, pipe=0.0):
        self.gap, self.lag = mech
        self.at, self.pipe = self.gap / 2.0 if at is None else at, pipe

    def push(self, c):
        at = self.at + c
        if at > self.gap:
            self.pipe += at - self.gap
            at = self.gap
        elif at < 0:
            self.pipe += at
            at = 0.0
        self.at = at
        m = self.pipe * (1.0 - self.lag)
        self.pipe -= m
        return m


FREE = (0.0, 0.0)          # perfect gears


class Seg:
    """One unbroken stretch: raw offsets, unguided path, gear state at scoring start."""
    __slots__ = ("e", "u", "at", "pipe")

    def __init__(self, e, moves, state):
        self.e, self.u, (self.at, self.pipe) = e, [], state
        s = 0.0
        for a, b in zip(e, moves):
            self.u.append(a + s)
            s += b


def segments(frames, axis, mech=FREE):
    fs = list(frames)
    gear, mv, st = Gear(mech), [], []
    for f in fs:
        st.append((gear.at, gear.pipe))
        mv.append(gear.push(f.c[axis]))
    out, cur = [], []
    for i, f in enumerate(fs + [None]):
        if f is None or f.brk or not f.ok:
            if len(cur) >= MIN_SEG:
                out.append(Seg([fs[j].e[axis] for j in cur], [mv[j] for j in cur], st[cur[WARM]]))
            cur = []
        if f is not None and f.ok:
            cur.append(i)
    return out


# ---------------------------------------------------------------- replay
def replay(segs, algo, params, mech=FREE, every=1):
    """Squared error for each scored frame had these settings been in charge.

    every=n imitates an n-times longer exposure: the star position is averaged
    over n frames and a correction goes out only every n-th frame.
    """
    out, cls = [], ALGOS[algo]
    gap, keep = mech
    move = 1.0 - keep
    for s in segs:
        a, u, e = cls(params), s.u, s.e
        if every == 1:
            for x in e[:WARM]:
                a.step(x)
        moved = u[WARM] - e[WARM]             # start exactly where the real mount was
        at, pipe, acc, n = s.at, s.pipe, 0.0, 0
        for i in range(WARM, len(u)):
            x = u[i] - moved
            out.append(x * x)
            acc += x
            n += 1
            if n == every:                    # same as Gear.push, inlined for speed
                at += a.step(acc / n)
                if at > gap:
                    pipe += at - gap
                    at = gap
                elif at < 0:
                    pipe += at
                    at = 0.0
                acc, n = 0.0, 0
            m = pipe * move
            pipe -= m
            moved += m
    return out


def actual(segs):
    return [x * x for s in segs for x in s.e[WARM:]]


def rms(sq):
    return math.sqrt(sum(sq) / len(sq)) if sq else 0.0


def confidence(old, new, block=20, n=300, seed=1):
    """Share of block-bootstrap resamples in which `new` beats `old`."""
    d = [a - b for a, b in zip(old, new)]
    b = [sum(d[i:i + block]) for i in range(0, len(d) - block + 1, block)]
    if len(b) < 4:
        return 0.0
    r = random.Random(seed)
    return sum(sum(r.choices(b, k=len(b))) > 0 for _ in range(n)) / n


def jitter(segs):
    """Frame-to-frame star jitter (seeing + centroid noise), px rms.
    Second differences of the unguided path cancel drift and slow mount error."""
    d = [s.u[i - 1] - 2 * s.u[i] + s.u[i + 1] for s in segs for i in range(1, len(s.u) - 1)]
    return math.sqrt(sum(x * x for x in d) / len(d) / 6.0) if d else 0.0


def grid(algo, cur, noise):
    m = sorted({round(max(0.05, k * noise), 3) for k in (.3, .5, .75, 1, 1.25, 1.5, 2)}
               | ({cur["minMove"]} if cur else set()))
    ag = [.2, .3, .4, .5, .6, .7, .8, .9, 1.0]
    if algo == "Hysteresis":
        return [dict(aggression=a, hysteresis=h, minMove=x) for a in ag for h in (0, .1, .2, .35, .5) for x in m]
    if algo == "ResistSwitch":
        fs = cur.get("fastSwitch", 1) if cur else 1
        return [dict(aggression=a, minMove=x, fastSwitch=fs) for a in ag for x in m]
    if algo == "Lowpass2":
        return [dict(aggressiveness=a * 100, minMove=x) for a in ag for x in m]
    return [dict(slopeWeight=w, minMove=x) for w in (1, 2, 3, 5, 7, 10) for x in m]


def _dist(algo, p, q):
    span = dict(aggression=.5, hysteresis=.5, minMove=.3, aggressiveness=50, slopeWeight=5, fastSwitch=1)
    return sum(abs(p[k] - q[k]) / span[k] for k in ALGOS[algo].keys if k in p and k in q)


def tune(segs, algo, cur=None, mech=FREE):
    """Best settings on this data. Near-ties go to whatever is closest to `cur`,
    so settings never wander for the sake of a meaningless difference."""
    if not segs:
        return None
    sc = [(rms(replay(segs, algo, p, mech)), p) for p in grid(algo, cur, jitter(segs))]
    best = min(sc, key=lambda x: x[0])
    if cur:
        near = [x for x in sc if x[0] <= best[0] * 1.01]
        best = min(near, key=lambda x: _dist(algo, x[1], cur))
    return dict(rms=best[0], params=best[1])


STEP = dict(aggression=.2, hysteresis=.15, minMove=.15, aggressiveness=20, slopeWeight=2, fastSwitch=0)
MIN_GAIN, MIN_CONF, MIN_SCORED = 0.03, 0.95, 150


def advise(segs, algo, cur, mech=FREE, check=True):
    """The careful version of tune(), used before touching a real mount.
    -> dict(params, gain, conf, why). params is None when the answer is "leave it"."""
    act = actual(segs)
    no = dict(params=None, gain=0.0, conf=0.0)
    if len(act) < MIN_SCORED:
        return dict(no, why="Collecting data (%d of %d frames)" % (len(act), MIN_SCORED))
    now = replay(segs, algo, cur, mech)
    if check and abs(rms(now) / (rms(act) or 1) - 1) > 0.12:
        return dict(no, why="Replay does not match what the mount did, so no advice")
    t = tune(segs, algo, cur, mech)["params"]
    # Take a limited step towards the best settings, then judge that step itself.
    q = {}
    for k in ALGOS[algo].keys:
        d = max(-STEP[k], min(STEP[k], t[k] - cur[k]))
        q[k] = round(cur[k] + d, 3)
    new = replay(segs, algo, q, mech)
    gain = 1 - rms(new) / (rms(now) or 1)
    if gain < MIN_GAIN:
        return dict(no, gain=max(gain, 0), why="Current settings are already close to the best")
    conf = confidence(now, new)
    # It has to win early in the window and late in it, not just on average.
    third = len(now) // 3
    parts = [rms(new[i * third:(i + 1) * third]) <= 1.01 * rms(now[i * third:(i + 1) * third]) for i in range(3)]
    if conf < MIN_CONF or not all(parts):
        return dict(no, gain=gain, conf=conf, why="A change might help, but the evidence is not consistent yet")
    return dict(params=q, gain=gain, conf=conf, why="Better on the same sky")


# ---------------------------------------------------------------- diagnostics
def mechanics(frames, axis):
    """Measure gap and lag from ordinary guiding: the right pair makes the
    unguided path smoothest. -> (gap px, lag 0..0.8)"""
    fs = list(frames)
    if len(fs) < 120:
        return FREE
    e, c, j = [f.e[axis] for f in fs], [f.c[axis] for f in fs], [0]
    for f in fs[1:]:
        j.append(j[-1] + (1 if f.brk else 0))
    ks = {w: [k for k in range(w, len(e) - w - 1) if j[k - w] == j[k + w + 1]] for w in (1, 3)}
    if len(ks[3]) < 80:
        return FREE
    seen = {}

    def rough(gap, lag):
        if (gap, lag) not in seen:
            gear, S = Gear((gap, lag)), [0.0]
            for v in c:
                S.append(S[-1] + gear.push(v))
            tot = 0.0
            for w, kk in ks.items():
                d = [e[k + 1 + w] - e[k - w] + S[k + 1 + w] - S[k - w] for k in kk]
                m = sum(d) / len(d)
                tot += sum((x - m) ** 2 for x in d) / len(d)
            seen[gap, lag] = tot
        return seen[gap, lag]

    def best(gaps, lags):
        return min((rough(g, l), g, l) for g in gaps for l in lags)
    lags = (0.0, .3, .5, .7)
    gap = 0.0
    big = sum(1 for x in c if abs(x) > 1.0)   # large moves, mostly dithers: the only solid evidence
    if axis == 1 and big >= 8:
        top = max(1.0, min(16.0, sum(abs(x) for x in c)))
        r, g, l = best([top * i / 24 for i in range(25)], (0.0, .4))
        st = top / 24
        r, g, l = best([max(0.0, g + st * i / 4) for i in range(-4, 5)], lags)
        # A gap must beat "no gap" clearly, and also beat "the axis never moves at
        # all", which is what a plain wandering axis would favour.
        if r < .75 * best([0.0], lags)[0] and r < .55 * rough(1e9, 0.0):
            gap = g
    if big < 12:
        return gap, 0.0
    r, _, l = best([gap], [i / 10 for i in range(9)])
    return gap, (l if r < .9 * rough(gap, 0.0) else 0.0)


def trusted(frames, axis, algo, params, mech):
    """Use measured mechanics only if replaying the real settings through them still
    lands on the real result; otherwise fall back to perfect gears."""
    if mech == FREE or algo not in ALGOS or not params:
        return mech
    def miss(m):
        s = segments(frames, axis, m)
        a = rms(actual(s))
        return abs(rms(replay(s, algo, params, m)) / a - 1) if a else 0.0
    return mech if miss(mech) < max(.06, 1.5 * miss(FREE)) else FREE


def bridge(frames, axis, mech=FREE):
    """Unguided path joined across dithers (each jump removed by matching ends)."""
    fs, t, u, s, off = list(frames), [], [], 0.0, 0.0
    raw = []
    gear = Gear(mech)
    for f in fs:
        raw.append(f.e[axis] + s)
        s += gear.push(f.c[axis])
    for i, f in enumerate(fs):
        if f.brk and i:
            a, b = raw[max(0, i - 4):i], raw[i:i + 4]
            off += sum(a) / len(a) - sum(b) / len(b)
        t.append(f.t)
        u.append(raw[i] + off)
    return t, u


def drift(t, y):
    n = len(t)
    if n < 20:
        return 0.0
    mt, my = sum(t) / n, sum(y) / n
    d = sum((a - mt) ** 2 for a in t)
    return sum((a - mt) * (b - my) for a, b in zip(t, y)) / d if d else 0.0


def spectrum(t, y, n=110):
    """[(period s, amplitude px)] of the unguided path after removing drift."""
    if len(t) < 60:
        return []
    k = max(1, len(t) // 900)                 # average down: long periods only need that
    m = len(t) // k
    t = [sum(t[i * k:i * k + k]) / k for i in range(m)]
    y = [sum(y[i * k:i * k + k]) / k for i in range(m)]
    b = drift(t, y)
    mt, my = sum(t) / m, sum(y) / m
    y = [v - my - b * (x - mt) for x, v in zip(t, y)]
    span = t[-1] - t[0]
    lo, hi = max(8.0, 4.0 * span / m), min(span / 2.0, 1200.0)   # worms are faster than this; slower is drift
    if hi <= lo * 1.5:
        return []
    out = []
    for i in range(n):
        p = lo * (hi / lo) ** (i / (n - 1))
        w = 2 * math.pi / p
        c = [math.cos(w * x) for x in t]
        s = [math.sin(w * x) for x in t]
        cc, ss = sum(a * a for a in c), sum(a * a for a in s)
        cs = sum(a * b for a, b in zip(c, s))
        yc, ys = sum(a * b for a, b in zip(y, c)), sum(a * b for a, b in zip(y, s))
        det = cc * ss - cs * cs
        if det <= 1e-9:
            continue
        A, B = (yc * ss - ys * cs) / det, (ys * cc - yc * cs) / det
        out.append((p, math.hypot(A, B)))
    return out
