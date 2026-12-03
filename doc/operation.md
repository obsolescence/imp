# Front panel — controls, indicators and operation

This is what the panel *means*: every lamp, every switch, what it did on the
original machine, and how an operator uses it.

## 1. What this panel is

The original IMP had **two separate front panels**, and the replica fuses them
into one board:

- the **IMP display panel** (assembly B8): 24 status indicators and four option
  toggles, added by BBN to the standard machine;
- the **DDP-516 control console** (assembly A8): the 16-bit register display, the
  16 data switches, the operator row, and the power controls.

Sources:

- Honeywell, *Intermodem Processor System — Instruction Manual*, January 1970,
  prepared for Bolt, Beranek and Newman. Table 3-1 (display panel controls and
  indicators) and the option descriptions in section IV.
- Honeywell, *DDP-516 Users Guide*, March 1967. Section II and Tables 2-1
  (registers displayed), 2-2 (pushbuttons), 2-3 (selector switches), 2-4 (OP
  display).
- BBN, *Operating Manual for the IMP*, Report No. 1877, August 1972
  (`doc/bbn-report-1877-operating-manual.pdf`). Section 1.5 "Inspecting or Changing
  a Memory Location" and Table 1-1 for the meaning of every control. This is the
  operator's document and it outranks the others for procedures.

Where the replica differs from the original, it is called out and the reason
given.

## 2. Layout

Top half, left to right:

```
  +-------------------------------------------------------------+
  | IMP24 ... IMP13   (row 2, 12 lamps)                          |
  | [ONOFF][WDT][AUTO][MEM]   IMP12 ... IMP1   (row 1, 12 lamps) |
  +-------------------------------------------------------------+
  | A15 .............................. A0        [RESET]         |  16 lamps
  |  O   O   O   O   O   O   O   O   O   O   O   O   O   O  O  O |  16 switches
  +-------------------------------------------------------------+
  | [PWR][LED] [PFI] [S1][S2][S3][S4] [ROTARY] [MCLR][S/F][P+1][MA-SI-RUN][START] |
  +-------------------------------------------------------------+
```

The IMP bank runs with the column numbers increasing to the right (IMP1 is
leftmost); the A bank and the SR bank run the other way (col15 leftmost). That is
a layout fact only — the electrical map is in `hardware.md`.

## 3. Top half — IMP indicators and options

### 3.1 The 24 indicators

