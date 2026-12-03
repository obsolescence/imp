#!/usr/bin/env python3
"""rendezvous.py: the meeting point of arpanet-zoo's joining lines.

Two people whose computers sit behind NAT routers (no port forwarding) join
their segments by a modem line anyway: each end's line bridge (`arpa
_bridge`, lib/arpalink.py) registers here, learns the other end's public
address and port as this server sees it, and the two ends then send their
datagrams to each other directly (UDP hole punching).  The IMP traffic does
not pass through this server, unless both a server started with --relay and
a line configured with "relay" ask for that: the fallback for NAT routers
where punching fails (symmetric NAT, carrier-grade NAT of phone networks).

This file is self-contained (Python 3.6+, standard library only): copy it
alone to any machine with a fixed public address and run

    python3 rendezvous.py --port 4004            # one UDP port in the firewall
    python3 rendezvous.py --port 4004 --port 4005 --relay

The second port only serves `arpa link test`'s NAT-type estimate.  The
server listens on IPv4 and IPv6 (`--bind` as often as needed; default the
wildcard of both families, the IPv6 socket IPv6-only, so that no
IPv4-mapped address ever appears).  A bridge registers over every family
it has; the server links the registrations of one line end and tells each
end every address it has seen of the other.  The server keeps nothing on
disk and can be restarted at any time: the bridges register again every
few seconds.

What it knows: an opaque 16-byte rendezvous id per line (derived from the
line's secret, which it never sees) and the addresses of the two ends.
Registrations are checked for return routability (a cookie bound to the
sender's address), so that nobody can register somebody else's address;
replies are never larger than what reaches only a confirmed address, every
source address is rate-limited and datagrams are size-limited, so the
server cannot be used as an amplifier.  The bridges authenticate each other
with an HMAC on every datagram (doc/design.md, "Joining lines through NAT"):
the server, or anybody on the path, can drop or delay the traffic but not
inject into an IMP.  This is authentication, not encryption.

The protocol (all integers big-endian; MAC = HMAC-SHA256 truncated to 16
bytes) is defined here and used by arpa's bridge too.
"""

import argparse
import hashlib
import hmac
import ipaddress
import os
import select
import socket
import struct
import sys
import time

MAGIC = b'AZ\x01'           # 'AZ', protocol version 1
T_REG, T_COOKIE, T_INFO, T_PROBE, T_SEEN, T_PEER, T_DATA, T_RELAY, T_RELAYED, T_DESC = range(1, 11)
TYPES = {T_REG: 'reg', T_COOKIE: 'cookie', T_INFO: 'info', T_PROBE: 'probe', T_SEEN: 'seen',
         T_PEER: 'peer', T_DATA: 'data', T_RELAY: 'relay', T_RELAYED: 'relayed', T_DESC: 'desc'}
MAXPKT = 1500               # larger datagrams are dropped (an IMP's are < 300 bytes)
MACLEN = 16
F_RELAY = 1                 # REG flags: this end wants the relay
I_RELAY, I_PEER, I_CONFLICT = 1, 2, 4   # INFO flags: the server relays; the other end is registered;
                            # two different bridges take turns registering as this same end (see Server.reg)
P_HEAR_DIRECT, P_HEAR_RELAY = 1, 2   # PEER flags: I hear you (directly / through the relay)
P_DESC = 4                  # PEER flag: I speak DESC (segment descriptions); older bridges ignore the bit
D_OFFER, D_WANT, D_FRAG, D_HAVE = 1, 2, 3, 4    # DESC operations (lib/arpaview.py)
FRESH = 300                 # seconds: how old a timestamped message may be (clock skew included)
PROBE_MIN = 48              # a probe is at least this long; its answer is shorter
PROBE_OTHER_MIN = 128       # ... and one that asks for a second answer from another port, twice as long
PR_OTHER = 1                # PROBE flags: answer from another port too
EXT_YOU, EXT_PEER = 1, 2

