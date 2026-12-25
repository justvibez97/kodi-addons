# -*- coding: utf-8 -*-
"""Pre-buffered playback through a long pause, dead connections and lost internet.

python -I test_outage.py WORKDIR VIDEO [scenario]

VIDEO: any file of 500 MB or more. Without a scenario, all run at the same
time in their own processes (about a minute). A Kodi-like player reads from
the add-on's local server; the cloud mock sits behind a proxy that can fail.
"""
import os
import shutil
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader')
SCENARIOS = ('deadidle', 'outage', 'longoutage', 'restart', 'slowline', 'guard', 'netcheck', 'resume', 'beginning',
             'leftover')

if len(sys.argv) < 4:
    procs = [(s, subprocess.Popen([sys.executable, '-I', os.path.abspath(__file__), sys.argv[1], sys.argv[2], s],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)) for s in SCENARIOS]
    bad = 0
    for s, p in procs:
        out = p.communicate()[0].decode('utf-8', 'replace')
        print('== %s' % s)
        print('\n'.join(l for l in out.splitlines() if 'kodi log' not in l or p.returncode), flush=True)
        bad += bool(p.returncode)
    print('\n%s' % ('ALL OK' if not bad else '%d SCENARIOS FAILED' % bad))
    sys.exit(bad)

WORK, VIDEO, SCEN = os.path.join(os.path.abspath(sys.argv[1]), sys.argv[3]), os.path.abspath(sys.argv[2]), sys.argv[3]
PORT = 53200 + 4 * SCENARIOS.index(SCEN)
API, PROXY, LOCAL = PORT, PORT + 1, PORT + 2
shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(os.path.join(WORK, 'profile'))
os.makedirs(os.path.join(WORK, 'dl'))
os.environ['PMDL_TEST_PROFILE'] = os.path.join(WORK, 'profile')
os.environ['PMDL_API_BASE'] = 'http://127.0.0.1:%d/api/' % API
sys.path[:0] = [os.path.join(HERE, 'kodistub'), os.path.join(ADDON, 'resources', 'lib'), ADDON, HERE]
import xbmcaddon  # noqa: E402
xbmcaddon.SETTINGS.update(api_key='testkey', download_path=os.path.join(WORK, 'dl'), connections=8, buffer_mb=32,
                          stream_buffer_mb=256, server_port=LOCAL, subtitles='false', play_when_safe='true')
import xbmc  # noqa: E402
from pmdl import client, common, engine, netcheck  # noqa: E402
from pmdl.manager import Manager  # noqa: E402
from pmdl.server import LocalServer  # noqa: E402
from kodi_player import KodiPlayer  # noqa: E402
from netfault import FaultProxy  # noqa: E402
import service  # noqa: E402

MB = engine.MB
RATE = 10 * MB          # the video plays 10 MB a second
FAILS = []


def check(cond, what):
    print('  %s %s' % ('ok  ' if cond else 'FAIL', what), flush=True)
    if not cond:
        FAILS.append(what)


