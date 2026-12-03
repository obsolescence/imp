"""arpalink: joining lines through NAT (doc/design.md, "Joining lines through NAT").

A modem line whose description has "via" does not go from IMP to IMP
directly: each of our IMPs on it talks UDP over loopback to a small line
bridge (`arpa _bridge CONFIG`, one process per line end, started and stopped
with the IMP), and the bridge owns the outward sockets, one per address
family (IPv4, IPv6).  The bridges of the two ends find each other

  * through a rendezvous server ("via": {"rendezvous": "HOST:PORT" or a list
    of them, "id": ID}): both register (over each family they have), learn
    every address the other has (its IPv6 addresses, its public IPv4
    address:port as the server sees it, its local IPv4 address for two
    machines behind one router), and punch: both send to all of them until
    they hear each other, IPv6 preferred.  With "relay": true and a server
    started with --relay, the traffic goes through the server when punching
    fails ("relayed" in arpa status);
  * or directly, when one side can be reached: "via": {"listen": PORT} there,
    "via": {"connect": "HOST:PORT"} on the other (HOST a name, an IPv4
    address or an IPv6 address in brackets).

Every datagram between the bridges carries an HMAC with the line's key
(from its secret, which `arpa link new` makes and which lives only in the
gitignored links.local.json); the payload is the IMP's datagram, unchanged.

The protocol itself is in tools/rendezvous.py (which is also the server, and
is self-contained so that it can be copied alone to a rented machine).  This
file needs only it, not the rest of arpa, for the bridge and for
`python3 arpalink.py test TOKEN --imp N` (a test peer on a machine without
arpanet-zoo: copy both files).
"""

import base64
import binascii
import ipaddress
import json
import os
import random
import select
import socket
import struct
import subprocess
import sys
import time

try:
    import arpazoo as Z
    _TOOLS = os.path.join(Z.REPO, 'tools')
except ImportError:          # alone, next to rendezvous.py (a test peer)
    Z = None
    _TOOLS = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, _TOOLS)
import rendezvous as RV  # noqa: E402

DEAD = 15          # s without an authenticated datagram from the peer: it is gone, punch again
KEEPALIVE = 2.0    # s between PEER datagrams once the line is through (the NAT mappings stay open)
FAST = 0.5         # s between PEER datagrams while punching (the first FAST_FOR seconds)
FAST_FOR = 12
RELAY_AFTER = 12   # s of punching without success before the relay is used (when allowed)
SERVER_DEAD = 30   # s without an answer from the server: it is unreachable
REG_WAIT, REG_UP = 4, 10   # s between registrations while waiting / once through
# Punching goes in rounds (both ends start one when the server tells them of
# each other, so they keep step): first LOW_FOR seconds of datagrams with a
# small TTL, which open our own NAT's mapping but die before the other end's
# NAT (otherwise the first datagram to arrive there, before that end has sent
# anything, leaves an "unreplied" entry in a Linux-style NAT that makes it
# give the other end's own datagrams another port, and both sides then wait
# for each other for ever); then ordinary datagrams until ROUND; if the line
# is not through by then, QUIET seconds of silence (such stale NAT entries
# time out after 30 s) and a new round.
LOW_FOR, ROUND, QUIET = 2.0, 15.0, 35.0
PUNCH_TTL = 3      # passes a home router (and a second NAT in the house), not the internet
SWITCH = 3.0       # s: the peer's chosen address silent this long, another one it sends from is taken
UPGRADE = 6.0      # s after first hearing the peer: still try its better candidates (IPv6 over IPv4)
ADDR_EVERY = 5.0   # s between looks at our own IPv6 addresses (they come and go: privacy addresses)
MAX_V6 = 8         # IPv6 addresses registered at most
FW_IDLE = 120      # s: --simulate-firewall forgets a destination we have not sent to for this long

TOKEN_PREFIX = 'azlink1:'


def die(msg):
    if Z:
        Z.die(msg)
    raise SystemExit('arpa: ' + msg)


# ---------------------------------------------------------------------------
# links.local.json: the secrets (never in git: *.local.json is ignored)

def links_path():
    return os.environ.get('ARPA_LINKS') or os.path.join(Z.REPO if Z else '.', 'links.local.json')


def load_links():
    try:
        with open(links_path()) as f:
            d = json.load(f)
    except FileNotFoundError:
        return {'links': {}}
    except ValueError as e:
        die('%s: %s' % (links_path(), e))
    d.setdefault('links', {})
    return d


def save_links(d):
    p = links_path()
    tmp = p + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(d, f, indent=1)
        f.write('\n')
    os.replace(tmp, p)


# ---------------------------------------------------------------------------
# Addresses

fam = RV.family
fmt = RV.fmt_addr
norm = RV.norm_addr


def parse_hostport(s, what='address'):
    """(host, port) of HOST:PORT, IPV4:PORT or [IPV6]:PORT."""
    s = str(s).strip()
    if s.startswith('['):
        h, sep, rest = s[1:].partition(']')
        if not sep or not h or not rest.startswith(':') or not rest[1:].isdigit():
            die('%s %r: give [IPV6-ADDRESS]:PORT' % (what, s))
        return h, int(rest[1:])
    h, _, p = s.rpartition(':')
    if not h or not p.isdigit():
        die('%s %r: give HOST:PORT (an IPv6 address in brackets: [2001:db8::1]:4004)' % (what, s))
    if ':' in h:
        die('%s %r: write an IPv6 address in brackets: [%s]:%s' % (what, s, h, p))
    return h, int(p)


def entries(v):
    """A "rendezvous" or "connect" value: one HOST:PORT or a list of them."""
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    return [str(v)]


def resolve(entry, families=(4, 6)):
    """[(ip, port)] of HOST:PORT: every address of a name (A and AAAA) in
    FAMILIES, IPv6 first; [] when it does not resolve."""
    h, p = parse_hostport(entry)
    try:
        ai = socket.getaddrinfo(h, p, 0, socket.SOCK_DGRAM)
    except (OSError, UnicodeError):
        return []
    out = []
    for f, _, _, _, sa in ai:
        if f not in (socket.AF_INET, socket.AF_INET6):
            continue
        a = norm(sa[:2])
        if fam(a) in families and a not in out:
            out.append(a)
    out.sort(key=lambda a: -fam(a))
    return out


def usable_v6(ip):
    """A global IPv6 address worth giving the other end: not link-local,
    not a unique local address (fc00::/7: two machines in one house have
    the local IPv4 candidate), not loopback, multicast, site-local or
    IPv4-mapped."""
    try:
        a = ipaddress.IPv6Address(ip.split('%')[0])
    except ValueError:
        return False
    return not (a.is_link_local or a.is_loopback or a.is_multicast or a.is_unspecified or a.is_site_local or
                a in ipaddress.ip_network('fc00::/7') or a.ipv4_mapped is not None)