# REG   hdr rid(16) side(1) flags(1) session(8) sts(8) ts(8) ncand(1) cand*  mac(16)  clen(1) cookie  [smac(16)]
#       (hdr .. mac is the "blob" the server hands the other end, which checks the MAC with the line's key)
# COOKIE hdr rid side cookie(16)
# INFO  hdr rid side flags(1) your-addr [peer-addr blen(2) blob] [ext]
#       ext: 'X' n(1) (kind(1) addr)*   kind 1: an address of yours, 2: of the peer, as this server sees
#       them over every family (older servers send no ext; older bridges ignore it)
# PROBE hdr nonce(8) flags(1) padding (>= PROBE_MIN bytes; with PR_OTHER >= PROBE_OTHER_MIN: the server
#       answers also from another of its ports, which tells whether datagrams that are not replies get in)
# SEEN  hdr nonce(8) your-addr server-port(2) nports(1) port(2)*
# PEER  hdr side session(8) sts(8) ts(8) seq(8) flags(1) heard-session(8) mac(16)
# DATA  hdr side session(8) seq(8) payload mac(16)
# DESC  hdr side session(8) seq(8) op(1) body mac(16)     (segment descriptions, lib/arpaview.py; sent
#       only to a peer whose PEER datagrams carry P_DESC: older bridges never see one)
#       op OFFER: hash(16) made-ms(8) size(4) nfrag(2)    the sender's present description (version = hash)
#       op WANT:  hash(16) nfrag(2) bitmap                the fragments still missing (bit i = fragment i)
#       op FRAG:  hash(16) index(2) nfrag(2) data         one fragment (<= 1024 bytes) of the zlib'd JSON
#       op HAVE:  hash(16)                                the receiver has that version complete
# RELAY hdr rid side inner          (inner: a whole PEER, DATA or DESC datagram)
# RELAYED hdr inner
# addr: family(1: 4 or 6) address(4 or 16) port(2)


def hdr(t):
    return MAGIC + bytes([t])


def ptype(b):
    """The type of datagram B, or None if it is not ours."""
    if len(b) < 4 or b[:3] != MAGIC or b[3] not in TYPES:
        return None
    return b[3]


def mac(key, data):
    return hmac.new(key, data, hashlib.sha256).digest()[:MACLEN]


def ok_mac(key, data, tag):
    return hmac.compare_digest(mac(key, data), tag)


def link_keys(secret, lid):
    """(rendezvous id, MAC key) of the line LID with SECRET (bytes): the
    server sees only the rendezvous id, which says nothing about LID."""
    rid = hmac.new(secret, b'arpanet-zoo rendezvous id ' + lid.encode(), hashlib.sha256).digest()[:16]
    key = hmac.new(secret, b'arpanet-zoo line key ' + lid.encode(), hashlib.sha256).digest()
    return rid, key


def family(a):
    """4 or 6: the family of address A ((ip, port) or ip)."""
    return 6 if ':' in (a if isinstance(a, str) else a[0]) else 4


def fmt_addr(a):
    """ADDRESS:PORT, an IPv6 address in brackets."""
    if not a:
        return None
    return ('[%s]:%d' if ':' in a[0] else '%s:%d') % (a[0], a[1])


def norm_addr(a):
    """(ip, port) with the ip in its canonical form (IPv6 compressed, no
    scope), so that addresses from recvfrom and from datagrams compare."""
    try:
        return str(ipaddress.ip_address(a[0].split('%')[0])), int(a[1])
    except ValueError:
        return a[0], int(a[1])


def ip_key(ip):
    """The unit of the rate limits: an IPv4 address, an IPv6 /64 (one home
    has 2^64 addresses)."""
    if ':' not in ip:
        return ip
    try:
        return str(ipaddress.ip_network(ip.split('%')[0] + '/64', strict=False))
    except ValueError:
        return ip


