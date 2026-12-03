/*
 * panel.h — the IMP front panel matrix, as seen by software.
 *
 * The panel is 3 LED rows and 3 switch rows sharing 16 columns (see
 * doc/hardware.md). This layer owns the multiplexing thread and exposes nothing
 * but three 16-bit lamp words and three 16-bit switch words:
 *
 *   lamps[r] bit k = 1  →  lamp in row r, column k is lit
 *   sw[r]    bit k = 1  →  switch in row r, column k is closed
 *
 * Column numbering is the schematic's: column 0 is the rightmost column on the
 * panel, column 15 the leftmost. Mapping columns to legends is the caller's
 * job, deliberately: this layer knows about the matrix, not about the machine.
 *
 * Two invariants govern the hardware and are enforced inside panel.c:
 *
 *   1. At most ONE LED row is ever driven high. Two rows high at once would
 *      light lamps of both rows through any column that is low, which is not
 *      multiplexing any more.
 *   2. While the switches are read: all three LED rows LOW, exactly ONE switch
 *      row LOW, and the other two rows driven HIGH (or pulled up). A floated
 *      row is not acceptable — a closed switch on it would pull its column down
 *      and masquerade as a switch in the row being scanned.
 *
 * The words are plain 16-bit fields written by one thread and read by another.
 * Aligned 16-bit stores are atomic on ARM, so no locking is needed and the
 * reader can never see a torn word. It can see a value that is one frame old,
 * which at ~1 kHz does not matter.
 */
#ifndef IMP_PANEL_H
#define IMP_PANEL_H

#include <stdint.h>
#include <pthread.h>

/* panel_start() flags */
#define PANEL_HW        1u   /* drive real GPIO (otherwise simulate) */
#define PANEL_LEDS_OFF  2u   /* read switches, light nothing */
/* Diagnostic: skip the switch phase. The LED slots keep their dwell and blank,
 * the switch rows stay HIGH and the columns pulled up, so the lamps are driven
 * exactly as before but nothing in the frame touches the switch matrix. Used to
 * tell a lamp ghost that lives in the LED phase from one caused by the switch
 * phase. The switch words stop changing while it is set. */
#define PANEL_NO_SW_SCAN 4u

/* The words the mux consumes and produces. They live inside panel_t by
 * default; a caller that keeps them somewhere else — shared memory between a
 * panel process and a simulator process — hands its own block to
 * panel_set_words() and the mux uses that instead. Nothing else changes. */
typedef struct {
    volatile uint16_t lamps[3];
    volatile uint16_t sw[3];
    volatile uint16_t pulse;       /* bit k: the one-shot switch k is firing */
} panel_words_t;

struct panel;

/* Called once per frame, before the LED phase, on the mux thread. It may write
 * p->lamps[] freely: the rotary tell-tale overlay is applied afterwards, on the
 * way out, so the callback cannot fight it. This is the hook a machine driver
 * uses instead of writing the words from another thread. */
typedef void (*panel_compose_t) (struct panel *p);

struct panel {
    volatile uint16_t lamps[3];
    volatile uint16_t sw[3];
    volatile uint16_t pulse;       /* one-shot switches currently firing */
    volatile uint16_t fake_sw[3];  /* injected switch words when hw == 0 */
    panel_words_t *ext;            /* non-NULL: use this block, not the ones above */
    volatile uint32_t frames;
    volatile uint32_t scans;       /* completed switch scans (0 = words not valid yet) */
    volatile uint32_t wakes;       /* glow slice wakeups so far (diagnostic) */
    volatile int stop;

    int hw;                        /* 1 = driving real GPIO */
    int leds_off;                  /* 1 = switch scan only, LED rows stay low */
    int no_sw_scan;                /* 1 = diagnostic: no switch phase at all */
    long blank_ns;                 /* guard time between LED rows (BLANK_NS) */
    long row_gap_ns;               /* TEMPORARY dimming pause (ROW_GAP_NS, 0 = off) */
    long dwell_ns;                 /* time each LED row is lit (DWELL_NS) */
    unsigned sw_interval_ms;       /* min ms between switch-row scans; 0 = every frame */
    uint32_t last_sw_ms;
    int levels;                    /* 0/1 = no glow, 2..8 = slices per row */
    unsigned fade_in_ms;           /* full 0..levels swing, milliseconds */
    unsigned fade_out_ms;
    uint16_t lv[3][16];            /* lamp intensity, levels << 8 fixed point */
    uint8_t  lamp_cap[3][16];      /* per-lamp ceiling in levels, 0xFF = full */
    uint8_t  lamp_lvl[3][16];      /* per-lamp target level, 0xFF = follow the bit */
    panel_compose_t compose;       /* NULL = the lamp words are written directly */
    uint32_t last_ms;              /* frame clock for the fade */
    int os_row, os_col;            /* one-shot switch position, os_row < 0 = none */
    unsigned os_ms;                /* its pulse length */
    uint32_t os_until;             /* end of the pulse in progress */
    int os_prev;                   /* switch level at the last scan, for the edge */
    int rt_ok;                     /* 1 = thread runs SCHED_FIFO */
    pthread_t tid;
    int started;
};

