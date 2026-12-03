"""arpaweb: the local web control room behind `arpa web`.

A small HTTP server (standard library only) that serves one page (web/) and
JSON endpoints over the same library `arpa` uses (doc/web.md):

* the status of the network, judged by a poller thread every few seconds
  (lib/arpazoo.py network_status; a request never waits for an IMP's next
  status file),
* actions as jobs: `arpa up|down|test` run as child processes, one at a time
  per node, their output kept and followed with GET /api/job/ID,
* terminals: every node's console is its window in arpa's own tmux server;
  TELNET/FTP sessions from the Linux NCP host and terminal lines get windows
  of their own (named w-...), closed when the session ends.  Screens are
  read with `tmux capture-pane`, keys typed with `tmux send-keys -H`,
* the merged operator log (`arpa log`), followed with a sequence number,
* the IMPs' interface state from their status files, for the IMP panel and
  for anything else that wants it (GET /api/imp/N).

Safety: binds to 127.0.0.1 by default and then accepts only requests whose
Host header names this address (no DNS rebinding); every POST, and every read
of a terminal or the log, must carry the per-server random token that the
page gets when it is served (header X-Arpa-Token).  Node names are looked up
in the topology, never passed through a shell.
"""

import collections
import contextlib
import io
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

import arpazoo as Z
import arparemote as RM

WEB = os.path.join(Z.REPO, 'web')
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8'),
          '/favicon.svg': ('favicon.svg', 'image/svg+xml')}
SESSION_PREFIX = 'w-'          # tmux windows of the web's own sessions
KEY_DELAY = 0.025              # between keys typed into a simulator console


class NoSuchNode(Exception):
    pass


class Conflict(Exception):
    pass


class BadRequest(Exception):
    pass


class Forbidden(Exception):
    """An admin action on a foreign node (somebody else's segment)."""
    pass


def no_admin(n, what):
    if n.foreign:
        raise Forbidden('%s belongs to segment %s: no %s here (it is somebody else\'s to run; '
                        'what can be seen of it is in its status)' % (n.name, n.foreign, what))


def lookup(net, name):
    """The node called NAME (id, alias, nickname, octal address), or
    NoSuchNode; never dies."""
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,40}', name):
        raise NoSuchNode(str(name)[:40])
    name = name.lower()
    for n in net.imps + net.hosts:
        if name in n.names:
            return n
    for n in net.imps + net.hosts:
        if name in n.weak:
            return n
    raise NoSuchNode(name)


def cage_of(net, n):
    """The node's cage, or None when there is none or it cannot be loaded
    (Z.die on a wrong path from an overlay: said once, then remembered)."""
    bad = net.__dict__.setdefault('_web_bad', {})
    if n.id in bad:
        return None
    import contextlib
    import io
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return net.cage(n)
    except SystemExit:
        bad[n.id] = err.getvalue().strip().replace('arpa: ', '') or '%s: no cage' % n.id
        print('arpa web: %s' % bad[n.id], file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# The network description, reloaded when one of its files changes.

class NetHolder:
    def __init__(self):
        self.lock = threading.Lock()
        self.net = None
        self.stamp = None
        self.error = None
        self.version = 0
        self.get()

    @staticmethod
    def watched(net):
        # the description's files, the imported segments, and what chooses
        # the description: the current profile (RUNTIME/profile) and the
        # profile lists
        # (and links.local.json: the "via" of lines through bridges)
        import arpalink
        return list(net.files) + [sg['file'] for sg in net.segments.values()] + \
            [Z.profile_pointer()] + [os.path.join(Z.REPO, f) for f in Z.PROFILE_FILES] + [arpalink.links_path()]

    def _stamp(self, files):
        out = []
        for f in files:
            try:
                out.append((f, os.path.getmtime(f)))
            except OSError:
                out.append((f, None))
        return out

    def get(self):
        with self.lock:
            files = self.watched(self.net) if self.net else Z.default_files() + [Z.profile_pointer()]
            st = self._stamp(files)
            if self.net is None or st != self.stamp:
                try:
                    net = Z.Net()
                    self.net, self.stamp, self.error = net, self._stamp(self.watched(net)), None
                    self.version += 1
                except SystemExit:
                    # Z.die printed why on stderr; keep the last good one
                    self.error = 'the network description could not be read (see the server\'s output)'
                    self.stamp = st
                    if self.net is None:
                        raise
            return self.net


# ---------------------------------------------------------------------------
# Status, judged in the background.

class Poller(threading.Thread):
    def __init__(self, holder, interval=2.0):
        super().__init__(daemon=True, name='status')
        self.holder, self.interval = holder, interval
        self.cond = threading.Condition()
        self.status = None
        self.when = 0
        self.took = 0
        self.seq = 0
        self.error = None
        self.poked = False
        self.stopping = False

    def poke(self):
        with self.cond:
            self.poked = True
            self.cond.notify_all()

    def run(self):
        while not self.stopping:
            t0 = time.time()
            try:
                net = self.holder.get()
                ver = self.holder.version
                st = self.judge(net)
                self.error = None
            except BaseException as e:         # also SystemExit from Z.die
                st, self.error = None, 'status failed: %r' % e
            with self.cond:
                if st is not None:
                    self.status, self.when, self.took = st, time.time(), time.time() - t0
                    self.version = ver
                    self.seq += 1
                self.cond.notify_all()
                if not self.poked:
                    self.cond.wait(self.interval)
                self.poked = False

    def judge(self, net):
        fx = os.environ.get('ARPA_WEB_FIXTURE')
        if fx:
            # a recorded status (a saved GET /api/status) served back: the
            # page with states and counters, no simulator running (doc/web.md)
            st = json.load(open(os.path.join(fx, 'status.json') if os.path.isdir(fx) else fx))
            st['time'] = time.strftime('%Y-%m-%dT%H:%M:%S')
            return st
        return self.judge_live(net)

    def judge_live(self, net):
        """network_status, but a node whose cage cannot be loaded (a wrong
        path in an overlay: Z.die) is judged 'unknown' instead of vanishing
        from the status, and its complaint is printed once, not every round."""
        for n in net.imps + net.hosts:
            if n.active:
                cage_of(net, n)
        self._bad = net.__dict__.get('_web_bad', {})
        good = [n for n in net.imps + net.hosts if n.id not in self._bad]
        st = Z.network_status(net, good)
        if self._bad:
            def fake(n):
                r = {'id': n.id, 'name': n.name, 'kind': n.kind, 'config': n.cfgstate, 'state': 'unknown',
                     'net': None, 'pid': Z.Proc(n).alive(), 'evidence': [self._bad[n.id]], 'since': None}
                if n.kind == 'host':
                    r['address'] = {'imp': n.imp, 'host': n.index, 'number': n.number, 'octal': n.octal}
                return r
            for k, nodes in (('imps', net.imps), ('hosts', net.hosts)):
                have = {x['id']: x for x in st[k]}
                st[k] = [have[n.id] if n.id in have else fake(n) for n in nodes if n.id in have or n.id in self._bad]
        return st

    def wait_newer(self, seq, timeout):
        end = time.time() + timeout
        with self.cond:
            while self.seq <= seq and time.time() < end:
                self.cond.wait(end - time.time())
            return self.status


# ---------------------------------------------------------------------------
# Jobs: arpa up/down/test as child processes.

class Job:
    def __init__(self, jid, action, nodes, argv, title):
        self.id, self.action, self.nodes, self.argv, self.title = jid, action, nodes, argv, title
        self.state = 'running'
        self.rc = None
        self.lines = []
        self.started = time.time()
        self.ended = None
        self.proc = None

    def json(self, since=0):
        return {'id': self.id, 'action': self.action, 'nodes': self.nodes, 'title': self.title,
                'command': 'arpa ' + ' '.join(self.argv), 'state': self.state, 'rc': self.rc,
                'started': iso(self.started), 'ended': iso(self.ended) if self.ended else None,
                'seconds': round((self.ended or time.time()) - self.started, 1),
                'pid': self.proc.pid if self.proc else None,
                'nlines': len(self.lines), 'lines': self.lines[since:]}


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(t))