def pack_addr(a):
    ip = ipaddress.ip_address(a[0])
    return bytes([ip.version]) + ip.packed + struct.pack('>H', a[1])


def unpack_addr(b, off):
    """((address, port), new offset); ValueError on garbage."""
    if off >= len(b):
        raise ValueError('short')
    fam = b[off]
    n = {4: 4, 6: 16}.get(fam)
    if n is None or off + 1 + n + 2 > len(b):
        raise ValueError('bad address')
    ip = str(ipaddress.ip_address(b[off + 1:off + 1 + n]))
    port = struct.unpack('>H', b[off + 1 + n:off + 3 + n])[0]
    return (ip, port), off + 3 + n


def ms():
    return int(time.time() * 1000)


def fresh(ts_ms, now=None):
    return abs((now or time.time()) - ts_ms / 1000.0) <= FRESH


def parse_reg(b):
    """The fields of a REG datagram (without checking any MAC)."""
    if len(b) < 4 + 16 + 1 + 1 + 8 + 8 + 8 + 1 + MACLEN + 1:
        raise ValueError('short')
    o = 4
    rid, side, flags = b[o:o + 16], b[o + 16], b[o + 17]
    o += 18
    session, sts, ts = b[o:o + 8], struct.unpack('>Q', b[o + 8:o + 16])[0], struct.unpack('>Q', b[o + 16:o + 24])[0]
    o += 24
    n = b[o]
    o += 1
    cands = []
    for _ in range(n):
        a, o = unpack_addr(b, o)
        cands.append(a)
    if o + MACLEN + 1 > len(b):
        raise ValueError('short')
    blob_end = o + MACLEN
    tag = b[o:blob_end]
    cl = b[blob_end]
    cookie = b[blob_end + 1:blob_end + 1 + cl]
    if len(cookie) != cl:
        raise ValueError('short cookie')
    rest = b[blob_end + 1 + cl:]
    return {'rid': rid, 'side': side, 'flags': flags, 'session': session, 'sts': sts, 'ts': ts,
            'cands': cands, 'mac': tag, 'blob': b[:blob_end], 'signed': b[:o], 'cookie': cookie,
            'smac_data': b[:blob_end + 1 + cl], 'smac': rest}


def make_reg(rid, side, flags, session, sts, cands, key, cookie=b'', server_key=None):
    body = hdr(T_REG) + rid + bytes([side, flags]) + session + struct.pack('>QQ', sts, ms()) + \
        bytes([len(cands)]) + b''.join(pack_addr(c) for c in cands)
    b = body + mac(key, body) + bytes([len(cookie)]) + cookie
    if server_key:
        b += mac(server_key, b)
    return b


def make_probe(nonce, other=False):
    b = hdr(T_PROBE) + nonce + bytes([PR_OTHER if other else 0])
    return b + b'\0' * ((PROBE_OTHER_MIN if other else PROBE_MIN) - len(b))


def parse_seen(b):
    o = 4
    nonce = b[o:o + 8]
    addr, o = unpack_addr(b, o + 8)
    sport = struct.unpack('>H', b[o:o + 2])[0]
    n = b[o + 2]
    ports = [struct.unpack('>H', b[o + 3 + 2 * i:o + 5 + 2 * i])[0] for i in range(n)]
    return nonce, addr, sport, ports


def parse_info(b):
    o = 4
    rid, side, flags = b[o:o + 16], b[o + 16], b[o + 17]
    you, o = unpack_addr(b, o + 18)
    r = {'rid': rid, 'side': side, 'flags': flags, 'you': you, 'peer': None, 'blob': None,
         'you_all': [you], 'peer_all': []}
    if flags & I_PEER:
        r['peer'], o = unpack_addr(b, o)
        bl = struct.unpack('>H', b[o:o + 2])[0]
        r['blob'] = b[o + 2:o + 2 + bl]
        if len(r['blob']) != bl:
            raise ValueError('short blob')
        o += 2 + bl
        r['peer_all'] = [r['peer']]
    if o < len(b) and b[o:o + 1] == b'X':
        n = b[o + 1]
        o += 2
        you_all, peer_all = [], []
        for _ in range(n):
            k = b[o]
            a, o = unpack_addr(b, o + 1)
            (you_all if k == EXT_YOU else peer_all).append(a)
        r['you_all'] = you_all or r['you_all']
        r['peer_all'] = peer_all or r['peer_all']
    return r