typedef struct panel panel_t;

/* use_hw = 0 runs the same thread against fake switches: useful on a machine
 * without a panel, and for the test program's --no-gpio mode. */
int  panel_start(panel_t *p, unsigned flags);
void panel_stop(panel_t *p);

/* Lamp persistence (the glow). A panel lamp heats and cools instead of
 * switching, and the matrix has no brightness control, so a lamp is lit for the
 * first L of N slices of its row slot. levels 0 or 1 is the plain on/off panel;
 * 2..PANEL_LEVELS_MAX slices give the glow. fade_in_ms and fade_out_ms are the
 * time for a full 0..levels swing. Call it before or after panel_start.
 * Returns 0, or -1 if levels is out of range. */
#define PANEL_LEVELS_MAX 8
int  panel_glow(panel_t *p, int levels, unsigned fade_in_ms, unsigned fade_out_ms);

/* Rotary position indicator. The knob is fitted with a pointer that cannot be
 * trusted, so the last six IMP lamps repeat the selector position instead: from
 * IMP19 to IMP24 = OP, X, B, A, P/Y, M, exactly one of them lit and dimmed, and
 * none at all on an unused detent (6..9). IMP19 is led2 column 6. The overlay is
 * applied inside the mux, so no caller can fight it; the dimming uses the slice
 * machinery, so a panel running with levels < 2 shows these six undimmed. */
#define PANEL_ROT_ROW     2
#define PANEL_ROT_COL0    6
#define PANEL_ROT_LAMPS   6
#define PANEL_ROT_SHIFT   6          /* row1 cols 9..6, col6 = code bit 0 */
#define PANEL_DIM_LEVELS  1          /* ceiling in levels: 1 of 8 = an eighth;
                                      * 2 of 8 was still too bright on the bench */

/* Point the mux at an external words block (e.g. in shared memory). Pass NULL
 * to go back to the panel_t's own words. */
void panel_set_words(panel_t *p, panel_words_t *block);

/* Install the compose callback (NULL to go back to direct writes). Set it after
 * panel_start(), which zeroes the structure. */
void panel_set_compose(panel_t *p, panel_compose_t fn);

/* Treat one matrix position as a momentary switch even though a slide or toggle
 * stands in for it in this replica. The rising edge starts a pulse of `ms` on
 * `pulse` bit col; when the pulse ends the bit goes low even though the switch
 * is still closed, and the switch has to be opened before it can fire again.
 * ms = 0 disables it. Returns 0, or -1 for a position outside the matrix. */
int panel_oneshot(panel_t *p, int row, int col, unsigned ms);

/* Board errata, rev A only. The 3:3 rotary footprint numbers its four code
 * contacts 1, C, 4 along one edge and 8, C, 2 along the other, and this board
 * wired the four corner pads to columns 6..9 in ring order (top-left, top-right,
 * bottom-left, bottom-right) = contacts 1, 4, 8, 2. So column k carries a
 * rotation of the code, and detent 4 reads as 2 while detent 8 reads as 4.
 * This undoes the rotation; it is its own inverse in the sense that it maps
 * raw -> detent, and it maps the identity board unchanged only after the next
 * PCB fixes the footprint, at which point this call should be deleted.
 */
unsigned panel_rotary_fix(unsigned raw);

/* Bring-up diagnostic: with no multiplexing at all, hold column low on one row
 * so that row's 16 lamps are on steadily — the state to measure with a meter.
 * Only one row may be lit, by invariant 1. panel_static_off() releases the
 * pins. Returns 0 on success. */
int  panel_static_on(int row);
void panel_static_off(void);

/* Steady switch probe: hold switch row `row` LOW (others HIGH), LED rows low,
 * columns input pull-up, so a closed switch in that row is a steady 0 V that a
 * meter can see. panel_probe_read() returns the column word (bit k = column k,
 * 1 = closed). */
int      panel_probe_on(int row);
uint16_t panel_probe_read(void);

#endif
