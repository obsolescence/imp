"""The Linux cage: this computer as an ARPANET host, with Lars Brinkhoff's
linux-ncp (github.com/larsbrinkhoff/linux-ncp + patches/linux-ncp.patch: the
TENEX fixes, an FTP client, a mail server; wip/linux-ncp README).  The node's
window runs ncpd and ncp-mailsrv (run.sh); `arpa telnet HOST` and `arpa ftp
HOST` run ncp-telnet and ncp-ftp against its socket (nodes/linux/ncp.sock)."""
import json
import os
import re
import subprocess

from arpazoo import CageBase, readtext, fsize


class Cage(CageBase):
    sources = ('linux-ncp',)
    simulator = False           # the window runs ncpd: no sim> prompt (control-\ would be SIGQUIT)

    def tree(self):
        return os.path.join(self.net.ext, 'linux-ncp')

    def build(self, verbose=False):
        ok = True
        for d in ('src', 'apps'):
            r = subprocess.run(['make', '-C', d], cwd=self.tree(), capture_output=True, text=True)
            ok = ok and r.returncode == 0
        return ok and self.installed(None)

    def deploy_files(self):
        # (ncp-ping for arpa ping, when built)
        return [os.path.join(self.tree(), p) for p in ('src/ncpd', 'apps/ncp-telnet', 'apps/ncp-ftp', 'apps/ncp-mailsrv')] + \
            [p for p in [os.path.join(self.tree(), 'apps', 'ncp-ping')] if os.path.exists(p)]

    def installed(self, node):
        return all(os.access(os.path.join(self.tree(), p), os.X_OK)
                   for p in ('src/ncpd', 'apps/ncp-telnet', 'apps/ncp-ftp', 'apps/ncp-mailsrv'))

    def install(self, node):
        return self.build()

    def env(self, node):
        e = super().env(node)
        e['LINUXNCP'] = self.tree()
        # arpatest: a host marked "old_telnet" serves the 1972 protocol too (run.sh)
        if node.get('old_telnet'):
            e['ARPA_OLDTELNET'] = '1'
        return e

    def command(self, node):
        # where this run of ncpd starts in its (appended) log
        open(os.path.join(node.dir, 'ncpd.start'), 'w').write('%d\n' % fsize(os.path.join(node.dir, 'ncpd.log')))
        return 'exec %s' % os.path.join(self.path, 'run.sh')

    def start_offset(self, node):
        try:
            return int(open(os.path.join(node.dir, 'ncpd.start')).read())
        except (OSError, ValueError):
            return 0

    def after_start(self, node, con):
        pass

    def socket(self, node):
        return os.path.join(node.dir, 'ncp.sock')

    def client(self, node, prog, target, opts):
        p = os.path.join(self.tree(), 'apps', prog)
        if prog == 'ncp-telnet':
            # a host that speaks only the old Telnet protocol (socket 1, the
            # 1972 TENEXes: "old_telnet": true) gets -o unless one was chosen
            if target.get('old_telnet') and not any(o in ('-o', '-n', '-b') for o in opts):
                opts = ['-o'] + list(opts)
            return [p] + opts + ['-c', str(target.number)]
        return [p] + opts + [str(target.number)]

    def stop(self, node, con):
        con.send(b'\003', 0)
        if con.wait(r'stopped', 10):
            return True, 'ncpd and mail server stopped'
        return False, 'no "stopped" after control-C'

    def status(self, node, con):
        # ncpd logs every message: scan only what is new since the last look
        # (nodes/linux/netstate.json), from the start of this run of ncpd
        log = os.path.join(node.dir, 'ncpd.log')
        sf = os.path.join(node.dir, 'netstate.json')
        pid = open(os.path.join(node.dir, 'pid')).read().split()[0]
        try:
            ns = json.load(open(sf))
        except (OSError, ValueError):
            ns = {}
        if ns.get('pid') != pid or ns.get('off', 0) > fsize(log):
            ns = {'pid': pid, 'off': ns.get('start', 0) if ns.get('pid') == pid else self.start_offset(node),
                  'start': self.start_offset(node), 'line': None}
        t = readtext(log, ns['off'])
        ns['off'] += len(t.encode('latin-1'))
        m = list(re.finditer(r'NCP: IMP going (up|down)\.', t))
        if m:
            ns['line'] = m[-1].group(0)
        json.dump(ns, open(sf, 'w'))
        ev = []
        if ns['line']:
            netst = 'on' if 'up' in ns['line'] else 'off'
            ev.append('ncpd.log: "%s"' % ns['line'])
        else:
            netst = 'off'
            ev.append('ncpd.log: no "IMP going up" yet')
        st = 'up' if os.path.exists(self.socket(node)) else 'starting'
        ev.append('socket %s' % ('there' if st == 'up' else 'missing'))
        return {'state': st, 'net': netst, 'evidence': ev}
