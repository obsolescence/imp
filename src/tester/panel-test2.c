/*
 * panel-test.c — bring-up test for the replica IMP front panel.
 *
 * What it does
 *   - the panel test of panel-test, plus lamp persistence: every lamp fades in
 *     over 140 ms and out over 240 ms by default, so the display glows instead of
 *     flickering. --flicker gives the hard on/off of panel-test; --fade-in and
 *     --fade-out set the times, --dwell the row slot,
 *   - drives the panel through the multiplexing thread in panel.c,
 *   - reads every switch and shows its position on a TUI of the panel,
 *   - starts a running-light test: one lamp at a time, 250 ms each, so one pass
 *     exercises all 41 lamps in about 10 seconds (the flashing pattern that
 *     used to be the default is now the '1' key),
 *   - switches to manual mode the first time you touch any switch, after which
 *     the 16-lamp row mirrors the 16 switches, and RESET blanks it.
 *
 * The pattern, in three parts
 *   A row (led0, 16 lamps)  a synthetic instruction stream: 6-bit command field
 *                           in bits 15-10, 10-bit address in bits 9-0 scanning
 *                           0..1023 and wrapping, which is what a running IMP
 *                           does to its buffers. The command values are NOT the
 *                           H316 opcode table — they are pseudo-opcodes chosen
 *                           so that all six of those lamps get exercised.
 *   IMP1-4, IMP5-8          two 4-bit binary counters, 4 Hz and 2 Hz.
 *   IMP9-24 (16 lamps)      a two-lamp packet crossing left to right, wrapping,
 *                           with a gap and one all-16 flash per pass.
 *   POWER_LED               follows the power switch, always.
 *
 * Manual mode mirrors switch LEVELS rather than the edge-entry model described
 * in doc/operation.md. That is deliberate: this is a hardware test, and a level
 * mirror proves that every switch column reads correctly. The edge model
 * belongs to the simulator glue, where a held-up switch would fight the CPU.
 *
 * Build:  make          Run:  sudo not needed if you are in group gpio
 */
#define _GNU_SOURCE
#include <errno.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>
#include <sys/select.h>

#include "panel.h"

/* ---- switch bit positions, from doc/hardware.md ------------------------- */
#define SW1_POWER    15          /* row1 col15  POWERON-SW   */
#define SW1_PFI      14          /* row1 col14  PFI/PFH      */
#define SW1_S1       13
#define SW1_S2       12
#define SW1_S3       11
#define SW1_S4       10
#define SW1_ROT      6           /* row1 cols 9..6, col6 = LSB */
#define SW1_MCLR     5
#define SW1_SF       4
#define SW1_PP1      3
#define SW1_MA       2
#define SW1_RUN      1
#define SW1_START    0

#define SW2_RESET    11          /* row2 col11  RESET */
#define SW2_HALTINH  3
#define SW2_WDT      2
#define SW2_AUTO     1
#define SW2_MEMPRT   0

#define LED2_POWER   15          /* row2 col15  POWER_LED */

/* One step of the running-light test. coverage() samples the same interval, so
 * the two must agree. */
#define WALK_STEP_MS 250

static volatile sig_atomic_t quit_flag = 0;
static void on_signal(int sig) { (void)sig; quit_flag = 1; }

static uint32_t now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)(ts.tv_sec * 1000u + ts.tv_nsec / 1000000u);
}

/* ---- the test pattern --------------------------------------------------- */
static uint16_t packet16(uint32_t ms)
{
    /* A two-lamp packet walking left to right across the 16 traffic lamps,
     * a 4-tick gap, then one all-lit flash as the packet "arrives". */
    uint32_t t = ms / 60;
    uint32_t pos = t % 20;
    uint16_t w = 0;

    if (pos < 16) {
        w |= (uint16_t)(1u << pos);
        w |= (uint16_t)(1u << ((pos + 1) & 15));
    } else if (pos == 17) {
        w = 0xFFFF;
    }
    return w;
}

