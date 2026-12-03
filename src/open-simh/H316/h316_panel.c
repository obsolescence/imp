/*
 * h316_panel.c — the IMP front panel as the H316 simulator's console.
 *
 * The multiplexer runs on its own thread inside the simulator process, after the
 * PiDP-10 pattern (PDP10/ka10_pipanel.c): no shared memory, no IPC, no locks. It
 * reads the machine's variables directly and leaves the switch state in a small
 * block that the CPU thread drains at an instruction boundary.
 *
 * This file is compiled only when the makefile is invoked with PANEL=1. The stock
 * build contains none of it, and IMP_PANEL=0 in the environment disables it at
 * run time — same binary, no panel, no pins, no lock file.
 *
 * Everything here is H316-specific. The mux itself lives in ../panel/panel.c and
 * knows nothing about this machine; the board map is ../panel/board_imp.c.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <sys/prctl.h>

#include "h316_defs.h"
#include "panel.h"

/* Machine state the panel shows, owned by the other H316 modules. Both are
 * written by the CPU thread and read here on the mux thread: 32-bit aligned
 * scalars, so the read is atomic and at worst one instruction old. */
extern uint16 wdt_lights;               /* h316_rtc.c: the OTA 26 lights word */
extern int32 XR;                        /* h316_cpu.c: the index register */
extern int32 ss[4];                     /* h316_cpu.c: sense switches 1-4 */
extern int32 saved_AR, saved_BR, saved_XR;   /* h316_cpu.c: the ORDATA registers */
extern int32 PC;                        /* scp.c: the program counter */
extern int32 panel_y, panel_m;          /* h316_cpu.c: Y and M as panel-visible state */
extern int32 C, ext, dp, dev_int;       /* h316_cpu.c: what the OP detent can show */
extern uint16 M[];                      /* h316_cpu.c: memory (MAXMEMSIZE words)    */
extern UNIT cpu_unit;                   /* h316_cpu.c: MEMSIZE is cpu_unit.capac    */

/* Operator row 1 switch positions used here (operation.md 4.3). A closed switch
 * sets its bit; an open one clears it. */
#define SW_RUN      (1u << 1)
#define SW_MA       (1u << 2)
#define SW_STORE    (1u << 4)
#define SW_PPLUS1   (1u << 3)

static panel_t panel;
static int panel_up;

static void h316_panel_stop_atexit (void);

/* --- the lamp words -------------------------------------------------------
 * IMP1..IMP16 are the 16 bits the IMP program wrote to device 026, lamp 1 =
 * bit 15. IMP17 and 18 have no source and stay dark; IMP19..IMP24 are the
 * rotary tell-tales, which the mux overlays itself. POWER_LED is led2 col15.
 */
/* --- the register lamps ---------------------------------------------------
 * A point sample once per frame is wrong for registers. A and B change on every
 * instruction and X many thousands of times a second, so a 200 Hz sample beats
 * against the program's own rhythm and the row shimmers with an interference
 * pattern that no real panel ever showed. The CPU hands us a sample every
 * SAMPLE_EVERY instructions instead, and we display the *proportion* of the
 * frame each lamp was on — which is exactly what the eye does to a lamp driven
 * at instruction speed.
 */
#define SAMPLE_EVERY 16

static volatile uint16_t acc[16];       /* samples in which lamp k was on */
static volatile uint32_t acc_n;         /* samples taken since the last frame */

static unsigned panel_detent (panel_t *p)
{
    return panel_rotary_fix ((unsigned)((p->sw[1] >> PANEL_ROT_SHIFT) & 0xF));
}

/* Called from the CPU thread at an instruction boundary. */
void h316_panel_sample (uint16 a, uint16 b, uint16 x)
{
    uint16 w;
    unsigned k;

    if (!panel_up || !panel.hw || acc_n >= 0xFFFFFFFFu)
        return;
    switch (panel_detent (&panel)) {
    case 1:                                     /* X */
        w = x;
        break;
    case 2:                                     /* B */
        w = b;
        break;
    case 3:                                     /* A */
        w = a;
        break;
    case 4:                                     /* P/Y */
        w = (uint16)(panel_y & DMASK);
        break;
    case 5:                                     /* M */
        w = (uint16)(panel_m & DMASK);
        break;
    default:                                    /* OP: read directly, never averaged */
        return;
    }
    for (k = 0; k < 16; k++)
        if (((w >> k) & 1u) != 0 && acc[k] != 0xFFFF)
            acc[k]++;
    acc_n++;
}

