# Replica IMP front panel — circuit and layout

Everything below was read from the panel KiCad project (`imp-panel.net` and
`imp-panel.kicad_sch`). Items that still need a meter on the bench are collected
in section 8.

Conventions:

- Coordinates are millimetres from the KiCad schematic. The schematic was drawn
  over the PCB layout, so the positions correspond to the board.
- `colN` is the net name from the schematic. Columns are numbered **right to
  left** on the board: col0 is the rightmost column, col15 the leftmost.
- A lamp is lit when its column is driven **LOW**. A switch reads as closed when
  its column reads **LOW** with its row driven LOW.

## 1. What is different from the PiDP-10 panel

The multiplexing idea is the PiDP-10 one, but the panel is not the same circuit
with different pin numbers. With only three LED rows and three switch rows there
is nothing to decode, so the two 3-to-8 decoders and the phase-select line are
gone and the rows are driven directly.

| | PiDP-10 | IMP replica |
|---|---|---|
| LED rows | 7, selected by a 74HC238 from a 3-bit address | 3, one GPIO each, through a UDN2981A |
| Switch rows | 5, selected by a 74HC138 from the same 3-bit address | 3, one GPIO each |
| Phase select | GPIO22 (`xIO`) chooses which decoder owns the columns | none — the phase is implicit in the drive order |
| Columns | 18, shared | 16, shared |
| Row addressing | binary address into decoders | one-hot, drive the row pin |
| Lamps | 126 | 41 |
| Switches | 90 | 33 |

Consequence for the driver: there is no address to encode and no `xIO` line to
toggle. What replaces `xIO` is a rule: the three switch-row pins must be inputs
during the LED phase, and the three LED-row inputs must be low during the switch
phase.

## 2. GPIO assignment

22 GPIOs carry the panel. All are standard 40-pin header pins.

### LED rows — active HIGH

| Row | GPIO | Header pin | Path |
|---|---|---|---|
| led0 | 7  | 26 | P1 IN1 → OUT1 → `led0` (16 lamps) |
| led1 | 8  | 24 | P1 IN2 → OUT2 → `led1` (12 lamps) |
| led2 | 9  | 21 | P1 IN3 → OUT3 → `led2` (13 lamps) |

### Switch rows — active LOW, 820 Ω series

| Row | GPIO | Header pin | Net |
|---|---|---|---|
| row0 | 4 | 7  | 16 switches (SR0..SR15) |
| row1 | 5 | 29 | 12 switches (operator row) |
| row2 | 6 | 31 | 5 switches (4 option toggles + RESET) |

### Columns — 390 Ω series each

| Col | GPIO | Pin | Col | GPIO | Pin | Col | GPIO | Pin | Col | GPIO | Pin |
|---|---|---|---|---|---|---|---|---|---|---|---|
| col0  | 10 | 19 | col4  | 16 | 36 | col8  | 20 | 38 | col12 | 24 | 18 |
| col1  | 11 | 23 | col5  | 17 | 11 | col9  | 21 | 40 | col13 | 25 | 22 |
| col2  | 12 | 32 | col6  | 18 | 12 | col10 | 22 | 15 | col14 | 26 | 37 |
| col3  | 13 | 33 | col7  | 19 | 35 | col11 | 23 | 16 | col15 | 27 | 13 |

### Not part of the panel in this project

| Function | GPIO | Header pin | Connector |
|---|---|---|---|
| I2C SDA | 2 | 3 | J1 (4-pin `I2C/3.3V`) |
| I2C SCL | 3 | 5 | J1 |
| UART TX | 14 | 8  | P3 pin 1 (direct) |
| UART RX | 15 | 10 | P3 pin 2 (through divider R_S2/R_S3 and R_S1) |

## 3. Circuit description

### 3.1 LED rows — UDN2981A source driver

The three LED rows are driven by a UDN2981A, an 8-channel high-side Darlington
source driver (DIP-18), of which three channels are used:

