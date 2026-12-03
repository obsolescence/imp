"""arpa test --multi: the checks of a network over several machines and of
foreign segments (doc/design.md, Machines and Foreign segments), PASS/FAIL
lines like arpa test, transcripts in run/test/.

    arpa test --multi [--url URL] [--list] [CHECK...]

With several machines (mode A):
  machines        every machine answers over ssh and has arpa deployed
  status          every active node up wherever it runs; the lines between
                  machines up (both ends receive)
  remote-console  the console of each node on another machine through its
                  agent: screen read, RETURN typed, the screen changes
  unplug          the ssh of one remote machine made to fail (a copy of the
                  description with an address that does not answer): its
                  nodes are 'unreachable' within a bounded time, nothing hangs;
                  with the real description they are back
With foreign segments (mode B):
  foreign-status  the foreign nodes listed with observed states only; the
                  lines to them up
  view            over every joining line through bridges a description
                  came from the other side (the shared view), nothing in
                  conflict, the foreign nodes learned from it
  foreign-refused admin commands on a foreign node refused: arpa up/down/
                  console/install (exit 2 and a message), and the web API
                  (403) when --url is given
Both, wherever the hosts are (ours on any machine, or foreign):
  tenex-telnet-SRC-DST   on a TENEX's terminal line: TELNET to DST by name
  tenex-ftp-SRC-DST      FTP to DST by name: send a file, get it back
  ... and the checks of arpa test (TELNET/FTP from Linux, mail).
"""
import os
import re
import subprocess
import sys
import time
import json

import arpazoo as Z
import arparemote as R
import nettest


