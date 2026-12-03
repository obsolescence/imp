"""arparemote: the control machine's side of the other machines (doc/design.md,
Machines).

Every remote operation is the same `arpa` on the other machine, run over ssh
as `arpa _agent REQUEST`: REQUEST (base64 JSON, an argument, so that stdin and
a terminal stay free) carries the network description as the control has it
(the files' contents), the machine's name and the arpa command to run there.
The agent writes the description into its runtime directory, sets
ARPA_MACHINE, ARPA_NETWORK and ARPA_RUN and becomes `arpa COMMAND`, so the
remote side judges and acts on its own nodes with the same code as a single
machine, and never on a stale description.

ssh is the only trust between machines: BatchMode (no passwords, no
questions), short ConnectTimeout, one master connection per machine
(ControlMaster, socket in the control's runtime directory, never ~/.ssh), and
a timeout on every call.  A machine that does not answer makes its nodes
'unreachable'; nothing waits longer than the call's timeout.
"""

import base64
import json
import os
import shlex
import subprocess
import sys
import threading
import time

import arpazoo as Z

CONNECT_TIMEOUT = 5


class Unreachable(Exception):
    pass


# the last thing known of each remote machine: {name: {'ok', 'time', 'error', 'took'}}
SEEN = {}
SEEN_LOCK = threading.Lock()


def seen(m, ok, error=None, took=None):
    with SEEN_LOCK:
        SEEN[m] = {'ok': ok, 'time': time.time(), 'error': error, 'took': took}


