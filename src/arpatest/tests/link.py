#!/usr/bin/env python3
"""tests/link.py: the line bridge and the rendezvous server on one machine
(arpa test --link).  Every bridge and the server are real processes on
loopback addresses (127.0.0.2, .3, ...); the "IMPs" are UDP sockets of this
test.  No simulator, no NAT (tests/natlink.py builds real NAT and IPv6
firewalls in a user network namespace).  PASS/FAIL lines like arpa test.

IPv6 here is ::1 only (a user cannot add loopback addresses): the two
bridges differ by port alone.  So this covers the dual-stack sockets, the
server's linking of an end's IPv4 and IPv6 registrations, the choice of
IPv6 over IPv4, IPv6-only ends, ends with no common family (and the relay
joining them), listen/connect over IPv6 and the [ADDRESS]:PORT syntax; not
address selection among several addresses, nor any firewall or NAT."""

import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'tools'))
import rendezvous as RV  # noqa: E402

ARPA = os.path.join(REPO, 'arpa')
BASE = int(os.environ.get('LINKTEST_PORT', '27000'))
SECRET = 'ab' * 32
RESULTS = []


def check(name, ok, detail=''):
    RESULTS.append((name, bool(ok)))
    print('%s %s%s' % ('PASS' if ok else 'FAIL', name, ': ' + detail if detail else ''), flush=True)
    return ok


class Env:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix='linktest-')
        self.procs = {}

    def server(self, name='srv', ports=(BASE,), relay=False, key=None, binds=('127.0.0.1',)):
        argv = [sys.executable, os.path.join(REPO, 'tools', 'rendezvous.py')]
        for b in binds:
            argv += ['--bind', b]
        for p in ports:
            argv += ['--port', str(p)]
        if relay:
            argv.append('--relay')
        if key:
            argv += ['--key', key]
        self.procs[name] = subprocess.Popen(argv, stdout=open(os.path.join(self.dir, name + '.log'), 'a'),
                                            stderr=subprocess.STDOUT)
        time.sleep(0.3)

    def bridge(self, name, side, bind, impport, bport, outport, arpa=None, **via):
        cfg = {'line': '2-49', 'imp': [2, 49][side], 'mi': 1, 'peer_imp': [49, 2][side], 'side': side,
               'mode': via.pop('mode', 'rendezvous'), 'id': via.pop('id', 'line-test'),
               'secret': via.pop('secret', SECRET), 'server_key': via.pop('server_key', None),
               'relay': via.pop('relay', False), 'local': True, 'bind': bind, 'out_port': outport,
               'bridge_port': bport, 'imp_port': impport, 'status': os.path.join(self.dir, name + '.status'),
               'ipv6': False}       # (the IPv4 checks stay IPv4: this machine's own IPv6 addresses would win)
        if via.get('ipv6'):
            cfg.update(bind6='::1', addresses6=['::1'])
        cfg.update(via)
        d = os.path.join(self.dir, name)
        os.makedirs(d, exist_ok=True)
        cfg['status'] = os.path.join(d, 'bridge-mi1.status')
        p = os.path.join(d, 'bridge-mi1.json')
        json.dump(cfg, open(p, 'w'))
        self.procs[name] = subprocess.Popen([sys.executable, arpa or ARPA, '_bridge', p], cwd=d,
                                            stderr=open(os.path.join(d, 'err'), 'a'))
        return cfg

    def stop(self, name):
        p = self.procs.pop(name, None)
        if p and p.poll() is None:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()

    def status(self, name):
        try:
            return json.load(open(os.path.join(self.dir, name, 'bridge-mi1.status')))
        except (OSError, ValueError):
            return {}

    def wait(self, name, states, secs=20):
        end = time.time() + secs
        s = {}
        while time.time() < end:
            s = self.status(name)
            if s.get('state') in states and time.time() - s.get('time', 0) < 3:
                return s
            time.sleep(0.25)
        return s

    def close(self):
        for n in list(self.procs):
            self.stop(n)


class FakeImp:
    def __init__(self, port, bridge_port):
        self.port, self.bport = port, bridge_port
        self.open()

    def open(self):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.bind(('127.0.0.1', self.port))
        self.s.connect(('127.0.0.1', self.bport))
        self.s.settimeout(0.2)

    def close(self):
        self.s.close()

    def send(self, b):
        try:
            self.s.send(b)
        except OSError:
            pass

    def drain(self, secs=1.0):
        out = []
        end = time.time() + secs
        while time.time() < end:
            try:
                out.append(self.s.recv(4096))
            except socket.timeout:
                pass
            except OSError:
                time.sleep(0.1)
        return out


