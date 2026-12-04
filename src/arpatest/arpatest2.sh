#!/bin/sh
# arpatest2 — two replica IMPs over one LAN (arpanet-zoo machine mode).
#
# This machine is the MASTER: arpa and the page run here, and its front panel is
# IMP 2. The other Pi is the SERVANT, with IMP 3's front panel. The first run
# asks for the servant's name.local and IPv4 address and stores them in the
# gitignored network-arpatest2.local.json overlay; later runs reuse it.
#
#   ./arpatest2.sh start       build, deploy the servant, bring both IMPs up, page
#   ./arpatest2.sh configure   ask again (addresses or machine name changed)
#   ./arpatest2.sh up|down|status|test|web|talk|deploy|probe|machines|arpa ...
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
LOCAL=$HERE/network-arpatest2.local.json
die() { printf 'arpatest2: %s\n' "$1" >&2; exit 1; }

valid_ipv4() {
    case "$1" in
        *[!0-9.]*|.*|*.) return 1 ;;
    esac
    printf '%s\n' "$1" | awk -F. 'NF == 4 { for (i = 1; i <= 4; i++)
        if ($i < 0 || $i > 255) exit 1; exit 0 } { exit 1 }'
}

configure() {
    printf 'arpatest2: this machine is the MASTER (control + front panel).\n'
    printf '  servant machine name (.local): '
    read -r sname || die 'no input'
    printf '  servant IPv4 address: '
    read -r sip || die 'no input'
    [ -n "$sname" ] || die 'the servant name is required'
    valid_ipv4 "$sip" || die "not an IPv4 address: $sip"
    case "$sname" in
        *.*) sshname=$sname ;;
        *)   sshname=$sname.local ;;
    esac
    label=${sname%%.*}                    # bbn.local -> bbn
    mlabel=$(hostname)                    # imp
    mip=$(ip -4 route get "$sip" 2>/dev/null |
          awk '{for (i = 1; i <= NF; i++) if ($i == "src") { print $(i + 1); exit }}')
    [ -n "$mip" ] || mip=$(hostname -I | awk '{print $1}')
    [ -n "$mip" ] || die 'cannot determine this machine IPv4 address'
    cat > "$LOCAL" <<EOF
{
  "machines": {
    "master": {"control": true, "address": "$mip"},
    "servant": {"ssh": "$sshname", "address": "$sip",
                "repo": "/opt/imp/src/arpatest",
                "runtime": "/opt/imp/src/arpatest/run-arpatest2"}
  },
  "imps": [
    {"number": 2, "site": "$mlabel"},
    {"number": 3, "site": "$label"}
  ]
}
EOF
    printf '  master %s (%s), servant label %s\n' "$mip" "$mlabel" "$label"
    printf '  wrote %s\n' "$LOCAL"
}

servant_ssh() {
    python3 -c 'import json, sys
d = json.load(open(sys.argv[1]))
print(d["machines"]["servant"]["ssh"])' "$LOCAL"
}

servant_field() {
    python3 -c 'import json, sys
print(json.load(open(sys.argv[1]))["machines"]["servant"].get(sys.argv[2]) or "")' \
        "$LOCAL" "$1"
}

talk() {
    from=${1:-}; to=${2:-}
    [ -n "$from" ] && [ -n "$to" ] ||
        die "usage: ./arpatest2.sh talk FROM TO   (e.g. talk host-2 host-3)"
    info=$(ARPA_SETUP=arpatest2 "$HERE/arpatest.sh" arpa list --json 2>/dev/null |
           python3 -c 'import json, sys
d = json.load(sys.stdin)
by = {h["id"]: h for h in d.get("hosts", [])}
frm = by.get(sys.argv[1])
to = by.get(sys.argv[2])
if not frm or not to:
    sys.exit(1)
print(frm["machine"], frm["id"], to["address"]["number"])' "$from" "$to") ||
        die "no such hosts: $from -> $to"
    set -- $info
    src_machine=$1; src_id=$2; dst=$3
    case "$src_machine" in
        master)
            ARPA_SETUP=arpatest2 exec "$HERE/arpatest.sh" talk "$from" "$to" ;;
        servant)
            name=$(servant_ssh) || die "no servant in $LOCAL"
            repo=$(servant_field repo); run=$(servant_field runtime)
            exec ssh -t "pi@$name" "cd $repo && NCP=$run/nodes/$src_id/ncp.sock $run/ext/linux-ncp/apps/ncp-telnet -bc $dst" ;;
        *)
            die "cannot tell where $from runs" ;;
    esac
}