class Rig(object):
    """Mock cloud + fault proxy + add-on service parts + player, wired together like in Kodi."""

    def __init__(self, guard=False):
        self.mock = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_premiumize.py'), VIDEO,
                                      str(API), '4'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        self.proxy = FaultProxy(PROXY, API)
        self.ctl('linkport=%d' % PROXY)
        self.size = os.path.getsize(VIDEO)
        self.name = 'Test.Movie.2026.720p.avi'
        self.player = None
        self.guard = service.Guard() if guard else None
        self.notices = []
        common.notify = lambda msg, title='', ms=0: self.notices.append((time.time(), title, msg))
        xbmc.getCondVisibility = lambda c: bool(self.player and self.player.paused) if c == 'Player.Paused' else False
        self.pauses = 0
        self.problem = None
        self.start()

    def ctl(self, q):
        urllib.request.urlopen('http://127.0.0.1:%d/ctl?%s' % (API, q)).read()

    def start(self):
        self.mgr = Manager()
        self.srv = LocalServer(self.mgr, 'tok', LOCAL)
        common.HOME.setProperty(common.PROP_PORT, str(self.srv.port))
        common.HOME.setProperty(common.PROP_TOKEN, 'tok')

    def open(self, prefill=True):
        r = client.cmd('buffer_start', id='v1', name=self.name, size=self.size, prefill=prefill)
        self.url = client.buffer_url(r['sid'], self.name)
        self.sess = self.mgr.buffer_session(r['sid'])

    def fill(self):
        t0 = time.time()
        while not self.sess.full() and time.time() - t0 < 40:
            time.sleep(0.1)
        check(self.sess.full(), 'pre-buffer full: %d MB' % (self.sess.filled()[0] // MB))

    def play(self, start=0):
        if self.player:
            self.player.stop = True
            time.sleep(0.3)
        self.player = KodiPlayer(self.url, self.size, RATE, start=start)

    # what service.Guard asks Kodi's player
    def getTime(self):
        return self.player.play_pos / RATE

    def pause(self):
        self.player.paused = not self.player.paused
        self.pauses += 1

    def run(self, seconds, until=None):
        t0 = time.time()
        while time.time() - t0 < seconds:
            playing = '' if self.player.ended else self.url
            self.mgr.buffer_tick(playing, self.getTime(), self.size / RATE)
            if self.guard:
                self.guard.check(self.mgr, self, playing, self.problem)
            if until and until():
                break
            time.sleep(0.25)
        return time.time() - t0

    def stalled(self, since=0):
        return sum(s for t, s in self.player.stalls if t >= since and s > 0.1)

    def close(self):
        if self.player:
            self.player.stop = True
        self.srv.stop()
        self.mgr.shutdown()
        self.mock.kill()


rig = None
try:
    if SCEN == 'netcheck':
        proxy = FaultProxy(PROXY, API)
        up, silent, closed = ('127.0.0.1', PROXY), ('10.255.255.1', 9), ('127.0.0.1', PORT + 3)
        t = 1.5
        check(netcheck.reaches(*up, timeout=t) and netcheck.reaches(*closed, timeout=5) and
              not netcheck.reaches(*silent, timeout=t), 'a refused connection counts as an answer, silence does not')
        check(netcheck.check('127.0.0.1', 'localhost', [up, silent], timeout=t) == netcheck.SERVICE,
              'internet and names work: the service is to blame')
        check(netcheck.check('127.0.0.1', 'no-such-host.invalid', [up], timeout=t) == netcheck.NO_DNS, 'names fail')
        check(netcheck.check('127.0.0.1', 'localhost', [silent], [PROXY], timeout=t) == netcheck.NO_INTERNET,
              'router answers, internet does not')
        check(netcheck.check('10.255.255.1', 'localhost', [silent], [9], timeout=t) == netcheck.NO_WIFI,
              'router does not answer')
        check(netcheck.check('', 'localhost', [silent], timeout=t) == netcheck.OFFLINE,
              'router unknown: does not claim it answers')
        labels = {'Network.GatewayAddress': 'Busy', 'Network.IPAddress': 'Busy'}
        xbmc.getInfoLabel = lambda name: labels.get(name, '')
        a = service.Addresses()
        a.tick()
        first = a.router
        labels.update({'Network.GatewayAddress': '192.0.2.1', 'Network.IPAddress': '192.0.2.7'})
        a.next = 0
        a.tick()
        labels.update({'Network.GatewayAddress': '', 'Network.IPAddress': ''})
        a.next = 0
        a.tick()
        check(first == '' and a.get() == ('192.0.2.1', 'none now, was 192.0.2.7'),
              'Kodi\'s "Busy" is not taken for an address; the router is remembered after the Wi-Fi is lost')
        log = []
        w = netcheck.Watch(lambda: ('192.0.2.1', '192.0.2.7'), log.append, lambda g, n: netcheck.NO_INTERNET)
        t0 = time.time() - 30
        w.tick(True, 'x', t0)
        w.tick(True, 'x', t0 + 5)
        check(w.text is None and not log, 'no check in the first seconds of silence')
        w.tick(True, 'x', t0 + 7)
        time.sleep(0.3)
        w.tick(True, 'x', t0 + 8)
        check(w.text == netcheck.TEXT[netcheck.NO_INTERNET] and len(log) == 1, 'then one check: %s' % log)
        w.tick(False, None, t0 + 20)
        check(w.text is None and 'data again after 20 s' in log[-1], 'data again: %s' % log[-1])
    else:
        rig = Rig(guard=SCEN in ('slowline', 'guard'))
        rig.open(prefill=SCEN != 'guard')
        if SCEN != 'guard':
            rig.fill()
        rig.play()
        rig.run(3)
        p, px = rig.player, rig.proxy

    if SCEN in ('resume', 'beginning'):
        # Seen on the Shield 2026-12-25: 3.3 GB kept, but resuming stuttered for 51 s. Kodi keeps a
        # big cache of its own, so it stops far behind where the add-on had read to, and resuming
        # asks for a place just before the oldest data kept.
        p.bitrate = 30.0 * MB               # hurry to a place far from the start of the file
        rig.run(25, lambda: rig.sess.window()[0] > 190 * MB)
        p.stop = True
        time.sleep(0.5)
        rig.sess.played(p.play_pos / RATE, rig.size / RATE)
        rig.sess.keep()
        rig.player = None
        t0 = time.time()
        while not rig.sess.full() and time.time() - t0 < 20:
            time.sleep(0.1)
        rig.sess.park(True)
        first = min(s[0] + max(0, rig.sess.ring.total - rig.sess.ring.capacity - s[1])
                    for s in rig.sess.ring.stretches)
        rig.ctl('rate=8')
        import inspect
        extra = {'resume': SCEN == 'resume'} if 'resume' in inspect.signature(rig.mgr.buffer_start).parameters else {}
        client.cmd('buffer_start', id='v1', name=rig.name, size=rig.size, **extra)
        anchors = rig.sess.anchors
        if SCEN == 'resume':
            # Kodi opens the file (reading ahead into its cache), then jumps to the resume point.
            px.delay = 2.5
            head = KodiPlayer(rig.url, rig.size, 1, cache=24 * MB)
            t0 = time.time()
            while head.read_pos < 20 * MB and time.time() - t0 < 8:
                time.sleep(0.02)
            head.stop = True
            rig.ctl('rate=2')               # 8 x 2 MB/s: enough for the video, one connection is not
            rig.play(first - 2 * MB)
        else:
            rig.ctl('rate=2')
            rig.play(0)
        rig.run(25)
        gone = [round(s, 1) for _t, s in rig.player.stalls if s > 0.1]
        check(not rig.player.ended and sum(gone[1:]) < 0.5 and (not gone or gone[0] < 6),
              '%s: %d MB played in 25 s, stood still %s' % (
                  'resumed 2 MB before the kept data' if SCEN == 'resume' else 'played from the beginning instead',
                  (rig.player.play_pos - (first - 2 * MB if SCEN == 'resume' else 0)) // MB, gone or 'never'))
        check(rig.sess.anchors - anchors <= 2, 'read-ahead moved %d time(s)' % (rig.sess.anchors - anchors))

    elif SCEN == 'leftover':
        # Seen on the Shield 2026-12-25 15:52: after a seek the old request was still being read, and the
        # two moved the read-ahead back and forth.
        rig.ctl('rate=3')
        old = KodiPlayer(rig.url, rig.size, 60 * MB, cache=200 * MB, start=330 * MB)
        time.sleep(1.5)
        rig.play(100 * MB if rig.sess.window()[0] > 100 * MB else 430 * MB)
        anchors = rig.sess.anchors
        rig.run(8)
        moved = rig.sess.anchors - anchors
        old.stop = True
        rig.run(4)
        low, high = rig.sess.window()
        # Up to two moves of its own: on from the data it plays, then past what the old request had read.
        check(moved <= 2 and low <= rig.player.read_pos <= high + 32 * MB or
              moved <= 2 and rig.sess.buffered_to(rig.player.read_pos) - rig.player.read_pos > 20 * MB,
              'a request left over from before a seek does not pull the read-ahead back (moved %d time(s))' % moved)
        check(not rig.player.ended and rig.stalled() < 4, 'plays on after the seek (stood still %.1f s)' % rig.stalled())

    elif SCEN == 'deadidle':
        engine.REUSE_IDLE = 5.0
        p.paused = True
        rig.run(12)
        px.kill_idle()                      # the router forgot the idle connections
        before = px.passed
        p.paused = False
        resumed = time.time()
        took = rig.run(40, lambda: px.passed > before)
        check(took < 3, 'paused, idle connections dead: first new data %.1f s after resuming' % took)
        rig.run(8)
        check(not p.ended and rig.stalled(resumed) == 0, 'plays on without a stall (%.1f s)' % rig.stalled(resumed))

    elif SCEN in ('outage', 'longoutage'):
        if SCEN == 'longoutage':            # long enough for the read-ahead itself to give up and start over
            init = engine.Downloader.__init__
            engine.Downloader.__init__ = lambda self, *a, **k: init(self, *a, **dict(k, stall_timeout=15))
        px.outage = True
        out = 40 if SCEN == 'outage' else 55
        rig.run(out)
        dry = rig.stalled()
        check(not p.ended and dry > 5, 'internet gone for %d s, buffer empty for %.0f s: playback waits (%s)' % (
            out, dry, p.ended or 'not ended'))
        px.outage = False
        at = p.play_pos
        took = rig.run(40, lambda: p.play_pos > at + 5 * MB)
        check(not p.ended and took < 25, 'internet back: plays again by itself after %.1f s' % took)
        stalls = len(p.stalls)
        rig.run(6)
        check(not p.ended and len(p.stalls) == stalls, 'and keeps playing (%d connections opened in all)' % px.accepted)

    elif SCEN == 'restart':
        # Kodi restarted with a kept buffer, and the internet is down when it is played.
        p.stop = True
        time.sleep(0.5)
        rig.srv.stop()
        rig.mgr.shutdown()
        rig.start()
        import pmdl.sources as sources
        real = sources.resolve

        def slow_resolve(*a, **k):
            if px.outage:
                time.sleep(12)
                raise engine.DownloadError('no internet')
            return real(*a, **k)
        sources.resolve = slow_resolve
        px.outage = True
        rig.open(prefill=False)
        check(rig.sess.restored, 'the buffer is still there after a restart')
        rig.play(rig.sess.position())       # Kodi resumes where it was
        rig.run(14)
        check(not rig.player.ended and rig.stalled() < 1, 'no internet: plays from the buffer at once (%d MB, stalled %.1f s)'
              % (rig.player.play_pos // MB, rig.stalled()))
        px.outage = False
        rig.run(20, lambda: rig.sess.running())
        rig.run(16)
        check(not rig.player.ended and rig.player.play_pos > 280 * MB,
              'internet back: plays on past the buffer (%d MB)' % (rig.player.play_pos // MB))

    elif SCEN == 'slowline':
        rig.ctl('rate=0.4')                 # 8 x 0.4 = 3.2 MB/s for a 10 MB/s video
        rig.run(75, lambda: rig.pauses and p.paused)
        ahead = rig.sess.progress()[1]
        check(p.paused and rig.pauses == 1 and rig.stalled() == 0 and ahead > 30 * MB,
              'line too slow: paused once with %d MB (%.0f s) in hand, no stutter: %s' % (
                  ahead // MB, ahead / RATE, rig.notices[-1:] and rig.notices[-1][1:]))
        rig.ctl('rate=4')
        took = rig.run(40, lambda: not p.paused)
        ahead = rig.sess.progress()[1]
        check(not p.paused and rig.pauses == 2, 'plays on by itself after %.0f s with %d MB buffered' % (took, ahead // MB))
        rig.run(4)
        check(not p.ended and rig.stalled() == 0 and rig.pauses == 2, 'no stall, no second pause')

    elif SCEN == 'guard':
        rig.run(3)
        check(rig.pauses == 0 and not p.ended, 'a normal start without pre-buffer is not paused (%.1f s to first picture)'
              % rig.stalled())
        rig.play(150 * MB)                  # a seek: Kodi asks again elsewhere
        rig.run(5)
        check(rig.pauses == 0 and not rig.player.ended, 'a seek is not paused either')
        rig.problem = 'The router answers, but the internet doesn\'t.'
        px.outage = True
        rig.run(30, lambda: rig.pauses)
        check(rig.pauses == 1 and rig.player.paused and rig.notices and rig.notices[-1][2] == rig.problem,
              'internet gone: paused before the buffer is empty, and says why: %s' % (rig.notices[-1:],))
        rig.run(14)
        check(rig.pauses == 1 and not rig.player.ended, 'stays paused while nothing arrives')
        px.outage, rig.problem = False, None
        took = rig.run(40, lambda: not rig.player.paused)
        rig.run(3)
        check(not rig.player.paused and not rig.player.ended and rig.stalled(time.time() - 10) == 0,
              'internet back: plays on by itself after %.1f s' % took)
finally:
    if rig:
        rig.close()
sys.exit(1 if FAILS else 0)
