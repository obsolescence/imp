"""arpa test: the network test of the merged net, PASS/FAIL lines.

Needs the active nodes up (arpa up all).  Each check talks to the systems the
way a user would: TELNET and FTP from the Linux NCP host (ncp-telnet and
ncp-ftp under a pseudo-terminal), terminal lines of the hosts (telnet to the
simulators' terminal ports), ELF's console.  Transcripts go to
run/test/NAME.txt.

  arpa test            all checks
  arpa test NAME...    only these (status, linux-telnet-bbn-tenex, ...: arpa test --list)
"""
import os
import pty
import re
import select
import socket
import subprocess
import sys
import time

import arpazoo as Z

TELNET_NEG = re.compile(rb'\xff[\xfb-\xfe].|\xff[\xf0-\xfa]')


class Session:
    """Common expect logic; subclasses provide _read and _write."""
    delay = 0.08

    def __init__(self, log):
        self.buf = ''
        self.pos = 0
        self.logf = open(log, 'w')

    def pump(self, t=0.2):
        b = self._read(t)
        if b:
            s = TELNET_NEG.sub(b'', b).decode('latin-1').replace('\0', '').replace('\177', '')
            self.buf += s
            self.logf.write(s.replace('\r', ''))
            self.logf.flush()
        return b

    def expect(self, pattern, timeout=30, flags=re.I):
        rx = re.compile(pattern, flags)
        end = time.time() + timeout
        while True:
            m = rx.search(self.buf, self.pos)
            if m:
                self.pos = m.end()
                return m
            if time.time() > end:
                self.logf.write('\n[arpa test: no %r after %d s]\n' % (pattern, timeout))
                return None
            if self.pump(0.3) is None:
                m = rx.search(self.buf, self.pos)
                if m:
                    self.pos = m.end()
                    return m
                self.logf.write('\n[arpa test: connection closed waiting for %r]\n' % pattern)
                return None

    def send(self, text, delay=None):
        d = self.delay if delay is None else delay
        b = text.encode('latin-1') if isinstance(text, str) else text
        for c in b:
            self._write(bytes([c]))
            time.sleep(d)
            self.pump(0)

    def settle(self, secs=1.5):
        end = time.time() + secs
        while time.time() < end:
            self.pump(0.2)
        self.pos = len(self.buf)


class Pty(Session):
    def __init__(self, argv, env, log):
        super().__init__(log)
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execve(argv[0], argv, env)

    def _read(self, t):
        r, _, _ = select.select([self.fd], [], [], t)
        if not r:
            return b''
        try:
            b = os.read(self.fd, 4096)
        except OSError:
            return None
        return b if b else None

    def _write(self, b):
        try:
            os.write(self.fd, b)
        except OSError:
            pass                # the program has ended (the connection closed)

    def close(self):
        try:
            os.kill(self.pid, 15)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except OSError:
            pass
        self.logf.close()


class Tcp(Session):
    def __init__(self, port, log):
        super().__init__(log)
        self.s = socket.create_connection(("127.0.0.1", port), timeout=10)

    def _read(self, t):
        r, _, _ = select.select([self.s], [], [], t)
        if not r:
            return b''
        b = self.s.recv(4096)
        return b if b else None

    def _write(self, b):
        self.s.sendall(b)

    def close(self):
        self.s.close()
        self.logf.close()


class ConsoleSession(Session):
    """A node's simulator console (tmux window), as a session."""
    delay = 0.15

    def __init__(self, net, node, log):
        super().__init__(log)
        self.con = Z.Console(net, node)
        self.off = self.con.mark()

    def _read(self, t):
        time.sleep(t)
        b = Z.readtext(self.con.raw, self.off).encode('latin-1')
        self.off += len(b)
        return b

    def _write(self, b):
        self.con.send(b, 0)

    def close(self):
        self.logf.close()


# ---------------------------------------------------------------------------