role() {
    python3 -c 'import json, socket, sys
d = json.load(open(sys.argv[1]))
labels = {i["number"]: (i.get("site") or "").lower() for i in d.get("imps", [])}
host = socket.gethostname().split(".")[0].lower()
if labels.get(2) == host:
    print("master")
elif labels.get(3) == host:
    print("servant")
else:
    import subprocess
    ips = set(subprocess.run(["hostname", "-I"], capture_output=True,
                             text=True).stdout.split())
    if d["machines"]["master"].get("address") in ips:
        print("master")
    elif d["machines"]["servant"].get("address") in ips:
        print("servant")
    else:
        print("unknown")' "$LOCAL"
}

refuse_servant() {
    mip=$(python3 -c 'import json, sys
print(json.load(open(sys.argv[1]))["machines"]["master"]["address"])' "$LOCAL")
    printf 'arpatest2: this machine is the SERVANT (the other replica).\n'
    printf '  arpa and the page run on the MASTER: %s\n' "$mip"
    printf '  start the page there:  cd /opt/imp/src/arpatest && ./arpatest2.sh web\n'
    printf '  then open http://%s:23000/ from any browser on the LAN.\n' "$mip"
    printf '  (to swap roles, stop the network, remove the overlay on both Pis and\n'
    printf '   configure again on the new master)\n'
    exit 2
}

check_ssh() {
    name=$(servant_ssh) || die "cannot read the servant from $LOCAL; run: ./arpatest2.sh configure"
    [ -n "$name" ] || die "no servant name in $LOCAL; run: ./arpatest2.sh configure"
    ssh -o BatchMode=yes -o ConnectTimeout=8 "pi@$name" true 2>/dev/null && return 0
    printf 'arpatest2: no passwordless ssh to %s yet; installing the key once.\n' "$name"
    [ -f "$HOME/.ssh/id_ed25519" ] ||
        ssh-keygen -t ed25519 -N "" -f "$HOME/.ssh/id_ed25519" >/dev/null ||
        die 'ssh-keygen failed'
    ssh-copy-id -i "$HOME/.ssh/id_ed25519.pub" "pi@$name" ||
        die "ssh-copy-id failed; put $HOME/.ssh/id_ed25519.pub in pi@$name:~/.ssh/authorized_keys"
    ssh -o BatchMode=yes -o ConnectTimeout=8 "pi@$name" true 2>/dev/null ||
        die "still no passwordless ssh to $name"
}

[ $# -eq 0 ] && set -- start
if [ -f "$LOCAL" ]; then
    case "$(role)" in
        master)  ;;
        servant) refuse_servant ;;
        *)       die "this machine is neither the master nor the servant in $LOCAL; run: ./arpatest2.sh configure" ;;
    esac
fi
if [ "$1" = configure ]; then configure; exit 0; fi
[ -f "$LOCAL" ] || configure
check_ssh

case "$1" in
    start)
        ARPA_SETUP=arpatest2 "$HERE/arpatest.sh" build || exit 1
        ARPA_SETUP=arpatest2 "$HERE/arpatest.sh" deploy servant || exit 1
        ARPA_SETUP=arpatest2 "$HERE/arpatest.sh" up all || exit 1
        exec env ARPA_SETUP=arpatest2 "$HERE/arpatest.sh" web ;;
    talk)
        shift; talk "$@" ;;
    *)
        exec env ARPA_SETUP=arpatest2 "$HERE/arpatest.sh" "$@" ;;
esac
