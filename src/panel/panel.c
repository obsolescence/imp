/*
 * panel.c — the multiplexing thread.
 *
 * Hardware access goes through the vendored pinctrl library in src/pinctrl
 * (Raspberry Pi's pinctrl utility, gpiolib layer). That library finds the GPIO
 * controller from the device tree and knows the differences between the
 * BCM2835/2711/2712 and RP1 register layouts, so this file never touches a
 * register and the same binary works on a Pi 2 through a Pi 5.
 *
 * Layout, from doc/hardware.md:
 *
 *   LED rows    GPIO 7, 8, 9   through a UDN2981A, active HIGH
 *   switch rows GPIO 4, 5, 6   active LOW, 820 R series
 *   columns     GPIO 10,11,12,13,16,17,18,19,20,21,22,23,24,25,26,27, 390 R
 *
 * A lamp is lit when its column is driven LOW with its row HIGH. A switch reads
 * closed when its column is LOW with its row driven LOW.
 *
 * THE TWO RULES, and why each one is not negotiable:
 *
 *   1. At most ONE LED row high. Two rows high means a column that is low
 *      lights a lamp in each of them, and the display is no longer addressed.
 *
 *   2. Switch reading: all LED rows LOW, exactly ONE switch row LOW, the rest
 *      driven HIGH. The LED rows must be low or a lit column would fight the
 *      row through a closed switch's diode. The unscanned switch rows must be
 *      HIGH, not floating: a floating row sits somewhere near ground, and a
 *      closed switch on it pulls its column down exactly like a switch in the
 *      row being scanned — a phantom reading. Driving the row high reverse-
 *      biases that switch's diode, so its column stays up where the pull-up
 *      put it.
 *
 * The switch rows are tri-stated during the LED phase rather than driven high,
 * for a different reason: a closed switch on a row driven high would sink
 * current out of a column GPIO driving high for a lamp that is off — about
 * 2.4 mA per switch, 38 mA across a full row, well past what an output pin
 * should be asked to source.
 */
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <pthread.h>
#include <sched.h>
#include <sys/file.h>
#include <sys/prctl.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "gpiolib.h"
#include "board_imp.h"
#include "panel.h"

/* --- one driver at a time --------------------------------------------------
 * Two muxes on one matrix drive each other's rows: the switch words come out as
 * nonsense and the lamps flicker, which looks exactly like a wiring fault. A
 * lock file keeps the second one out, works between processes (a test run left
 * behind, the panel beside the simulator) and is released by the kernel even if
 * the holder is killed. The pid in the file is a note for the operator, not the
 * lock itself — flock() is the lock.
 */
#define PANEL_LOCK "/tmp/imp-panel.lock"

static int panel_lock_fd = -1;

static int panel_lock(void)
{
    int fd;

    if (panel_lock_fd >= 0)
        return 0;
    fd = open(PANEL_LOCK, O_RDWR | O_CREAT | O_CLOEXEC, 0644);
    if (fd < 0)
        return -1;
    if (flock(fd, LOCK_EX | LOCK_NB) != 0) {
        char owner[32] = "unknown";
        int ofd = open(PANEL_LOCK, O_RDONLY);

        if (ofd >= 0) {
            ssize_t n = read(ofd, owner, sizeof(owner) - 1);

            if (n > 0) {
                owner[n] = '\0';
                owner[strcspn(owner, "\n")] = '\0';
            }
            close(ofd);
        }
        close(fd);
        errno = EBUSY;
        fprintf(stderr, "panel: the matrix is already driven by pid %s (%s)\n",
                owner, PANEL_LOCK);
        return -1;
    }
    if (ftruncate(fd, 0) == 0) {
        char buf[32];
        int n = snprintf(buf, sizeof(buf), "%ld", (long)getpid());

        if (n > 0) {
            ssize_t w = write(fd, buf, (size_t)n);

            (void)w;                     /* the pid is a note, not the lock */
        }
    }
    panel_lock_fd = fd;
    return 0;
}

static void panel_unlock(void)
{
    if (panel_lock_fd < 0)
        return;
    flock(panel_lock_fd, LOCK_UN);
    close(panel_lock_fd);
    panel_lock_fd = -1;
}