/* The register as it stands right now — the path used whenever the machine is
 * not executing, where an average would be a lie: a halted machine shows the
 * value it stopped on. */
static uint16_t displayed_register (panel_t *p)
{
    unsigned det = panel_detent (p);

    switch (det) {
    case 0: {                                   /* OP: only the flags that exist */
        uint16_t w = 0;

        if (C != 0)
            w = (uint16_t)(w | (1u << 8));      /* C  */
        if ((dev_int & INT_ON) != 0)
            w = (uint16_t)(w | (1u << 7));      /* PI, interrupts permitted */
        if (ext != 0)
            w = (uint16_t)(w | (1u << 4));      /* EA, extended addressing   */
        if (dp != 0)
            w = (uint16_t)(w | (1u << 3));      /* DP, double precision      */
        return w;                               /* T1-T4, F, I, A, ML, parity: dark */
        }
    case 1:                                     /* X */
        return (uint16_t)(XR & DMASK);
    case 2:                                     /* B */
        return (uint16_t)(saved_BR & DMASK);
    case 3:                                     /* A */
        return (uint16_t)(saved_AR & DMASK);
    case 4:                                     /* P/Y: Y, which equals P in MA */
        return (uint16_t)(panel_y & DMASK);
    case 5:                                     /* M: contents of the location in Y */
        return (uint16_t)(panel_m & DMASK);
    default:
        return 0;
    }
}

static uint8_t acc_level (unsigned k, uint32_t n)
{
    uint32_t c = acc[k];

    if (n == 0 || c == 0)
        return 0;
    return (uint8_t)((c * PANEL_LEVELS_MAX + n / 2) / n);
}

/* The IMP numbers its lamps from the top of the word (lamp 1 = bit 15), the
 * matrix numbers its columns from the other end (col 0 = IMP1). Reverse, then
 * split 12 + 4 across the two LED rows. Getting this wrong is invisible in the
 * code and obvious on the panel: lamp 1 lights at the far right. */
static uint16_t bitrev16 (uint16_t v)
{
    v = (uint16_t)(((v & 0xFF00) >> 8) | ((v & 0x00FF) << 8));
    v = (uint16_t)(((v & 0xF0F0) >> 4) | ((v & 0x0F0F) << 4));
    v = (uint16_t)(((v & 0xCCCC) >> 2) | ((v & 0x3333) << 2));
    v = (uint16_t)(((v & 0xAAAA) >> 1) | ((v & 0x5555) << 1));
    return v;
}

/* --- SENSE1..4 -------------------------------------------------------------
 * The four SENSE switches are levels, not edges: the machine reads them when it
 * executes a skip, so the value has to be there before the instruction runs.
 * They are mirrored into the CPU's sense switches — but only a switch that
 * actually moved is copied. impconfig sets SS4=1 because DDT needs it, and a
 * panel switch left down would otherwise clear it on every frame, silently
 * breaking the boot. Mirror-on-change keeps both true: the config's value stands
 * until the operator touches that switch, and after that the switch is the
 * truth.
 */
static uint16_t prev_sense;
static int sense_primed;

static void mirror_sense (panel_t *p)
{
    static const int col[4] = { 13, 12, 11, 10 };   /* SENSE1..4 */
    uint16_t s1 = p->sw[1];
    uint16_t moved;
    int i;

    if (p->scans < 1)                    /* no complete scan yet: sw[] is zero */
        return;
    /* First scan: take only the switches that are already UP, so a sense the
     * config turned on (SS4 for DDT) survives even if its switch is down. After
     * that, any change of a sense bit is copied, in either direction. */
    moved = sense_primed ? (uint16_t)(s1 ^ prev_sense)
                         : (uint16_t)(0x3C00 & s1);
    for (i = 0; i < 4; i++) {
        if (moved & (uint16_t)(1u << col[i]))
            ss[i] = (s1 >> col[i]) & 1u;
    }
    prev_sense = s1;
    sense_primed = 1;
}

