"""webshot: drive headless Chromium over --remote-debugging-pipe (standard
library only) to look at arpa web: screenshots after the page has really
loaded its data, JavaScript evaluated in the page, console messages and
exceptions collected.

    python3 tests/webshot.py URL OUT.png [--size 1600x1000] [--wait 6]
            [--js 'expression' ...] [--keys 'text\\r' ...] [--after 2]
            [--wheel X,Y,DY] [--drag X0,Y0,X1,Y1] [--dblclick X,Y] [--click X,Y]
            [--drag-node ID,DX,DY] [--drag-split NAME,DX,DY] [--shift]
            [--pinch X,Y,SCALE] [--focus-graph] [--contrast] [--no-contrast]
            [--storage-clear]

The steps (--js, --keys and the input events) run in order, with --after
seconds after each and before the shot.  The input events are real ones,
sent through the debugging protocol (Input.dispatchMouseEvent: the page
sees pointer, mouse, wheel and click events as from a user): --drag-node
and --drag-split only look up where the node or the panel handle is on the
screen, then drag it with the mouse.  --shift holds SHIFT during the next
drag.  --pinch is a two-finger touch gesture (Input.synthesizePinchGesture).

The contrast check (on by default, off with --no-contrast) looks at every
text on the page at the end: an SVG text's computed fill, an HTML text's
computed colour, each against the background it is drawn on (the nearest
ancestor with one); a text whose contrast ratio is below 2.5:1 (black on
the dark background is about 1.1:1, the dimmest grey we use about 3:1) is
reported and makes the run fail.  The terminal's own SGR colours are left
out (they are what the program wrote).

Prints the console errors it saw and exits 1 when there were any (or a
contrast failure).  Also usable as a module (Browser).
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time


class Browser:
    def __init__(self, width=1600, height=1000, profile=None):
        self.profile = profile or tempfile.mkdtemp(prefix='webshot-', dir=os.environ.get('WEBSHOT_TMP'))
        self.own_profile = profile is None
        r_out, w_out = os.pipe()      # chromium -> us   (its fd 4)
        r_in, w_in = os.pipe()        # us -> chromium   (its fd 3)
        # out of the way of 3 and 4, so that the shell's redirections cannot clash
        import fcntl
        hi = [fcntl.fcntl(fd, fcntl.F_DUPFD, 20) for fd in (r_in, w_out)]
        os.close(r_in)
        os.close(w_out)
        r_in, w_out = hi
        exe = shutil.which('chromium') or shutil.which('chromium-browser') or shutil.which('google-chrome')
        if not exe:
            raise RuntimeError('no chromium')
        # the pipe must be the browser's fds 3 (in) and 4 (out): a small exec wrapper sets that up
        argv = [exe, '--headless=new', '--no-sandbox', '--disable-gpu', '--hide-scrollbars',
                '--remote-debugging-pipe', '--user-data-dir=' + self.profile, '--no-first-run',
                '--window-size=%d,%d' % (width, height), 'about:blank']
        self.proc = subprocess.Popen(
            [sys.executable, '-c', 'import os, sys; a, b = int(sys.argv[1]), int(sys.argv[2]); '
             'os.dup2(a, 3); os.dup2(b, 4); os.close(a); os.close(b); os.execvp(sys.argv[3], sys.argv[3:])',
             str(r_in), str(w_out)] + argv,
            pass_fds=(r_in, w_out), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(r_in)
        os.close(w_out)
        self.wf = os.fdopen(w_in, 'wb', buffering=0)
        self.rf = os.fdopen(r_out, 'rb', buffering=0)
        self.n = 0
        self.lock = threading.Lock()
        self.replies = {}
        self.events = []
        self.cond = threading.Condition()
        threading.Thread(target=self._reader, daemon=True).start()
        self.width, self.height = width, height
        self.session = None

    def _reader(self):
        buf = b''
        while True:
            b = self.rf.read(65536)
            if not b:
                with self.cond:
                    self.cond.notify_all()
                return
            buf += b
            while b'\0' in buf:
                msg, buf = buf.split(b'\0', 1)
                m = json.loads(msg)
                with self.cond:
                    if 'id' in m:
                        self.replies[m['id']] = m
                    else:
                        self.events.append(m)
                    self.cond.notify_all()

    def send(self, method, params=None, session=True, timeout=60):
        with self.lock:
            self.n += 1
            i = self.n
        m = {'id': i, 'method': method, 'params': params or {}}
        if session and self.session:
            m['sessionId'] = self.session
        self.wf.write(json.dumps(m).encode() + b'\0')
        end = time.time() + timeout
        with self.cond:
            while i not in self.replies:
                if time.time() > end or self.proc.poll() is not None:
                    raise RuntimeError('no reply to %s' % method)
                self.cond.wait(0.5)
            r = self.replies.pop(i)
        if 'error' in r:
            raise RuntimeError('%s: %s' % (method, r['error']))
        return r.get('result', {})

    def open(self, url):
        t = self.send('Target.createTarget', {'url': 'about:blank'}, session=False)
        a = self.send('Target.attachToTarget', {'targetId': t['targetId'], 'flatten': True}, session=False)
        self.session = a['sessionId']
        self.send('Page.enable')
        self.send('Runtime.enable')
        self.send('Log.enable')
        self.send('Emulation.setDeviceMetricsOverride', {'width': self.width, 'height': self.height,
                                                          'deviceScaleFactor': 1, 'mobile': False})
        self.send('Page.navigate', {'url': url})

    def eval(self, expr, timeout=60):
        r = self.send('Runtime.evaluate', {'expression': expr, 'awaitPromise': True, 'returnByValue': True},
                      timeout=timeout)
        if 'exceptionDetails' in r:
            raise RuntimeError('page: %s' % json.dumps(r['exceptionDetails'])[:500])
        return r.get('result', {}).get('value')

    def keys(self, text, delay=0.05):
        """Type TEXT as key presses into the focused element (\r = RETURN,
        \x1b = ESC, other control characters as control-letter)."""
        special = {'\r': ('Enter', 13), '\x1b': ('Escape', 27), '\t': ('Tab', 9), '\x7f': ('Backspace', 8)}
        for ch in text:
            if ch in special:
                k, code = special[ch]
                ev = {'key': k, 'code': k, 'windowsVirtualKeyCode': code}
                if ch == '\r':
                    ev['text'] = '\r'          # so that RETURN also submits a form
            elif ord(ch) < 32:
                k = chr(ord(ch) + 96)
                ev = {'key': k, 'code': 'Key' + k.upper(), 'windowsVirtualKeyCode': ord(k.upper()), 'modifiers': 2}
            else:
                ev = {'key': ch, 'text': ch}
            self.send('Input.dispatchKeyEvent', dict(ev, type='keyDown'))
            self.send('Input.dispatchKeyEvent', dict(ev, type='keyUp'))
            time.sleep(delay)

    # -- real input events
    def mouse(self, typ, x, y, button='left', buttons=0, count=1, modifiers=0, **kw):
        ev = {'type': typ, 'x': x, 'y': y, 'button': button, 'buttons': buttons, 'clickCount': count,
              'modifiers': modifiers, 'pointerType': 'mouse'}
        ev.update(kw)
        self.send('Input.dispatchMouseEvent', ev)

    def drag(self, x0, y0, x1, y1, steps=12, shift=False):
        m = 8 if shift else 0
        self.mouse('mouseMoved', x0, y0, button='none', modifiers=m)
        self.mouse('mousePressed', x0, y0, buttons=1, modifiers=m)
        for i in range(1, steps + 1):
            self.mouse('mouseMoved', x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps, buttons=1, modifiers=m)
            time.sleep(0.02)
        self.mouse('mouseReleased', x1, y1, buttons=0, modifiers=m)

    def click(self, x, y, count=1):
        self.mouse('mouseMoved', x, y, button='none')
        for c in range(1, count + 1):
            self.mouse('mousePressed', x, y, buttons=1, count=c)
            self.mouse('mouseReleased', x, y, buttons=0, count=c)

    def wheel(self, x, y, dy, dx=0):
        self.mouse('mouseMoved', x, y, button='none')
        self.mouse('mouseWheel', x, y, button='none', deltaX=dx, deltaY=dy)

    def pinch(self, x, y, scale):
        self.send('Input.synthesizePinchGesture', {'x': x, 'y': y, 'scaleFactor': scale,
                                                   'gestureSourceType': 'touch'}, timeout=30)

    def centre(self, selector):
        """Where SELECTOR's element is on the screen (its centre), or None."""
        return self.eval("(() => { const e = document.querySelector(%s); if (!e) return null; "
                         "const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()"
                         % json.dumps(selector))

    CONTRAST_JS = r"""(() => {
      const parse = (c) => {
        const m = /rgba?\(([^)]+)\)/.exec(c || '');
        if (!m) return null;
        const v = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number);
        return { r: v[0], g: v[1], b: v[2], a: v.length > 3 ? v[3] : 1 };
      };
      const lum = (c) => {
        const f = (x) => { x /= 255; return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); };
        return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
      };
      const ratio = (a, b) => { const la = lum(a), lb = lum(b); return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05); };
      const bgOf = (el) => {
        for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
          if (e instanceof SVGElement && !(e instanceof SVGSVGElement)) continue;
          const c = parse(getComputedStyle(e).backgroundColor);
          if (c && c.a > 0.5) return c;
        }
        return parse(getComputedStyle(document.body).backgroundColor) || { r: 0, g: 0, b: 0, a: 1 };
      };
      const shown = (el) => {
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) return false;
        for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
          const cs = getComputedStyle(e);
          if (cs.display === 'none' || cs.visibility === 'hidden' || +cs.opacity === 0) return false;
        }
        return true;
      };
      const name = (el) => (el.id ? '#' + el.id : el.tagName.toLowerCase())
        + (el.getAttribute('class') ? '.' + el.getAttribute('class').trim().split(/\s+/).join('.') : '');
      const path = (el) => { const p = []; for (let e = el; e && e.nodeType === 1 && p.length < 4; e = e.parentElement) p.unshift(name(e)); return p.join(' > '); };
      const bad = [];
      let n = 0;
      let worst = 99;
      const look = (el, colour) => {
        if (!shown(el)) return;
        const c = parse(colour);
        if (!c || c.a === 0) return;
        n++;
        const q = ratio(c, bgOf(el));
        worst = Math.min(worst, q);
        if (q < %(min)s) bad.push({ el: path(el), text: (el.textContent || '').trim().slice(0, 40), colour, ratio: Math.round(q * 100) / 100 });
      };
      document.querySelectorAll('svg text').forEach((t) => look(t, getComputedStyle(t).fill));
      document.querySelectorAll('body *').forEach((el) => {
        if (el instanceof SVGElement || el.closest('#term-pre') || el.closest('option')) return;
        const own = [...el.childNodes].some((x) => x.nodeType === 3 && x.textContent.trim());
        if (own) look(el, getComputedStyle(el).color);
      });
      return { checked: n, worst: Math.round(worst * 100) / 100, bad };
    })()"""

    def contrast(self, minimum=2.5):
        return self.eval(self.CONTRAST_JS % {'min': minimum})

    def shot(self, path):
        r = self.send('Page.captureScreenshot', {'format': 'png'})
        with open(path, 'wb') as f:
            f.write(base64.b64decode(r['data']))

    def errors(self):
        out = []
        with self.cond:
            ev = list(self.events)
        for e in ev:
            if e.get('method') == 'Runtime.exceptionThrown':
                d = e['params']['exceptionDetails']
                out.append('exception: %s %s' % (d.get('text'), (d.get('exception') or {}).get('description', '')))
            elif e.get('method') == 'Runtime.consoleAPICalled' and e['params']['type'] in ('error', 'assert'):
                out.append('console.%s: %s' % (e['params']['type'], ' '.join(
                    str(a.get('value', a.get('description', ''))) for a in e['params']['args'])))
            elif e.get('method') == 'Log.entryAdded' and e['params']['entry']['level'] == 'error':
                en = e['params']['entry']
                out.append('log: %s %s' % (en.get('text'), en.get('url', '')))
        return out

    def close(self):
        try:
            self.send('Browser.close', session=False, timeout=5)
        except Exception:
            pass
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(10)
        if self.own_profile:
            shutil.rmtree(self.profile, ignore_errors=True)


