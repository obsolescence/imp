/*
 * board_imp.h — the H316 IMP front panel as this replica wires it.
 *
 * Everything that is a property of the BOARD lives here, not in panel.c. panel.c
 * is the multiplexing engine and stays machine-agnostic, so a second panel (or a
 * different machine's matrix) supplies its own board_*.c instead of editing the
 * engine.
 *
 * Electrical reasoning and the pin-to-signal tables are in doc/hardware.md; this
 * file is only the mapping the driver needs.
 */
#ifndef BOARD_IMP_H
#define BOARD_IMP_H

/* LED rows: UDN2981A source driver, active HIGH, at most one row at a time
 * (invariant 1 in panel.c). */
extern const unsigned led_row[3];

/* Switch rows: active LOW; the rows not being scanned are driven HIGH, never
 * left floating (invariant 2 in panel.c). */
extern const unsigned sw_row[3];

/* Columns: shared by the lamp cathodes and the switch contacts. Bit k of a lamp
 * or switch word is column k. */
extern const unsigned col_pin[16];

#endif
