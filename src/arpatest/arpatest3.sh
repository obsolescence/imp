#!/bin/sh
# arpatest3 — MIT-AI on the PiDP-10 (host 0206, IMP 6) with a Linux NCP host on
# IMP 4.  The PiDP-10 is NOT started by arpa: boot it from its own front panel
# (selection 0003).  arpa runs the IMPs and the Linux host here, and watches the
# PiDP-10 through IMP 6's host-ready line.
#
#   ./arpatest3.sh up|down|status|test|web|telnet MIT-AI|arpa ...
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
ARPA_SETUP=arpatest3
export ARPA_SETUP
exec "$HERE/arpatest.sh" "$@"