/* The pin map is the board's, not the engine's: board_imp.c for this panel. */

/* Timing. Each row owns a fixed slot and is lit for at most MAX_ON_NS of it:
 * three slots of 1 / 3 ms give a 5 ms frame (200 Hz), and 600 us of light in
 * 5 ms is 12 % duty — half of what the first prototype ran at, which was too
 * bright. A slower frame is also what makes the panel steady: the boundaries
 * are now hundreds of microseconds apart, so a wakeup that is 20 us late moves
 * the brightness by a few percent instead of by a third.
 *
 * The blanking gap after each row is the guard time the UDN2981A wants before
 * the columns change for the next row (see doc/hardware.md section 5.3). */
#define DWELL_NS    1666667
#define BLANK_NS      20000
#define MAX_ON_NS    600000
/* TEMPORARY DIMMING — prototype 1 only.
 * The lamps are much too bright at 390 R. Until the series resistors go up,
 * every row is followed by this extra darkness. The pulse widths, and with them
 * the eight brightness steps, are untouched: only the share of the frame each
 * row is lit falls, from 12 % to 6 %, so the whole panel halves in light. The
 * price is a 10 ms frame (100 Hz) instead of 5 ms — still three times clear of
 * flicker. Set to 0 and the panel is back to 200 Hz at this resistor value. */
#define ROW_GAP_NS  1700000
/* Below this the pulse is shorter than the wakeup jitter, so the lamp would
 * shimmer instead of dimming. Level 1 of the scale sits on this floor. */
#define LEVEL_MIN_ON_NS 25000
/* The column pull-up needs a few microseconds to recover between switch rows
 * (390 R + 50 k pull-up into ~100 pF); a fixed 100 us removes the question. */
#define SETTLE_NS  100000

static void nsleep(long ns)
{
    struct timespec t;

    t.tv_sec = 0;
    t.tv_nsec = ns;
    clock_nanosleep(CLOCK_MONOTONIC, 0, &t, NULL);
}

/* Absolute deadline arithmetic, for the glow slices: the boundaries of a row
 * are timed from the moment the row came on, so a late wakeup shortens the next
 * sleep instead of pushing the rest of the row out. */
static void ts_add_ns(struct timespec *t, long ns)
{
    t->tv_nsec += ns;
    while (t->tv_nsec >= 1000000000L) {
        t->tv_nsec -= 1000000000L;
        t->tv_sec++;
    }
}

static void nsleep_until(struct timespec *t)
{
    clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, t, NULL);
}

static uint32_t now_ms(void)
{
    struct timespec ts;

    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)(ts.tv_sec * 1000u + (uint32_t)(ts.tv_nsec / 1000000u));
}

/* Where the words live: the panel_t's own, or a block the caller supplied
 * (shared memory, in the simulator). */
static uint16_t panel_lamp(const panel_t *p, int r)
{
    return p->ext ? p->ext->lamps[r] : p->lamps[r];
}

static uint16_t panel_sw_word(const panel_t *p, int r)
{
    return p->ext ? p->ext->sw[r] : p->sw[r];
}

/* What the panel actually shows in row r. The rotary position lamps are the
 * board's own, not the machine's: IMP19..IMP24 repeat the selector position
 * because the knob pointer is unreliable, so the six bits are forced here. An
 * unused detent matches no lamp and leaves all six dark. */
static uint16_t lamp_row(const panel_t *p, int r)
{
    uint16_t w = panel_lamp(p, r);
    unsigned pos, i;

    if (r != PANEL_ROT_ROW)
        return w;
    pos = panel_rotary_fix((unsigned)((panel_sw_word(p, 1) >> PANEL_ROT_SHIFT) & 0xFu));
    for (i = 0; i < PANEL_ROT_LAMPS; i++) {
        uint16_t bit = (uint16_t)(1u << (PANEL_ROT_COL0 + i));

        if (i == pos)
            w |= bit;
        else
            w &= (uint16_t)~bit;
    }
    return w;
}