def exchange(a, b, tag, n=5):
    """N datagrams each way; how many arrived unchanged."""
    sa = [b'%s A->B %d ' % (tag, i) + os.urandom(20) for i in range(n)]
    sb = [b'%s B->A %d ' % (tag, i) + os.urandom(20) for i in range(n)]
    for x, y in zip(sa, sb):
        a.send(x)
        b.send(y)
        time.sleep(0.05)
    ga, gb = set(a.drain(1.5)), set(b.drain(0.5))
    return sum(1 for x in sa if x in gb), sum(1 for y in sb if y in ga)


def view_files(e, name, segment, hosts=1, pad=0):
    """A bridge's "view" configuration and the out.json it publishes (lib/arpaview.py), in the test's
    directory; returns (cfg, out path, in path)."""
    d = os.path.join(e.dir, 'view-' + name)
    os.makedirs(os.path.join(d, 'in'), exist_ok=True)
    out = os.path.join(d, 'out.json')
    write_out(out, segment, hosts, pad)
    return {'out': out, 'in': os.path.join(d, 'in', 'line-2-49.json'), 'line': '2-49', 'peer_imp': 0,
            'publish': True, 'store': True, 'watch': [], 'regen': None}, out, os.path.join(d, 'in', 'line-2-49.json')


def write_out(out, segment, hosts, pad=0):
    exp = {'format': 'arpanet-zoo-segment', 'segment': segment, 'exported': '2026-11-30T12:00:00',
           'imps': [{'number': 2, 'name': 'IMP 2', 'state': 'active'}],
           'hosts': [{'name': '%s-H%d' % (segment.upper(), i), 'imp': 2, 'host': i % 4, 'state': 'active',
                      'note': os.urandom(pad).hex() if pad else None} for i in range(hosts)],
           'lines': [], 'border': [], 'udp': {}}
    d = {'format': 'arpanet-zoo-view-out', 'segment': segment, 'hop_limit': 4, 'lines': {}, 'relay': [],
         'own': {'segment': segment, 'exported': exp['exported'], 'hash': 'x', 'export': exp}}
    tmp = out + '.tmp'
    json.dump(d, open(tmp, 'w'))
    os.replace(tmp, out)


def read_in(p):
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return {}


def wait_in(p, pred, secs=20):
    end = time.time() + secs
    d = {}
    while time.time() < end:
        d = read_in(p)
        if d and pred(d):
            return d
        time.sleep(0.25)
    return d


