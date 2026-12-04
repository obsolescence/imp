# ITS -> Linux TELNET: two sockets, two protocols

For Angelo, from the PiDP-10/MIT-AI work, 2026-12-04.

## The symptom

From an ITS, `:NCPTN 104` (host 104 = the Linux host on IMP 4) connects and logs
in — "Welcome to Unix.", a shell prompt — but the shell behaves strangely:

    $ }                        <- a stray glyph before the first prompt
    sh: 1: }: not found
    $ stty -a
    sh: 3: stty: not found     <- the command exists
    $ echo hi
    sh: 5: : not found         <- an empty command name

Some commands work, some lose their first character, and ^C does nothing.

## The cause

Socket 27 octal (23 decimal) is the **new** TELNET port; socket 1 is the old
1969 one. ITS's user TELNET (SYS;TS TELNET, version 753) does what the port
says: on socket 23 it negotiates with IAC option bytes, on socket 1 it uses the
old 0200-0242 option bytes.

We served socket 23 with `-o`, the old-protocol handler. That handler passes
unrecognised bytes through to the shell, so the IAC negotiation went into the
shell's stdin as data. strace on the server, the write to the pty:

    write(6, "\377\375\377\375\377\374\377: not found\r\n", 20)

The shell's first command word was FF FD FF FD FF FC FF — IAC DO ECHO, IAC DO
SUPPRESS-GO-AHEAD, IAC WONT ... In a terminal those bytes are invisible, which
is why the command name looked empty and why the first line of the session
carried the "}" glyph.

## The fix (cages/linux/run.sh)

For a host that an ITS dials, serve each socket with its own protocol:

    SERVERS="23:-n 1:-o"

`-n` is new TELNET (IAC-aware), `-o` is old TELNET, `-b` binary as before.
Verified afterwards: `echo`, `/usr/bin/stty -a` and `od -c` all see clean bytes,
no stray glyph, and `/bin/sleep 30` followed by ^C returns to the prompt.
`:NCPTN 1,HOST` (socket 1, old protocol) still works as a fallback, but its
handler drops control bytes 1-6, 16-037 and 127, so ^C, ^D, ^U and backspace
never reach the shell; it is a stopgap, not a terminal.

## Notes for arpanet-zoo

- README.md says "ITS dials socket 23 ... so the Linux host's server must speak
  old-style there". That is inverted: 23 is the IAC port, 1 is the old port.
  It is part of why the zoo's ITS-to-Linux direction has no working session.
- patches/its-telnet-ncp.patch is right and necessary: it fixes the client-side
  800-byte SIOT read that made `:NCPTN` print nothing at all. It does not touch
  this.
- Cosmetic and still there: each Enter arrives as CR LF and the pty's ICRNL
  turns the CR into a second newline, so there is a blank line after every
  command. Fixing it means translating the line end in the server, or running
  the shell's pty without ICRNL; not done.
