"""arpa test --web: the web interface's API, exercised with the standard
library (doc/web.md).

    arpa test --web [--url URL] [--node NODE] [--no-updown] [--no-browser]

Without --url it starts its own `arpa web` on a free port and stops it at
the end.  Checks, each a PASS/FAIL line:

  page        GET / serves the page with a token; a foreign Host header is refused
  token       POSTs without the token or with a wrong one are refused (403), GETs of
              terminals and the log too; the status needs none
  names       node names are checked against the topology (404 for others)
  status      /api/status has the schema of `arpa status --json`; /api/topology, /api/imp/N
  updown      NODE (default: elf, else the first active host that is not a TENEX):
              halted and booted again (or booted and halted when it was down) through
              the API, the jobs followed to their end, the states seen to change; a
              second action on a busy node is refused (409)
  terminal    a TENEX console: LOGIN GUEST SECRET 1, SYSTAT, LOGOUT typed through the
              key endpoint, the replies read from the screen endpoint; the simulator's
              break character is filtered out of keys; the simh prompt needs a confirmation
  session     a terminal line session (telnet to the host's tty port) opened, closed,
              its window gone
  log         /api/log follows: the console lines of the terminal check arrive
  command     the command bar's verbs (status, select, help, a bad one)
  profiles    /api/profiles lists the profiles and the current one; switching needs the
              token, an unknown profile is refused (400), a profile under which running
              nodes would change is refused with the nodes (409, nothing halted); the
              current profile chosen again through the API (a job: arpa use) and the
              topology version seen to move
  ftp         the file panel's API (POST /api/ftp, GET /api/ftp/ID[/file]): the token
              needed, bad requests refused (an operation, a name with a blank, a host
              without an FTP server), then on a TENEX that is up: a text file stored
              (STOR), listed (LIST), fetched back (RETR) the same, one operation at a
              time (409 for a second while one runs), the password not in the dialogue
  browser     the page loaded in headless Chromium (tests/webshot.py): no JavaScript
              errors, none reported to /api/clienterror, the graph drawn; with real
              input events: the wheel zooms the map, a drag of the background pans
              it, a node dragged is remembered (localStorage) and RESET LAYOUT forgets
              it, a click on a node selects it while zoomed, a panel handle dragged
              resizes the panels; no text darker than 2.5:1 against its background

The terminal, session and log checks need a TENEX that is up; the up/down
check needs its node's IMP up.  Checks that cannot run say SKIP.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


class Client:
    def __init__(self, url, token=None):
        self.url = url.rstrip('/')
        self.token = token

    def req(self, method, path, body=None, token=True, headers=None, raw=False):
        h = dict(headers or {})
        if token and self.token:
            h['X-Arpa-Token'] = token if isinstance(token, str) else self.token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h['Content-Type'] = 'application/json'
        r = urllib.request.Request(self.url + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=60) as f:
                b = f.read()
                code = f.status
        except urllib.error.HTTPError as e:
            b = e.read()
            code = e.code
        if raw:
            return code, b
        try:
            return code, json.loads(b)
        except ValueError:
            return code, b.decode('latin-1')

    def get(self, path, **kw):
        return self.req('GET', path, **kw)

    def post(self, path, body=None, **kw):
        return self.req('POST', path, body if body is not None else {}, **kw)

    def page_token(self):
        code, b = self.get('/', raw=True, token=False)
        m = re.search(rb'name="arpa-token" content="([0-9a-f]{32})"', b)
        return code, (m.group(1).decode() if m else None)

    # helpers
    def job(self, jid, timeout=600):
        end = time.time() + timeout
        while time.time() < end:
            code, j = self.get('/api/job/' + jid)
            if j.get('state') != 'running':
                return j
            time.sleep(1)
        return j

    def node(self, nid):
        code, st = self.get('/api/status')
        for n in st['imps'] + st['hosts']:
            if n['id'] == nid:
                return n
        return None

    def wait_state(self, nid, states, timeout):
        end = time.time() + timeout
        seen = []
        while time.time() < end:
            n = self.node(nid)
            if n and (not seen or seen[-1] != n['state']):
                seen.append(n['state'])
            if n and n['state'] in states:
                return True, seen
            time.sleep(2)
        return False, seen

    def screen(self, tid, h='', wait=0):
        return self.get('/api/term/%s/screen?hash=%s&wait=%s' % (tid, h, wait))[1]

    def type(self, tid, text, delay=0.0):
        if delay:
            for ch in text:
                self.post('/api/term/%s/keys' % tid, {'text': ch})
                time.sleep(delay)
            return
        return self.post('/api/term/%s/keys' % tid, {'text': text})

    def expect(self, tid, pattern, timeout=60):
        """Wait until PATTERN appears on the screen of terminal TID."""
        rx = re.compile(pattern)
        end = time.time() + timeout
        h = ''
        while time.time() < end:
            s = self.screen(tid, h, 5)
            h = s.get('hash', '')
            txt = '\n'.join(re.sub(r'\x1b\[[0-9;]*m', '', l) for l in s.get('lines', []))
            m = rx.search(txt)
            if m:
                return m, txt
        return None, txt


class Run:
    def __init__(self):
        self.results = []

    def result(self, name, ok, why=''):
        self.results.append((name, ok))
        w = 'SKIP' if ok is None else 'PASS' if ok else 'FAIL'
        print('%s web-%s%s' % (w, name, '  (%s)' % why if why else ''), flush=True)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def start_server(port):
    arpa = os.path.join(os.path.dirname(HERE), 'arpa')
    p = subprocess.Popen([sys.executable, arpa, 'web', '--port', str(port)], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    line = p.stdout.readline().decode()
    m = re.search(r'(http://\S+)', line)
    if not m:
        p.terminate()
        raise RuntimeError('arpa web did not start: %r' % line)
    return p, m.group(1)


def main(net, args):
    url, nodearg, updown, browser = None, None, True, True
    it = iter(args)
    for a in it:
        if a == '--url':
            url = next(it)
        elif a == '--node':
            nodearg = next(it)
        elif a == '--no-updown':
            updown = False
        elif a == '--no-browser':
            browser = False
    server = None
    if url is None:
        server, url = start_server(free_port())
        print('arpa test --web: own server %s' % url, flush=True)
    R = Run()
    t0 = time.time()
    try:
        run(R, net, url, nodearg, updown, browser)
    except Exception as e:
        import traceback
        traceback.print_exc()
        R.result('exception', False, repr(e))
    finally:
        if server:
            server.terminate()
            try:
                server.wait(10)
            except subprocess.TimeoutExpired:
                pass
    ok = sum(1 for _, o in R.results if o)
    bad = sum(1 for _, o in R.results if o is False)
    sk = sum(1 for _, o in R.results if o is None)
    print('%d PASS, %d FAIL, %d SKIP in %d s' % (ok, bad, sk, time.time() - t0))
    return 1 if bad else 0


def t_profiles(R, net, C):
    why = []
    code, P = C.get('/api/profiles')
    if code != 200 or not isinstance(P.get('profiles'), list) or 'current' not in P:
        return R.result('profiles', False, 'GET /api/profiles: %s' % code)
    if P.get('arpa_network'):
        return R.result('profiles', None, 'the server runs with ARPA_NETWORK (profiles overridden)')
    names = [p['name'] for p in P['profiles']]
    cur = P['current']
    c1, _ = C.post('/api/profile', {'name': cur}, token=False)
    if c1 != 403:
        why.append('without token: %s' % c1)
    c2, _ = C.post('/api/profile', {'name': 'no-such-profile'})
    if c2 != 400:
        why.append('unknown profile: %s' % c2)
    # a profile that changes what runs (another description of a running IMP)
    st = C.get('/api/status')[1]
    running = {x['id'] for x in st.get('imps', []) + st.get('hosts', []) if x.get('pid')}
    other = [n for n in names if n != cur and n in ('mit-foreign', 'two-machines', 'west-on-soma')]
    if running and other:
        c3, b3 = C.post('/api/profile', {'name': other[0]})
        if c3 != 409 or not b3.get('conflicts'):
            why.append('switch to %s with nodes running: %s %s' % (other[0], c3, str(b3)[:80]))
        st2 = C.get('/api/status')[1]
        if {x['id'] for x in st2.get('imps', []) + st2.get('hosts', []) if x.get('pid')} != running:
            why.append('the refused switch changed what runs')
    # the current one chosen again: a job, then a new topology version
    v0 = C.get('/api/topology')[1].get('version')
    c4, b4 = C.post('/api/profile', {'name': cur})
    if c4 != 202:
        why.append('switch to %s: %s %s' % (cur, c4, b4))
    else:
        end = time.time() + 60
        while time.time() < end:
            j = C.get(b4['url'])[1]
            if j.get('state') != 'running':
                break
            time.sleep(1)
        if j.get('state') != 'done':
            why.append('job %s %s' % (b4['job'], j.get('state')))
        time.sleep(1)
        C.get('/api/state')
        v1 = C.get('/api/topology')[1].get('version')
        P2 = C.get('/api/profiles')[1]
        if v1 == v0:
            why.append('topology version did not move (%s)' % v0)
        if P2.get('current') != cur or 'chosen' not in P2.get('how', ''):
            why.append('current %s (%s)' % (P2.get('current'), P2.get('how')))
    R.result('profiles', not why, '; '.join(why) or '%d profiles, current %s; refused/allowed as they should' % (
        len(names), cur))


def run(R, net, url, nodearg, updown, browser):
    C = Client(url)

    # -- page
    code, tok = C.page_token()
    C.token = tok
    code2, _ = C.get('/api/status', headers={'Host': 'evil.example:80'}, token=False)
    code3, _ = C.get('/', headers={'Host': 'attacker.test'}, token=False, raw=True)
    R.result('page', code == 200 and tok and code2 == 403 and code3 == 403,
             'GET / %s, token %s, foreign Host %s/%s' % (code, bool(tok), code2, code3))

    # -- token
    st = net.hosts[0].id
    probes = [C.post('/api/node/%s/up' % st, token=False)[0],
              C.post('/api/node/%s/down' % st, token='0' * 32)[0],
              C.post('/api/all/down', {'confirm': True}, token=False)[0],
              C.post('/api/term/open', {'kind': 'console', 'node': st}, token=False)[0],
              C.post('/api/command', {'line': 'status'}, token=False)[0],
              C.get('/api/log', token=False)[0],
              C.get('/api/term/con-%s/screen' % st, token=False)[0]]
    code_ok = C.get('/api/status', token=False)[0]
    origin = C.post('/api/command', {'line': 'status'}, headers={'Origin': 'http://evil.example'})[0]
    R.result('token', all(p == 403 for p in probes) and code_ok == 200 and origin == 403,
             'refused: %s; status without token %s; foreign Origin %s' % (probes, code_ok, origin))

    # -- names
    bad = [C.post('/api/node/%s/up' % n)[0] for n in ('nosuch', 'x;rm', '..', 'a%20b')]
    bad.append(C.post('/api/term/open', {'kind': 'console', 'node': '$(id)'})[0])
    bad.append(C.get('/api/imp/999')[0])
    R.result('names', all(b in (400, 404) for b in bad), 'codes %s' % bad)

    # -- status schema
    code, st = C.get('/api/status')
    cli = json.loads(subprocess.run([sys.executable, os.path.join(os.path.dirname(HERE), 'arpa'),
                                     'status', '--json'], capture_output=True, text=True).stdout)
    why = []
    if set(st) != set(cli):
        why.append('top keys %s vs %s' % (sorted(st), sorted(cli)))
    for k in ('imps', 'hosts'):
        if [n['id'] for n in st[k]] != [n['id'] for n in cli[k]]:
            why.append(k + ' differ')
        for a in st[k]:
            b = [x for x in cli[k] if x['id'] == a['id']][0]
            missing = set(b) - set(a)
            if missing:
                why.append('%s lacks %s' % (a['id'], sorted(missing)))
    code_t, topo = C.get('/api/topology')
    imp = [i for i in net.imps if i.active][0]
    code_i, iv = C.get('/api/imp/%d' % imp.number)
    if code_t != 200 or [h['id'] for h in topo['hosts']] != [h.id for h in net.hosts]:
        why.append('topology')
    if code_i != 200 or len(iv.get('hosts', [])) != 4 or len(iv.get('modems', [])) != 5:
        why.append('imp %s' % code_i)
    R.result('status', not why, '; '.join(why))

    # -- up/down of one node
    if updown:
        do_updown(R, C, net, nodearg)
    else:
        R.result('updown', None, '--no-updown')

    # -- terminal: a TENEX console
    tenex = None
    for h in net.hosts:
        n = C.node(h.id)
        if h.active and h.get('cage') == 'tenex' and n and n['state'] == 'up':
            tenex = h
            break
    if not tenex:
        R.result('terminal', None, 'no TENEX up')
        R.result('session', None, 'no TENEX up')
        R.result('log', None, 'no TENEX up')
    else:
        code, lg = C.get('/api/log?n=1')
        seq0 = lg['seq']
        do_terminal(R, C, tenex)
        do_session(R, C, net, tenex)
        # the log: lines of the console session since seq0
        ok, got = False, []
        end = time.time() + 20
        while time.time() < end and not ok:
            code, lg = C.get('/api/log?since=%d&node=%s&wait=5' % (seq0, tenex.id))
            got += lg['entries']
            ok = any('LOAD AV' in e['text'] for e in got) and all(e['id'] == tenex.id for e in got)
            if lg['entries']:
                seq0 = lg['entries'][-1]['seq']
        R.result('log', ok, '%d new lines for %s%s' % (len(got), tenex.name, '' if ok else ', no LOAD AV'))

    # -- command bar
    outs = [C.post('/api/command', {'line': l}) for l in ('status', 'select %s' % net.hosts[0].id, 'help', 'frobnicate x')]
    ok = (outs[0][0] == 200 and outs[0][1].get('ok') and outs[1][1].get('select') == net.hosts[0].id
          and outs[2][1].get('ok') and outs[3][0] == 400)
    R.result('command', ok, '; '.join(str(o[1].get('message', o[1].get('error', '')))[:60] for o in outs))

    # -- profiles
    t_profiles(R, net, C)

    # -- the file panel's FTP
    t_ftp(R, net, C)

    # -- the page in a browser
    if browser:
        do_browser(R, C, url)
    else:
        R.result('browser', None, '--no-browser')


def do_updown(R, C, net, nodearg):
    cands = [nodearg] if nodearg else ['elf'] + [h.id for h in net.hosts if h.active and h.get('cage') not in ('tenex',)]
    node = None
    for c in cands:
        h = [x for x in net.hosts if x.id == c or c in x.names]
        if h and h[0].active:
            n = C.node(h[0].id)
            imp = C.node('imp%d' % h[0].imp)
            if n and imp and imp['state'] == 'up' and n.get('installed', True) is not False:
                node = h[0]
                break
    if node is None:
        return R.result('updown', None, 'no candidate node whose IMP is up')
    n = C.node(node.id)
    was_up = bool(n['pid'])
    steps = ['down', 'up'] if was_up else ['up', 'down']
    why, seen_all = [], []
    for i, act in enumerate(steps):
        code, r = C.post('/api/node/%s/%s' % (node.id, act))
        if code != 202:
            why.append('%s: %s %s' % (act, code, r))
            break
        # the same node again while busy: refused
        code2, r2 = C.post('/api/node/%s/%s' % (node.id, 'down' if act == 'up' else 'up'))
        if code2 != 409 and not (code2 == 400 and act == 'down'):
            why.append('second action on a busy node: %s' % code2)
        j = C.job(r['job'], 300)
        if j['state'] != 'done':
            why.append('%s job %s: %s' % (act, j['state'], j['lines'][-3:]))
            break
        want = ('up',) if act == 'up' else ('down',)
        ok, seen = C.wait_state(node.id, want, 240 if act == 'up' else 60)
        seen_all.append('%s: %s' % (act, '>'.join(seen)))
        if not ok:
            why.append('%s: state never %s (%s)' % (act, want, seen))
            break
    R.result('updown', not why, '%s; %s' % (node.name, '; '.join(why or seen_all)))


def do_terminal(R, C, tenex):
    tid = 'con-' + tenex.id
    code, t = C.post('/api/term/open', {'kind': 'console', 'node': tenex.id})
    why = []
    if code != 200:
        return R.result('terminal', False, 'open: %s %s' % (code, t))
    # the simulator's break character is filtered; the simh button needs a confirmation
    code, r = C.post('/api/term/%s/keys' % tid, {'hex': '%02x' % int(t['wru'], 8)})
    if r.get('blocked') != 1 or r.get('queued') != 0:
        why.append('wru not filtered: %s' % r)
    code, r = C.post('/api/term/%s/simh' % tid, {})
    if code != 400:
        why.append('simh without confirm: %s' % code)
    C.type(tid, '\003')
    m, txt = C.expect(tid, r'@\s*$|@ *\n', 20)
    C.type(tid, 'LOGIN GUEST SECRET 1\r')
    m, txt = C.expect(tid, r'JOB \d+ ON TTY', 60)
    if not m:
        why.append('no login: %r' % txt[-300:])
    else:
        C.type(tid, 'SYSTAT\r')
        m, txt = C.expect(tid, r'LOAD AV', 60)
        if not m:
            why.append('no SYSTAT')
        time.sleep(1)
        C.type(tid, 'LOGOUT\r')
        m, txt = C.expect(tid, r'KILLED JOB|LOGOUT JOB', 60)
        if not m:
            why.append('no LOGOUT')
    R.result('terminal', not why, '; '.join(why) or '%s console: login, SYSTAT, logout' % tenex.name)


def do_session(R, C, net, tenex):
    code, t = C.post('/api/term/open', {'kind': 'tty', 'node': tenex.id})
    if code != 200:
        return R.result('session', False, 'open: %s %s' % (code, t))
    why = []
    m, txt = C.expect(t['id'], r'Connected to|Escape character|TENEX', 20)
    if not m:
        why.append('no telnet banner: %r' % txt[-200:])
    code, r = C.post('/api/term/%s/close' % t['id'])
    if code != 200:
        why.append('close: %s' % code)
    time.sleep(1.5)
    code, ts = C.get('/api/terms')
    s = [x for x in ts['terminals'] if x['id'] == t['id']]
    import arpazoo as Z
    alive_windows = net.tmux.windows()
    if t['window'] in alive_windows:
        why.append('window %s still there' % t['window'])
    if not s or s[0]['alive']:
        why.append('session not marked ended')
    # a console cannot be closed
    code, r = C.post('/api/term/con-%s/close' % tenex.id)
    if code != 400:
        why.append('closing a console: %s' % code)
    R.result('session', not why, '; '.join(why) or 'telnet to %s tty port: opened, banner, closed, window gone' % tenex.name)


def t_ftp(R, net, C):
    why = []
    code, topo = C.get('/api/topology')
    if any('pos' not in i for i in topo['imps']) or any('ftp' not in h for h in topo['hosts']):
        why.append('topology lacks pos/ftp')
    c1 = C.post('/api/ftp', {'node': 'x', 'op': 'list'}, token=False)[0]
    c2 = C.get('/api/ftp/f1', token=False)[0]
    if (c1, c2) != (403, 403):
        why.append('without token: %s %s' % (c1, c2))
    servers = [h for h in topo['hosts'] if h.get('ftp')]
    tenex = None
    for h in servers:
        n = C.node(h['id'])
        if h['config'] == 'active' and (h.get('type') or '').upper() == 'TENEX' and n and n['state'] == 'up':
            tenex = h
            break
    nosrv = [h for h in topo['hosts'] if not h.get('ftp') and h['config'] == 'active']
    bad = [C.post('/api/ftp', {'node': (tenex or servers[0] if servers else {'id': 'x'})['id'], 'op': 'frob',
                               'user': 'A', 'password': 'B'})[0],
           C.post('/api/ftp', {'node': (tenex or (servers[0] if servers else {'id': 'x'}))['id'], 'op': 'list',
                               'user': 'A B', 'password': 'C'})[0]]
    if nosrv:
        bad.append(C.post('/api/ftp', {'node': nosrv[0]['id'], 'op': 'list', 'user': 'A', 'password': 'B'})[0])
    if any(b != 400 for b in bad):
        why.append('bad requests: %s' % bad)
    lx = C.node(topo['linux']) if topo.get('linux') else None
    if not tenex or not lx or lx['state'] != 'up':
        if why:
            return R.result('ftp', False, '; '.join(why))
        return R.result('ftp', None, 'refusals checked; no TENEX and Linux host up for the transfers')
    d = tenex['ftp']
    login = {'node': tenex['id'], 'user': d['user'], 'password': d['password'], 'account': d['account']}
    token = 'ARPA WEB FTP TEST %d' % int(time.time())

    def run(body, busy=False):
        code, r = C.post('/api/ftp', dict(login, **body))
        if code != 202:
            why.append('%s: %s %s' % (body.get('op'), code, r))
            return None
        if busy:
            c2, r2 = C.post('/api/ftp', dict(login, op='list'))
            if c2 != 409:
                why.append('a second operation while one runs: %s' % c2)
        end = time.time() + 300
        while time.time() < end:
            o = C.get(r['url'])[1]
            if o.get('state') != 'running':
                return o
            time.sleep(1)
        why.append('%s still running' % body.get('op'))
        return None
    o1 = run({'op': 'put', 'name': 'WEBTEST.TXT', 'data': token + '\nSECOND LINE\n'}, busy=True)
    o2 = run({'op': 'list'}) if o1 else None
    o3 = run({'op': 'get', 'name': 'WEBTEST.TXT'}) if o2 else None
    for o in (o1, o2, o3):
        if o and o['state'] != 'done':
            why.append('%s failed: %s' % (o['op'], o.get('error')))
        if o and any(d['password'] in l for l in o['lines'] if l.startswith('> PASS')):
            why.append('password in the dialogue')
    if o2 and not any(l.startswith('WEBTEST.TXT') for l in o2['result'].get('listing', [])):
        why.append('WEBTEST.TXT not in the listing: %s' % o2['result'].get('listing'))
    if o3 and o3.get('file'):
        code, body = C.get(o3['file']['url'], raw=True)
        if code != 200 or token.encode() not in body:
            why.append('fetched back: %s %r' % (code, body[:80]))
        if C.get(o3['file']['url'], raw=True, token=False)[0] != 403:
            why.append('the file without token')
    elif o3:
        why.append('get: no file')
    R.result('ftp', not why, '; '.join(why) or '%s: STOR, LIST, RETR of WEBTEST.TXT through %s; refusals and 409 as they should'
             % (tenex['name'], topo['linux']))


def do_browser(R, C, url):
    try:
        import webshot
        os.environ.setdefault('WEBSHOT_TMP', '/var/tmp')
        b = webshot.Browser(1600, 1000)
    except Exception as e:
        return R.result('browser', None, 'no headless browser: %r' % e)
    mapwhy = []
    try:
        b.open(url)
        time.sleep(1)
        b.eval('localStorage.clear(), location.reload()')
        time.sleep(6)
        nodes = b.eval("document.querySelectorAll('#graph .g-node').length")
        rows = b.eval("document.querySelectorAll('#host-table tbody tr').length")
        b.eval("select(S.topo.imps.find(i => i.config === 'active').id)")
        time.sleep(2.5)
        lamps = b.eval("document.querySelectorAll('#imp-body .cell').length")
        mapwhy = map_input(b)
        con = b.contrast()
        if con['bad']:
            mapwhy.append('low contrast: %s' % ['%(text)s %(colour)s %(ratio)s' % x for x in con['bad'][:4]])
        errs = b.errors()
    finally:
        b.close()
    code, ce = C.get('/api/clienterrors')
    why = []
    if errs:
        why.append('console: %s' % errs[:3])
    if ce.get('errors'):
        why.append('clienterror: %s' % ce['errors'][:3])
    if not nodes or not rows:
        why.append('graph nodes %s, table rows %s' % (nodes, rows))
    if lamps != 9:
        why.append('IMP panel cells %s (want 9)' % lamps)
    why += mapwhy
    R.result('browser', not why, '; '.join(why) or '%d nodes drawn, %d table rows, IMP panel 9 lamps, no errors; '
             'wheel zoom, pan, node drag/reset, click while zoomed, panel handle; contrast ok' % (nodes, rows))


def map_input(b):
    """The map and the panels with real input events (webshot's mouse)."""
    why = []
    js = lambda e: b.eval(e)
    # a host box on the map, its centre on the screen
    hid = js("(() => { const g = document.querySelector('#graph .g-node[data-drag] .box'); return g && g.parentNode.dataset.id; })()")
    if not hid:
        return ['no draggable host on the map']
    c = b.centre('#graph [data-id="%s"] .box' % hid)
    under = ("(() => { const v = curView(); const r = document.getElementById('graph').getBoundingClientRect(); "
             "return [v.x + (%f - r.left) / v.s, v.y + (%f - r.top) / v.s, v.s]; })()" % (c[0], c[1]))
    u0 = js(under)
    b.wheel(c[0], c[1], -200)
    time.sleep(0.5)
    u1 = js(under)
    v1 = json.loads(js('JSON.stringify(curView())'))
    if not u1[2] > u0[2] * 1.2:
        why.append('wheel: scale %s -> %s' % (u0[2], u1[2]))
    if abs(u1[0] - u0[0]) > 0.5 or abs(u1[1] - u0[1]) > 0.5:
        why.append('zoom not around the pointer: map point %s -> %s' % (u0[:2], u1[:2]))
    # pan: drag the background (a corner of the map panel)
    r = json.loads(js("JSON.stringify(document.getElementById('graph').getBoundingClientRect())"))
    x0, y0 = r['left'] + 6, r['top'] + r['height'] - 6
    hit = js("(() => { const e = document.elementFromPoint(%d, %d); return e && e.closest('[data-id]') ? 'node' : 'bg'; })()" % (x0, y0))
    if hit == 'bg':
        b.drag(x0, y0, x0 + 80, y0 + 40)
        time.sleep(0.3)
        v2 = json.loads(js('JSON.stringify(curView())'))
        if abs((v1['x'] - v2['x']) * v2['s'] - 80) > 2 or abs((v1['y'] - v2['y']) * v2['s'] - 40) > 2:
            why.append('pan: %s -> %s' % (v1, v2))
    # a click on the node selects it (zoomed)
    js("select(S.topo.imps.find(i => i.config === 'active').id)")
    c = b.centre('#graph [data-id="%s"] .box' % hid)
    b.click(c[0], c[1])
    time.sleep(0.5)
    if js('S.sel') != hid:
        why.append('click on %s while zoomed selected %s' % (hid, js('S.sel')))
    # drag the node: remembered, then RESET LAYOUT forgets it
    p0 = json.loads(js('JSON.stringify(G.pos[%s])' % json.dumps(hid)))
    b.drag(c[0], c[1], c[0] + 60, c[1] + 30)
    time.sleep(0.5)
    p1 = json.loads(js('JSON.stringify(G.pos[%s])' % json.dumps(hid)))
    stored = js("Object.keys(localStorage).filter(k => k.startsWith('arpa-web-layout:')).map(k => localStorage.getItem(k)).join('')")
    s = js('curView().s')
    if abs((p1[0] - p0[0]) * s - 60) > 3 or abs((p1[1] - p0[1]) * s - 30) > 3:
        why.append('node drag: %s -> %s at scale %s' % (p0, p1, s))
    if hid not in (stored or ''):
        why.append('the dragged node not in localStorage')
    if js('S.sel') != hid:
        why.append('a drag changed the selection')
    js('resetLayout()')
    time.sleep(0.3)
    if js('Object.keys(S.layout.n).length') != 0 or js('G.view') is not None:
        why.append('reset layout')
    # a panel handle: the map's height
    h0 = js("document.getElementById('p-net').offsetHeight")
    hc = b.centre('[data-split="net"]')
    b.drag(hc[0], hc[1], hc[0], hc[1] - 60)
    time.sleep(0.3)
    h1 = js("document.getElementById('p-net').offsetHeight")
    if abs(h0 - 60 - h1) > 2:
        why.append('handle: map %s -> %s px' % (h0, h1))
    b.click(hc[0], hc[1] - 60, count=2)
    time.sleep(0.3)
    if js("PZ.net === undefined && !document.getElementById('screen').classList.contains('sized-net')") is not True:
        why.append('double-click on the handle did not reset')
    return why


if __name__ == '__main__':
    sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'lib'))
    import arpazoo
    sys.exit(main(arpazoo.Net(), sys.argv[1:]))
