/*
 * board_imp.c — the H316 IMP panel's pin map.
 *
 *   LED rows     GPIO 7, 8, 9    through a UDN2981A, active HIGH
 *   switch rows  GPIO 4, 5, 6    active LOW, 820 R series
 *   columns      GPIO 10..13, 16..27, 390 R series
 *
 * See doc/hardware.md section 2 for the header pins and the nets.
 */
#include "board_imp.h"

const unsigned led_row[3] = { 7, 8, 9 };
const unsigned sw_row[3]  = { 4, 5, 6 };
const unsigned col_pin[16] = {
    10, 11, 12, 13, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27
};
