# Hindsight

Tunes PHD2 by replaying other settings over the sky you just guided through.

From each guide frame Hindsight takes the star's offset and the correction PHD2
sent, then adds the corrections back. That gives the path the star would have
taken with no guiding. It runs hundreds of other settings over that path, using
copies of PHD2's own algorithms, and compares them on identical seeing, wind and
mount error.

## Start

**You need** PHD2 with **Tools > Enable Server** ticked, and either Python 3.9+
or the Windows build made by the included GitHub Actions workflow. There is
nothing else to install.

| File | What it does |
|---|---|
| `Start Hindsight.cmd` | Normal use. The page opens in your browser |
| `Start with phone access.cmd` | Also prints an address for your phone |
| `Try the demo.cmd` | Simulated mount at 10x speed, no PHD2 needed |

Closing the browser is fine: tuning continues while the black window is open.
Settings that worked are remembered, and Auto-tune starts from them next time.
Other options: `python run_hindsight.py --help`. Use `--phd2 ADDRESS` when PHD2
is on another computer.

**No clear sky?** Open the *Guide log* tab and drop in an old
`PHD2_GuideLog_*.txt`.

## Dec going wild after dithers

**Dither assist** deals with two kinds of trouble. It never makes a dither
RA-only, and it needs Dec guiding on Auto.

**Wide slack that comes and goes.** The Dec gear rests against one side of a gap
or the other. Most dithers move at once, but some have to push through the whole
gap first, which can take a minute and ends with a jump. Hindsight remembers
where the gears last touched on each side. When a dither sticks and the other
direction is touching, it moves PHD2's lock position so that the dither goes the
same distance the *other* way in Dec.

- Turned dithers may shift your framing by up to 120 arcsec. Past that, one is
  allowed to cross, which resets things.
- Not every stuck dither can be turned. Expect roughly half of them to go.
- If a turned dither does not free up, PHD2 simply carries on as normal.

**A small, steady gap.** Dec aggression is steered frame by frame while the dither
settles, then your own value goes back. If Hindsight or the computer crashes in
the middle, it puts the value back the next time it starts.

PHD2's own Dec backlash compensation is best turned off in both cases.

## N.I.N.A.

Install the **Advanced API** plugin in N.I.N.A. and leave its port at 1888.
Hindsight finds it by itself. It only listens and never commands N.I.N.A.

- Tuning changes wait until the current sub has finished.
- Tuning is on hold during autofocus and meridian flips.
- Each sub's star size and star count are listed next to the guiding error during it.

Without the plugin everything else still works through PHD2.

## Meridian flips

Flips are noticed from N.I.N.A.'s pier side, or from PHD2's calibration turning
by 180 degrees. Each side of the pier is then judged on its own data, and with
N.I.N.A. linked the best settings for each side are remembered for next time.
Hindsight does not start or time flips: N.I.N.A. does that as usual.

## What it will and will not do

- It starts in advise mode and never writes to PHD2 until you turn on Auto-tune.
- It changes a setting only if replay shows at least 3% less error, 95%
  confidence, and a gain in the early, middle and late parts of the window.
- After each change it replays the *old* settings over the new frames. If they
  would have done better, it puts them back.
- It holds during dithers, settling, lost stars and cloud.
- It saves your starting settings to `.hindsight\originals.json` in your user
  folder. **Restore my settings** puts them back. Quitting leaves PHD2 as it is.
- It tunes Hysteresis, Resist Switch, Lowpass and Lowpass2. It leaves PPEC and
  ZFilter alone, but shows what the simpler algorithms would have done.
- Dec is tuned only when Dec guiding is on Auto. RA-only setups work.
- It never changes guide exposure or the choice of algorithm. It only advises.
- Adaptive optics units are not supported.

## Limits of replay

- Longer exposures are imitated by averaging frames. Shorter ones cannot be tested.
- Backlash and lag are measured and included. Stiction and flexure are not.
- Hindsight sees star size only through N.I.N.A., and cannot see tilt or
  differential flexure.

## Tests

`python -m unittest tests/test_all.py` (about three minutes)

PHD2 is by the Open PHD Guiding team. The algorithm behaviour here is written to
match their open-source code (BSD licence). Hindsight is not affiliated with them.