- IN1..IN3 = pins 1..3 = GPIO7/8/9. The inputs are the enable: there is no
  separate output-enable pin.
- IN4..IN8 = pins 4..8, tied to ground (unused inputs must not float).
- Pin 9 (common supply) is fed from the Pi's +5 V through **D37**, a 1N4148.
- Pin 10 is ground.
- OUT1..OUT3 = pins 18..16 → `led0`, `led1`, `led2`. OUT4..OUT8 are open.

Each row net is the common **anode** of every lamp in that row. A lamp's cathode
sits on its column net, so the panel drives LEDs high-side and sinks them on the
column GPIO.

### 3.1.1 Off-state leakage, and the 10 kΩ row pull-downs

The UDN2981A output is a Darlington emitter follower: it sources current into the
row net and cannot sink it. An inactive channel therefore does not hold its row
at 0 V — the output is open, and nothing but leakage sits on the net.

That leakage is not negligible. In a Darlington the first transistor's
collector-base leakage becomes the second transistor's base current, so the pair
leaks roughly hFE times a single device's I_CBO. Allegro specifies I_CEX at
20 µA max at 25 °C (V_IN = 0.4 V, V_S = 50 V); the 200 µA figure in the older
UDN2981-84 data sheet is the same parameter at 70 °C. It rises with reverse
voltage and roughly doubles every 10 °C, so a warm board leaks more.

With no other path, that current leaves an off row through whichever LEDs have
their columns driven LOW — the only return path available — and the LED clamps
the row net at its own forward voltage for that current, around 1.1-1.3 V, which
is enough to glow faintly. That is why the ghost sits under the lit lamps of the
active row and nowhere else, why all three rows show it, and why no scan timing
removes it: it is DC, not a settling artefact. `--no-swscan` and any `--blank`
value leave it unchanged.

Fix as built: one 10 kΩ resistor from each row net (UDN outputs, pins 18/17/16)
to ground. 10 kΩ holds 20 µA at 0.2 V and 50 µA at 0.5 V, both well below the
LED's conduction knee; fitted to the first board it removed the ghost
completely. The cost when the row is on is about 0.3 mA out of the 50-60 mA a
fully lit row draws, and the resistor also discharges the row net at turn-off. A
hotter build, or a part at the high end of the leakage spread, can use 4.7 kΩ
(0.47 V at 100 µA, 0.94 V at 200 µA).

To measure a board's leakage: pause the scan on a single lit lamp and read DC
across that column's 390 Ω. I = V / 390 — 7.8 mV is 20 µA, 39 mV is 100 µA.

A push-pull row driver would avoid the problem at the source: the PiDP-10's
74HC238 actively drives an unselected row to 0 V and sinks its leakage. The
pull-downs are the cheap equivalent on this board.

### 3.2 Columns

Each column GPIO has a 390 Ω resistor in series with the column net. The same
390 Ω sets lamp current during the LED phase and is the series element in the
switch read path, so it protects the GPIO in both phases.

### 3.3 Switch rows

Each switch-row GPIO drives a row net through 820 Ω. A row net is the common side
of every switch in that row. Scanning drives one row LOW at a time.

### 3.4 The diode matrix, and why it is there

Every switch contact has its own 1N4148: **anode on the column net, cathode at
the switch contact**, switch common on the row net.

This is what makes the shared columns legal:

- **LED phase.** Columns are outputs. A closed switch would otherwise connect a
  driven row to a column output and fight it. The diode is reverse-biased in
  that direction (row → column) and blocks it.
- **Switch phase.** Columns are inputs with pull-ups. Current flows from the
  column pull-up through the diode and the closed switch into the driven-low
  row, dragging the column down. The diode is forward-biased here, so the read
  works.

Diode count: 37 matrix diodes (D1–D36, D38) plus D37 in the LED supply.

### 3.4.1 Prototype 1 build state — missing diodes