def nums(a):
    return [float(x) for x in a.split(',')]


def main(argv):
    args = list(argv)
    size, wait, after, js = '1600x1000', 6.0, 2.0, []
    check, clear = True, False
    pos = []
    it = iter(args)
    for a in it:
        if a == '--size':
            size = next(it)
        elif a == '--wait':
            wait = float(next(it))
        elif a == '--after':
            after = float(next(it))
        elif a == '--js':
            js.append(next(it))
        elif a == '--keys':
            js.append(('keys', next(it).encode('latin-1').decode('unicode_escape')))
        elif a in ('--wheel', '--drag', '--dblclick', '--click', '--pinch', '--drag-node', '--drag-split'):
            js.append((a[2:], next(it)))
        elif a in ('--shift', '--focus-graph'):
            js.append((a[2:], None))
        elif a == '--contrast':
            check = True
        elif a == '--no-contrast':
            check = False
        elif a == '--storage-clear':
            clear = True
        else:
            pos.append(a)
    url, out = pos
    w, h = map(int, size.split('x'))
    b = Browser(w, h)
    bad = []
    shift = False
    try:
        b.open(url)
        if clear:
            time.sleep(1)
            b.eval('localStorage.clear(), location.reload()')
        time.sleep(wait)
        for e in js:
            if isinstance(e, tuple):
                k, v = e
                if k == 'keys':
                    b.keys(v)
                elif k == 'wheel':
                    x, y, dy = nums(v)
                    b.wheel(x, y, dy)
                elif k == 'drag':
                    b.drag(*nums(v), shift=shift)
                    shift = False
                elif k == 'click':
                    b.click(*nums(v))
                elif k == 'dblclick':
                    b.click(*nums(v), count=2)
                elif k == 'pinch':
                    x, y, sc = nums(v)
                    b.pinch(x, y, sc)
                elif k == 'shift':
                    shift = True
                elif k == 'focus-graph':
                    b.eval("document.getElementById('graph-wrap').focus()")
                elif k in ('drag-node', 'drag-split'):
                    name, dx, dy = v.split(',')
                    sel = ('#graph [data-id="%s"] .box, #graph [data-id="%s"] .imp-sq' % (name, name)
                           if k == 'drag-node' else '[data-split="%s"]' % name)
                    c = b.centre(sel)
                    if c is None:
                        raise RuntimeError('%s: nothing at %s' % (k, sel))
                    b.drag(c[0], c[1], c[0] + float(dx), c[1] + float(dy), shift=shift)
                    shift = False
                    print('%s %s: from %d,%d by %s,%s' % (k, name, c[0], c[1], dx, dy))
                time.sleep(after)
                continue
            v = b.eval(e)
            if v is not None:
                print('js: %s' % json.dumps(v)[:300])
            time.sleep(after)
        b.shot(out)
        if check:
            c = b.contrast()
            bad = c['bad']
            print('contrast: %d texts checked, lowest ratio %s, %d below 2.5' % (c['checked'], c['worst'], len(bad)))
            for x in bad[:40]:
                print('  LOW CONTRAST %(ratio)s: %(el)s "%(text)s" %(colour)s' % x)
        errs = b.errors()
    finally:
        b.close()
    for e in errs:
        print(e)
    print('%s: %d console error(s)' % (out, len(errs)))
    return 1 if errs or bad else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
