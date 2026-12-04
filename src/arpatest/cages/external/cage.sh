#!/bin/sh
# An external host: a real machine that arpa does not run (here a PiDP-10).
#
# arpa needs a process in the node's window, so this script runs a monitor: it
# reads the host-ready line of the node's IMP from the IMP's status file and
# says when it changes.  It never starts, stops or types into the host itself;
# the host is booted on its own machine, by its own front panel.
#
# The node entry must carry "address": the IPv4 address the IMP sends to (the
# real machine), in the network's local overlay.  Nothing else is needed.
#
# Exit status 3 = not supported, let arpa do the default.

hi="hi$((ARPA_HOSTINDEX + 1))"
st="$ARPA_RUN/nodes/imp$ARPA_IMP/status"

read_hi() {
    # "hiN attached 1 ready 1 rx R tx T", or nothing when the file is not fresh
    line=$(grep "^$hi " "$st" 2>/dev/null)
    [ -n "$line" ] || return 0
    age=$(( $(date +%s) - $(stat -c %Y "$st" 2>/dev/null || echo 0) ))
    [ "$age" -le 15 ] || return 0
    echo "$line"
}

case "$1" in
start)
    echo "external host $ARPA_NAME ($ARPA_HOSTOCT octal) on IMP $ARPA_IMP, interface $hi"
    echo "not started here: it is a real machine at ${ARPA_IMPHOST}; watching its host-ready line"
    last=""
    trap 'echo "monitor stopped; the host itself is untouched"; exit 0' INT TERM HUP
    while :; do
        line=$(read_hi)
        case "$line" in
            "")         now="no status" ;;
            *"ready 1"*) now="host ready" ;;
            *)          now="attached, host not ready" ;;
        esac
        if [ "$now" != "$last" ]; then
            if [ -n "$line" ]; then
                echo "$(date +%H:%M:%S) IMP $ARPA_IMP $line"
            else
                echo "$(date +%H:%M:%S) no fresh status file $st (IMP $ARPA_IMP not running?)"
            fi
            last=$now
        fi
        sleep 2
    done
    ;;
stop)
    "$ARPA" _send "$ARPA_NODE" '\003' 0
    "$ARPA" _expect "$ARPA_NODE" 'monitor stopped' 10
    ;;
status)
    line=$(read_hi)
    case "$line" in
        "")          echo "unknown - no fresh IMP $ARPA_IMP status file" ;;
        *"ready 1"*) echo "up - IMP $ARPA_IMP $hi reports host ready" ;;
        *)           echo "starting - IMP $ARPA_IMP $hi attached, host not ready" ;;
    esac
    ;;
installed) exit 0 ;;
install) echo "external host: nothing to install here"; exit 0 ;;
tty) exit 3 ;;
build) exit 3 ;;
*) exit 3 ;;
esac