def source_toward(toward, family=4):
    """The address the kernel would send from toward TOWARD (no datagram is
    sent); None if there is no route."""
    try:
        s = socket.socket(socket.AF_INET6 if family == 6 else socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((toward, 9))
            return norm(s.getsockname()[:2])[0]
        finally:
            s.close()
    except OSError:
        return None


def local_ip(toward):
    return source_toward(toward, 4)


def own_ipv6(toward=None):
    """[{addr, temporary, deprecated, preferred}] this machine's usable global
    IPv6 addresses, best first: the one the kernel sends from toward TOWARD
    (a server, or any global address), then the stable ones, temporary
    (privacy) addresses, deprecated ones last.  From /proc/net/if_inet6 on
    Linux, `ifconfig` elsewhere (the BSDs, macOS)."""
    found = {}
    try:
        with open('/proc/net/if_inet6') as f:
            for line in f:
                w = line.split()
                if len(w) < 5:
                    continue
                ip = str(ipaddress.IPv6Address(bytes.fromhex(w[0])))
                fl = int(w[4], 16)
                if fl & (0x40 | 0x08):          # tentative, DAD failed
                    continue
                found[ip] = {'temporary': bool(fl & 0x01), 'deprecated': bool(fl & 0x20)}
    except (OSError, ValueError):
        try:
            out = subprocess.run(['ifconfig', '-a'], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ''
        for line in out.splitlines():
            w = line.split()
            if len(w) >= 2 and w[0] == 'inet6':
                ip = w[1].split('%')[0]
                if 'tentative' in w or 'duplicated' in w or 'detached' in w:
                    continue
                try:
                    ip = str(ipaddress.IPv6Address(ip))
                except ValueError:
                    continue
                found[ip] = {'temporary': 'temporary' in w, 'deprecated': 'deprecated' in w}
    pref = source_toward(toward or '2001:db8::1', 6)
    out = [dict(v, addr=a, preferred=a == pref) for a, v in found.items() if usable_v6(a)]
    if pref and usable_v6(pref) and pref not in found:
        out.append({'addr': pref, 'temporary': False, 'deprecated': False, 'preferred': True})
    out.sort(key=lambda x: (not x['preferred'], x['deprecated'], x['temporary'], x['addr']))
    return out


def v6_label(x):
    return ', '.join([k for k in ('preferred', 'temporary', 'deprecated') if x.get(k)] or ['stable'])


KINDS = {'ipv6': 'an IPv6 address it registered', 'ipv6-seen': 'its IPv6 address as the server sees it',
         'public': 'its public IPv4 address as the server sees it', 'local': 'its local IPv4 address',
         'fixed': 'the address given', 'seen': 'where its datagrams come from'}


def rank(a, kind):
    """Lower is better: IPv6 (no NAT on the way), then the LAN, then
    public IPv4 (through NAT)."""
    if fam(a) == 6:
        return 0
    return 1 if kind == 'local' else 2


# ---------------------------------------------------------------------------
# "via"

def check_via(via, where):
    """Die on a malformed "via"."""
    if not isinstance(via, dict):
        die('%s: "via" must be an object' % where)
    modes = [k for k in ('rendezvous', 'listen', 'connect') if k in via]
    if len(modes) != 1:
        die('%s: "via" needs exactly one of "rendezvous", "listen", "connect"' % where)
    if 'id' not in via or not isinstance(via['id'], str) or not via['id']:
        die('%s: "via" needs an "id" (the line\'s name both ends agree on: arpa link new)' % where)
    if 'secret' in via:
        die('%s: no "secret" in a description: it belongs into links.local.json (arpa link new / add)' % where)
    if via.get('relay') not in (None, False, True, 'force'):
        die('%s: "relay" is true, false or "force"' % where)
    for k in ('ipv4', 'ipv6', 'local'):
        if via.get(k) not in (None, True, False):
            die('%s: via.%s is true or false' % (where, k))
    if via.get('ipv4') is False and via.get('ipv6') is False:
        die('%s: via.ipv4 and via.ipv6 both false: no way out' % where)
    m = modes[0]
    if m in ('rendezvous', 'connect'):
        v = via[m]
        if isinstance(v, (list, tuple)):
            if not v:
                die('%s: via.%s is an empty list' % (where, m))
        elif not isinstance(v, str):
            die('%s: via.%s is "HOST:PORT" or a list of them' % (where, m))
        for e in entries(v):
            parse_hostport(e, '%s: via.%s' % (where, m))
    elif not isinstance(via['listen'], int):
        die('%s: via.listen is a UDP port number' % where)
    return m


def via_public(via):
    """The parts of a "via" that may be shown or exported (no secrets)."""
    return {k: v for k, v in via.items() if k not in ('secret', 'server_key', '_file', '_files')}


# ---------------------------------------------------------------------------
# The bridge.

class Bridge:
    """One end of a joining line: IMP <-> (loopback) <-> bridge <-> (the
    world, IPv4 and IPv6) <-> the other end's bridge.  CFG (the file arpa
    gen writes): line, imp, peer_imp, side, mode, server (one HOST:PORT or a
    list), id, secret, relay, local, ipv4, ipv6, bind, bind6, addresses6,
    out_port, bridge_port, imp_port (None: no IMP, for arpa link test),
    status, simulate_firewall."""

    def __init__(self, cfg, log=None):
        self.cfg = cfg
        self.log_fn = log
        self.events = []
        self.mode = cfg['mode']
        self.side = int(cfg['side'])
        secret = binascii.unhexlify(cfg['secret'])
        self.rid, self.key = RV.link_keys(secret, cfg['id'])
        sk = cfg.get('server_key')
        self.server_key = sk.encode() if sk else None
        self.relay_cfg = cfg.get('relay') or False
        self.session = os.urandom(8)
        self.sts = RV.ms()
        self.seq = 0
        self.t0 = time.time()
        # the outward sockets: one per family, the same port number where it can be
        self.socks = {}
        self.no6 = None             # why there is no IPv6 socket
        port = int(cfg.get('out_port') or 0)
        if cfg.get('ipv4', True) is not False:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind((cfg.get('bind') or '0.0.0.0', port))
            self.socks[4] = s
        if cfg.get('ipv6', True) is not False:
            p6 = port or (self.socks[4].getsockname()[1] if 4 in self.socks else 0)
            try:
                s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                try:
                    s.bind((cfg.get('bind6') or '::', p6))
                except OSError:
                    if port or not p6:
                        raise
                    s.bind((cfg.get('bind6') or '::', 0))     # (a random port taken over IPv6: another one)
                self.socks[6] = s
            except OSError as e:
                self.no6 = str(e)
                if 4 not in self.socks:
                    raise
        self.ports = {f: s.getsockname()[1] for f, s in self.socks.items()}
        self.out_port = self.ports.get(4) or self.ports.get(6)
        self.ttl0 = {}
        for f, s in self.socks.items():
            try:
                self.ttl0[f] = s.getsockopt(*((socket.IPPROTO_IP, socket.IP_TTL) if f == 4 else
                                               (socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS)))
            except OSError:
                self.ttl0[f] = 64
        self.imp = None
        if cfg.get('imp_port'):
            self.imp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.imp.bind(('127.0.0.1', int(cfg['bridge_port'])))
            self.imp.connect(('127.0.0.1', int(cfg['imp_port'])))
        # the servers: every address of every entry, over the families we have
        self.srv = {}               # (ip, port) -> {cookie, rx, you, relay, peer, seen}
        self.server_name = ', '.join(entries(cfg.get('server') or ''))
        if self.mode == 'rendezvous':
            self.resolve_servers()
        self.fixed = []
        if self.mode == 'connect':
            for e in entries(cfg['connect']):
                self.fixed += [a for a in resolve(e, tuple(self.socks)) if a not in self.fixed]
        self.public = {}            # family -> our address as the server sees it
        self.confirmed = False
        self.next_reg = 0
        self.peer_registered = False
        # the peer
        self.cands = []             # [(addr, kind)] the other end can perhaps be reached at
        self.unusable = []          # ... of those, the ones of a family we have no socket for
        self.cands_t = 0
        self.pblob_cands = []       # the addresses its signed registration lists
        self.heard = {}             # addr -> last authenticated datagram directly from there
        self.tried = {}             # addr -> datagrams we sent there
        self.psess = None
        self.psts = 0
        self.pmax = 0
        self.precent = set()
        self.paddr = None           # where we send to (where its authenticated datagrams come from)
        self.pkind = None
        self.t_first = 0            # when we first heard it (since it was lost)
        self.t_direct = 0           # last authenticated datagram directly from it (at paddr)
        self.t_relay = 0            # ... through the relay
        self.t_hears_direct = 0     # last time it said it hears us directly
        self.t_hears_relay = 0
        self.relaying = self.relay_cfg == 'force'
        self.next_peer = 0
        self.round_t = 0            # when the present punching round began
        self.rounds = 0
        self.psess_reg = None       # the other end's session as its registration says
        self.punch_ttl = int(cfg.get('punch_ttl') or PUNCH_TTL)
        self.state, self.detail, self.since = None, '', time.time()
        self.fw = {} if cfg.get('simulate_firewall') else None    # destination -> last time we sent there
        self.c = dict.fromkeys(('imp_rx', 'imp_tx', 'imp_drop', 'peer_rx', 'peer_tx', 'relay_rx', 'relay_tx',
                                'srv_rx', 'srv_tx', 'bad_mac', 'stranger', 'replay', 'stale', 'peer_restarts',
                                'moves', 'relay_refused', 'fw_drop', 'rx4', 'rx6', 'tx4', 'tx6', 'desc_rx',
                                'desc_tx'), 0)
        self.next_status = 0
        self.imp_seq = 0                # our own numbering of datagrams to the IMP (renumber)
        self.local = cfg.get('local', True)
        # our own addresses, given to the other end
        toward = [a[0] for a in list(self.srv) + self.fixed if fam(a) == 4]
        lip = cfg.get('local_address') or (local_ip(toward[0] if toward else '192.0.2.1') if 4 in self.socks
                                           else None)
        self.local_cands = [(lip, self.ports[4])] if self.local and lip and not lip.startswith('127.') else []
        if self.local and lip and lip.startswith('127.') and (cfg.get('bind') or '').startswith('127.'):
            self.local_cands = [(cfg['bind'], self.ports[4])]      # (tests on one machine)
        self.v6 = []                # [{addr, temporary, deprecated, preferred}]
        self.next_addr = 0
        self.look_v6(time.time(), first=True)
        if self.no6 and cfg.get('ipv6') is True:
            self.event('no IPv6: %s' % self.no6)
        # the shared view (lib/arpaview.py): our description to the peer, its to us, in DESC datagrams --
        # only when the peer's PEER datagrams say it speaks them (an older bridge never gets one)
        self.view = None
        if cfg.get('view'):
            try:
                import arpaview
            except ImportError:         # (alone, as a test peer: no view)
                arpaview = None
            if arpaview:
                self.view = arpaview.DescLink(self, cfg['view'])

    # -- bookkeeping
    def event(self, msg):
        self.events.append([time.strftime('%H:%M:%S'), msg])
        del self.events[:-12]
        if self.log_fn:
            self.log_fn(msg)

    def resolve_servers(self):
        new = []
        for e in entries(self.cfg.get('server') or []):
            new += [a for a in resolve(e, tuple(self.socks)) if a not in new]
        if not new:
            if not self.srv:
                self.event('cannot resolve %s (for %s)' % (self.server_name, '/'.join(
                    'IPv%d' % f for f in sorted(self.socks))))
            return
        for a in list(self.srv):
            if a not in new:
                del self.srv[a]
        for a in new:
            self.srv.setdefault(a, {'cookie': b'', 'rx': None, 'you': None, 'relay': False, 'peer': False,
                                    'seen': []})

    def look_v6(self, now, first=False):
        """Our usable global IPv6 addresses (they change: privacy addresses
        rotate, a network comes and goes): a change is registered at once."""
        self.next_addr = now + ADDR_EVERY
        if 6 not in self.socks:
            return
        if self.cfg.get('addresses6') is not None:
            v6 = [{'addr': norm((a, 0))[0], 'temporary': False, 'deprecated': False, 'preferred': i == 0}
                  for i, a in enumerate(self.cfg['addresses6'])]
        else:
            b6 = self.cfg.get('bind6') or '::'
            if b6 != '::':
                v6 = [{'addr': norm((b6, 0))[0], 'temporary': False, 'deprecated': False, 'preferred': True}] \
                    if usable_v6(b6) else []
            else:
                toward = [a[0] for a in list(self.srv) + self.fixed if fam(a) == 6]
                v6 = own_ipv6(toward[0] if toward else None)
        v6 = v6[:MAX_V6]
        if [x['addr'] for x in v6] != [x['addr'] for x in self.v6] and not first:
            self.event('our IPv6 addresses changed: %s' % (', '.join(x['addr'] for x in v6) or 'none'))
            self.next_reg = now
        self.v6 = v6

    def my_cands(self):
        """What our registration gives the other end: IPv6 addresses (with
        our IPv6 port), our local IPv4 address."""
        return [(x['addr'], self.ports[6]) for x in self.v6] + self.local_cands

    def renumber(self, d):
        """Give a datagram for our IMP a sequence number of our own.

        The H316 simulator numbers its datagrams (header: "H316", sequence,
        count, flags) and throws away any whose number is below the one it
        expects; a restarted sender starts again at 0, and only the datagram
        numbered 0 itself makes the receiver start again too.  Across a bridge
        that datagram is easily lost (the IMP sends it before the line is
        through), and then the receiver discards everything the restarted IMP
        sends until its numbers have caught up with the old ones: the line
        stays down for as long as the other IMP had been up before.  So the
        bridge counts for itself: its first datagram to the IMP has number 0,
        whatever the far IMP is at.
        """
        if len(d) < 8 or d[:4] != b'H316':
            return d
        n = self.imp_seq
        self.imp_seq = (n + 1) & 0xffffffff
        return d[:4] + struct.pack('>I', n) + d[8:]

    def sendto(self, b, addr, counter, ttl=None):
        f = fam(addr)
        s = self.socks.get(f)
        if s is None:
            return
        opt = (socket.IPPROTO_IP, socket.IP_TTL) if f == 4 else (socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS)
        try:
            if ttl:
                s.setsockopt(opt[0], opt[1], ttl)
            s.sendto(b, addr)
            self.c[counter] += 1
            self.c['tx%d' % f] += 1
            if self.fw is not None:
                self.fw[addr] = time.time()
        except OSError:
            pass
        finally:
            if ttl:
                try:
                    s.setsockopt(opt[0], opt[1], self.ttl0.get(f, 64))
                except OSError:
                    pass

    def new_round(self, now, why):
        self.round_t = now
        self.rounds += 1
        self.next_peer = now

    def phase(self, now):
        """'low', 'normal' or 'quiet': where the present punching round is."""
        t = now - self.round_t
        if t < LOW_FOR and self.mode == 'rendezvous':
            return 'low'
        if t < ROUND:
            return 'normal'
        if t < ROUND + QUIET:
            return 'quiet'
        return 'next'

    def srv_ok(self, now, a=None):
        if a is not None:
            st = self.srv.get(a)
            return bool(st and st['rx'] is not None and now - st['rx'] < SERVER_DEAD)
        return any(self.srv_ok(now, x) for x in self.srv)

    # -- datagrams of ours
    def next_seq(self):
        self.seq += 1
        return self.seq

    def peer_pkt(self, now):
        flags = (RV.P_HEAR_DIRECT if now - self.t_direct < DEAD else 0) | \
            (RV.P_HEAR_RELAY if now - self.t_relay < DEAD else 0) | (RV.P_DESC if self.view else 0)
        b = RV.hdr(RV.T_PEER) + bytes([self.side]) + self.session + struct.pack(
            '>QQQ', self.sts, RV.ms(), self.next_seq()) + bytes([flags]) + (self.psess or b'\0' * 8)
        return b + RV.mac(self.key, b)

    def data_pkt(self, payload):
        b = RV.hdr(RV.T_DATA) + bytes([self.side]) + self.session + struct.pack('>Q', self.next_seq()) + payload
        return b + RV.mac(self.key, b)

    def peer_reachable(self, now):
        """Something sent to the peer now gets there (as far as we know)."""
        return bool((self.paddr and now - self.t_direct < DEAD) or (self.relaying and self.relay_both(now)))

    def send_desc(self, op, body):
        """A DESC datagram (lib/arpaview.py) the way the IMP's datagrams go."""
        now = time.time()
        b = RV.hdr(RV.T_DESC) + bytes([self.side]) + self.session + struct.pack('>Q', self.next_seq()) + \
            bytes([op]) + body
        b += RV.mac(self.key, b)
        if self.direct_both(now) or (not self.relaying and self.paddr and now - self.t_direct < DEAD):
            self.sendto(b, self.paddr, 'desc_tx')
        elif self.relaying and self.peer_registered:
            self.c['desc_tx'] += 1
            self.via_relay(b, now)
        elif self.paddr:
            self.sendto(b, self.paddr, 'desc_tx')

    def relay_server(self, now):
        """The server we relay through: one that offers it and answers (IPv4 first)."""
        ok = [a for a in self.srv if self.srv[a]['relay'] and self.srv_ok(now, a)]
        ok.sort(key=fam)
        return ok[0] if ok else None

    def via_relay(self, inner, now):
        a = self.relay_server(now)
        if a:
            self.sendto(RV.hdr(RV.T_RELAY) + self.rid + bytes([self.side]) + inner, a, 'relay_tx')

    def register(self, now):
        if not self.srv:
            self.resolve_servers()
        flags = RV.F_RELAY if self.relay_cfg else 0
        for a, st in self.srv.items():
            b = RV.make_reg(self.rid, self.side, flags, self.session, self.sts, self.my_cands(), self.key,
                            st['cookie'], self.server_key)
            self.sendto(b, a, 'srv_tx')

    # -- the state
    def direct_both(self, now):
        return now - self.t_direct < DEAD and now - self.t_hears_direct < DEAD

    def relay_both(self, now):
        return now - self.t_relay < DEAD and now - self.t_hears_relay < DEAD

    def fams(self):
        """The families we can reach anybody over: IPv4 if we have the
        socket; IPv6 only with a global address (or one the server saw: NAT66)."""
        return {f for f in self.socks if f == 4 or self.v6 or self.public.get(6)}

    def usable(self):
        return [(a, k) for a, k in self.cands if fam(a) in self.fams()]

    def families_text(self, fams):
        return ' and '.join('IPv%d' % f for f in sorted(fams, reverse=True)) or 'none'

    def judge(self, now):
        srv_ok = self.srv_ok(now)
        if self.direct_both(now):
            st = 'direct'
            d = 'over IPv%d to %s' % (fam(self.paddr), fmt(self.paddr))
            if self.mode == 'rendezvous':
                d += ' (%s candidate)' % self.pkind
                if not srv_ok:
                    d += '; server %s not answering (not needed now)' % self.server_name
        elif self.relaying and self.relay_both(now):
            st = 'relayed'
            d = 'through the rendezvous server %s: ALL TRAFFIC GOES THROUGH IT' % fmt(self.relay_server(now) or
                                                                                    next(iter(self.srv), None))
        elif self.mode == 'rendezvous' and not srv_ok and now - self.t0 > SERVER_DEAD and \
                now - max(self.t_direct, self.t_relay) > DEAD:
            st = 'dead'
            d = 'rendezvous server %s not answering for %s' % (self.server_name, '%d s' % (now - max(
                [x['rx'] for x in self.srv.values() if x['rx']] or [self.t0])) if any(
                x['rx'] for x in self.srv.values()) else 'ever (over %s)' % self.families_text(self.socks))
        elif any(x.get('conflict') for a, x in self.srv.items() if self.srv_ok(now, a)):
            st = 'conflict'
            d = 'the server sees another bridge register as this same end (side %d: the %s IMP number of line ' \
                '%s) from elsewhere: both ends think they are IMP %s? Or this line runs twice here. Side 0 is ' \
                'the lower IMP number' % (self.side, 'lower' if self.side == 0 else 'higher', self.cfg.get('line'),
                                          self.cfg.get('imp'))
        elif now - self.t_direct < DEAD:
            st = 'punching'
            d = 'hear the peer at %s; it does not hear us yet' % fmt(self.paddr)
        elif self.cands and not self.usable() and not (self.relaying and self.peer_registered):
            st = 'no common family'
            d = 'the other end has only %s (%s), we only %s%s' % (
                self.families_text({fam(a) for a, k in self.cands}), ', '.join(fmt(a) for a, k in self.cands),
                self.families_text(self.fams()), '; waiting for the relay' if self.relay_cfg else
                ': no direct way (a relay could join them)')
        elif self.cands or (self.relaying and self.peer_registered):
            st = 'punching'
            ph = self.phase(now)
            d = 'trying %s for %d s (round %d%s)%s' % (
                ', '.join('%s (%s)' % (fmt(a), k) for a, k in self.usable()) or 'the relay', now - self.cands_t,
                self.rounds, {'low': ', TTL %d' % self.punch_ttl, 'quiet': ', quiet until the next'}.get(ph, ''),
                '; relay asked for' if self.relaying else '')
        else:
            st = 'waiting for peer'
            if self.mode == 'rendezvous':
                d = ('registered with %s, the other end is not there' % self.server_name) if srv_ok else \
                    'waiting for the rendezvous server %s' % self.server_name
            elif self.mode == 'listen':
                d = 'listening on UDP %s for the other end' % ', '.join(
                    'IPv%d %d' % (f, p) for f, p in sorted(self.ports.items(), reverse=True))
            elif not self.fixed:
                d = 'cannot resolve %s (for %s)' % (self.cfg.get('connect'), self.families_text(self.socks))
            else:
                d = 'sending to %s, no answer' % ', '.join(fmt(a) for a in self.fixed)
        if st != self.state:
            self.event('state %s: %s' % (st, d))
            self.state, self.since = st, now
        self.detail = d

    def path(self, now):
        return 'direct' if self.direct_both(now) else ('relay' if self.relaying and self.relay_both(now) else None)

    def status(self, now):
        p = self.path(now)
        return {'pid': os.getpid(), 'time': now, 'line': self.cfg.get('line'), 'imp': self.cfg.get('imp'),
                'mi': self.cfg.get('mi'), 'peer_imp': self.cfg.get('peer_imp'), 'side': self.side,
                'mode': self.mode, 'server': self.cfg.get('server'), 'connect': self.cfg.get('connect'),
                'id': self.cfg['id'], 'relay_allowed': self.relay_cfg,
                'relay_offered': any(x['relay'] for x in self.srv.values()),
                'state': self.state, 'detail': self.detail, 'since': self.since,
                'path': p, 'family': fam(self.paddr) if p == 'direct' else None,
                'families': sorted(self.socks, reverse=True), 'no_ipv6': self.no6,
                'local': ', '.join('%s' % fmt((self.cfg.get('bind6') or '::', pt) if f == 6 else
                                              (self.cfg.get('bind') or '0.0.0.0', pt))
                                   for f, pt in sorted(self.ports.items(), reverse=True)),
                'ports': {str(f): pt for f, pt in self.ports.items()},
                'local_candidates': [fmt(a) for a in self.my_cands()],
                'ipv6_addresses': [dict(x) for x in self.v6],
                'public': fmt(self.public.get(4)), 'public6': fmt(self.public.get(6)),
                'servers': [{'address': fmt(a), 'family': fam(a), 'answering': self.srv_ok(now, a),
                             'sees_us_as': fmt(x['you']), 'relay': x['relay']} for a, x in self.srv.items()],
                'peer': fmt(self.paddr), 'peer_kind': self.pkind,
                'candidates': [[fmt(a), k, round(now - self.heard[a], 1) if a in self.heard else None,
                                fam(a) in self.fams()] for a, k in self.cands],
                'heard': round(now - max(self.t_direct, self.t_relay), 1) if max(self.t_direct, self.t_relay) else None,
                'server_heard': round(now - max(x['rx'] for x in self.srv.values() if x['rx']), 1)
                if any(x['rx'] for x in self.srv.values()) else None,
                'simulate_firewall': self.fw is not None,
                'imp_port': self.cfg.get('imp_port'), 'bridge_port': self.cfg.get('bridge_port'),
                'counters': dict(self.c), 'events': self.events,
                'view': self.view.status(now) if self.view else None, 'config': self.cfg.get('_sha')}

    def write_status(self, now):
        p = self.cfg.get('status')
        if not p:
            return
        tmp = p + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.status(now), f)
        os.replace(tmp, p)

    # -- receiving
    def from_imp(self, b, now):
        self.c['imp_rx'] += 1
        if self.direct_both(now) or (not self.relaying and self.paddr and now - self.t_direct < DEAD):
            self.sendto(self.data_pkt(b), self.paddr, 'peer_tx')
        elif self.relaying and self.peer_registered:
            self.via_relay(self.data_pkt(b), now)
        elif self.paddr:
            self.sendto(self.data_pkt(b), self.paddr, 'peer_tx')
        else:
            self.c['imp_drop'] += 1

    def accept_seq(self, sess, seq):
        if sess != self.psess:
            return False
        if seq > self.pmax:
            self.pmax = seq
            self.precent.add(seq)
            if len(self.precent) > 256:
                self.precent = {s for s in self.precent if s > self.pmax - 128}
            return True
        if seq <= self.pmax - 128 or seq in self.precent:
            return False
        self.precent.add(seq)
        return True

    def kind_of(self, a):
        k = dict(self.cands).get(a)
        if k:
            return k
        return 'fixed' if a in self.fixed else 'seen'

    def learned(self, src, relayed, now):
        if relayed:
            self.t_relay = now
            return
        self.heard[src] = now
        if src != self.paddr:
            k = self.kind_of(src)
            cur = self.paddr
            # take it: the first we hear; one better than the present (IPv6 over IPv4); the present silent
            # (both ends choose by the same order, so they come to the same path); for listen/connect
            # (no candidates) whatever it sends from (it may move)
            if cur is None or now - self.heard.get(cur, 0) > SWITCH or rank(src, k) < rank(cur, self.pkind) or \
                    self.mode != 'rendezvous':
                self.event('peer at %s (%s, IPv%d)' % (fmt(src), k, fam(src)) if cur is None else
                           'peer now at %s (%s, IPv%d), was %s' % (fmt(src), k, fam(src), fmt(cur)))
                if cur is not None:
                    self.c['moves'] += 1
                else:
                    self.t_first = now
                self.paddr, self.pkind = src, k
            else:
                return                  # heard there too; we stay where we are
        self.t_direct = now

    def from_peer(self, b, src, relayed, now):
        t = RV.ptype(b)
        if t == RV.T_PEER:
            if len(b) != 4 + 1 + 8 + 24 + 1 + 8 + RV.MACLEN:
                self.c['stranger'] += 1
                return
            if not RV.ok_mac(self.key, b[:-RV.MACLEN], b[-RV.MACLEN:]):
                self.c['bad_mac'] += 1
                return
            side, sess = b[4], b[5:13]
            sts, ts, seq = struct.unpack('>QQQ', b[13:37])
            flags, heard = b[37], b[38:46]
            if side == self.side:
                self.c['bad_mac'] += 1          # our own datagram reflected back
                return
            if not RV.fresh(ts, now):
                self.c['stale'] += 1
                return
            newsess = sess != self.psess
            if sess != self.psess:
                if self.psess is not None and sts <= self.psts:
                    self.c['stale'] += 1        # an older session of the peer (a replay)
                    return
                if self.psess is not None:
                    self.c['peer_restarts'] += 1
                    self.event('the other end restarted (new session)')
                    if not relayed and src != self.paddr:
                        self.paddr = None       # it may come from anywhere now: take where it is
                        self.heard = {}
                self.psess, self.psts, self.pmax, self.precent = sess, sts, 0, set()
                self.t_hears_direct = self.t_hears_relay = 0
            if not self.accept_seq(sess, seq):
                self.c['replay'] += 1
                return
            self.c['relay_rx' if relayed else 'peer_rx'] += 1
            self.learned(src, relayed, now)
            if self.view:
                self.view.on_peer_flags(flags, newsess)
            if heard == self.session:
                if flags & RV.P_HEAR_DIRECT:
                    self.t_hears_direct = now
                if flags & RV.P_HEAR_RELAY:
                    self.t_hears_relay = now
            if not relayed and now - self.t_hears_direct > 1 and self.next_peer > now + 0.2:
                self.next_peer = now        # answer at once: the punching then finishes in one round trip
        elif t == RV.T_DATA:
            if len(b) < 4 + 1 + 8 + 8 + RV.MACLEN:
                self.c['stranger'] += 1
                return
            if not RV.ok_mac(self.key, b[:-RV.MACLEN], b[-RV.MACLEN:]):
                self.c['bad_mac'] += 1
                return
            side, sess, seq = b[4], b[5:13], struct.unpack('>Q', b[13:21])[0]
            if side == self.side:
                self.c['bad_mac'] += 1
                return
            if sess != self.psess:
                self.c['stale'] += 1            # wait for its PEER datagram (sent every 2 s)
                return
            if not self.accept_seq(sess, seq):
                self.c['replay'] += 1
                return
            self.c['relay_rx' if relayed else 'peer_rx'] += 1
            self.learned(src, relayed, now)
            if self.imp:
                try:
                    self.imp.send(self.renumber(b[21:-RV.MACLEN]))
                    self.c['imp_tx'] += 1
                except OSError:
                    pass                        # the IMP is not running (yet): it will be
        elif t == RV.T_DESC and self.view:
            if len(b) < 4 + 1 + 8 + 8 + 1 + RV.MACLEN or len(b) > RV.MAXPKT:
                self.c['stranger'] += 1
                return
            if not RV.ok_mac(self.key, b[:-RV.MACLEN], b[-RV.MACLEN:]):
                self.c['bad_mac'] += 1
                return
            side, sess, seq = b[4], b[5:13], struct.unpack('>Q', b[13:21])[0]
            if side == self.side:
                self.c['bad_mac'] += 1
                return
            if sess != self.psess:
                self.c['stale'] += 1
                return
            if not self.accept_seq(sess, seq):
                self.c['replay'] += 1
                return
            self.c['desc_rx'] += 1
            self.learned(src, relayed, now)
            self.view.on_desc(b[21], b[22:-RV.MACLEN], now)
        else:
            self.c['stranger'] += 1

    def from_server(self, b, src, now):
        t = RV.ptype(b)
        st = self.srv[src]
        try:
            if t == RV.T_COOKIE:
                if b[4:20] != self.rid or len(b) != 4 + 17 + 16:
                    return
                self.c['srv_rx'] += 1
                st['rx'] = now
                st['cookie'] = b[21:37]
                flags = RV.F_RELAY if self.relay_cfg else 0
                self.sendto(RV.make_reg(self.rid, self.side, flags, self.session, self.sts, self.my_cands(),
                                        self.key, st['cookie'], self.server_key), src, 'srv_tx')
            elif t == RV.T_INFO:
                i = RV.parse_info(b)
                if i['rid'] != self.rid or i['side'] != self.side:
                    return
                self.c['srv_rx'] += 1
                first = st['rx'] is None or st['you'] is None
                st['rx'] = now
                you = [a for a in i['you_all'] if fam(a) == fam(src)] or [i['you']]
                if first:
                    self.event('registered with %s, which sees us as %s' % (
                        fmt(src), ', '.join(fmt(a) for a in i['you_all'])))
                for a in i['you_all']:
                    if self.public.get(fam(a)) not in (None, a) and fam(a) == fam(src):
                        self.event('our public IPv%d address changed from %s to %s' % (
                            fam(a), fmt(self.public[fam(a)]), fmt(a)))
                    if fam(a) == fam(src) or fam(a) not in self.public:
                        self.public[fam(a)] = a
                st['you'] = you[0]
                self.confirmed = True
                st['relay'] = bool(i['flags'] & RV.I_RELAY)
                c = bool(i['flags'] & RV.I_CONFLICT)
                if c and not st.get('conflict'):
                    self.event('CONFLICT at %s: another bridge registers as side %d of this line too' % (
                        fmt(src), self.side))
                st['conflict'] = c
                st['peer'] = bool(i['peer'])
                st['seen'] = list(i['peer_all'])
                self.peer_registered = any(x['peer'] for a, x in self.srv.items() if self.srv_ok(now, a))
                if i['peer']:
                    self.peer_info(i['blob'], now)
            elif t == RV.T_RELAYED:
                if not self.relay_cfg:
                    self.c['relay_refused'] += 1    # our line does not allow the relay: nothing through it
                    return
                self.from_peer(b[4:], src, True, now)
            elif t == RV.T_SEEN:
                pass
            else:
                self.c['stranger'] += 1
        except (ValueError, IndexError, struct.error):
            self.c['stranger'] += 1

    def peer_info(self, blob, now):
        """The other end as the servers know it: check its registration's
        MAC (a server could lie about who registered, not forge that)."""
        try:
            p = RV.parse_reg(blob + b'\0')
        except (ValueError, IndexError):
            self.c['bad_mac'] += 1
            return
        if p['rid'] != self.rid or p['side'] != 1 - self.side or \
                not RV.ok_mac(self.key, p['signed'], p['mac']):
            self.c['bad_mac'] += 1
            return
        if not RV.fresh(p['ts'], now):
            self.c['stale'] += 1
            return
        reg = [norm(a) for a in p['cands']]
        seen = []
        for a, x in self.srv.items():
            if self.srv_ok(now, a) or x['rx'] is None:
                seen += [norm(s) for s in x['seen'] if norm(s) not in seen]
        cands = []
        def add(a, k):
            if a not in [c[0] for c in cands] and not (fam(a) == 6 and a[0].lower().startswith('fe80')):
                cands.append((a, k))
        for a in seen:
            if fam(a) == 6:
                add(a, 'ipv6' if a in reg else 'ipv6-seen')
        for a in reg:
            if fam(a) == 6:
                add(a, 'ipv6')
        for a in seen:
            if fam(a) == 4:
                add(a, 'public')
        if self.local:
            for a in reg:
                if fam(a) == 4:
                    add(a, 'local')
        if cands != self.cands or p['session'] != self.psess_reg:
            self.event('the other end registered: %s' % ', '.join('%s (%s)' % (fmt(a), k) for a, k in cands))
            un = [a for a, k in cands if fam(a) not in self.fams()]
            if un:
                self.event('no IPv%s here for %s' % ('/'.join(sorted({str(fam(a)) for a in un})),
                                                     ', '.join(fmt(a) for a in un)))
            if cands != self.cands:
                self.cands_t = now
            self.cands, self.psess_reg = cands, p['session']
            if self.paddr:
                self.pkind = self.kind_of(self.paddr)
            if not self.direct_both(now):
                self.new_round(now, 'the other end registered')

    # -- the loop
    def tick(self, now):
        if now >= self.next_addr:
            self.look_v6(now)
        if self.mode == 'rendezvous' and now >= self.next_reg:
            self.register(now)
            through = self.direct_both(now) or self.relay_both(now)
            self.next_reg = now + (REG_UP if through and self.confirmed else REG_WAIT) * random.uniform(0.9, 1.1)
            if not self.srv or all(x['rx'] and now - x['rx'] > SERVER_DEAD for x in self.srv.values()):
                self.resolve_servers()
        if self.paddr and now - self.t_direct > DEAD:
            self.event('nothing from the peer at %s for %d s: punching again' % (fmt(self.paddr), DEAD))
            self.paddr = None
            self.heard = {}
            self.next_reg = now
            self.cands_t = now
            self.new_round(now, 'peer lost')
        if self.view:
            self.view.tick(now)
        # the relay: when allowed, offered, and punching has not worked
        if self.relay_cfg and self.relay_cfg != 'force' and self.mode == 'rendezvous':
            if self.direct_both(now):
                if self.relaying:
                    self.event('direct now: the relay is no longer used')
                self.relaying = False
            elif not self.relaying and self.relay_server(now) and self.peer_registered and \
                    now - max(self.cands_t, self.t_direct) > RELAY_AFTER:
                self.event('punching failed for %d s: using the relay of %s' % (RELAY_AFTER,
                                                                               fmt(self.relay_server(now))))
                self.relaying = True
        if now >= self.next_peer:
            ttl = None
            ph = 'normal'
            usable = [a for a, k in self.usable()]
            if self.paddr and now - self.t_direct < DEAD:
                targets = [self.paddr]          # we hear it: answer there, plainly
                if now - self.t_first < UPGRADE:
                    # ... and for a few seconds also where it might be better reached (IPv6)
                    r0 = rank(self.paddr, self.pkind)
                    targets += [a for a, k in self.usable() if rank(a, k) < r0 and a not in targets]
            elif self.fixed:
                targets = list(self.fixed)
            elif not usable:
                targets = []
            else:
                targets = usable
                ph = self.phase(now)
                if ph == 'next':
                    self.new_round(now, 'next round')
                    ph = self.phase(now)
                if ph == 'quiet':
                    targets = []
                elif ph == 'low':
                    ttl = self.punch_ttl
            if self.relay_cfg != 'force':
                for a in targets:
                    self.tried[a] = self.tried.get(a, 0) + 1
                    lo = a[0].startswith('127.') or a[0] == '::1'
                    self.sendto(self.peer_pkt(now), a, 'peer_tx', None if lo else ttl)
            if self.relaying and self.peer_registered:
                self.via_relay(self.peer_pkt(now), now)
            punching = not (self.direct_both(now) or self.relay_both(now))
            fast = punching and ph in ('low', 'normal') and now - self.round_t < ROUND
            fast = fast or (self.paddr and now - self.t_first < UPGRADE)
            self.next_peer = now + (FAST / 2 if ph == 'low' else FAST if fast else KEEPALIVE)
        self.judge(now)
        if now >= self.next_status:
            self.write_status(now)
            self.next_status = now + 1
            if self.fw is not None:
                for a in [a for a, t in self.fw.items() if now - t > FW_IDLE]:
                    del self.fw[a]

    def run(self, until=None, stop=None):
        socks = list(self.socks.values()) + ([self.imp] if self.imp else [])
        while True:
            now = time.time()
            if until and now >= until:
                break
            if stop and stop(self, now):
                break
            rd, _, _ = select.select(socks, [], [], 0.2)
            now = time.time()
            for s in rd:
                try:
                    b, src = s.recvfrom(65535)
                except OSError:
                    continue            # ECONNREFUSED from the IMP's port while it is down
                if s is self.imp:
                    if len(b) <= RV.MAXPKT - 64:
                        self.from_imp(b, now)
                    continue
                src = norm(src[:2])
                if self.fw is not None and now - self.fw.get(src, -1e9) > FW_IDLE:
                    self.c['fw_drop'] += 1      # --simulate-firewall: not a reply to anything we sent
                    continue
                self.c['rx%d' % fam(src)] += 1
                if len(b) > RV.MAXPKT:
                    self.c['stranger'] += 1
                elif src in self.srv:
                    self.from_server(b, src, now)
                else:
                    self.from_peer(b, src, False, now)
            self.tick(now)
        self.write_status(time.time())


def bridge_main(cfgfile):
    """arpa _bridge CONFIG"""
    import signal
    raw = open(cfgfile, 'rb').read()
    cfg = json.loads(raw)
    cfg['_sha'] = __import__('hashlib').sha256(raw).hexdigest()[:16]
    if not cfg.get('secret'):
        die('bridge %s: no secret for line id %r in links.local.json on this machine (arpa link add, '
              'or arpa deploy copies it)' % (cfgfile, cfg.get('id')))
    def bye(*a):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    logf = open(os.path.join(os.path.dirname(cfgfile), 'bridge-mi%s.log' % cfg.get('mi')), 'a', buffering=1)
    log = lambda m: logf.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), m))
    try:
        b = Bridge(cfg, log)
    except OSError as e:
        log('cannot start: %s' % e)
        with open(cfg['status'], 'w') as f:
            json.dump({'pid': os.getpid(), 'time': time.time(), 'state': 'dead', 'detail': 'cannot start: %s' % e,
                       'id': cfg.get('id'), 'mode': cfg.get('mode'), 'counters': {}, 'events': []}, f)
        sys.exit(1)
    b.event('bridge started: line %s, IMP %s mi%s, %s %s, out %s, loopback %s to the IMP%s' % (
        cfg.get('line'), cfg.get('imp'), cfg.get('mi'), cfg['mode'],
        ', '.join(entries(cfg.get('server') or cfg.get('connect') or [])), ', '.join(
            'IPv%d UDP %d' % (f, p) for f, p in sorted(b.ports.items(), reverse=True)), cfg.get('bridge_port'),
        '; no IPv6 (%s)' % b.no6 if b.no6 else ''))
    try:
        b.run()
    finally:
        b.state, b.detail = 'dead', 'bridge stopped'
        b.write_status(time.time())
        log('stopped')


