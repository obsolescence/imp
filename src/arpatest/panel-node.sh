#!/bin/sh
# arpatest: the replica's node drives the panel, the other three run headless.
#
# arpanet-zoo looks for a simulator at run/ext/open-simh/BIN/h316 and runs it
# once per IMP node. arpa sets ARPA_IMP in every IMP node's environment, so the
# node number is the only thing that decides whether the GPIO belongs to this
# instance. With ARPA_IMP unset (running this by hand) it is simply the
# simulator with its panel on, which is what a single machine wants.
#
# The simulator runs as a CHILD of this script, not as the script's exec. Why:
# arpa decides whether a node is alive from the process id it recorded *and*
# that process's working directory, read back through /proc. A binary carrying
# the real-time capability (cap_sys_nice) runs with its memory marked
# undumpable, and then no other process may read its /proc entry - so the
# simulator would report as dead for ever. This shell has no capabilities, so its
# /proc entry is readable; arpa sees the node alive, and arpa's console and WRU
# still reach the simulator, which shares the pane's terminal.
self=$(readlink -f "$0")
here=$(cd "$(dirname "$self")" && pwd)
bin="$here/../../bin/imp"          # linked there by /opt/imp/install.sh

case "${ARPA_IMP:-2}" in
  2)  ;;
  *)  echo "arpatest: IMP $ARPA_IMP headless (the panel belongs to IMP 2)" >&2
      IMP_PANEL=0
      export IMP_PANEL ;;
esac

# The `<&0` matters: a non-interactive shell gives a background job /dev/null as
# its standard input, and then the simulator can never see its console keys - not
# the WRU character that brings back the sim> prompt, not the console commands a
# visitor types at DDT. Re-stating fd 0 explicitly keeps the pane's terminal.
"$bin" "$@" <&0 &
child=$!
trap 'kill $child 2>/dev/null' TERM INT HUP
wait "$child"
status=$?
wait "$child" 2>/dev/null            # reap it if the trap interrupted us
exit "$status"