static void panel_sw_set(panel_t *p, int r, uint16_t v)
{
    if (p->ext)
        p->ext->sw[r] = v;
    else
        p->sw[r] = v;
}

static void panel_pulse_set(panel_t *p, uint16_t v)
{
    if (p->ext)
        p->ext->pulse = v;
    else
        p->pulse = v;
}

/* One-shot switches: a slide switch standing in for a momentary button fires
 * once on its rising edge. The pulse is published every frame, so it ends after
 * os_ms even though the switch is still closed; opening the switch re-arms it. */
static void pulse_step(panel_t *p, uint32_t now)
{
    uint16_t v = 0;

    if (p->os_row >= 0 && p->os_until && (int32_t)(now - p->os_until) < 0) {
        v = (uint16_t)(1u << p->os_col);
    } else if (p->os_until) {
        p->os_until = 0;
    }
    panel_pulse_set(p, v);
}

/* Column word to pin levels: bits set in w are lamps that must be lit, and a
 * lit lamp needs its column LOW. gpio_set()/gpio_clear() set the drive level
 * and the direction together, so one call per column is enough. */
static void cols_write(uint16_t w)
{
    unsigned k;

    for (k = 0; k < 16; k++) {
        if (w & (1u << k))
            gpio_clear(col_pin[k]);
        else
            gpio_set(col_pin[k]);
    }
}

static void all_led_rows_off(void)
{
    unsigned r;

    for (r = 0; r < 3; r++) {
        gpio_set_dir(led_row[r], DIR_OUTPUT);
        gpio_clear(led_row[r]);
    }
}

/* Select the GPIO function on every pin the panel uses. On BCM2835/2711
 * gpio_set_dir() writes GPFSEL itself, so this is belt and braces there; on RP1
 * the pin stays on whatever function it powered up with, and direction, level
 * and level-read all go through SYS_RIO — which the pad ignores until FSEL
 * selects it. Without this call a Pi 5 panel is dead: rows and columns never
 * move and the switch columns read open. The reference PiDP drivers make the
 * same call (pidp1 inRow()/outRow(), pidp10 ka10_pipanel.c). */
static void panel_mux_pins(GPIO_FSEL_T led, GPIO_FSEL_T sw, GPIO_FSEL_T col)
{
    unsigned r, k;

    for (r = 0; r < 3; r++)
        gpio_set_fsel(led_row[r], led);
    for (r = 0; r < 3; r++)
        gpio_set_fsel(sw_row[r], sw);
    for (k = 0; k < 16; k++)
        gpio_set_fsel(col_pin[k], col);
}

static void panel_init_pins(void)
{
    unsigned r, k;

    panel_mux_pins(GPIO_FSEL_OUTPUT, GPIO_FSEL_INPUT, GPIO_FSEL_INPUT);

    all_led_rows_off();
    for (r = 0; r < 3; r++)
        gpio_set_dir(sw_row[r], DIR_INPUT);   /* tri-stated until we scan */
    /* Columns: inputs with a pull-up. The board has no pull-ups of its own —
     * the read path relies on the SoC's internal ones, and how to ask for them
     * differs per SoC, which is exactly why this goes through the library. */
    for (k = 0; k < 16; k++) {
        gpio_set_dir(col_pin[k], DIR_INPUT);
        gpio_set_pull(col_pin[k], PULL_UP);
    }
}

/* Only the lamps that reach their level at this boundary switch off: one GPIO
 * write per lamp that changes, not sixteen. */
static void cols_clear(uint16_t w)
{
    unsigned k;

    for (k = 0; k < 16; k++)
        if ((w >> k) & 1u)
            gpio_set(col_pin[k]);        /* lamp off = column HIGH */
}

/* One LED row, plain on/off: data while dark, row on, dwell, row off, blank. */
static void led_row_plain(panel_t *p, int r, uint16_t w)
{
    cols_write(w);
    gpio_set(led_row[r]);
    nsleep(p->dwell_ns);
    gpio_clear(led_row[r]);
    nsleep(p->blank_ns);
    nsleep(p->row_gap_ns);
}

