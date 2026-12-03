#!/usr/bin/env python3
"""tests/view.py: the shared view's import rules, offline (arpa test --view).

No simulator, no bridge: a description of a small segment "a" (IMP 49 with
one host, IMP 2 a placeholder of segment "b", line 49-2 through a bridge)
in a temporary runtime, and a bundle as b's bridge would have stored it
(RUNTIME/view/in/line-2-49.json), with b's own description and others b
passes on.  Each check builds the network (arpazoo.Net) in a subprocess
with that runtime and looks at what was imported, refused, in conflict,
and what went into the host tables.  PASS/FAIL lines like arpa test."""

import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS = []


def check(name, ok, detail=''):
    RESULTS.append((name, bool(ok)))
    print('%s %s%s' % ('PASS' if ok else 'FAIL', name, ': ' + detail if detail else ''), flush=True)


def export(seg, imps, hosts, border=()):
    return {'format': 'arpanet-zoo-segment', 'segment': seg, 'exported': '2026-11-30T12:00:00',
            'imps': [{'number': n, 'name': 'IMP %d' % n, 'state': 'active'} for n in imps],
            'hosts': [dict({'imp': i, 'host': k, 'state': 'active', 'server': True, 'user': True, 'new': True},
                           name=nm, **x) for nm, i, k, x in hosts],
            'lines': [], 'border': [{'imps': list(b), 'via': {'id': 'x'}} for b in border], 'udp': {}}


def entry(path, exp):
    return {'segment': path[0], 'path': path, 'exported': exp['exported'], 'hash': 'h', 'export': exp}


class World:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix='viewtest-')
        self.run = os.path.join(self.dir, 'run')
        self.desc = os.path.join(self.dir, 'a.json')
        self.links = os.path.join(self.dir, 'links.json')
        self.base = {'name': 'a', 'portoffset': 3000,
                     'imps': [{'number': 49, 'site': 'BBN'}, {'number': 2, 'state': 'foreign', 'segment': 'b'}],
                     'hosts': [{'name': 'LINUX', 'imp': 49, 'host': 2, 'cage': 'linux', 'nicknames': ['LNX']}],
                     'lines': [{'imps': [49, 2], 'via': {'rendezvous': '127.0.0.1:9', 'id': 't1'}}]}
        self.write(self.base)
        self.set_links({})

    def write(self, d):
        json.dump(d, open(self.desc, 'w'))

    def set_links(self, view, accept=None):
        e = {'id': 't1', 'line': [2, 49], 'secret': 'ab' * 32, 'via': {'rendezvous': '127.0.0.1:9', 'id': 't1'}}
        if accept is not None:
            e['accept_description'] = accept
        json.dump({'links': {'t1': e}, 'view': view}, open(self.links, 'w'))

    def bundle(self, segs, sender='b'):
        p = os.path.join(self.run, 'view', 'in', 'line-2-49.json')
        os.makedirs(os.path.dirname(p), exist_ok=True)
        json.dump({'format': 'arpanet-zoo-view-in', 'line': '2-49', 'received': 1795000000.0, 'version': 'v1',
                   'bundle': {'format': 'arpanet-zoo-view', 'v': 1, 'from': sender, 'segments': segs}}, open(p, 'w'))

    def look(self, files=None):
        """The network as arpa would build it: segments, nodes, view, host table, warnings."""
        code = r'''
import json, sys
sys.path.insert(0, %r)
import arpazoo as Z, arpaview
net = Z.Net()
print(json.dumps({'segments': {n: {'learned': s.get('learned'), 'imps': [e['number'] for e in s['data'].get('imps', [])],
                                   'hosts': [e['name'] for e in s['data'].get('hosts', [])]} for n, s in net.segments.items()},
                  'imps': [(i.number, i.foreign) for i in net.imps], 'hosts': [(h.name, h.foreign) for h in net.hosts],
                  'view': {k: v for k, v in net.view.items() if k != 'sources'},
                  'tenex': Z.tenex_table(net), 'elf': Z.elf_table(net), 'warnings': net.warnings(),
                  'lines': [(l['a'], l['b'], l['foreign']) for l in net.lines]}))
''' % os.path.join(REPO, 'lib')
        env = dict(os.environ, ARPA_RUN=self.run, ARPA_NETWORK=files or self.desc, ARPA_LINKS=self.links)
        for k in ('ARPA_PORTOFFSET', 'ARPA_MACHINE', 'ARPA_VIEW_IN'):
            env.pop(k, None)
        r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env)
        if r.returncode:
            return {'error': (r.stderr or r.stdout).strip()[-400:]}
        return json.loads(r.stdout)


