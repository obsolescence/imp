#!/bin/sh
# The Linux host's processes, run by the linux cage in the node's window:
# linux-ncp's ncpd (in the background, its log ncpd.log), the mail server for
# TENEX's SNDMSG and a TELNET server (both in the background; mail in
# mail/USER, telnet in telnet.log).  Control-C ends the mail server; ncpd and
# the TELNET server are then stopped too.  Environment: arpa's node environment
# (ARPA_IMPPORT, ARPA_HOSTPORT) and LINUXNCP (the linux-ncp tree).
cd "$ARPA_NODEDIR" || exit 1
rm -f ncp.sock client.*
mkdir -p mail
# arpatest: a usable shell for TELNET visitors (the pane's environment does not
# always carry a PATH, and a shell that cannot find echo is a poor welcome).
PATH=${PATH:-/usr/local/bin:/usr/bin:/bin}
export PATH
NCP=$PWD/ncp.sock; export NCP
"$LINUXNCP/src/ncpd" "${ARPA_IMPHOST:-127.0.0.1}" "$ARPA_IMPPORT" "$ARPA_HOSTPORT" 2>> ncpd.log &
N=$!
trap 'kill $N 2>/dev/null; wait $N; echo "ncpd stopped"; exit 0' INT TERM HUP
i=0; while [ ! -S ncp.sock ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
echo "ncpd (pid $N): IMP $ARPA_IMP at UDP $ARPA_IMPPORT, here $ARPA_HOSTPORT; log $PWD/ncpd.log"
"$LINUXNCP/apps/ncp-mailsrv" -d "$PWD/mail" &
M=$!
# arpatest's change to this cage: a TELNET server, so that `arpa telnet HOST-n`
# and the page's TELNET button land in a shell on this host instead of being
# refused. Each connection gets its own shell, and ncp-telnet -bs serves ONE
# session and then exits - so keep one waiting at all times. Without this the
# second person to press TELNET finds nobody listening and is told "Open
# refused", which looks exactly like a broken network.
(
    while :; do
        "$LINUXNCP/apps/ncp-telnet" -bs >> telnet.log 2>&1
        sleep 0.2
    done
) &
T=$!
trap 'kill $T $M $N 2>/dev/null; wait $T $M $N 2>/dev/null; echo "ncpd, mail and telnet servers stopped"; exit 0' INT TERM HUP
echo "ncp-telnet server (pid $T) listening; log $PWD/telnet.log"
wait $M
kill $T $N 2>/dev/null; wait $T $N 2>/dev/null
echo "mail server ended; ncpd and telnet server stopped"
