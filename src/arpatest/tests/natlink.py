#!/usr/bin/env python3
"""tests/natlink.py: joining lines through real NAT, without root.

Runs itself in a user namespace (unshare -Urnm: needs unprivileged user
namespaces) and builds a small internet of network namespaces there:

    hA 10.0.1.2 --- nA (NAT) 198.51.100.2 ---\\
    hA2 10.0.3.2 --/                          inet 198.51.100.1, .5; the rendezvous server 203.0.113.1
    hB 10.0.2.2 --- nB (NAT) 198.51.100.6 ---/

The NAT routers are Linux netfilter: MASQUERADE ("cone": the mapping
keeps the port for every destination, replies only from where we sent to)
or MASQUERADE --random-fully ("symmetric": a new random port for every
destination).

The same world has IPv6 (documentation prefix 2001:db8::/32): hA
2001:db8:1::2, hA2 2001:db8:3::2, hB 2001:db8:2::2, the server
2001:db8:ff::1, routed by the same routers WITHOUT any translation; each
router has a stateful ip6tables firewall on its WAN side (in: replies only,
ESTABLISHED,RELATED; everything else dropped), which is what a home router
does with IPv6.  The IPv6 scenarios: both behind such firewalls while their
IPv4 NATs are symmetric (punching works over IPv6 only), the firewall
open (the control for arpa link test's "filtering"), one side without IPv6
(IPv4 as before), the server reachable over IPv4 only (the IPv6 addresses
come from the signed registrations), no common family.  In every host a line bridge (arpa _bridge) and a fake IMP
(a UDP socket of this program, or with --imps a real H316 with the IMP
program) as in arpa.  Scenarios: cone-cone, symmetric-cone (punching fails;
the relay), symmetric-symmetric with relay, two hosts behind one NAT
(local candidates; and without them, i.e. hairpinning), arpa link test's
NAT estimate behind each kind.

    python3 tests/natlink.py [--imps H316 IMPDIR] [--work DIR] [SCENARIO...]
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARPA = os.path.join(REPO, 'arpa')
SECRET = '5a' * 32
SRV = ('203.0.113.1', 4004)      # the server's IPv4 address (on inet's loopback)
SRV6 = ('2001:db8:ff::1', 4004)  # ... and its IPv6 address
V6 = {'hA': '2001:db8:1::2', 'hA2': '2001:db8:3::2', 'hB': '2001:db8:2::2'}
RESULTS = []


def sh(cmd, ns=None, check=True):
    argv = (['ip', 'netns', 'exec', ns] if ns else []) + ['sh', '-c', cmd]
    r = subprocess.run(argv, capture_output=True, text=True)
    if check and r.returncode:
        raise SystemExit('FAILED: %s%s: %s' % ('[%s] ' % ns if ns else '', cmd, r.stderr.strip()))
    return r.stdout


def check(name, ok, detail=''):
    RESULTS.append((name, bool(ok)))
    print('%s %s%s' % ('PASS' if ok else 'FAIL', name, ': ' + detail if detail else ''), flush=True)


def topology():
    sh('mount -t tmpfs none /run')
    for n in ('nA', 'nB', 'hA', 'hA2', 'hB'):
        sh('ip netns add %s' % n)
        sh('ip link set lo up', n)
    sh('ip link set lo up')
    def veth(a, an, b, bn):
        sh('ip link add %s type veth peer name %s' % (an, bn))
        if a:
            sh('ip link set %s netns %s' % (an, a))
        if b:
            sh('ip link set %s netns %s' % (bn, b))
    veth(None, 'vA', 'nA', 'wan')
    veth(None, 'vB', 'nB', 'wan')
    veth('nA', 'lan', 'hA', 'eth0')
    veth('nA', 'lan2', 'hA2', 'eth0')
    veth('nB', 'lan', 'hB', 'eth0')
    sh('ip addr add 198.51.100.1/30 dev vA && ip link set vA up && ip addr add 198.51.100.5/30 dev vB && '
       'ip link set vB up && echo 1 > /proc/sys/net/ipv4/ip_forward && ip addr add %s/32 dev lo' % SRV[0])
    for n, wan, gw, lans in (('nA', '198.51.100.2/30', '198.51.100.1', (('lan', '10.0.1.1/24'), ('lan2', '10.0.3.1/24'))),
                             ('nB', '198.51.100.6/30', '198.51.100.5', (('lan', '10.0.2.1/24'),))):
        c = 'ip addr add %s dev wan && ip link set wan up && ip route add default via %s && ' \
            'echo 1 > /proc/sys/net/ipv4/ip_forward' % (wan, gw)
        for dev, a in lans:
            c += ' && ip addr add %s dev %s && ip link set %s up' % (a, dev, dev)
        sh(c, n)
    for h, a, gw in (('hA', '10.0.1.2/24', '10.0.1.1'), ('hA2', '10.0.3.2/24', '10.0.3.1'),
                     ('hB', '10.0.2.2/24', '10.0.2.1')):
        sh('ip addr add %s dev eth0 && ip link set eth0 up && ip route add default via %s' % (a, gw), h)
    # IPv6: routed, no translation anywhere
    sh('echo 1 > /proc/sys/net/ipv6/conf/all/forwarding && ip -6 addr add 2001:db8:a::1/64 dev vA nodad && '
       'ip -6 addr add 2001:db8:b::1/64 dev vB nodad && ip -6 addr add %s/128 dev lo nodad && '
       'ip -6 route add 2001:db8:1::/64 via 2001:db8:a::2 && ip -6 route add 2001:db8:3::/64 via 2001:db8:a::2 && '
       'ip -6 route add 2001:db8:2::/64 via 2001:db8:b::2' % SRV6[0])
    sh('echo 1 > /proc/sys/net/ipv6/conf/all/forwarding && ip -6 addr add 2001:db8:a::2/64 dev wan nodad && '
       'ip -6 route add default via 2001:db8:a::1 && ip -6 addr add 2001:db8:1::1/64 dev lan nodad && '
       'ip -6 addr add 2001:db8:3::1/64 dev lan2 nodad', 'nA')
    sh('echo 1 > /proc/sys/net/ipv6/conf/all/forwarding && ip -6 addr add 2001:db8:b::2/64 dev wan nodad && '
       'ip -6 route add default via 2001:db8:b::1 && ip -6 addr add 2001:db8:2::1/64 dev lan nodad', 'nB')
    for h, gw in (('hA', '2001:db8:1::1'), ('hA2', '2001:db8:3::1'), ('hB', '2001:db8:2::1')):
        v6(h, True, gw)
    # (neighbour discovery once, so that the first datagrams of a test are not lost to it)
    for h in ('hA', 'hA2', 'hB'):
        sh('ping -6 -c1 -W2 %s; ping -c1 -W2 %s' % (SRV6[0], SRV[0]), h, check=False)


def v6(host, on, gw=None):
    """Give HOST its global IPv6 address and route, or take them away."""
    gw = gw or V6[host].rsplit(':', 1)[0] + ':1'
    if on:
        sh('ip -6 addr add %s/64 dev eth0 nodad && ip -6 route add default via %s' % (V6[host], gw), host)
    else:
        sh('ip -6 route del default; ip -6 addr del %s/64 dev eth0' % V6[host], host, check=False)


def fw6(router, kind):
    """The router's IPv6 firewall: 'stateful' (in from the WAN: replies only) or 'open'."""
    c = 'mount -t tmpfs none /run; ip6tables -F FORWARD'
    if kind == 'stateful':
        c += ' && ip6tables -A FORWARD -i wan -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT && ' \
             'ip6tables -A FORWARD -i wan -j DROP'
    sh(c, router)