Eight matrix diodes are not fitted on the current board, so those switches cannot be read:
PFI and SENSE1-4 (row 1, columns 14..10) and MCLR, STORE/FETCH and P/P+1 (row 1,
columns 5..3 — the three between the rotary and RUN/SI/MA). POWER was fitted after the
first tests and reads correctly. Everything else — the 16 register toggles on row 0, the
option toggles and RESET on row 2 — is populated. An unreadable switch reads as open,
which is also what a switch in its down position reads, so the symptom is silent: the
software sees a perfectly legal 0 where a closed contact was expected.

### 3.4.2 Prototype 1 fault, 2026-12-03: column 6

Column 6 (GPIO18, header pin 12) reads low even with its internal pull-up enabled, and the
switch scan therefore reports it closed whatever the switches do. Three symptoms follow:
LED 10 on row 0 is dark, the rotary reads only odd detents (bit 0 of its code is always 1,
so detents 0, 2 and 4 — OP, B and P/Y — are unreachable), and register bit 6 cannot be
keyed.

It is **not** a plain short to ground. A short would light every lamp on that column
whenever its row is driven high, and they stay dark. The pair of symptoms — reads low, will
not light — points at the column's output stage instead: either GPIO18's driver is dead, or
its 390 Ω series resistor is open or bridged at the pad. Measure in this order:

1. GPIO18 to GND, panel idle. A few ohms: a bridge at the pad.
2. Across the column 6 series resistor. 390 Ω is healthy; open means a lifted joint, which
   by itself explains the dark lamps.
3. If both look healthy, map column 6 to another GPIO in `board_imp.c` and light row 0. If
   the lamp lights from the other pin, GPIO18's driver is dead.

### 3.5 Voltage budget and currents

```
Pi +5V            ~5.0 V (some supplies 5.35 V — see the note below)
- D37 drop        ~0.6 V
- UDN2981A Vce    ~1.0-1.5 V at these currents (Darlington, not a FET)
- LED Vf          ~2.0 V (3 mm LED, varies)
- column VOL      ~0.1 V
-----------------------------------------
across 390 Ω      ~1.0-1.5 V  →  roughly 3-4 mA per lit lamp
```

16 lamps in one row put roughly 50 mA through one channel; the UDN2981A is rated
500 mA per channel, so there is no thermal worry.

**Prototype 1 is too bright, and the fix is provisional.** At 390 Ω a lit lamp runs
at 3-4 mA peak, which with the panel's duty cycle is far more light than a 1969
panel gave. The first response is in software, not in copper: `ROW_GAP_NS` in
`src/panel/panel.c` inserts 1.7 ms of darkness after every row, which halves the
light (12 % duty to 5.8 %) at the cost of a 10 ms frame instead of 5 ms — 100 Hz,
still well clear of flicker. **That constant is a stopgap and should be set to 0
once prototype 2 has larger series resistors.**

For prototype 2, 1.5 kΩ per column is the recommended starting point: it takes the
peak from about 3.5 mA to about 1 mA, a quarter of the light, which is a clear step
rather than the 25 % that software alone can buy at a 60 Hz floor. If that is too
dim, 1 kΩ; if still too bright, 2.2 kΩ. The dimmest software level (level 1, 25 µs
of a row) survives all of these, because raising the resistor scales every level
alike.

The schematic carries a design note about D37: the diode drops the LED supply by
0.6 V because Raspberry Pi power supplies often deliver 5.35 V rather than
5.00 V, which overdrives the lamps and causes a "Pi Glow" effect in this circuit.

Switch read current is tiny: the column pull-up is on the order of 50 kΩ, so the
current through 390 Ω + diode + 820 Ω is about 50 µA. The column node therefore
sits near 0.5 V — well under the Pi's 0.8 V V_IL. That margin is why plain
1N4148 diodes are adequate and why a diode with a much higher forward drop would
not be.

