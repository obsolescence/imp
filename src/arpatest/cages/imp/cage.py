"""The IMP cage: the original IMP program (IMP 3050, Sep 1973) on Open SIMH's
H316 with the h316-udp and h316-eom patches.  Configuration: run/gen/impN.simh,
written by arpa gen (lib/arpazoo.py imp_config).  The IMP program and its
generic configuration still live in tenex-zoo (net/impcode.simh,
net/impconfig.simh, from github.com/obsolescence/arpanet); they should move
here."""
import json
import os
import re
import socket
import time

from arpazoo import CageBase

# IMP 3050's route use table RUT (location 165, one word per IMP 0-63;
# listing c-listing-ps.txt): RUTDED (100000) set when that IMP is down or
# unreachable, RUTHPC (17400) the line+1 of the shortest hop path, RUTDLC (37)
# the line+1 of the best delay path; 0 for the IMP itself.
RUT, NIMP = 0o165, 64


def routes(words):
    """{imp: line} for the IMPs the table says are reachable (line 0: us)."""
    out = {}
    for n, w in enumerate(words[:NIMP]):
        if w & 0o100000:
            continue
        out[n] = w & 0o37
    return out


class Cage(CageBase):
    wru = b'\005'                       # control-E

    @property
    def sources(self):
        # the IMP program comes from tenex-zoo's net/, unless settings.imp.code
        # names a directory with impcode.simh and impconfig.simh (Oscar's mini/)
        return ('open-simh',) if self.net.setting('imp', 'code') else ('open-simh', 'tenex-zoo')

    def code_dir(self):
        c = self.net.setting('imp', 'code')
        if c:
            d = self.net.settings.get('imp', {})
            c = os.path.expanduser(c)
            if not os.path.isabs(c) and d.get('_file'):
                c = os.path.join(os.path.dirname(d['_file']), c)
            return os.path.realpath(c)
        return os.path.join(self.net.ext, 'tenex-zoo', 'net')

    def h316(self):
        return os.path.join(self.net.ext, 'open-simh', 'BIN', 'h316')

    def deploy_files(self):
        files = [self.h316()]
        c = self.code_dir()
        # A code dir under the runtime (the zoo's tenex-zoo default) is not in
        # the checkout, so it must travel as a binary. A code dir in the
        # checkout (settings.imp.code, as arpatest ships impcode/) is already
        # sent by the checkout rsync; listing it here makes rsync reject "../".
        if os.path.realpath(c).startswith(os.path.realpath(self.net.run) + os.sep):
            files.append(c)
        return files

    def installed(self, node):
        return os.access(self.h316(), os.X_OK) and os.path.exists(os.path.join(self.code_dir(), 'impcode.simh'))

    def command(self, node):
        return 'exec %s %s' % (self.h316(), os.path.join(self.net.gen, 'imp%d.simh' % node.number))

    def stop(self, node, con):
        if not con.simh_prompt(self.wru, tries=2):
            return False, 'no sim> prompt after control-E'
        con.send('q\r')
        return True, 'simulator left'

    def env(self, node):
        e = super().env(node)
        # patches/h316-status.patch: the interfaces' state, once a second
        e['H316_STATUS'] = os.path.join(node.dir, 'status')
        # and the routing table (an H316 built before this only ignores it)
        e['H316_STATUS_MEM'] = '%o:%d' % (RUT, NIMP)
        # which IMP numbers have a real front panel on this machine: data from
        # the description, read by panel-node.sh (settings.imp.panels)
        e['ARPA_PANEL_IMPS'] = ' '.join(str(x) for x in
                                        ((self.net.settings.get('imp') or {}).get('panels') or []))
        return e

    def read_status(self, node):
        """(age in seconds, {interface: {field: n}}, the file's time) or Nones."""
        try:
            st = os.stat(os.path.join(node.dir, 'status'))
            txt = open(os.path.join(node.dir, 'status')).read()
        except OSError:
            return None, None, None
        d, t = {}, None
        for l in txt.splitlines():
            w = l.split()
            if w and w[0] == 'time':
                t = int(w[1])
            elif w and w[0] == 'mem':
                if int(w[1], 8) == RUT:
                    d['routes'] = routes([int(x, 8) for x in w[2:]])
            elif w:
                d[w[0]] = {w[i]: int(w[i + 1]) for i in range(1, len(w) - 1, 2)}
        return time.time() - st.st_mtime, d, (st.st_mtime_ns, t)

    def status(self, node, con):
        ev, lines, ifs = [], {}, {}
        age, d, ver = self.read_status(node)
        if d is None:
            return {'state': 'starting', 'net': None, 'evidence': ['no status file yet']}
        if age > 60:
            return {'state': 'halted', 'net': None,
                    'evidence': ['status file %d s old: the simulation is not running' % age]}
        # modem lines: "receiving" if the word count grew between two versions
        # of the status file (the last one seen is kept in sample.json; a
        # first look waits for the next version)
        mls = [(k, peer) for k, peer, pk, ln in self.net.lines_of(node) if self.net.line_active(ln)]
        sf = os.path.join(node.dir, 'sample.json')
        try:
            old = json.load(open(sf))
        except (OSError, ValueError):
            old = {}
        pid = open(os.path.join(node.dir, 'pid')).read().split()[0]
        if old.get('pid') != pid:
            old = {}             # from an earlier run of the simulator
        def sample(d, ver):
            x = {'t': time.time(), 'ver': list(ver), 'pid': pid}
            for k, _ in mls:
                x['mi%d' % k] = d.get('mi%d' % k, {}).get('rx')
            return x
        cur = sample(d, ver)
        if not old or old.get('ver') == cur['ver'] or cur['t'] - old.get('t', 0) > 300:
            old = cur
            end = time.time() + 12
            while time.time() < end:
                time.sleep(0.5)
                a2, d2, v2 = self.read_status(node)
                if d2 is not None and list(v2) != cur['ver']:
                    cur = sample(d2, v2)
                    break
        if cur['ver'] != old.get('ver'):
            json.dump(cur, open(sf, 'w'))
        for k, peer in mls:
            a, b = old.get('mi%d' % k), cur.get('mi%d' % k)
            if a is None or b is None or cur['ver'] == old.get('ver'):
                lines[k] = 'unknown'
            elif b > a:
                lines[k] = 'receiving (%d words in %.0f s)' % (b - a, cur['t'] - old['t'])
            else:
                lines[k] = 'silent (rx %d)' % b
            ev.append('mi%d to IMP %d: %s' % (k, peer, lines[k]))
        for h in self.net.hosts_on(node):
            if not h.active:
                continue
            i = d.get('hi%d' % (h.index + 1), {})
            ifs[h.index] = {'host': h.name, 'ready': i.get('ready'), 'rx': i.get('rx'), 'tx': i.get('tx')}
            ev.append('hi%d %s: host %s' % (h.index + 1, h.name, 'ready' if i.get('ready') else 'not ready'))
        rt = d.get('routes')
        if rt is not None:
            # the IMPs of this description it can reach, and those it cannot
            want = [i.number for i in self.net.imps if (i.active or i.foreign) and i.number != node.number]
            got = sorted(n for n in rt if n != node.number)
            miss = [n for n in want if n not in rt]
            ev.append('routes to IMP %s%s' % (', '.join(map(str, got)) or 'none',
                                               '; none to IMP %s' % ', '.join(map(str, miss)) if miss else ''))
        return {'state': 'up', 'net': None, 'lines': lines, 'interfaces': ifs,
                'routes': {str(k): v for k, v in sorted(rt.items())} if rt is not None else None,
                'evidence': ['status file %.0f s old' % age] + ev}