def view(e, P):
    """The shared view: descriptions in DESC datagrams between two bridges (lib/arpaview.py)."""
    srv = P + 3
    e.server(ports=(srv,), relay=True)
    ia, ib = FakeImp(P + 80, P + 81), FakeImp(P + 82, P + 83)
    va, oa, ina = view_files(e, 'A', 'sega')
    vb, ob, inb = view_files(e, 'B', 'segb', hosts=3)
    e.bridge('A', 0, '127.0.0.2', P + 80, P + 81, P + 84, server='127.0.0.1:%d' % srv, view=va)
    e.bridge('B', 1, '127.0.0.3', P + 82, P + 83, P + 85, server='127.0.0.1:%d' % srv, view=vb)
    t0 = time.time()
    da = wait_in(ina, lambda d: d.get('bundle', {}).get('from') == 'segb')
    db = wait_in(inb, lambda d: d.get('bundle', {}).get('from') == 'sega')
    check('desc-both-ways', da.get('bundle', {}).get('from') == 'segb' and db.get('bundle', {}).get('from') == 'sega'
          and len(da['bundle']['segments'][0]['export']['hosts']) == 3,
          'A has %s, B has %s after %.1f s' % (da.get('version'), db.get('version'), time.time() - t0))
    x, y = exchange(ia, ib, b'view')
    check('desc-data-unchanged', x == 5 and y == 5, 'IMP datagrams %d/5, %d/5 beside the descriptions' % (x, y))
    v0 = da.get('version')
    t0 = time.time()
    write_out(ob, 'segb', 4)
    da = wait_in(ina, lambda d: d.get('version') != v0)
    sa, sb = e.status('A'), e.status('B')
    check('desc-change-follows', len(da.get('bundle', {}).get('segments', [{}])[0].get('export', {}).get('hosts', []))
          == 4, 'new version %s at A after %.1f s; B: peer has ours %s' % (
              da.get('version'), time.time() - t0, (sb.get('view') or {}).get('peer_has_ours')))
    # many fragments (about 60 KB that zlib cannot shrink much)
    write_out(ob, 'segb', 40, pad=700)
    t0 = time.time()
    v1 = da.get('version')
    da = wait_in(ina, lambda d: d.get('version') != v1, 30)
    sb = e.status('B')
    check('desc-fragments', len(da.get('bundle', {}).get('segments', [{}])[0].get('export', {}).get('hosts', [])) == 40,
          '%d bytes in %s fragments after %.1f s (B sent %s FRAGs)' % (
              da.get('size', 0), (da.get('size', 0) + 1023) // 1024, time.time() - t0,
              (sb.get('view') or {}).get('counters', {}).get('frag_tx')))
    # a forged DESC (made-up MAC) changes nothing
    z = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    z.bind(('127.0.0.9', 0))
    before = e.status('A')['counters']
    b = RV.hdr(RV.T_DESC) + b'\x01' + os.urandom(8) + struct.pack('>Q', 10 ** 9) + bytes([RV.D_OFFER]) + os.urandom(30)
    z.sendto(b + os.urandom(16), ('127.0.0.2', P + 84))
    time.sleep(1.5)
    after = e.status('A')['counters']
    check('desc-forged-ignored', after['bad_mac'] > before['bad_mac'] and read_in(ina).get('version') == da.get('version'),
          'bad_mac +%d' % (after['bad_mac'] - before['bad_mac']))
    z.close()
    # a restart of B: A still has B's description on disk, B gets A's again
    e.stop('B')
    os.unlink(inb)
    e.bridge('B', 1, '127.0.0.3', P + 82, P + 83, P + 85, server='127.0.0.1:%d' % srv, view=vb)
    t0 = time.time()
    db = wait_in(inb, lambda d: d.get('bundle', {}).get('from') == 'sega', 30)
    check('desc-after-restart', db.get('bundle', {}).get('from') == 'sega' and read_in(ina).get('version'),
          'B has A\'s again after %.1f s' % (time.time() - t0))
    e.stop('B')
    # ------------------------------------------------ an older peer: no view (the same as a bridge of the code
    # before the shared view; LINKTEST_OLD_ARPA=path/to/old/arpa runs that one)
    old = os.environ.get('LINKTEST_OLD_ARPA')
    e.bridge('B', 1, '127.0.0.3', P + 82, P + 83, P + 86, server='127.0.0.1:%d' % srv, arpa=old)
    sb = e.wait('B', ['direct'], 30)
    time.sleep(3)
    before = e.status('A')['counters']
    x, y = exchange(ia, ib, b'oldpeer')
    time.sleep(6)
    sa, sb = e.status('A'), e.status('B')
    check('desc-old-peer', x == 5 and y == 5 and sa['counters'].get('desc_tx', 0) == before.get('desc_tx', 0) and
          sb['counters'].get('stranger', 0) == 0 and not (sa.get('view') or {}).get('peer_speaks'),
          '%s B: data %d/%d; A sent it no DESC (desc_tx %d), B strangers %d, A: peer speaks descriptions %s' % (
              'old-code' if old else 'view-less', x, y, sa['counters'].get('desc_tx', 0),
              sb['counters'].get('stranger', 0), (sa.get('view') or {}).get('peer_speaks')))
    e.stop('A')
    e.stop('B')
    # ------------------------------------------------ through the relay (forced): descriptions too
    os.unlink(ina)
    e.bridge('A', 0, '127.0.0.2', P + 80, P + 81, P + 87, server='127.0.0.1:%d' % srv, view=va, relay='force')
    e.bridge('B', 1, '127.0.0.3', P + 82, P + 83, P + 88, server='127.0.0.1:%d' % srv, view=vb, relay='force')
    sa = e.wait('A', ['relayed'], 30)
    da = wait_in(ina, lambda d: d.get('bundle', {}).get('from') == 'segb', 30)
    check('desc-relayed', sa.get('state') == 'relayed' and da.get('bundle', {}).get('from') == 'segb',
          'A %s; description %s' % (sa.get('state'), da.get('version')))
    e.stop('A')
    e.stop('B')
    e.stop('srv')
    ia.close()
    ib.close()