class Jobs:
    def __init__(self, poller):
        self.poller = poller
        self.lock = threading.Lock()
        self.jobs = collections.OrderedDict()
        self.busy = {}                 # node id -> job id
        self.n = 0

    def start(self, action, nodes, argv, title):
        """Start `arpa ARGV` for NODES (ids); Conflict when one of them has a
        job running."""
        with self.lock:
            clash = sorted({self.busy[n] for n in nodes if n in self.busy})
            if clash:
                j = self.jobs[clash[0]]
                raise Conflict('%s: busy with job %s (%s)' % (
                    ', '.join(n for n in nodes if n in self.busy), j.id, j.title))
            self.n += 1
            jid = 'j%d' % self.n
            job = Job(jid, action, nodes, argv, title)
            for n in nodes:
                self.busy[n] = jid
            self.jobs[jid] = job
            while len(self.jobs) > 50:
                old = next(iter(self.jobs))
                if self.jobs[old].state == 'running':
                    break
                del self.jobs[old]
        threading.Thread(target=self._run, args=(job,), daemon=True, name=jid).start()
        return job

    def _run(self, job):
        env = dict(os.environ, PYTHONUNBUFFERED='1')
        try:
            # a session of its own: a control-C to the web server does not
            # interrupt a halt half-way
            job.proc = subprocess.Popen([sys.executable, Z.ARPA] + job.argv, cwd=Z.REPO, env=env,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            for raw in job.proc.stdout:
                job.lines.append({'t': time.strftime('%H:%M:%S'),
                                  'text': raw.decode('utf-8', 'replace').rstrip('\n')})
                if len(job.lines) > 5000:
                    del job.lines[:1000]
            job.rc = job.proc.wait()
        except Exception as e:
            job.lines.append({'t': time.strftime('%H:%M:%S'), 'text': 'arpa web: %r' % e})
            job.rc = -1
        job.ended = time.time()
        job.state = 'done' if job.rc == 0 else 'failed'
        with self.lock:
            for n in job.nodes:
                if self.busy.get(n) == job.id:
                    del self.busy[n]
        self.poller.poke()

    def get(self, jid):
        return self.jobs.get(jid)

    def list(self):
        with self.lock:
            return [j.json(since=max(0, len(j.lines) - 3)) for j in reversed(list(self.jobs.values()))]

    def busy_map(self):
        with self.lock:
            return {n: {'job': j, 'action': self.jobs[j].action} for n, j in self.busy.items()}


# ---------------------------------------------------------------------------
# Terminals.

class Term:
    """A terminal the page can show: a node's console (its own window) or a
    session of the web's (a window w-...)."""

    def __init__(self, tid, kind, node, window, title, wru=None, closable=False, route=None, simh=False):
        self.id, self.kind, self.node, self.window, self.title = tid, kind, node, window, title
        self.wru = wru                 # the simulator's break character, never typed from keys
        self.simh = simh               # a simulator console: the break character has its button
        self.closable = closable
        self.route = route             # [from host id, to host id] for telnet/ftp sessions
        self.created = time.time()
        self.ended = None
        self.final = None              # the last screen of an ended session
        self.queue = collections.deque()
        self.qlock = threading.Lock()
        self.sending = False
        self.machine = None            # a console on another machine: through its agent

    def json(self, alive=None):
        return {'id': self.id, 'kind': self.kind, 'node': self.node, 'window': self.window, 'machine': self.machine,
                'title': self.title, 'closable': self.closable, 'route': self.route,
                'simh': bool(self.simh and self.wru), 'wru': '%03o' % self.wru[0] if self.wru else None,
                'created': iso(self.created), 'ended': iso(self.ended) if self.ended else None,
                'alive': alive if alive is not None else self.ended is None}


class Terminals:
    def __init__(self, holder):
        self.holder = holder
        self.lock = threading.Lock()
        self.sessions = {}             # id -> Term (web sessions only)
        self.consoles = {}             # id -> Term (consoles, made on demand)
        self.n = 0
        self.poller = None             # set by App: remote consoles exist when their node runs
        threading.Thread(target=self._reaper, daemon=True, name='reaper').start()

    @property
    def tmux(self):
        return self.holder.get().tmux

    def windows(self):
        try:
            return self.tmux.windows()
        except Exception:
            return {}

    # -- which terminals exist
    def console(self, node):
        tid = 'con-' + node.id
        with self.lock:
            t = self.consoles.get(tid)
            if t is None:
                c = cage_of(self.holder.get(), node)
                t = Term(tid, 'console', node.id, node.id, '%s console' % node.name,
                         wru=getattr(c, 'wru', b'\034') if c else b'\034',
                         simh=getattr(c, 'simulator', True) if c else False)
                self.consoles[tid] = t
            t.machine = None if node.here else node.machine
            return t

    def find(self, tid):
        if tid.startswith('con-'):
            node = lookup(self.holder.get(), tid[4:])
            return self.console(node)
        with self.lock:
            t = self.sessions.get(tid)
        if t is None:
            raise NoSuchNode(tid)
        return t

    def remote_running(self, n):
        """A remote node's window is there: its machine's agent saw its
        process at the last status."""
        st = self.poller.status if self.poller else None
        if not st:
            return False
        for x in st['imps'] + st['hosts']:
            if x['id'] == n.id:
                return bool(x.get('pid'))
        return False

    def list(self):
        w = self.windows()
        net = self.holder.get()
        out = []
        for n in net.imps + net.hosts:
            if n.foreign:
                continue
            if n.here and n.id in w:
                out.append(self.console(n).json(alive=not w[n.id][1]))
            elif not n.here and n.active and self.remote_running(n):
                out.append(self.console(n).json(alive=True))
        with self.lock:
            for t in self.sessions.values():
                out.append(t.json())
        return out

    # -- web sessions
    def open_session(self, kind, node, linux=None):
        net = self.holder.get()
        env = {'ARPA_NETWORK': ':'.join(net.files), 'ARPA_RUN': net.run,
               'ARPA_PORTOFFSET': str(net.offset)}
        if kind in ('telnet', 'ftp'):
            argv = [sys.executable, Z.ARPA, kind, node.id]
            title = '%s %s → %s' % (kind.upper(), linux.name, node.name)
            route = [linux.id, node.id]
        elif kind == 'tty':
            c = cage_of(net, node)
            port = c.tty(node) if c else None
            if not port:
                raise BadRequest('%s has no terminal lines' % node.name)
            argv = ['telnet', net.addr(net.here, node.machine), str(int(port))]
            title = '%s terminal line (port %d)' % (node.name, port)
            route = None
        else:
            raise BadRequest('no such session kind %r' % kind)
        with self.lock:
            self.n += 1
            tid = 's%d' % self.n
        window = '%s%s-%s-%d' % (SESSION_PREFIX, kind, node.id, self.n)
        # the shell only sees quoted words; it says how the session ended
        script = '%s; echo; echo "[arpa web: %s ended, status $?]"; sleep 1' % (
            ' '.join(shlex.quote(a) for a in argv), kind)
        tm = net.tmux
        tm.ensure()
        args = ['new-window', '-d', '-t', tm.S + ':', '-n', window, '-c', Z.REPO]
        for k, v in sorted(env.items()):
            args += ['-e', '%s=%s' % (k, v)]
        args += ['-e', 'TERM=vt100', 'exec sh -c %s' % shlex.quote(script)]
        r = tm.cmd(*args)
        if r.returncode:
            raise BadRequest('tmux: %s' % r.stderr.strip())
        t = Term(tid, kind, node.id, window, title, closable=True, route=route)
        with self.lock:
            self.sessions[tid] = t
        return t

    def close(self, t):
        if not t.closable or not t.window.startswith(SESSION_PREFIX):
            raise BadRequest('%s is a console: it closes when its node stops' % t.title)
        if t.ended is None:
            t.final = self.capture(t)
            t.ended = time.time()
            self.tmux.kill_window(t.window)
        return t

    def _reaper(self):
        """Sessions whose program ended: keep their last screen, close the
        window; forget them a while later."""
        while True:
            time.sleep(1)
            try:
                w = self.windows()
                with self.lock:
                    ss = list(self.sessions.values())
                for t in ss:
                    if t.ended is None:
                        if t.window not in w:
                            t.ended = time.time()
                        elif w[t.window][1]:
                            t.final = self.capture(t)
                            t.ended = time.time()
                            self.tmux.kill_window(t.window)
                    elif time.time() - t.ended > 600:
                        with self.lock:
                            self.sessions.pop(t.id, None)
            except Exception as e:
                print('arpa web: reaper: %r' % e, file=sys.stderr)

    # -- screens and keys
    def capture(self, t):
        return self.tmux.screen(t.window)

    def remote(self, t):
        net = self.holder.get()
        return RM.Remote(net, t.machine)

    def remote_screen(self, t, known, wait):
        try:
            s = self.remote(t).json(['_screen', t.window, known or '-', '%.1f' % min(max(wait, 0), 15)],
                                    timeout=30)
        except RM.Unreachable as e:
            s = {'lines': ['[arpa web: %s]' % e], 'cursor': [0, 0], 'width': 80, 'height': 1, 'missing': True,
                 'rhash': 'unreachable'}
        s['ended'] = False
        s['hash'] = s.pop('rhash', None)
        s['term'] = t.json()
        return s

    def screen(self, t, known=None, wait=0):
        if t.machine:
            return self.remote_screen(t, known, wait)
        end = time.time() + min(max(wait, 0), 20)
        while True:
            if t.ended is not None:
                s = dict(t.final or {'lines': [], 'cursor': [0, 0], 'width': 80, 'height': 0})
                s['ended'] = True
            else:
                s = self.capture(t)
                if s is None:
                    s = {'lines': [], 'cursor': [0, 0], 'width': 80, 'height': 0, 'missing': True}
                s['ended'] = False
            h = hashlib.sha1(json.dumps(s, sort_keys=True).encode()).hexdigest()[:16]
            if h != known or time.time() >= end:
                s['hash'] = h
                s['term'] = t.json()
                return s
            time.sleep(0.12)

    def keys(self, t, data):
        """Queue DATA (bytes) for T's window; the simulator's break character
        is taken out (it has its own button).  Returns (queued, blocked)."""
        if t.ended is not None:
            raise BadRequest('%s has ended' % t.title)
        blocked = 0
        if t.wru:
            blocked = data.count(t.wru)
            data = data.replace(t.wru, b'')
        with t.qlock:
            t.queue.extend(data)
            start = not t.sending and data
            if start:
                t.sending = True
        if start:
            threading.Thread(target=self._sender, args=(t,), daemon=True).start()
        return len(data), blocked

    def _sender(self, t):
        tm = self.tmux
        delay = KEY_DELAY if t.kind == 'console' else 0.005
        if t.machine:
            # everything queued so far in one call; the agent types it with the delay
            while True:
                with t.qlock:
                    if not t.queue:
                        t.sending = False
                        return
                    data = bytes(t.queue)
                    t.queue.clear()
                try:
                    self.remote(t).json(['_keys', t.window, data.hex(), str(delay)], timeout=30 + len(data) * delay)
                except RM.Unreachable as e:
                    print('arpa web: keys to %s: %s' % (t.title, e), file=sys.stderr)
        while True:
            with t.qlock:
                if not t.queue:
                    t.sending = False
                    return
                b = t.queue.popleft()
            tm.send(t.window, bytes([b]))
            time.sleep(delay)

    def simh_break(self, t):
        if not t.wru or not t.simh:
            raise BadRequest('%s is not a simulator console' % t.title)
        if t.machine:
            self.remote(t).json(['_keys', t.window, t.wru.hex(), '0'], timeout=30)
            return
        self.tmux.send(t.window, t.wru)


# ---------------------------------------------------------------------------
# The operator log: consoles and operator's logs of every node, merged, with
# sequence numbers to follow it (arpa log).

class LogTail(threading.Thread):
    def __init__(self, holder, backlog=300, keep=5000):
        super().__init__(daemon=True, name='log')
        self.holder = holder
        self.backlog = backlog
        self.entries = collections.deque(maxlen=keep)
        self.seq = 0
        self.files = {}                # path -> [inode, position]
        self.cond = threading.Condition()

    def sources(self):
        net = self.holder.get()
        out = []
        for n in net.imps + net.hosts:
            if not n.active:
                continue
            try:
                c = cage_of(net, n)
                labels = ['console'] + [l for l, _ in (c.oplogs(n) if c else [])]
            except Exception:
                labels = ['console']
            for lab in labels:
                out.append((n, lab, os.path.join(n.dir, lab + '.log')))
        return out

    def scan(self, first=False):
        new = []
        for n, lab, p in self.sources():
            try:
                st = os.stat(p)
            except OSError:
                continue
            ino, pos = self.files.get(p, [None, 0])
            if ino != st.st_ino or st.st_size < pos:
                pos = 0
                if first:
                    pos = max(0, st.st_size - 60000)
            if st.st_size == pos:
                self.files[p] = [st.st_ino, pos]
                continue
            with open(p, 'rb') as f:
                f.seek(pos)
                b = f.read(1 << 20)
            if first and pos:
                b = b[b.find(b'\n') + 1:] if b'\n' in b else b''
                pos = st.st_size - len(b) if len(b) < (1 << 20) else pos
            end = b.rfind(b'\n') + 1
            self.files[p] = [st.st_ino, pos + end]
            for l in b[:end].decode('latin-1').splitlines():
                if '\t' in l:
                    t, txt = l.split('\t', 1)
                    new.append((t, n.name, n.id, lab, txt))
        new.sort(key=lambda x: x[0])
        if first:
            new = new[-self.backlog:]
        if new:
            with self.cond:
                for t, name, nid, lab, txt in new:
                    self.seq += 1
                    self.entries.append({'seq': self.seq, 't': t, 'node': name, 'id': nid,
                                         'src': lab, 'text': txt})
                self.cond.notify_all()

    def run(self):
        first = True
        while True:
            try:
                self.scan(first)
            except Exception as e:
                print('arpa web: log: %r' % e, file=sys.stderr)
            first = False
            time.sleep(1)

    def get(self, since=0, node=None, n=500, wait=0):
        end = time.time() + min(max(wait, 0), 20)
        with self.cond:
            while True:
                out = [e for e in self.entries if e['seq'] > since and (not node or e['id'] in node)]
                if out or time.time() >= end:
                    return {'seq': self.seq, 'entries': out[-n:]}
                self.cond.wait(max(0.05, end - time.time()))


class RemoteLogs(threading.Thread):
    """Every few seconds, the logs (and IMP status files) of the nodes on
    other machines into their mirror directories here, for LogTail and the
    IMP panel; a machine the last status found unreachable is skipped."""

    def __init__(self, holder, poller, interval=3):
        super().__init__(daemon=True, name='remote-logs')
        self.holder, self.poller, self.interval = holder, poller, interval

    def run(self):
        while True:
            try:
                net = self.holder.get()
                far = {}
                for n in net.imps + net.hosts:
                    if n.active and not n.here:
                        far.setdefault(n.machine, []).append(n)
                ms = (self.poller.status or {}).get('machines', {})
                for m, ns in far.items():
                    if ms.get(m, {}).get('reachable', True):
                        RM.Remote(net, m).sync_logs(ns, timeout=10)
            except Exception as e:
                print('arpa web: remote logs: %r' % e, file=sys.stderr)
            time.sleep(self.interval)


# ---------------------------------------------------------------------------
# The IMPs' interfaces, from their status files (patches/h316-status.patch).

class ImpView:
    def __init__(self, holder):
        self.holder = holder
        self.lock = threading.Lock()
        self.prev = {}                 # imp id -> (mtime, {iface: {rx, tx}}), the last sample
        self.rate = {}                 # imp id -> {iface: {rx, tx}} per second, last change
        threading.Thread(target=self._sampler, daemon=True, name='imps').start()

    def _sampler(self):
        # a sample of every running IMP each second, so that rates are known
        # when somebody asks
        while True:
            try:
                for imp in self.holder.get().imps:
                    if imp.active:
                        self.get(imp)
            except Exception as e:
                print('arpa web: imp sampler: %r' % e, file=sys.stderr)
            time.sleep(1)

    def read(self, imp):
        p = os.path.join(imp.dir, 'status')
        try:
            st = os.stat(p)
            txt = open(p).read()
        except OSError:
            return None, None, None
        d, t = {}, None
        for l in txt.splitlines():
            w = l.split()
            if len(w) == 2 and w[0] == 'time':
                t = int(w[1])
            elif w and w[0] == 'mem':
                # the IMP's routing table (cages/imp: RUT, one word per IMP)
                try:
                    if int(w[1], 8) == 0o165:
                        d['_routes'] = {n: int(x, 8) for n, x in enumerate(w[2:66])}
                except ValueError:
                    pass
            elif w:
                try:
                    d[w[0]] = {w[i]: int(w[i + 1]) for i in range(1, len(w) - 1, 2)}
                except ValueError:
                    pass
        return d, st.st_mtime, t

    def get(self, imp):
        net = self.holder.get()
        if imp.foreign:
            pid = None
        elif imp.here:
            pid = Z.Proc(imp).alive()
        else:
            pid = None
            st = self.poller.status if getattr(self, 'poller', None) else None
            for x in (st or {}).get('imps', []):
                if x['id'] == imp.id:
                    pid = x.get('pid')
        d, mtime, t = self.read(imp)
        age = time.time() - mtime if mtime else None
        fresh = bool(pid) and age is not None and age < 20
        r = {'imp': imp.number, 'id': imp.id, 'name': imp.name, 'site': imp.get('site'),
             'config': imp.cfgstate, 'running': bool(pid), 'pid': pid, 'machine': imp.machine,
             'segment': imp.foreign,
             'ready': fresh,
             'status_file': os.path.join(imp.dir, 'status'),
             'status_age': round(age, 1) if age is not None else None,
             'time': t, 'hosts': [], 'modems': [], 'routes': None}
        with self.lock:
            if fresh and d is not None:
                old = self.prev.get(imp.id)
                if old is None or mtime < old[0]:
                    self.prev[imp.id] = (mtime, d)
                elif mtime - old[0] >= 0.9:
                    dt = mtime - old[0]
                    self.rate[imp.id] = {k: {f: round((v.get(f, 0) - old[1].get(k, {}).get(f, 0)) / dt, 1)
                                             for f in ('rx', 'tx')} for k, v in d.items()}
                    self.prev[imp.id] = (mtime, d)
            rate = self.rate.get(imp.id, {}) if fresh else {}
        d = d if fresh else {}
        rt = d.get('_routes')
        if rt is not None:
            # IMP n -> the modem line (1-5) of the best delay path; 0 for this
            # IMP itself; IMPs that are down or unreachable are left out
            r['routes'] = {str(n): (w & 0o37) for n, w in rt.items() if not w & 0o100000}
        hosts = {h.index: h for h in net.hosts_on(imp)}
        for k in range(4):
            i = d.get('hi%d' % (k + 1))
            h = hosts.get(k)
            r['hosts'].append({'interface': 'hi%d' % (k + 1), 'host_index': k,
                               'host': h.name if h else None, 'host_id': h.id if h else None,
                               'host_config': h.cfgstate if h else None,
                               'number': h.number if h else imp.number + 64 * k,
                               'enabled': i is not None, 'attached': bool(i and i.get('attached')),
                               'ready': bool(i and i.get('ready')),
                               'rx': i.get('rx') if i else None, 'tx': i.get('tx') if i else None,
                               'rx_rate': rate.get('hi%d' % (k + 1), {}).get('rx'),
                               'tx_rate': rate.get('hi%d' % (k + 1), {}).get('tx'),
                               'unit': 'messages'})
        peers = {k: (peer, pk, ln) for k, peer, pk, ln in net.lines_of(imp)}
        for k in range(1, 6):
            i = d.get('mi%d' % k)
            peer = peers.get(k)
            rx_rate = rate.get('mi%d' % k, {}).get('rx')
            r['modems'].append({'interface': 'mi%d' % k, 'line': k,
                                'peer': peer[0] if peer else None, 'peer_line': peer[1] if peer else None,
                                'config': (peer[2]['state'] if net.line_active(peer[2]) or peer[2]['state'] != 'active'
                                           else 'inactive') if peer else None,
                                'enabled': i is not None, 'attached': bool(i and i.get('attached')),
                                'receiving': (rx_rate > 0) if rx_rate is not None else None,
                                'rx': i.get('rx') if i else None, 'tx': i.get('tx') if i else None,
                                'rx_rate': rx_rate, 'tx_rate': rate.get('mi%d' % k, {}).get('tx'),
                                'unit': 'words'})
        return r


# ---------------------------------------------------------------------------
# FTP from the Linux NCP host, for the page's file panel.  Each operation is
# one run of linux-ncp's ncp-ftp (apps/ftp.c), which reads its commands from
# standard input: login, cwd, the operation, bye.  Its standard output is the
# dialogue ("> " what it sent, "< " the server's replies, "ftp: " its own
# notes; a listing comes between the 250 and the 252 of LIST) and is kept as
# the operation's log.  The password goes to the client on its standard
# input only: it is not on a command line, not in the log (the client prints
# "PASS ....") and not on disk.  Files fetched or sent go through a private
# directory under RUNTIME/web-ftp, removed with the operation.

# hosts with an FTP server on socket 3 (by "type" in the description; a host
# says "ftp": false or true to override), and what the page offers as login
FTP_SERVERS = {'TENEX': {'user': 'GUEST', 'password': 'SECRET', 'account': '1', 'server': 'FTPSRV'},
               'TOPS20': {'user': 'GUEST', 'password': 'SECRET', 'account': '', 'server': 'FTPSER'}}
FTP_WORD = re.compile(r'[!-~]{1,120}')    # one word of ncp-ftp's command line: printable, no blanks
FTP_KEEP = 8                               # operations kept (and their files)


def ftp_server(n):
    """What the page knows of host N's FTP server, or None."""
    f = n.get('ftp')
    if f is False or n.kind != 'host':
        return None
    d = FTP_SERVERS.get((n.get('type') or '').upper().replace('-', ''))
    if d is None and f is True:
        d = {'user': '', 'password': '', 'account': '', 'server': 'FTP'}
    return dict(d) if d else None


class FtpOp:
    def __init__(self, oid, node, op, args, directory):
        self.id, self.node, self.op, self.args, self.directory = oid, node, op, args, directory
        self.state = 'running'
        self.rc = None
        self.lines = []
        self.started = time.time()
        self.ended = None
        self.result = {}
        self.error = None
        self.file = None               # (path, name, mode) of a fetched file

    def json(self):
        return {'id': self.id, 'node': self.node.id, 'host': self.node.name, 'op': self.op, 'args': self.args,
                'directory': self.directory, 'state': self.state, 'rc': self.rc, 'error': self.error,
                'started': iso(self.started), 'ended': iso(self.ended) if self.ended else None,
                'seconds': round((self.ended or time.time()) - self.started, 1),
                'lines': self.lines, 'result': self.result,
                'file': {'name': self.file[1], 'size': os.path.getsize(self.file[0]), 'mode': self.file[2],
                         'url': '/api/ftp/%s/file' % self.id}
                if self.file and os.path.exists(self.file[0]) else None}


class Ftp:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.ops = collections.OrderedDict()
        self.n = 0
        self.base = None

    def root(self):
        if self.base is None:
            self.base = os.path.join(self.app.net.run, 'web-ftp')
            import shutil
            shutil.rmtree(self.base, ignore_errors=True)      # what an earlier server left
            os.makedirs(self.base, mode=0o700, exist_ok=True)
        return self.base

    @staticmethod
    def word(what, x, empty=False):
        x = '' if x is None else str(x)
        if x == '' and empty:
            return ''
        if not FTP_WORD.fullmatch(x):
            raise BadRequest('%s: one word of printable characters, no blanks (%r)' % (what, x[:40]))
        return x

    def start(self, d):
        app = self.app
        n = lookup(app.net, str(d.get('node', '')))
        srv = ftp_server(n)
        if srv is None:
            raise BadRequest('%s has no FTP server that the page knows of' % n.name)
        lx = app.linux()
        if lx is None:
            raise BadRequest('no Linux NCP host in the network: the FTP client runs there')
        if not lx.here:
            raise BadRequest('%s runs on %s: the file panel needs it on this machine' % (lx.name, lx.machine))
        if not Z.Proc(lx).alive():
            raise BadRequest('%s is not up: boot it first' % lx.name)
        st = app.poller.status or {}
        s = [x for x in st.get('hosts', []) if x['id'] == n.id]
        if not n.foreign and (not s or s[0].get('state') != 'up'):
            raise BadRequest('%s is not up' % n.name)
        op = str(d.get('op', ''))
        if op not in ('list', 'get', 'put'):
            raise BadRequest('op: list, get or put')
        user = self.word('user', d.get('user'))
        password = self.word('password', d.get('password'))
        account = self.word('account', d.get('account'), empty=True)
        directory = self.word('directory', d.get('directory'), empty=True)
        mode = 'binary' if d.get('mode') == 'binary' else 'text'
        with self.lock:
            busy = [o for o in self.ops.values() if o.state == 'running']
            if busy:
                raise Conflict('FTP operation %s (%s on %s) is still running: one at a time' % (
                    busy[0].id, busy[0].op, busy[0].node.name))
            self.n += 1
            oid = 'f%d' % self.n
        work = os.path.join(self.root(), oid)
        os.makedirs(work, mode=0o700)
        script = ['login %s %s%s' % (user, password, ' ' + account if account else '')]
        # another directory: as a prefix of the names, <DIR>NAME, not with CWD
        # (TENEX's FTPSRV takes CWD DIR but not CWD <DIR>; TOPS-20's FTPSER
        # wants the directory's password for CWD, but lists and fetches
        # <DIR>NAME for anybody, as both do)
        prefix = '' if not directory else directory if '<' in directory else '<%s>' % directory
        args = {'mode': mode, 'prefix': prefix}
        if op == 'list':
            name = self.word('name', d.get('name'), empty=True)
            script.append('dir' + (' ' + prefix + name if prefix or name else ''))
            args['name'] = name
        elif op == 'get':
            name = self.word('name', d.get('name'))
            if mode == 'binary':
                script += ['type i', 'byte 36']
            script.append('get %s%s download' % (prefix, name))
            args['name'] = name
        else:
            name = self.word('name', d.get('name'))
            data = d.get('data')
            if not isinstance(data, str):
                raise BadRequest('put: the file\'s text in "data"')
            raw = data.replace('\r\n', '\n').encode('latin-1', 'replace')
            if len(raw) > 512 * 1024:
                raise BadRequest('put: at most 512 KB from the page')
            with open(os.path.join(work, 'upload'), 'wb') as f:
                f.write(raw)
            script.append('put upload %s%s' % (prefix, name))
            args.update(name=name, size=len(raw))
        script.append('bye')
        o = FtpOp(oid, n, op, args, directory)
        with self.lock:
            self.ops[oid] = o
            while len(self.ops) > FTP_KEEP:
                old = next(iter(self.ops))
                if self.ops[old].state == 'running':
                    break
                self.forget(self.ops.pop(old))
        c = cage_of(app.net, lx)
        argv = c.client(lx, 'ncp-ftp', n, ['-t', '120'])
        env = dict(os.environ, NCP=c.socket(lx))
        threading.Thread(target=self._run, args=(o, argv, env, work, '\n'.join(script) + '\n'),
                         daemon=True, name=oid).start()
        return o

    def forget(self, o):
        import shutil
        shutil.rmtree(os.path.join(self.root(), o.id), ignore_errors=True)

    def _run(self, o, argv, env, work, script):
        try:
            p = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, start_new_session=True)
            o.pid = p.pid
            p.stdin.write(script.encode('latin-1'))
            p.stdin.close()
            for raw in p.stdout:
                o.lines.append(raw.decode('latin-1').rstrip('\r\n'))
                if len(o.lines) > 20000:
                    del o.lines[:5000]
            o.rc = p.wait(timeout=60)
        except Exception as e:
            o.lines.append('arpa web: %r' % e)
            o.rc = -1
        o.result = self.parse(o)
        if o.op == 'get' and o.result.get('ok') and os.path.exists(os.path.join(work, 'download')):
            nm = re.sub(r'[^A-Za-z0-9._-]', '_', re.sub(r';.*$', '', o.args['name'].split('>')[-1].split(':')[-1]))
            o.file = (os.path.join(work, 'download'), nm or 'download', o.args['mode'])
        if os.path.exists(os.path.join(work, 'upload')):
            os.unlink(os.path.join(work, 'upload'))
        o.ended = time.time()
        o.state = 'done' if o.result.get('ok') else 'failed'
        if o.state == 'failed':
            o.error = o.result.get('why') or 'the client said %s' % o.rc

    @staticmethod
    def parse(o):
        """What the dialogue says: ok, why, a listing's lines."""
        r = {'ok': o.rc == 0}
        why = None
        listing, inlist, started = [], False, False
        for l in o.lines:
            m = re.match(r'< (\d\d\d)(?: |$)(.*)', l)
            if inlist:
                if m and started and m.group(1) != '255':
                    inlist = False
                elif m and m.group(1) in ('250', '255'):
                    started = started or m.group(1) == '250'
                    continue
                elif started and not l.startswith('< '):
                    listing.append(l)
                    continue
            if l.startswith('> LIST'):
                inlist, started = True, False
            if m and m.group(1)[0] in '45':
                why = why or '%s %s' % (m.group(1), m.group(2).strip())
            if l.startswith('ftp: ') and ('timed out' in l or 'closed' in l or ': ' in l[5:]):
                why = why or l
            if re.match(r'(Open refused|NCP .* error|Is the NCP)', l):
                why = why or l
        if not r['ok']:
            r['why'] = why or 'ncp-ftp ended with status %s' % o.rc
        if o.op == 'list':
            r['listing'] = listing
        m = [l for l in o.lines if re.match(r'ftp: \d+ octets', l)]
        if m:
            r['octets'] = int(m[-1].split()[1])
        return r

    def get(self, oid):
        o = self.ops.get(oid)
        if o is None:
            raise NoSuchNode(oid)
        return o