class Multi(nettest.Test):

    def tty(self, node, name):
        return TcpAt(self.net.addr(self.net.here, node.machine), self.net.cage(node).tty(node), self.log(name))

    # -- machines
    def t_machines(self):
        why = []
        for m in self.net.machines.values():
            if m is self.net.here:
                continue
            r = R.Remote(self.net, m)
            try:
                x = r.shell('test -x %s/arpa && echo deployed' % r.repo(), timeout=20)
                if x.returncode == 255:
                    why.append('%s: ssh: %s' % (m, x.stderr.strip()[-100:]))
                elif 'deployed' not in x.stdout:
                    why.append('%s: not deployed (arpa deploy %s)' % (m, m))
            except R.Unreachable as e:
                why.append(str(e))
        self.result('machines', not why, '; '.join(why))

    def t_status(self):
        t0 = time.time()
        st = Z.network_status(self.net)
        took = time.time() - t0
        bad = []
        for s in st['imps'] + st['hosts']:
            if s['config'] != 'active':
                continue
            if s['state'] != 'up':
                bad.append('%s %s (%s)' % (s['name'], s['state'], s.get('machine')))
        cross = 0
        for ln, e in zip(self.net.lines, st['lines']):
            if ln['foreign'] or not self.net.line_active(ln):
                continue
            a, b = self.net.impnum[ln['a']], self.net.impnum[ln['b']]
            if ln['border'] or a.machine != b.machine:
                cross += 1
            if e['state'] != 'up':
                bad.append('line %d-%d %s' % (ln['a'], ln['b'], e['state']))
        with open(self.log('multi-status'), 'w') as f:
            json.dump(st, f, indent=1)
        self.result('status', not bad, ', '.join(bad) if bad else '')
        print('     (%d nodes judged in %.1f s; %d lines between machines or segments up)' % (
            len(st['imps']) + len(st['hosts']), took, cross))

    def t_remote_console(self, n):
        name = 'remote-console-' + n.id
        r = R.Remote(self.net, n.machine)
        why = None
        try:
            s1 = r.json(['_screen', n.id], timeout=30)
            if s1.get('missing') or not s1.get('lines'):
                why = 'no screen'
            else:
                # a TENEX console that nobody uses answers control-C with its
                # EXEC; an IMP's prints what it prints
                key = b'\003' if n.get('cage') == 'tenex' else b'\r'
                r.json(['_keys', n.id, key.hex(), '0'], timeout=30)
                s2 = r.json(['_screen', n.id, s1['rhash'], '8'], timeout=30)
                with open(self.log(name), 'w') as f:
                    f.write('\n'.join(s2['lines']) + '\n')
                if s2['rhash'] == s1['rhash']:
                    why = 'the screen did not change after %r' % key
        except R.Unreachable as e:
            why = str(e)
        self.result(name, not why, why or '')

    def t_unplug(self, m):
        """Make MACHINE's ssh fail without touching anything there: a copy of
        the description whose machine M has an address that does not answer
        (TEST-NET-1) and a ControlPath of its own (the master connection of
        the real one is not used)."""
        name = 'unplug-' + m
        ov = os.path.join(self.net.run, 'tmp', 'unplug-%s.json' % m)
        os.makedirs(os.path.dirname(ov), exist_ok=True)
        json.dump({'machines': {m: {'ssh': '192.0.2.1'}}}, open(ov, 'w'))
        net = Z.Net(self.net.files + [ov])
        t0 = time.time()
        st = Z.network_status(net)
        took = time.time() - t0
        mine = [s for s in st['imps'] + st['hosts'] if s.get('machine') == m and s['config'] == 'active']
        why = []
        if not mine:
            why.append('no nodes on %s' % m)
        if any(s['state'] != 'unreachable' for s in mine):
            why.append('states %s' % [(s['name'], s['state']) for s in mine])
        if took > 20:
            why.append('took %.1f s' % took)
        others = [s for s in st['imps'] + st['hosts'] if s.get('machine') != m and s['config'] == 'active']
        if any(s['state'] != 'up' for s in others):
            why.append('the others: %s' % [(s['name'], s['state']) for s in others if s['state'] != 'up'])
        t1 = time.time()
        st2 = Z.network_status(self.net)
        back = [s for s in st2['imps'] + st2['hosts'] if s.get('machine') == m and s['config'] == 'active']
        if any(s['state'] != 'up' for s in back):
            why.append('after: %s' % [(s['name'], s['state']) for s in back])
        with open(self.log(name), 'w') as f:
            f.write('unplugged (%s): %.1f s\n' % (ov, took))
            for s in mine:
                f.write('  %s %s: %s\n' % (s['name'], s['state'], '; '.join(s['evidence'])))
            f.write('lines: %s\n' % [(l['imps'], l['state']) for l in st['lines']])
            f.write('plugged in again: %.1f s\n' % (time.time() - t1))
            for s in back:
                f.write('  %s %s\n' % (s['name'], s['state']))
        os.unlink(ov)
        self.result(name, not why, '; '.join(why))
        print('     (unreachable after %.1f s; back after %.1f s)' % (took, time.time() - t1))

    # -- foreign segments
    def t_foreign_status(self):
        st = Z.network_status(self.net)
        why = []
        fs = [s for s in st['imps'] + st['hosts'] if s['config'] == 'foreign']
        if not fs:
            why.append('no foreign nodes')
        for s in fs:
            if s['state'] not in Z.FOREIGN_STATES or s.get('pid'):
                why.append('%s: %s' % (s['name'], s['state']))
        for ln, e in zip(self.net.lines, st['lines']):
            if ln['border'] and ln['state'] == 'active' and e['state'] != 'up':
                why.append('line %d-%d %s' % (ln['a'], ln['b'], e['state']))
        imps = [s for s in fs if s['kind'] == 'imp']
        if imps and not any(s['state'] == 'seen' for s in imps):
            why.append('no foreign IMP seen')
        with open(self.log('foreign-status'), 'w') as f:
            for s in fs:
                f.write('%s %s %s: %s\n' % (s['name'], s['segment'], s['state'], '; '.join(s['evidence'])))
        self.result('foreign-status', not why, '; '.join(why))

    def t_view(self):
        v = Z.view_summary(self.net)
        why = []
        for p in v['peers']:
            if p['kind'] != 'line':
                continue
            if not p['accept']:
                why.append('line %s refuses descriptions' % p['line'])
            elif not p.get('version'):
                why.append('line %s: no description received' % p['line'])
        if v['conflicts']:
            why.append('conflicts: %s' % ', '.join(c['what'] for c in v['conflicts']))
        learned = [n for n in self.net.imps + self.net.hosts if n.get('learned')]
        with open(self.log('view'), 'w') as f:
            json.dump(v, f, indent=1)
        self.result('view', not why and bool(learned), '; '.join(why) if why else ('' if learned else 'nothing learned'))
        print('     (%d nodes learned over %d lines: %s)' % (len(learned), len(v['peers']), ', '.join(
            '%s %s' % (n, (lr or {}).get('text', '')) for n, lr in sorted(v['segments'].items()))))

    def t_foreign_refused(self, n, url=None):
        why = []
        out = []
        for argv in (['up', n.id], ['down', n.id], ['console', n.id], ['install', n.id]):
            r = subprocess.run([sys.executable, Z.ARPA] + argv, capture_output=True, text=True, timeout=60,
                               env=dict(os.environ, ARPA_NETWORK=':'.join(self.net.files)))
            out.append('$ arpa %s\n%s%s(exit %d)\n' % (' '.join(argv), r.stdout, r.stderr, r.returncode))
            if r.returncode != 2 or 'segment' not in r.stderr:
                why.append('arpa %s: exit %d %s' % (' '.join(argv), r.returncode, r.stderr.strip()[:80]))
        if url:
            sys.path.insert(0, os.path.dirname(__file__))
            import web as webtest
            C = webtest.Client(url)
            C.token = C.page_token()[1]
            for path in ('/api/node/%s/up' % n.id, '/api/node/%s/down' % n.id):
                code, d = C.post(path)
                out.append('POST %s -> %d %s\n' % (path, code, d))
                if code != 403:
                    why.append('%s: %d' % (path, code))
            code, d = C.post('/api/term/open', {'kind': 'console', 'node': n.id})
            out.append('POST /api/term/open console %s -> %d %s\n' % (n.id, code, d))
            if code != 403:
                why.append('console: %d' % code)
        open(self.log('foreign-refused'), 'w').write('\n'.join(out))
        self.result('foreign-refused', not why, '; '.join(why))

    # -- TENEX to anybody, by name
    def tenex_session(self, src, name):
        s = self.tty(src, name)
        s.settle(1)
        if not self.tenex_fresh(s):
            s.close()
            return None, 'no EXEC on the terminal line'
        s.settle(2)
        s.send('LOGIN GUEST SECRET 1\r')
        if not s.expect(r'JOB \d+ ON TTY', 60):
            s.close()
            return None, 'no login on %s' % src.name
        s.settle(2)
        return s, None

    def t_tenex_telnet(self, src, dst):
        name = 'tenex-telnet-%s-%s' % (src.id, dst.id)
        s, why = self.tenex_session(src, name)
        if not s:
            return self.result(name, False, why)
        try:
            for attempt in range(4):
                s.send('TELNET\r')
                s.expect(r'#', 30)
                s.settle(1)
                s.send(dst.name + '\r')
                m = s.expect(r'is complete|incomplete|rejecting|disconnected|not a known', 180)
                if m and m.group(0).lower().endswith('is complete'):
                    break
                if m and 'known' in m.group(0):
                    return self.result(name, False, '%s does not know the name %s (its host table)' % (src.name, dst.name))
                s.settle(2)
                s.send(b'\x03')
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
            s.expect(r'KILLED JOB|LOGOUT JOB', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def t_tenex_ftp(self, src, dst):
        """FTP from a TENEX to DST by name (net/test.do of tenex-zoo): a file
        made with COPY TTY:, SEND, GET back, compared on the terminal."""
        name = 'tenex-ftp-%s-%s' % (src.id, dst.id)
        token = 'ZOOFTP%d' % (int(time.time()) % 100000)
        s, why = self.tenex_session(src, name)
        if not s:
            return self.result(name, False, why)
        try:
            s.send('COPY TTY: MTEST.TXT\r')
            s.expect(r'MTEST.TXT \[New', 30)
            s.send('\r')
            s.settle(2)
            s.send('%s FROM %s.\rLINE TWO.\r\x1a' % (token, src.name))
            s.expect(r'@', 30)
            s.settle(2)
            for attempt in range(3):
                s.send('FTP\r')
                s.expect(r'FTP User process', 30)
                s.settle(1)
                s.send(dst.name + '\r')
                m = s.expect(r'FTP Server|Can.t connect|not a known|\?', 180)
                if m and 'Server' in m.group(0):
                    break
                s.settle(3)
                s.send('QUIT\r')
                s.expect(r'@', 20)
                time.sleep(15)
            else:
                return self.result(name, False, 'no connection to the FTP server of %s' % dst.name)
            s.settle(3)
            s.send('LOGIN GUEST SECRET 1\r')
            if not s.expect(r'Login completed', 60):
                why = 'no FTP login'
            else:
                s.send('SEND MTEST.TXT\r')
                s.expect(r'\[Confirm\]', 30)
                s.send('\r')
                s.expect(r'to remote-file', 30)
                s.send('%s.TXT\r' % src.name.replace('-', '')[:6])
                if not s.expect(r'Transfer completed', 120):
                    why = 'SEND did not complete'
                else:
                    s.settle(3)
                    s.send('GET %s.TXT\r' % src.name.replace('-', '')[:6])
                    s.expect(r'to local-file', 30)
                    s.send('MBACK.TXT\r')
                    s.expect(r'MBACK.TXT \[(New|Old)', 30)
                    s.send('\r')
                    if not s.expect(r'Transfer completed', 120):
                        why = 'GET did not complete'
                s.settle(3)
                s.send('BYE\r')
                s.expect(r'\*BYE|\*', 30)
            s.settle(2)
            s.send('QUIT\r')
            s.expect(r'@', 30)
            s.settle(2)
            if not why:
                s.send('TYPE MBACK.TXT\r')
                if not s.expect(token, 30):
                    why = 'the file that came back does not hold %s' % token
                s.settle(2)
            s.send('LOGOUT\r')
            s.expect(r'KILLED JOB|LOGOUT JOB', 30)
        finally:
            s.close()
        self.result(name, not why, why)

    def t_internal(self):
        """With a foreign segment down: our own hosts still talk (LINUX to
        a TENEX of ours on the same IMP)."""
        tenex = [h for h in self.net.hosts if h.active and h.get('cage') == 'tenex' and not h.foreign]
        if not tenex or not self.linux:
            return self.result('internal', None, 'no Linux host and TENEX of ours')
        self.t_linux_telnet(tenex[0])


class TcpAt(nettest.Tcp):
    def __init__(self, addr, port, log):
        nettest.Session.__init__(self, log)
        import socket
        self.s = socket.create_connection((addr, port), timeout=10)


def main(net, args):
    out = os.path.join(net.run, 'test')
    os.makedirs(out, exist_ok=True)
    t = Multi(net, out)
    url = None
    if '--url' in args:
        url = args[args.index('--url') + 1]
    H = {h.id: h for h in net.hosts if h.active or h.foreign}
    tenex = [h for h in H.values() if h.get('cage') == 'tenex' or (h.foreign and h.get('type') == 'TENEX'
                                                                    and h.get('their_state') == 'active')]
    checks = []
    remote = [m for m in net.machines.values() if m is not net.here and
              any(n.active and n.machine == m.name for n in net.imps + net.hosts)]
    if remote:
        checks.append(('machines', t.t_machines))
    checks.append(('status', t.t_status))
    for m in remote:
        for n in net.imps + net.hosts:
            if n.active and n.machine == m.name and (n.kind == 'imp' or n.get('cage') == 'tenex'):
                checks.append(('remote-console-' + n.id, lambda n=n: t.t_remote_console(n)))
    if net.view.get('sources'):
        checks.append(('view', t.t_view))
    if net.segments:
        checks.append(('foreign-status', t.t_foreign_status))
        f = [n for n in net.hosts if n.foreign] or [n for n in net.imps if n.foreign]
        if f:
            checks.append(('foreign-refused', lambda: t.t_foreign_refused(f[0], url)))
    # TENEX to TENEX by name, across machines or segments (a source of ours
    # whose terminal lines we may use)
    for a in tenex:
        for b in tenex:
            if a is b or a.foreign:
                continue
            if a.machine != b.machine or a.foreign or b.foreign:
                checks.append(('tenex-telnet-%s-%s' % (a.id, b.id), lambda a=a, b=b: t.t_tenex_telnet(a, b)))
                checks.append(('tenex-ftp-%s-%s' % (a.id, b.id), lambda a=a, b=b: t.t_tenex_ftp(a, b)))
    # TELNET and FTP from the Linux host to the hosts elsewhere, mail
    if t.linux:
        for h in H.values():
            if h is t.linux or (h.here and not h.foreign):
                continue
            if h.get('cage') == 'tenex' or h.get('type') == 'TENEX':
                checks.append(('linux-telnet-' + h.id, lambda h=h: t.t_linux_telnet(h)))
                checks.append(('linux-ftp-' + h.id, lambda h=h: t.t_linux_ftp(h, 'GUEST', 'SECRET', '1')))
    # ITS hosts elsewhere (another machine, or a foreign segment such as MIT's):
    # TELNET to them by name from a TENEX of ours and from the Linux host
    its = [h for h in H.values() if (h.get('cage') == 'its' or h.get('type') == 'ITS') and
           ((h.foreign and h.get('their_state') == 'active') or (not h.foreign and not h.here))]
    src = [a for a in tenex if not a.foreign and a.here]
    for b in its:
        if src:
            checks.append(('tenex-telnet-%s-%s' % (src[0].id, b.id), lambda a=src[0], b=b: t.t_tenex_telnet_its(a, b)))
        if t.linux:
            checks.append(('linux-telnet-' + b.id, lambda b=b: t.t_linux_telnet(b)))
    for a in tenex:
        for b in tenex:
            if a is not b and not a.foreign and (a.machine != b.machine or b.foreign) and t.linux:
                checks.append(('mail-%s-%s' % (a.id, b.id), lambda a=a, b=b: t.t_mail(a, b)))
    for m in remote:
        checks.append(('unplug-' + m.name, lambda m=m: t.t_unplug(m.name)))
    extra = {'internal': t.t_internal}
    if '--list' in args:
        for c, _ in checks:
            print(c)
        print('(on request: %s)' % ', '.join(extra))
        return 0
    want = [a for a in args if not a.startswith('-') and a != url]
    for w in want:
        if w in extra:
            checks.append((w, extra[w]))
    t0 = time.time()
    for c, fn in checks:
        if want and c not in want:
            continue
        try:
            fn()
        except Exception as e:
            import traceback
            traceback.print_exc()
            t.result(c, False, 'exception %r' % e)
    n_ok = sum(1 for _, ok in t.results if ok)
    n = sum(1 for _, ok in t.results if ok is not None)
    print('%d/%d PASS in %d s; transcripts in %s' % (n_ok, n, time.time() - t0, out))
    return 0 if n_ok == n else 1