def nat(router, kind):
    c = 'mount -t tmpfs none /run; iptables -t nat -F; iptables -t nat -A POSTROUTING -o wan -j MASQUERADE%s' % (
        ' --random-fully' if kind == 'symmetric' else '')
    sh(c, router)


class Run:
    def __init__(self, work, imps=None):
        self.work, self.imps = work, imps
        self.procs = []
        self.shift = 0          # every scenario its own ports: no mapping of the previous one is reused

    def start(self, argv, ns=None, log=None, cwd=None):
        full = (['ip', 'netns', 'exec', ns] if ns else []) + argv
        p = subprocess.Popen(full, stdout=open(log, 'a') if log else subprocess.DEVNULL, stderr=subprocess.STDOUT,
                             cwd=cwd)
        self.procs.append(p)
        return p

    def stop_all(self):
        for p in self.procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in self.procs:
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        self.procs = []

    def server(self, relay=False, v6=False, v4=True):
        # (bound to its address: unbound, its answers to B would come from .5)
        argv = [sys.executable, os.path.join(REPO, 'tools', 'rendezvous.py'), '--port', '4004', '--port', '4005']
        if v4:
            argv += ['--bind', SRV[0]]
        if v6:
            argv += ['--bind', SRV6[0]]
        if relay:
            argv.append('--relay')
        self.start(argv, log=os.path.join(self.work, 'server.log'))
        time.sleep(0.5)

    def end(self, name, ns, side, imp, peer, relay=False, local=True, mode='rendezvous', **kw):
        d = os.path.join(self.work, name)
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        cfg = {'line': '2-49', 'imp': imp, 'mi': 1, 'peer_imp': peer, 'side': side, 'mode': mode,
               'server': '%s:%d' % SRV, 'id': 'line-2-49-nat', 'secret': SECRET, 'relay': relay, 'local': local,
               'ipv6': False,       # (the IPv4 scenarios stay IPv4; the IPv6 ones say ipv6=True)
               'bind': '0.0.0.0', 'out_port': 16000 + 100 + imp + self.shift, 'bridge_port': 15000 + 100 + imp,
               'imp_port': 11000 + 100 + imp, 'status': os.path.join(d, 'bridge-mi1.status')}
        # the "internet" here is one router: TTL 2 passes our NAT and dies there
        cfg['punch_ttl'] = 2
        cfg.update(kw)
        if cfg.get('ipv6'):
            cfg['server'] = ['%s:%d' % SRV, '[%s]:%d' % SRV6]
        json.dump(cfg, open(os.path.join(d, 'bridge-mi1.json'), 'w'))
        self.start([sys.executable, ARPA, '_bridge', os.path.join(d, 'bridge-mi1.json')], ns, cwd=d,
                   log=os.path.join(d, 'err'))
        if self.imps:
            h316, code = self.imps
            conf = os.path.join(d, 'imp.simh')
            open(conf, 'w').write('do %s/impconfig.simh\nset imp num=%d\ndo %s/impcode.simh\nset hi1 disabled\n'
                                  'set mi1 enabled\nattach -u mi1 %d:127.0.0.1:%d\ngo\n' % (
                                      code, imp, code, cfg['imp_port'], cfg['bridge_port']))
            env = 'H316_STATUS=%s H316_STATUS_MEM=165:64' % os.path.join(d, 'status')
            self.start(['sh', '-c', 'cd %s && %s exec %s %s </dev/null' % (d, env, h316, conf)], ns,
                       log=os.path.join(d, 'imp.log'))
        else:
            self.start([sys.executable, os.path.abspath(__file__), 'fakeimp', str(cfg['imp_port']),
                        str(cfg['bridge_port']), name, os.path.join(d, 'got')], ns)
        return d

    def status(self, name):
        try:
            return json.load(open(os.path.join(self.work, name, 'bridge-mi1.status')))
        except (OSError, ValueError):
            return {}

    def wait(self, names, states, secs):
        end = time.time() + secs
        while time.time() < end:
            ss = [self.status(n) for n in names]
            if all(s.get('state') in states for s in ss):
                return ss
            time.sleep(0.5)
        return [self.status(n) for n in names]

    def got(self, name):
        """What the IMP at NAME received: (count, from whom) for fake IMPs,
        the IMP's modem receive counter and route table for real ones."""
        d = os.path.join(self.work, name)
        if self.imps:
            rx, routes = 0, []
            try:
                for l in open(os.path.join(d, 'status')):
                    w = l.split()
                    if w and w[0] == 'mi1':
                        rx = int(dict(zip(w[1::2], w[2::2])).get('rx', 0))
                    if w and w[0] == 'mem' and w[1] == '165':
                        routes = [i for i, x in enumerate(w[2:]) if not int(x, 8) & 0o100000]
            except OSError:
                pass
            return rx, routes
        try:
            return json.load(open(os.path.join(d, 'got')))
        except (OSError, ValueError):
            return [0, []]