/* --- the panel drives the machine -----------------------------------------
 * The 16 register toggles are edge inputs, not levels: a rising edge sets that bit
 * in the register the rotary selects, and the falling edge only re-arms it. A
 * level sample would force the bit for as long as the switch was held, and a held
 * switch would fight the CPU during RUN — which is why the real machine works
 * this way.
 *
 * Loading is a stopped-machine operation: while the machine runs, every edge is
 * ignored and the baseline is simply re-taken, so a toggle flipped during RUN
 * does not fire when the machine stops (decision 10).
 *
 * These are plain writes to the simulator's registers from the mux thread, and
 * they are only made when the CPU is not executing, so nothing is torn. Same
 * model as the PiDP-10 panel.
 */
static uint16_t prev_sw[3];
static uint16_t prev_pulse;
static int edge_primed;
static volatile int run_requested;
static volatile unsigned start_edges;   /* diagnostic: START presses seen */
static volatile unsigned ma_xfers;      /* diagnostic: MA transfers done  */

/* A register load: the bits go to whichever register the knob selects. */
static void set_selected (unsigned det, uint16_t bits)
{
    int32 v;

    switch (det) {
    case 1:                                     /* X */
        v = (int32)((XR | bits) & DMASK);
        XR = v;
        saved_XR = v;                           /* what examine X reports */
        /* Decision 11: the console keeps X and absolute location 0 the same
         * register, so keying X writes both. A reconstruction, but the only
         * route that document supports. */
        M[0] = (uint16)v;
        break;
    case 2:                                     /* B */
        saved_BR = (saved_BR | bits) & DMASK;
        break;
    case 3:                                     /* A */
        saved_AR = (saved_AR | bits) & DMASK;
        break;
    case 4:                                     /* P/Y: an address writes both Y and P */
        v = (int32)((panel_y | bits) & DMASK);
        panel_y = v;
        PC = v;
        break;
    case 5:                                     /* M */
        panel_m = (panel_m | bits) & DMASK;
        break;
    default:                                    /* OP: the key flip-flops are not loadable */
        break;
    }
}

/* RESET (CLEAR on the real machine): clears the register the knob shows. */
static void clear_selected (unsigned det)
{
    switch (det) {
    case 1:
        XR = 0;
        saved_XR = 0;
        M[0] = 0;
        break;
    case 2:
        saved_BR = 0;
        break;
    case 3:
        saved_AR = 0;
        break;
    case 4:                                     /* P/Y */
        panel_y = 0;
        PC = 0;
        break;
    case 5:                                     /* M */
        panel_m = 0;
        break;
    default:
        break;
    }
}

/* --- MA: fetch and store ---------------------------------------------------
 * In MA mode START does not mean "run": it reads or writes one memory location, so
 * the operator can look at or change memory without a program running. STORE
 * writes the buffer to M[Y]; FETCH copies M[Y] into the buffer; with P+1 the
 * address then steps on, and because MA keeps Y and P equal, P moves with it.
 *
 * The write goes straight into M[], not through Read/Write: MA is not an
 * instruction, and the protection that stops a program from touching location 0
 * and 1-017 is precisely what MA exists to lift.
 */
static void ma_transfer (panel_t *p)
{
    unsigned ad = (unsigned)(panel_y & (int32)(MEMSIZE - 1));

    if ((p->sw[1] & SW_STORE) != 0)
        M[ad] = (uint16)(panel_m & DMASK);           /* STORE */
    else
        panel_m = (int32)(M[ad] & DMASK);            /* FETCH */

    if ((p->sw[1] & SW_PPLUS1) != 0) {               /* P+1: next address */
        panel_y = (int32)((panel_y + 1) & DMASK);
        PC = panel_y;
    }
}

/* --- HALT, START, AUTO RESTART and POWER -----------------------------------
 * After a HALT the real machine stays powered and waits for START. That wait
 * cannot happen at the SCP prompt, because nothing there would ever notice the
 * switch; it happens inside sim_instr instead, where the CPU thread can safely
 * publish the registers and let the mux thread key in new ones.
 *
 * POWER is the exception among the switches: it is checked on every scan and outside
 * the edge gate, because it has to be able to kill a machine that is running. Its
 * action is the ON-to-OFF edge, and only that: closing it does nothing.
 */