/* --- lamp persistence -----------------------------------------------------
 * A lamp does not switch: it heats and cools. The matrix has only one knob per
 * lamp — on or off while its row is lit — so intensity is made the only way it
 * can be, by burning the lamp for the first L of N slices of its row slot
 * (leading edge). lv[] holds L in 8.8 fixed point so a fade can span frames.
 */
static void glow_step(panel_t *p, uint32_t now)
{
    uint32_t dt = now - p->last_ms;
    int span = p->levels << 8;
    int32_t step_in, step_out;
    int r, k;

    p->last_ms = now;
    if (p->levels < 2)
        return;
    if (dt > 100)
        dt = 100;                        /* after a stall, do not flash */
    step_in = (int32_t)((uint32_t)span * dt / (p->fade_in_ms ? p->fade_in_ms : 1));
    step_out = (int32_t)((uint32_t)span * dt / (p->fade_out_ms ? p->fade_out_ms : 1));

    for (r = 0; r < 3; r++) {
        uint16_t t = lamp_row(p, r);

        for (k = 0; k < 16; k++) {
            /* A capped lamp tops out at its ceiling: that is how the rotary
             * indicator stays dim while the rest of the row runs at full. */
            int32_t ceil = (p->lamp_cap[r][k] == 0xFF)
                           ? span : ((int32_t)p->lamp_cap[r][k] << 8);
            /* A lamp whose level is given wins over its bit: that is how a
             * register that changes faster than the frame gets shown as the
             * brightness it would have on the real panel. */
            uint8_t tgt = p->lamp_lvl[r][k];
            int32_t want = (tgt != 0xFF) ? ((int32_t)tgt << 8)
                                         : (((t >> k) & 1u) ? span : 0);
            int32_t cur = (int32_t)p->lv[r][k];
            int32_t v;

            if (want > cur) {
                v = cur + step_in;
                if (v > want)
                    v = want;
            } else {
                v = cur - step_out;
                if (v < want)
                    v = want;
            }
            if (v > ceil)
                v = ceil;
            if (v < 0)
                v = 0;
            p->lv[r][k] = (uint16_t)v;
        }
    }
}

/* Level -> on-time, in per mille of the longest on-time. The shape is the
 * eye's, not a straight line: PWM is linear in light, but perceived brightness
 * goes as roughly the square root of it, so evenly spaced steps need these
 * duties (gamma 2.2). Without the curve, 1/8 of the time already looks like
 * 39 % of full and the bottom of the scale is useless.
 *
 * Level 1 is on the floor: 4 % of the maximum, ~25 us, which is where the pulse
 * stops being reliably shorter than the wakeup jitter. */
static const uint16_t level_permille[PANEL_LEVELS_MAX + 1] = {
    0, 42, 79, 164, 267, 404, 564, 771, 1000
};

static long level_on_ns(long max_on, int level)
{
    long on;

    if (level <= 0)
        return 0;
    if (level > PANEL_LEVELS_MAX)
        level = PANEL_LEVELS_MAX;
    on = max_on * level_permille[level] / 1000;
    return on < LEVEL_MIN_ON_NS ? LEVEL_MIN_ON_NS : on;
}

/* One row of the glow: all its lamps come on together at the start of the slot
 * and go out in level order, so the row is dark for the tail of its slot. */
static void led_row_glow(panel_t *p, int r)
{
    uint16_t by_level[PANEL_LEVELS_MAX + 1];
    uint16_t on = 0;
    struct timespec t0, t;
    long max_on = p->dwell_ns < MAX_ON_NS ? p->dwell_ns : MAX_ON_NS;
    int i, k;

    memset(by_level, 0, sizeof(by_level));
    for (k = 0; k < 16; k++) {
        unsigned L = (unsigned)(p->lv[r][k] >> 8);

        if (L == 0)
            continue;
        if (L > (unsigned)PANEL_LEVELS_MAX)
            L = PANEL_LEVELS_MAX;
        on |= (uint16_t)(1u << k);
        by_level[L] |= (uint16_t)(1u << k);
    }

    clock_gettime(CLOCK_MONOTONIC, &t0);
    if (on) {
        cols_write(on);                  /* data while the row is still dark */
        gpio_set(led_row[r]);

        for (i = 1; i <= PANEL_LEVELS_MAX; i++) {
            if (!by_level[i])
                continue;                /* nothing changes: do not wake */
            t = t0;
            ts_add_ns(&t, level_on_ns(max_on, i));
            nsleep_until(&t);            /* a late wakeup shortens the next one */
            p->wakes++;
            cols_clear(by_level[i]);
        }
        gpio_clear(led_row[r]);          /* whatever is still on is dark now */
    }
    /* The slot is fixed, lamps or no lamps: otherwise the frame would shorten
     * whenever the display got darker and the brightness would depend on what
     * happened to be shown. */
    t = t0;
    ts_add_ns(&t, p->dwell_ns);
    nsleep_until(&t);
    nsleep(p->blank_ns);
    nsleep(p->row_gap_ns);
}