static void pattern(uint32_t ms, int power_on, int walk, uint16_t l[3])
{
    static const unsigned cmd[] = { 001, 002, 004, 010, 020, 040 };
    uint16_t traffic, ctr_a, ctr_b;

    if (walk) {
        /* Lamp walk: one lamp at a time in a fixed order,
         * WALK_STEP_MS per lamp. */
        static const struct { unsigned char row, col; } seq[] = {
            {1,0},{1,1},{1,2},{1,3},{1,4},{1,5},{1,6},{1,7},{1,8},{1,9},{1,10},{1,11},
            {2,0},{2,1},{2,2},{2,3},{2,4},{2,5},   /* 2,6..2,11 are the rotary
                                                    * tell-tales: the mux owns
                                                    * them, so they are skipped */
            {0,15},{0,14},{0,13},{0,12},{0,11},{0,10},{0,9},{0,8},
            {0,7},{0,6},{0,5},{0,4},{0,3},{0,2},{0,1},{0,0},
            {2,15}
        };
        unsigned i = (ms / WALK_STEP_MS) % (sizeof(seq) / sizeof(seq[0]));
        l[0] = l[1] = l[2] = 0;
        l[seq[i].row] = (uint16_t)(1u << seq[i].col);
        return;
    }

    /* A row: command field + scanning address. */
    l[0] = (uint16_t)((cmd[(ms / 400) % 6] << 10) | ((ms / 50) % 1024));

    /* IMP1-4 and IMP5-8: two binary counters. */
    traffic = packet16(ms);
    ctr_a = (uint16_t)((ms / 250) & 0xF);
    ctr_b = (uint16_t)((ms / 500) & 0xF);

    l[1] = (uint16_t)(ctr_a | (ctr_b << 4) | ((traffic & 0x000F) << 8));
    l[2] = (uint16_t)((traffic >> 4) & 0x0FFF);

    if (power_on)
        l[2] |= (uint16_t)(1u << LED2_POWER);
}

/* ---- TUI ---------------------------------------------------------------- */
static const char *G_ON = "\xe2\x97\x8f";   /* ● */
static const char *G_OFF = "\xe2\x97\x8b";  /* ○ */
static const char *G_UP = "\xe2\x96\xb2";   /* ▲ */
static const char *G_DN = "\xe2\x96\xbc";   /* ▼ */

struct screen {
    char line[24][160];
    int used;
};

static void app(struct screen *s, int row, const char *fmt, ...)
{
    va_list ap;
    size_t n;

    if (row < 0 || row >= 24)
        return;
    n = strlen(s->line[row]);
    va_start(ap, fmt);
    vsnprintf(s->line[row] + n, sizeof(s->line[row]) - n, fmt, ap);
    va_end(ap);
    if (row >= s->used)
        s->used = row + 1;
}

static const char *sw_glyph(uint16_t w, int bit)
{
    return (w >> bit) & 1u ? G_UP : G_DN;
}

/* --compose-demo: exercise the compose callback instead of the built-in
 * patterns. The A row counts, IMP1-12 walk one bit, POWER_LED follows the
 * switch. If this works, a machine driver can use the same hook. */
static void compose_demo(panel_t *p)
{
    uint32_t f = p->frames;

    p->lamps[0] = (uint16_t)(f >> 2);
    p->lamps[1] = (uint16_t)(1u << ((f >> 4) % 12));
    p->lamps[2] = (uint16_t)(((p->sw[1] >> SW1_POWER) & 1u) ? 0x8000 : 0);
}