class Remote:
    def __init__(self, net, machine):
        self.net = net
        self.m = machine if isinstance(machine, Z.Machine) else net.machines[machine]
        if self.m is net.here:
            raise ValueError('%s is this machine' % self.m)

    # -- ssh
    def control_path(self):
        d = os.path.join(self.net.run, 'ssh')
        os.makedirs(d, mode=0o700, exist_ok=True)
        # per destination (%C: a hash of it): a changed ssh target gets its own master
        return os.path.join(d, '%C')

    def ssh_opts(self):
        o = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=%d' % CONNECT_TIMEOUT,
             '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2',
             '-o', 'ControlMaster=auto', '-o', 'ControlPath=' + self.control_path(),
             '-o', 'ControlPersist=600']
        extra = self.m.cfg.get('ssh_options') or []
        return o + list(extra)

    def ssh_argv(self, remote_cmd, tty=False):
        return ['ssh'] + self.ssh_opts() + (['-t'] if tty else ['-T']) + [self.m.ssh, remote_cmd]

    def rsync_e(self):
        return ' '.join(shlex.quote(x) for x in ['ssh'] + self.ssh_opts())

    @property
    def runtime(self):
        return self.m.runtime or self.net.run

    def repo(self):
        r = self.m.repo
        return r if not r.startswith('~/') else '"$HOME"/' + shlex.quote(r[2:])

    # -- the agent
    def request(self, argv):
        files = []
        for f in self.net.files:
            files.append({'path': f, 'rel': os.path.relpath(f, Z.REPO) if f.startswith(Z.REPO + os.sep) else None,
                          'text': open(f, encoding='utf-8').read()})
        # the foreign segments' exports, too: the remote must see what we see
        for s in self.net.segments.values():
            if not os.path.exists(s['file']):
                continue                        # not received yet: only a warning here, too
            files.append({'path': s['file'], 'rel': None, 'segment': True,
                          'text': open(s['file'], encoding='utf-8').read()})
        r = {'v': 1, 'machine': self.m.name, 'runtime': self.runtime, 'argv': list(argv), 'files': files}
        # what our bridges learned (lib/arpaview.py): the other machine imports the same view
        vin = {}
        for src in (getattr(self.net, 'view', None) or {}).get('sources', []):
            if src.get('kind') == 'line' and os.path.exists(src['file']):
                vin[os.path.basename(src['file'])] = open(src['file'], encoding='utf-8').read()
        r['view_in'] = vin
        if os.environ.get('ARPA_PORTOFFSET') not in (None, ''):
            r['portoffset'] = os.environ['ARPA_PORTOFFSET']
        return base64.b64encode(json.dumps(r).encode()).decode()

    def agent_cmd(self, argv):
        return '%s %s/arpa _agent %s' % (shlex.quote(self.m.python), self.repo(), self.request(argv))

    def run(self, argv, timeout=60, check_json=False):
        """`arpa ARGV` there; (rc, stdout, stderr).  Unreachable when ssh
        itself fails (rc 255) or the call takes longer than TIMEOUT."""
        t0 = time.time()
        try:
            r = subprocess.run(self.ssh_argv(self.agent_cmd(argv)), capture_output=True, text=True,
                               timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            seen(self.m.name, False, 'no answer within %d s' % timeout)
            raise Unreachable('%s: no answer within %d s' % (self.m, timeout))
        if r.returncode == 255:
            err = (r.stderr.strip().splitlines() or ['ssh failed'])[-1]
            seen(self.m.name, False, err)
            raise Unreachable('%s (ssh %s): %s' % (self.m, self.m.ssh, err))
        seen(self.m.name, True, took=round(time.time() - t0, 2))
        return r.returncode, r.stdout, r.stderr

    def json(self, argv, timeout=60):
        rc, out, err = self.run(argv, timeout)
        try:
            return json.loads(out)
        except ValueError:
            raise Unreachable('%s: arpa %s gave no JSON (rc %d): %s' % (
                self.m, ' '.join(argv), rc, (err or out).strip()[-300:]))

    def stream(self, argv, prefix=None, timeout=3600, out=sys.stdout):
        """`arpa ARGV` there, its output passed on line by line (with PREFIX);
        the exit status, or 255 when the machine cannot be reached."""
        p = subprocess.Popen(self.ssh_argv(self.agent_cmd(argv)), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)
        timer = threading.Timer(timeout, p.terminate)
        timer.start()
        try:
            for line in p.stdout:
                out.write((prefix or '') + line)
                out.flush()
            rc = p.wait()
        finally:
            timer.cancel()
        if rc == 255:
            seen(self.m.name, False, 'ssh failed')
        else:
            seen(self.m.name, True)
        return rc

    def exec_tty(self, remote_cmd):
        """Replace this process by an interactive ssh running REMOTE_CMD."""
        argv = self.ssh_argv(remote_cmd, tty=True)
        os.execvp(argv[0], argv)

    def shell(self, cmd, timeout=30):
        """A plain shell command there (for deploy and the probe)."""
        try:
            return subprocess.run(self.ssh_argv(cmd), capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise Unreachable('%s: no answer within %d s' % (self.m, timeout))

    def rsync(self, args, timeout=3600, quiet=False):
        argv = ['rsync', '-e', self.rsync_e()] + args
        r = subprocess.run(argv, capture_output=quiet, text=True, timeout=timeout)
        return r

    def dest(self, path):
        return '%s:%s' % (self.m.ssh, path)

    def close(self):
        subprocess.run(['ssh'] + self.ssh_opts() + ['-O', 'exit', self.m.ssh], capture_output=True)

    # -- the logs of its nodes, mirrored for arpa log and the web's log
    def sync_logs(self, nodes, timeout=20):
        """Copy the nodes' *.log (and an IMP's status file) into their mirror
        directories here (node.dir of a remote node)."""
        if not nodes:
            return True
        base = os.path.join(self.runtime, 'nodes')
        args = ['-a', '--timeout=%d' % timeout, '--include=*/', '--include=*.log', '--include=status',
                '--include=pid', '--exclude=*']
        for n in nodes:
            os.makedirs(n.dir, exist_ok=True)
        srcs = [self.dest(os.path.join(base, n.id)) for n in nodes]
        try:
            r = self.rsync(args + srcs + [os.path.dirname(nodes[0].dir) + '/'], timeout=timeout + 5, quiet=True)
            ok = r.returncode in (0, 23, 24)       # 23: a node without files there yet
        except subprocess.TimeoutExpired:
            ok = False
        return ok


def remote_status(net, machine, nodes, timeout=30):
    """node_status of NODES on MACHINE, from its agent; 'unreachable' ones if
    it does not answer."""
    t0 = time.time()
    try:
        res = Remote(net, machine).json(['_status'] + [n.id for n in nodes], timeout=timeout)
        out = {}
        for s in res:
            if isinstance(s.get('lines'), dict):
                s['lines'] = {int(k): v for k, v in s['lines'].items()}
            if isinstance(s.get('interfaces'), dict):
                s['interfaces'] = {int(k): v for k, v in s['interfaces'].items()}
            s['machine'] = machine
            out[s['id']] = s
        for n in nodes:
            if n.id not in out:
                out[n.id] = unreachable(n, machine, 'the agent did not judge it')
        return out, None
    except Unreachable as e:
        return {n.id: unreachable(n, machine, str(e)) for n in nodes}, str(e)


def unreachable(n, machine, why):
    r = {'id': n.id, 'name': n.name, 'kind': n.kind, 'config': n.cfgstate, 'state': 'unreachable',
         'net': None, 'pid': None, 'evidence': ['machine %s unreachable: %s' % (machine, why)], 'since': None,
         'machine': machine}
    if n.kind == 'host':
        r['address'] = {'imp': n.imp, 'host': n.index, 'number': n.number, 'octal': n.octal}
    return r


# ---------------------------------------------------------------------------
# The agent: the remote end of Remote.run.

class Tolerant:
    """stdout of an action run by the agent: also into run/agent.log, and a
    closed connection does not stop the action (SIGHUP is ignored too)."""

    def __init__(self, out, log):
        self.out, self.log, self.broken = out, open(log, 'a', buffering=1), False

    def write(self, s):
        self.log.write(s)
        if not self.broken:
            try:
                self.out.write(s)
                self.out.flush()
            except (BrokenPipeError, OSError):
                self.broken = True
        return len(s)

    def flush(self):
        pass


def action_mode():
    log = os.environ.get('ARPA_AGENT_ACTION')
    if not log:
        return
    import signal
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    sys.stdout = Tolerant(sys.stdout, log)
    sys.stderr = sys.stdout
    sys.stdout.log.write('---- %s arpa %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), ' '.join(sys.argv[1:])))

def agent(arg):
    try:
        r = json.loads(base64.b64decode(arg))
    except ValueError:
        Z.die('_agent: bad request')
    if r.get('v') != 1:
        Z.die('_agent: request version %r: deploy this arpa again (arpa deploy)' % r.get('v'))
    run = os.path.expanduser(r['runtime'])
    netdir = os.path.join(run, 'net')
    os.makedirs(netdir, exist_ok=True)
    paths = []
    for i, f in enumerate(r['files']):
        # each file where the control has it relative to the checkout (so
        # that relative paths in it mean the same), else under run/net
        if f.get('rel'):
            p = os.path.join(Z.REPO, f['rel'])
        else:
            p = os.path.join(netdir, 'abs', f['path'].lstrip('/'))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if not os.path.exists(p) or open(p, encoding='utf-8').read() != f['text']:
            with open(p + '.tmp', 'w', encoding='utf-8') as fh:
                fh.write(f['text'])
            os.replace(p + '.tmp', p)
        if not f.get('segment'):
            paths.append(p)
    # this machine's own overlay (arpa deploy writes it): paths of this
    # machine only, nothing about the topology
    own = os.path.join(netdir, 'machine.json')
    if os.path.exists(own):
        try:
            d = json.load(open(own))
        except ValueError as e:
            Z.die('%s: %s' % (own, e))
        bad = [k for k in d if k not in ('sources', 'settings', 'note')]
        if bad:
            Z.die('%s may only hold "sources" and "settings" (has %s)' % (own, ', '.join(bad)))
        paths.append(own)
    env = dict(os.environ, ARPA_MACHINE=r['machine'], ARPA_NETWORK=':'.join(paths), ARPA_RUN=run)
    if r.get('view_in') is not None:
        # the control's learned descriptions (its bridges'), not this machine's own
        vd = os.path.join(netdir, 'view-in')
        os.makedirs(vd, exist_ok=True)
        for fn in os.listdir(vd):
            if fn not in r['view_in']:
                os.unlink(os.path.join(vd, fn))
        for fn, text in r['view_in'].items():
            if '/' in fn or fn.startswith('.'):
                continue
            with open(os.path.join(vd, fn + '.tmp'), 'w', encoding='utf-8') as fh:
                fh.write(text)
            os.replace(os.path.join(vd, fn + '.tmp'), os.path.join(vd, fn))
        env['ARPA_VIEW_IN'] = vd
    env.pop('ARPA_PORTOFFSET', None)
    if r['argv'] and r['argv'][0] in ('up', 'down', 'install', 'hosts', 'build', 'images'):
        # an action goes on to its end when the ssh connection breaks
        env['ARPA_AGENT_ACTION'] = os.path.join(run, 'agent.log')
    if r.get('portoffset') is not None:
        env['ARPA_PORTOFFSET'] = str(r['portoffset'])
    os.execve(sys.executable, [sys.executable, Z.ARPA] + r['argv'], env)