#define SW_POWER       (1u << 15)       /* row 1, col 15 - up = on           */
#define SW_AUTORESTART (1u << 1)        /* row 2, col 1  - up = delayed start */
#define SW_HALTINH     (1u << 3)        /* row 2, col 3  - up = halt inhibited */

#define AUTO_RESTART_DELAY_MS 5000

#ifndef IMP_POWEROFF
#define IMP_POWEROFF    "/opt/imp/scripts/imp-poweroff"
#endif

static volatile int halted;             /* stopped, waiting for START */
static volatile int power_off;          /* the POWER switch has been opened */
static volatile unsigned auto_restarts; /* diagnostic: AUTO RESTART fired */

/* IMP_PANEL_GATE=0 hands the machine back to the SCP on a HALT, which is what
 * scripted tests want: a boot script that ends in run must still return. */
static int gate_off (void)
{
    static int v = -1;

    if (v < 0) {
        const char *s = getenv ("IMP_PANEL_GATE");
        v = (s != NULL && *s == '0');
    }
    return v;
}

/* Power the machine down, because that is what opening the switch means.
 * IMP_PANEL_POWER=exit stops only the simulator, so the bench survives. */
void h316_panel_power_down (void)
{
    static volatile int done;
    const char *m = getenv ("IMP_PANEL_POWER");
    int r;

    if (done != 0)
        return;
    done = 1;
    printf ("\nPower off.\n");
    fflush (stdout);
    if (m != NULL && strcmp (m, "exit") == 0)
        _exit (0);
    r = system ("sudo -n " IMP_POWEROFF);
    if (r != 0)
        fprintf (stderr, "panel: power switch: %s failed (%d)\n", IMP_POWEROFF, r);
    _exit (0);
}

int h316_panel_power_off (void)
{
    return power_off;
}

/* HALT INH: the option disables the halt channel, so HLT does nothing. A power
 * failure still overrides it, because POWER is checked separately. */
int h316_panel_halt_inhibit (void)
{
    if (!panel_up || !panel.hw || gate_off ())
        return 0;
    return (panel.sw[2] & SW_HALTINH) != 0;
}

/* Called after every instruction, at the end of the loop body, where every register
 * is settled. In RUN the machine carries on; in SI or MA it stops at this boundary,
 * which is what makes one START press one instruction, and what stops a running
 * machine when the operator moves the mode switch out of RUN. */
int h316_panel_step_done (void)
{
    if (!panel_up || !panel.hw || gate_off ())
        return 0;                       /* no panel, or a scripted run: free running */
    return ((panel.sw[1] & SW_RUN) == 0);
}

/* Wait, powered, for START or for AUTO RESTART. Returns 1 when the machine
 * should carry on executing, 0 when the run should end and the SCP come back. */
int h316_panel_wait_for_start (uint16 a, uint16 b, uint16 y, uint16 m)
{
    uint32 deadline = 0;

    if (!panel_up || !panel.hw || gate_off ())
        return 0;

    /* Exact registers, not the last 16-instruction sample: the machine is
     * stopped, so this is what the panel must show. M is the halted instruction. */
    saved_AR = a & DMASK;
    saved_BR = b & DMASK;
    saved_XR = XR & DMASK;
    panel_y = y & DMASK;
    panel_m = m & DMASK;

    run_requested = 0;                  /* a START pressed at the prompt is history */
    halted = 1;
    if ((panel.sw[2] & SW_AUTORESTART) != 0)
        deadline = sim_os_msec () + AUTO_RESTART_DELAY_MS;

    for (;;) {
        if (power_off) {
            halted = 0;
            h316_panel_power_down ();   /* does not return */
            return 0;
        }
        if (run_requested) {            /* START */
            run_requested = 0;
            break;
        }
        if (deadline != 0 && sim_os_msec () >= deadline) {
            PC = 0;                     /* AUTO RESTART starts at 00000 */
            auto_restarts++;
            break;
        }
        sim_poll_kbd ();                /* ^E sets stop_cpu */
        if (stop_cpu) {
            halted = 0;
            return 0;
        }
        sim_os_ms_sleep (1);
    }
    halted = 0;
    return 1;
}

