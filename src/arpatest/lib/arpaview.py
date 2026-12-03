"""arpaview: the shared view of a joined network (doc/design.md, "The shared view").

Every segment publishes its description (what `arpa export` prints) to its
neighbours over the authenticated channel of its line bridges, and passes on
what it has learned from its other neighbours, so that everybody in a joined
network sees all of it without exchanging files by hand.

  * On the wire (tools/rendezvous.py has the layouts): DESC datagrams of the
    line bridges (lib/arpalink.py), HMAC'd and replay-checked like the IMP's
    datagrams, sent only to a peer whose PEER datagrams say it speaks them
    (the P_DESC flag; an older bridge neither sets it nor ever gets one).  A
    description travels as zlib'd JSON in fragments of at most FRAG bytes;
    the receiver asks for what it misses (WANT) and confirms a complete
    version (HAVE).  Its version is the hash of what travels; the sender
    offers it again when it changes and every OFFER_EVERY seconds.
  * What travels, a *bundle*: {"format": "arpanet-zoo-view", "v": 1, "from":
    SENDER, "segments": [{"segment": ORIGIN, "path": [ORIGIN, ..., SENDER],
    "exported", "hash", "export": {arpa export of ORIGIN}}]}.  The sender's
    own description has path [SENDER]; one it passes on has the path it came
    by with the sender appended.  Nothing in it is a secret or a local path.
  * On disk (the runtime of the machine that runs the bridge, never the
    repository): RUNTIME/view/out.json (ours and what we pass on, written by
    `arpa _view`, which a bridge runs when the description or a received
    bundle changed), RUNTIME/view/in/line-A-B.json (the bundle received over
    line A-B, written by its bridge).
  * Importing (Net): every bundle received over a line whose setting accepts
    descriptions becomes foreign segments, as if their exports were in
    peers/: never one that claims an IMP, host name or address of ours, never
    one whose path contains us, at most HOP_LIMIT hops (or only direct
    neighbours: "direct_only"); two segments that claim the same IMP number,
    host name or address are a conflict, and neither claim is used until it
    is resolved.  A manual "foreign" segment whose file is there wins over
    what a line brings.

Standard library only; the bridge side (DescLink) needs nothing of arpa.
"""

import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import time
import zlib

FORMAT = 'arpanet-zoo-view'
OUT_FORMAT = 'arpanet-zoo-view-out'
IN_FORMAT = 'arpanet-zoo-view-in'
FRAG = 1024            # bytes of the compressed bundle per FRAG datagram
MAX_FRAGS = 512        # 512 KB compressed at most
MAX_JSON = 4 << 20     # 4 MB uncompressed at most
OFFER_EVERY = 60       # s between OFFERs of an unchanged version the peer has
OFFER_RETRY = 5        # s between OFFERs the peer has not answered with HAVE
WANT_EVERY = 1.0       # s between WANTs while fragments are missing
FRAGS_PER_WANT = 64    # fragments sent for one WANT
ASM_GIVE_UP = 120      # s: a version that does not complete is dropped
WATCH_EVERY = 3.0      # s between looks at the description's files (bridge)
REGEN_MIN = 5.0        # s between two runs of `arpa _view` by one bridge
HOP_LIMIT = 4          # default: descriptions at most this many segments away
MAX_IMPS, MAX_HOSTS = 64, 256    # per segment
NAME_RX = re.compile(r'[A-Z][A-Z0-9-]{0,38}')      # a host name every table format takes (ELF: <= 12)
SEG_RX = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,40}')


def canon(d):
    return json.dumps(d, sort_keys=True, separators=(',', ':'))


def hash_of(d):
    return hashlib.sha256(canon(d).encode()).hexdigest()[:16]


def write_json(path, d, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = '%s.tmp%d' % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, 'w') as f:
        json.dump(d, f, indent=1)
        f.write('\n')
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ago(t, now=None):
    if not t:
        return '?'
    s = max(0, (now or time.time()) - t)
    if s < 90:
        return '%d s ago' % s
    if s < 5400:
        return '%d min ago' % (s / 60)
    if s < 2 * 86400:
        return '%.1f h ago' % (s / 3600)
    return '%d days ago' % (s / 86400)


def line_key(a, b):
    return '%d-%d' % (a, b)


def in_name(a, b):
    lo, hi = sorted((a, b))
    return 'line-%d-%d.json' % (lo, hi)


# ---------------------------------------------------------------------------
# The bridge's side: DESC datagrams over one line (lib/arpalink.py Bridge).

