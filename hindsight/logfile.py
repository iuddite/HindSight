"""Read PHD2 guide logs (PHD2_GuideLog_*.txt)."""
import re
from .engine import Frame, applied

_ALG = {"hysteresis": "Hysteresis", "resist switch": "ResistSwitch", "resistswitch": "ResistSwitch",
        "lowpass": "Lowpass", "lowpass2": "Lowpass2", "predictive pec": "GaussianProcess",
        "zfilter": "ZFilter"}
NUM = r"\s*=\s*(-?[\d.]+)"


def _f(s, d=0.0):
    try:
        return float(s)
    except (TypeError, ValueError):
        return d


def _params(txt, algo):
    def g(k, div=1.0):
        m = re.search(k + NUM, txt, re.I)
        return float(m.group(1)) / div if m else None
    mm = g("Minimum move")
    if algo == "Hysteresis":
        p = dict(aggression=g("Aggression"), hysteresis=g(r",\s*Hysteresis"), minMove=mm)
    elif algo == "ResistSwitch":
        a = g("Aggression")
        p = dict(aggression=a / 100 if a is not None else 1.0, minMove=mm,
                 fastSwitch=0 if "disabled" in txt else 1)
    elif algo == "Lowpass2":
        p = dict(aggressiveness=g("Aggressiveness"), minMove=mm)
    elif algo == "Lowpass":
        p = dict(slopeWeight=g("Slope weight"), minMove=mm)
    else:
        return {}
    return p if all(v is not None for v in p.values()) else {}


class Session:
    def __init__(self, title):
        self.title, self.frames = title, []
        self.scale, self.exposure, self.profile, self.mount = 1.0, 0.0, "", ""
        self.focal = 0.0
        self.algo, self.params = ["", ""], [{}, {}]
        self.rate = [0.0, 0.0]                # px per ms
        self.blc = 0.0                        # PHD2 backlash compensation pulse, ms (0 = off)
        self.settles = self.settle_fails = 0
        self.dec_mode, self.changes, self.drops = "Auto", 0, 0


def parse(text):
    out, s, hdr, settling, brk, dith = [], None, "", False, False, False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Guiding Begins"):
            s = Session(line.split(" at ", 1)[-1])
            hdr, settling, brk, dith = "\n", False, True, False
            out.append(s)
            continue
        if s is None or not line:
            continue
        if line.startswith("Guiding Ends"):
            s = None
            continue
        if line.startswith("INFO:"):
            u = line.upper()
            if "SETTLING STARTED" in u:
                settling = True
            elif "SETTLING COMPLETE" in u or "SETTLING FAILED" in u:
                settling = False
                s.settles += 1
                s.settle_fails += "FAILED" in u
            elif "DITHER" in u:
                brk = dith = True
            elif "SET LOCK POS" in u or "PAUSE" in u or "RESUME" in u or "MANUAL GUIDE" in u:
                brk = True
            elif "PARAMETER CHANGE" in u:
                s.changes += 1
            continue
        if line.startswith("Frame,"):
            _header(s, hdr)
            hdr = None
            continue
        if hdr is not None:
            hdr += line + "\n"
            continue
        p = line.split(",")
        if len(p) < 13 or not p[0].isdigit():
            continue
        if p[2].strip('"') != "Mount":
            if "DROP" in p[2]:
                s.drops += 1
                brk = True
            continue
        c = (applied(_f(p[7]), _f(p[9]), s.rate[0]), applied(_f(p[8]), _f(p[11]), s.rate[1]))
        s.frames.append(Frame(_f(p[1]), (_f(p[5]), _f(p[6])), c,
                              _f(p[16]) if len(p) > 16 else 0, _f(p[15]) if len(p) > 15 else 0,
                              ok=not settling, brk=brk, dith=dith))
        brk = dith = False
    return [x for x in out if x.frames]


def _header(s, h):
    def g(pat, d=0.0):
        m = re.search(pat, h)
        return _f(m.group(1), d) if m else d
    s.scale = g(r"Pixel scale = ([\d.]+)", 1.0) or 1.0
    s.focal = g(r"Focal length = ([\d.]+)")
    s.exposure = g(r"Exposure = ([\d.]+)")
    # Rate is logged in px/s
    s.rate = [g(r"xRate = ([\d.]+)") / 1000, g(r"yRate = ([\d.]+)") / 1000]
    if "Backlash comp = enabled" in h:
        s.blc = g(r"Backlash comp = enabled, pulse = (\d+)")
    for key, pat in (("profile", r"Equipment Profile = (.*)"), ("mount", r"Mount = ([^,\n]*)"),
                     ("dec_mode", r"DEC guide mode = (\w+)")):
        m = re.search(pat, h)
        if m:
            setattr(s, key, m.group(1).strip())
    for i, ax in enumerate("XY"):
        m = re.search(ax + r" guide algorithm = ([^,\n]+)(.*(?:\n(?!Y guide|Backlash|Calibration|Max RA|RA Guide).*)*)", h)
        if m:
            s.algo[i] = _ALG.get(m.group(1).strip().lower(), m.group(1).strip())
            s.params[i] = _params("," + m.group(2), s.algo[i])