One consequence worth knowing before debugging: with a lamp's row energised the
anode sits around 3.0-3.4 V, and a column that is "off" is driven to 3.3 V. The
margin is small by design. A glow there appears on lamps whose column is HIGH
while their row is lit; the leakage described in 3.1.1 appears instead under the
lamps that are lit, and scales with the pattern rather than with the anode
voltage. Check leakage first — it is the one that was actually found on the
built boards — then this margin.

### 3.6 Power

The panel is powered from the Pi's own 5 V and 3.3 V pins. There is no separate
supply and no power switching hardware: the POWER switch is a soft switch (see
`operation.md`).

## 4. Matrix maps

### 4.1 Lamp rows — 41 lamps

| Row | GPIO | Contents | Columns used | Spare |
|---|---|---|---|---|
| led0 | 7 | A0..A15, the 16-bit register display | col0..col15 | — |
| led1 | 8 | IMP1..IMP12, network indicators | col0..col11 | col12..col15 |
| led2 | 9 | IMP13..IMP24 (col0..col11) and POWER_LED (col15) | col0..col11, col15 | col12..col14 |

The lamps inside a row run with the column number: lamp bit *k* is on column *k*,
so column 15 is the leftmost lamp of the row and column 0 the rightmost.

led2 col6..col11 (IMP19..IMP24) are the rotary tell-tales: the mux lights exactly one
of them, dimmed to two of eight glow slices, so the selector position can be read from
the lamps instead of the knob's pointer. On an unused detent all six stay dark.

Note the two halves of the panel disagree on direction: on the IMP bank the
columns increase to the right (IMP1 is leftmost), while on the A bank and the SR
bank they increase to the left. This is only a naming/layout fact — the driver
always works in column order.

### 4.2 Switch rows — 33 switches

| Row | GPIO | Column | Switch | Ref | Notes |
|---|---|---|---|---|---|
| row0 | 4 | col15 | SR0 | SW5 | 16-bit switch bank, SR0 leftmost |
| row0 | 4 | col14 | SR1 | SW6 | |
| row0 | 4 | col13 | SR2 | SW7 | |
| row0 | 4 | col12 | SR3 | SW8 | |
| row0 | 4 | col11 | SR4 | SW9 | |
| row0 | 4 | col10 | SR5 | SW10 | |
| row0 | 4 | col9  | SR6 | SW11 | |
| row0 | 4 | col8  | SR7 | SW12 | |
| row0 | 4 | col7  | SR8 | SW13 | |
| row0 | 4 | col6  | SR9 | SW14 | |
| row0 | 4 | col5  | SR10 | SW15 | |
| row0 | 4 | col4  | SR11 | SW16 | |
| row0 | 4 | col3  | SR12 | SW17 | |
| row0 | 4 | col2  | SR13 | SW18 | |
| row0 | 4 | col1  | SR14 | SW19 | |
| row0 | 4 | col0  | SR15 | SW20 | rightmost |
| row1 | 5 | col15 | POWERON-SW | SW22 | |
| row1 | 5 | col14 | PFI-PFH | SW23 | |
| row1 | 5 | col13 | SENSE1 | SW24 | |
| row1 | 5 | col12 | SENSE2 | SW25 | |
| row1 | 5 | col11 | SENSE3 | SW26 | |
| row1 | 5 | col10 | SENSE4 | SW27 | |
| row1 | 5 | col9  | ROTARY code contact 2 | SW32 | 4-bit coded rotary, 6 detents used, see 4.2.1 |
| row1 | 5 | col8  | ROTARY code contact 8 | SW32 | |
| row1 | 5 | col7  | ROTARY code contact 4 | SW32 | |
| row1 | 5 | col6  | ROTARY code contact 1 | SW32 | |
| row1 | 5 | col5  | MASTER-CLEAR | SW28 | |
| row1 | 5 | col4  | STORE-FETCH | SW29 | |
| row1 | 5 | col3  | P/P+1 | SW30 | |
| row1 | 5 | col2  | MA/SI/RUN: MA | SW21 | SPDT throw |
| row1 | 5 | col1  | MA/SI/RUN: RUN | SW21 | SPDT throw; neither thrown = SI |
| row1 | 5 | col0  | START | SW31 | push button, momentary |
| row2 | 6 | col3  | ONOFF-HALTINH | SW1 | |
| row2 | 6 | col2  | WDT | SW2 | |
| row2 | 6 | col1  | AUTORESTRT | SW3 | |
| row2 | 6 | col0  | MEM.PRTCT | SW4 | |
| row2 | 6 | col11 | RESET | SW33 | toggle, used as a momentary |