static void panel_edges (panel_t *p)
{
    unsigned det = panel_detent (p);
    uint16_t cur[3];
    uint16_t rise;
    int r;

    if (p->scans < 1)             /* no complete scan yet: sw[] is still zero, so
                                   * the first real reading would look like 16
                                   * switches just closed */
        return;

    cur[0] = p->sw[0];
    cur[1] = p->sw[1];
    cur[2] = p->sw[2];

    /* POWER is watched here, outside the edge gate: opening it kills the machine,
     * so it has to be seen whether or not a run is in progress. It acts on the
     * falling edge only, so a machine started with the switch already open does not
     * die at once. Everything else below is an edge too, but gated on RUN. */
    if (edge_primed && (prev_sw[1] & SW_POWER) != 0 && (cur[1] & SW_POWER) == 0) {
        power_off = 1;
        if (!sim_is_running && !halted)         /* nobody else is going to notice */
            h316_panel_power_down ();
    }

    if (!edge_primed || (sim_is_running && !halted)) {
        for (r = 0; r < 3; r++)
            prev_sw[r] = cur[r];
        prev_pulse = p->pulse;
        edge_primed = 1;
        return;
    }

    /* Register entry: each switch that just closed sets its bit. */
    rise = (uint16_t)(cur[0] & ~prev_sw[0]);
    if (rise != 0)
        set_selected (det, rise);

    /* RESET stands in for a momentary CLEAR, so the panel layer turns the slide
     * switch into a 500 ms pulse; the action is its rising edge. */
    if (((uint16_t)(p->pulse & ~prev_pulse) & (uint16_t)(1u << 11)) != 0)
        clear_selected (det);

    /* MASTER CLEAR: A, B and P; memory and X are untouched (decision, manual 5.2). */
    if (((uint16_t)(cur[1] & ~prev_sw[1]) & (uint16_t)(1u << 5)) != 0) {
        saved_AR = 0;
        saved_BR = 0;
        PC = 0;
    }

    /* START: in MA mode one memory transfer; otherwise a run request that the
     * run gate picks up (M9). */
    if (((uint16_t)(cur[1] & ~prev_sw[1]) & 1u) != 0) {
        start_edges++;
        if ((cur[1] & SW_MA) != 0) {
            ma_transfer (p);
            ma_xfers++;
        } else {
            run_requested = 1;
        }
    }

    for (r = 0; r < 3; r++)
        prev_sw[r] = cur[r];
    prev_pulse = p->pulse;
}

static int panel_debug (void)
{
    static int v = -1;

    if (v < 0)
        v = (getenv ("IMP_PANEL_DEBUG") != NULL);
    return v;
}

