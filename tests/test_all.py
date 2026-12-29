import os, sys, time, unittest, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from hindsight import engine as en, live as lv, logfile
from hindsight.simulator import Mount, run
from hindsight import dither, slack
from hindsight.fake_phd2 import FakePHD2
from hindsight.fake_nina import FakeNina
lv.HOME = tempfile.mkdtemp()
H = lambda a, h, m: ("Hysteresis", dict(aggression=a, hysteresis=h, minMove=m))
R = lambda a, m: ("ResistSwitch", dict(aggression=a, minMove=m, fastSwitch=1))


class Engine(unittest.TestCase):
    def test_prediction_matches_rerun(self):
        for gap in (0, 1, 3):
            for seed in range(3):
                kw = dict(seed=seed, backlash=(0, gap))
                f = run(Mount(**kw), (H(.6, .1, .2), R(.7, .2)), 1500, 100)
                g, _ = en.mechanics(f, 1)
                self.assertAlmostEqual(g, gap, delta=.25)
                new = (H(.9, 0, .05), R(1, .05))
                f2 = run(Mount(**kw), new, 1500, 100)
                for ax in (0, 1):
                    p = en.rms(en.replay(en.segments(f, ax, (g, 0) if ax else en.FREE), *new[ax], mech=(g, 0) if ax else en.FREE))
                    self.assertAlmostEqual(p / en.rms(en.actual(en.segments(f2, ax))), 1, delta=.08)

    def test_leaves_good_settings_alone(self):
        f = run(Mount(seed=3), (H(.6, .1, .2), R(.7, .2)), 1200, 100)
        s = en.segments(f, 0)
        best = en.tune(s, "Hysteresis", None)["params"]
        f = run(Mount(seed=3), (("Hysteresis", best), R(.7, .2)), 1200, 100)
        self.assertIsNone(en.advise(en.segments(f, 0), "Hysteresis", best)["params"])


def old_mount():
    return dict(mount=Mount(seed=5, dt=2.0, seeing=.16, pe=2.2, wander=.03, backlash=(0, 4.5), lag=(0, .5), drift=(.002, .003)),
                dec=dict(aggression=.6, minMove=.3, fastSwitch=1.0), dither=90)


class Patience:
    """Gives up only when nothing has moved for a minute, so slow build machines still finish."""

    def __init__(self, stall=60):
        self.stall, self.last, self.at = stall, None, time.time()

    def ok(self, seen):
        if seen != self.last:
            self.last, self.at = seen, time.time()
        return time.time() - self.at < self.stall