Two sources settle these: the IMP manual Table 3-1 (*"Indicators 1 through 16 display
the data on the output transfer bus (OTBxx)"*), and the IMP program itself, whose
lights table names every bit. From the 1973 listing (IMP,3050,IMP):

    LITES=OTA 26                    ; the display register, device 026 octal
    LITT:  LINE     /1 - 100000  1st channel dead
           LINE+1   /2 -  40000  2nd channel dead
           LINE+2   /3 -  20000  3rd channel dead
           LINE+3   /4 -  10000  4th channel dead
           HIHD     /5 -   4000  host 1 dead
           HIHD+1   /6 -   2000  host 2 dead
           HIHD+2   /7 -   1000  host 3 dead
           HIHD+3   /8 -    400  host 4 dead
           TPOPEN   /9 -    200  TIP has open connection

**IMP1..IMP16** are the 16-bit word the program wrote to that register, lamp 1 =
bit 15 down to lamp 16 = bit 0. A lit lamp means the condition is true — line dead,
host dead, TIP open — so a healthy IMP shows lamps 1-9 dark. Lamps 1-4 are the four
modem channels and 5-8 the four hosts, one lamp per line; the four read together as a
4-bit number (0-17 octal), not as a decoded octal digit. Lamps 10-16 are asserted by
nothing in this program.

**IMP17..IMP18** have no source: silent in the manual, absent from the program's
16-bit display word, absent from the H316 device, and absent from the IMP patches in
the simulator tree. Left dark by decision — an invented lamp is worse than a dark one.

**IMP19..IMP24** are the rotary tell-tales. The knob is fitted with a pointer that
cannot be trusted, so the last six IMP lamps repeat the register-selector position
instead: IMP19 = OP, IMP20 = X, IMP21 = B, IMP22 = A, IMP23 = P/Y, IMP24 = M. Exactly
one is lit and it is dimmed to two of the eight glow slices, so it reads as an
indicator and not as a network condition; on an unused detent none of the six is lit.
This is a board function, not a machine one — the overlay lives in the mux
(`lamp_row()`), so neither the tester nor the simulator drives it.

Layout: IMP1..IMP12 are led1 col0..col11, IMP13..IMP24 are led2 col0..col11, and
POWER_LED is led2 col15.

In the simulator the word is already there: device 026 is the WDT, `wdt_io` latches
every OTA into `wdt_lights` (h316_rtc.c), and `SHOW WDT` displays it as LIGHTS.

### 3.2 The four option switches

All four are toggles, all four are **up = ON**, and each one enables a hardware
option that the IMP carried. None of them is read by the program as an input
bit; they gate hardware.

| Switch | Manual designation | Type | Function (manual) |
|---|---|---|---|
| ONOFF-HALTINH | HALT INH | SPDT toggle | Enables the halt inhibit logic when set to ON |
| WDT | W.D.T. | SPDT toggle | Allows the watchdog timer option to be enabled when in the ON position |
| AUTORESTRT | AUTO RESTART | DPDT toggle | Enables the automatic restart circuit when set to ON |
| MEM.PRTCT | MEMORY PRTCT | SPDT toggle | Enables the memory lockout logic when set to ON |

What they mean in practice:

- **HALT INH.** With the option enabled, a HALT cannot stop the machine: Report 1877
  Table 1-1 says HLT *"is treated as a NOP instruction except in the case of a power
  failure"*, where the inhibit is overridden so the machine can still go down. This is
  how an IMP was guaranteed to keep running: the software was not trusted to avoid
  halting, the switch was.
- **W.D.T.** Up = enabled, down = disabled. The timer runs from a 65 Hz clock into a
  12-bit counter and raises an interrupt to location 62; if the program does not kick
  it with OCP '0026, the escalation ends with the CPU being turned off after about
  twelve minutes. It is inert in the simulator, which models only this option's lights
  register.
- **MEMORY PRTCT / memory lockout.** Protects memory against writes so a runaway
  program cannot destroy critical data. On the IMP this option added protection
  for locations 60, 62 and Sector I; the standard machine separately protects the
  key-in loader area (locations 1-17 octal) unless the console is in MA mode.
- **AUTO RESTART.** Relay and program-start logic that brings the machine back
  after a power failure: it presses START on the operator's behalf. The replica has
  no power failure to recover from — the simulator always starts powered, and opening
  the switch ends the session — so it acts on the next closest event instead, a HALT.
  With the switch up, a halted machine restarts at 00000 after five seconds. Invisible
  to the program either way.

Three of these switches the simulated machine has to *consult* rather than merely
display: HALT INH, AUTO RESTART and POWER. W.D.T. and MEMORY PRTCT remain
display-only — documented, scanned, inert.

## 4. Bottom half — the H316 control console

### 4.1 The 16-lamp register display

The lamps are dual-labelled: as register bits (1-16), and with the meanings of
the machine flip-flops that the same lamps show when the OP register is selected.

Left to right across the panel. "Honeywell bit" is the machine's own numbering,
in which bit 1 is the leftmost and most significant; the silkscreen uses the
modern numbering (A15 leftmost, A0 rightmost). Both describe the same lamp.

| Pos | Column | GPIO | Silkscreen | Honeywell bit | OP legend | OP meaning |
|---|---|---|---|---|---|---|
| 1  | col15 | 27 | A15 | 1  | T1 | timing level 1 |
| 2  | col14 | 26 | A14 | 2  | T2 | timing level 2 |
| 3  | col13 | 25 | A13 | 3  | T3 | timing level 3 |
| 4  | col12 | 24 | A12 | 4  | T4 | timing level 4 |
| 5  | col11 | 23 | A11 | 5  | F  | fetch cycle |
| 6  | col10 | 22 | A10 | 6  | I  | indirect cycle |
| 7  | col9  | 21 | A9  | 7  | A  | execute cycle |
| 8  | col8  | 20 | A8  | 8  | C  | c-bit (carry) |
| 9  | col7  | 19 | A7  | 9  | PI | permit interrupt |
| 10 | col6  | 18 | A6  | 10 | —  | unassigned |
| 11 | col5  | 17 | A5  | 11 | ML | memory lockout (option) |
| 12 | col4  | 16 | A4  | 12 | EA | extended addressing / bank switching (option) |
| 13 | col3  | 13 | A3  | 13 | DP | double precision (option) |
| 14 | col2  | 12 | A2  | 14 | —  | unassigned |
| 15 | col1  | 11 | A1  | 15 | MP | memory parity error |
| 16 | col0  | 10 | A0  | 16 | P  | I/O parity error |

Note the pitfall: "A" in the OP column is the *execute cycle*, not the A register.
The two unassigned positions are genuinely unassigned in the original, which is
why they are blank on the silkscreen.

### 4.2 The rotary — register select

Six detents are used, clockwise: **OP, X, B, A, P/Y, M**. Electrically the switch
is a 4-bit code on columns 6..9 of switch row 1 (col6 = LSB).

| Code (cols 9..6) | Detent | What the 16 lamps then show |
|---|---|---|
| 0 | OP | the machine flip-flops of table 4.1 (T1..P) |
| 1 | X | the index register |
| 2 | B | register B (secondary arithmetic/logic) |
| 3 | A | register A (primary arithmetic/logic) |
| 4 | P/Y | register Y, the memory address register. Only Y is ever displayed: in MA mode Y and P hold the same data, in SI mode P = Y + 1 (Report 1877, Table 1-1) |
| 5 | M | register M, the memory buffer — the contents of the location in Y |

Per the manual: in MA mode P and Y hold the same address; in SI or RUN mode P
holds an address one greater than Y. That is why they share a detent and why the
panel cannot show both at once.

Codes 6..15 are undefined. The physical switch may have 10 or 16 detents, so the
decoder must tolerate an out-of-range code rather than invent a mapping.

The selected detent is repeated on IMP19..IMP24 (section 3.1), so the position can be
read from the lamps even when the knob's pointer is wrong: OP, X, B, A, P/Y, M in that
order, one dim lamp, none on 6..15.

What the simulator can supply: X, and OP's C, EA and DP flags, are live globals; A and
B are `saved_AR` and `saved_BR`, written only when `sim_instr` returns, so a running
machine shows the value from the last halt; Y and M do not exist outside the
instruction loop until they are made CPU state (section 6, decision 9).

### 4.3 Switches

Everything below is a toggle unless stated. All of the operator row is on switch
row 1; the four option toggles and RESET are on switch row 2.

| Control | Ref | Row/col | GPIO | Type | Function (manual) |
|---|---|---|---|---|---|
| POWERON-SW | SW22 | row1 col15 | 27 | toggle, latching | Power. Up = on. |
| PFI-PFH | SW23 | row1 col14 | 26 | toggle | PFI = let the machine take a program interrupt when power fails. PFH = let it halt. |
| SENSE1 | SW24 | row1 col13 | 25 | toggle | Program-readable sense switch 1. Up = set, down = reset. |
| SENSE2 | SW25 | row1 col12 | 24 | toggle | Sense switch 2 |
| SENSE3 | SW26 | row1 col11 | 23 | toggle | Sense switch 3 |
| SENSE4 | SW27 | row1 col10 | 22 | toggle | Sense switch 4 |
| ROTARY | SW32 | row1 col6..9 | 18,19,20,21 | coded rotary | Register select, section 4.2. The rev A board wires the four code contacts to these columns in the order 1, 4, 8, 2 instead of 1, 2, 4, 8; `panel_rotary_fix()` corrects it in software (hardware.md 4.2.1). |
| MASTER-CLEAR | SW28 | row1 col5 | 17 | toggle | MSTR CLEAR: clears A, B, P, Y and M; forces timing to the state after a HLT; initialises standard peripherals and options. Leaves memory and X alone. |
| STORE-FETCH | SW29 | row1 col4 | 16 | toggle | In MA mode: STORE = write to memory, FETCH = read from memory. Ignored outside MA. |
| P/P+1 | SW30 | row1 col3 | 13 | toggle | In MA mode: P = access one specific address, P+1 = access consecutive addresses. Ignored outside MA. |
| MA/SI/RUN | SW21 | row1 col2 = MA, col1 = RUN | 12, 11 | 3-position | MA = memory access, and it disables the protection of locations 1-17 octal. SI = single instruction. RUN = normal. Centre position closes neither throw and is SI. |
| START | SW31 | row1 col0 | 10 | push button | Starts the machine in all modes. The original lights an indicator in the RUN condition; this panel version does not fit that lamp — POWER_LED (led2 col15) is the only lamp in this row. |
| RESET | SW33 | row2 col11 | 23 | toggle, used as momentary | CLEAR: clears the register currently displayed (A, B, P/Y or M only). |
| ONOFF-HALTINH | SW1 | row2 col3 | 13 | toggle | HALT INH option (3.2). Simulator: implemented. |
| WDT | SW2 | row2 col2 | 12 | toggle | Watchdog timer option (3.2). Simulator: inert. |
| AUTORESTRT | SW3 | row2 col1 | 11 | toggle | Auto restart option (3.2). Simulator: implemented as a restart five seconds after a HALT. |
| MEM.PRTCT | SW4 | row2 col0 | 10 | toggle | Memory lockout option (3.2). Simulator: inert. |

On the replica RESET is a slide switch, not a button, so the panel firmware
turns the rising edge into a single 500 ms pulse and ignores the switch until it
has been opened again. That reproduces the original's momentary action without
asking the operator to hold anything.

The rotary and MA/SI/RUN are the only multi-position controls; both are decoded,
not read as single bits.

### 4.4 The two clears — do not confuse them

The original machine has two separate clears with very different scope, and the
replica keeps both:

| | RESET | MASTER-CLEAR |
|---|---|---|
| Original name | CLEAR | MSTR CLEAR |
| Scope | the register currently selected for display | the machine |
| Clears | A, B, P/Y or M — whichever the rotary points at | A, B, P, Y and M |
| Also does | nothing | forces timing to the post-HLT state; initialises standard peripherals and options |
| Leaves alone | everything else | memory, and register X |
| Type | momentary | level |
| Placement | right of the lamp row, next to what it acts on | in the operator row with the other machine controls |

Register X is never cleared by either: it can only be written through memory
location 000008 octal.

For the simulator this means two different actions, not one: MASTER-CLEAR is the
equivalent of a machine reset, while RESET is a small, register-selected clear.

## 5. Operating the panel

The procedures below are BBN Report 1877 §1.5 and Table 1-1, adapted where the
replica's hardware differs. The one real difference is data entry — see 5.3.
Note the control flow, because it is easy to assume otherwise: the STORE/FETCH
switch only selects the direction, and **START executes the transfer** — "The START
pushbutton is then pressed to execute the memory access operation" (Table 1-1).

### 5.1 Power, and ending a session

The simulator always starts powered, whatever position the switch is in, and the
POWER_LED is lit for the whole session for the same reason: the host was already
running before the panel came up, so there is no power-on event to show. The machine
does come up reset — A, B, X, P and M all zero — which is the state the original
reached through the master clear that power-on performed.

The switch therefore has exactly one action, and it is a hard one. **Sliding it from
on to off powers the machine down:** the glue runs `/opt/imp/scripts/imp-poweroff`,
which shuts the Pi down, so the whole replica goes dark the way the real machine
does. That is how a session ends — it is a panel action, not a console command — and
it is why the switch has to be cycled back up before it can fire again. If the machine
is executing when the switch opens the CPU thread does the shutdown at the next
instruction boundary; if it is halted or sitting at the SCP prompt, the mux thread
does it. `IMP_PANEL_POWER=exit` in the environment stops only the simulator, which is
what bench work wants.

AUTO RESTART has no power-on to act on any more, so it acts on a HALT: with the switch
up a halted machine restarts at location 00000 by itself after the delay; with it down
the machine waits for START. The delay is a constant of the simulator, not a relay:
5000 ms (section 8).

### 5.2 Display a register

Turn the rotary to X, A, B, OP, P/Y or M. The 16 lamps show that register. No
other action is needed; the display follows the machine state continuously.

### 5.3 Load a register

On the original, the 16 lamps *are* illuminated pushbuttons: you press CLEAR,
then press the buttons for the bits you want as 1s, and each press sets that bit.

The replica replaces the illuminated pushbuttons with 16 toggle switches, so the
replica treats **flipping a switch up as the press**: it sets that bit in the
currently displayed register, and the lamp lights. The switch must be flipped
back down before it can set another bit — it is a pushbutton that stays pressed
until released.

Procedure:

1. Set the rotary to A, B, X, P/Y or M. OP is read-only: it shows machine
   flip-flops, not a register.
2. Press RESET to clear the register. All 16 lamps go dark.
3. Flip up the toggles for the 1 bits, one at a time, returning each to down.
   Each flip lights its lamp as it sets the bit.
4. The register holds the word, and the lamps show it.

Two rules the simulator needs:

- This is a stopped-machine operation. While RUN is selected the glue drops switch
  edges and re-baselines them (decision 10), so a toggle flipped during a run has to
  be cycled before it can set a bit.
- X is writable at its detent in the replica. That is a reconstruction: there is no
  document showing the IMP panel's register switches reaching X, and the documented
  route is location 0, to which X is aliased — "the front panel console always equates
  XR to absolute location 0". Both routes work in the simulator.

### 5.4 Display memory

1. MA/SI/RUN to MA.
2. STORE-FETCH to FETCH.
3. P/P+1 to P.
4. Rotary to P/Y, press RESET, enter the address with the toggles (5.3). The address
   lands in Y, and because MA keeps Y and P equal the glue writes P as well, which is
   the register START actually uses (decision 12).
5. Rotary to M, press START. The lamps show the contents of that location.

With P/P+1 set to P+1, each press of START displays the next location.

### 5.5 Load memory

1. MA/SI/RUN to MA.
2. STORE-FETCH to STORE.
3. P/P+1 to P.
4. Rotary to P/Y, press RESET, enter the address.
5. Rotary to M, press RESET.
6. Enter the data word with the toggles.
7. Press START. The word is written to the addressed location.

Set P/P+1 to P+1 to keep loading consecutive locations.

Note the safety property: the hardware protects locations 1-17 octal from a
running program, and MA mode is what lifts that protection. That is deliberate —
it is how the key-in loader survives.

### 5.6 Single instruction

1. MA/SI/RUN to SI.
2. Press MASTER-CLEAR.
3. Load any parameters into A, B or P/Y.
4. Press START. The first instruction is fetched into M and the machine halts.
5. Each further press of START executes the fetched instruction, fetches the next
   one, and halts.

Step 4's "fetched into M and halts" is our reading, not the manual's — Report 1877 only
says START initiates each step. The simulator therefore does the simpler and
defensible thing: one press of START executes exactly one instruction, and the first
press is not a fetch-only step.

### 5.7 Run

1. MA/SI/RUN to RUN.
2. Press MASTER-CLEAR.
3. Load any parameters.
4. Press START. The machine runs until a HALT, or until the switch is moved to SI
   **or MA** — the manual stops a run from either of the other two positions, and MA
   in particular must stop it before any examine or deposit is attempted.

### 5.8 Master clear

Press MASTER-CLEAR. Machine state is reset as described in 4.4. Memory and X are
untouched.

## 6. Design decisions recorded here

These are decisions, not manual quotes, and they are recorded so the code and the
panel do not drift apart.

1. **The 16 toggles are edge inputs, not a switch register.** A rising edge sets
   the corresponding bit of the register the rotary has selected. A falling edge
   does nothing at all; it only re-arms the switch.
   Reason: a level wiring is electrically impossible on the real machine. During
   RUN the CPU writes A, B, P and M every instruction; a switch held up would
   force its bit and fight the CPU. The original pushbuttons were momentary
   "set bit n" pulses into the selected register, and a toggle plus re-arm is
   simply that pushbutton made mechanical.
2. **No debounce.** Setting a bit is idempotent, so contact bounce on the way up
   sets the same bit twice and does no harm. Bounce on the way down is inert by
   decision 1.
3. **A down-flip never clears a bit.** The manual documents press = set only,
   with CLEAR for zeroing. A down-flip that cleared would teach the wrong
   workflow; to undo a bit, do what a 1967 operator did — RESET and start again.
4. **Switch levels are diagnostic only.** The raw 16 switch bits are readable for
   the debug console, but they are never an input port to the machine: the 516
   has no instruction that reads console switches, because the buttons were wired
   to register flip-flops.
5. **RESET is a toggle in hardware but momentary in effect.** Software acts on
   the rising edge only; sliding it back sends nothing. The user is the one who
   re-arms it.
6. **POWERON-SW is a latching soft switch.** Up = on, down = off. Power on
   implies master clear. There is no power-switching hardware.
7. **MA/SI/RUN decoding**: MA = col2 closed, RUN = col1 closed, SI = neither.
   Both closed is impossible on this switch; treat it as a fault.
8. **Rotary decoding**: measured, not assumed. The code is plain binary on columns
   6..9, but the rev A board wires the contacts in ring order, so raw must go through
   `panel_rotary_fix()` to give the detent (0..5 = OP, X, B, A, P/Y, M; hardware.md
   4.2.1). Codes 6..15 are invalid and must be tolerated, lighting no tell-tale. On
   this board raw 0 is also what a broken row-1 line looks like, so a switch fault
   presents as the OP position — worth remembering while debugging.
9. **Y and M become CPU state.** They are locals inside `sim_instr` today, so the P/Y
   and M detents have nothing to read and MA has nowhere to put an address. They are
   loaded at the top of the instruction loop and stored at the bottom, which is also
   how the real machine behaves, Y and M being physical registers.
10. **Loading is a stopped-machine operation.** While RUN is selected the glue drops
    switch edges *and re-baselines them*, so a toggle flipped during a run has to be
    cycled before it can set a bit. Dropping without re-baselining would defer the edge
    to the moment the machine stopped, which is not what "ignored" means.
11. **X is writable at its detent.** A reconstruction: no document shows the IMP
    panel's register switches reaching X, and the documented route is location 0, to
    which X is aliased. Both work in the simulator.
12. **P/Y writes both registers.** In MA mode Y and P hold the same data, so entering
    an address at the P/Y detent writes Y and P together; START uses P.
13. **POWER is a hard kill switch, not a gate.** The simulator always starts powered,
    so there is no power gate on `run` and scripts behave exactly as stock. The switch
    acts only on its ON-to-OFF edge, and then the machine powers down: by default
    through `imp-poweroff`, i.e. the whole Pi; `IMP_PANEL_POWER=exit` limits it to the
    simulator. The POWER_LED is lit for the whole session for the same reason — the
    host is always powered, so the lamp has nothing else to show.
14. **Option status in the simulator.** HALT INH implemented (HLT becomes a NOP),
    AUTO RESTART implemented as a restart five seconds after a HALT, W.D.T. and
    MEMORY PRTCT inert but scanned and documented.
15. **OP shows only what exists.** C, EA (EXT), DP and the interrupt flags; T1-T4, F,
    I, A, the parity flags and lockout stay dark. Same principle as the dark IMP lamps.
16. **PFI/PFH is ignored in v1.** It only matters at power loss.

17. **Sense switches are mirrored on change, not every frame.** SENSE1-4 are levels:
    the machine reads them when it executes a skip, so the value only has to be right
    at that moment. The panel copies a sense switch into `ss[]` when that switch
    moves, and leaves the register alone when it does not. Two reasons: `impconfig`
    sets SS4=1 because DDT needs it, and a switch left down would otherwise clear it
    on every frame and break the boot; and on the first scan only switches that are
    already UP are taken, so the config's value survives even if the panel is down.
    After the operator moves a switch, the panel is the truth for that switch.

18. **A HALT is a wait, not an exit.** With the panel up, a HALT no longer ends the
    run: the CPU thread waits inside `sim_instr` for START, for AUTO RESTART, or for
    Ctrl-E, which returns to the SCP. That wait has to live there, because nothing at
    the SCP prompt would ever notice the switch. `IMP_PANEL_GATE=0` restores stock
    behaviour — halt, message, prompt — which is what every scripted test uses.
19. **SI means one instruction per START**, and leaving RUN stops a running machine at
    the next instruction boundary. Both are the same check, made after each completed
    instruction: if the mode switch is not in RUN, stop and wait.
20. **Register keying during the halt wait.** The operator may set A, B, X, Y or M
    while the machine stands halted; those values are copied into the CPU registers
    when START resumes it. A START pressed before the run began is forgotten, not
    deferred.

## 7. Open questions

1. **MA and the 1-17 protection.** MA is documented as lifting the protection of the
   key-in loader area. MEM PRTCT is inert in the simulator, so there is nothing to
   lift; record it as a known simplification, not a missing feature.
2. **316 (TIP) differences.** Report 1877 marks HALT INK and W.D.T. as "516 only" —
   the 316 IMP/TIP panels lacked them. Only matters if a TIP is ever modelled.
3. **Legend reconciliation.** The schematic's working names differ from the manual's
   designations; the silkscreen should use the manual's or an intentional variant.

   | Schematic value | Manual designation |
   |---|---|
   | ONOFF-HALTINH | HALT INH |
   | WDT | W.D.T. |
   | AUTORESTRT | AUTO RESTART |
   | MEM.PRTCT | MEMORY PRTCT |
   | P-P1 | P/P+1 |
   | MA-S1-RUN | MA/SI/RUN (SI = single instruction) |
   | MASTER-CLEAR | MSTR CLEAR |
   | RESET | CLEAR |

### Settled, and where the answer is recorded

- **Rotary codes** — measured on the built board: plain binary weights, but the rev A
  board wires them to the columns in ring order. Corrected in software
  (`panel_rotary_fix()`), hardware.md 4.2.1.
- **IMP1..IMP24 sources** — IMP1-16 = `wdt_lights` (the program's `OTA 26` word),
  17-18 dark, 19-24 the rotary tell-tales. Section 3.1 and simh-frontpanel
  `references/imp-lights.md`.
- **IMP1..IMP8 as "two octal fields"** — wrong. They are eight single-bit conditions:
  four channels dead, four hosts dead. The group reads as a 4-bit number, but nothing
  is decoded.
- **P/Y** — displays Y in every mode. In MA, Y and P hold the same data; in SI,
  P = Y + 1. Report 1877 Table 1-1.
- **MA control flow** — STORE/FETCH only selects the direction; START executes the
  transfer. Report 1877 §1.5 and Table 1-1.
- **RESET vs MASTER CLEAR** — separate controls, separate scope: §1.5 pushes RESET to
  clear the displayed register, and Table 1-1 lists MASTER CLEAR on its own. The
  reading in 4.4 stands.
- **Toggle or pushbutton** — the 516 IMP panel's control switches are toggles (Table
  1-1: MASTER CLEAR momentary toggle, STORE/FETCH, P/P+1 and MA/SI/RUN maintained
  toggles). The 16 register-load switches were illuminated pushbuttons; the replica's
  toggles are our substitution, which is decision 1 in section 6.
- **START indicator** — the original lights a lamp in the RUN condition; this panel
  version does not fit it. POWER_LED is the only lamp in that row, so there is nothing
  to implement (4.3).
- **Stopping a run** — the mode switch stops a run from *either* other position, SI or
  MA (Table 1-1). 5.7 corrected; the glue must sample the mode at an instruction
  boundary.
- **Loading while running** — ignored, with the baseline re-taken, so a toggle flipped
  during a run must be cycled afterwards (decision 10).
- **PFI/PFH** — ignored in v1 (decision 16).
- **AUTO RESTART delay** — 5000 ms, one constant. The original used two relay timers,
  TD1 and TD2; a single figure is a documented simplification.

## 8. What the simulator does with each control

The contract the glue code is written against. "v1" means planned for the first working
version; "inert" means scanned, displayed and documented, but no machine action.

| Control | Action in the simulator | Status |
|---|---|---|
| POWERON-SW | gates the run loop; master clear on power-up; exits (SCPE_EXIT) when switched off after having been on | v1 |
| PFI-PFH | nothing | inert |
| SENSE1-4 | copied to `ss[0..3]` | v1 |
| ROTARY | selects the register shown on the A row; drives IMP19-24 | v1 |
| MASTER-CLEAR | machine reset (`cpu_reset`) | v1 |
| STORE/FETCH | MA direction | v1 |
| P/P+1 | MA address increment after a transfer | v1 |
| MA/SI/RUN | mode; moving away from RUN stops a run at an instruction boundary | v1 |
| START | RUN: run; SI: one instruction; MA: execute the transfer | v1 |
| RESET | clear the displayed register (A, B, X, Y, M) | v1 |
| 16 register switches | rising edge sets a bit in the register at the rotary; stopped only | v1 |
| HALT INH | HLT becomes a NOP; a power failure overrides | v1 |
| W.D.T. | nothing | inert |
| AUTO RESTART | restart at 00000 five seconds after a HALT | v1 |
| MEMORY PRTCT | nothing | inert |
| IMP1-16 | `wdt_lights`, bit 15 = lamp 1 | v1 |
| IMP17-18 | dark | by decision |
| IMP19-24 | rotary tell-tales, dimmed to 2 of 8 levels | v1 |
| POWER_LED | always on: the simulator is always powered | v1 |

The AUTO RESTART delay is one constant, `AUTO_RESTART_DELAY_MS = 5000` ms, counted
from the moment the machine halts. The original used two relay timers, TD1 and TD2, so
a single figure is a simplification and is described as one.

Starting the machine from the host side: the boot script is expected to contain `run`.
If it does not, the operator types `run` at the SIMH prompt — after that the panel owns
start and stop, and the prompt only comes back on Ctrl-E (the SIMH WRU character) or
when the POWER switch opens. In SI the first `run` executes one instruction and stops,
which is what an operator keying a program wants.

### The environment variables the glue honours

| Variable | Effect |
|---|---|
| `IMP_PANEL=0` | no panel at all: no pins, no lock file, stock behaviour |
| `IMP_PANEL_GATE=0` | a HALT returns to the SCP instead of waiting for START — what scripted tests use |
| `IMP_PANEL_POWER=exit` | opening POWER stops only the simulator; the Pi stays up |
| `IMP_PANEL_DEBUG=1` | a status line every 200 frames, plus one line each time the knob lands somewhere new |
| `IMP_PANEL_DWELL_US=n` | overrides the LED row dwell, for timing measurements |

`MAKE privileges` must be re-run after every relink, because the linker replaces the file and
takes the capabilities with it; the helper is `/opt/imp/scripts/imp-privileges` and the power
helper is `/opt/imp/scripts/imp-poweroff`, both root-owned and argument-free.