static void *mux_thread(void *arg)
{
    panel_t *p = (panel_t *)arg;

    /* The default 50 us timer slack is longer than a glow slice, so ask for
     * tight wakeups. No privilege needed; SCHED_FIFO is what that is for. */
    prctl(PR_SET_TIMERSLACK, 1);

    while (!p->stop) {
        uint16_t l[3];
        unsigned r, k;
        uint32_t now = now_ms();

        if (p->compose)
            p->compose(p);
        l[0] = lamp_row(p, 0);
        l[1] = lamp_row(p, 1);
        l[2] = lamp_row(p, 2);

        if (p->hw) {
            pulse_step(p, now);
            /* --- rule 1: start from every row low, and never have two high --- */
            all_led_rows_off();
            /* Switch rows tri-stated while the columns are driven (see above). */
            for (r = 0; r < 3; r++)
                gpio_set_dir(sw_row[r], DIR_INPUT);

            /* --- LED phase: one row at a time ---------------------------------
             * With the lamps off (--switches) the columns are never driven: they
             * stay inputs with their pull-ups, so the switch matrix is left
             * undisturbed between the 10 Hz scans. */
            if (!p->leds_off) {
                for (k = 0; k < 16; k++)
                    gpio_set_dir(col_pin[k], DIR_OUTPUT);
                glow_step(p, now);           /* once per frame, before any row */
                for (r = 0; r < 3; r++) {
                    if (p->levels >= 2)
                        led_row_glow(p, r);
                    else
                        led_row_plain(p, r, l[r]);
                }
            } else {
                nsleep(p->dwell_ns);         /* keep the frame cadence */
            }

            /* --- rule 2: switch phase, one row per frame ---------------------
             * The switches are human-operated, so the *rate* is not the issue;
             * the darkness is. Scanning all three rows in one burst blinks the
             * whole panel once per scan — at 10 Hz that is a visible flutter.
             * One row per frame moves the blink to the frame rate (200 Hz,
             * invisible) and costs a single settle time per frame. A complete
             * scan still takes 3 frames, i.e. 3 x 5 ms.
             * sw_interval_ms throttles it further if a caller wants that.
             * PANEL_NO_SW_SCAN removes the phase altogether. */
            if (!p->no_sw_scan &&
                (uint32_t)(now - p->last_sw_ms) >= p->sw_interval_ms) {
                unsigned sr = p->frames % 3;
                uint16_t w = 0;

                p->last_sw_ms = now;
                all_led_rows_off();          /* nobody lights anything now */
                for (k = 0; k < 16; k++)
                    gpio_set_dir(col_pin[k], DIR_INPUT);
                for (r = 0; r < 3; r++) {    /* unscanned rows high, not floating */
                    gpio_set_dir(sw_row[r], DIR_OUTPUT);
                    gpio_set(sw_row[r]);
                }
                gpio_clear(sw_row[sr]);      /* exactly one row low */
                nsleep(SETTLE_NS);
                for (k = 0; k < 16; k++)
                    if (gpio_get_level(col_pin[k]) == 0)
                        w |= (uint16_t)(1u << k);
                panel_sw_set(p, sr, w);
                if ((int)sr == p->os_row && p->os_ms) {
                    int on = (w >> p->os_col) & 1;

                    if (on && !p->os_prev)          /* rising edge = one press */
                        p->os_until = now + p->os_ms;
                    p->os_prev = on;
                }
                gpio_set(sw_row[sr]);        /* back high */
                if (sr == 2)
                    p->scans++;              /* complete scans, not rows */
            }
        } else {
            panel_sw_set(p, 0, p->fake_sw[0]);
            panel_sw_set(p, 1, p->fake_sw[1]);
            panel_sw_set(p, 2, p->fake_sw[2]);
            nsleep(p->dwell_ns);
        }
        p->frames++;
    }
    return NULL;
}

