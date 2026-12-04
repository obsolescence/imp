# TELNET.753 over NCP: the 800-byte wait, and the patch

Notes for the arpanet-zoo (Angelo, or his agent) — the same ITS image that runs in
the zoo's ITS cages also runs on a real PiDP-10 as MIT-AI, and the patch below has to
be on the packs either way, or `:NCPTN host` connects and then shows nothing.

## The symptom

  :NCPTN 104
  Trying... Open

and then silence: no login banner, no echo, nothing — even though the foreign host
has accepted the connection and, from its side, is talking (its log shows the
connection, and the text is being delivered to ITS).  With a TELNET that has been
patched, the same command pops the remote banner immediately.

Not to be confused with the *other* ITS/Linux TELNET problem, the one that shows
`sh: 3: : not found` and stray `}` when you type in a Linux shell: that one is the
socket-23 IAC issue on the serving side, see `its-to-linux-telnet.md` next to this
file.  Two different bugs, same-looking "TELNET is broken".

## The cause

In ITS's user TELNET (`SYSNET;TELNET` 753, and 751/752 — the source is
`PDP-10/its src/sysnet/telnet.753`), the input routine `NTIC2` reads the network with
a SIOT for a whole buffer:

      ntic2:
      ;       caile j,4*ntibfl          ; more came than can take now?  (COMMENTED OUT)
      ; Always try for max, don't hang.
               movei j,4*ntibfl          ; = 800 bytes
               movem j,ntictr            ; save input counter
               ...
               syscal SIOT,[%clbit,,10   ; Set "don't-hang" bit
      ...

The line that limited the count `j` to the bytes actually available (from `WHYINT`)
was commented out — "always try for max, don't hang" — and the code relies on the
"don't-hang" control bit 10 to get a short read.

  - ITS's TCP input honours bit 10, so over TCP this is fine.
  - The NCP does not: `NETI` in `SYSTEM;NCP` is called byte by byte by the system's
    SIOT loop and hangs until a byte comes, so the SIOT does not return until all
    800 bytes have arrived.

The network side is fine: the foreign host's text reaches ITS and is taken out of the
NCP's buffer (allocations returned), into TELNET's buffer — TELNET just never gets to
print it.  That is why the connection "works" and the session looks dead.

## The fix

Restore the limit for NCP.  Source form: `patches/its-telnet-ncp.patch` in the zoo:
under `skipn tcpp` take no more than `j` (what `WHYINT` said is there), else keep the
"always try for max" 800.

The cage applies the same change as a *binary* patch to `SYS;TS TELNET`, which needs
no assembler and works on the packs as distributed.  It uses the DDT patch area `PAT`
and keeps the change in four words:

      NTIC2:   JRST PAT                 (was  MOVEI J,1440)
      PAT:     CAILE J,1440
      PAT+1:   MOVEI J,1440
      PAT+2:   JRST NTIC2+1

i.e. at `NTIC2` jump to the patch area; there clamp `J` to 1440 octal (800 decimal)
and continue at `NTIC2+1`.  The binary form clamps in TCP mode too — harmless, it
only caps one SIOT read at 800 bytes.

Applied to `SYS;TS TELNET`.  `:NCPTN`, `:TN` and TELNET itself are links to that file;
the same program is also the system's TELNET server, so this one file covers both
directions.

## Where the zoo already does this

`cages/its/cage.py`, `patch_telnet()`: during `arpa install`, on a *private* boot of
the freshly copied packs (no IMP, no terminal lines — `PtyConsole`, `do_file(...,
net=False)`), it waits for `IN OPERATION`, calls DDT, logs in, `:JOB TPATCH`,
`:LOAD SYS;TS TELNET`, examines the four locations, deposits if needed, `:PDUMP
SYS;TS TELNET`, and shuts the machine down again.  It is idempotent:

  - all four words already as wanted   -> "patched already", no write;
  - `NTIC2` = `MOVEI J,1440` and `PAT..PAT+2` = 0   -> deposit, verify, pdump;
  - anything else (a different TELNET version)      -> left alone, reported.

`"settings": {"its": {"patch_telnet": false}}` skips it.

So ITS nodes installed by the zoo are fine.  The gap is packs that leave the zoo:
`obsolescence/arpanet mini/host134` (the MIT-AI image), and anything that boots those
packs directly — a PiDP-10 `systems/mit-ai`, a hand-built ITS.  Those ship unpatched
and every new owner hits the silence above.  Either ship patched packs, or patch at
first boot (the PiDP-10's `systems/mit-ai/setup.sh` does exactly the dialogue below).

## Checking a pack set

Boot it, on its console (CTY):

      CTRL-Z
      :LOGIN ARPA
      :JOB TPATCH
      :LOAD SYS;TS TELNET
      NTIC2/                  ->  JRST PAT        = patched
                                  MOVEI J,1440    = not patched

(Diagnostic DDT: type the location and `/`, no CR, then the value and CR.  `:KILL`
ends the job when you are done; `:LOGOUT` logs the console out.)

## Applying it by hand (DDT)

      :JOB TPATCH
      :LOAD SYS;TS TELNET
      PAT/CAILE J,1440
      PAT+1/MOVEI J,1440
      PAT+2/JRST NTIC2+1
      NTIC2/JRST PAT
      :PDUMP SYS;TS TELNET

and check afterwards with `NTIC2/` (must answer `JRST PAT`).

Pitfalls, in the order they bite:

  1. `:LOAD` first, always.  Depositing into a job that has not loaded the file and
     then `:PDUMP`-ing would write a corrupt `SYS;TS TELNET` over the good one.
  2. Verify all four words before `:PDUMP`; a typo in `PAT+2` sends `NTIC2+1` into
     the weeds.
  3. `PAT`, `PAT+1`, `PAT+2` must be zero before you start (they are the spare patch
     area).  If they are not, this is not the TELNET.753 this patch is for — leave it
     alone and say so.
  4. The patch is idempotent; running the check again is the cheapest test.
  5. `:PDUMP` is the write.  Until it returns, nothing is on disk.

## On the PiDP-10

`systems/mit-ai/setup.sh` in the pidp10 `arpanet` branch carries the same dialogue
(expect on the console, port 1025, on a boot of `boot.pi`) and leaves the machine
stopped again afterwards.  The packs come from the same `obsolescence/arpanet
mini/host134` distribution, so they are unpatched until that script has run once.
