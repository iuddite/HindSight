"""Turn a set of frames into the findings the page shows (live or from a log)."""
import math
from . import dither, engine as en, slack

# One worm turn = 86164 s / teeth on the worm wheel
WORMS = [("180-tooth worm used in the EQ6, NEQ6 and others", 478.7), ("135-tooth worm used in the HEQ5", 638.3),
         ("144-tooth worm used in the Star Adventurer", 598.4), ("225-tooth worm used in some Astro-Physics mounts", 382.9)]
ALT = {0: ["Hysteresis", "Lowpass2"], 1: ["ResistSwitch", "Lowpass2"]}


def _thin(v, n):
    k = max(1, len(v) // n)
    return v[::k]


def axis(frames, ax, algo, params, mech):
    segs = en.segments(frames, ax, mech)
    act = en.actual(segs)
    r = dict(algo=algo, params=params, n=len(act), rms=en.rms(act), jitter=en.jitter(segs))
    if len(act) < 60:
        return r, segs
    known = algo in en.ALGOS and params
    if known:
        r["self"] = en.rms(en.replay(segs, algo, params, mech))
        r["advice"] = en.advise(segs, algo, params, mech)
        r["best"] = en.tune(segs, algo, params, mech)
        # RMS against strength, everything else as in the best settings
        k = [x for x in ("aggression", "aggressiveness", "slopeWeight") if x in params][0]
        hi = dict(aggression=1.4, aggressiveness=140, slopeWeight=12)[k]
        r["curve"] = dict(key=k, pts=[[round(hi * i / 14, 3), en.rms(en.replay(
            segs, algo, dict(r["best"]["params"], **{k: hi * i / 14}), mech))] for i in range(1, 15)])
    r["alts"] = []
    for a in ALT[ax]:
        if a != algo:
            t = en.tune(segs, a, None, mech)
            r["alts"].append(dict(algo=a, rms=t["rms"], params=t["params"]))
    return r, segs


def exposures(segs, algos, mech):
    """What 1x to 4x the present guide exposure would have given, each at its own best settings."""
    out = []
    for m in (1, 2, 3, 4):
        tot = 0.0
        for ax in (0, 1):
            if not segs[ax] or not algos[ax]:
                continue
            al, g = algos[ax], mech[ax]
            base = en.tune(segs[ax], al, None, g)["params"]
            k = "aggression" if "aggression" in base else ("aggressiveness" if "aggressiveness" in base else "slopeWeight")
            tot += min(en.rms(en.replay(segs[ax], al, dict(base, **{k: base[k] * f, "minMove": base["minMove"] * j}), g, m)) ** 2
                       for f in (.6, .8, 1, 1.15) for j in (.4, 1))
        out.append([m, math.sqrt(tot)])
    return out


def analyse(frames, scale, exposure, algos, params, dec_mode="Auto", imaging=None, mech=None, blc=0.0, dec_rate=0.0, subs=(), settles=(0, 0)):
    fs = list(frames)
    good = [f for f in fs if f.ok]
    if len(good) < 80:
        return dict(error="Not enough settled guiding to analyse (%d frames, needs 80)." % len(good))
    dec_on = dec_mode.lower() != "off" and any(f.c[1] for f in fs)
    if mech is None:
        mech = [en.mechanics(fs, 0), en.mechanics(fs, 1) if dec_on else en.FREE]
    mech = [en.trusted(fs, i, algos[i], params[i], mech[i]) for i in (0, 1)]
    slk = slack.summary(fs) if dec_on else None
    if slk and slk["size"]:                   # wide, on-and-off slack is not a fixed gap
        mech[1] = en.FREE
    gap = mech[1][0]
    axes, segs, notes = [], [], []
    for ax in (0, 1):
        a, s = axis(fs, ax, algos[ax] if ax == 0 or dec_on else "", params[ax], mech[ax])
        axes.append(a)
        segs.append(s)
    if not axes[0]["n"]:
        return dict(error="No unbroken stretch long enough to analyse (needs %d frames between dithers)." % en.MIN_SEG)
    if dec_on and dec_mode.lower() != "auto":
        axes[1].pop("advice", None)
        axes[1].pop("best", None)
        axes[1].pop("curve", None)
        axes[1]["alts"] = []
    use = [algos[i] if algos[i] in en.ALGOS else ALT[i][0] for i in (0, 1)]
    if not dec_on or dec_mode.lower() != "auto":
        use[1] = ""
    expo = exposures(segs, use, mech)

    # unguided path and worm
    t, ra = en.bridge(fs, 0, mech[0])
    _, de = en.bridge(fs, 1, mech[1])
    longest, i0 = (0, 0), 0                     # frames with no long pause between them
    for i in range(1, len(t) + 1):
        if i == len(t) or not 0 < t[i] - t[i - 1] < 60:
            longest = max(longest, (i - i0, -i0))
            i0 = i
    a, b = -longest[1], -longest[1] + longest[0]
    spec = en.spectrum(t[a:b], ra[a:b])
    peaks = []
    for i in range(3, len(spec) - 3):
        p, v = spec[i]
        if v == max(x[1] for x in spec[i - 3:i + 4]):
            near = sorted(x[1] for x in spec if p / 2.5 < x[0] < p * 2.5)
            clear = v / (near[len(near) // 2] or 1e-9)   # how far it stands above its surroundings
            if clear > 3.0:
                name = next((n for n, w in WORMS if abs(p / w - 1) < .04), "") if clear > 4 else ""
                peaks.append(dict(period=p, amp=v * scale, name=name, clear=clear))
    peaks = sorted(peaks, key=lambda x: -x["amp"] * x["clear"])[:3]
    d = en.drift(t[a:b], de[a:b]) * scale * 60  # arcsec per minute

    r0, r1 = axes[0]["rms"] * scale, axes[1]["rms"] * scale
    tot = math.hypot(r0, r1)
    floor = math.hypot(axes[0]["jitter"], axes[1]["jitter"]) * scale

    # -------- findings, most useful first
    for ax, nm in ((0, "RA"), (1, "Dec")):
        x = axes[ax]
        adv = x.get("advice")
        if adv and adv["params"]:
            notes.append(["do", "%s settings can be better" % nm,
                          "On this same data, %s would have cut %s error by about %d%%." % (words(adv["params"], x["params"]), nm, round(adv["gain"] * 100))])
        elif algos[ax] not in en.ALGOS and x.get("alts") and (ax == 0 or dec_on):
            b_ = min(x["alts"], key=lambda q: q["rms"])
            g = 1 - b_["rms"] / x["rms"]
            alg = "PPEC" if algos[ax] == "GaussianProcess" else algos[ax] or "This algorithm"
            if g > .10:
                notes.append(["do", "%s could be beaten on %s" % (alg, nm),
                              "%s (%s) would have guided about %d%% tighter here." % (b_["algo"], words(b_["params"]), round(g * 100))])
            else:
                notes.append(["ok", "%s is doing well on %s" % (alg, nm), "None of the simpler algorithms would have beaten it by a useful amount. Hindsight never changes %s settings." % alg])
    dth = dither.study(fs, mech[1], algos[1], params[1], axes[1]["jitter"]) if dec_on and axes[1]["n"] else None
    pulse = gap / dec_rate if gap and dec_rate else 0.0
    if slk and slk["size"]:
        notes[:0] = slack_notes(slk, dth, scale, exposure, blc, dec_rate, settles)
    elif dth:
        o, h = dth["plain"], dth["aided"]
        if o and o["settle"] > 5 and gap * scale > 1.0:
            txt = "Dec takes about %d frames to settle and overshoots by %.1f arcsec. The cause is backlash." % (round(o["settle"]), o["over"] * scale)
            if h:
                txt += " With Dither assist it has taken %d frames." % round(h["settle"])
            elif "assist" in dth and dth["assist"]["settle"] < .8 * dth["model"]["settle"] and not blc:
                txt += " Replaying the same dithers with Dither assist gives about %d frames." % max(1, round(dth["assist"]["settle"]))
            notes.insert(0, ["do", "Dec goes wild after dithers", txt])
        elif o and o["settle"] > 8:
            notes.insert(0, ["warn", "Dec is slow to settle after dithers", "About %d frames, but there is no clear backlash. Check Dec for stiffness, cable drag or balance." % round(o["settle"])])
    if gap * scale > 1.0:
        txt = "Measured from normal guiding, and already allowed for in every replay here."
        if blc and pulse:
            r = blc / pulse
            txt += " PHD2's backlash compensation is on with a %d ms pulse, and the gap needs about %d ms." % (blc, round(pulse))
            txt += " The pulse is too big, which throws Dec past the target." if r > 1.15 else " The pulse is too small to cross it." if r < .7 else " That is a good match."
        notes.append(["warn", "Dec backlash of about %.0f arcsec" % (gap * scale), txt])
    good_subs = [x for x in subs if x.get("hfr") and x.get("rms")]
    flt = max({x["filter"] for x in good_subs}, key=lambda q: sum(x["filter"] == q for x in good_subs)) if good_subs else ""
    xs = [x for x in good_subs if x["filter"] == flt]
    if len(xs) >= 10:
        r = corr([x["rms"] for x in xs], [x["hfr"] for x in xs])
        if r > .6:
            notes.append(["do", "Worse guiding is giving you softer subs", "Across %d subs, star size rises with guiding error." % len(xs)])
        elif r < .3:
            notes.append(["info", "Star size is not following guiding", "Across %d subs, guiding does not explain the softer ones. Look at focus and seeing first." % len(xs)])
    if imaging and imaging.get("focal") and imaging.get("pixel"):
        im = 206.265 * imaging["pixel"] / imaging["focal"]
        px = tot / im
        if px < .35:
            notes.append(["ok", "Guiding is not limiting your images", "The error is only %.2f px at your %.1f arcsec/px imaging scale. Better guiding would not show." % (px, im)])
        elif px > .8:
            notes.append(["warn", "Guiding is softening your images", "The error is %.1f px at your %.1f arcsec/px imaging scale." % (px, im)])
        else:
            notes.append(["info", "Guiding has a small effect on your images", "The error is %.2f px at your %.1f arcsec/px imaging scale." % (px, im)])
    if axes[1]["n"] and dec_on and min(r0, r1) > 0 and max(r0, r1) / min(r0, r1) > 1.6:
        notes.append(["warn", "Stars may be stretched along %s" % ("RA" if r0 > r1 else "Dec"), "RA error is %.2f and Dec error is %.2f arcsec." % (r0, r1)])
    e1, eb = expo[0][1], min(expo, key=lambda x: x[1])
    if exposure and eb[0] > 1 and eb[1] < .95 * e1:
        notes.append(["do", "Try a %.3g s guide exposure" % (exposure * eb[0]), "Imitated from the same frames: about %d%% tighter than %.3g s." % (round((1 - eb[1] / e1) * 100), exposure)])
    for p in peaks[:1]:
        if p["amp"] > .5:
            notes.append(["info", "Repeating RA error every %d s" % round(p["period"]),
                          "About \u00b1%.1f arcsec%s." % (p["amp"], ", matching the " + p["name"] if p["name"] else "") +
                          (" PPEC can learn this." if algos[0] != "GaussianProcess" else "")])
    if abs(d) > 1.0:
        notes.append(["info", "Dec drifts %.1f arcsec per minute" % abs(d), "That means polar alignment is out by at least %.0f arcmin." % (abs(d) * 3.81)])
    if floor > .8 * tot:
        notes.append(["ok", "You are close to the seeing limit", "Frame-to-frame star jitter accounts for most of the error, and no setting can remove that."])

    q = [f for f in fs]
    cut = q[-600:]
    return dict(n=len(good), minutes=(t[-1] - t[0]) / 60 if t[-1] > t[0] else 0, scale=scale, exposure=exposure,
                rms=[r0, r1, tot], floor=floor, dec_on=dec_on, dec_mode=dec_mode, axes=axes, exposures=[[m, v * scale] for m, v in expo],
                gap=gap * scale, lag=mech[1][1], pulse=pulse, blc=blc, dither=dth, slack=slk, drift=d, peaks=peaks, spectrum=[[p, v * scale] for p, v in spec],
                path=[[round((x - t[a]) / 60, 2), round((y - ra[a]) * scale, 2), round((z - de[a]) * scale, 2)]
                      for x, y, z in _thin(list(zip(t[a:b], ra[a:b], de[a:b])), 500)],
                recent=[[round(f.e[0] * scale, 2), round(f.e[1] * scale, 2), f.ok] for f in cut], notes=notes)


def slack_notes(k, dth, scale, exposure, blc, rate, settles):
    arc, out = k["size"] * scale, []
    h = dth["aided"] if dth else None
    t = "The other %d worked normally. When it sticks, PHD2 pushes for about %d frames through roughly %d arcsec of gear slack before the star moves." % (
        k["n"] - k["stuck"], round(k["frames"]), round(arc, -1))
    t += " Dither assist has been on for %d of them." % h["n"] if h else " Dither assist would have turned %d of them round instead of crossing." % k["turn"] if k["turn"] else ""
    out.append(["do", "Dec sticks after %d of %d dithers" % (k["stuck"], k["n"]), t])
    out.append(["warn", "About %.1f arcmin of slack in Dec" % (arc / 60),
                "That is mechanical. Adjusting the Dec worm mesh is the real cure." +
                (" PHD2's backlash compensation is set to %d ms and would need about %d ms to cross this, so turn it off." % (blc, round(k["size"] / rate, -2)) if blc and rate else "")])
    if settles[1]:
        out.append(["do", "Settling timed out after %d of %d dithers" % (settles[1], settles[0]),
                    "The next sub started with Dec still off target. Raise the settle timeout in N.I.N.A. to 120 s so it waits."])
    return out


def corr(a, b):
    n, ma, mb = len(a), sum(a) / len(a), sum(b) / len(b)
    sa, sb = sum((x - ma) ** 2 for x in a), sum((x - mb) ** 2 for x in b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(sa * sb) if sa and sb else 0.0


NAMES = dict(aggression="aggression", hysteresis="hysteresis", minMove="min-move", aggressiveness="aggressiveness", slopeWeight="slope weight")


def words(p, old=None):
    out = []
    for k, v in p.items():
        if k not in NAMES or (old and abs(old.get(k, 1e9) - v) < 1e-6):
            continue
        if k in ("aggression", "hysteresis"):
            out.append("%s %d%%" % (NAMES[k], round(v * 100)))
        elif k == "aggressiveness":
            out.append("%s %d%%" % (NAMES[k], round(v)))
        else:
            out.append("%s %.2f" % (NAMES[k], v))
    return ", ".join(out) or "the same settings"