# ---------------------------------------------------------------------------
# What arpa needs: the bridge configurations of an IMP, starting and stopping.

def bridge_ends(net, imp):
    """[(k, line)] of IMP's line ends that go through a bridge."""
    return [(k, ln) for k, peer, pk, ln in net.lines_of(imp) if ln.get('via') and net.line_active(ln)]


def bridge_config(net, imp, k, ln):
    via = ln['via']
    peer = ln['b'] if ln['a'] == imp.number else ln['a']
    link = net.links.get('links', {}).get(via['id'], {})
    mode = check_via(via, 'line %d-%d' % (ln['a'], ln['b']))
    cfg = {'line': '%d-%d' % (ln['a'], ln['b']), 'imp': imp.number, 'mi': k, 'peer_imp': peer,
           'side': 0 if imp.number < peer else 1, 'mode': mode, 'id': via['id'],
           'secret': link.get('secret'), 'server_key': link.get('server_key'),
           'relay': via.get('relay', False), 'local': via.get('local', True),
           'ipv4': via.get('ipv4', True), 'ipv6': via.get('ipv6', True),
           'bind': via.get('bind', '0.0.0.0'), 'bind6': via.get('bind6', '::'),
           'local_address': via.get('local_address'), 'addresses6': via.get('addresses6'),
           'out_port': via['listen'] if mode == 'listen' else via.get('port') or net.port('link', imp.number, k,
                                                                                         imp.mach),
           'bridge_port': net.port('bridge', imp.number, k, imp.mach),
           'imp_port': net.port('modem', imp.number, k, imp.mach),
           'status': os.path.join(imp.dir, 'bridge-mi%d.status' % k)}
    if mode == 'rendezvous':
        cfg['server'] = via['rendezvous'] if isinstance(via['rendezvous'], list) else str(via['rendezvous'])
    elif mode == 'connect':
        cfg['connect'] = via['connect'] if isinstance(via['connect'], list) else str(via['connect'])
    if ln.get('border') and Z:
        import arpaview
        cfg['view'] = arpaview.bridge_view_cfg(net, imp, ln)
    return cfg