Row 1 is fully populated: all sixteen columns carry something. Rows 0 and 2 leave
most of their columns unused.

#### 4.2.1 Rotary switch: pin-out and the rev A column rotation

The switch is an ECE ERD series rotary DIP, `ERD110RS` on this build, in the
"3:3" package: six pins, three per edge, with the four code contacts and **two
commons**:

    top edge, pin 1..3      1    C    4
    bottom edge, pin 4..6   2    C    8        (4 at the right end, 6 at the left)

So pin 2 and pin 5 are the same wiper node. **Pin 5 is not needed** — one common
is enough — and leaving it unconnected is correct. The `ERD210RS` variant is the
same 3:3 part with a shaft instead of the flat rotor: identical pin-out, identical
code, only the actuator and height differ, so the two can be mixed freely.

The code contacts are the binary weights of the detent: 1, 2, 4, 8, with 0 = all
open. Detents 0..9 therefore give 0, 1, 2, 3, 4, 5, 6, 7, 8, 9.

**Rev A error:** the four corner pads were wired to columns 6..9 in ring order —
top-left, top-right, bottom-left, bottom-right — which is contacts 1, 4, 8, 2, not
1, 2, 4, 8. Measured on the built board, the code seen by the firmware at detents
0..9 is 0, 1, 8, 9, 2, 3, 10, 11, 4, 5, so the first six detents read
OP, X, ?, ?, B, A instead of OP, X, B, A, P/Y, M.

`panel_rotary_fix()` in the panel layer undoes the rotation for this board
(bit0 ← bit0, bit1 ← bit3, bit2 ← bit1, bit3 ← bit2). Both testers go through it,
and the simulator glue must too. The next PCB should wire the code contacts to
col6..col9 in 1, 2, 4, 8 order, after which the call becomes the identity and
should be deleted.

### 4.3 Board layout

Positions from the schematic, in millimetres, with the panel's own grouping:

| Group | Y | X range | Pitch | Contents |
|---|---|---|---|---|
| IMP lamp row 1 | 101.60 | 171.45 → 255.27 | 7.62 | IMP1..IMP12, left to right |
| IMP lamp row 2 | 118.11 | 171.45 → 255.27 | 7.62 | IMP13..IMP24, left to right |
| IMP option toggles | 106.68 | 102.87 → 137.16 | 11.43 | ONOFF-HALTINH, WDT, AUTORESTRT, MEM.PRTCT left to right (col3 → col0) |
| A lamp row | 180.34 | 107.95 → 222.25 | 7.62 | A15..A0, left to right (col15 → col0) |
| RESET | 177.80 | 245.11 | — | right of the A lamp row |
| SR switch bank | 213.36 | 85.09 → 260.35 | 11.43 | SR0..SR15 left to right, in four groups of four (12.7 mm gaps between groups) |
| Operator row | 257.81 | 35.56 → 255.27 | ~11.43 | POWERON-SW, PFI-PFH, SENSE1..4, ROTARY, MASTER-CLEAR, STORE-FETCH, P/P+1, MA/SI/RUN, START |
| POWER_LED | 259.08 | 55.88 | — | beside the power switch |

The four option toggles sit vertically between the two IMP lamp rows, to their
left. The rotary is noticeably wider than the toggles: it occupies 40 mm of the
operator row on its own.

### 4.4 Columns shared between halves

Two columns are used by both the IMP and the H316 halves, which looks like a
wiring error at first glance and is not:

- column 15 (GPIO27): POWERON-SW on row1, POWER_LED on row2.
- column 11 (GPIO23): SENSE3 on row1, RESET on row2.

## 5. Scanning sequence

The multiplex runs in its own real-time thread, in the same process as the
simulator, with no locks: the lamp and switch words are single aligned
half-word stores, so the panel can never see a torn value. The panel is allowed
to display state that is a fraction of a millisecond stale.

#### The two rules that govern the matrix

Neither is an optimisation; both prevent readings that look like hardware faults.

1. **At most one LED row is HIGH at any instant.** Two rows high at once means a
   column that is LOW lights a lamp in each of them, and the display is no
   longer addressed. Every row is therefore driven LOW before the next one is
   enabled, never simply handed over.
2. **While the switches are read: all LED rows LOW, exactly ONE switch row LOW,
   and every other switch row driven HIGH.** The LED rows must be low or a driven
   column would fight the row through a closed switch's diode. The unscanned
   switch rows must be HIGH rather than left as inputs, because an input pin's
   pull is whatever the pad happens to have — on the Pi 4 the power-on default
   is pull-down, and a row sitting at ground pulls its column down through a
   closed switch exactly like a switch in the row being scanned would. That is a
   phantom reading, and it is indistinguishable from a real one. Driving the
   row high reverse-biases that switch's diode, so the column stays where the
   pull-up put it.

### 5.1 LED phase — for each row r = 0, 1, 2

1. all three LED rows LOW; switch rows tri-stated for this phase (see below)
2. columns = OUTPUT
3. drive the 16 column levels from the lamp word for row r
4. row r HIGH — and it is the only row that is high
5. dwell
6. row r LOW again, before anything else changes

Steps 3-5 are the ghost-free order: data is loaded while dark, the row is
enabled only once the columns have settled, and it is switched off before the
data changes for the next row.

The switch rows are tri-stated for the whole LED phase rather than driven high:
a closed switch on a row driven high would sink current out of a column GPIO
that is driving high for a lamp that is off — about 2.4 mA per switch through
390 Ω + diode + 820 Ω, and sixteen of them on one row would sum to roughly
38 mA into a single pin.

### 5.2 Switch phase

1. all three LED rows LOW (lamps dark, so nothing competes for the columns)
2. columns = INPUT with pull-ups
3. all three switch rows = OUTPUT HIGH, so that no unscanned row can sink
4. for each row r: switch row r LOW, settle, read the 16 columns, switch row r
   HIGH again; the other two rows stay HIGH throughout
5. restart the LED phase, which tri-states the switch rows again

One switch, RESET, is a slide switch on this replica standing in for the
original's momentary button. The mux turns its rising edge into one pulse:
`panel_oneshot(row, col, ms)` names the position (row 2, col 11) and the pulse
length (500 ms), the pulse appears in the words block (`pulse` bit 11) and it
ends on time even though the switch is still closed. The switch has to be opened
and closed again before it fires a second time — the operator's half of the
momentary action. Nothing else in the layer knows which switch that is.

The scan runs at **10 Hz** (`sw_interval_ms`), not once per frame: the switches
are human-operated, and scanning them 1800 times a second cost more than driving
the lamps did. Between scans the switch rows stay tri-stated and the words keep
their last values. The settle is 100 µs per row — free at this cadence, and it
leaves the column pull-up (390 R into ~100 pF against 50 k) no excuse.

Consequence to know about: a momentary contact shorter than 100 ms can fall
between scans. RESET is the only momentary switch on the operator row; if it
ever feels unreliable, set `sw_interval_ms` to 40-50 (20-25 Hz) — the cost is
still negligible.

### 5.3 Blanking interval

A guard time after each row is switched off, before the columns change, is kept
in the code. It is probably not needed: the UDN2981A is a Darlington array with a
finite storage time, and the intent is to let the output stage finish turning off
before the next row's data appears on the shared columns. It costs almost
nothing at these speeds.