# ---------------------------------------------------------------------------
# The server.

class Bucket:
    """A token bucket: RATE per second, up to BURST."""
    __slots__ = ('rate', 'burst', 'tokens', 't')

    def __init__(self, rate, burst):
        self.rate, self.burst, self.tokens, self.t = rate, burst, burst, time.time()

    def take(self, n=1.0, now=None):
        now = now or time.time()
        self.tokens = min(self.burst, self.tokens + (now - self.t) * self.rate)
        self.t = now
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False


class Reg:
    """One line end's registration over one address family."""
    __slots__ = ('addr', 'sock', 'blob', 'flags', 'session', 't', 'relay_pk', 'relay_by', 'relayed', 'prev',
                 'conflict')

    def __init__(self, addr, sock, p, now):
        self.addr, self.sock, self.blob, self.flags, self.session, self.t = addr, sock, p['blob'], p['flags'], \
            p['session'], now
        self.prev = None                                # (addr, session) before the last change
        self.conflict = 0                               # when two ends last took turns as this one
        self.relay_pk = Bucket(500, 1000)               # packets/s through the relay
        self.relay_by = Bucket(256 * 1024, 512 * 1024)  # bytes/s
        self.relayed = 0


DEFAULT_BINDS = ('0.0.0.0', '::')