class DescLink:
    """Publishes the bundle for this line (from RUNTIME/view/out.json) to the
    peer bridge and stores the peer's (RUNTIME/view/in/line-A-B.json).  CFG:
    out, in, line, peer_imp, watch (files whose change means the description
    may have changed), regen (argv of `arpa _view`), publish, store."""

    def __init__(self, bridge, cfg):
        import rendezvous as RV
        self.RV = RV
        self.b, self.cfg = bridge, cfg
        self.out_blob, self.out_hash, self.out_made, self.out_n = None, None, 0, 0
        self.out_mtime = None
        self.peer_ok = False           # the peer's PEER datagrams carry P_DESC (this session)
        self.peer_has = None           # the version it confirmed (HAVE)
        self.next_offer = 0
        self.offers = 0
        self.asm = None                # {'hash', 'n', 'size', 'frags': {}, 't', 'made'}
        self.next_want = 0
        cur = read_json(cfg['in']) or {}
        self.in_hash = cur.get('version')
        self.in_time = cur.get('received')
        self.next_watch = 0
        self.last_regen = 0
        self.stamp = None
        self.c = dict.fromkeys(('offer_tx', 'offer_rx', 'want_tx', 'want_rx', 'frag_tx', 'frag_rx', 'have_tx',
                                'have_rx', 'bad', 'complete', 'regen', 'regen_fail'), 0)
        self.load_out(time.time())

    # -- what we publish
    def watched(self):
        fs = list(self.cfg.get('watch') or [])
        d = os.path.dirname(self.cfg['in'])
        try:
            fs += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith('.json')]
        except OSError:
            pass
        out = []
        for f in fs:
            try:
                out.append((f, os.stat(f).st_mtime_ns))
            except OSError:
                out.append((f, None))
        return out

    def regen(self, now):
        """Run `arpa _view` when a watched file is newer than out.json (one
        bridge does it; the others then find out.json fresh)."""
        try:
            om = os.stat(self.cfg['out']).st_mtime_ns
        except OSError:
            om = 0
        st = self.watched()
        if st == self.stamp and om:
            return
        newest = max([m for f, m in st if m] or [0])
        self.stamp = st
        if om >= newest or not self.cfg.get('regen') or now - self.last_regen < REGEN_MIN:
            if om < newest:
                self.stamp = None          # try again once REGEN_MIN has passed
            return
        self.last_regen = now
        self.c['regen'] += 1
        try:
            r = subprocess.run(self.cfg['regen'], capture_output=True, text=True, timeout=60,
                               stdin=subprocess.DEVNULL)
            if r.returncode:
                self.c['regen_fail'] += 1
                self.b.event('arpa _view failed (exit %d): %s' % (r.returncode, (r.stderr or r.stdout).strip()[-200:]))
        except (OSError, subprocess.TimeoutExpired) as e:
            self.c['regen_fail'] += 1
            self.b.event('arpa _view failed: %s' % e)

    def load_out(self, now):
        try:
            m = os.stat(self.cfg['out']).st_mtime_ns
        except OSError:
            return
        if m == self.out_mtime:
            return
        self.out_mtime = m
        d = read_json(self.cfg['out'])
        if not d or d.get('format') != OUT_FORMAT:
            return
        bundle = bundle_for(d, self.cfg.get('line'), (read_json(self.cfg['in']) or {}).get('bundle'))
        if bundle is None:
            return
        blob = zlib.compress(canon(bundle).encode(), 9)
        h = hashlib.sha256(blob).digest()[:16]
        if h == self.out_hash:
            return
        n = (len(blob) + FRAG - 1) // FRAG
        if n > MAX_FRAGS:
            self.b.event('our description is too large to send (%d bytes compressed)' % len(blob))
            return
        old = self.out_hash
        self.out_blob, self.out_hash, self.out_made, self.out_n = blob, h, int(now * 1000), n
        self.next_offer = now
        self.b.event('our description %s: version %s, %d segments, %d bytes in %d fragments' % (
            'changed' if old else 'ready', h.hex(), len(bundle['segments']), len(blob), n))

    # -- datagrams
    def send(self, op, body):
        self.b.send_desc(op, body)

    def offer(self, now):
        self.send(self.RV.D_OFFER, self.out_hash + struct.pack('>QIH', self.out_made, len(self.out_blob), self.out_n))
        self.c['offer_tx'] += 1
        self.offers += 1
        self.next_offer = now + (OFFER_EVERY if self.peer_has == self.out_hash else OFFER_RETRY)

    def want(self, now):
        a = self.asm
        bits = bytearray((a['n'] + 7) // 8)
        for i in range(a['n']):
            if i not in a['frags']:
                bits[i // 8] |= 1 << (i % 8)
        self.send(self.RV.D_WANT, a['hash'] + struct.pack('>H', a['n']) + bytes(bits))
        self.c['want_tx'] += 1
        self.next_want = now + WANT_EVERY

    def on_peer_flags(self, flags, new_session):
        ok = bool(flags & self.RV.P_DESC)
        if new_session:
            self.peer_has = None            # a restarted peer may have lost what we sent
            self.asm = None
            self.next_offer = 0
        if ok and not self.peer_ok:
            self.next_offer = 0
        self.peer_ok = ok

    def on_desc(self, op, body, now):
        RV = self.RV
        try:
            if op == RV.D_OFFER:
                h = body[:16]
                made, size, n = struct.unpack('>QIH', body[16:30])
                self.c['offer_rx'] += 1
                if h.hex() == self.in_hash:
                    self.send(RV.D_HAVE, h)
                    self.c['have_tx'] += 1
                    return
                if not 0 < n <= MAX_FRAGS or size > n * FRAG or size <= (n - 1) * FRAG:
                    self.c['bad'] += 1
                    return
                if not self.cfg.get('store', True):
                    return
                if self.asm is None or self.asm['hash'] != h:
                    self.asm = {'hash': h, 'n': n, 'size': size, 'frags': {}, 't': now, 'made': made}
                self.want(now)
            elif op == RV.D_WANT:
                h = body[:16]
                self.c['want_rx'] += 1
                if h != self.out_hash or self.out_blob is None:
                    if self.out_hash:
                        self.next_offer = now           # it wants an old version: tell it the present one
                    return
                n = struct.unpack('>H', body[16:18])[0]
                bits = body[18:]
                if n != self.out_n:
                    self.c['bad'] += 1
                    return
                sent = 0
                for i in range(n):
                    if i // 8 < len(bits) and bits[i // 8] & (1 << (i % 8)):
                        self.send(RV.D_FRAG, h + struct.pack('>HH', i, n) + self.out_blob[i * FRAG:(i + 1) * FRAG])
                        self.c['frag_tx'] += 1
                        sent += 1
                        if sent >= FRAGS_PER_WANT:
                            break
            elif op == RV.D_FRAG:
                h = body[:16]
                i, n = struct.unpack('>HH', body[16:20])
                self.c['frag_rx'] += 1
                a = self.asm
                if a is None or a['hash'] != h or n != a['n'] or i >= n:
                    return
                a['frags'][i] = bytes(body[20:])
                if len(a['frags']) == n:
                    self.complete(now)
                elif i == n - 1 or len(a['frags']) % FRAGS_PER_WANT == 0:
                    self.next_want = min(self.next_want, now + 0.2)
            elif op == RV.D_HAVE:
                self.c['have_rx'] += 1
                if body[:16] == self.out_hash:
                    if self.peer_has != self.out_hash:
                        self.b.event('the peer has our description (version %s)' % self.out_hash.hex())
                    self.peer_has = self.out_hash
                    self.next_offer = now + OFFER_EVERY
            else:
                self.c['bad'] += 1
        except (struct.error, IndexError, ValueError):
            self.c['bad'] += 1

    def complete(self, now):
        a, self.asm = self.asm, None
        blob = b''.join(a['frags'][i] for i in range(a['n']))
        if len(blob) != a['size'] or hashlib.sha256(blob).digest()[:16] != a['hash']:
            self.c['bad'] += 1
            self.b.event('a description from the peer did not check (version %s)' % a['hash'].hex())
            return
        try:
            z = zlib.decompressobj()
            raw = z.decompress(blob, MAX_JSON)
            if z.unconsumed_tail:
                raise ValueError('larger than %d bytes' % MAX_JSON)
            bundle = json.loads(raw.decode('utf-8'))
            why = check_bundle(bundle)
            if why:
                raise ValueError(why)
        except (ValueError, zlib.error, UnicodeDecodeError) as e:
            self.c['bad'] += 1
            self.b.event('a description from the peer was refused: %s' % e)
            return
        self.c['complete'] += 1
        self.in_hash, self.in_time = a['hash'].hex(), now
        write_json(self.cfg['in'], {'format': IN_FORMAT, 'line': self.cfg.get('line'), 'id': self.b.cfg.get('id'),
                                    'imp': self.b.cfg.get('imp'), 'peer_imp': self.cfg.get('peer_imp'),
                                    'received': now, 'made': a['made'] / 1000.0, 'version': self.in_hash,
                                    'size': len(blob), 'bundle': bundle})
        self.b.event('description from the peer (%s): version %s, %s' % (bundle.get('from'), self.in_hash, ', '.join(
            '%s%s' % (s.get('segment'), ' via %s' % ', '.join(s['path'][1:]) if len(s.get('path', [])) > 1 else '')
            for s in bundle['segments'])))
        self.send(self.RV.D_HAVE, a['hash'])
        self.c['have_tx'] += 1
        self.stamp = None                       # (our bundle for other lines may change: arpa _view)

    def tick(self, now):
        if now >= self.next_watch:
            self.next_watch = now + WATCH_EVERY
            self.regen(now)
            self.load_out(now)
        if not self.b.peer_reachable(now):
            return
        if self.peer_ok and self.out_hash and self.cfg.get('publish', True) and now >= self.next_offer:
            self.offer(now)
        if self.asm:
            if now - self.asm['t'] > ASM_GIVE_UP:
                self.b.event('a description from the peer did not complete in %d s: dropped' % ASM_GIVE_UP)
                self.asm = None
            elif now >= self.next_want:
                self.want(now)

    def status(self, now):
        return {'speaks': True, 'peer_speaks': self.peer_ok, 'publish': self.cfg.get('publish', True),
                'store': self.cfg.get('store', True),
                'ours': self.out_hash.hex() if self.out_hash else None, 'ours_size': len(self.out_blob or b''),
                'peer_has_ours': bool(self.out_hash and self.peer_has == self.out_hash),
                'theirs': self.in_hash, 'theirs_received': self.in_time,
                'receiving': {'version': self.asm['hash'].hex(), 'have': len(self.asm['frags']), 'of': self.asm['n']}
                if self.asm else None,
                'counters': dict(self.c)}


def check_bundle(b):
    """None if B looks like a bundle, else why not."""
    if not isinstance(b, dict) or b.get('format') != FORMAT:
        return 'not a %s bundle' % FORMAT
    if not isinstance(b.get('from'), str) or not isinstance(b.get('segments'), list):
        return 'no "from" or "segments"'
    if len(b['segments']) > 64:
        return 'more than 64 segments'
    for s in b['segments']:
        if not isinstance(s, dict) or not isinstance(s.get('export'), dict) or not isinstance(s.get('path'), list) \
                or not s['path'] or not all(isinstance(x, str) for x in s['path']):
            return 'a segment without "export" or "path"'
        if s['path'][-1] != b['from']:
            return 'segment %s: its path does not end with the sender %s' % (s.get('segment'), b['from'])
    return None


def bundle_for(out, line, theirs):
    """The bundle we send over LINE: our own description and those we pass
    on, except what came to us over LINE itself and what the peer's own
    bundle (THEIRS) says it has seen already (its path contains the peer)."""
    me = out['segment']
    peer = (theirs or {}).get('from')
    segs = [dict(out['own'], path=[me])]
    limit = out.get('hop_limit', HOP_LIMIT)
    for e in out.get('relay', []):
        if e.get('line') == line:
            continue
        path = list(e['path']) + [me]
        if len(path) > limit or (peer and peer in e['path']):
            continue
        x = {k: v for k, v in e.items() if k in ('segment', 'exported', 'hash', 'export')}
        x['path'] = path
        segs.append(x)
    return {'format': FORMAT, 'v': 1, 'from': me, 'segments': segs}


# ---------------------------------------------------------------------------
# arpa's side: settings, the files, importing into Net, out.json.

def view_dir(net):
    return os.path.join(net.run, 'view')


def in_dir(net):
    return os.environ.get('ARPA_VIEW_IN') or os.path.join(view_dir(net), 'in')


def settings(net):
    """The view's settings: the description's "view" and links.local.json's
    "view" (which wins): hop_limit, direct_only, refuse [segment names]."""
    s = {'hop_limit': HOP_LIMIT, 'direct_only': False, 'refuse': []}
    for src in (net.d.get('view') or {}, net.links.get('view') or {}):
        for k in ('hop_limit', 'direct_only'):
            if k in src:
                s[k] = src[k]
        if 'refuse' in src:
            s['refuse'] = list(src['refuse'])
    s['refuse'] = sorted({x for x in s['refuse']})
    return s


def line_setting(net, ln, key):
    """accept_description / publish_description of a line through bridges:
    the link's entry in links.local.json, else the description's via, else
    true (the peer is authenticated by the line's secret)."""
    via = ln.get('via') or {}
    link = net.links.get('links', {}).get(via.get('id'), {}) if via else {}
    for src in (link, via):
        if key in src:
            return bool(src[key])
    return True


def border_via_lines(net):
    """[(our IMP, foreign IMP, line)] of the joining lines through bridges."""
    out = []
    for ln in net.lines:
        if ln['foreign'] or not ln['border'] or not ln.get('via') or ln['state'] != 'active':
            continue
        a, b = net.impnum[ln['a']], net.impnum[ln['b']]
        o, f = (b, a) if a.foreign else (a, b)
        out.append((o, f, ln))
    return out


def read_sources(net, imps_cfg, lines_cfg):
    """The bundles to import: [{'kind': 'line', 'line': 'a-b', 'file', 'data', 'accept', 'far'}] for every
    joining line through bridges (of the description as merged; Net's lines do not exist yet)."""
    out = []
    impcfg = {e['number']: e for e in imps_cfg}
    d = in_dir(net)
    for c in lines_cfg:
        if c.get('state', 'active') != 'active':
            continue
        a, b = c['imps']
        ea, eb = impcfg.get(a), impcfg.get(b)
        if ea is None or eb is None:
            continue
        fa, fb = ea.get('state') == 'foreign', eb.get('state') == 'foreign'
        if fa == fb:
            continue
        via = net.line_via(c, a, b)
        if not via:
            continue
        ln = {'via': via}
        p = os.path.join(d, in_name(a, b))
        data = read_json(p)
        out.append({'kind': 'line', 'line': line_key(a, b), 'file': p, 'data': data, 'via': via,
                    'accept': line_setting(net, ln, 'accept_description'),
                    'publish': line_setting(net, ln, 'publish_description'),
                    'ours': b if fa else a, 'far': a if fa else b,
                    'far_segment': (ea if fa else eb).get('segment')})
    return out


def valid_host_name(n):
    return isinstance(n, str) and bool(NAME_RX.fullmatch(n.upper()))


def clean_export(exp, warn):
    """The parts of a learned export that are used, checked: IMPs 0-63,
    hosts with acceptable names and addresses.  WARN(text) for what is left out."""
    imps, hosts = [], []
    seen = set()
    for e in (exp.get('imps') or [])[:MAX_IMPS]:
        n = e.get('number') if isinstance(e, dict) else None
        if not isinstance(n, int) or not 0 <= n <= 63 or n in seen:
            warn('IMP entry %r left out' % (e,))
            continue
        seen.add(n)
        imps.append({'number': n, 'name': 'IMP %d' % n, 'site': str(e.get('site'))[:20] if e.get('site') else None,
                     'state': e.get('state') if e.get('state') in ('active', 'planned') else 'active'})
    for e in (exp.get('hosts') or [])[:MAX_HOSTS]:
        if not isinstance(e, dict) or not isinstance(e.get('name'), str) or not isinstance(e.get('imp'), int) \
                or not isinstance(e.get('host'), int) or not 0 <= e['imp'] <= 63 or not 0 <= e['host'] <= 3:
            warn('host entry %r left out' % (e,))
            continue
        h = {'name': e['name'].upper(), 'imp': e['imp'], 'host': e['host'],
             'state': e.get('state') if e.get('state') in ('active', 'planned') else 'active'}
        for k in ('type', 'os', 'hardware'):
            if isinstance(e.get(k), str):
                h[k] = e[k][:80] if k != 'type' else e[k].upper()[:12]
        for k in ('server', 'user', 'new'):
            h[k] = bool(e.get(k, True))
        if not valid_host_name(h['name']) or (len(h['name']) > 39):
            # in the view, by number only: no host table would take the name
            warn('host %s: a name no host table takes (letters, digits, "-"; a letter first; at most 39): '
                 'not in the host tables' % h['name'])
            h['table'] = False
            h['name'] = re.sub(r'[^A-Z0-9-]', '-', h['name'])[:39] or 'HOST-%d-%d' % (h['imp'], h['host'])
            if not h['name'][0].isalpha():
                h['name'] = 'X' + h['name'][:38]
        nick = []
        for x in e.get('nicknames') or []:
            if valid_host_name(x) and x.upper() != h['name']:
                nick.append(x.upper())
            else:
                warn('host %s: nickname %r left out (not a name the host tables take)' % (h['name'], x))
        if nick:
            h['nicknames'] = nick
        hosts.append(h)
    lines = [l for l in (exp.get('lines') or []) if isinstance(l, dict) and isinstance(l.get('imps'), list)
             and len(l['imps']) == 2 and all(isinstance(x, int) for x in l['imps'])]
    border = [l for l in (exp.get('border') or []) if isinstance(l, dict) and isinstance(l.get('imps'), list)
              and len(l['imps']) == 2 and all(isinstance(x, int) for x in l['imps'])]
    return {'format': 'arpanet-zoo-segment', 'segment': exp.get('segment'), 'description': exp.get('description'),
            'exported': exp.get('exported'), 'contact': exp.get('contact'), 'imps': imps, 'hosts': hosts,
            'lines': lines, 'border': [{'imps': l['imps'], 'via': l.get('via')} for l in border], 'udp': {}}


def import_learned(net, imps, hosts, lines_cfg):
    """Put the segments learned over our joining lines (and from bundle files
    given as manual "foreign" files) into IMPS and HOSTS as foreign nodes;
    fills net.view (sources, accepted, rejected, conflicts)."""
    now = time.time()
    st = settings(net)
    me = net.name
    view = {'settings': st, 'sources': [], 'segments': {}, 'rejected': [], 'conflicts': [], 'warnings': [],
            'manual_wins': []}
    net.view = view
    srcs = read_sources(net, imps, lines_cfg)
    # bundle files named as manual "foreign" segments (arpa export --full of somebody)
    for name, sg in list(net.segments.items()):
        if sg.get('bundle'):
            srcs.append({'kind': 'file', 'line': None, 'file': sg['file'], 'data': {'bundle': sg['bundle'],
                         'received': os.path.getmtime(sg['file'])}, 'accept': True, 'publish': False,
                         'far_segment': name, 'manual_name': name})
    cands = {}            # origin -> best candidate
    for s in srcs:
        rec = {'kind': s['kind'], 'line': s['line'], 'file': s['file'], 'accept': s['accept'],
               'publish': s.get('publish', True), 'far_segment': s.get('far_segment'),
               'from': None, 'received': None, 'version': None, 'segments': [], 'ours': s.get('ours'),
               'far': s.get('far'), 'id': (s.get('via') or {}).get('id')}
        view['sources'].append(rec)
        d = s['data']
        if not d or not isinstance(d.get('bundle'), dict):
            continue
        b = d['bundle']
        why = check_bundle(b)
        if why:
            view['warnings'].append('%s: %s' % (s['file'], why))
            continue
        rec.update({'from': b['from'], 'received': d.get('received'), 'version': d.get('version'),
                    'made': d.get('made')})
        for e in b['segments']:
            path = e['path']
            origin = path[0]
            item = {'origin': origin, 'path': path, 'hops': len(path), 'via': path[-1], 'source': rec,
                    'export': e['export'], 'hash': e.get('hash'), 'exported': e.get('exported'),
                    'received': d.get('received')}
            rec['segments'].append(origin)
            why = None
            if not SEG_RX.fullmatch(origin) or not all(SEG_RX.fullmatch(x) for x in path):
                why = 'a segment name that is not letters, digits, . _ -'
            elif origin == me:
                why = 'our own description, come back (path %s)' % ' > '.join(path)
            elif me in path:
                why = 'it has passed through us already (path %s)' % ' > '.join(path)
            elif not s['accept']:
                why = 'line %s refuses descriptions (arpa peers accept %s)' % (s['line'], s['line'])
            elif origin in st['refuse']:
                why = 'segment %s is refused (arpa peers accept %s)' % (origin, origin)
            elif st['direct_only'] and len(path) > 1:
                why = 'only direct neighbours are accepted ("direct_only"), this one came via %s' % ', '.join(path[1:])
            elif len(path) > int(st['hop_limit']):
                why = '%d hops, the limit is %d' % (len(path), st['hop_limit'])
            if why:
                view['rejected'].append({'segment': origin, 'path': path, 'line': s['line'], 'why': why})
                continue
            cur = cands.get(origin)
            if cur is None or (item['hops'], -(item['received'] or 0)) < (cur['hops'], -(cur['received'] or 0)):
                cands[origin] = item
    if not cands:
        return
    # local names: a manual "foreign" segment of the same name, else the segment of a placeholder
    # it claims, else its own name
    placeholders = {e['number']: e.get('segment') for e in imps
                    if e.get('state') == 'foreign' and 'their_state' not in e}
    taken = set()
    ordered = sorted(cands.values(), key=lambda x: (x['hops'], x['origin']))
    for it in ordered:
        exp = it['export']
        name = it['origin'] if it['origin'] in net.segments else None
        if it['source'].get('manual_name') and it['hops'] == 1:
            name = it['source']['manual_name']
        if name is None:
            for e in exp.get('imps') or []:
                if isinstance(e, dict) and placeholders.get(e.get('number')):
                    name = placeholders[e['number']]
                    break
        name = name or it['origin']
        if name in taken:
            name = it['origin'] if it['origin'] not in taken else None
        if name is None:
            view['rejected'].append({'segment': it['origin'], 'path': it['path'], 'line': it['source']['line'],
                                     'why': 'its local name is taken by another learned segment'})
            continue
        sg = net.segments.get(name)
        if sg and not sg['missing'] and not sg.get('bundle'):
            view['manual_wins'].append({'segment': it['origin'], 'name': name, 'file': sg['file'],
                                        'line': it['source']['line']})
            continue
        taken.add(name)
        it['name'] = name
    items = [it for it in ordered if it.get('name')]
    names = {it['origin']: it['name'] for it in items}
    for it in items:
        it['via_name'] = names.get(it['via'], it['via'])
    # claims: ours and the manual segments' are fixed; the learned ones must not clash with them or each other
    fixed = {}
    for e in imps:
        if e.get('state') == 'foreign' and 'their_state' not in e:
            continue            # a placeholder
        who = e.get('segment') if e.get('state') == 'foreign' else None
        fixed[('imp', e['number'])] = who
    for e in hosts:
        if e.get('state') == 'foreign' and 'their_state' not in e:
            continue
        who = e.get('segment') if e.get('state') == 'foreign' else None
        for n in [e['name']] + list(e.get('nicknames') or []) + list(e.get('aliases') or []):
            fixed[('name', n.upper())] = who
        if e.get('state', 'active') != 'offline':
            fixed[('addr', e['imp'], e['host'])] = who
    # our own IMP names and ids are names too (imp2, imp-2): a host may not be called that
    for e in imps:
        if not (e.get('state') == 'foreign'):
            fixed.setdefault(('name', 'IMP%d' % e['number']), None)
    claims = {}
    for it in items:
        it['data'] = clean_export(it['export'], lambda w, it=it: view['warnings'].append('segment %s: %s' % (
            it['origin'], w)))
        ours = []
        keys = set()
        for e in it['data']['imps']:
            keys.add(('imp', e['number']))
        for e in it['data']['hosts']:
            keys.add(('addr', e['imp'], e['host']))
            for n in [e['name']] + e.get('nicknames', []):
                keys.add(('name', n))
            if ('imp', e['imp']) in fixed and fixed[('imp', e['imp'])] is None:
                ours.append('a host on our IMP %d (%s)' % (e['imp'], e['name']))
        for k in keys:
            if k in fixed and fixed[k] is None:
                ours.append(desc_key(k))
        if ours:
            view['rejected'].append({'segment': it['origin'], 'path': it['path'], 'line': it['source']['line'],
                                     'why': 'it claims what is ours: %s' % ', '.join(sorted(ours)[:6])})
            it['name'] = None
            continue
        it['keys'] = keys
        for k in keys:
            claims.setdefault(k, []).append(it)
    items = [it for it in items if it.get('name')]
    bad = {}
    for k, its in claims.items():
        its = [i for i in its if i.get('name')]
        who = [i['name'] for i in its]
        if k in fixed and fixed[k] is not None:
            who = [fixed[k]] + who
        if len(who) > 1:
            bad[k] = who
    for k, who in sorted(bad.items(), key=lambda x: str(x[0])):
        view['conflicts'].append({'kind': k[0], 'what': desc_key(k), 'segments': who,
                                  'action': 'not used until resolved: neither claim goes into a host table'})
    for it in items:
        d = it['data']
        drop_imps = {e['number'] for e in d['imps'] if ('imp', e['number']) in bad}
        d['imps'] = [e for e in d['imps'] if e['number'] not in drop_imps]
        keep = []
        for e in d['hosts']:
            names = [e['name']] + e.get('nicknames', [])
            if e['imp'] in drop_imps or ('addr', e['imp'], e['host']) in bad or ('name', e['name']) in bad:
                continue
            e['nicknames'] = [n for n in e.get('nicknames', []) if ('name', n) not in bad]
            if not e['nicknames']:
                e.pop('nicknames')
            keep.append(e)
        d['hosts'] = keep
        add_learned(net, it, imps, hosts, now)


def desc_key(k):
    if k[0] == 'imp':
        return 'IMP %d' % k[1]
    if k[0] == 'addr':
        return 'host %d on IMP %d' % (k[2], k[1])
    return 'host name %s' % k[1]


def add_learned(net, it, imps, hosts, now):
    name, d, src = it['name'], it['data'], it['source']
    learned = {'origin': it['origin'], 'path': it['path'], 'hops': it['hops'],
               'via': it.get('via_name') or it['via'], 'line': src['line'], 'kind': src['kind'], 'received': it['received'],
               'age': round(now - it['received'], 1) if it['received'] else None, 'version': src.get('version'),
               'hash': it.get('hash'), 'exported': it.get('exported'), 'signed_by_origin': it['hops'] == 1}
    path = src['file']
    net.segments[name] = {'name': name, 'file': path, 'data': d, 'cfg': {}, 'missing': False, 'learned': learned}
    net.view['segments'][name] = learned
    for e in d['imps']:
        for x in [x for x in imps if x['number'] == e['number']]:
            imps.remove(x)            # (a placeholder: conflicts are filtered out already)
        imps.append({'number': e['number'], 'name': e['name'], 'site': e.get('site'), 'state': 'foreign',
                     'segment': name, 'their_state': e['state'], 'learned': learned, '_file': path, '_files': [path]})
    for e in d['hosts']:
        for x in [x for x in hosts if x['name'].upper() == e['name']]:
            hosts.remove(x)
        c = {k: e.get(k) for k in ('nicknames', 'type', 'os', 'hardware') if e.get(k) is not None}
        c.update({'name': e['name'], 'imp': e['imp'], 'host': e['host'], 'state': 'foreign', 'segment': name,
                  'their_state': e['state'], 'server': e['server'], 'user': e['user'], 'new': e['new'],
                  'table': e.get('table', True), 'learned': learned, '_file': path, '_files': [path]})
        hosts.append(c)


def origin_text(lr, now=None):
    """'mit, over line 12-6, 3 min ago' / 'c via b (unsigned by c), over line 12-6, ...'"""
    if not lr:
        return None
    if lr['hops'] == 1:
        s = 'from %s' % lr['origin']
    else:
        s = '%s via %s (passed on, not signed by %s)' % (lr['origin'], ' > '.join(lr['path'][1:-1] + [lr['via']]),
                                                         lr['origin'])
    s += ', over line %s' % lr['line'] if lr.get('line') else ', from a file'
    s += ', %s' % ago(lr.get('received'), now)
    return s


def write_out(net):
    """RUNTIME/view/out.json: our export and the learned descriptions we pass
    on (with the line each came over), for the bridges.  The export's time
    stamp is kept while its content does not change (a new stamp is a new
    version)."""
    import arpazoo as Z
    p = os.path.join(view_dir(net), 'out.json')
    old = read_json(p) or {}
    try:
        exp = Z.export(net)
    except SystemExit:
        return None
    exp.pop('contact', None)
    stamp = exp.pop('exported')
    h = hash_of(exp)
    if (old.get('own') or {}).get('hash') == h:
        stamp = old['own'].get('exported') or stamp
    exp['exported'] = stamp
    relay = []
    srcs = {s['line']: s for s in net.view.get('sources', [])}
    for name, sg in net.segments.items():
        lr = sg.get('learned')
        if not lr or lr['kind'] != 'line':
            continue
        b = (read_json(sg['file']) or {}).get('bundle') or {}
        for e in b.get('segments', []):
            if e.get('path') == lr['path']:
                relay.append({'segment': lr['origin'], 'path': lr['path'], 'line': lr['line'],
                              'exported': e.get('exported'), 'hash': e.get('hash'), 'export': e['export']})
    lines = {s['line']: {'accept': s['accept'], 'publish': s['publish']} for s in srcs.values() if s['line']}
    d = {'format': OUT_FORMAT, 'segment': net.name,
         'own': {'segment': net.name, 'exported': stamp, 'hash': h, 'export': exp},
         'relay': sorted(relay, key=lambda e: (e['segment'], e['line'])),
         'hop_limit': int(net.view['settings']['hop_limit']), 'lines': lines}
    if {k: v for k, v in old.items() if k != 'written'} != d:
        d['written'] = time.time()
        write_json(p, d)
    return d


def watch_files(net):
    """The files whose change changes the view (for a server that reloads the description when its
    files change, as arpa web does): every joining line's received bundle, there or not yet."""
    return [s['file'] for s in net.view.get('sources', [])]


def bridge_view_cfg(net, imp, ln):
    """The "view" part of a bridge's configuration (lib/arpalink.py)."""
    import arpazoo as Z
    import arpalink
    a, b = ln['a'], ln['b']
    watch = list(net.files) + [arpalink.links_path(), Z.profile_pointer()] + \
        [os.path.join(Z.REPO, f) for f in Z.PROFILE_FILES] + \
        [sg['file'] for sg in net.segments.values() if not sg.get('learned')]
    return {'out': os.path.join(view_dir(net), 'out.json'), 'in': os.path.join(view_dir(net), 'in', in_name(a, b)),
            'line': line_key(a, b), 'peer_imp': b if imp.number == a else a,
            'publish': line_setting(net, ln, 'publish_description'),
            'store': True, 'watch': watch, 'regen': [sys.executable, Z.ARPA, '_view']}


# ---------------------------------------------------------------------------
# Reachability of the far nodes, from our IMPs' routing tables.

def reach(net, st):
    """{imp number: {'by': [(our imp, line, next hop)], 'tables': n}} from the
    routing tables of our running IMPs (IMP 3050's RUT, cages/imp)."""
    out = {}
    tables = 0
    for i in net.imps:
        if i.foreign:
            continue
        s = st.get(i.id) or {}
        rt = s.get('routes')
        if s.get('state') != 'up' or rt is None:
            continue
        tables += 1
        lines = {k: peer for k, peer, pk, ln in net.lines_of(i)}
        for n, k in rt.items():
            n = int(n)
            if n == i.number:
                continue
            out.setdefault(n, []).append((i.number, k, lines.get(k)))
    return out, tables


# ---------------------------------------------------------------------------
# Host tables: which of our systems have a stale one, and what to do.

TENEX_NAME_WORDS = 384     # TENEX 1.34 HOSTS.MAC NHSTN (600 octal); SRI-AI's 1.33: 512
TENEX_ENTRIES = 256        # NHOSTS (400 octal)


def table_report(net, st=None):
    """[{id, name, cage, format, state: current|stale|unknown|n/a, why, action}] for our hosts."""
    import arpazoo as Z
    texts = {'tenex': Z.tenex_table(net), 'tops20': Z.tenex_table(net, '\n', Z.TOPS20_TYPES, {}),
             'elf': Z.elf_table(net)}
    shas = {k: hashlib.sha256(v.encode('latin-1')).hexdigest()[:16] for k, v in texts.items()}
    out = []
    for h in net.hosts:
        if h.foreign or not h.active:
            continue
        try:
            c = net.cage(h)
        except SystemExit:
            c = None
        r = {'id': h.id, 'name': h.name, 'cage': h.get('cage'), 'format': None, 'state': 'n/a', 'why': '',
             'action': None}
        fmts = list(getattr(c, 'tables', ()) or ())
        if not fmts:
            if h.get('cage') == 'its':
                r['why'] = 'ITS has its host table assembled into its disks (SYSBIN;HOSTS3): nothing to do; ' \
                           'give foreign hosts by their octal number there'
            elif h.get('cage') == 'linux':
                r['why'] = 'the Linux NCP host has no table: arpa telnet/ftp give it the number'
            else:
                r['why'] = 'its cage keeps no host table of ours'
            out.append(r)
            continue
        f = fmts[0]
        r['format'] = f
        if not h.here:
            ev = (st or {}).get(h.id, {}).get('evidence', [])
            if any('host table changed' in e for e in ev):
                r['state'], r['why'] = 'stale', 'its cage says so (on machine %s)' % h.machine
            else:
                r['state'], r['why'] = 'unknown', 'on machine %s (judged there when it runs)' % h.machine
        else:
            try:
                inst = open(os.path.join(h.dir, 'installed-hosts')).read().strip()
            except OSError:
                inst = None
            if inst is None:
                r['state'], r['why'] = 'unknown', 'not installed yet'
            elif inst == shas[f]:
                r['state'] = 'current'
            else:
                r['state'] = 'stale'
                r['why'] = 'the network\'s hosts changed since its table was made'
                old = os.path.join(h.dir, 'installed-hosts.txt')
                if os.path.exists(old):
                    r['changes'] = table_diff(open(old, encoding='latin-1').read(), texts[f], f)
                    if r['changes']:
                        r['why'] += ': ' + r['changes']
        if r['state'] == 'stale':
            if hasattr(c, 'update_hosts'):
                r['action'] = 'arpa hosts %s' % h.id
                r['how'] = 'loads the table into the running system and restarts it (about 70 s)'
            else:
                r['action'] = 'arpa install %s' % h.id
                r['how'] = 'its table is part of the install (%s)' % ('the ELF binary, seconds' if f == 'elf'
                                                                       else 'about 75 s, fresh disks')
        out.append(r)
    return out


def table_names(text, fmt):
    if fmt == 'elf':
        return set(re.findall(r"<'([A-Z0-9-]+)'>", text))
    return {l.split(',')[1] for l in text.splitlines() if l.count(',') >= 1}


def table_diff(old, new, fmt):
    a, b = table_names(old, fmt), table_names(new, fmt)
    add, gone = sorted(b - a), sorted(a - b)
    s = []
    if add:
        s.append('new %s' % ', '.join(add[:8]) + (' ...' if len(add) > 8 else ''))
    if gone:
        s.append('gone %s' % ', '.join(gone[:8]) + (' ...' if len(gone) > 8 else ''))
    return '; '.join(s) or 'other flags'


def table_warnings(net):
    """What the host table formats cannot take (left out, or too much)."""
    w = []
    words = n = 0
    for h in net.table_hosts():
        for nm in [h.name] + list(h.get('nicknames', [])):
            n += 1
            words += len(nm) // 5 + 1
            if len(nm) > 12:
                w.append('%s: longer than 12 characters: not in ELF\'s table (ELF reaches it by number)' % nm.upper())
    if n > TENEX_ENTRIES:
        w.append('%d host table entries: TENEX 1.34 takes %d' % (n, TENEX_ENTRIES))
    if words > TENEX_NAME_WORDS:
        w.append('the names take %d words: TENEX 1.34 has room for %d (HOSTS.MAC NHSTN)' % (words, TENEX_NAME_WORDS))
    for h in net.hosts:
        if h.foreign and h.get('table') is False and h.get('learned'):
            w.append('%s (segment %s): its name is not one a host table takes: by number only' % (h.name, h.foreign))
    return w


# ---------------------------------------------------------------------------
# arpa ping: one NCP echo through the Linux NCP host, on request only.

def ping(net, node, count=3, timeout=30):
    import arpazoo as Z
    lx = [h for h in net.hosts if h.active and h.get('cage') == 'linux' and h.here]
    r = {'id': node.id, 'host': node.number, 'octal': node.octal, 'time': time.time(), 'ok': False,
         'replies': 0, 'ms': [], 'output': ''}
    if not lx:
        r['output'] = 'no Linux NCP host of ours on this machine'
        return r
    lx = lx[0]
    if not Z.Proc(lx).alive():
        r['output'] = '%s is not up (arpa up %s)' % (lx.name, lx.id)
        return r
    c = net.cage(lx)
    prog = os.path.join(c.tree(), 'apps', 'ncp-ping')
    if not os.access(prog, os.X_OK):
        r['output'] = 'no %s (arpa build linux)' % prog
        return r
    try:
        p = subprocess.run([prog, '-c', str(count), str(node.number)], capture_output=True, text=True,
                           timeout=timeout, env=dict(os.environ, NCP=c.socket(lx)), stdin=subprocess.DEVNULL)
        out = (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b'').decode(errors='replace') if isinstance(e.stdout, bytes) else (e.stdout or '')) + \
            '\n(no answer within %d s)' % timeout
    r['output'] = out.strip()
    r['ms'] = [int(x) for x in re.findall(r'time=(\d+)ms', out)]
    r['replies'] = len(r['ms'])
    r['ok'] = r['replies'] > 0
    r['via'] = lx.name
    write_json(os.path.join(view_dir(net), 'ping', '%s.json' % node.id), r)
    return r


def last_ping(net, node):
    return read_json(os.path.join(view_dir(net), 'ping', '%s.json' % node.id))


# ---------------------------------------------------------------------------
# arpa peers accept|refuse NAME (and the page): the settings in links.local.json

def set_accept(net, accept, name):
    """NAME a line (12-6, or its link id) or a direct neighbour: the line's accept_description in
    links.local.json; any other segment: the view's "refuse" list there.  (ok, [messages])."""
    import arpalink
    d = arpalink.load_links()
    lines = []
    m = re.fullmatch(r'(\d+)-(\d+)', name)
    for s in net.view.get('sources', []):
        if s['kind'] != 'line':
            continue
        a, b = (int(x) for x in s['line'].split('-'))
        if (m and {int(m.group(1)), int(m.group(2))} == {a, b}) or s.get('id') == name or \
                name in (s.get('far_segment'), s.get('from')):
            lines.append(s)
    done = []
    for s in lines:
        e = d['links'].get(s.get('id'))
        if e is None:
            # a via in the description, no link entry here: keep the setting under the id
            e = d['links'].setdefault(s['id'], {'id': s['id'], 'line': [int(x) for x in s['line'].split('-')]})
        e['accept_description'] = accept
        done.append('line %s (link %s): descriptions %s' % (s['line'], s['id'], 'accepted' if accept else
                                                           'refused, also what it passes on'))
    v = d.setdefault('view', {})
    ref = set(v.get('refuse', []))
    if not m and not lines:
        if not SEG_RX.fullmatch(name):
            return False, ['%r is not a line (12-6), a link id or a segment name' % name]
        if accept:
            ref.discard(name)
        else:
            ref.add(name)
        done.append('segment %s: %s from any line' % (name, 'accepted' if accept else 'refused'))
    elif accept and name in ref:
        ref.discard(name)
    v['refuse'] = sorted(ref)
    if not done:
        return False, ['no joining line %s through a bridge (arpa peers)' % name]
    arpalink.save_links(d)
    done.append('(%s; arpa status and the host tables follow at once; nothing is restarted)' % arpalink.links_path())
    return True, done