static void draw(const panel_t *p, int mode, int walk, int paused,
                 uint32_t fps_x10, int levels, const char *note)
{
    static char out[24][160];
    struct screen s;
    uint16_t l0 = p->lamps[0], l1 = p->lamps[1], l2 = p->lamps[2];
    uint16_t s0 = p->sw[0], s1 = p->sw[1], s2 = p->sw[2];
    unsigned raw_rot = (s1 >> SW1_ROT) & 0xF;
    unsigned rot = panel_rotary_fix(raw_rot);
    char rot_note[16] = "";
    static const char *rot_name[16] = {
        "OP", "X", "B", "A", "P/Y", "M", "", "", "", "", "", "", "", "", "", ""
    };
    const char *mode_name = walk ? "lamp walk" : (mode ? "manual" : "lights");

    if (rot != raw_rot)
        snprintf(rot_note, sizeof(rot_note), " [raw %u]", raw_rot);
    int i;

    memset(&s, 0, sizeof(s));
    app(&s, 0, " IMP front panel test   q quit   1 lights   m manual   p walk   space pause");
    app(&s, 1, " %s", "--------------------------------------------------------------------------------");
    app(&s, 2, " IMP DISPLAY PANEL");
    for (i = 0; i < 12; i++) {
        app(&s, 3, "%s", i == 0 ? "   IMP1..IMP12   " : "");
        app(&s, 3, "%s ", (l1 >> i) & 1u ? G_ON : G_OFF);
    }
    for (i = 0; i < 12; i++) {
        app(&s, 4, "%s", i == 0 ? "   IMP13..IMP24  " : "");
        app(&s, 4, "%s ", (l2 >> i) & 1u ? G_ON : G_OFF);
    }
    app(&s, 5, "   HALTINH%s  WDT%s  AUTO%s  MEM%s      POWER %s (lamp %s)",
        sw_glyph(s2, SW2_HALTINH), sw_glyph(s2, SW2_WDT), sw_glyph(s2, SW2_AUTO),
        sw_glyph(s2, SW2_MEMPRT), sw_glyph(s1, SW1_POWER),
        (l2 >> LED2_POWER) & 1u ? G_ON : G_OFF);
    app(&s, 6, " %s", "--------------------------------------------------------------------------------");
    app(&s, 7, " H316 CONTROL CONSOLE");
    for (i = 15; i >= 0; i--) {
        app(&s, 8, "%s", i == 15 ? "   A   A15 " : "");
        app(&s, 8, "%s ", (l0 >> i) & 1u ? G_ON : G_OFF);
    }
    app(&s, 8, " A0");
    for (i = 15; i >= 0; i--) {
        app(&s, 9, "%s", i == 15 ? "   SR  SR0  " : "");
        app(&s, 9, "%s ", sw_glyph(s0, i));
    }
    app(&s, 9, " SR15");
    app(&s, 10, "   RESET %s   MASTER-CLEAR %s   STORE/FETCH %s   P/P+1 %s   START %s",
        sw_glyph(s2, SW2_RESET), sw_glyph(s1, SW1_MCLR),
        sw_glyph(s1, SW1_SF), sw_glyph(s1, SW1_PP1), sw_glyph(s1, SW1_START));
    app(&s, 11, "   PFI/PFH %s   SENSE1 %s  SENSE2 %s  SENSE3 %s  SENSE4 %s",
        sw_glyph(s1, SW1_PFI), sw_glyph(s1, SW1_S1), sw_glyph(s1, SW1_S2),
        sw_glyph(s1, SW1_S3), sw_glyph(s1, SW1_S4));
    app(&s, 12, "   ROTARY %u (%s)%s   MA/SI/RUN %s",
        rot, rot < 6 ? rot_name[rot] : "?", rot_note,
        ((s1 >> SW1_MA) & 1u) ? "MA" : (((s1 >> SW1_RUN) & 1u) ? "RUN" : "SI"));
    app(&s, 13, " %s", "--------------------------------------------------------------------------------");
    app(&s, 14, "   mode %-9s  %s  %-7s  rt %-3s  frames %u.%u kHz",
        mode_name, paused ? "PAUSED " : "running", levels > 1 ? "glow" : "flicker",
        p->rt_ok ? "yes" : "no ", fps_x10 / 10, fps_x10 % 10);
    app(&s, 15, "   lamps %06o %06o %06o   sw %04X %04X %04X",
        l0, l1, l2, s0, s1, s2);
    app(&s, 16, "   %s", note ? note : "");

    /* Paint. Reuse the previous frame's scratch to avoid flicker: rewrite every
     * line in place and clear to end of line. */
    fputs("\033[H", stdout);
    for (i = 0; i < s.used; i++) {
        if (strcmp(out[i], s.line[i]) != 0) {
            fputs(s.line[i], stdout);
            fputs("\033[K", stdout);
            snprintf(out[i], sizeof(out[i]), "%s", s.line[i]);
        }
        fputs("\r\n", stdout);
    }
    fflush(stdout);
}

/* ---- terminal ----------------------------------------------------------- */
static struct termios saved_tio;
static int tio_saved = 0;

static void tui_enter(void)
{
    struct termios t;

    fputs("\033[?1049h\033[?25l\033[2J", stdout);   /* alt screen, no cursor */
    if (tcgetattr(0, &saved_tio) == 0) {
        tio_saved = 1;
        t = saved_tio;
        t.c_lflag &= (tcflag_t)~(ICANON | ECHO);
        t.c_cc[VMIN] = 0;
        t.c_cc[VTIME] = 0;
        tcsetattr(0, TCSANOW, &t);
    }
    fflush(stdout);
}