static void h316_compose (panel_t *p)
{
    static unsigned dbg_det = 0xFF;
    mirror_sense (p);
    panel_edges (p);
    uint16_t r = bitrev16 ((uint16_t)(wdt_lights & 0xFFFF));
    unsigned det = panel_detent (p);
    uint32_t n = acc_n;
    int k;

    /* Diagnostic: one line each time the knob lands somewhere new, so a rotary
     * or tell-tale problem can be read straight out of the log. */
    if (panel_debug () && det != dbg_det) {
        fprintf (stderr, "panel: rot raw=%X det=%u lamps1=%06o sw1=%04o\n",
                 (unsigned)((p->sw[1] >> PANEL_ROT_SHIFT) & 0xFu), det,
                 (unsigned)p->lamps[1], (unsigned)p->sw[1]);
        dbg_det = det;
    }

    if (!sim_is_running || halted || det == 0) {
        /* Stopped, or at OP whose flags are not sampled: show the value itself,
         * crisp. An average would be a lie —
         * a halted machine shows the value it stopped on — and this is the path
         * that makes key-in visible. Works at every detent; OP and M have no
         * source yet and stay dark. */
        uint16_t w = displayed_register (p);

        p->lamps[0] = w;
        for (k = 0; k < 16; k++)
            p->lamp_lvl[0][k] = ((w >> k) & 1u) ? PANEL_LEVELS_MAX : 0;
        acc_n = 0;
        for (k = 0; k < 16; k++)
            acc[k] = 0;
    } else if (n > 0) {
        p->lamps[0] = 0;
        for (k = 0; k < 16; k++) {
            uint8_t lvl = acc_level ((unsigned)k, n);

            p->lamp_lvl[0][k] = lvl;
            if (lvl != 0)
                p->lamps[0] = (uint16_t)(p->lamps[0] | (1u << k));
        }
        acc_n = 0;
        for (k = 0; k < 16; k++)
            acc[k] = 0;
    } else {
        /* Running, but no instruction completed in this frame: hold the row as it
         * is rather than flashing to dark. */
    }

    {
        if (panel_debug () && (p->frames % 200) == 0)
            fprintf (stderr, "panel: det=%u n=%u run=%d XR=%06o lamps0=%06o lvl0=%u"
                     " Y=%06o M=%06o scans=%u start=%u ma=%u ar=%u sw=%04o/%04o/%04o ss=%d%d%d%d\n", 
                     det, n, (int)sim_is_running, (unsigned)(XR & DMASK),
                     (unsigned)p->lamps[0], (unsigned)p->lamp_lvl[0][0],
                     (unsigned)(panel_y & DMASK), (unsigned)(panel_m & DMASK),
                     (unsigned)p->scans, start_edges, ma_xfers, auto_restarts,
                     (unsigned)p->sw[0], (unsigned)p->sw[1],
                     (unsigned)p->sw[2],
                     (int)ss[0], (int)ss[1], (int)ss[2], (int)ss[3]);
    }
    p->lamps[1] = (uint16_t)(r & 0x0FFF);                       /* IMP1..IMP12  */
    p->lamps[2] = (uint16_t)((r >> 12) & 0x000F)                /* IMP13..IMP16 */
                 | 0x8000;                                  /* POWER_LED: always on, because the
                                                             * simulator always starts powered and
                                                             * the switch only kills it */
}

/* Has the operator pressed START since the last call? The run gate (M9) drains
 * this; until the gate exists nothing consumes it. */
int h316_panel_run_requested (void)
{
    int r = run_requested;

    run_requested = 0;
    return r;
}

void h316_panel_start (void)
{
    const char *env = getenv ("IMP_PANEL");

    /* A binary that carries file capabilities runs with dumpable=0, and then
     * /proc/<pid>/cwd cannot be read even by the user who owns the process.
     * arpanet-zoo decides whether a node is alive from its pid *and* its
     * working directory, so without this every IMP it starts looks dead.  This
     * changes nothing about the capabilities themselves, and it runs before the
     * IMP_PANEL check so the headless instances get it too. */
    if (prctl (PR_SET_DUMPABLE, 1) != 0)
        fprintf (stderr, "h316: prctl (PR_SET_DUMPABLE): %s\n", strerror (errno));
    if (getenv ("IMP_PANEL_DEBUG") != NULL)
        fprintf (stderr, "h316: dumpable=%d after the attempt\n", prctl (PR_GET_DUMPABLE));

    if (panel_up)
        return;
    if (env != NULL && *env == '0')             /* IMP_PANEL=0: stock behaviour */
        return;
    if (panel_start (&panel, PANEL_HW) != 0) {
        fprintf (stderr, "h316: front panel not started (busy, or no GPIO)\n");
        return;
    }
    panel_set_compose (&panel, h316_compose);
    panel_glow (&panel, PANEL_LEVELS_MAX, 140, 240);

    /* Bring-up knob: a long dwell freezes the multiplex long enough for a meter
     * or pinctrl to read one row at a time (the normal frame is ~1.7 ms, which
     * no external sampler can follow). Unset = the driver's default. */
    {
        const char *dwell = getenv ("IMP_PANEL_DWELL_US");

        if (dwell != NULL && atoi (dwell) > 0)
            panel.dwell_ns = (long)atoi (dwell) * 1000;
    }
    panel_oneshot (&panel, 2, 11, 500);         /* RESET: slide switch, momentary action */
    panel_up = 1;
    atexit (h316_panel_stop_atexit);
    fprintf (stderr, "h316: front panel started%s\n",
             panel.rt_ok ? " (SCHED_FIFO)" : " (no cap_sys_nice, timing not guaranteed)");
}

void h316_panel_stop (void)
{
    if (!panel_up)
        return;
    panel_stop (&panel);
    panel_up = 0;
}

static void h316_panel_stop_atexit (void)
{
    h316_panel_stop ();
}