# ---------------------------------------------------------------------------
# The server.

class App:
    def __init__(self, port, bind):
        self.port, self.bind = port, bind
        self.token = secrets.token_hex(16)
        self.holder = NetHolder()
        self.poller = Poller(self.holder)
        self.jobs = Jobs(self.poller)
        self.terms = Terminals(self.holder)
        self.log = LogTail(self.holder)
        self.imps = ImpView(self.holder)
        self.imps.poller = self.poller
        self.terms.poller = self.poller
        self.sync = RemoteLogs(self.holder, self.poller)
        self.ftp = Ftp(self)
        self.client_errors = collections.deque(maxlen=200)
        self.started = time.time()
        self.loopback = is_loopback(bind)

    @property
    def net(self):
        return self.holder.get()

    # -- what the page needs about the description
    def topology(self):
        net = self.net
        r = Z.resolved(net)
        linux = self.linux()
        for h in r['hosts']:
            n = lookup(net, h['id'])
            c = cage_of(net, n) if n.active else None
            h['tty'] = c.tty(n) if c else None
            h['simh'] = bool(c is not None and getattr(c, 'simulator', True))
            h['wru'] = '%03o' % c.wru[0] if c else None
            h['telnet'] = bool(linux and (n.active or n.foreign) and n.id != linux.id and h.get('server', True))
            h['admin'] = not n.foreign
            # an FTP server on socket 3 the page's file panel can use (and the default login)
            h['ftp'] = ftp_server(n) if h['telnet'] else None
        for i in r['imps']:
            i['wru'] = '005'
            i['admin'] = not i.get('segment')
            # the IMP's place on Oscar's 60x20 map (network.json "pos"): the page's MAP layout
            pos = net.impnum[i['number']].get('pos')
            i['pos'] = [float(pos[0]), float(pos[1])] if isinstance(pos, list) and len(pos) == 2 and \
                all(isinstance(x, (int, float)) for x in pos) else None
        r['linux'] = linux.id if linux else None
        r['version'] = self.holder.version
        r['warnings'] = net.warnings()
        return r

    def profiles(self):
        profiles, default = Z.load_profiles()
        cur, how = Z.current_profile()
        env = os.environ.get('ARPA_NETWORK')
        out = []
        for name, pr in profiles.items():
            files = Z.profile_files(name, profiles)
            out.append({'name': name, 'description': pr.get('description'), 'current': name == cur and not env,
                        'default': name == default,
                        'files': [os.path.relpath(f, Z.REPO) if f.startswith(Z.REPO) else f for f in files],
                        'missing': [f for f in files if not os.path.exists(f)]})
        return {'current': None if env else cur, 'how': 'ARPA_NETWORK' if env else how,
                'arpa_network': env, 'files': [os.path.relpath(f, Z.REPO) if f.startswith(Z.REPO) else f
                                               for f in self.net.files],
                'profiles': out}

    def use_profile(self, name, down=False):
        """Switch the current profile (arpa use), with the same guard as the
        CLI: 409 and the nodes when something runs that the new profile does
        not have as it runs; then `arpa use NAME [--down]` as a job."""
        if os.environ.get('ARPA_NETWORK'):
            raise Conflict('this web server was started with ARPA_NETWORK=%s, which overrides the profiles: '
                           'restart it without ARPA_NETWORK to switch here' % os.environ['ARPA_NETWORK'])
        profiles, _ = Z.load_profiles()
        if name not in profiles:
            raise BadRequest('no profile %r' % name)
        busy = self.jobs.busy_map()
        if busy:
            raise Conflict('jobs are running (%s): wait for them' % ', '.join(sorted({b['job'] for b in busy.values()})))
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                ok, msgs, conf = Z.use_profile(name, dry=True)
        except SystemExit:
            raise BadRequest('profile %s cannot be read: %s' % (name, err.getvalue().strip().replace('arpa: ', '')))
        if not ok and not (down and conf):
            e = Conflict('; '.join(msgs))
            e.conflicts = [{'id': i, 'why': w} for i, w in conf]
            raise e
        ids = [n.id for n in self.net.imps + self.net.hosts]
        return self.jobs.start('profile', ids, ['use', name] + (['--down'] if down else []),
                               'use profile %s%s' % (name, ' (halting what differs)' if down else ''))

    def linux(self):
        for h in self.net.hosts:
            if h.active and h.get('cage') == 'linux':
                return h
        return None

    def state(self):
        st = self.poller.status
        self.net          # (reloads the description when its files changed)
        if st is not None and getattr(self.poller, 'version', None) != self.holder.version:
            # judged with the description before a switch: not shown
            self.poller.poke()
            st = None
        return {'status': st, 'status_age': round(time.time() - self.poller.when, 1) if st else None,
                'status_took': round(self.poller.took, 1), 'status_error': self.poller.error,
                'net_error': self.holder.error, 'topology_version': self.holder.version,
                'busy': self.jobs.busy_map(), 'jobs': self.jobs.list()[:12],
                'terminals': self.terms.list(), 'log_seq': self.log.seq,
                'machines': (st or {}).get('machines', {}),
                'server': {'started': iso(self.started), 'bind': self.bind, 'port': self.port,
                           'time': iso(time.time())}}

    # -- actions
    def node_action(self, name, action):
        net = self.net
        n = lookup(net, name)
        if action not in ('up', 'down', 'install'):
            raise BadRequest('no action %r (up, down, install)' % action)
        no_admin(n, {'up': 'boot', 'down': 'halt'}.get(action, action))
        if action == 'install':
            # a real node that cannot boot yet (its cage: not installed)
            if not n.active:
                raise BadRequest('%s is %s in the description: an overlay can make it active' % (n.name, n.cfgstate))
            if not n.here:
                raise BadRequest('%s runs on %s: arpa install %s' % (n.name, n.machine, n.id))
            if Z.Proc(n).alive():
                raise Conflict('%s is running: halt it first' % n.name)
            return self.jobs.start('install', [n.id], ['install', n.id], 'install %s' % n.name)
        if action == 'up' and not n.active:
            raise BadRequest('%s is %s in the description: an overlay can make it active' % (n.name, n.cfgstate))
        if action == 'up':
            c = cage_of(net, n)
            if n.here and (c is None or not c.installed(n)):
                raise BadRequest('%s is not installed: arpa install %s' % (n.name, n.id))
            if (n.here and Z.Proc(n).alive()) or (not n.here and self.terms.remote_running(n)):
                raise Conflict('%s is already running' % n.name)
        title = '%s %s' % ('boot' if action == 'up' else 'halt', n.name)
        return self.jobs.start(action, [n.id], [action, n.id], title)

    def all_action(self, action):
        nodes = [n.id for n in self.net.imps + self.net.hosts if n.active]
        if action == 'up':
            return self.jobs.start('up-all', nodes, ['up', 'all'], 'up all')
        if action == 'down':
            return self.jobs.start('down-all', nodes, ['down', 'all'], 'down all')
        if action == 'test':
            return self.jobs.start('test', nodes, ['test'], 'arpa test')
        raise BadRequest('no action %r' % action)

    def open_term(self, kind, name):
        net = self.net
        n = lookup(net, name)
        if kind == 'console':
            no_admin(n, 'console')
            if n.here and n.id not in self.terms.windows() or not n.here and not self.terms.remote_running(n):
                raise BadRequest('%s has no console window: it is not running (boot it)' % n.name)
            return self.terms.console(n)
        if kind in ('telnet', 'ftp'):
            lx = self.linux()
            if lx is None:
                raise BadRequest('no Linux NCP host in the network')
            if not lx.here:
                raise BadRequest('%s runs on %s: TELNET and FTP from the page need it on this machine '
                                 '(arpa telnet NODE works)' % (lx.name, lx.machine))
            if not Z.Proc(lx).alive():
                raise BadRequest('%s is not up: boot it first' % lx.name)
            if n.kind != 'host' or n.id == lx.id:
                raise BadRequest('%s from %s: no' % (kind.upper(), lx.name))
            return self.terms.open_session(kind, n, lx)
        if kind == 'tty':
            no_admin(n, 'terminal line')
            if n.kind != 'host' or not (Z.Proc(n).alive() if n.here else self.terms.remote_running(n)):
                raise BadRequest('%s is not running' % n.name)
            return self.terms.open_session('tty', n)
        raise BadRequest('no terminal kind %r (console, tty, telnet, ftp)' % kind)

    def command(self, line):
        """The command bar: the CLI's verbs for the common cases."""
        w = line.split()
        if not w:
            return {'ok': False, 'message': 'type a command: up NODE, down NODE, console NODE, telnet NODE, status'}
        v, args = w[0].lower(), w[1:]
        if v in ('help', '?'):
            return {'ok': True, 'message': 'up NODE|all · down NODE|all · console NODE · tty NODE · '
                                           'telnet NODE · ftp NODE · status [NODE] · select NODE · test'}
        if v in ('up', 'down', 'boot', 'halt'):
            act = {'boot': 'up', 'halt': 'down'}.get(v, v)
            if not args:
                return {'ok': False, 'message': '%s which node? (or "all")' % v}
            if args == ['all']:
                if act == 'down':
                    return {'ok': False, 'confirm': 'down all',
                            'message': 'down all halts every system: use the DOWN ALL button (it asks first)'}
                j = self.all_action(act)
                return {'ok': True, 'job': j.id, 'message': 'job %s: arpa up all' % j.id}
            out, jobs = [], []
            for a in args:
                j = self.node_action(a, act)
                jobs.append(j.id)
                out.append('job %s: %s' % (j.id, j.title))
            return {'ok': True, 'job': jobs[-1], 'jobs': jobs, 'message': '; '.join(out)}
        if v in ('console', 'tty', 'telnet', 'ftp'):
            if len(args) != 1:
                return {'ok': False, 'message': 'usage: %s NODE' % v}
            t = self.open_term(v, args[0])
            return {'ok': True, 'term': t.id, 'select': t.node, 'message': 'opened %s' % t.title}
        if v == 'select':
            if len(args) != 1:
                return {'ok': False, 'message': 'usage: select NODE'}
            n = lookup(self.net, args[0])
            return {'ok': True, 'select': n.id, 'message': 'selected %s' % n.name}
        if v == 'test':
            j = self.all_action('test')
            return {'ok': True, 'job': j.id, 'message': 'job %s: arpa test' % j.id}
        if v == 'status':
            st = self.poller.status
            if st is None:
                return {'ok': False, 'message': 'no status yet: the first look takes a few seconds'}
            nodes = st['imps'] + st['hosts']
            if args:
                n = lookup(self.net, args[0])
                s = [x for x in nodes if x['id'] == n.id][0]
                return {'ok': True, 'select': n.id, 'message': '%s %s%s: %s' % (
                    s['name'], s['state'], ' net %s' % s['net'] if s.get('net') else '', '; '.join(s['evidence']))}
            count = collections.Counter(x['state'] for x in nodes)
            order = ['up', 'starting', 'halted', 'down', 'unknown', 'planned', 'offline']
            lines = collections.Counter(x['state'] for x in st['lines'])
            return {'ok': True, 'message': 'nodes: %s · lines: %s (as of %s)' % (
                ', '.join('%d %s' % (count[k], k) for k in order if count[k]),
                ', '.join('%d %s' % (c, k) for k, c in lines.items()), st['time'][11:])}
        raise BadRequest('no command %r (help)' % v)


