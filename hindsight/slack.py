"""Large, intermittent Dec slack: remember where the gears touch, and turn a stuck
dither round instead of grinding across.

With a big gap the Dec gear rests against one side or the other. Often gravity makes
the axis follow the gear and either direction works. Sometimes it does not, and a
reversal must first cross the whole gap. `hidden` is the gear travel that never
showed up as star movement, so the two contact points sit at two values of it.
"""
from statistics import median

NEAR = 12.0              # px of travel that counts as "nearly touching"
STUCK = 5.0              # px swallowed before a dither counts as stuck


class Slack:
    def __init__(self):
        self.sum = self.off = self.hidden = 0.0
        self.contact = {1: None, -1: None}    # hidden travel at the last firm push each way
        self.past = []                        # last frames: (e, c, hidden)
        self.first = True

    def add(self, e, c, brk=False):
        h = e + self.sum
        if brk and not self.first:            # target moved, not the star
            self.off = self.hidden - h
            self.past = []
        self.first = False
        self.hidden = h + self.off
        self.sum += c
        self.past = (self.past + [(e, c, self.hidden)])[-3:]
        if len(self.past) == 3:
            (e0, c0, _), (_, _, h1), (e2, _, _) = self.past
            if abs(c0) >= 1.0:
                g = 1 if c0 > 0 else -1
                if g * (e0 - e2) > .7 * abs(c0):   # the star really followed this push
                    self.contact[g] = h1

    def need(self, g):
        """Travel left before a push in direction g should bite. None = not known yet."""
        k = self.contact[g]
        return None if k is None else max(0.0, g * (k - self.hidden))


class Watch:
    """Follows one dither and says when to turn it round."""

    def __init__(self, slack):
        self.s, self.pre = slack, slack.need
        self.d, self.k, self.turned, self.fwd = 0.0, 0, False, None
        self.sent = 0.0
        self.stuck = False

    def step(self, e, c):
        """Call after slack.add() for each frame. -> True when the dither should turn round."""
        if not self.d:
            if abs(e) >= 1.5:
                self.d, self.sent = e, abs(c)
                self.fwd = self.s.need(1 if e > 0 else -1)
            elif self.k >= 2:
                self.k = 99
            self.k += 1
            return False
        if self.turned or self.k > 12:
            return False
        self.k += 1
        g = 1 if self.d > 0 else -1
        if g * e < .6 * abs(self.d):
            self.k = 99                       # it is moving: nothing to do
            return False
        self.stuck = self.sent > STUCK
        back = self.s.need(-g)
        sure = self.sent > STUCK or (self.fwd is not None and self.fwd > NEAR and self.sent >= 1.5)
        self.sent += g * c
        # Going back must also undo what this dither has already pushed into the gap
        return bool(sure and back is not None and back < NEAR + 4 and
                    (self.fwd is None or self.fwd < 3 or self.fwd - self.sent > back + 5))


def survey(frames):
    """Every Dec dither in a log: size, travel swallowed before it moved, and what
    turning round would have needed at the moment it was called."""
    fs, s, out, w, cur = list(frames), Slack(), [], None, None
    for i, f in enumerate(fs):
        s.add(f.e[1], f.c[1], f.brk)
        if f.dith:
            w, cur = Watch(s), None
        if w is None:
            continue
        turn = w.step(f.e[1], f.c[1])
        if w.d and cur is None:
            cur = dict(at=i, d=w.d, sent=0.0, eaten=None, turn=None, frames=0, turnfr=0)
            out.append(cur)
        if cur is None or cur["eaten"] is not None:
            continue
        g = 1 if cur["d"] > 0 else -1
        if (f.brk and i > cur["at"]) or cur["frames"] >= 45:
            cur["eaten"], cur["cut"] = max(0.0, cur["sent"] - abs(cur["d"])), True
        elif g * f.e[1] <= .5 * abs(cur["d"]):
            cur["eaten"] = max(0.0, cur["sent"] - abs(cur["d"]))
        else:
            cur["sent"] += g * f.c[1]
            cur["frames"] += 1
            if turn and cur["turn"] is None:
                w.turned = True
                cur["turn"], cur["turnfr"] = s.need(-g), cur["frames"]
    return [x for x in out if x["eaten"] is not None]


def summary(frames):
    q = survey(frames)
    if len(q) < 4:
        return None
    st = [x for x in q if x["eaten"] > STUCK]
    big = [x["eaten"] for x in st if x["eaten"] > 20 and not x.get("cut")]
    return dict(n=len(q), stuck=len(st), size=median(big) if len(big) >= 2 else 0.0,
                turn=sum(x["turn"] is not None for x in st), false=sum(x["turn"] is not None for x in q if x["eaten"] <= STUCK),
                frames=sum(x["frames"] for x in st) / len(st) if st else 0.0,
                dithers=[[round(x["d"], 1), round(x["eaten"], 1), x["turn"] is not None] for x in q][-120:])