static void tui_leave(void)
{
    fputs("\033[?25h\033[?1049l", stdout);
    fflush(stdout);
    if (tio_saved)
        tcsetattr(0, TCSANOW, &saved_tio);
}

static int key_wait(unsigned ms)
{
    fd_set fds;
    struct timeval tv;

    FD_ZERO(&fds);
    FD_SET(0, &fds);
    tv.tv_sec = (time_t)(ms / 1000);
    tv.tv_usec = (suseconds_t)((ms % 1000) * 1000);
    return select(1, &fds, NULL, NULL, &tv) > 0 ? 1 : 0;
}

/* ---- coverage self-check (headless) ------------------------------------- */
static void coverage(void)
{
    uint16_t l[3], or0 = 0, or1 = 0, or2 = 0;
    uint32_t t;

    /* The A row's address field scans 0..1023 at 50 ms per step, so one full
     * sweep takes ~51 s of pattern time. Simulate 60 s — this is arithmetic,
     * not wall-clock, so it costs nothing. */
    for (t = 0; t < 60000; t += 7) {
        pattern(t, 1, 0, l);
        or0 |= l[0];
        or1 |= l[1];
        or2 |= l[2];
    }
    printf("pattern coverage over 60 s of demo time (simulated), power lamp forced on:\n");
    printf("  A row     %06o  expected 177777  %s\n", or0,
           or0 == 0xFFFF ? "all 16 lamps used" : "INCOMPLETE");
    printf("  IMP1-12   %06o  expected 007777  %s\n", or1,
           or1 == 0x0FFF ? "all 12 lamps used" : "INCOMPLETE");
    printf("  IMP13-24  %06o  expected 107777  %s\n", or2,
           or2 == 0x8FFF ? "all 13 lamps used" : "INCOMPLETE");

    /* the lamp walk must touch exactly 41 distinct lamps */
    {
        uint16_t w0 = 0, w1 = 0, w2 = 0;
        int n = 0;
        for (t = 0; t < 35u * WALK_STEP_MS; t += WALK_STEP_MS) {
            pattern(t, 0, 1, l);
            w0 |= l[0]; w1 |= l[1]; w2 |= l[2];
            n += __builtin_popcount((unsigned)l[0]) + __builtin_popcount((unsigned)l[1])
               + __builtin_popcount((unsigned)l[2]);
        }
        printf("  lamp walk %06o %06o %06o  %d lamps touched (expect 35)\n",
               w0, w1, w2, n);
    }
}

/* ---- switch-only mode: read the matrix, drive no LEDs -------------------- */
static void print_switches(const panel_t *p)
{
    uint16_t s0 = p->sw[0], s1 = p->sw[1], s2 = p->sw[2];
    unsigned raw_rot = (unsigned)((s1 >> SW1_ROT) & 0xF);
    unsigned rot = panel_rotary_fix(raw_rot);
    static const char *rot_name[6] = { "OP", "X", "B", "A", "P/Y", "M" };
    char sr[17];
    char rotbuf[32];
    int i;

    for (i = 0; i < 16; i++)
        sr[i] = ((s0 >> (15 - i)) & 1u) ? '1' : '0';
    sr[16] = '\0';

    printf("SR0-15  %s   %04X\n", sr, s0);
    if (rot != raw_rot)
        snprintf(rotbuf, sizeof(rotbuf), "%u %s [raw %u]", rot,
                 rot < 6 ? rot_name[rot] : "?", raw_rot);
    else
        snprintf(rotbuf, sizeof(rotbuf), "%u %s", rot, rot < 6 ? rot_name[rot] : "?");
    printf("        POWER %u  PFI %u  SENSE %u %u %u %u  ROT %s  MCLR %u  S/F %u  P+1 %u  %s  START %u\n",
           (s1 >> SW1_POWER) & 1u, (s1 >> SW1_PFI) & 1u,
           (s1 >> SW1_S1) & 1u, (s1 >> SW1_S2) & 1u,
           (s1 >> SW1_S3) & 1u, (s1 >> SW1_S4) & 1u,
           rotbuf,
           (s1 >> SW1_MCLR) & 1u, (s1 >> SW1_SF) & 1u, (s1 >> SW1_PP1) & 1u,
           ((s1 >> SW1_MA) & 1u) ? "MA" : (((s1 >> SW1_RUN) & 1u) ? "RUN" : "SI"),
           (s1 >> SW1_START) & 1u);
    printf("        HALTINH %u  WDT %u  AUTO %u  MEMPRT %u  RESET %u\n",
           (s2 >> SW2_HALTINH) & 1u, (s2 >> SW2_WDT) & 1u,
           (s2 >> SW2_AUTO) & 1u, (s2 >> SW2_MEMPRT) & 1u,
           (s2 >> SW2_RESET) & 1u);
}