### 5.4 Timing budget

| | PiDP-10 | IMP replica |
|---|---|---|
| Rows to scan | 7 LED + 5 switch | 3 LED + 3 switch |
| Dwell per row | 50 µs | choose; 100-200 µs is comfortable |
| Frame at 100 µs dwell | ~450 µs | ~330 µs |
| Frame at 200 µs dwell | — | ~630 µs |
| Duty per row | ~12 % | ~30 % |

Fewer rows and a much lighter matrix mean this panel can afford a longer dwell
than the PiDP-10 for the same frame rate, which is why the lamps should come out
noticeably brighter at the same or lower thread load.

Measured on the built panel, switch scan included (10 Hz), with the thread's
timer slack set to 1 ns: 150 µs dwell gives 0.55 ms per frame (1800 frames/s),
500 µs gives 1.76 ms (570 frames/s) and 1200 µs gives 3.86 ms (259 frames/s).
The frame rate is set by the dwell because the frame is dominated by what the
rows sleep.

### 5.5 Thread and privileges

Same approach as PiDP-10: a pthread on SCHED_FIFO for the multiplexing loop.

One driver at a time: `panel_start()` takes `/tmp/imp-panel.lock` with a
non-blocking `flock`, writes its pid into it and fails with `EBUSY` if another
process holds it, printing the holder's pid. `--static` and `--probe` take the
same lock. Two muxes on one matrix drive each other's rows, which reads as a
wiring fault — the lock makes that impossible rather than a matter of discipline,
and it is released by the kernel when a driver is killed.

The mux consumes and produces one small block of words (`panel_words_t`: three
lamp words in, three switch words out). By default that block lives inside
`panel_t`; `panel_set_words()` points the mux at another one. That is the hook
for the planned split in which the panel is its own process beside the simulator
and the two exchange lamp and switch words through shared memory — the mux does
not care where the block is.

Hardware access goes through the `pinctrl` library of Raspberry Pi's `utils`
package, vendored in `src/pinctrl/` (BSD-3, taken from the PiDP-10 tree). It
finds the GPIO controller from the device tree and hides the per-SoC
differences, which matter here for one specific reason: the panel's 16 column
lines have no pull-up resistors of their own, so the read path depends on the
SoC's internal pull-ups — and the register that selects them is not the same on
BCM2835/2711/2712. A hand-written mmap backend for one Pi is silently wrong on
the others; this one covers Pi 2 through Pi 5.

Access is through `/dev/gpiomemN`, which on Raspberry Pi OS is `root:gpio 0660`,
so membership of group `gpio` is all that is needed. Only the `/dev/mem`
fallback path needs root. Raising the thread to SCHED_FIFO is a separate
privilege: `cap_sys_nice` on the binary, which is what `install.sh` and
`make privileges` set. The setuid bit PiDP-10 also sets is harmless and kept for
consistency, but on current Raspberry Pi OS the group membership is what
actually gets the panel talking.

### 5.6 Lamp persistence — the glow

A filament lamp does not switch, it heats and cools. The panel is driven by LEDs,
but the display should behave like the machine's panel, so the mux gives every
lamp an intensity and fades it: 140 ms from dark to full, 240 ms back down (the
default of `imp-panel-test2`; `--fade-in`/`--fade-out` set them).

The matrix has one knob per lamp — on or off while its row is lit — so intensity
is made by burning the lamp for the first L of 8 slices of its row slot (leading
edge). At the 150 µs dwell a slice is 18.75 µs: a lamp at L = 2 is lit for the
first 37.5 µs and dark for the rest, which the eye integrates to a quarter of
full brightness at the frame rate.

- The fade runs once per frame in 8.8 fixed point (`lv[]`), so its speed does not
  depend on the frame rate; the measured frame duration sets the step.
- `levels = 1` — the panel layer's default, and `--flicker` on the test program —
  is the plain on/off panel and takes exactly the old code path.