/* --- static bring-up mode -------------------------------------------------
 *
 * No multiplexing: one row HIGH and all 16 columns LOW, so that row's lamps are
 * on continuously. Only one row is lit, by rule 1. This is the state to put a
 * meter on, and the quickest way to ask "can this row light at all?".
 */
int panel_static_on(int row)
{
    unsigned r, k;

    if (row < 0 || row > 2)
        return -1;
    if (panel_lock() != 0)
        return -1;
    if (gpiolib_init() <= 0) {
        panel_unlock();
        return -1;
    }
    if (gpiolib_mmap() != 0) {
        panel_unlock();
        return -1;
    }

    panel_mux_pins(GPIO_FSEL_OUTPUT, GPIO_FSEL_INPUT, GPIO_FSEL_OUTPUT);

    for (r = 0; r < 3; r++)
        gpio_set_dir(sw_row[r], DIR_INPUT);   /* nothing drives the switches */
    for (k = 0; k < 16; k++) {
        gpio_set_dir(col_pin[k], DIR_OUTPUT);
        gpio_clear(col_pin[k]);
    }
    all_led_rows_off();
    gpio_set(led_row[row]);                   /* exactly one row high */
    return 0;
}

void panel_static_off(void)
{
    unsigned k;

    all_led_rows_off();
    for (k = 0; k < 3; k++)
        gpio_set_dir(sw_row[k], DIR_INPUT);   /* do not leave a row driven low */
    for (k = 0; k < 16; k++)
        gpio_set_dir(col_pin[k], DIR_INPUT);
    panel_unlock();
}

/* --- probe mode: one switch row held LOW, all LED rows low ------------------
 *
 * The multiplexed scan pulls a row low for 20 us, far too short for a meter.
 * This holds row `row` low indefinitely (the other two high, as rule 2
 * requires) with the columns pulled up, so a closed switch in that row shows a
 * steady 0 V at its column and can be found with a probe. panel_probe_read()
 * returns the column word while that is happening.
 */
int panel_probe_on(int row)
{
    unsigned r, k;

    if (row < 0 || row > 2)
        return -1;
    if (panel_lock() != 0)
        return -1;
    if (gpiolib_init() <= 0) {
        panel_unlock();
        return -1;
    }
    if (gpiolib_mmap() != 0) {
        panel_unlock();
        return -1;
    }

    panel_mux_pins(GPIO_FSEL_OUTPUT, GPIO_FSEL_OUTPUT, GPIO_FSEL_INPUT);

    all_led_rows_off();
    for (k = 0; k < 16; k++) {
        gpio_set_dir(col_pin[k], DIR_INPUT);
        gpio_set_pull(col_pin[k], PULL_UP);
    }
    for (r = 0; r < 3; r++) {
        gpio_set_dir(sw_row[r], DIR_OUTPUT);
        if (r == (unsigned)row)
            gpio_clear(sw_row[r]);
        else
            gpio_set(sw_row[r]);
    }
    return 0;
}

uint16_t panel_probe_read(void)
{
    uint16_t w = 0;
    unsigned k;

    for (k = 0; k < 16; k++)
        if (gpio_get_level(col_pin[k]) == 0)
            w |= (uint16_t)(1u << k);
    return w;
}