static int switches_mode(void)
{
    panel_t p;
    uint16_t prev[3] = { 0xFFFF, 0xFFFF, 0xFFFF };

    if (panel_start(&p, PANEL_HW | PANEL_LEDS_OFF) != 0) {
        fprintf(stderr, "panel_start failed: %s\n", strerror(errno));
        return 1;
    }
    printf("switch read only — no LED is driven. Move switches; Ctrl-C to stop.\n");
    printf("real-time priority: %s\n\n", p.rt_ok ? "granted" : "NOT granted (no cap_sys_nice)");
    while (!quit_flag) {
        if (p.sw[0] != prev[0] || p.sw[1] != prev[1] || p.sw[2] != prev[2]) {
            print_switches(&p);
            printf("\n");
            prev[0] = p.sw[0];
            prev[1] = p.sw[1];
            prev[2] = p.sw[2];
        }
        usleep(20000);
    }
    panel_stop(&p);
    return 0;
}

/* ---- probe mode: one switch row held low, steady enough for a meter ------- */
static int probe_mode(int row)
{
    uint16_t prev = 0xFFFF;
    int i;

    if (panel_probe_on(row) != 0) {
        fprintf(stderr, "panel_probe_on failed: %s\n", strerror(errno));
        return 1;
    }
    printf("probe: switch row %d held LOW, the other two rows HIGH, LED rows LOW,\n", row);
    printf("columns input with pull-up. A closed switch in this row is a steady 0 V\n");
    printf("at its column, so it can be found with a probe.\n\n");
    printf("column word, col15 (leftmost) .. col0 (rightmost), 1 = closed:\n\n");
    while (!quit_flag) {
        uint16_t w = panel_probe_read();

        if (w != prev) {
            printf("row %d  %04X  ", row, w);
            for (i = 15; i >= 0; i--)
                putchar(((w >> i) & 1u) ? '1' : '0');
            printf("\n");
            fflush(stdout);
            prev = w;
        }
        usleep(100000);
    }
    panel_static_off();
    return 0;
}