def is_loopback(bind):
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return bind == 'localhost'


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'arpa-web/1'
    app = None                         # set by serve()

    def log_message(self, fmt, *args):
        if os.environ.get('ARPA_WEB_DEBUG'):
            sys.stderr.write('%s %s\n' % (self.address_string(), fmt % args))

    # -- replies
    def send(self, code, body, ctype='application/json; charset=utf-8', headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def error(self, code, msg):
        self.send(code, {'error': msg})

    # -- checks
    def host_ok(self):
        if not self.app.loopback:
            return True
        h = (self.headers.get('Host') or '').lower()
        port = self.server.server_address[1]
        return h in ('127.0.0.1:%d' % port, 'localhost:%d' % port, '[::1]:%d' % port)

    def token_ok(self):
        t = self.headers.get('X-Arpa-Token') or ''
        return hmac.compare_digest(t.encode(), self.app.token.encode())

    def origin_ok(self):
        o = self.headers.get('Origin')
        if not o:
            return True
        return o == 'http://%s' % self.headers.get('Host', '')

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > 1 << 20:
            raise BadRequest('request too large')
        raw = self.rfile.read(n) if n else b''
        if not raw:
            return {}
        try:
            d = json.loads(raw)
        except ValueError:
            raise BadRequest('the body is not JSON')
        if not isinstance(d, dict):
            raise BadRequest('the body is not a JSON object')
        return d

    # -- dispatch
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def dispatch(self, method):
        try:
            if not self.host_ok():
                return self.error(403, 'Host %r not accepted: use http://127.0.0.1:%d/' % (
                    self.headers.get('Host'), self.server.server_address[1]))
            u = urllib.parse.urlsplit(self.path)
            q = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
            path = u.path
            if method == 'POST':
                if not self.token_ok() or not self.origin_ok():
                    return self.error(403, 'missing or wrong X-Arpa-Token: state-changing requests need '
                                           'the token of the page this server served')
                return self.post(path, q)
            return self.get(path, q)
        except NoSuchNode as e:
            self.error(404, 'no node or terminal %r' % str(e))
        except Conflict as e:
            body = {'error': str(e)}
            if getattr(e, 'conflicts', None):
                body['conflicts'] = e.conflicts
            self.send(409, body)
        except Forbidden as e:
            self.error(403, str(e))
        except BadRequest as e:
            self.error(400, str(e))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            import traceback
            traceback.print_exc()
            try:
                self.error(500, 'server error: %r' % e)
            except Exception:
                pass

    def need_token(self):
        if not self.token_ok():
            self.error(403, 'this resource needs the X-Arpa-Token header')
            return False
        return True

    def get(self, path, q):
        app = self.app
        if path in STATIC:
            fn, ctype = STATIC[path]
            try:
                data = open(os.path.join(WEB, fn), 'rb').read()
            except OSError:
                return self.error(404, 'missing ' + fn)
            hdr = []
            if fn == 'index.html':
                data = data.replace(b'@@TOKEN@@', app.token.encode())
                hdr = [('Content-Security-Policy',
                        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")]
            return self.send(200, data, ctype, hdr)
        if path == '/api/status':
            st = app.poller.status or app.poller.wait_newer(0, 30)
            return self.send(200, st if st is not None else {'error': app.poller.error})
        if path == '/api/state':
            return self.send(200, app.state())
        if path == '/api/topology':
            return self.send(200, app.topology())
        if path == '/api/profiles':
            return self.send(200, app.profiles())
        if path == '/api/imp':
            return self.send(200, {'imps': [app.imps.get(i) for i in app.net.imps]})
        m = re.fullmatch(r'/api/imp/(\d{1,3})', path)
        if m:
            imp = app.net.impnum.get(int(m.group(1)))
            if imp is None:
                return self.error(404, 'no IMP %s' % m.group(1))
            return self.send(200, app.imps.get(imp))
        if path == '/api/jobs':
            return self.send(200, {'jobs': app.jobs.list()})
        m = re.fullmatch(r'/api/job/(j\d+)', path)
        if m:
            j = app.jobs.get(m.group(1))
            if j is None:
                return self.error(404, 'no job %s' % m.group(1))
            return self.send(200, j.json(since=int(q.get('since', 0) or 0)))
        if path == '/api/terms':
            return self.send(200, {'terminals': app.terms.list()})
        if path == '/api/log':
            if not self.need_token():
                return
            nodes = None
            if q.get('node'):
                nodes = {lookup(app.net, x).id for x in q['node'].split(',') if x}
            return self.send(200, app.log.get(int(q.get('since', 0) or 0), nodes,
                                              min(int(q.get('n', 500) or 500), 5000),
                                              float(q.get('wait', 0) or 0)))
        m = re.fullmatch(r'/api/term/([A-Za-z0-9._-]+)/screen', path)
        if m:
            if not self.need_token():
                return
            t = app.terms.find(m.group(1))
            return self.send(200, app.terms.screen(t, q.get('hash'), float(q.get('wait', 0) or 0)))
        if path == '/api/clienterrors':
            if not self.need_token():
                return
            return self.send(200, {'errors': list(app.client_errors)})
        m = re.fullmatch(r'/api/ftp/(f\d+)(/file)?', path)
        if m:
            if not self.need_token():
                return
            o = app.ftp.get(m.group(1))
            if not m.group(2):
                return self.send(200, o.json())
            if not o.file or not os.path.exists(o.file[0]):
                return self.error(404, 'operation %s has no file' % o.id)
            data = open(o.file[0], 'rb').read()
            ctype = 'text/plain; charset=iso-8859-1' if o.file[2] == 'text' else 'application/octet-stream'
            return self.send(200, data, ctype, [('Content-Disposition', 'attachment; filename="%s"' % o.file[1])])
        if path == '/api/ftp':
            if not self.need_token():
                return
            return self.send(200, {'ops': [o.json() for o in reversed(list(app.ftp.ops.values()))]})
        return self.error(404, 'no such resource %s' % path)

    def post(self, path, q):
        app = self.app
        d = self.body()
        m = re.fullmatch(r'/api/node/([A-Za-z0-9._-]+)/(up|down|install)', path)
        if m:
            j = app.node_action(m.group(1), m.group(2))
            return self.send(202, {'job': j.id, 'title': j.title, 'url': '/api/job/' + j.id})
        m = re.fullmatch(r'/api/all/(up|down)', path)
        if m:
            if m.group(1) == 'down' and d.get('confirm') is not True:
                raise BadRequest('down all needs {"confirm": true}')
            j = app.all_action(m.group(1))
            return self.send(202, {'job': j.id, 'title': j.title, 'url': '/api/job/' + j.id})
        if path == '/api/test':
            j = app.all_action('test')
            return self.send(202, {'job': j.id, 'title': j.title, 'url': '/api/job/' + j.id})
        if path == '/api/term/open':
            t = app.open_term(str(d.get('kind', '')), str(d.get('node', '')))
            return self.send(200, t.json())
        m = re.fullmatch(r'/api/term/([A-Za-z0-9._-]+)/(keys|simh|close)', path)
        if m:
            t = app.terms.find(m.group(1))
            if m.group(2) == 'keys':
                if 'hex' in d:
                    try:
                        data = bytes.fromhex(str(d['hex']))
                    except ValueError:
                        raise BadRequest('hex: not hexadecimal')
                elif 'text' in d:
                    data = str(d['text']).encode('latin-1', 'replace')
                else:
                    raise BadRequest('keys: give "hex" or "text"')
                if len(data) > 8192:
                    raise BadRequest('at most 8192 bytes at a time')
                n, blocked = app.terms.keys(t, data)
                return self.send(200, {'queued': n, 'blocked': blocked,
                                       'note': ('the simulator\'s break character (%03o) was not typed: '
                                                'use the "simulator prompt" button' % t.wru[0]) if blocked else None})
            if m.group(2) == 'simh':
                if d.get('confirm') is not True:
                    raise BadRequest('the simulator prompt needs {"confirm": true}')
                app.terms.simh_break(t)
                return self.send(200, {'sent': '%03o' % t.wru[0],
                                       'note': 'the simulation is stopped at sim>: type "cont" (RETURN) to go on'})
            app.terms.close(t)
            return self.send(200, t.json())
        if path == '/api/profile':
            j = app.use_profile(str(d.get('name', '')), down=d.get('down') is True)
            return self.send(202, {'job': j.id, 'title': j.title, 'url': '/api/job/' + j.id})
        if path == '/api/command':
            return self.send(200, app.command(str(d.get('line', ''))[:500]))
        if path == '/api/ftp':
            o = app.ftp.start(d)
            return self.send(202, {'id': o.id, 'url': '/api/ftp/' + o.id})
        if path == '/api/clienterror':
            e = {k: str(d.get(k, ''))[:2000] for k in ('message', 'source', 'line', 'column', 'stack', 'kind')}
            e['time'] = iso(time.time())
            app.client_errors.append(e)
            print('arpa web: page error: %(message)s (%(source)s:%(line)s)' % e, file=sys.stderr)
            return self.send(200, {'ok': True})
        return self.error(404, 'no such resource %s' % path)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler):
        if ':' in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, handler)


def serve(port, bind='127.0.0.1', quiet=False):
    app = App(port, bind)
    Handler.app = app
    httpd = Server((bind, port), Handler)
    app.port = port = httpd.server_address[1]
    app.poller.start()
    app.log.start()
    if len(app.net.machines) > 1:
        app.sync.start()
    host = bind if bind not in ('0.0.0.0', '::', '') else '127.0.0.1'
    if ':' in host:
        host = '[%s]' % host
    url = 'http://%s:%d/' % (host, port)
    print('arpa web: %s  (network %s, port offset %d; control-C stops the web server, not the network)'
          % (url, app.net.name, app.net.offset), flush=True)
    if not app.loopback:
        print('arpa web: WARNING: listening on %s: anybody who can reach port %d can see the consoles '
              'and, with the page\'s token, type on them and halt the machines.  There is no password.'
              % (bind, port), file=sys.stderr, flush=True)
    import signal
    def term(*a):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, term)
    # run/web.pid: 'PID PORT CWD', for arpa web --stop
    pidf = os.path.join(app.net.run, 'web.pid')
    try:
        with open(pidf, 'w') as f:
            f.write('%d %d %s\n' % (os.getpid(), port, os.getcwd()))
    except OSError:
        pidf = None
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        try:
            if pidf and open(pidf).read().split()[0] == str(os.getpid()):
                os.unlink(pidf)
        except (OSError, IndexError):
            pass
        running = [j for j in app.jobs.jobs.values() if j.state == 'running']
        for j in running:
            print('arpa web: job %s (%s) goes on without the web server (pid %d)' % (
                j.id, j.title, j.proc.pid if j.proc else 0), file=sys.stderr)
        print('arpa web: stopped', flush=True)
