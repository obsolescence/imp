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

    ./arpatest.sh down          # the same as: python3 arpa down --force all

`--force` sends SIGTERM. The gentler path is not available here, and the reason is worth knowing: `arpa down`
asks each simulator for its `sim>` prompt with its WRU character (Ctrl-E) and then types `q`. Our nodes run
through `panel-node.sh`, which keeps the simulator as a *child* of a small shell rather than replacing it —
that shell is what makes `arpa` believe a node is alive, because a binary carrying `cap_sys_nice` cannot have
its `/proc` entry read back. A process that is not the terminal's owner never initialises the console, so the
WRU character is echoed and never read, no prompt appears, and `arpa` falls back to SIGTERM.

Two consequences, both liveable and both worth stating: the page's CONSOLE view on an IMP node shows nothing
useful, and Ctrl-E at an IMP's console does nothing. Ctrl-\ is not a clean quit either — it is SIGQUIT, which
kills the simulator (exit code 131) rather than asking it to leave. The fix, if it is ever wanted, is three
lines in `arpa`'s `proc_alive()`: when `/proc/<pid>/cwd` cannot be read, accept the pid instead of calling the
node dead, and then `panel-node.sh` can `exec` the simulator again.

## A second setup on the same machine

Copy the directory to `src/<name>/` — the two relative links to `bin/imp` and
`linux-ncp` are fixed at that depth — and give it a wide `portoffset` in its
network.json. Wide means thousands: the port scheme packs IMP and line into the
digits (line 2-3 is 11102↔11103, a host interface 20102↔21102), so an offset of
100 collides with the first network and one of its lines comes up dead. 5000 was
clean: both networks ran at once, both carried sessions, and only one of them
owned the front panel — the other logs `front panel not started (busy)` and runs
headless, which is the correct behaviour of the shared `/tmp/imp-panel.lock`.

## Limits, stated plainly

  * The modem lines are loopback sockets between processes, not cables. There are
    no modems in the box and nothing to plug in.
  * The far end of a TELNET session is a Linux NCP host running ncp-telnet, not a
    1970s mainframe. It is a real NCP connection across two real IMP hops; the host
    at the other end is a stub.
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