int panel_start(panel_t *p, unsigned flags)
{
    pthread_attr_t attr;
    struct sched_param sp;
    int rc, k;

    if (panel_lock() != 0)
        return -1;
    memset(p, 0, sizeof(*p));
    p->hw = (flags & PANEL_HW) ? 1 : 0;
    p->leds_off = (flags & PANEL_LEDS_OFF) ? 1 : 0;
    p->no_sw_scan = (flags & PANEL_NO_SW_SCAN) ? 1 : 0;
    p->blank_ns = BLANK_NS;
    p->row_gap_ns = ROW_GAP_NS;
    p->dwell_ns = DWELL_NS;
    p->sw_interval_ms = 0;                 /* 0 = one switch row every frame */
    p->os_row = -1;                        /* no one-shot until asked for */
    p->last_sw_ms = now_ms() - p->sw_interval_ms;   /* scan on the first frame */
    p->last_ms = now_ms();
    memset(p->lamp_cap, 0xFF, sizeof(p->lamp_cap)); /* full brightness everywhere */
    memset(p->lamp_lvl, 0xFF, sizeof(p->lamp_lvl)); /* levels follow the bits */
    for (k = 0; k < PANEL_ROT_LAMPS; k++)           /* except the rotary tell-tales */
        p->lamp_cap[PANEL_ROT_ROW][PANEL_ROT_COL0 + k] = PANEL_DIM_LEVELS;

    if (p->hw) {
        /* gpiolib_init() returns the number of GPIOs it found: 0 or less is a
         * failure, not success. gpiolib_mmap() returns 0 on success. */
        if (gpiolib_init() <= 0) {
            panel_unlock();
            return -1;
        }
        if (gpiolib_mmap() != 0) {
            panel_unlock();
            return -1;
        }
        panel_init_pins();
    }

    pthread_attr_init(&attr);
    pthread_attr_setschedpolicy(&attr, SCHED_FIFO);
    sp.sched_priority = 98;
    pthread_attr_setschedparam(&attr, &sp);
    pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);

    rc = pthread_create(&p->tid, &attr, mux_thread, p);
    if (rc == 0) {
        p->rt_ok = 1;
    } else {
        /* No cap_sys_nice? Carry on at normal priority and say so — the panel
         * will still scan, it just loses its timing guarantee. */
        p->rt_ok = 0;
        rc = pthread_create(&p->tid, NULL, mux_thread, p);
        if (rc != 0) {
            pthread_attr_destroy(&attr);
            panel_unlock();
            return -1;
        }
    }
    pthread_attr_destroy(&attr);
    p->started = 1;
    return 0;
}

void panel_stop(panel_t *p)
{
    unsigned k;

    if (!p->started)
        return;
    p->stop = 1;
    pthread_join(p->tid, NULL);
    p->started = 0;
    if (p->hw) {
        all_led_rows_off();
        for (k = 0; k < 3; k++)
            gpio_set_dir(sw_row[k], DIR_INPUT);   /* leave the matrix quiet */
        for (k = 0; k < 16; k++)
            gpio_set_dir(col_pin[k], DIR_INPUT);
    }
    panel_unlock();
}

/* Lamp persistence, see panel.h. The fade rates are clamped away from zero: a
 * division by zero in the frame loop would be the whole display's problem. */
int panel_glow(panel_t *p, int levels, unsigned fade_in_ms, unsigned fade_out_ms)
{
    if (levels < 0 || levels > PANEL_LEVELS_MAX)
        return -1;
    p->levels = levels;
    p->fade_in_ms = fade_in_ms;
    p->fade_out_ms = fade_out_ms;
    return 0;
}

void panel_set_words(panel_t *p, panel_words_t *block)
{
    p->ext = block;
}

void panel_set_compose(panel_t *p, panel_compose_t fn)
{
    p->compose = fn;
}

unsigned panel_rotary_fix(unsigned raw)
{
    /* bit0 <- bit0, bit1 <- bit3, bit2 <- bit1, bit3 <- bit2 */
    return (raw & 0x1u) | ((raw & 0x8u) >> 2) | ((raw & 0x6u) << 1);
}

int panel_oneshot(panel_t *p, int row, int col, unsigned ms)
{
    if (row < 0 || row > 2 || col < 0 || col > 15)
        return -1;
    p->os_row = ms ? row : -1;
    p->os_col = col;
    p->os_ms = ms;
    p->os_until = 0;
    p->os_prev = 0;
    panel_pulse_set(p, 0);
    return 0;
}
