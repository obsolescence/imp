# IMP replica — front panel

Hardware and operating notes for the 1:2 scale replica of the BBN/Honeywell IMP
(the ARPANET Interface Message Processor), plus the code that drives its front
panel from a SIMH-based IMP simulator.

The panel is a matrix of LEDs and switches driven directly from Raspberry Pi
GPIOs, in the tradition of the PiDP machines: 3 LED rows, 3 switch rows and 16
shared columns, with a real-time multiplexing thread inside the simulator.

## Documents

- `doc/hardware.md` — the circuit: GPIO assignment, the diode matrix and why it
  exists, the Darlington LED-row driver, matrix maps, and the scan timing the
  driver must respect.
- `doc/operation.md` — what every lamp and switch means, its function on the
  original machine, and how the panel is operated.

## Installer

This repository lives in `/opt/imp`, like the other Obsolescence projects. The
installer derives every path from its own location, so a checkout elsewhere works
too, but `/opt/imp` is the convention and everything below assumes it.

```
./install.sh                 interactive menu
./install.sh --install       dependency check + install, then the privileges
./install.sh --privileges    re-apply setuid + cap_sys_nice (after every rebuild)
./install.sh --check         report the state of the machine, change nothing
DRY_RUN=1 ./install.sh       simulate the whole flow, change NOTHING
```

Same style as the agent-pdp1 installer: two-zone VT-100 screen, streaming log,
plain mode when there is no terminal, safe to re-run. It sets the two things the
panel driver needs — group `gpio` for `/dev/gpiomem`, and `cap_sys_nice` plus the
setuid bit on the simulator binary — and states that both must be re-applied
after every recompilation, because a new binary loses them.

## Test program

```
make                 # builds bin/imp-panel-test and bin/imp-panel-test2
make privileges      # cap_sys_nice + setuid on both (sudo, after every build)
bin/imp-panel-test   # TUI: reads the switches, drives the lamps
bin/imp-panel-test2  # the same, with lamp persistence (the glow)
```

No root needed to run it if you are in group `gpio`.

Only one program drives the panel at a time. The mux takes `/tmp/imp-panel.lock`
with a non-blocking `flock`, writes its pid into it, and refuses to start if
another instance (or the simulator later on) already holds it — naming that pid.
A stale file is harmless: the kernel drops the lock the moment the holder dies,
and killing a driver is exactly the case that used to leave two muxes fighting
over the same matrix.

`imp-panel-test2` is the same tester with the glow built in: every lamp fades in
over 140 ms and out over 240 ms, by giving it a fraction of its row slot, so the
panel glows like filament lamps instead of flickering. `--flicker` gives the hard
on/off of the first program, `--fade-in`/`--fade-out` set the times and `--dwell`
the row slot. The mux asks for tight timers so a slice is the length it says;
that is why both programs now run a frame in ~0.55 ms instead of ~1.2 ms — and
why `--dwell 215` (or so) is what restores the brightness the panel had before.
The switches are read 10 times a second, not once per frame: they are
human-operated and a scan costs more than a row of lamps.

Bring-up aids: `--static R` drives LED row R (0, 1 or 2) high with all sixteen
columns low and no multiplexing, so that row's lamps stay on steadily — the
state to put a meter on; `--solid` lights everything through the normal mux;
`--switches` reads the switch matrix and drives no LED at all (all three LED
rows stay low), printing the decoded state whenever it changes; `--no-swscan`
is a diagnostic that skips the switch phase outright — switch rows held high,
columns pulled up, no reads — so the lamps can be judged with no switch
activity in the frame (the switch words then stop changing, and the frame runs
faster because the scan is not paid for); `--headless N` runs N frames with the
lights pattern and prints timing plus a coverage check.

Keys: `q` quit, `1` lights test (the flashing pattern), `m` manual, `p` lamp
walk, `space` pause. It starts in the lamp walk — one lamp at a time, 250 ms
each, 35 lamps in a pass of about 9 seconds (IMP19-24 are left out: the mux owns
them, see below). The first time you move any
switch it drops out of the running light by itself: from then on the 16-lamp
row mirrors the 16 switches, and RESET clears it for half a second. The rotary
line shows the corrected detent, with `[raw N]` appended while the rev A wiring
correction of hardware.md 4.2.1 is in force.

Patterns: the A row runs a synthetic instruction stream (6-bit command field,
10-bit address scanning 0..1023), IMP1-4 and IMP5-8 are two slow binary
counters, IMP9-18 show a two-lamp packet crossing the panel with a flash as it
arrives, and POWER_LED follows the power switch. `--headless N` runs N mux
frames without the TUI and prints timing plus a coverage check proving that all
35 driveable lamps are exercised.

IMP19-24 do not take part in any pattern. They are the rotary tell-tales, driven
by the mux itself: IMP19..IMP24 = OP, X, B, A, P/Y, M, exactly one of them lit
and dimmed to two of the eight glow slices, none on an unused detent. That way
the selector position can be read from the lamps when the knob's pointer is
wrong. Dimming uses the slice machinery, so with `--flicker` (levels < 2) these
six show at full brightness.

## Status

Documentation, installer and a panel test program. The simulator itself is not
here yet; the test program is the bring-up step before the panel driver moves
into it. Items that still need bench confirmation are listed at the end of each
document.

## Sources

- KiCad panel project (`imp-panel`): schematic, netlist, SVG plot.
- Honeywell, *Intermodem Processor System — Instruction Manual*, January 1970
  (the BBN IMP hardware manual; display panel controls and indicators).
- Honeywell, *DDP-516 Users Guide*, March 1967 (control console: registers,
  selectors, pushbuttons).
- The PiDP-10 front panel driver as the software template for the multiplexing
  thread.