def fakeimp(port, bport, name, out):
    """A stand-in for an IMP: a datagram every 0.2 s to the bridge, and
    what comes back counted in OUT."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(('127.0.0.1', int(port)))
    s.connect(('127.0.0.1', int(bport)))
    s.settimeout(0.2)
    n, got, frm = 0, 0, set()
    while True:
        n += 1
        try:
            s.send(b'IMP %s datagram %d' % (name.encode(), n))
        except OSError:
            pass
        try:
            b = s.recv(2000)
            got += 1
            frm.add(b.split()[1].decode())
        except (socket.timeout, OSError, IndexError):
            pass
        if n % 5 == 0:
            with open(out + '.tmp', 'w') as f:
                json.dump([got, sorted(frm)], f)
            os.replace(out + '.tmp', out)
        time.sleep(0.2)


def flows(r, a, b, secs=4):
    """Does traffic flow both ways now? (counts grow at both IMPs)"""
    g1 = r.got(a)[0], r.got(b)[0]
    time.sleep(secs)
    g2 = r.got(a)[0], r.got(b)[0]
    return g2[0] > g1[0] and g2[1] > g1[1], (g2[0] - g1[0], g2[1] - g1[1])


def linktest6(ns, firewall):
    out = sh('ARPA_RUN=%s %s %s link test --json --server [%s]:%d' % (
        os.environ.get('NAT_ARPA_RUN', '/tmp'), sys.executable, ARPA, SRV6[0], SRV6[1]), ns)
    r = json.loads(out)
    r6 = [x for x in r['servers'] if x['family'] == 6]
    r6 = r6[0] if r6 else {}
    want = 'replies only' if firewall == 'stateful' else 'open'
    check('link-test-ipv6-%s' % firewall, r6.get('translated') is False and r6.get('port_preserving') is True and
          r6.get('mapping') == 'endpoint-independent' and r6.get('filtering') == want,
          '%s: %s' % (', '.join('%s->%s' % (x['local_port'], x['seen_as']) for x in r6.get('answers', [])),
                      r6.get('verdict')))


def linktest(ns, kind):
    out = sh('ARPA_RUN=%s %s %s link test --json --server %s:%d' % (os.environ.get('NAT_ARPA_RUN', '/tmp'),
                                                                     sys.executable, ARPA, SRV[0], SRV[1]), ns)
    r = json.loads(out)
    want = 'endpoint-independent' if kind == 'cone' else 'endpoint-dependent'
    check('link-test-%s' % kind, r.get('mapping') == want and r.get('nat') is True,
          '%s: %s' % (', '.join('%s->%s' % (x['local_port'], x['seen_as']) for x in r['answers']), r['verdict']))


def scenario(r, name, natA, natB, relay, expect, local=True, hosts=('hA', 'hB'), secs=40, family=None,
             fw=None, srv6=False, srv4=True, kwA=None, kwB=None, **kw):
    nat('nA', natA)
    nat('nB', natB)
    for router, k in zip(('nA', 'nB'), fw or ('open', 'open')):
        fw6(router, k)
    r.shift += 1000
    r.server(relay=bool(relay), v6=srv6, v4=srv4)
    a, b = 'A', 'B'
    r.end(a, hosts[0], 0, 2, 49, relay=relay, local=local, **dict(kw, **(kwA or {})))
    r.end(b, hosts[1], 1, 49, 2, relay=relay, local=local, **dict(kw, **(kwB or {})))
    t0 = time.time()
    if expect == 'punching':
        # a failure must last: never through during all of SECS
        through = []
        end = time.time() + secs
        while time.time() < end:
            ss = [r.status(a), r.status(b)]
            through += [x.get('state') for x in ss if x.get('state') in ('direct', 'relayed')]
            time.sleep(0.5)
        if through:
            ss = [{'state': 'through at some time: %s' % through[0]}] * 2
    else:
        ss = r.wait([a, b], [expect], secs)
    took = time.time() - t0
    time.sleep(6 if r.imps else 1)
    ok_flow, n = flows(r, a, b, 8 if r.imps else 4)
    detail = 'A %s (%s) / B %s (%s) after %.0f s; traffic %s %s' % (
        ss[0].get('state'), ss[0].get('detail'), ss[1].get('state'), ss[1].get('detail'), took,
        'flows both ways' if ok_flow else 'DOES NOT FLOW', n)
    want_flow = expect in ('direct', 'relayed')
    routed = True
    if r.imps:
        # the IMPs' own routing tables: each reaches the other over the line
        end = time.time() + (60 if want_flow else 0)
        while time.time() < end and not (49 in r.got(a)[1] and 2 in r.got(b)[1]):
            time.sleep(1)
        routed = (49 in r.got(a)[1] and 2 in r.got(b)[1]) == want_flow
        detail += '; IMP 2 reaches %s, IMP 49 reaches %s (%.0f s)' % (r.got(a)[1], r.got(b)[1], time.time() - t0)
        ss = [r.status(a), r.status(b)] if want_flow else ss
    fams = [s.get('family') for s in ss]
    if family:
        detail += '; family %s' % fams
    check(name, all(s.get('state') == expect for s in ss) and ok_flow == want_flow and routed and
          (family is None or fams == [family, family]), detail)
    print('      A public %s, peer %s; B public %s, peer %s; A counters %s' % (
        ss[0].get('public'), ss[0].get('peer'), ss[1].get('public'), ss[1].get('peer'),
        {k: v for k, v in (ss[0].get('counters') or {}).items() if v}), flush=True)
    r.stop_all()
    time.sleep(0.5)


def inside(args):
    imps = None
    work = '/tmp/natlink'
    which = []
    it = iter(args)
    for x in it:
        if x == '--imps':
            imps = (next(it), next(it))
        elif x == '--work':
            work = next(it)
        else:
            which.append(x)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    topology()
    r = Run(work, imps)
    all_ = ['linktest', 'cone-cone', 'cone-cone-no-low-ttl', 'symmetric-cone', 'symmetric-cone-relay', 'symmetric-symmetric-relay',
            'one-nat-local', 'one-nat-hairpin',
            'linktest6', 'v6-firewalls-symmetric4', 'v6-one-side-without', 'v6-server-ipv4-only', 'v6-no-common-family',
            'v6-no-common-family-relay']
    ST = ('stateful', 'stateful')
    V6KW = {'ipv6': True}
    for s in which or all_:
        if s == 'linktest':
            nat('nA', 'cone')
            nat('nB', 'symmetric')
            r.server()
            linktest('hA', 'cone')
            linktest('hB', 'symmetric')
            r.stop_all()
        elif s == 'cone-cone':
            scenario(r, s, 'cone', 'cone', False, 'direct')
        elif s == 'cone-cone-no-low-ttl':
            # the control: without the low-TTL start both ends open the NAT
            # at the same moment, and the first round fails (the race the
            # low TTL is for)
            scenario(r, s, 'cone', 'cone', False, 'punching', secs=14, punch_ttl=64)
        elif s == 'symmetric-cone':
            scenario(r, s, 'symmetric', 'cone', False, 'punching', secs=60)
        elif s == 'symmetric-cone-relay':
            scenario(r, s, 'symmetric', 'cone', True, 'relayed')
        elif s == 'symmetric-symmetric-relay':
            scenario(r, s, 'symmetric', 'symmetric', True, 'relayed')
        elif s == 'one-nat-local':
            scenario(r, s, 'cone', 'cone', False, 'direct', hosts=('hA', 'hA2'))
        elif s == 'one-nat-hairpin':
            scenario(r, s, 'cone', 'cone', False, 'punching', local=False, hosts=('hA', 'hA2'), secs=30)
        elif s == 'linktest6':
            # IPv6 to the server: not translated, port kept; and whether the router's firewall lets in a
            # datagram that is not a reply (it must not when stateful: the control that the firewall is real)
            nat('nA', 'symmetric')
            for k in ('stateful', 'open'):
                fw6('nA', k)
                r.server(v6=True)
                linktest6('hA', k)
                r.stop_all()
        elif s == 'v6-firewalls-symmetric4':
            # the owner's case: symmetric IPv4 NAT on both sides (punching over IPv4 fails, as
            # symmetric-cone shows), IPv6 behind stateful firewalls: direct over IPv6
            scenario(r, s, 'symmetric', 'symmetric', False, 'direct', family=6, fw=ST, srv6=True, **V6KW)
        elif s == 'v6-one-side-without':
            # B has no IPv6 at all (no address, no route): what IPv4 gives, here cone-cone: direct over IPv4
            v6('hB', False)
            try:
                scenario(r, s, 'cone', 'cone', False, 'direct', family=4, fw=ST, srv6=True, **V6KW)
            finally:
                v6('hB', True)
        elif s == 'v6-server-ipv4-only':
            # the server has no IPv6: the ends still learn each other's IPv6 addresses from their
            # signed registrations, and punch over IPv6 (symmetric IPv4 NATs: it is the only way)
            scenario(r, s, 'symmetric', 'symmetric', False, 'direct', family=6, fw=ST, srv6=False, **V6KW)
        elif s == 'v6-no-common-family':
            # A uses IPv6 only, B has none: said so, not "punching" for ever
            v6('hB', False)
            try:
                scenario(r, s, 'cone', 'cone', False, 'no common family', fw=ST, srv6=True, secs=20,
                         kwA={'ipv6': True, 'ipv4': False}, kwB={'ipv6': True})
            finally:
                v6('hB', True)
        elif s == 'v6-no-common-family-relay':
            # ... and the relay joins them (IPv6 in, IPv4 out of the server)
            v6('hB', False)
            try:
                scenario(r, s, 'cone', 'cone', True, 'relayed', fw=ST, srv6=True,
                         kwA={'ipv6': True, 'ipv4': False}, kwB={'ipv6': True})
            finally:
                v6('hB', True)
    bad = [n for n, ok in RESULTS if not ok]
    print('%d/%d PASS%s (work %s)' % (len(RESULTS) - len(bad), len(RESULTS), '; FAILED: ' + ', '.join(bad)
                                     if bad else '', work))
    return 1 if bad else 0


def main():
    if sys.argv[1:2] == ['fakeimp']:
        return fakeimp(*sys.argv[2:6])
    if sys.argv[1:2] == ['--inside']:
        sys.exit(inside(sys.argv[2:]))
    rc = subprocess.call(['unshare', '-Urnm', sys.executable, os.path.abspath(__file__), '--inside'] + sys.argv[1:])
    sys.exit(rc)


if __name__ == '__main__':
    main()