def main():
    w = World()
    try:
        B = export('b', [2], [('SRI-AI', 2, 1, {'type': 'TENEX'})], border=[(2, 4)])
        C = export('c', [4], [('LINUX-C', 4, 2, {}), ('VERYLONGNAME-C', 4, 3, {})], border=[(4, 2)])
        D = export('d', [5], [('D-HOST', 5, 1, {})])
        # ---------------------------------------------------------------- the normal case
        w.bundle([entry(['b'], B), entry(['c', 'b'], C), entry(['d', 'c', 'b'], D)])
        x = w.look()
        if 'error' in x:
            check('import', False, x['error'])
            return
        segs = x['segments']
        check('import', set(segs) == {'b', 'c', 'd'} and segs['b']['learned']['hops'] == 1 and
              segs['c']['learned']['path'] == ['c', 'b'] and segs['d']['learned']['hops'] == 3,
              'segments %s' % {n: (s['learned'] or {}).get('path') for n, s in segs.items()})
        check('placeholder-replaced', [2, 'b'] in x['imps'] and [4, 'c'] in x['imps'], 'IMPs %s' % x['imps'])
        check('tables-have-them', all(n in x['tenex'] for n in ('SRI-AI', 'LINUX-C', 'D-HOST')), x['tenex'].replace('\r\n', ' | '))
        check('elf-long-name-left-out', "<'VERYLONGNAME-C'>" not in x['elf'] and "<'LINUX-C'>" in x['elf'] and
              any('VERYLONGNAME-C' in m and 'ELF' in m for m in x['warnings']), '; '.join(m for m in x['warnings']
                                                                                     if 'ELF' in m))
        check('foreign-border-line', [2, 4, 'b'] in x['lines'] or [4, 2, 'c'] in x['lines'] or
              [2, 4, 'c'] in x['lines'], 'lines %s' % x['lines'])
        # ---------------------------------------------------------------- loops, our own nodes, hop limit
        X = export('x', [49], [('X-HOST', 49, 1, {})])
        Y = export('y', [3], [('LNX', 3, 1, {})])                 # a nickname of ours
        E = export('e', [6], [('E-HOST', 6, 1, {})])
        F = export('f', [8], [('F-HOST', 8, 1, {})])
        w.bundle([entry(['b'], B), entry(['a', 'b'], export('a', [49], [])), entry(['e', 'a', 'b'], E),
                  entry(['x', 'b'], X), entry(['y', 'b'], Y), entry(['f', 'g', 'h', 'i', 'b'], F)])
        x = w.look()
        rej = {r['segment']: r['why'] for r in x['view']['rejected']}
        check('own-description-back', 'a' in rej and 'own' in rej['a'], rej.get('a', ''))
        check('passed-through-us', 'e' in rej and 'through us' in rej['e'], rej.get('e', ''))
        check('claims-our-imp', 'x' in rej and 'IMP 49' in rej['x'] and 'X-HOST' not in x['tenex'], rej.get('x', ''))
        check('claims-our-name', 'y' in rej and 'LNX' in rej['y'], rej.get('y', ''))
        check('hop-limit', 'f' in rej and 'limit' in rej['f'], rej.get('f', ''))
        # ---------------------------------------------------------------- conflicts between two others
        P = export('p', [7], [('P-HOST', 7, 1, {})])
        Q = export('q', [7, 9], [('Q-HOST', 9, 1, {}), ('SAME-NAME', 9, 2, {})])
        R = export('r', [10], [('SAME-NAME', 10, 1, {})])
        w.bundle([entry(['b'], B), entry(['p', 'b'], P), entry(['q', 'b'], Q), entry(['r', 'b'], R)])
        x = w.look()
        cf = {c['what']: sorted(c['segments']) for c in x['view']['conflicts']}
        check('conflict-imp', cf.get('IMP 7') == ['p', 'q'] and 'P-HOST' not in x['tenex'] and
              'Q-HOST' in x['tenex'] and 7 not in [i[0] for i in x['imps']], 'conflicts %s' % cf)
        check('conflict-name', cf.get('host name SAME-NAME') == ['q', 'r'] and 'SAME-NAME' not in x['tenex'],
              'conflicts %s; warnings %s' % (cf, [m for m in x['warnings'] if 'conflict' in m]))
        # ---------------------------------------------------------------- names the tables would not take
        W = export('w', [11], [('BAD NAME!', 11, 1, {}), ('OK-NAME', 11, 2, {'nicknames': ['also bad', 'GOOD-NICK']})])
        w.bundle([entry(['b'], B), entry(['w', 'b'], W)])
        x = w.look()
        hs = dict((h[0], h[1]) for h in x['hosts'])
        check('bad-names', 'BAD NAME!' not in x['tenex'] and 'OK-NAME' in x['tenex'] and 'GOOD-NICK' in x['tenex']
              and 'ALSO BAD' not in x['tenex'] and 'BAD-NAME-' in hs, 'hosts %s' % list(hs))
        # ---------------------------------------------------------------- the settings
        w.bundle([entry(['b'], B), entry(['c', 'b'], C), entry(['d', 'c', 'b'], D)])
        w.set_links({'direct_only': True})
        x = w.look()
        check('direct-only', set(x['segments']) == {'b'}, 'segments %s' % list(x['segments']))
        w.set_links({'refuse': ['c']})
        x = w.look()
        check('refuse-segment', set(x['segments']) == {'b', 'd'} and 'LINUX-C' not in x['tenex'],
              'segments %s' % list(x['segments']))
        w.set_links({}, accept=False)
        x = w.look()
        check('refuse-line', not x['segments'] and 'SRI-AI' not in x['tenex'] and [2, 'b'] in x['imps'],
              'segments %s, IMP 2: %s' % (list(x['segments']), [i for i in x['imps'] if i[0] == 2]))
        w.set_links({})
        # ---------------------------------------------------------------- a manual file wins; a bundle file
        os.makedirs(os.path.join(w.dir, 'peers'), exist_ok=True)
        man = export('b', [2], [('SRI-AI', 2, 1, {}), ('MANUAL-B', 2, 2, {})])
        json.dump(man, open(os.path.join(w.dir, 'peers', 'b.json'), 'w'))
        w.write(dict(w.base, foreign={'b': {'file': 'peers/b.json'}}))
        x = w.look()
        check('manual-wins', 'MANUAL-B' in x['tenex'] and any(m['name'] == 'b' for m in x['view']['manual_wins'])
              and 'LINUX-C' in x['tenex'], 'manual_wins %s' % x['view']['manual_wins'])
        os.unlink(os.path.join(w.dir, 'peers', 'b.json'))
        x = w.look()
        check('missing-manual-file-follows-line', 'MANUAL-B' not in x['tenex'] and 'SRI-AI' in x['tenex'] and
              not any('no file' in m for m in x['warnings']), 'warnings %s' % x['warnings'])
        # a bundle as the manual file (arpa export --full of b), no line: b and what b passes on
        shutil.rmtree(os.path.join(w.run, 'view'))
        json.dump({'format': 'arpanet-zoo-view', 'v': 1, 'from': 'b', 'segments': [entry(['b'], B),
                                                                                     entry(['c', 'b'], C)]},
                  open(os.path.join(w.dir, 'peers', 'b.json'), 'w'))
        x = w.look()
        check('bundle-file', set(x['segments']) == {'b', 'c'} and 'LINUX-C' in x['tenex'] and
              x['segments']['c']['learned']['kind'] == 'file', 'segments %s' % {
                  n: (s['learned'] or {}).get('path') for n, s in x['segments'].items()})
        # ---------------------------------------------------------------- nothing learned: as before
        os.unlink(os.path.join(w.dir, 'peers', 'b.json'))
        w.write(w.base)
        x = w.look()
        check('nothing-learned', not x['segments'] and [2, 'b'] in x['imps'] and 'SRI-AI' not in x['tenex'],
              'segments %s' % x['segments'])
    finally:
        bad = [n for n, ok in RESULTS if not ok]
        if not bad:
            shutil.rmtree(w.dir, ignore_errors=True)
        print('%d/%d PASS%s  (%s)' % (len(RESULTS) - len(bad), len(RESULTS),
                                     '; FAILED: ' + ', '.join(bad) if bad else '', w.dir))
        sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