int main(int argc, char **argv)
{
    panel_t p;
    int use_hw = 1, walk = 1, mode = 0, paused = 0, solid = 0, static_mode = 0;
    int switches = 0, static_row = 0, probe_row = -1, no_swscan = 0;
    int compose_demo_on = 0;
    long headless = -1, blank_us = -1, dwell_us = -1;
    unsigned fade_in = 140, fade_out = 240;
    int glow_on = 1;
    unsigned pflags;
    uint32_t t0, t1, prev[3] = { 0, 0, 0 };
    int i, have_prev = 0;
    const char *note = "";

    for (i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--no-gpio")) {
            use_hw = 0;
        } else if (!strcmp(argv[i], "--ascii")) {
            G_ON = "#"; G_OFF = "."; G_UP = "^"; G_DN = "v";
        } else if (!strcmp(argv[i], "--solid")) {
            solid = 1;
        } else if (!strcmp(argv[i], "--static")) {
            static_mode = 1;
            if (i + 1 < argc && argv[i + 1][0] >= '0' && argv[i + 1][0] <= '2'
                && argv[i + 1][1] == '\0')
                static_row = argv[++i][0] - '0';
        } else if (!strcmp(argv[i], "--switches")) {
            switches = 1;
        } else if (!strcmp(argv[i], "--no-swscan")) {
            no_swscan = 1;
        } else if (!strcmp(argv[i], "--compose-demo")) {
            compose_demo_on = 1;
        } else if (!strcmp(argv[i], "--glow")) {
            glow_on = 1;
        } else if (!strcmp(argv[i], "--flicker")) {
            glow_on = 0;
        } else if (!strcmp(argv[i], "--fade-in") && i + 1 < argc) {
            fade_in = (unsigned)strtoul(argv[++i], NULL, 10);
        } else if (!strcmp(argv[i], "--fade-out") && i + 1 < argc) {
            fade_out = (unsigned)strtoul(argv[++i], NULL, 10);
        } else if (!strcmp(argv[i], "--dwell") && i + 1 < argc) {
            dwell_us = strtol(argv[++i], NULL, 10);
        } else if (!strcmp(argv[i], "--blank") && i + 1 < argc) {
            blank_us = strtol(argv[++i], NULL, 10);
        } else if (!strcmp(argv[i], "--probe") && i + 1 < argc) {
            probe_row = atoi(argv[++i]);
        } else if (!strcmp(argv[i], "--headless") && i + 1 < argc) {
            headless = strtol(argv[++i], NULL, 10);
        } else if (!strcmp(argv[i], "--help")) {
            printf("usage: %s [--no-gpio] [--ascii] [--solid] [--headless N]\n\n"
                   "  --no-gpio    run the mux thread without touching GPIO\n"
                   "  --ascii      ASCII glyphs instead of UTF-8 lamps\n"
                   "  --solid      light every lamp continuously (meter/bring-up check)\n"
                   "  --compose-demo  drive the lamps through panel_set_compose()\n"
                   "  --static [R] no multiplexing: hold LED row R high so its 16 lamps stay on\n"
                   "  --switches   read the switches only, drive no LEDs at all\n"
                   "  --no-swscan  diagnostic: skip the switch phase, lamps driven as usual\n"
                   "  --glow       lamp persistence on (default)\n"
                   "  --flicker    lamps switch hard, no persistence\n"
                   "  --fade-in N  full-swing fade in, milliseconds (default 140)\n"
                   "  --fade-out N full-swing fade out, milliseconds (default 240)\n"
                   "  --dwell US   LED row dwell, microseconds (default 150)\n"
                   "  --blank US   darkness between LED rows, microseconds (default 20)\n"
                   "  --probe R    hold switch row R low steadily, print its column word (meter check)\n"
                   "  --headless N run N mux frames with the lights pattern, print timing, exit\n"
                   "  keys: 1 lights test, p lamp walk, m manual, space pause, q quit\n",
                   argv[0]);
            return 0;
        } else {
            fprintf(stderr, "unknown option: %s\n", argv[i]);
            return 2;
        }
    }

    pflags = (use_hw ? PANEL_HW : 0u) | (no_swscan ? PANEL_NO_SW_SCAN : 0u);
    if (no_swscan)
        note = "switch scan DISABLED (diagnostic) — switch words are frozen";

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    if (probe_row >= 0)
        return probe_mode(probe_row);

    if (switches)
        return switches_mode();

    if (static_mode) {
        if (panel_static_on(static_row) != 0) {
            fprintf(stderr, "panel_static_on failed: %s\n", strerror(errno));
            return 1;
        }
        printf("static: LED row %d HIGH, all 16 columns LOW, other rows low — "
               "that row's 16 lamps should be on steadily.\n", static_row);
        printf("measure now. Ctrl-C to release.\n");
        while (!quit_flag)
            sleep(1);
        panel_static_off();
        printf("released.\n");
        return 0;
    }

    if (headless >= 0) {
        coverage();
        if (panel_start(&p, pflags) != 0) {
            fprintf(stderr, "panel_start failed: %s\n", strerror(errno));
            return 1;
        }
        if (blank_us >= 0)
            p.blank_ns = blank_us * 1000;
        if (dwell_us > 0)
            p.dwell_ns = dwell_us * 1000;
        panel_glow(&p, glow_on ? PANEL_LEVELS_MAX : 1, fade_in, fade_out);
        if (compose_demo_on)
            panel_set_compose(&p, compose_demo);
        panel_oneshot(&p, 2, SW2_RESET, 500);   /* slide switch, momentary action */
        t0 = now_ms();
        while (p.frames < (uint32_t)headless && !quit_flag) {
            uint32_t ms = now_ms() - t0;
            uint16_t l[3];

            if (solid) {
                l[0] = l[1] = l[2] = 0xFFFF;
            } else {
                pattern(ms, 1, 0, l);   /* power lamp forced on */
            }
            p.lamps[0] = l[0];
            p.lamps[1] = l[1];
            p.lamps[2] = l[2];
            usleep(5000);
        }
        t1 = now_ms();
        printf("glow: %u slice wakeups in %u frames (%.2f per frame)\n",
               (unsigned)p.wakes, (unsigned)p.frames,
               p.frames ? (double)p.wakes / (double)p.frames : 0.0);
        printf("last lamp words:   %06o %06o %06o\n",
               (unsigned)p.lamps[0], (unsigned)p.lamps[1], (unsigned)p.lamps[2]);
        panel_stop(&p);
        printf("\nmux: %u frames in %u ms = %.1f frames/s (%.2f ms/frame), rt=%s, hw=%s\n",
               (unsigned)p.frames, (unsigned)(t1 - t0),
               (t1 > t0) ? (float)p.frames * 1000.0f / (float)(t1 - t0) : 0.0f,
               (t1 > t0) ? (float)(t1 - t0) / (float)p.frames : 0.0f,
               p.rt_ok ? "yes" : "no", use_hw ? "yes" : "no");
        printf("last switch words: %04X %04X %04X  (all zeros = no switch closed, "
               "or no panel attached)\n",
               (unsigned)p.sw[0], (unsigned)p.sw[1], (unsigned)p.sw[2]);
        return 0;
    }

    if (!isatty(0) || !isatty(1)) {
        fprintf(stderr, "not a terminal — use --headless N for a non-interactive run\n");
        return 2;
    }

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    if (panel_start(&p, pflags) != 0) {
        fprintf(stderr, "panel_start failed: %s\n", strerror(errno));
        return 1;
    }
    if (blank_us >= 0)
        p.blank_ns = blank_us * 1000;
    if (dwell_us > 0)
        p.dwell_ns = dwell_us * 1000;
    panel_glow(&p, glow_on ? PANEL_LEVELS_MAX : 1, fade_in, fade_out);
    panel_oneshot(&p, 2, SW2_RESET, 500);       /* slide switch, momentary action */
    tui_enter();

    t0 = now_ms();
    while (!quit_flag) {
        uint32_t ms = now_ms() - t0;
        uint32_t fps_x10;
        uint32_t f0 = p.frames;
        uint16_t s1 = p.sw[1];

        if (!paused) {
            uint16_t l[3];
            int power_on = (int)((s1 >> SW1_POWER) & 1u);

            if (!compose_demo_on) {
                if (solid) {
                    l[0] = l[1] = l[2] = 0xFFFF;
                } else {
                    pattern(ms, power_on, walk, l);
                }
                if (!walk && mode)
                    l[0] = ((p.pulse >> SW2_RESET) & 1u) ? 0 : p.sw[0];
                p.lamps[0] = l[0];
                p.lamps[1] = l[1];
                p.lamps[2] = l[2];
            }
        }

        /* The first scan only sets a baseline: the words go from zero to the
         * switch positions, which is not somebody moving a switch. */
        if (!have_prev) {
            if (p.scans) {
                prev[0] = p.sw[0]; prev[1] = p.sw[1]; prev[2] = p.sw[2];
                have_prev = 1;
            }
        } else if (p.sw[0] != prev[0] || p.sw[1] != prev[1] || p.sw[2] != prev[2]) {
            prev[0] = p.sw[0]; prev[1] = p.sw[1]; prev[2] = p.sw[2];
            if (!mode) {
                mode = 1;
                walk = 0;        /* the switch mirror takes over from the walk */
                note = "switch change seen — manual mode: lamps mirror the 16 switches, RESET clears them for half a second";
            }
        }

        /* Frames per second, refreshed once a second. */
        {
            static uint32_t last_ms = 0, last_f = 0;
            static uint32_t fps10 = 0;
            if (ms - last_ms >= 1000) {
                fps10 = (p.frames - last_f) / 100;   /* /100 → x10 kHz reading */
                last_ms = ms;
                last_f = p.frames;
            }
            fps_x10 = fps10;
        }
        draw(&p, mode, walk, paused, fps_x10,
             glow_on ? PANEL_LEVELS_MAX : 1, note);
        (void)f0;

        if (key_wait(50)) {
            char c;
            if (read(0, &c, 1) == 1) {
                if (c == 'q' || c == 3) { quit_flag = 1; }
                else if (c == '1' || c == 'd') { mode = 0; walk = 0; note = "lights test"; }
                else if (c == 'm') { mode = 1; walk = 0; note = ""; }
                else if (c == 'p') { walk = !walk; mode = 0; note = walk ? "lamp walk" : ""; }
                else if (c == ' ') { paused = !paused; note = paused ? "paused" : ""; }
            }
        }
    }

    tui_leave();
    panel_stop(&p);
    printf("panel test stopped. %u frames; switches last seen %04X %04X %04X\n",
           (unsigned)p.frames, (unsigned)p.sw[0], (unsigned)p.sw[1], (unsigned)p.sw[2]);
    return 0;
}
