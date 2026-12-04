# arpatest — a three-IMP ARPANET, with your replica IMP at one end

Your IMP is node 2 and it has a host of its own. One transit IMP sits between it and a
far IMP, and both ends speak NCP:

    YOUR IMP (IMP 2) --- TRANSIT (IMP 3) --- SANDBOX (IMP 4)
       HOST-2                                    HOST-4

Only IMP 2 has real hardware: its front panel is yours, and the lamp that goes out as
its modem line comes up is the IMP telling you the network is alive. HOST-2 is the
Linux NCP host running on this same machine, so the computer you are sitting at is a
host of the ARPANET, reached through your own IMP. IMP 3 carries no host: it exists to
be the hop in the middle.

## Before the first run

    /opt/imp/install.sh          # builds the simulator, linux-ncp, the testers

## Run it

    ./arpatest.sh start          # builds nothing: links, arpa gen, up, and the page

It prints a URL like `http://<this machine>:18000/`. Open it from a laptop on the
same network.

    ./arpatest.sh status         # what is up
    ./arpatest.sh test           # PASS/FAIL network test, also a button on the page
    ./arpatest.sh down           # halt hosts, then IMPs

## The demo: your IMP used in both directions

Two sessions, one each way, and both of them cross your IMP:

    ./arpatest.sh talk host-2 host-4      # from the host on your IMP to the far end
    ./arpatest.sh talk host-4 host-2      # and back the other way

`talk FROM TO` is `ncp-telnet` started against the FROM host's ncpd socket. That is the
only difference from `arpa telnet TO`, which always starts the client on the first Linux
host in network.json - so the page's TELNET button always calls *from HOST-2*, and it is
`talk` that lets you call from the other end. The address is printed in octal as the
network numbers it (`0104`), with the decimal form the program wants (`68`).

## What to watch

  * your panel: the IMP status lamps step as the modem line comes up (177400 ->
    077400, one lamp out). Your IMP has one line, so one lamp.
  * the page: the chain, the line in the up colour, and node 2's IMP panel with its
    host and modem counters ticking.
  * the message counters behind a session: eight messages leave HOST-2, cross IMP 2's
    line, IMP 3 in the middle and IMP 4's line, and arrive as eleven messages at
    HOST-4 - and the same path carrying the answers back. Every one of them crosses
    your IMP.

## Stopping it

    ./arpatest.sh down          # arpa down --force all

`down` sends SIGTERM, which always works: the IMPs keep no state. The orderly path
works too, and is worth trying first:

    python3 arpa down all

`panel-node.sh` now execs the simulator, so it owns its terminal: arpa can ask it for
the `sim>` prompt with its WRU character (Ctrl-E) and then type `q`. (Ctrl-E means
"return to the sim> prompt"; `q` at that prompt leaves.) A simulator that is already
parked at the prompt has no fresh prompt to produce, so a second WRU will not stop it -
type `q` at that console, or use `down --force`.

## One codebase, more setups

`ARPA_SETUP` names the setup. `arpatest` (the default) is `network.json` + `run/`;
any other name is `network-<name>.json` + `run-<name>/`, plus an optional, gitignored
`network-<name>.local.json` overlay for that machine's addresses and labels.

    ARPA_SETUP=arpatest2 ./arpatest.sh build
    ARPA_SETUP=arpatest2 ./arpatest.sh up

Use a wide `portoffset` (thousands, not hundreds): the port scheme packs IMP and line
into the digits (line 2-3 is 11102<->11103, a host interface 20102<->21102), so +100
collides with the default network while +5000 was clean.

Which IMPs drive a front panel is data, not a script constant:
`settings.imp.panels` in the description lists them (arpatest: `[2]`; arpatest2:
`[2, 3]`). The imp cage exports the list; `panel-node.sh` enables the panel only for
those IMP numbers, and the shared `/tmp/imp-panel.lock` still arbitrates when two
setups run on one machine.

## Two replicas on two machines: arpatest2

Two IMP replicas, one modem line over the LAN, one host on each side. The machine the
script is started on is the **master**: arpa, the page, and IMP 2's panel. The other
Pi is the **servant**: IMP 3's panel. First start:

    cd /opt/imp/src/arpatest
    ./arpatest2.sh start

It asks for the servant's `name.local` and IPv4 address, detects this machine's
address, writes `network-arpatest2.local.json` (gitignored), installs the ssh key
with `ssh-copy-id` once, builds, deploys the shared tree to the servant, brings both
IMPs and one host on each side up, and serves the page at `http://<master>:23000/`.
Later starts reuse the answers; `./arpatest2.sh configure` asks again.

    ./arpatest2.sh status | test | down | web
    ./arpatest2.sh talk host-2 host-3    # from the master's host
    ./arpatest2.sh talk host-3 host-2    # from the servant's host

Both panels step 177400 -> 077400 as their line comes up. The two IMPs' `mi1` counters
track each other, and `hi2` moves on both ends for a session, which is the proof it
crossed the line between them.

The page belongs on the master: arpa has one control, and a second one on the servant
inverts the picture (it looks for IMP 2 locally and calls its own machine the servant).
`arpatest2.sh` refuses to run there and prints the master's address and page URL. To
swap roles, stop the network, remove the overlay on both Pis, and configure on the new
master.

## Limits, stated plainly

  * The modem lines are UDP sockets between processes, not cables. In arpatest they
    are loopback sockets on one machine; in arpatest2 one line crosses the LAN between
    the two Pis. There are no modems in the box and nothing to plug in.
  * The far end of a TELNET session is a Linux NCP host running ncp-telnet, not a
    1970s mainframe. It is a real NCP connection across real IMP hops; the host at
    the other end is a stub.
  * One TELNET session per host at a time: ncp-telnet -bs serves a single session,
    and the next one is picked up a fraction of a second after the previous ends.
    A second caller arriving during a session is told "Open refused" - that is the
    destination having no listener, not a broken path.
  * The page has no password. It binds 0.0.0.0 so your laptop can reach it; anyone
    who can reach the port can see and type on the consoles.
  * A TELNET session ends at a shell belonging to the user who started the network —
    on this machine, that is you, with your own files. That is what makes the demo
    worth doing, and it is also why this must stay on a network you trust: a guest
    wifi with access to this port is access to your home directory.
  * arpatest2's line is only as good as the network between the Pis. WiFi latency and
    jitter can cost line words; if a line flaps, wire the two machines and re-run
    `./arpatest2.sh probe servant`.