- Slice boundaries are absolute deadlines taken from the moment the row came on,
  and a boundary with no lamp at that level is skipped without waking at all. A
  full row stepping together costs about sixteen GPIO writes at a boundary; a
  single lamp costs one.
- The thread sets `PR_SET_TIMERSLACK` to 1 ns. The default 50 µs slack is longer
  than a slice and would smear the levels; with the tight timer each sleep is the
  length it says, which is also why a frame is now ~0.70 ms where the same code
  used to take ~1.17 ms (the slack was inflating every sleep by ~50 µs).
- Measured cost on the Pi 4, with the switch scan at 10 Hz: ~13 % of one core at
  1800 frames/s with the glow (a few points above flicker). A slice wakeup costs
  about 12 µs of CPU and the glow makes ~5 per frame, so the bill is the frame
  rate first and the glow second. 250 Hz is the floor the design is held to and
  is well above flicker fusion; 400-800 Hz is a comfortable product target.

## 6. Pins reserved by other functions — read this before enabling anything

- **SPI is impossible on this pinout.** SPI0 uses GPIO7/8/9/10/11, which are our
  three LED rows and col0/col1; SPI1 (aux) uses GPIO16-21, which are col4..col9.
  Both hardware SPI peripherals collide with the matrix. Any future SPI device
  needs a pinout revision or bit-banging on spare pins.
- **UART** (GPIO14/15) goes to P3 only. If the Pi's serial console is enabled —
  the default on Raspberry Pi OS, `console=serial0,115200` in `cmdline.txt` — the
  console owns those pins. It must be disabled before the serial link is used.
- **I2C** (GPIO2/3) goes to J1 only and does not touch the matrix. Note the Pi has
  no on-board pull-ups on those pins suitable for a bus; J1 is labelled
  `I2C/3.3V`, so the pull-ups presumably live on the attached board.
- **P3 serial divider**: `R_S2` and `R_S3` (820 Ω each, in parallel = 410 Ω) in
  series from P3 pin 2, with `R_S1` (820 Ω) to ground on the GPIO side, gives a
  5 V → 3.3 V divider. The schematic note says: leave out `R_S2` and fit a jumper
  in place of `R_S1` when using a 3.3 V adapter.

## 7. Bill of materials (panel board)

| Part | Count | Note |
|---|---|---|
| LED, 3 mm | 41 | 16 + 12 + 13 across the three rows |
| Switch | 33 | 31 × SPDT symbol used as SPST, 1 × SPDT (MA/SI/RUN), 1 × 4-bit coded rotary |
| 1N4148 | 38 | 37 matrix diodes + D37 in the LED supply |
| Resistor 390 Ω | 16 | one per column |
| Resistor 820 Ω | 6 | three switch rows, three in the serial divider |
| Resistor 10 kΩ | 3 | one per LED row net to ground: UDN off-state leakage (3.1.1) |
| UDN2981A | 1 | DIP-18, 3 of 8 channels used |
| 40-pin header | 1 | Raspberry Pi |
| 4-pin header | 2 | J1 I2C, P3 TTL serial |
| Mounting hole | 20 | M1..M20 |

## 8. To confirm on the bench

1. ~~Rotary detent codes.~~ Measured. They are plain binary weights on the four
   contacts, but the rev A board wires them to the columns in the wrong order —
   see 4.2.1. Software compensates; fix the footprint on the next PCB.
2. The 4-position and 3-position switches may be the "cheap" variety that can
   briefly close two contacts while passing through. If so, the decoder needs
   cleanup logic (ignore transient double closures) rather than trusting a
   single scan.
3. Lamp current and brightness: measure the voltage across one 390 Ω resistor
   with a lamp lit, and confirm the off-state margin of section 3.5.
4. Blanking interval: confirm the UDN2981A turn-off behaviour by shortening the
   guard time until ghosting appears, then keep a comfortable margin.
5. Switch-row tri-state: verify in firmware that a full row of closed switches
   with the rows tri-stated during the LED phase really draws nothing.