def write_bridge_configs(net, imp):
    out = []
    for k, ln in bridge_ends(net, imp):
        cfg = bridge_config(net, imp, k, ln)
        p = os.path.join(imp.dir, 'bridge-mi%d.json' % k)
        os.makedirs(imp.dir, exist_ok=True)
        data = json.dumps(cfg, indent=1) + '\n'
        try:
            same = open(p).read() == data
        except OSError:
            same = False
        if not same:
            fd = os.open(p + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as f:
                f.write(data)
            os.replace(p + '.tmp', p)
        out.append((k, p, cfg))
    return out


def bridge_pid(imp, k):
    """The pid of IMP's bridge on line K if it runs (pid file, cmdline and cwd checked)."""
    pf = os.path.join(imp.dir, 'bridge-mi%d.pid' % k)
    try:
        pid = int(open(pf).read().split()[0])
        with open('/proc/%d/cmdline' % pid, 'rb') as f:
            cl = f.read()
        if b'_bridge' not in cl or os.path.realpath('/proc/%d/cwd' % pid) != os.path.realpath(imp.dir):
            return None
        with open('/proc/%d/stat' % pid) as f:
            if f.read().rsplit(')', 1)[1].split()[0] == 'Z':
                return None
        return pid
    except (OSError, ValueError, IndexError):
        return None


def start_bridges(net, imp):
    """Start the bridges of IMP's line ends that have none running; [messages]."""
    msgs = []
    import hashlib
    for k, p, cfg in write_bridge_configs(net, imp):
        pid = bridge_pid(imp, k)
        if pid:
            # a bridge started with another configuration (this arpa's view settings, a changed via):
            # started again, so that it uses the present one (the line is down for a few seconds)
            try:
                run_sha = json.load(open(os.path.join(imp.dir, 'bridge-mi%d.status' % k))).get('config')
            except (OSError, ValueError):
                run_sha = None
            new_sha = hashlib.sha256(open(p, 'rb').read()).hexdigest()[:16]
            if run_sha == new_sha:
                continue
            import signal
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(30):
                if not bridge_pid(imp, k):
                    break
                time.sleep(0.1)
            msgs.append('bridge mi%d: its configuration changed (%s): starting it again' % (
                k, 'it was started by an older arpa' if run_sha is None else 'now %s' % new_sha))
        if not cfg.get('secret'):
            msgs.append('bridge mi%d: NO SECRET for line id %r in %s (arpa link new / add)' % (
                k, cfg['id'], links_path()))
            continue
        pr = Z.subprocess.Popen([sys.executable, Z.ARPA, '_bridge', p], stdin=Z.subprocess.DEVNULL,
                                stdout=Z.subprocess.DEVNULL, stderr=open(os.path.join(imp.dir, 'bridge-mi%d.err' % k),
                                                                         'w'),
                                start_new_session=True, cwd=imp.dir)
        with open(os.path.join(imp.dir, 'bridge-mi%d.pid' % k), 'w') as f:
            f.write('%d\n' % pr.pid)
        msgs.append('bridge mi%d started (pid %d, line %s via %s)' % (k, pr.pid, cfg['line'], describe(cfg)))
    return msgs


def describe(cfg):
    fams = '' if cfg.get('ipv4', True) is not False and cfg.get('ipv6', True) is not False else \
        (', IPv6 only' if cfg.get('ipv4') is False else ', IPv4 only')
    if cfg['mode'] == 'rendezvous':
        return 'rendezvous %s%s%s' % (', '.join(entries(cfg['server'])), ', relay %s' % (
            'forced' if cfg['relay'] == 'force' else 'allowed') if cfg['relay'] else '', fams)
    if cfg['mode'] == 'connect':
        return 'connect %s%s' % (', '.join(entries(cfg['connect'])), fams)
    return 'listen UDP %d%s' % (cfg['out_port'], fams)


def stop_bridges(imp):
    import signal
    if not os.path.isdir(imp.dir):
        return
    for f in sorted(os.listdir(imp.dir)):
        if f.startswith('bridge-mi') and f.endswith('.pid'):
            k = int(f[len('bridge-mi'):-4])
            pid = bridge_pid(imp, k)
            if pid:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
                for _ in range(30):
                    if not bridge_pid(imp, k):
                        break
                    time.sleep(0.1)
            try:
                os.unlink(os.path.join(imp.dir, f))
            except OSError:
                pass


def bridge_status(net, imp):
    """{k: status} of IMP's bridges (here), judged: a stale file or a dead
    process is 'dead'."""
    out = {}
    for k, ln in bridge_ends(net, imp):
        p = os.path.join(imp.dir, 'bridge-mi%d.status' % k)
        try:
            s = json.load(open(p))
        except (OSError, ValueError):
            s = None
        pid = bridge_pid(imp, k)
        if not pid:
            s = dict(s or {}, state='dead', detail='no bridge process' + (' (arpa up %s starts it again)' %
                                                                         imp.id))
            s['pid'] = None
        elif s is None:
            s = {'state': 'starting', 'detail': 'no status yet', 'pid': pid}
        elif time.time() - s.get('time', 0) > 10:
            s['state'], s['detail'] = 'dead', 'status file %d s old' % (time.time() - s.get('time', 0))
        s['via'] = via_public(ln['via'])
        out[k] = s
    return out


def bridge_line_text(s):
    c = s.get('counters') or {}
    x = '%s: %s' % (s.get('state'), s.get('detail', ''))
    if s.get('public6') or s.get('public'):
        x += '; the server sees us as %s' % ', '.join(a for a in (s.get('public6'), s.get('public')) if a)
    if c:
        x += ' [to peer %d, from peer %d%s, IMP->%d ->IMP %d%s]' % (
            c.get('peer_tx', 0) + c.get('relay_tx', 0), c.get('peer_rx', 0) + c.get('relay_rx', 0),
            ' (relayed %d/%d)' % (c.get('relay_tx', 0), c.get('relay_rx', 0)) if c.get('relay_tx') or
            c.get('relay_rx') else '', c.get('imp_rx', 0), c.get('imp_tx', 0),
            ', ignored: %s' % ', '.join('%s %d' % (k, c[k]) for k in ('bad_mac', 'stranger', 'replay', 'stale')
                                         if c.get(k)) if any(c.get(k) for k in ('bad_mac', 'stranger', 'replay',
                                                                                'stale')) else '')
    return x


# ---------------------------------------------------------------------------
# arpa link

def make_token(entry):
    d = {k: v for k, v in entry.items() if k in ('id', 'line', 'secret', 'via', 'server_key', 'from')}
    return TOKEN_PREFIX + base64.urlsafe_b64encode(json.dumps(d, separators=(',', ':')).encode()).decode()


def read_token(tok):
    tok = tok.strip()
    if not tok.startswith(TOKEN_PREFIX):
        die('not a link token (it starts with %s)' % TOKEN_PREFIX)
    try:
        return json.loads(base64.urlsafe_b64decode(tok[len(TOKEN_PREFIX):].encode()))
    except ValueError:
        die('the link token is damaged (copy it whole)')


def find_line(net, spec):
    """The line of our description named A-B (either order) or by its via id."""
    for ln in net.lines:
        if ln['foreign']:
            continue
        if (ln.get('via') or {}).get('id') == spec:
            return ln
    try:
        a, b = (int(x) for x in spec.split('-'))
    except ValueError:
        die('line %r: give A-B (two IMP numbers) or a link id' % spec)
    for ln in net.lines:
        if not ln['foreign'] and {ln['a'], ln['b']} == {a, b}:
            return ln
    die('no line %d-%d in the description (arpa list)' % (a, b))


def their_via(via, side_of_listener=None):
    """What the other end puts into its description for our VIA."""
    v = {k: x for k, x in via.items() if k in ('rendezvous', 'id', 'relay')}
    if 'listen' in via:
        v = {'connect': 'YOUR-PUBLIC-ADDRESS:%d' % via['listen'], 'id': via['id']}
        if via.get('ipv4') is False:
            v['connect'] = '[YOUR-IPV6-ADDRESS]:%d' % via['listen']
    elif 'connect' in via:
        v = {'listen': int(str(via['connect']).rpartition(':')[2]), 'id': via['id']}
    return v


def c_link(net, args):
    if not args or args[0] in ('-h', '--help'):
        print(LINK_HELP.strip())
        return
    cmd, rest = args[0], args[1:]
    if cmd == 'new':
        return link_new(net, rest)
    if cmd == 'add':
        return link_add(net, rest)
    if cmd == 'show':
        return link_show(net, rest)
    if cmd == 'test':
        return link_test(net, rest)
    if cmd == 'forget':
        d = load_links()
        if not rest or rest[0] not in d['links']:
            die('arpa link forget ID (arpa link show)')
        del d['links'][rest[0]]
        save_links(d)
        print('forgot link %s' % rest[0])
        return
    die('arpa link: new, add, show, test, forget (arpa link --help)')


LINK_HELP = """
arpa link new LINE --rendezvous HOST:PORT [--rendezvous HOST:PORT ...] [--relay] [--id ID] [--server-key KEY]
        HOST a name (every A and AAAA address of it is used), an IPv4 address or
        an IPv6 address in brackets: --rendezvous vps.example.org:4004
        --rendezvous [2001:db8::4]:4004 for a server whose name has no AAAA
arpa link new LINE --listen PORT [--id ID]      (this side can be reached on UDP PORT, IPv4 or IPv6)
arpa link new LINE --connect HOST:PORT [--id ID] (the other side listens there)
        [--ipv4-only | --ipv6-only] [--no-local]: which families this end uses
        make a secret for the joining line LINE (A-B, two IMP numbers), keep it
        in links.local.json, and print the token to send to the other side
arpa link add TOKEN [--connect=HOST:PORT ...]   the other side's token: the same line here
arpa link show [--token ID]  the links here (no secrets), their bridges' state
arpa link test --server HOST:PORT [--server HOST:PORT ...] [--json]
        per family (IPv4, IPv6): is the server there, our address:port as it
        sees it, translated or not, ports preserved, NAT mapping, does a
        datagram that is not a reply get in; this machine's IPv6 addresses
arpa link test LINE [--secs N] [--simulate-firewall] [--ipv4-only | --ipv6-only]
        without any IMP: the above for the line's server, then the whole
        rendezvous with the other end (it runs arpa link test at the same time,
        or its bridge runs): which candidates were tried, which answered, and
        DIRECTLY over IPv6 / over IPv4 / only through the relay / no common
        address family.  --simulate-firewall: drop every datagram that is not
        from an address we sent to (a stateful home firewall, for a test peer
        on a machine that has none)
arpa link forget ID
"""


def link_new(net, args):
    o = {'--rendezvous': None, '--listen': None, '--connect': None, '--id': None, '--server-key': None}
    flags = {'--relay': False, '--force-relay': False, '--no-local': False, '--ipv4-only': False,
             '--ipv6-only': False}
    line = None
    rvs = []
    it = iter(args)
    for a in it:
        if a == '--rendezvous':
            rvs.append(next(it, None) or '')
            o[a] = rvs if len(rvs) > 1 else rvs[0]
        elif a in o:
            o[a] = next(it, None)
        elif a in flags:
            flags[a] = True
        elif line is None:
            line = a
        else:
            die('arpa link new: what is %r?' % a)
    if not line:
        die('arpa link new LINE --rendezvous HOST:PORT [--rendezvous HOST:PORT] | --listen PORT | --connect HOST:PORT')
    ln = find_line(net, line)
    a, b = sorted((ln['a'], ln['b']))
    modes = [m for m in ('--rendezvous', '--listen', '--connect') if o[m]]
    if len(modes) != 1:
        die('arpa link new: give one of --rendezvous HOST:PORT, --listen PORT, --connect HOST:PORT')
    lid = o['--id'] or 'line-%d-%d-%s' % (a, b, binascii.hexlify(os.urandom(2)).decode())
    via = {'id': lid}
    m = modes[0][2:]
    via[m] = int(o['--listen']) if m == 'listen' else o[modes[0]]
    if flags['--relay'] or flags['--force-relay']:
        via['relay'] = 'force' if flags['--force-relay'] else True
    if flags['--no-local']:
        via['local'] = False
    if flags['--ipv4-only']:
        via['ipv6'] = False
    if flags['--ipv6-only']:
        via['ipv4'] = False
    check_via(via, 'arpa link new')
    d = load_links()
    if lid in d['links']:
        die('link id %s exists already (arpa link show; arpa link forget %s)' % (lid, lid))
    entry = {'id': lid, 'line': [a, b], 'secret': binascii.hexlify(os.urandom(32)).decode(), 'via': via,
             'created': time.strftime('%Y-%m-%d %H:%M'), 'from': net.name,
             # the shared view (lib/arpaview.py): the peer is authenticated by the secret, so its
             # description is taken (arpa peers refuse NAME); ours goes to it
             'accept_description': True, 'publish_description': True}
    if o['--server-key']:
        entry['server_key'] = o['--server-key']
    d['links'][lid] = entry
    save_links(d)
    tv = their_via(via)
    tentry = dict(entry, via=tv)
    print('line %d-%d: link %s kept in %s (with its secret; never commit it)' % (a, b, lid, links_path()))
    print('our end: "via": %s  (the line gets it from %s)' % (json.dumps(via), links_path()))
    print()
    print('Send this to the other side over a channel you trust (it contains the secret):')
    print()
    print('    arpa link add %s' % make_token(tentry))
    print()
    print('Their end will be "via": %s' % json.dumps(tv))
    if m == 'listen':
        print('(they give the address they reach this machine at: arpa link add TOKEN --connect=ADDRESS:%d, an '
              'IPv6 address in brackets, [2001:db8::1]:%d; UDP %d must be open here, for IPv4 or IPv6)'
              % (via['listen'], via['listen'], via['listen']))


def link_add(net, args):
    if not args:
        die('arpa link add TOKEN (the other side\'s arpa link new prints it)')
    e = read_token(args[0])
    for k in ('id', 'line', 'secret', 'via'):
        if k not in e:
            die('the link token has no %r' % k)
    via = dict(e['via'])
    cons = []
    for a in args[1:]:
        if a.startswith('--connect='):
            cons.append(a.split('=', 1)[1])
    if cons:
        via['connect'] = cons if len(cons) > 1 else cons[0]
    check_via(via, 'link token')
    find_line(net, '%d-%d' % tuple(e['line']))
    d = load_links()
    if e['id'] in d['links'] and d['links'][e['id']].get('secret') != e['secret']:
        die('link id %s exists here with another secret (arpa link forget %s first)' % (e['id'], e['id']))
    entry = {'id': e['id'], 'line': e['line'], 'secret': e['secret'], 'via': via,
             'created': time.strftime('%Y-%m-%d %H:%M'), 'from': e.get('from'),
             'accept_description': True, 'publish_description': True}
    old = d['links'].get(e['id']) or {}
    for k in ('accept_description', 'publish_description'):
        if k in old:
            entry[k] = old[k]           # (adding the same token again keeps what arpa peers set)
    if e.get('server_key'):
        entry['server_key'] = e['server_key']
    d['links'][e['id']] = entry
    save_links(d)
    print('line %d-%d: link %s from %s kept in %s' % (e['line'][0], e['line'][1], e['id'], e.get('from') or '?',
                                                      links_path()))
    print('our end: "via": %s' % json.dumps(via))
    if 'connect' in via and 'YOUR-' in str(via['connect']):
        print('NOTE: give the address of the listening side: arpa link add TOKEN --connect=HOST:PORT')


def link_show(net, args):
    d = load_links()
    if args[:1] == ['--token']:
        e = d['links'].get(args[1] if len(args) > 1 else '')
        if not e:
            die('arpa link show --token ID')
        print('arpa link add %s' % make_token(dict(e, via=their_via(e['via']))))
        return
    if not d['links']:
        print('no links (%s): arpa link new LINE ...' % links_path())
    for lid, e in sorted(d['links'].items()):
        ln = None
        for x in net.lines:
            if not x['foreign'] and (x.get('via') or {}).get('id') == lid:
                ln = x
        print('%-22s line %s  %s%s' % (lid, '-'.join(map(str, e.get('line', []))), json.dumps(via_public(e['via'])),
                                       '' if ln else '  (no such line in the description)'))
        if ln:
            for n in (ln['a'], ln['b']):
                imp = net.impnum[n]
                if imp.foreign or not imp.here:
                    continue
                for k, s in bridge_status(net, imp).items():
                    if s.get('id') in (None, lid):
                        print('    IMP %d mi%d bridge %s' % (n, k, bridge_line_text(s)))


# -- arpa link test

def nat_probe(server, secs=2.0):
    """Probe SERVER (an (ip, port); and the other ports it lists) from two
    local sockets of its family; the mappings the server sees, and whether
    a datagram that is not a reply (from another of its ports) gets in."""
    f = fam(server)
    af = socket.AF_INET6 if f == 6 else socket.AF_INET
    res = {'server': fmt(server), 'family': f, 'answers': []}
    try:
        s1 = socket.socket(af, socket.SOCK_DGRAM)
        s2 = socket.socket(af, socket.SOCK_DGRAM)
        if f == 6:
            for s in (s1, s2):
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s1.bind(('::' if f == 6 else '0.0.0.0', 0))
        s2.bind(('::' if f == 6 else '0.0.0.0', 0))
    except OSError as e:
        res['verdict'] = 'no IPv%d socket here: %s' % (f, e)
        res['error'] = str(e)
        return res
    lip = source_toward(server[0], f)
    res['local_address'] = lip
    if lip is None:
        s1.close()
        s2.close()
        res['verdict'] = 'no IPv%d route to %s (this machine has no IPv%d connectivity)' % (f, server[0], f)
        res['error'] = 'no route'
        return res
    sent = {}
    def probe(s, port, label, other=False):
        n = os.urandom(8)
        sent[n] = (label, s.getsockname()[1], port)
        try:
            s.sendto(RV.make_probe(n, other), (server[0], port))
        except OSError as e:
            res.setdefault('errors', []).append(str(e))
    ports = [server[1]]
    got = {}
    unsolicited = []
    end = time.time() + secs
    asked_more = False
    nxt = 0
    while time.time() < end:
        if time.time() >= nxt:
            for p in ports:
                if ('A', p) not in got:
                    probe(s1, p, 'A')
            if ('B', server[1]) not in got:
                probe(s2, server[1], 'B', other=True)
            nxt = time.time() + 0.4
        rd, _, _ = select.select([s1, s2], [], [], 0.1)
        for s in rd:
            try:
                b, src = s.recvfrom(2048)
            except OSError:
                continue
            if RV.ptype(b) != RV.T_SEEN:
                continue
            try:
                nonce, addr, sport, sports = RV.parse_seen(b)
            except (ValueError, IndexError, struct.error):
                continue
            if nonce not in sent:
                continue
            label, lport, port = sent[nonce]
            if sport != port:
                # the second answer, from a port this socket never sent to
                unsolicited.append(sport)
                continue
            got[(label, sport)] = {'socket': label, 'local_port': lport, 'server_port': sport,
                                   'seen_as': fmt(norm(addr))}
            if not asked_more:
                asked_more = True
                ports = sorted(set([server[1]] + sports))
        if all(('A', p) in got for p in ports) and ('B', server[1]) in got and \
                (len(ports) < 2 or unsolicited or time.time() > end - secs / 2):
            break
    s1.close()
    s2.close()
    res['answers'] = list(got.values())
    res['server_ports'] = ports
    a = [x for x in got.values() if x['socket'] == 'A']
    b = [x for x in got.values() if x['socket'] == 'B']
    if not got:
        res['verdict'] = 'NO ANSWER from %s (server down, wrong address, UDP blocked, or a firewall here drops ' \
            'the replies)' % fmt(server)
        return res
    hostpart = lambda x: x['seen_as'].rsplit(':', 1)[0].strip('[]')
    pub = sorted({hostpart(x) for x in got.values()})
    res['public_address'] = pub
    if f == 6:
        own = [x['addr'] for x in own_ipv6(server[0])]
        res['own_addresses'] = own
        nat = not all(p in own or p == lip for p in pub)
    else:
        nat = lip not in pub
    res['nat'] = nat
    res['translated'] = nat
    v = []
    if not nat:
        v.append('address NOT translated: the server sees our own address %s' % lip)
    else:
        v.append('address TRANSLATED: %s here, %s at the server (%s)' % (
            lip, ', '.join(pub), 'NAT66, rare' if f == 6 else 'NAT'))
    if len(a) >= 2:
        same = len({x['seen_as'] for x in a}) == 1
        res['mapping'] = 'endpoint-independent' if same else 'endpoint-dependent'
        v.append('one local port to two server ports: %s -> %s' % (
            'the same mapping' if same else 'DIFFERENT mappings',
            ('no NAT or a cone NAT: punching should work' if f == 4 else 'punching should work') if same else
            'SYMMETRIC NAT: punching will most likely fail from here (use a relay)'))
    else:
        v.append('the server has one port only: NAT type not measured (run it with --port 4004 --port 4005)')
    if a and b:
        pa, pb = int(a[0]['seen_as'].rsplit(':', 1)[1]), int(b[0]['seen_as'].rsplit(':', 1)[1])
        pres = [x['local_port'] == int(x['seen_as'].rsplit(':', 1)[1]) for x in a + b]
        res['port_preserving'] = all(pres)
        v.append('two local ports %d, %d appear as %d, %d (%s)' % (
            a[0]['local_port'], b[0]['local_port'], pa, pb,
            'ports preserved' if all(pres) else 'ports rewritten'))
    if len(ports) >= 2:
        res['filtering'] = 'open' if unsolicited else 'replies only'
        v.append('a datagram from a server port we never sent to %s' % (
            'GOT IN: no firewall, or one that lets everything in (endpoint-independent filtering)' if unsolicited
            else 'was dropped: a stateful firewall or NAT that lets in replies only (normal; punching opens it)'))
    res['verdict'] = '; '.join(v)
    return res


def ipv6_self(toward=None):
    """Does this machine have IPv6 at all: its global addresses, a route."""
    r = {'addresses': own_ipv6(toward)}
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.close()
        r['socket'] = True
    except OSError as e:
        r['socket'] = False
        r['error'] = str(e)
    r['route'] = source_toward(toward or '2001:db8::1', 6)
    if not r['socket']:
        r['verdict'] = 'no IPv6 in this system (%s)' % r.get('error')
    elif not r['addresses']:
        r['verdict'] = 'no global IPv6 address (only link-local or unique-local ones, if any): no IPv6 to the ' \
            'internet here'
    elif not r['route']:
        r['verdict'] = 'global IPv6 addresses, but no route to the internet'
    else:
        r['verdict'] = 'global IPv6: %s; sends from %s' % (', '.join('%s (%s)' % (x['addr'], v6_label(x))
                                                                     for x in r['addresses']), r['route'])
    return r


def probe_servers(servers, out):
    """Probe every address of SERVERS (entries); print as we go; {fam: result}."""
    addrs = []
    for e in servers:
        got = resolve(e)
        if not got:
            out('server %s: cannot resolve it' % e)
        addrs += [a for a in got if a not in addrs]
    toward6 = next((a[0] for a in addrs if fam(a) == 6), None)
    me6 = ipv6_self(toward6)
    out('IPv6 here: %s' % me6['verdict'])
    res = {'ipv6_self': me6, 'servers': []}
    for f in (6, 4):
        fa = [a for a in addrs if fam(a) == f]
        if not fa:
            out('IPv%d: no server address of this family (%s)%s' % (
                f, ', '.join(servers), '; for IPv6 give its address: --rendezvous [IPV6]:PORT' if f == 6 else ''))
            continue
        for a in fa:
            r = nat_probe(a)
            res['servers'].append(r)
            out('IPv%d server %s: %s' % (f, fmt(a), 'ANSWERS' if r['answers'] else 'NO ANSWER'))
            for x in r['answers']:
                out('    local port %d -> server port %d sees us as %s' % (x['local_port'], x['server_port'],
                                                                         x['seen_as']))
            out('    %s' % r['verdict'])
    return res


def link_test(net, args):
    secs = 30.0
    servers = []
    line = None
    as_json = False
    fw = False
    fams = None
    it = iter(args)
    for a in it:
        if a == '--secs':
            secs = float(next(it))
        elif a == '--server':
            servers.append(next(it))
        elif a == '--json':
            as_json = True
        elif a == '--simulate-firewall':
            fw = True
        elif a == '--ipv4-only':
            fams = 4
        elif a == '--ipv6-only':
            fams = 6
        elif line is None:
            line = a
        else:
            die('arpa link test: what is %r?' % a)
    if line is None and servers:
        # only the server and the NAT
        if as_json:
            r = probe_servers(servers, lambda m: None)
            # (the IPv4 answer's fields at the top, as before)
            r4 = [x for x in r['servers'] if x['family'] == 4]
            print(json.dumps(dict(r4[0] if r4 else {}, **r), indent=1))
        else:
            probe_servers(servers, print)
        return
    if line is None:
        die('arpa link test LINE [--secs N] [--simulate-firewall] | arpa link test --server HOST:PORT ...')
    ln = find_line(net, line)
    via = ln.get('via')
    if not via:
        die('line %d-%d has no "via" (arpa link new %d-%d ...)' % (ln['a'], ln['b'], ln['a'], ln['b']))
    ours = [net.impnum[n] for n in (ln['a'], ln['b']) if not net.impnum[n].foreign]
    imp = ours[0]
    k = ln['ka'] if imp.number == ln['a'] else ln['kb']
    if bridge_pid(imp, k):
        die('the bridge of line %d-%d runs (IMP %d is up): arpa status shows its state; arpa link test is for '
            'when it does not' % (ln['a'], ln['b'], imp.number))
    cfg = bridge_config(net, imp, k, ln)
    if not cfg['secret']:
        die('no secret for link %s here (arpa link new / add)' % via['id'])
    sys.exit(run_test(cfg, secs, fw, fams))


def run_test(cfg, secs, fw=False, fams=None):
    """A bridge without an IMP for SECS seconds, and what came of it; the exit status."""
    cfg = dict(cfg, imp_port=None, status=None)
    if fw:
        cfg['simulate_firewall'] = True
    if fams == 4:
        cfg['ipv6'] = False
    elif fams == 6:
        cfg['ipv4'] = False
    t0 = time.time()
    def log(m):
        print('%5.1f s  %s' % (time.time() - t0, m), flush=True)
    if cfg['mode'] == 'rendezvous':
        r = probe_servers(entries(cfg['server']), log)
        if not any(x['answers'] for x in r['servers']):
            log('RESULT: no server answers')
            return 1
    try:
        b = Bridge(cfg, log)
    except OSError as e:
        log('cannot bind UDP %s: %s' % (cfg['out_port'], e))
        return 1
    log('line %s (%s, side %d) from %s, for up to %d s%s' % (
        cfg['line'], describe(cfg), b.side, ', '.join('IPv%d UDP %d' % (f, p) for f, p in
                                                     sorted(b.ports.items(), reverse=True)), secs,
        '; SIMULATED FIREWALL: only replies get in' if fw else ''))
    if b.v6:
        log('our IPv6 candidates: %s' % ', '.join('%s (%s)' % (fmt((x['addr'], b.ports[6])), v6_label(x))
                                                  for x in b.v6))
    elif 6 in b.socks:
        log('no global IPv6 address here: nothing to give the other end over IPv6')
    if b.no6:
        log('no IPv6 socket: %s' % b.no6)
    done = {}
    def stop(br, now):
        if br.direct_both(now) and (fam(br.paddr) == 6 or now - br.t_first > UPGRADE) or \
                (br.relaying and br.relay_both(now)):
            done.setdefault('t', now)
            # a few more round trips, so that the other end sees it too
            return now - done['t'] > 3
        return False
    b.run(until=time.time() + secs, stop=stop)
    now = time.time()
    st = b.status(now)
    for f in (6, 4):
        if b.public.get(f):
            log('our IPv%d address as the server sees it: %s' % (f, fmt(b.public[f])))
    if b.cands:
        log('the other end\'s candidates:')
        for a, k in b.cands:
            h = b.heard.get(a)
            log('    %-48s %-9s %s; %s' % (fmt(a), k, 'sent %d' % b.tried.get(a, 0) if fam(a) in b.fams() else
                                           'NOT TRIED (no IPv%d here)' % fam(a),
                                           'ANSWERED (%.1f s ago)' % (now - h) if h else 'no answer'))
    others = [a for a in b.heard if a not in dict(b.cands)]
    if others:
        log('    also heard from: %s' % ', '.join(fmt(a) for a in others))
    ok = True
    if st['path'] == 'direct':
        log('RESULT: the other end reached DIRECTLY over IPv%d at %s (%s candidate)' % (
            fam(b.paddr), fmt(b.paddr), b.pkind))
    elif st['path'] == 'relay':
        log('RESULT: the other end reached only THROUGH THE RELAY of %s' % fmt(b.relay_server(now)))
    elif b.state == 'no common family':
        ok = False
        log('RESULT: NO COMMON ADDRESS FAMILY (%s)' % b.detail)
    else:
        ok = False
        log('RESULT: the other end NOT reached (%s: %s)' % (st['state'], st['detail']))
    log('counters: %s' % ', '.join('%s %d' % kv for kv in st['counters'].items() if kv[1]))
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# Alone (next to rendezvous.py, on a machine without arpanet-zoo): a test peer.

def main(argv):
    """python3 arpalink.py test TOKEN|@FILE --imp N [--secs S] [--simulate-firewall] [--ipv4-only|--ipv6-only]
    [--port P]: the end of IMP N of the link in TOKEN (arpa link new's), as
    arpa link test runs it.  Only for tests: it has no IMP."""
    if len(argv) < 2 or argv[0] != 'test':
        print(main.__doc__)
        return 2
    e = read_token(open(argv[1][1:]).read() if argv[1].startswith('@') else argv[1])
    imp, secs, fw, fams, port = None, 60.0, False, None, 0
    it = iter(argv[2:])
    for a in it:
        if a == '--imp':
            imp = int(next(it))
        elif a == '--secs':
            secs = float(next(it))
        elif a == '--simulate-firewall':
            fw = True
        elif a == '--ipv4-only':
            fams = 4
        elif a == '--ipv6-only':
            fams = 6
        elif a == '--port':
            port = int(next(it))
        else:
            die('what is %r?' % a)
    if imp not in e['line']:
        die('--imp: one of %s' % e['line'])
    via = e['via']
    m = check_via(via, 'link token')
    peer = [x for x in e['line'] if x != imp][0]
    cfg = {'line': '%d-%d' % tuple(e['line']), 'imp': imp, 'mi': 0, 'peer_imp': peer,
           'side': 0 if imp < peer else 1, 'mode': m, 'id': via['id'], 'secret': e['secret'],
           'server_key': e.get('server_key'), 'relay': via.get('relay', False), 'local': via.get('local', True),
           'out_port': via['listen'] if m == 'listen' else port, 'bridge_port': None}
    if m == 'rendezvous':
        cfg['server'] = via['rendezvous']
    elif m == 'connect':
        cfg['connect'] = via['connect']
    return run_test(cfg, secs, fw, fams)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
