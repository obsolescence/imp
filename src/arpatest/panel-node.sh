#!/bin/sh
# arpatest: which IMPs drive a front panel is data, not a number in this script.
#
# arpanet-zoo looks for a simulator at run/ext/open-simh/BIN/h316 and runs it
# once per IMP node. arpa sets ARPA_IMP in every IMP node's environment; the
# description's settings.imp.panels (exported as ARPA_PANEL_IMPS by the imp
# cage) lists the IMP numbers whose panel is real on this machine. With ARPA_IMP
# unset (running this by hand) it is simply the simulator with its panel on,
# which is what a single machine wants.
#
# The simulator runs as this script's process (exec), so it owns the pane's
# terminal. That is what initialises its console: the WRU character that brings
# back the sim> prompt, DDT, and the page's CONSOLE. A binary carrying the
# real-time capability (cap_sys_nice) runs undumpable, so arpa cannot read
# /proc/<pid>/cwd to judge the node alive; lib/arpazoo.py proc_alive() accepts
# pid-alive when that read is denied, which is what keeps status honest.
self=$(readlink -f "$0")
here=$(cd "$(dirname "$self")" && pwd)
bin="$here/../../bin/imp"          # linked there by /opt/imp/install.sh

case "${ARPA_IMP:-}" in
  "")
      ;;                                # manual run: the panel is on
  *)
      case " ${ARPA_PANEL_IMPS:-} " in
        *" $ARPA_IMP "*)
            ;;                          # this IMP has a real panel here
        *)
            echo "arpatest: IMP $ARPA_IMP headless (panel list: ${ARPA_PANEL_IMPS:-none})" >&2
            IMP_PANEL=0
            export IMP_PANEL ;;
      esac ;;
esac

exec "$bin" "$@"