class Server:
    EXPIRE = 60             # s: a registration not renewed is forgotten
    MAX_REGS = 20000
    MAX_REGS_PER_IP = 64    # per IPv4 address / IPv6 /64
    MAX_IPS = 65536

    def __init__(self, ports, bind=None, relay=False, key=None, log=print, ip_rate=60, ip_burst=120,
                 relay_total=2 * 1024 * 1024):
        self.ports, self.relay, self.key, self.log = list(ports), relay, key, log
        binds = [bind] if isinstance(bind, str) else list(bind or DEFAULT_BINDS)
        self.socks = {}                        # socket -> (port, family, bound address)
        self.skipped = []
        for b in binds:
            fam = socket.AF_INET6 if ':' in b else socket.AF_INET
            for p in self.ports:
                try:
                    s = socket.socket(fam, socket.SOCK_DGRAM)
                    if fam == socket.AF_INET6:
                        # IPv6 only: IPv4 has its own socket (no ::ffff: addresses, the same on every system)
                        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    s.bind((b, p))
                except OSError as e:
                    if bind is None and fam == socket.AF_INET6:
                        # the default: a machine without IPv6 serves IPv4 only
                        self.skipped.append('%s port %d: %s' % (b, p, e))
                        continue
                    raise
                self.socks[s] = (p, family(b), b)
        if not self.socks:
            raise OSError('no socket could be bound')
        self.secret = os.urandom(32)          # for cookies; new at every start
        self.regs = {}                         # (rid, side, family) -> Reg
        self.per_ip = {}                       # ip_key -> number of registrations
        self.buckets = {}                      # ip_key -> Bucket
        self.ip_rate, self.ip_burst = ip_rate, ip_burst
        self.relay_total = Bucket(relay_total, relay_total)
        self.stats = dict.fromkeys(('rx', 'tx', 'big', 'limited', 'strange', 'badkey', 'cookies', 'regs',
                                    'probes', 'relayed', 'relay_refused'), 0)
        self.t_stats = time.time()

    def listening(self):
        return ', '.join('%s port %d' % (b if ':' not in b else '[%s]' % b, p)
                         for p, f, b in sorted(self.socks.values(), key=lambda x: (x[1], x[2], x[0])))

    def cookie(self, addr, rid, side, epoch):
        return mac(self.secret, pack_addr(addr) + rid + bytes([side]) + struct.pack('>Q', epoch))

    def good_cookie(self, c, addr, rid, side, now):
        e = int(now // 60)
        return len(c) == MACLEN and any(hmac.compare_digest(c, self.cookie(addr, rid, side, x)) for x in (e, e - 1))

    def send(self, sock, b, addr):
        try:
            sock.sendto(b, addr)
            self.stats['tx'] += 1
        except OSError:
            pass

    def expire(self, now):
        for k, r in list(self.regs.items()):
            if now - r.t > self.EXPIRE:
                self.drop(k)

    def drop(self, k):
        r = self.regs.pop(k, None)
        if r:
            ip = ip_key(r.addr[0])
            self.per_ip[ip] = self.per_ip.get(ip, 1) - 1
            if self.per_ip[ip] <= 0:
                self.per_ip.pop(ip, None)

    def end(self, rid, side, prefer=4):
        """The registrations of one line end, those over family PREFER first."""
        return [r for r in (self.regs.get((rid, side, prefer)), self.regs.get((rid, side, 10 - prefer))) if r]

    def info(self, rid, side, fam):
        """The INFO datagram for end SIDE of RID registered over FAM."""
        me = self.regs[(rid, side, fam)]
        mine = self.end(rid, side, fam)
        others = self.end(rid, 1 - side, fam)
        flags = (I_RELAY if self.relay else 0) | (I_PEER if others else 0) | \
            (I_CONFLICT if time.time() - me.conflict < self.EXPIRE else 0)
        b = hdr(T_INFO) + rid + bytes([side, flags]) + pack_addr(me.addr)
        if others:
            # the address over the same family when there is one (older bridges use only this one);
            # the newest registration (they carry the same candidates)
            newest = max(others, key=lambda r: r.t)
            b += pack_addr(others[0].addr) + struct.pack('>H', len(newest.blob)) + newest.blob
        ext = [(EXT_YOU, r.addr) for r in mine] + [(EXT_PEER, r.addr) for r in others]
        b += b'X' + bytes([len(ext)]) + b''.join(bytes([k]) + pack_addr(a) for k, a in ext)
        return b

    def handle(self, sock, b, addr, now):
        self.stats['rx'] += 1
        if len(b) > MAXPKT:
            self.stats['big'] += 1
            return
        ip = ip_key(addr[0])
        bk = self.buckets.get(ip)
        if bk is None:
            if len(self.buckets) >= self.MAX_IPS:
                self.stats['limited'] += 1
                return
            bk = self.buckets[ip] = Bucket(self.ip_rate, self.ip_burst)
        t = ptype(b)
        # relayed traffic has its own (larger) limits per registration
        if t != T_RELAY and not bk.take(1, now):
            self.stats['limited'] += 1
            return
        if t == T_PROBE:
            if len(b) < PROBE_MIN:
                self.stats['strange'] += 1
                return
            self.stats['probes'] += 1
            ports = self.ports[:4]
            def seen(s):
                return hdr(T_SEEN) + b[4:12] + pack_addr(addr) + struct.pack('>HB', self.socks[s][0], len(ports)) + \
                    b''.join(struct.pack('>H', p) for p in ports)
            self.send(sock, seen(sock), addr)
            if len(b) >= PROBE_OTHER_MIN and b[12] & PR_OTHER:
                # a datagram that is not a reply: does it get through the sender's NAT / firewall?
                # (two answers, together still smaller than the question)
                p0, f0, b0 = self.socks[sock]
                for s2, (p2, f2, b2) in self.socks.items():
                    if f2 == f0 and b2 == b0 and p2 != p0:
                        self.send(s2, seen(s2), addr)
                        break
        elif t == T_REG:
            self.reg(sock, b, addr, now)
        elif t == T_RELAY:
            self.relay_one(sock, b, addr, now)
        else:
            self.stats['strange'] += 1

    def reg(self, sock, b, addr, now):
        try:
            p = parse_reg(b)
        except (ValueError, IndexError):
            self.stats['strange'] += 1
            return
        if p['side'] not in (0, 1) or not fresh(p['ts'], now):
            self.stats['strange'] += 1
            return
        if self.key is not None:
            if len(p['smac']) != MACLEN or not ok_mac(self.key, p['smac_data'], p['smac']):
                self.stats['badkey'] += 1
                return
        rid, side = p['rid'], p['side']
        if not self.good_cookie(p['cookie'], addr, rid, side, now):
            # return routability first: the answer is smaller than the question
            self.stats['cookies'] += 1
            self.send(sock, hdr(T_COOKIE) + rid + bytes([side]) +
                      self.cookie(addr, rid, side, int(now // 60)), addr)
            return
        fam = family(addr)
        k = (rid, side, fam)
        ipk = ip_key(addr[0])
        old = self.regs.get(k)
        if old is None:
            if len(self.regs) >= self.MAX_REGS or self.per_ip.get(ipk, 0) >= self.MAX_REGS_PER_IP:
                self.stats['limited'] += 1
                return
            self.per_ip[ipk] = self.per_ip.get(ipk, 0) + 1
            r = self.regs[k] = Reg(addr, sock, p, now)
            what = 'new'
            self.stats['regs'] += 1
            quiet = False
        else:
            what = None
            if old.addr != addr:
                what = 'moved from %s' % fmt_addr(old.addr)
                ok = ip_key(old.addr[0])
                self.per_ip[ok] = self.per_ip.get(ok, 1) - 1
                if self.per_ip[ok] <= 0:
                    self.per_ip.pop(ok, None)
                self.per_ip[ipk] = self.per_ip.get(ipk, 0) + 1
            elif old.session != p['session']:
                what = 'restarted'
            if what and old.prev == (addr, p['session']) and now - old.t < 30:
                # back to where it was a moment ago: not a move but two bridges (two machines, or two
                # line ends that both think they are this side) registering in turn
                if now - old.conflict > self.EXPIRE:
                    self.log('CONFLICT: %s and %s both register as side %d of %s (both ends think they are '
                             'the same end of the line: side 0 is the lower IMP number)' % (
                                 fmt_addr(addr), fmt_addr(old.addr), side, rid.hex()[:12]))
                old.conflict = now
            quiet = now - old.conflict < self.EXPIRE      # (the conflict is logged once, not every turn)
            if what:
                old.prev = (old.addr, old.session)
            old.addr, old.sock, old.blob, old.flags, old.t = addr, sock, p['blob'], p['flags'], now
            old.session = p['session']
            r = old
        # the same end over the other family: linked by the session; one of an
        # older session is gone (the bridge restarted, perhaps without that family)
        twin = self.regs.get((rid, side, 10 - fam))
        if twin is not None and twin.session != p['session']:
            self.drop((rid, side, 10 - fam))
            twin = None
        others = self.end(rid, 1 - side, fam)
        if what and not quiet:
            self.log('%s side %d of %s from %s%s%s%s' % (
                what, side, rid.hex()[:12], fmt_addr(addr), ' (relay wanted)' if p['flags'] & F_RELAY else '',
                ' (also %s)' % fmt_addr(twin.addr) if twin else '',
                '; peer at %s' % ', '.join(fmt_addr(o.addr) for o in others) if others else '; peer not here yet'))
        self.send(sock, self.info(rid, side, fam), addr)
        if what:
            # tell the other end at once (over each family it registered): both then punch at the same time
            for o in others:
                self.send(o.sock, self.info(rid, 1 - side, family(o.addr)), o.addr)

    def relay_one(self, sock, b, addr, now):
        if len(b) < 4 + 17 + 4:
            self.stats['strange'] += 1
            return
        rid, side = b[4:20], b[20]
        r = self.regs.get((rid, side, family(addr)))
        if not self.relay or r is None or r.addr != addr or not r.flags & F_RELAY or side not in (0, 1):
            self.stats['relay_refused'] += 1
            return
        others = self.end(rid, 1 - side, family(addr))
        inner = b[21:]
        if not others or ptype(inner) not in (T_PEER, T_DATA, T_DESC):
            self.stats['relay_refused'] += 1
            return
        other = others[0]           # over the same family if it registered so, else the other: the relay
        if not (r.relay_pk.take(1, now) and r.relay_by.take(len(inner), now) and   # joins families too
                self.relay_total.take(len(inner), now)):
            self.stats['limited'] += 1
            return
        if r.relayed == 0:
            self.log('relaying side %d of %s (%s -> %s)' % (side, rid.hex()[:12], fmt_addr(addr),
                                                           fmt_addr(other.addr)))
        r.relayed += 1
        self.stats['relayed'] += 1
        self.send(other.sock, hdr(T_RELAYED) + inner, other.addr)

    def serve(self, until=None):
        last = time.time()
        while until is None or time.time() < until:
            rd, _, _ = select.select(list(self.socks), [], [], 1.0)
            now = time.time()
            for s in rd:
                try:
                    b, addr = s.recvfrom(65535)
                except OSError:
                    continue
                self.handle(s, b, norm_addr(addr[:2]), now)
            if now - last > 5:
                last = now
                self.expire(now)
                for ip in [ip for ip, bk in self.buckets.items() if now - bk.t > 120]:
                    del self.buckets[ip]
            if now - self.t_stats > 600:
                self.t_stats = now
                self.log('stats: %d registrations (%d IPv6); %s' % (
                    len(self.regs), sum(1 for k in self.regs if k[2] == 6),
                    ' '.join('%s=%d' % kv for kv in self.stats.items())))


def main(argv=None):
    ap = argparse.ArgumentParser(description='rendezvous server for arpanet-zoo joining lines (UDP, IPv4 and IPv6)')
    ap.add_argument('--port', type=int, action='append', help='UDP port (default 4004; may be repeated: '
                    'a second port lets arpa link test estimate the NAT type)')
    ap.add_argument('--bind', action='append', help='address to listen on, IPv4 or IPv6 (may be repeated; '
                    'default 0.0.0.0 and ::, i.e. both families; --bind 0.0.0.0 alone: IPv4 only, '
                    '--bind :: alone: IPv6 only)')
    ap.add_argument('--relay', action='store_true', help='also forward the traffic of lines that ask for it '
                    '(off by default: the fallback where punching fails)')
    ap.add_argument('--key', help='a server key: only registrations that carry its MAC are served '
                    '(the bridges get it with "server_key"); KEY or @FILE')
    ap.add_argument('--quiet', action='store_true', help='no log of registrations')
    a = ap.parse_args(argv)
    key = a.key
    if key and key.startswith('@'):
        key = open(key[1:]).read().strip()
    log = (lambda m: None) if a.quiet else \
        (lambda m: print('%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), m), flush=True))
    try:
        srv = Server(a.port or [4004], [x.strip('[]') for x in a.bind] if a.bind else None, a.relay,
                     key.encode() if key else None, log)
    except OSError as e:
        sys.exit('rendezvous: %s' % e)
    log('rendezvous server on UDP %s%s%s' % (srv.listening(),
        ', RELAY ON' if a.relay else ', no relay', ', server key required' if key else ''))
    for x in srv.skipped:
        log('no IPv6: %s' % x)
    try:
        srv.serve()
    except KeyboardInterrupt:
        log('stopped')


if __name__ == '__main__':
    main()
