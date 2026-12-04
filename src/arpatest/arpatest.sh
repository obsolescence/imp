#!/bin/sh
# arpatest — the four-IMP network this kit ships, on top of arpanet-zoo.
#
#   ./arpatest.sh build    create the two links arpanet-zoo expects, run arpa gen
#   ./arpatest.sh start    build, bring the network up, serve the page
#   ./arpatest.sh up       bring the network up (IMPs first, then the hosts)
#   ./arpatest.sh down     halt the hosts properly, then the IMPs
#   ./arpatest.sh status   what is up, what each node is doing
#   ./arpatest.sh talk FROM TO   a TELNET session from one host to another
#   ./arpatest.sh test     the PASS/FAIL network test
#   ./arpatest.sh web      only the page
#   ./arpatest.sh stop     synonym for down
#
# Nothing here builds anything: /opt/imp/install.sh compiles the simulator and
# linux-ncp. This script only puts links where arpanet-zoo looks for them.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)          # /opt/imp
ARPA="python3 $HERE/arpa"

die() { printf 'arpatest: %s\n' "$1" >&2; exit 1; }

# One codebase, several setups. ARPA_SETUP picks the description and runtime:
#   arpatest   network.json + run/              (the kit's default, unchanged)
#   <name>     network-<name>.json + run-<name>/
# A <name> setup may add a gitignored network-<name>.local.json overlay holding
# this machine's addresses and labels; arpa merges it over the base description.
SETUP=${ARPA_SETUP:-arpatest}
case "$SETUP" in
    arpatest)
        NETWORK=$HERE/network.json
        OVERLAY=$HERE/network.local.json
        RUN=$HERE/run ;;
    *)
        NETWORK=$HERE/network-$SETUP.json
        OVERLAY=$HERE/network-$SETUP.local.json
        RUN=$HERE/run-$SETUP ;;
esac
[ -f "$NETWORK" ] || die "no description $NETWORK"
if [ -f "$OVERLAY" ]; then
    ARPA_NETWORK="$NETWORK:$OVERLAY"; export ARPA_NETWORK
elif [ "$SETUP" = arpatest ]; then
    unset ARPA_NETWORK              # the zoo's own network.json + network.local.json
else
    ARPA_NETWORK="$NETWORK"; export ARPA_NETWORK
fi
ARPA_RUN=$RUN; export ARPA_RUN

build() {
    [ -x "$ROOT/bin/imp" ] || die "no simulator: run $ROOT/install.sh first"
    for p in src/ncpd apps/ncp-telnet apps/ncp-ftp apps/ncp-mailsrv; do
        [ -x "$ROOT/src/linux-ncp/$p" ] || die "linux-ncp is not built ($p missing): run $ROOT/install.sh"
    done
    command -v python3 >/dev/null 2>&1 || die "python3 is missing"
    command -v tmux    >/dev/null 2>&1 || die "tmux is missing"

    mkdir -p "$RUN/ext/open-simh/BIN"
    chmod +x "$HERE/panel-node.sh"
    ln -sfn ../../../../panel-node.sh        "$RUN/ext/open-simh/BIN/h316"
    ln -sfn ../../../linux-ncp               "$RUN/ext/linux-ncp"

    echo "links:"
    ls -l "$RUN/ext/open-simh/BIN/h316" "$RUN/ext/linux-ncp" | sed 's/^/  /'
    echo "generating the IMP configurations and host tables:"
    $ARPA gen || exit 1
    echo
    echo "ready.  ./arpatest.sh start   then open the page it prints"
}

# A TELNET session between two hosts of the network, sourced from the one you
# name.  `arpa telnet TO` cannot do this: it always starts the client on the
# first Linux host in network.json.  This runs the same program (ncp-telnet)
# against the chosen host's ncpd socket instead, which is the only difference.
talk() {
    from=$1; to=$2
    [ -n "$from" ] && [ -n "$to" ] ||
        die "usage: ./arpatest.sh talk FROM TO   (e.g. talk host-2 host-4)"
    sock="$RUN/nodes/$(echo "$from" | tr 'A-Z' 'a-z')/ncp.sock"
    [ -S "$sock" ] || die "$from is not up, or is not a Linux host (no $sock)"
    name=$(echo "$to" | tr 'a-z' 'A-Z')
    oct=$(awk -F, -v n="$name" '$2 == n { print $1 }' "$RUN/gen/hosts-tenex.txt")
    [ -n "$oct" ] || die "no host $to in this network (./arpatest.sh status)"
    dec=$((0$oct))                       # the table is octal, ncp-telnet wants decimal
    echo "TELNET from $from to $to (address 0$oct = $dec)" >&2
    NCP="$sock" exec "$ROOT/bin/ncp-telnet" -bc "$dec"
}

case "${1:-start}" in
    talk)   shift; talk "$@" ;;
    # the zoo's own verb: it starts the client on the first Linux host and gives
    # it -o for a target marked old_telnet (MIT-AI over NCP needs socket 1)
    telnet) shift; exec $ARPA telnet "$@" ;;
    build)  build ;;
    start)  build && $ARPA up all && exec $ARPA web --bind 0.0.0.0 ;;
    up)     exec $ARPA up all ;;
    # --force sends SIGTERM instead of asking the simulator for its prompt: the
    # IMPs keep no state (no disks, the program is loaded at every start), so
    # there is nothing to lose, and it always works.
    down|stop) exec $ARPA down --force all ;;
    status) exec $ARPA status ;;
    test)   exec $ARPA test ;;
    web)    exec $ARPA web --bind 0.0.0.0 ;;
    deploy) shift; exec $ARPA deploy "$@" ;;
    probe)  shift; exec $ARPA probe "$@" ;;
    machines) exec $ARPA machines ;;
    arpa)   shift; exec $ARPA "$@" ;;
    *)      sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//' ; exit 2 ;;
esac