def ipv6(e, P):
    """The IPv6 checks (::1 only: the ends differ by port)."""
    srv = P + 2
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.bind(('::1', 0))
        s.close()
    except OSError as x:
        check('ipv6-loopback', False, 'no IPv6 on loopback here (%s): the IPv6 checks are skipped' % x)
        return
    sys.path.insert(0, os.path.join(REPO, 'lib'))
    import arpalink as L
    def parsed(x):
        try:
            return L.parse_hostport(x)
        except SystemExit:
            return 'refused'
    got = [parsed(x) for x in ('[::1]:4004', '[2001:db8::4]:4005', 'vps.example.org:4004', '192.0.2.1:4004',
                                '2001:db8::4:4004', '[::1]')]
    want = [('::1', 4004), ('2001:db8::4', 4005), ('vps.example.org', 4004), ('192.0.2.1', 4004), 'refused',
            'refused']
    check('ipv6-syntax', got == want, '%s' % got)
    ia, ib = FakeImp(P + 50, P + 60), FakeImp(P + 51, P + 61)
    both = ('127.0.0.1', '::1')
    srvs = ['127.0.0.1:%d' % srv, '[::1]:%d' % srv]
    # ------------------------------------------------ dual stack both: IPv6 is chosen, the server links both
    e.server(ports=(srv, srv + 1), binds=both)
    e.bridge('A', 0, '127.0.0.2', P + 50, P + 60, P + 70, server=srvs, ipv6=True, simulate_firewall=True)
    e.bridge('B', 1, '127.0.0.3', P + 51, P + 61, P + 71, server=srvs, ipv6=True)
    t0 = time.time()
    sa, sb = e.wait('A', ['direct']), e.wait('B', ['direct'])
    time.sleep(2)
    sa, sb = e.status('A'), e.status('B')
    check('ipv6-preferred', sa.get('family') == 6 and sb.get('family') == 6 and
          sa.get('peer') == '[::1]:%d' % (P + 71) and sb.get('peer') == '[::1]:%d' % (P + 70),
          'A %s (%s), B %s (%s) after %.1f s' % (sa.get('state'), sa.get('detail'), sb.get('state'),
                                                 sb.get('detail'), time.time() - t0))
    kinds = {c[0]: c[1] for c in sb.get('candidates', [])}
    check('ipv6-server-links-families', sa.get('public') == '127.0.0.2:%d' % (P + 70) and
          sa.get('public6') == '[::1]:%d' % (P + 70) and kinds.get('[::1]:%d' % (P + 70)) == 'ipv6' and
          kinds.get('127.0.0.2:%d' % (P + 70)) == 'public',
          'A seen as %s and %s; B\'s candidates for A: %s' % (sa.get('public'), sa.get('public6'), kinds))
    x, y = exchange(ia, ib, b'v6')
    check('ipv6-data-both-ways', x == 5 and y == 5, '%d/5 A->B, %d/5 B->A over IPv6 (A tx6 %d, rx6 %d)' % (
        x, y, e.status('A')['counters'].get('tx6', 0), e.status('A')['counters'].get('rx6', 0)))
    # A simulates a stateful firewall: a datagram from where it never sent to does not even reach its checks
    z = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    z.bind(('::1', 0))
    before = e.status('A')['counters']
    for i in range(3):
        z.sendto(b'unsolicited', ('::1', P + 70))
    time.sleep(1.5)
    after = e.status('A')['counters']
    check('ipv6-simulated-firewall', after['fw_drop'] - before['fw_drop'] == 3 and
          after['stranger'] == before['stranger'] and e.status('A').get('state') == 'direct',
          'fw_drop +%d, stranger +%d, A still %s' % (after['fw_drop'] - before['fw_drop'],
                                                    after['stranger'] - before['stranger'], e.status('A')['state']))
    z.close()
    e.stop('A')
    e.stop('B')
    # ------------------------------------------------ IPv6 only, both
    e.bridge('A', 0, '127.0.0.2', P + 50, P + 60, P + 72, server='[::1]:%d' % srv, ipv6=True, ipv4=False)
    e.bridge('B', 1, '127.0.0.3', P + 51, P + 61, P + 73, server='[::1]:%d' % srv, ipv6=True, ipv4=False)
    sa, sb = e.wait('A', ['direct']), e.wait('B', ['direct'])
    x, y = exchange(ia, ib, b'v6only')
    check('ipv6-only', sa.get('family') == 6 and sb.get('family') == 6 and x == 5 and y == 5 and
          sa.get('public') is None and sa.get('families') == [6], 'A %s (%s), families %s; data %d/%d' % (
              sa.get('state'), sa.get('detail'), sa.get('families'), x, y))
    e.stop('A')
    e.stop('B')
    e.stop('srv')
    # ------------------------------------------------ a server over IPv4 only: the IPv6 addresses come
    # from the ends' signed registrations, and IPv6 is still used
    e.server(ports=(srv,), binds=('127.0.0.1',))
    e.bridge('A', 0, '127.0.0.2', P + 50, P + 60, P + 74, server=srvs[0], ipv6=True)
    e.bridge('B', 1, '127.0.0.3', P + 51, P + 61, P + 75, server=srvs[0], ipv6=True)
    sa, sb = e.wait('A', ['direct']), e.wait('B', ['direct'])
    time.sleep(2)
    sa = e.status('A')
    check('ipv6-server-ipv4-only', sa.get('family') == 6 and sa.get('public6') is None,
          'A %s (%s); server sees A only as %s' % (sa.get('state'), sa.get('detail'), sa.get('public')))
    e.stop('A')
    e.stop('B')
    e.stop('srv')
    # ------------------------------------------------ no common family: A IPv6 only, B IPv4 only
    e.server(ports=(srv,), binds=both)
    e.bridge('A', 0, '127.0.0.2', P + 50, P + 60, P + 76, server=srvs, ipv6=True, ipv4=False)
    e.bridge('B', 1, '127.0.0.3', P + 51, P + 61, P + 77, server=srvs)
    sa, sb = e.wait('A', ['no common family']), e.wait('B', ['no common family'])
    x, y = exchange(ia, ib, b'nofam')
    check('no-common-family', sa.get('state') == 'no common family' and sb.get('state') == 'no common family'
          and x == 0, 'A: %s; B: %s' % (sa.get('detail'), sb.get('detail')))
    e.stop('A')
    e.stop('B')
    e.stop('srv')
    # ... the relay joins them (both allow it, the server relays)
    e.server(ports=(srv,), binds=both, relay=True)
    e.bridge('A', 0, '127.0.0.2', P + 50, P + 60, P + 78, server=srvs, ipv6=True, ipv4=False, relay=True)
    e.bridge('B', 1, '127.0.0.3', P + 51, P + 61, P + 79, server=srvs, relay=True)
    sa, sb = e.wait('A', ['relayed'], 30), e.wait('B', ['relayed'], 10)
    x, y = exchange(ia, ib, b'nofamrelay')
    check('no-common-family-relayed', sa.get('state') == 'relayed' and sb.get('state') == 'relayed' and
          x == 5 and y == 5, 'A %s, B %s: data %d/%d through the server (IPv6 in, IPv4 out)' % (
              sa.get('state'), sb.get('state'), x, y))
    e.stop('A')
    e.stop('B')
    e.stop('srv')
    # ------------------------------------------------ listen / connect over IPv6
    e.bridge('A', 0, '127.0.0.2', P + 50, P + 60, P + 80, mode='listen', ipv6=True)
    e.bridge('B', 1, '127.0.0.3', P + 51, P + 61, P + 81, mode='connect', connect='[::1]:%d' % (P + 80),
             ipv6=True)
    sa, sb = e.wait('A', ['direct']), e.wait('B', ['direct'])
    x, y = exchange(ia, ib, b'v6listen')
    check('ipv6-listen-connect', sa.get('family') == 6 and sb.get('family') == 6 and x == 5 and y == 5,
          'A %s (%s), B %s (%s); data %d/%d' % (sa.get('state'), sa.get('detail'), sb.get('state'),
                                                sb.get('detail'), x, y))
    e.stop('A')
    e.stop('B')
    ia.close()
    ib.close()