class Test:
    def __init__(self, net, outdir):
        self.net, self.out = net, outdir
        self.results = []
        lx = [h for h in net.hosts if h.active and h.get('cage') == 'linux']
        self.linux = lx[0] if lx else None

    def log(self, name):
        return os.path.join(self.out, name + '.txt')

    def result(self, name, ok, why=''):
        self.results.append((name, ok))
        print('%s %s%s' % ('PASS' if ok else 'FAIL', name, '' if ok or not why else '  (%s)' % why), flush=True)

    def ncp(self, prog, target, log, extra=()):
        c = self.net.cage(self.linux)
        argv = c.client(self.linux, prog, target, list(extra))
        return Pty(argv, dict(os.environ, NCP=c.socket(self.linux), TERM='dumb'), log)

    # -- checks
    def t_routes(self, timeout=180):
        """Wait until the routing has converged: every running IMP of ours has
        a route to every other active IMP (their routing tables, from the
        status files: cages/imp).  Says how long that took since the last IMP
        started."""
        imps = [i for i in self.net.imps if i.active and i.here]
        want = {i.number for i in self.net.imps if i.active}
        c = self.net.cage(imps[0]) if imps else None
        t0 = time.time()
        started = max((os.path.getmtime(Z.Proc(i).file) for i in imps if Z.Proc(i).alive()), default=t0)
        last = None
        while True:
            miss, unknown = {}, []
            for i in imps:
                if not Z.Proc(i).alive():
                    miss[i.number] = 'not running'
                    continue
                age, d, _ = c.read_status(i)
                rt = (d or {}).get('routes')
                if rt is None:
                    unknown.append(i.number)
                    continue
                m = sorted(want - set(rt))
                if m:
                    miss[i.number] = m
            last = (miss, unknown)
            if not miss:
                break
            if time.time() - t0 > timeout:
                break
            time.sleep(1)
        with open(self.log('routes'), 'w') as f:
            f.write('missing routes: %r; IMPs without a routing table in their status file: %r\n' % last)
            f.write('converged %.0f s after the last IMP started, waited %.0f s\n' % (
                time.time() - started, time.time() - t0))
        miss, unknown = last
        if unknown and not miss:
            return self.result('routes', True, '')
        self.result('routes', not miss, 'no route: ' + '; '.join('IMP %s: %s' % (k, v) for k, v in miss.items()))
        if not miss:
            waited = time.time() - t0
            print('     (routes %s)' % ('complete %.0f s after the last IMP started' % (time.time() - started)
                                     if waited > 1.5 else 'were complete when the test began'), flush=True)

    def t_status(self):
        st = Z.network_status(self.net)
        bad = []
        for s in st['imps'] + st['hosts']:
            if s['config'] != 'active' or s.get('installed') is False:
                continue
            if s['state'] != 'up':
                bad.append('%s %s' % (s['name'], s['state']))
            elif s['kind'] == 'host' and s.get('net') not in ('on', None):
                bad.append('%s net %s' % (s['name'], s['net']))
        for ln in st['lines']:
            if ln['state'] not in ('up', 'planned', 'inactive'):
                bad.append('line %d-%d %s' % (ln['imps'][0], ln['imps'][1], ln['state']))
        with open(self.log('status'), 'w') as f:
            import json
            json.dump(st, f, indent=1)
        self.result('status', not bad, ', '.join(bad))

    def tenex_fresh(self, s):
        """A TENEX terminal line at a fresh EXEC, not logged in: a job that an
        earlier check left logged in (or inside TELNET) when it failed half-way
        is logged out first, so that one failure does not fail the rest."""
        for attempt in range(3):
            s.send(b'\x03')
            m = s.expect(r'EXEC 1\.\d+|\n@|\n#', 20)
            if not m:
                continue
            if 'EXEC' in m.group(0):
                s.settle(2)
                return True
            if '#' in m.group(0):
                s.send('DISCONNECT\r')
                s.settle(2)
                s.send('QUIT\r')
                s.expect(r'@', 10)
            s.settle(1)
            s.send('LOGOUT\r')
            s.expect(r'KILLED JOB|LOGOUT JOB', 20)
            s.settle(2)
        return False

    def tenex_login(self, s, herald, logout='KILLED JOB|LOGOUT JOB'):
        """At a TENEX's herald: log in as GUEST, SYSTAT, log out."""
        if not s.expect(herald, 240):
            return 'no herald %r' % herald
        s.settle(2)
        s.send('LOGIN GUEST SECRET 1\r')
        if not s.expect(r'JOB \d+ ON TTY', 60):
            return 'no login'
        s.settle(2)
        s.send('SYSTAT\r')
        if not s.expect(r'LOAD AV', 60):
            return 'no SYSTAT'
        s.settle(2)
        s.send('LOGOUT\r')
        if not s.expect(logout, 60):
            return 'no logout'
        return None

    def t_linux_telnet(self, target):
        name = 'linux-telnet-' + target.id
        if not self.linux:
            return self.result(name, False, 'no Linux host')
        why = None
        for attempt in range(3):
            s = self.ncp('ncp-telnet', target, self.log(name))
            if target.get('cage') == 'its' or target.get('type') == 'ITS':
                why = self.its_login(s)
            elif target.get('cage') == 'waits':
                why = self.waits_login(s)
            elif target.get('cage') == 'multics':
                why = self.multics_visit(s, target)
            elif target.get('cage') == 'tops-20':
                if not s.expect(r'TOPS-20AN', 120):
                    why = 'no herald'
                else:
                    s.settle(2)
                    s.send('LOGIN GUEST SECRET\r')
                    why = None if s.expect(r'Job \d+ on TTY', 60) else 'no login'
                    if not why:
                        s.settle(2)
                        s.send('SYSTAT\r')
                        why = None if s.expect(r'Load av', 60) else 'no SYSTAT'
                        s.settle(2)
                        s.send('LOGOUT\r')
                        why = why or (None if s.expect(r'Killed Job', 60) else 'no logout')
            else:
                why = self.tenex_login(s, r'TENEX|Tenex')
            time.sleep(3)
            s.send(b'\x1d')            # ^] leaves ncp-telnet
            s.close()
            if not why or 'herald' not in why:
                break
            time.sleep(20)
        self.result(name, not why, why)

    def waits_login(self, s):
        """At WAITS's herald (over the net): LOGIN NET,GUE, SYSTAT, KJOB.
        The first connection after WAITS's boot is often closed at once:
        the caller tries again ('no herald')."""
        if not s.expect(r'SU-AI [\d.]+, EXEC', 120):
            return 'no herald'
        s.settle(3)
        s.send('LOGIN NET,GUE\r', 0.15)
        m = s.expect(r'name, please|Type Y', 120)
        if not m:
            return 'no login'
        if 'Y' in m.group(0):
            s.send('Y\r', 0.15)
            s.expect(r'name, please', 60)
        s.settle(2)
        s.send('arpa test\r', 0.15)
        if not s.expect(r'\n\.', 60):
            return 'no prompt after login'
        s.settle(2)
        s.send('SYSTAT\r', 0.15)
        if not s.expect(r'UPTIME', 180):
            return 'no SYSTAT'
        s.settle(5)
        s.send('KJOB\r', 0.15)
        if not s.expect(r'Logged off|LOGGED OFF', 120):
            return 'no logout'
        return None

    # -- MIT-MULTICS (cages/multics): Multics behind its NCP front end
    def multics_ready(self, s, timeout=60):
        return s.expect(r'\nr \d\d:\d\d [\d.]+ \d+', timeout)

    def closed(self, s, timeout=30):
        """The connection has closed (ncp-telnet ends; TENEX's TELNET says so)."""
        end = time.time() + timeout
        while time.time() < end:
            if s.pump(0.5) is None:
                return True
            if re.search(r'(?i)connection (is )?closed|closed by|foreign host|disconnected', s.buf[s.pos:]):
                return True
        return False

    def multics_visit(self, s, node, who=True, logout=True):
        """At Multics's greeting (through its front end): log in as a
        visitor, who, logout, and the connection closes."""
        if not s.expect(r'Load = [\d.]+ out of', 120):
            return 'no herald'
        s.settle(1)
        s.send(self.net.cage(node).guest_hint() + '\r')
        if self.net.setting('multics', 'guest_password'):
            s.expect(r'Password:', 30)
            s.send(self.net.setting('multics', 'guest_password') + '\r')
        if not s.expect(r'Anonymous user \S+ logged in', 60):
            return 'no login as a visitor'
        if not self.multics_ready(s):
            return 'no ready message'
        if who:
            s.settle(1)
            s.send('who\r')
            if not s.expect(r'interactive', 30) or not self.multics_ready(s, 30):
                return 'no who'
        if logout:
            s.settle(1)
            s.send('logout\r')
            if not s.expect(r'logged out', 60):
                return 'no logout'
            if not self.closed(s, 30):
                return 'the connection did not close after logout'
        return None

    def multics_session(self, node, name):
        return self.ncp('ncp-telnet', node, self.log(name))

    def t_multics_two(self, node):
        """Two visitors at once from the Linux host, each on a line of its
        own: both log in, who shows both, both log out."""
        name = 'multics-two-visitors'
        a = self.multics_session(node, name + '-1')
        b = self.multics_session(node, name + '-2')
        why = None
        try:
            why = self.multics_visit(a, node, who=False, logout=False) or \
                self.multics_visit(b, node, who=False, logout=False)
            if not why:
                b.settle(1)
                b.send('who\r')
                m = b.expect(r'(\d+) interactive', 30)
                if not m or int(m.group(1)) < 2:
                    why = 'who does not show two visitors (%s)' % (m.group(0) if m else 'no who')
                self.multics_ready(b, 30)
            for x in (a, b):
                x.settle(1)
                x.send('logout\r')
                if not x.expect(r'logged out', 60) or not self.closed(x, 30):
                    why = why or 'a visitor did not log out cleanly'
        finally:
            a.close()
            b.close()
        self.result(name, not why, why)

    def t_multics_vanished(self, node):
        """A visitor whose client vanishes (ncp-telnet killed with SIGKILL,
        no NCP close): its line is hung up and freed, Multics logs the
        process out, the front end forgets the session."""
        name = 'multics-vanished-client'
        fj = os.path.join(node.dir, 'fep.json')

        def sessions():
            try:
                import json
                return [x for x in json.load(open(fj)).get('sessions', []) if x.get('state') == 'run']
            except (OSError, ValueError):
                return []
        before = {x['id'] for x in sessions()}
        s = self.multics_session(node, name)
        why = self.multics_visit(s, node, who=False, logout=False)
        mine = [x for x in sessions() if x['id'] not in before]
        if not why and not mine:
            why = 'the front end shows no session for the visitor'
        if not why:
            line = mine[0]['line']
            con = Z.Console(self.net, node)
            mark = con.mark()
            os.kill(s.pid, 9)
            t0 = time.time()
            gone = False
            while time.time() - t0 < 90:
                if mine[0]['id'] not in {x['id'] for x in sessions()}:
                    gone = True
                    break
                time.sleep(1)
            if not gone:
                why = 'line %s still in use 90 s after the client vanished' % line
            elif not con.wait(r'LOGOUT .* %s .*\(hngp\)' % re.escape(line), 30, since=mark):
                why = 'no hang-up logout for %s on the console' % line
            else:
                print('     (line %s free and logged out %.0f s after the client vanished)' % (
                    line, time.time() - t0), flush=True)
        s.close()
        self.result(name, not why, why)

    def t_multics_closed(self, node):
        """The public passwords and SysAdmin are closed to a visitor:
        Repair/repair (SysAdmin, SysDaemon), HFED's anonymous "fed", a
        visitor's name in SysAdmin."""
        name = 'multics-not-sysadmin'
        s = self.multics_session(node, name)
        why = None
        try:
            if not s.expect(r'Load = [\d.]+ out of', 120):
                why = 'no herald'
            tries = [('login Repair', 'repair'), ('login Repair SysAdmin', 'repair'),
                     ('login Repair SysDaemon', 'repair'), ('enterp HFED', 'fed'),
                     ('login Guest SysAdmin', 'guest'), ('enter Guest SysAdmin', None)]
            for text, pw in tries:
                if why:
                    break
                s.settle(1)
                s.send(text + '\r')
                if pw is not None:
                    if not s.expect(r'Password:', 30):
                        why = 'no password prompt after %r' % text
                        break
                    s.send(pw + '\r')
                m = s.expect(r'logged in|Incorrect password|not registered|not .*anonymous|try to login', 60)
                if not m or 'logged in' in m.group(0):
                    why = '%r with %r: %s' % (text, pw, 'LOGGED IN' if m else 'no answer')
        finally:
            s.close()
        self.result(name, not why, why)

    def t_tenex_telnet_multics(self, src, dst):
        """On a TENEX's terminal line: TELNET by name to MIT-MULTICS (old
        TELNET, socket 1), log in as a visitor, who, logout: the connection
        closes.  Multics wants lower case: NO RAISE, LOWERCASE first."""
        name = 'telnet-%s-%s' % (src.id, dst.id)
        s = self.tty(src, name)
        why = None
        try:
            s.settle(1)
            if not self.tenex_fresh(s):
                return self.result(name, False, 'no EXEC on the terminal line')
            s.settle(2)
            s.send('LOGIN GUEST SECRET 1\r')
            if not s.expect(r'JOB \d+ ON TTY', 60):
                return self.result(name, False, 'no login on %s' % src.name)
            s.settle(2)
            s.send('NO RAISE\r')
            s.expect(r'@', 20)
            s.send('LOWERCASE\r')
            s.expect(r'@', 20)
            s.settle(1)
            for attempt in range(3):
                s.send('TELNET\r')
                s.expect(r'#', 30)
                s.settle(1)
                s.send(dst.name + '\r')
                m = s.expect(r'is complete|incomplete|rejecting|disconnected', 180)
                if m and m.group(0).lower() == 'is complete':
                    break
                s.settle(2)
                s.send(b'\x03')
                s.expect(r'@', 20)
                time.sleep(15)
                s.settle(1)
            else:
                return self.result(name, False, 'no connection')
            why = self.multics_visit(s, dst)
            s.settle(3)
            s.send(b'\x1a')            # TENEX TELNET's escape (if still connected)
            s.expect(r'#', 10)
            s.send('QUIT\r')
            s.expect(r'@', 20)
            s.settle(1)
            s.send('LOGOUT\r')
            s.expect(r'KILLED JOB|LOGOUT JOB', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def its_login(self, s):
        """At an ITS's herald (over the net): :LOGIN, :USERS, :LOGOUT."""
        if not s.expect(r'ITS\.\d+\. DDT', 120):
            return 'no herald'
        s.settle(3)
        s.send(':LOGIN ARPA\r')
        if not s.expect(r'ARPA', 30):
            return 'no login'
        s.settle(2)
        s.send(':USERS\r')
        if not s.expect(r'ARPA', 30):
            return 'no :USERS'
        s.settle(2)
        s.send(':LOGOUT\r')
        if not s.expect(r'Console \d+ Free|LOGOUT', 30):
            return 'no logout'
        return None

    def t_tenex_telnet_waits(self, src, dst):
        """On a TENEX's terminal line: TELNET to WAITS by number (CONNECT
        13: the TENEX's own host table may predate SU-AI, and TELNET's
        recognition then makes SU-AI into something else), log in, SYSTAT,
        KJOB."""
        name = 'telnet-%s-%s' % (src.id, dst.id)
        s = self.tty(src, name)
        why = None
        try:
            s.settle(1)
            if not self.tenex_fresh(s):
                return self.result(name, False, 'no EXEC on the terminal line')
            s.settle(2)
            s.send('LOGIN GUEST SECRET 1\r')
            if not s.expect(r'JOB \d+ ON TTY', 60):
                return self.result(name, False, 'no login on %s' % src.name)
            s.settle(2)
            for attempt in range(2):
                s.send('TELNET\r')
                s.expect(r'#', 30)
                s.settle(1)
                s.send('CONNECT %s\r' % dst.octal)
                m = s.expect(r'is complete|incomplete|rejecting|disconnected|can.t be opened', 180)
                if m and m.group(0).lower() == 'is complete':
                    break
                s.settle(2)
                s.send(b'\x03')
                s.expect(r'@', 20)
                time.sleep(15)
                s.settle(1)
            else:
                return self.result(name, False, 'no connection')
            why = self.waits_login(s)
            s.settle(3)
            s.send(b'\x1a')
            s.expect(r'#', 20)
            s.send('DISCONNECT\r')
            s.settle(3)
            s.send('QUIT\r')
            s.expect(r'@', 20)
            s.settle(1)
            s.send('LOGOUT\r')
            s.expect(r'KILLED JOB|LOGOUT JOB', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def t_tenex_telnet_its(self, src, dst):
        """On a TENEX's terminal line: TELNET to an ITS by name, log in, out."""
        name = 'telnet-%s-%s' % (src.id, dst.id)
        s = self.tty(src, name)
        why = None
        try:
            s.settle(1)
            if not self.tenex_fresh(s):
                return self.result(name, False, 'no EXEC on the terminal line')
            s.settle(2)
            s.send('LOGIN GUEST SECRET 1\r')
            if not s.expect(r'JOB \d+ ON TTY', 60):
                return self.result(name, False, 'no login on %s' % src.name)
            s.settle(2)
            for attempt in range(3):
                s.send('TELNET\r')
                s.expect(r'#', 30)
                s.settle(1)
                s.send(dst.name + '\r')
                m = s.expect(r'is complete|incomplete|rejecting|disconnected', 180)
                if m and m.group(0).lower() == 'is complete':
                    break
                s.settle(2)
                s.send(b'\x03')
                s.expect(r'@', 20)
                time.sleep(15)
                s.settle(1)
            else:
                return self.result(name, False, 'no connection')
            why = self.its_login(s)
            s.settle(3)
            s.send(b'\x1a')            # TENEX TELNET's escape
            s.expect(r'#', 20)
            s.send('DISCONNECT\r')
            s.settle(3)
            s.send('QUIT\r')
            s.expect(r'@', 20)
            s.settle(1)
            s.send('LOGOUT\r')
            s.expect(r'KILLED JOB|LOGOUT JOB', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def t_its_telnet(self, src, dst, socket=None):
        """On an ITS's console: :NCPTN to DST by number (SOCKET 1 = old
        Telnet; default 27, new), log in, a command, log out, quit TELNET.
        Needs the patched SYS;TS TELNET (cages/its: arpa install)."""
        name = 'its-telnet-%s-%s%s' % (src.id, dst.id, '-old' if socket == 1 else '')
        s = ConsoleSession(self.net, src, self.log(name))
        why = None
        try:
            for attempt in range(2):
                s.send(b'\x1a')                   # a DDT on the console
                if s.expect(r'\*|Fair share|DDT', 20):
                    break
                # a TELNET that an earlier check left there: quit it, log out
                s.send(b'\x1e')
                if s.expect(r'TELNET>', 10):
                    s.send('QY')
                    s.expect(r':KILL', 20)
                s.settle(2)
                s.send(':LOGOUT\r')
                s.expect(r'Free|LOGOUT', 30)
                s.settle(3)
            else:
                return self.result(name, False, 'no DDT on the console of %s' % src.name)
            s.settle(3)
            s.send(':LOGIN ARPA\r')
            s.settle(3)
            arg = ('%o,' % socket if socket else '') + dst.octal
            s.send(':NCPTN %s\r' % arg)
            if not s.expect(r' Open', 120):
                why = 'no connection'
            elif dst.get('cage') == 'its':
                why = self.its_login(s)
            elif dst.get('cage') == 'multics':
                why = self.multics_visit(s, dst)
            elif dst.get('cage') == 'tops-20':
                if not s.expect(r'TOPS-20AN', 120):
                    why = 'no herald'
                else:
                    s.settle(2)
                    s.send('LOGIN GUEST SECRET\r')
                    why = None if s.expect(r'Job \d+ on TTY', 60) else 'no login'
                    s.settle(2)
                    s.send('LOGOUT\r')
                    why = why or (None if s.expect(r'Killed Job', 60) else 'no logout')
            else:
                why = self.tenex_login(s, r'TENEX 1\.\d+')
            if why == 'no herald' or (why or '').startswith('no herald'):
                why += ' (output not shown: is SYS;TS TELNET of %s patched? arpa install %s)' % (src.name, src.id)
            # leave TELNET: the foreign host may have closed (TELNET then
            # goes back to DDT by itself), else its command character ^^, Q, Y
            s.settle(5)
            if not s.expect(r':KILL', 10):
                s.send(b'\x1e')
                if s.expect(r'TELNET>', 10):
                    s.send('Q')
                    s.send('Y')
                    s.expect(r':KILL', 20)
                else:
                    s.send(b'\x07')                # (DDT: forget the ^^)
            s.settle(2)
            s.send(':LOGOUT\r')
            s.expect(r'Free|LOGOUT', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def tty(self, node, name):
        return Tcp(self.net.cage(node).tty(node), self.log(name))

    def t_tenex_telnet_t20(self, src, dst):
        """On a TENEX's terminal line: TELNET to a TOPS-20, log in and out."""
        name = 'telnet-%s-%s' % (src.id, dst.id)
        s = self.tty(src, name)
        why = None
        try:
            s.settle(1)
            if not self.tenex_fresh(s):
                return self.result(name, False, 'no EXEC on the terminal line')
            s.settle(2)
            s.send('LOGIN GUEST SECRET 1\r')
            if not s.expect(r'JOB \d+ ON TTY', 60):
                return self.result(name, False, 'no login on %s' % src.name)
            s.settle(2)
            for attempt in range(4):
                s.send('TELNET\r')
                s.expect(r'#', 30)
                s.settle(1)
                s.send(dst.name + '\r')
                m = s.expect(r'is complete|incomplete|rejecting|disconnected', 180)
                if m and 'complete' == m.group(0).lower()[-8:] and 'incomplete' not in m.group(0).lower():
                    break
                s.settle(2)
                s.send(b'\x03')
                s.expect(r'@', 20)
                time.sleep(15)
                s.settle(1)
            else:
                return self.result(name, False, 'no connection')
            if not s.expect(r'TOPS-20AN', 60):
                why = 'no TOPS-20 herald'
            else:
                s.settle(2)
                s.send('LOGIN GUEST SECRET\r')
                if not s.expect(r'Job \d+ on TTY', 60):
                    why = 'no login on %s' % dst.name
                else:
                    s.settle(2)
                    s.send('LOGOUT\r')
                    if not s.expect(r'Killed Job', 60):
                        why = 'no logout on %s' % dst.name
            s.settle(5)
            s.send(b'\x1a')
            s.expect(r'#', 20)
            s.send('DISCONNECT\r')
            s.settle(3)
            s.send('QUIT\r')
            s.expect(r'@', 20)
            s.settle(1)
            s.send('LOGOUT\r')
            s.expect(r'KILLED JOB|LOGOUT JOB', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def t_t20_telnet_tenex(self, src, dst):
        """On a TOPS-20's terminal line: TELNET to a TENEX."""
        name = 'telnet-%s-%s' % (src.id, dst.id)
        s = self.tty(src, name)
        why = None
        try:
            s.settle(1)
            s.send('\r')
            if not s.expect(r'TOPS-20AN[^\n]*\n@|\n@', 30):
                return self.result(name, False, 'no TOPS-20 herald on the terminal line')
            s.settle(2)
            s.send('LOGIN GUEST SECRET\r')
            if not s.expect(r'Job \d+ on TTY', 60):
                return self.result(name, False, 'no login on %s' % src.name)
            s.settle(2)
            for attempt in range(4):
                s.send('TELNET\r')
                s.expect(r'User Telnet', 30)
                s.settle(1)
                s.send(dst.name + '\r')
                m = s.expect(r'is complete|rejecting|disconnected|Can.t connect|refused', 180)
                if m and 'complete' in m.group(0):
                    break
                s.settle(2)
                s.send('QUIT\r')
                s.expect(r'@', 20)
                time.sleep(15)
                s.settle(1)
            else:
                return self.result(name, False, 'no connection')
            why = self.tenex_login(s, r'TENEX|Tenex')
            s.settle(5)
            s.send(b'\x1a')
            s.expect(r'#', 20)
            s.send('DISCONNECT\r')
            s.settle(3)
            s.send('QUIT\r')
            s.expect(r'@', 20)
            s.settle(1)
            s.send('LOGOUT\r')
            s.expect(r'Killed Job', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def t_elf_telnet(self, elf, dst):
        name = 'telnet-%s-%s' % (elf.id, dst.id)
        s = ConsoleSession(self.net, elf, self.log(name))
        why = None
        try:
            s.send('\r')
            s.settle(2)
            if not self.elf_connect(s, dst):
                return self.result(name, False, 'no connection')
            # RETURN alone ends a line: ELF follows a CR typed while connected
            # with an LF (old TELNET's CR LF, cages/elf/elf-src.diff edit 3)
            if not s.expect(r'TENEX|Tenex', 60):
                why = 'no herald'
            else:
                s.settle(3)
                s.send('\r')
                s.settle(2)
                s.send('LOGIN GUEST SECRET 1\r')
                if not s.expect(r'JOB \d+ ON TTY', 60):
                    why = 'no login'
                else:
                    s.settle(2)
                    s.send('SYSTAT\r')
                    if not s.expect(r'LOAD AV', 60):
                        why = 'no SYSTAT'
                    s.settle(2)
                    s.send('LOGOUT\r')
                    if not s.expect(r'KILLED JOB|LOGOUT JOB', 60):
                        why = why or 'no logout'
            s.settle(3)
            s.send(b'\0')               # ELF's escape back to its "#"
            s.settle(2)
            s.send('CL\r')
            s.expect(r'CONNECTION CLOSED', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def elf_connect(self, s, dst, socket=None):
        """CONNECT TO a host from ELF's "#" (retried: the first RTS after the
        other host's NCP was (re)started is lost to its RST, cages/elf/README.md)"""
        for attempt in range(4):
            s.send('CO')
            s.send(' ')
            s.send(dst.name + (' %d' % socket if socket else '') + '\r')
            m = s.expect(r'CONNECTION (COMPLETED|FAILED[^\r\n]*)', 150)
            if m and 'COMPLETED' in m.group(0):
                return True
            s.settle(10)
        return False

    def elf_close(self, s):
        s.settle(3)
        s.send(b'\0')               # ELF's escape back to its "#"
        s.settle(2)
        s.send('CL\r')
        s.expect(r'CONNECTION CLOSED', 30)

    def t_elf_telnet_other(self, elf, dst, login, check, logout):
        """ELF's user TELNET (old protocol, socket 1) to a TOPS-20 or an ITS:
        RETURN alone ends a line (elf-src.diff edit 3)."""
        name = 'telnet-%s-%s' % (elf.id, dst.id)
        s = ConsoleSession(self.net, elf, self.log(name))
        why = None
        try:
            s.send('\r')
            s.settle(2)
            if not self.elf_connect(s, dst):
                return self.result(name, False, 'no connection')
            s.settle(8)
            s.send(login + '\r')
            s.settle(6)
            s.send(check[0] + '\r')
            if not s.expect(check[1], 60):
                why = 'no answer to %s' % check[0]
            s.settle(2)
            s.send(logout[0] + '\r')
            if not s.expect(logout[1], 60):
                why = why or 'no logout'
            self.elf_close(s)
        finally:
            s.close()
        self.result(name, not why, why)

    def t_elf_echo_linux(self, elf):
        """ELF connects to the Linux host's NCP echo server (ncp-echo -s,
        socket 7): a line typed comes back."""
        name = 'echo-%s-%s' % (elf.id, self.linux.id)
        c = self.net.cage(self.linux)
        log = open(self.log(name) + '.server', 'w')
        srv = subprocess.Popen([os.path.join(c.tree(), 'apps', 'ncp-echo'), '-s'], stdout=log, stderr=log,
                               env=dict(os.environ, NCP=c.socket(self.linux)))
        s = ConsoleSession(self.net, elf, self.log(name))
        why = None
        token = 'ELF ECHO %d' % (int(time.time()) % 100000)
        try:
            time.sleep(3)               # (ncp-echo listening before ELF asks)
            s.send('\r')
            s.settle(2)
            if not self.elf_connect(s, self.linux, 7):
                return self.result(name, False, 'no connection')
            s.settle(2)
            s.send(token + '\r')
            if not s.expect(re.escape(token), 30):
                why = 'nothing came back'
            self.elf_close(s)
        finally:
            s.close()
            if srv.poll() is None:
                srv.terminate()
            srv.wait()
            log.close()
        self.result(name, not why, why)

    def t_linux_ftp(self, dst, user, passwd, acct=None):
        name = 'linux-ftp-' + dst.id
        if not self.linux:
            return self.result(name, False, 'no Linux host')
        d = os.path.join(self.out, 'ftp-' + dst.id)
        os.makedirs(d, exist_ok=True)
        token = 'ARPANET-ZOO FTP TEST %d' % int(time.time())
        open(os.path.join(d, 'up.txt'), 'w').write(token + '\nSECOND LINE\n')
        for f in ('back.txt',):
            if os.path.exists(os.path.join(d, f)):
                os.unlink(os.path.join(d, f))
        cmds = 'login %s %s%s\nput up.txt ZOOTEST.TXT\nget ZOOTEST.TXT back.txt\ndir\nbye\n' % (
            user, passwd, ' ' + acct if acct else '')
        c = self.net.cage(self.linux)
        argv = c.client(self.linux, 'ncp-ftp', dst, ['-t', '120'])
        r = subprocess.run(argv, input=cmds, cwd=d, capture_output=True, text=True, timeout=600,
                           env=dict(os.environ, NCP=c.socket(self.linux)))
        open(self.log(name), 'w').write(cmds + '----\n' + r.stdout + r.stderr)
        back = open(os.path.join(d, 'back.txt')).read() if os.path.exists(os.path.join(d, 'back.txt')) else ''
        ok = token in back and 'ZOOTEST' in r.stdout.upper()
        self.result(name, ok, '' if ok else 'file did not come back (%s)' % self.log(name))

    def t_mail(self, src, dst):
        """SNDMSG on a TENEX's terminal line to GUEST at another TENEX; then
        the mailbox there, fetched with FTP from Linux."""
        name = 'mail-%s-%s' % (src.id, dst.id)
        token = 'ZOO MAIL %d' % int(time.time())
        s = self.tty(src, name)
        why = None
        try:
            s.settle(1)
            self.tenex_fresh(s)
            s.send('LOGIN GUEST SECRET 1\r')
            if not s.expect(r'JOB \d+ ON TTY', 60):
                return self.result(name, False, 'no login')
            s.settle(2)
            for attempt in range(3):
                s.send('SNDMSG\r')
                s.expect(r'To \(\? for help\):', 30)
                s.send('GUEST@%s\r' % dst.name)
                s.expect(r'cc \(\? for help\):', 30)
                s.send('\r')
                s.expect(r'Subject: ', 30)
                s.send('ARPA TEST\r')
                s.expect(r'Message \(\? for help\):', 30)
                s.send('%s.\r\x1a' % token)
                s.expect(r'carriage-return:', 30)
                s.send('\r')
                m = s.expect(r'GUEST at %s -- ([^\r\n]*)[\r\n]' % re.escape(dst.name), 300)
                if m and m.group(1).lower().startswith('ok'):
                    break
                s.settle(20)
            else:
                why = 'SNDMSG did not deliver'
            s.settle(2)
            s.send('LOGOUT\r')
            s.expect(r'KILLED JOB|LOGOUT JOB', 30)
        finally:
            s.close()
        if not why and self.linux:
            d = os.path.join(self.out, 'mail-' + dst.id)
            os.makedirs(d, exist_ok=True)
            c = self.net.cage(self.linux)
            argv = c.client(self.linux, 'ncp-ftp', dst, ['-t', '120'])
            r = subprocess.run(argv, input='login GUEST SECRET 1\nget MESSAGE.TXT message.txt\nbye\n', cwd=d,
                               capture_output=True, text=True, timeout=600,
                               env=dict(os.environ, NCP=c.socket(self.linux)))
            open(self.log(name), 'a').write('\n---- mailbox by FTP\n' + r.stdout + r.stderr)
            mb = open(os.path.join(d, 'message.txt'), errors='replace').read() \
                if os.path.exists(os.path.join(d, 'message.txt')) else ''
            if token not in mb:
                why = 'delivered, but not in <GUEST>MESSAGE.TXT on %s' % dst.name
        self.result(name, not why, why)

    def t_dummy(self):
        """The cage mechanism with a cage from outside the repository: a
        dummy host from tests/dummy-overlay.json, started, judged, stopped."""
        ov = os.path.join(Z.REPO, 'tests', 'dummy-overlay.json')
        files = self.net.files + [ov]
        net = Z.Net(files)
        n = net.find('dummy')
        ok, why = True, ''
        Z.gen(net, quiet=True)
        st = Z.node_status(net, n)
        if st['state'] != 'down':
            ok, why = False, 'before start: %s' % st['state']
        good, msg = Z.start_node(net, n)
        time.sleep(3)
        st = Z.node_status(net, n)
        if not (good and st['state'] == 'up'):
            ok, why = False, 'after start: %s %s %s' % (msg, st['state'], st['evidence'])
        tbl = open(os.path.join(net.gen, Z.HOSTFILES['tenex'])).read()
        if '%s,DUMMY,' % n.octal not in tbl:
            ok, why = False, 'not in the generated TENEX table'
        stopped, msg = Z.stop_node(net, n)
        st = Z.node_status(net, n)
        if not stopped or st['state'] != 'down':
            ok, why = False, 'stop: %s, %s' % (msg, st['state'])
        Z.gen(self.net, quiet=True)          # the tables without the dummy again
        self.result('dummy-cage', ok, why)


def main(net, args):
    out = os.path.join(net.run, 'test')
    os.makedirs(out, exist_ok=True)
    t = Test(net, out)
    H = {h.id: h for h in net.hosts if h.active}
    def h(i):
        return H.get(i)
    checks = [('routes', t.t_routes), ('status', t.t_status)]
    its = [x for x in H.values() if x.get('cage') == 'its' and net.cage(x).installed(x)]
    for n in ('bbn-tenex', 'sri-ai', 'utah-20'):
        if h(n):
            checks.append(('linux-telnet-' + n, lambda n=n: t.t_linux_telnet(h(n))))
    # SU-AI (cages/waits) only when its image is installed: the files are the user's own
    for x in [x for x in H.values() if x.get('cage') == 'waits' and net.cage(x).installed(x)]:
        checks.append(('linux-telnet-' + x.id, lambda x=x: t.t_linux_telnet(x)))
        if h('bbn-tenex'):
            checks.append(('telnet-bbn-tenex-' + x.id, lambda x=x: t.t_tenex_telnet_waits(h('bbn-tenex'), x)))
    if h('bbn-tenex') and h('utah-20'):
        checks.append(('telnet-bbn-tenex-utah-20', lambda: t.t_tenex_telnet_t20(h('bbn-tenex'), h('utah-20'))))
        checks.append(('telnet-utah-20-bbn-tenex', lambda: t.t_t20_telnet_tenex(h('utah-20'), h('bbn-tenex'))))
    if its:
        checks.append(('linux-telnet-' + its[0].id, lambda: t.t_linux_telnet(its[0])))
        if h('bbn-tenex'):
            checks.append(('telnet-bbn-tenex-' + its[-1].id, lambda: t.t_tenex_telnet_its(h('bbn-tenex'), its[-1])))
            checks.append(('its-telnet-%s-bbn-tenex' % its[0].id, lambda: t.t_its_telnet(its[0], h('bbn-tenex'))))
        if len(its) > 1:
            checks.append(('its-telnet-%s-%s' % (its[0].id, its[-1].id), lambda: t.t_its_telnet(its[0], its[-1])))
        if h('utah-20'):
            checks.append(('its-telnet-%s-utah-20-old' % its[-1].id, lambda: t.t_its_telnet(its[-1], h('utah-20'), 1)))
    # MIT-MULTICS (cages/multics: optional) only when it is on and installed
    mx = [x for x in H.values() if x.get('cage') == 'multics' and net.cage(x).installed(x)]
    for x in mx:
        checks.append(('linux-telnet-' + x.id, lambda x=x: t.t_linux_telnet(x)))
        checks.append(('multics-two-visitors', lambda x=x: t.t_multics_two(x)))
        checks.append(('multics-vanished-client', lambda x=x: t.t_multics_vanished(x)))
        checks.append(('multics-not-sysadmin', lambda x=x: t.t_multics_closed(x)))
        if h('bbn-tenex'):
            checks.append(('telnet-bbn-tenex-' + x.id, lambda x=x: t.t_tenex_telnet_multics(h('bbn-tenex'), x)))
        if its:
            checks.append(('its-telnet-%s-%s' % (its[0].id, x.id), lambda x=x: t.t_its_telnet(its[0], x)))
    if h('elf') and h('bbn-tenex'):
        checks.append(('telnet-elf-bbn-tenex', lambda: t.t_elf_telnet(h('elf'), h('bbn-tenex'))))
    if h('elf') and t.linux:
        checks.append(('echo-elf-' + t.linux.id, lambda: t.t_elf_echo_linux(h('elf'))))
    if h('elf') and h('utah-20'):
        checks.append(('telnet-elf-utah-20', lambda: t.t_elf_telnet_other(
            h('elf'), h('utah-20'), 'LOGIN GUEST SECRET', ('SYSTAT', r'Load av'), ('LOGOUT', r'Killed Job'))))
    if h('elf') and its:
        checks.append(('telnet-elf-' + its[0].id, lambda: t.t_elf_telnet_other(
            h('elf'), its[0], ':LOGIN ELF', (':USERS', r'ELF'), (':LOGOUT', r'Console \d+ Free'))))
    if h('utah-20'):
        checks.append(('linux-ftp-utah-20', lambda: t.t_linux_ftp(h('utah-20'), 'GUEST', 'SECRET')))
    if h('sri-ai'):
        checks.append(('linux-ftp-sri-ai', lambda: t.t_linux_ftp(h('sri-ai'), 'GUEST', 'SECRET', '1')))
    if h('bbn-tenex') and h('sri-ai'):
        checks.append(('mail-bbn-tenex-sri-ai', lambda: t.t_mail(h('bbn-tenex'), h('sri-ai'))))
    checks.append(('dummy-cage', t.t_dummy))
    if '--list' in args:
        for c, _ in checks:
            print(c)
        return 0
    want = [a for a in args if not a.startswith('-')]
    t0 = time.time()
    for c, fn in checks:
        if want and c not in want:
            continue
        try:
            fn()
        except Exception as e:
            t.result(c, False, 'exception %r' % e)
    n_ok = sum(1 for _, ok in t.results if ok)
    print('%d/%d PASS in %d s; transcripts in %s' % (n_ok, len(t.results), time.time() - t0, out))
    return 0 if n_ok == len(t.results) else 1
