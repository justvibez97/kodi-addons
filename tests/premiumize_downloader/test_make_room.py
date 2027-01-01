# -*- coding: utf-8 -*-
"""Downloads step aside while the menus are in use, and only then.  python -I test_make_room.py WORKDIR"""
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader')
WORK = os.path.abspath(sys.argv[1])
os.makedirs(WORK, exist_ok=True)
os.environ.setdefault('PMDL_TEST_PROFILE', WORK)
sys.path[:0] = [os.path.join(HERE, 'kodistub'), ADDON, HERE]
import xbmc  # noqa: E402
import service  # noqa: E402
import test_slowanswer as T  # noqa: E402
from pmdl import engine, manager  # noqa: E402

BAD = []
MB = engine.MB


def check(name, ok, detail=''):
    print('%-4s %s  %s' % ('ok' if ok else 'FAIL', name, detail), flush=True)
    if not ok:
        BAD.append(name)


class FakeManager(object):
    runners = {'a': 1}
    asked = None

    def make_room(self, on):
        self.asked = on


setting, busy = {'make_room': True}, [False]
service.common.setting_bool = lambda key: setting[key]
xbmc.getCondVisibility = lambda cond: busy[0] and cond == service.Courtesy.BUSY
M = FakeManager()
C = service.Courtesy(M)


def asks(idle, loading=False, watching=False):
    xbmc.IDLE[0], busy[0] = idle, loading
    C.tick(watching)
    return M.asked


check('a button was just pressed: room', asks(0) is True and asks(7) is True)
check('no button for a while: full speed', asks(8) is False)
check('a menu is still loading: room', asks(40, loading=True) is True)
check('a spinner nobody waits for any more: full speed', asks(200, loading=True) is False)
check('a video plays: full speed', asks(0, loading=True, watching=True) is False)
M.runners = {}
check('nothing downloads: nothing to do', asks(0) is False)
M.runners = {'a': 1}
setting['make_room'] = False
check('switched off in the settings', asks(0) is False)

# The engine: the rate goes down and comes back, and no byte is lost.
T.S.wait, T.S.size = (0.05, 0.3), 64 * 1024 * MB
url, sink = T.serve(), T.CheckSink()
d = engine.Downloader(lambda refresh: url, sink, size=T.S.size, connections=12)
d._sink_wait = None
th = threading.Thread(target=d.run, daemon=True)
th.start()


def speed(seconds):
    a, t0 = d.received, time.time()
    time.sleep(seconds)
    return (d.received - a) / (time.time() - t0) / MB


time.sleep(6)
before = speed(5)
runner = type('R', (), {'dl': d})()
mgr = type('G', (), {'lock': threading.Lock(), 'runners': {'a': runner}})()
manager.Manager.make_room(mgr, True)
time.sleep(1)
during = speed(6)
st = d.stats()
manager.Manager.make_room(mgr, False)
back = time.time()
time.sleep(1)
after = speed(6)
check('slower at once', 3.5 <= during <= 6, '%.1f MB/s, then %.1f' % (before, during))
check('the viewer is told why, and no wrong time left', st['note'] == 'Slower while you use the menus' and st['eta'] is None, st['note'])
check('full speed again within a second or so', after >= before * 0.85, '%.1f MB/s' % after)
check('no limit left behind', d.max_rate == 0 and not d.making_room)
check('the data is right', sink.bad == 0 and sink.offset > 100 * MB, '%d MB checked' % (sink.offset // MB))
d.stop()
th.join(10)
d = engine.Downloader(lambda refresh: url, sink, size=1, max_rate=3 * MB)
d.make_room(5 * MB)
check("the user's lower limit stays", d.max_rate == 3 * MB and not d.making_room)
d = engine.Downloader(lambda refresh: url, sink, size=1, max_rate=20 * MB)
d.make_room(5 * MB)
low = d.max_rate
d.make_room(0)
check("the user's higher limit comes back", low == 5 * MB and d.max_rate == 20 * MB)
print('FAILED: %s' % ', '.join(BAD) if BAD else 'ALL OK')
sys.stdout.flush()
os._exit(1 if BAD else 0)