def conflict(e, P):
    """Two bridges that both register as side 1 of one line (both ends think
    they have the higher IMP number): the server says so, and so do they."""
    srv = P + 3
    ia, ib = FakeImp(P + 52, P + 62), FakeImp(P + 53, P + 63)
    e.server(name='srvc', ports=(srv,))
    e.bridge('A', 1, '127.0.0.2', P + 52, P + 62, P + 82, server='127.0.0.1:%d' % srv)
    e.bridge('B', 1, '127.0.0.3', P + 53, P + 63, P + 83, server='127.0.0.1:%d' % srv)
    sa, sb = e.wait('A', ['conflict'], 25), e.wait('B', ['conflict'], 10)
    log = open(os.path.join(e.dir, 'srvc.log')).read()
    check('side-conflict', sa.get('state') == 'conflict' and sb.get('state') == 'conflict' and 'CONFLICT' in log
          and log.count('CONFLICT') == 1, 'A %s (%s); server log: %s' % (
              sa.get('state'), sa.get('detail'), [l for l in log.splitlines() if 'CONFLICT' in l]))
    e.stop('A')
    e.stop('B')
    e.stop('srvc')
    ia.close()
    ib.close()


def main():
    e = Env()
    P = BASE
    srv = P
    if os.environ.get('LINKTEST_ONLY') == 'view':
        try:
            view(e, P)
        finally:
            e.close()
        bad = [n for n, ok in RESULTS if not ok]
        print('%d/%d PASS%s  (logs in %s)' % (len(RESULTS) - len(bad), len(RESULTS),
                                             '; FAILED: ' + ', '.join(bad) if bad else '', e.dir))
        sys.exit(1 if bad else 0)
    try:
        # ---------------------------------------------------------------- rendezvous, direct
        e.server(ports=(srv, srv + 1))
        ia, ib = FakeImp(P + 10, P + 20), FakeImp(P + 11, P + 21)
        e.bridge('A', 0, '127.0.0.2', P + 10, P + 20, P + 30, server='127.0.0.1:%d' % srv)
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 31, server='127.0.0.1:%d' % srv)
        t0 = time.time()
        sa, sb = e.wait('A', ['direct']), e.wait('B', ['direct'])
        check('rendezvous-direct', sa.get('state') == 'direct' and sb.get('state') == 'direct',
              'A %s (%s), B %s (%s) after %.1f s' % (sa.get('state'), sa.get('detail'), sb.get('state'),
                                                     sb.get('detail'), time.time() - t0))
        check('public-address', sa.get('public') == '127.0.0.2:%d' % (P + 30), 'A as the server sees it: %s' %
              sa.get('public'))
        x, y = exchange(ia, ib, b'one')
        check('data-both-ways', x == 5 and y == 5, '%d/5 A->B, %d/5 B->A, unchanged' % (x, y))

        # ---------------------------------------------------------------- strangers and forgeries
        z = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        z.bind(('127.0.0.9', 0))
        before = e.status('A').get('counters', {})
        aport = ('127.0.0.2', P + 30)
        z.sendto(b'hello, anybody there?', aport)
        z.sendto(RV.hdr(RV.T_DATA) + b'\x01' + os.urandom(8) + struct.pack('>Q', 99) + b'INJECTED' + os.urandom(16),
                 aport)                                        # a DATA datagram with a made-up MAC
        _, key = RV.link_keys(bytes.fromhex('cd' * 32), 'line-test')    # the wrong secret
        b = RV.hdr(RV.T_DATA) + b'\x01' + os.urandom(8) + struct.pack('>Q', 100) + b'INJECTED2'
        z.sendto(b + RV.mac(key, b), aport)
        _, key = RV.link_keys(bytes.fromhex(SECRET), 'line-test')     # the right key, an unknown session
        b = RV.hdr(RV.T_DATA) + b'\x01' + os.urandom(8) + struct.pack('>Q', 101) + b'INJECTED3'
        z.sendto(b + RV.mac(key, b), aport)
        b = RV.hdr(RV.T_DATA) + b'\x00' + os.urandom(8) + struct.pack('>Q', 102) + b'REFLECTED'
        z.sendto(b + RV.mac(key, b), aport)                    # "from" our own side
        got = ia.drain(2.0)
        time.sleep(1.2)
        after = e.status('A').get('counters', {})
        d = {k: after.get(k, 0) - before.get(k, 0) for k in ('stranger', 'bad_mac', 'stale')}
        check('strangers-ignored', not any(b'INJECTED' in g or b'REFLECTED' in g for g in got) and
              d['stranger'] >= 1 and d['bad_mac'] >= 3 and d['stale'] >= 1, 'delivered to the IMP: %d; '
              'counters %s' % (sum(1 for g in got if b'INJ' in g), d))
        st = e.status('A')
        check('stranger-no-move', st.get('peer') == '127.0.0.3:%d' % (P + 31) and st.get('state') == 'direct',
              'peer still %s' % st.get('peer'))

        # ---------------------------------------------------------------- a bridge with the wrong secret
        e.bridge('C', 1, '127.0.0.4', P + 12, P + 22, P + 32, server='127.0.0.1:%d' % srv, secret='cd' * 32)
        # (another secret is another rendezvous id: C never meets A.)  An
        # observer on the path knows the id, though: it registers as side 1
        # with a MAC it cannot make right
        rid, _ = RV.link_keys(bytes.fromhex(SECRET), 'line-test')
        _, badkey = RV.link_keys(bytes.fromhex('cd' * 32), 'line-test')
        im = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        im.bind(('127.0.0.5', 0))
        im.settimeout(1)
        q = RV.make_reg(rid, 1, 0, os.urandom(8), RV.ms(), [], badkey)
        im.sendto(q, ('127.0.0.1', srv))
        ck = im.recv(2000)
        im.sendto(RV.make_reg(rid, 1, 0, os.urandom(8), RV.ms(), [], badkey, ck[21:37]), ('127.0.0.1', srv))
        time.sleep(6)
        sa, sc = e.status('A'), e.status('C')
        x, y = exchange(ia, ib, b'two')
        check('bad-hmac-ignored', sa.get('state') == 'direct' and sa.get('peer') == '127.0.0.3:%d' % (P + 31) and
              sc.get('state') != 'direct' and x == 5 and y == 5 and sa['counters'].get('bad_mac', 0) > d['bad_mac'],
              'A %s to %s, bad_mac %d; impostor C %s; data %d/%d' % (sa.get('state'), sa.get('peer'),
              sa['counters'].get('bad_mac', 0), sc.get('state'), x, y))
        e.stop('C')

        # ---------------------------------------------------------------- the peer restarts (new port too)
        e.stop('B')
        time.sleep(1)
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 33, server='127.0.0.1:%d' % srv)
        t0 = time.time()
        sb = e.wait('B', ['direct'])
        time.sleep(1.5)
        sa = e.status('A')
        x, y = exchange(ia, ib, b'three')
        check('peer-restart', sb.get('state') == 'direct' and sa.get('state') == 'direct' and
              sa.get('peer') == '127.0.0.3:%d' % (P + 33) and sa['counters'].get('peer_restarts') == 1 and
              x == 5 and y == 5, 'B direct after %.1f s from a new port; A peer %s, restarts %s; data %d/%d' % (
                  time.time() - t0, sa.get('peer'), sa['counters'].get('peer_restarts'), x, y))

        # ---------------------------------------------------------------- the server restarts
        e.stop('srv')
        time.sleep(2)
        x, y = exchange(ia, ib, b'four')
        check('server-down-line-stays', e.status('A').get('state') == 'direct' and x == 5 and y == 5,
              'with the server gone: A %s, data %d/%d' % (e.status('A').get('state'), x, y))
        e.stop('B')
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 34, server='127.0.0.1:%d' % srv)
        time.sleep(5)
        sb = e.status('B')
        waiting = sb.get('state')
        e.server(ports=(srv, srv + 1))
        t0 = time.time()
        sb = e.wait('B', ['direct'], 25)
        x, y = exchange(ia, ib, b'five')
        check('server-restart', waiting != 'direct' and sb.get('state') == 'direct' and x == 5 and y == 5,
              'B restarted while the server was down: %s; server back: B direct after %.1f s; data %d/%d' % (
                  waiting, time.time() - t0, x, y))

        # ---------------------------------------------------------------- the IMP restarts
        ia.close()
        ib.send(b'while A is down')
        time.sleep(1)
        ia.open()
        x, y = exchange(ia, ib, b'six')
        check('imp-restart', x == 5 and y == 5 and e.status('A').get('state') == 'direct',
              'IMP A closed and opened again: data %d/%d' % (x, y))

        # ---------------------------------------------------------------- peer silent: dead, then punching again
        e.procs['B'].send_signal(signal.SIGSTOP)
        sa = e.wait('A', ['punching'], 25)
        e.procs['B'].send_signal(signal.SIGCONT)
        sa2 = e.wait('A', ['direct'], 20)
        check('peer-silent-repunch', sa.get('state') == 'punching' and sa2.get('state') == 'direct',
              'B stopped: A %s (%s); B continued: A %s' % (sa.get('state'), sa.get('detail'), sa2.get('state')))
        e.stop('A')
        e.stop('B')

        # ---------------------------------------------------------------- relay
        e.stop('srv')
        e.server(ports=(srv,), relay=True)
        e.bridge('A', 0, '127.0.0.2', P + 10, P + 20, P + 30, server='127.0.0.1:%d' % srv, relay='force')
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 31, server='127.0.0.1:%d' % srv, relay='force')
        sa, sb = e.wait('A', ['relayed']), e.wait('B', ['relayed'])
        x, y = exchange(ia, ib, b'seven')
        c = e.status('A').get('counters', {})
        check('relay', sa.get('state') == 'relayed' and sb.get('state') == 'relayed' and x == 5 and y == 5 and
              c.get('peer_tx', 0) == 0 and c.get('relay_tx', 0) > 0,
              'A %s: %s; data %d/%d; direct datagrams sent %d, relayed %d' % (
                  sa.get('state'), sa.get('detail'), x, y, c.get('peer_tx', 0), c.get('relay_tx', 0)))
        e.stop('A')
        e.stop('B')
        # one side forces the relay, the other does not allow it: nothing through
        e.bridge('A', 0, '127.0.0.2', P + 10, P + 20, P + 30, server='127.0.0.1:%d' % srv, relay='force')
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 31, server='127.0.0.1:%d' % srv)
        time.sleep(6)
        x, y = exchange(ia, ib, b'sevenb')
        sb = e.status('B')
        check('relay-needs-both', sb.get('state') != 'relayed' and x == 0 and
              sb['counters'].get('relay_refused', 0) > 0, 'B (no relay in its via) %s, refused %d relayed '
              'datagrams; A->B %d' % (sb.get('state'), sb['counters'].get('relay_refused', 0), x))
        e.stop('A')
        e.stop('B')
        # relay asked for, but the server does not relay
        e.stop('srv')
        e.server(ports=(srv,))
        e.bridge('A', 0, '127.0.0.2', P + 10, P + 20, P + 30, server='127.0.0.1:%d' % srv, relay='force')
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 31, server='127.0.0.1:%d' % srv, relay='force')
        time.sleep(6)
        x, y = exchange(ia, ib, b'eight')
        sa = e.status('A')
        check('no-relay-without-server-relay', sa.get('state') != 'relayed' and x == 0 and
              sa.get('relay_offered') is False, 'A %s (%s), data %d/%d' % (sa.get('state'), sa.get('detail'), x, y))
        e.stop('A')
        e.stop('B')
        e.stop('srv')

        # ---------------------------------------------------------------- server key
        e.server(ports=(srv,), key='opensesame')
        e.bridge('A', 0, '127.0.0.2', P + 10, P + 20, P + 30, server='127.0.0.1:%d' % srv)
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 31, server='127.0.0.1:%d' % srv)
        time.sleep(5)
        s1 = e.status('A')
        e.stop('A')
        e.stop('B')
        e.bridge('A', 0, '127.0.0.2', P + 10, P + 20, P + 30, server='127.0.0.1:%d' % srv, server_key='opensesame')
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 31, server='127.0.0.1:%d' % srv, server_key='opensesame')
        s2 = e.wait('A', ['direct'])
        check('server-key', s1.get('state') == 'waiting for peer' and s1.get('public') is None and
              s2.get('state') == 'direct', 'without the key: %s (%s); with it: %s' % (
                  s1.get('state'), s1.get('detail'), s2.get('state')))
        e.stop('A')
        e.stop('B')
        e.stop('srv')

        # ---------------------------------------------------------------- listen / connect
        e.bridge('A', 0, '127.0.0.2', P + 10, P + 20, P + 40, mode='listen')
        time.sleep(1)
        s1 = e.status('A')
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 31, mode='connect', connect='127.0.0.2:%d' % (P + 40))
        sa, sb = e.wait('A', ['direct']), e.wait('B', ['direct'])
        x, y = exchange(ia, ib, b'nine')
        check('listen-connect', s1.get('state') == 'waiting for peer' and sa.get('state') == 'direct' and
              sb.get('state') == 'direct' and x == 5 and y == 5,
              'A first %s (%s); then A %s from %s, B %s; data %d/%d' % (s1.get('state'), s1.get('detail'),
              sa.get('state'), sa.get('peer'), sb.get('state'), x, y))
        e.stop('B')
        e.bridge('B', 1, '127.0.0.3', P + 11, P + 21, P + 35, mode='connect', connect='127.0.0.2:%d' % (P + 40))
        sa = e.wait('A', ['direct'])
        time.sleep(2)
        sa = e.status('A')
        x, y = exchange(ia, ib, b'ten')
        check('listen-peer-moves', sa.get('peer') == '127.0.0.3:%d' % (P + 35) and x == 5 and y == 5,
              'the connecting side restarted from another port: A peer %s, data %d/%d' % (sa.get('peer'), x, y))
        # the amplification check: no answer to an unconfirmed address is larger than the question
        z2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        z2.bind(('127.0.0.9', 0))
        z2.settimeout(1)
        e.server(ports=(srv,), relay=True)
        rid, key = RV.link_keys(bytes.fromhex(SECRET), 'x')
        q = RV.make_reg(rid, 0, 1, os.urandom(8), RV.ms(), [], key)
        z2.sendto(q, ('127.0.0.1', srv))
        a1 = z2.recv(2000)
        pr = RV.make_probe(os.urandom(8))
        z2.sendto(pr, ('127.0.0.1', srv))
        a2 = z2.recv(2000)
        z2.sendto(pr[:20], ('127.0.0.1', srv))
        try:
            a3 = z2.recv(2000)
        except socket.timeout:
            a3 = b''
        # a flood from one address: the rate limit
        n = 0
        for i in range(400):
            z2.sendto(pr, ('127.0.0.1', srv))
        time.sleep(0.5)
        try:
            while True:
                z2.recv(2000)
                n += 1
        except socket.timeout:
            pass
        check('no-amplification', len(a1) < len(q) and RV.ptype(a1) == RV.T_COOKIE and len(a2) < len(pr) and
              not a3 and n < 200, 'REG %d bytes -> COOKIE %d; PROBE %d -> SEEN %d; short probe -> nothing; '
              '400 probes at once -> %d answers' % (len(q), len(a1), len(pr), len(a2), n))
        e.stop('A')
        e.stop('B')
        e.stop('srv')
        view(e, P)
        ipv6(e, P)
        conflict(e, P)
    finally:
        e.close()
    bad = [n for n, ok in RESULTS if not ok]
    if not bad:
        import shutil
        shutil.rmtree(e.dir, ignore_errors=True)
    print('%d/%d PASS%s  (logs in %s)' % (len(RESULTS) - len(bad), len(RESULTS),
                                         '; FAILED: ' + ', '.join(bad) if bad else '', e.dir))
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
