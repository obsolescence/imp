#!/bin/sh
# A dummy cage, to show (and test) the shell interface for cages that live
# outside the repository: arpa runs "cage.sh COMMAND" with the node's
# environment (ARPA_NAME, ARPA_IMP, ARPA_HOST, ARPA_IMPLINK, ARPA_TTYPORT,
# ARPA_HOSTS_TENEX ... ; doc/cages.md) in the node's directory ARPA_NODEDIR.
# Exit status 3: "not supported, do the default".
case "$1" in
start)      # in the node's tmux window, in the foreground; exec the system
    echo "dummy host $ARPA_NAME ($ARPA_HOSTOCT octal), IMP link $ARPA_IMPLINK"
    echo "DUMMY UP"
    exec sh -c 'trap "echo DUMMY HALTED; exit 0" INT TERM; while :; do sleep 1; done' ;;
stop)       # halt it properly; exit 0 when done
    "$ARPA" _send "$ARPA_NODE" '\003' 0
    "$ARPA" _expect "$ARPA_NODE" 'DUMMY HALTED' 10 ;;
status)     # one line: STATE [on|off|-] [words]; only asked while the process lives
    if grep -q 'DUMMY UP' console.raw 2>/dev/null; then echo "up - DUMMY UP on the console"
    else echo "starting -"; fi ;;
installed)  exit 0 ;;
*)          exit 3 ;;
esac