class LiveLoop(unittest.TestCase):
    def setUp(self):
        lv.HOME = tempfile.mkdtemp()

    def go(self, mode, frames, fake=None, hook=None, nina=None, assist=False):
        fake = fake or FakePHD2(speed=1500, **old_mount())
        l = lv.Live(port=fake.port, nina=nina)
        l.assist = assist
        l.mode = mode
        fake.gate = lambda: not l.ready or l.seen < fake.sent or l.busy()
        time.sleep(.05)
        fake.sent = 0
        import threading
        threading.Thread(target=l.run, daemon=True).start()
        wait = Patience()
        while len(l.frames) < frames and wait.ok(l.seen):
            time.sleep(.05)
            if hook:
                hook(l, fake)
        self.assertGreaterEqual(len(l.frames), frames)
        return l, fake

    def test_advise_never_writes(self):
        fake = FakePHD2(speed=1500, **old_mount())
        before = [dict(p) for p in fake.p]
        l, fake = self.go("advise", 700, fake)
        self.assertEqual(before, fake.p)
        self.assertTrue(l.result and l.result["notes"])
        l.stop = True; fake.close()

    def test_auto_improves_and_restores(self):
        l, fake = self.go("auto", 2500)
        t = l.tally[5:]
        a, o = sum(x[1] ** 2 for x in t) ** .5, sum(x[2] ** 2 for x in t) ** .5
        print("\nauto: %.1f%% better than start; %s" % ((1 - a / o) * 100, l.params))
        for e in l.log: print("  ", e["text"])
        self.assertLess(a, o * .95)
        o0 = [dict(p) for p in l.orig]
        l.restore(); time.sleep(4)
        self.assertEqual(o0, [dict(p) for p in fake.p])
        self.assertEqual(l.mode, "advise")
        l.stop = True; fake.close()

    def test_bad_change_is_undone(self):
        good = dict(aggression=.8, hysteresis=0.1, minMove=.08)
        fake = FakePHD2(speed=1500, **old_mount(), ra=dict(good))
        done = []

        def hook(l, f):
            if not done and len(l.frames) > 400:
                done.append(1)
                def bad():
                    old = dict(l.params[0]); l.write(0, dict(old, aggression=.15, minMove=.6))
                    l.trial[0] = dict(old=old, at=l.epoch[0])
                l.todo.append(bad)
        l, fake = self.go("auto", 1100, fake, hook)
        self.assertTrue(any(e["kind"] == "undo" for e in l.log), l.log)
        self.assertGreater(l.params[0]["aggression"], .6)
        l.stop = True; fake.close()

    def test_cloud_holds(self):
        def hook(l, f): f.fade = len(l.frames) > 300
        l, fake = self.go("auto", 450, FakePHD2(speed=300), hook)
        self.assertGreater(l.cloud, 5)
        self.assertIn("faded", " ".join(e["text"] for e in l.log))
        l.stop = True; fake.close()


    def test_dither_assist(self):
        res = {}
        for on in (False, True):
            l, fake = self.go("advise", 2600, FakePHD2(speed=1500, **old_mount()), assist=on)
            time.sleep(.2)
            m, base = l.mech[1], l.params[1]["aggression"]
            self.assertAlmostEqual(m[0], 4.5, delta=.6)
            eps = dither.episodes(l.frames[900:], m)
            q = [dither.judge(e["e"], .6) for e in eps]
            res[on] = (sum(x[0] for x in q) / len(q), sum(x[1] for x in q) / len(q))
            l.finish(); time.sleep(.5)
            self.assertAlmostEqual(fake.p[1]["aggression"], base)
            self.assertFalse(os.path.exists(os.path.join(lv.HOME, "assist.json")))
            if on:
                self.assertTrue(all(w[:2] == (1, "aggression") for w in fake.writes))
                self.assertFalse(any("were changed in PHD2" in e["text"] for e in l.log), l.log)
            else:
                self.assertEqual(fake.writes, [])
            fake.close()
        print("\ndither settle frames, overshoot px: off %.1f, %.2f; on %.1f, %.2f" % (res[False] + res[True]))
        self.assertLess(res[True][0], .7 * res[False][0])
        self.assertLess(res[True][1], res[False][1])

    def test_wide_slack_is_turned_round(self):
        res = {}
        for on in (False, True):
            fake = FakePHD2(speed=3000)
            l, fake = self.go("advise", 6000, fake, assist=on)
            q = slack.summary(l.frames)
            self.assertAlmostEqual(q["size"], 43, delta=6) if not on else None
            eps = [dither.judge(e["e"], .6)[0] for e in dither.episodes(l.frames[1000:])]
            res[on] = (sum(eps) / len(eps), sum(x > 8 for x in eps) / len(eps), dict(l.turns), abs(l.walk) * l.scale, len(fake.turns))
            self.assertEqual([w for w in fake.writes if w[1] != "aggression"], [])
            l.finish(); fake.close()
        print("\nwide slack off:", res[False], "\nwide slack on: ", res[True])
        self.assertEqual(res[False][4], 0)
        self.assertGreater(res[True][4], 3)
        self.assertLess(res[True][1], .85 * res[False][1])
        self.assertLessEqual(res[True][3], 121)

    def test_waiting_change_does_not_meet_assist(self):
        fake, hits = FakePHD2(speed=1500, **old_mount()), []

        def hook(l, f):
            if l.plan and len(hits) < 4 and not l.pending[1]:
                hits.append(1)
                l.pending[1] = dict(params=dict(l.params[1], minMove=round(.2 + .01 * len(hits), 2)), gain=.1, at=len(l.frames))
        l, fake = self.go("advise", 1600, fake, hook, assist=True)
        time.sleep(.3)
        l.finish(); time.sleep(.3)
        self.assertGreater(len(hits), 1)
        self.assertFalse(any("were changed in PHD2" in e["text"] for e in l.log), l.log)
        self.assertAlmostEqual(fake.p[1]["aggression"], .6)
        fake.close()

    def test_crash_during_assist_is_repaired(self):
        lv.save("assist.json", dict(profile="Demo rig", base=.6))
        fake = FakePHD2(speed=1500, **dict(old_mount(), dec=dict(aggression=.1, minMove=.3, fastSwitch=1.0)))
        l, fake = self.go("advise", 50, fake)
        self.assertAlmostEqual(fake.p[1]["aggression"], .6)
        self.assertAlmostEqual(l.orig[1]["aggression"], .6)
        l.stop = True; fake.close()

    def flips(self, with_nina):
        fake = FakePHD2(speed=1500, **old_mount())
        nina = FakeNina(fake) if with_nina else None
        n = []

        def hook(l, f):
            total = len(l.frames) + sum(len(v["frames"]) for k, v in l.sides.items() if k != l.side)
            if len(n) < 2 and total > (600, 1300)[len(n)] and (not nina or l.nina.side):
                n.append(1)
                nina.flip() if nina else f.flip()
                time.sleep(3)
        l = lv.Live(port=fake.port, nina=("127.0.0.1", nina.port) if nina else None)
        l.mode, l.assist = "auto", True
        if nina:
            l.nina.poll = .1
        fake.gate = lambda: not l.ready or l.seen < fake.sent or l.busy() or bool(nina and not l.nina.side)
        time.sleep(.05)
        fake.sent = 0
        import threading
        threading.Thread(target=l.run, daemon=True).start()
        wait = Patience()
        while wait.ok(l.seen) and not (len(n) == 2 and len(l.frames) > 1200):
            hook(l, fake); time.sleep(.05)
        seen = [e["text"] for e in l.log if e["kind"] == "info" and "side" in e["text"]]
        l.finish(); fake.close()
        return l, seen

    def test_flip_seen_by_phd2_alone(self):
        l, seen = self.flips(False)
        self.assertEqual(len(seen), 2, seen)
        self.assertEqual(set(l.sides), {"", "after flip"})

    def test_flip_with_nina_counted_once(self):
        l, seen = self.flips(True)
        self.assertEqual(len(seen), 2, seen)
        self.assertEqual(set(l.sides), {"West", "East"})
        self.assertGreater(len(l.subs), 5)
        self.assertTrue(any(s["rms"] > 0 for s in l.subs))
        self.assertTrue(any(e["kind"] == "change" for e in l.log), "changes must get through between subs")

    def test_remembers_last_night(self):
        l, fake = self.go("auto", 900)
        l.learn(0)
        best = dict(l.params[0]); l.stop = True; fake.close()
        self.assertNotEqual(best, l.orig[0])
        l, fake = self.go("auto", 160)
        self.assertTrue(any("starting from what worked" in e["text"] for e in l.log), l.log)
        l.stop = True; fake.close()


class Log(unittest.TestCase):
    def test_ra_only_and_junk(self):
        self.assertEqual(logfile.parse("hello\n1,2,3"), [])


if __name__ == "__main__":
    unittest.main()
