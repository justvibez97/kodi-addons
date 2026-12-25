# -*- coding: utf-8 -*-
"""The device stays awake while something downloads, and only then.  python -I test_awake.py WORKDIR"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader')
WORK = os.path.abspath(sys.argv[1])
os.makedirs(WORK, exist_ok=True)
os.environ.setdefault('PMDL_TEST_PROFILE', WORK)
sys.path[:0] = [os.path.join(HERE, 'kodistub'), ADDON]
import xbmc  # noqa: E402
import xbmcgui  # noqa: E402
import service  # noqa: E402

BAD = []
clock = [1000.0]
service.time = type('T', (), {'time': staticmethod(lambda: clock[0]), 'sleep': staticmethod(lambda s: None)})
setting = {'keep_awake': True}
service.common.setting_bool = lambda key: setting[key]
A = service.Awake()
SHOWN = xbmcgui.WindowDialog.shown


def check(name, ok, detail=''):
    print('%-4s %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else '  ' + repr(detail)))
    if not ok:
        BAD.append(name)


def job(status='downloading', have=0):
    return {'id': 'a', 'status': status, 'have': have}


def buf(full=False, prefill=True, ahead=0, **kw):
    return dict({'prefill': prefill, 'full': full, 'error': None, 'ahead': ahead}, **kw)


def step(jobs=(), buffers=(), seconds=1, idle=0, watching=False):
    clock[0] += seconds
    xbmc.IDLE[0] = idle
    del xbmc.BUILTINS[:]
    A.tick(list(jobs), list(buffers), watching)
    return [b for b in xbmc.BUILTINS if b.startswith('InhibitScreensaver')]


ON, OFF = ['InhibitScreensaver(true)'], ['InhibitScreensaver(false)']
check('nothing downloading: Kodi is left alone', step() == [] and step([job('queued')]) == [] and step([job('done', 5)]) == [])
check('a download starts: kept awake', step([job(have=1)]) == ON)
check('not repeated every second', step([job(have=2)]) == [])
check('repeated each minute (another add-on may switch it off)', step([job(have=3)], seconds=61) == ON)
check('paused: may sleep', step([job('paused', 3)]) == OFF)
check('waiting to retry after an error: may sleep', step([job('failed', 3)]) == [])
check('resumed: kept awake', step([job(have=4)]) == ON)
check('no data for 9 minutes: still awake', OFF not in (step([job(have=4)], seconds=540),))
check('no data for over 10 minutes: may sleep', step([job(have=4)], seconds=70) == OFF)
check('data again: kept awake', step([job(have=9)]) == ON)
check('finished: may sleep', step([job('done', 9)]) == OFF)
check('a pre-buffer that is filling counts', step([], [buf(ahead=1)]) == ON)
check('a full pre-buffer does not', step([], [buf(full=True, ahead=9)]) == OFF)
check('a parked or failed one neither', step([], [buf(parked=True)]) == [] and step([], [dict(buf(), error='x')]) == [])

step([job(have=10)])
check('no black screen before 10 minutes without a button', not step([job(have=11)], idle=599) and not SHOWN)
step([job(have=12)], idle=600)
check('then the screen goes black', len(SHOWN) == 1 and os.path.isfile(SHOWN[0].controls[0].filename))
step([job(have=13)], idle=601)
check('one black screen, not one per second', len(SHOWN) == 1)
SHOWN[0].onAction(None)
check('any button takes it away', not SHOWN)
step([job(have=14)], idle=1)
check('and it stays away', not SHOWN and A.dark is None)
step([job(have=15)], idle=700)
step([job(have=16)], idle=701, watching=True)
check('never over a playing video', not SHOWN)
step([job(have=17)], idle=700)
check('black again', len(SHOWN) == 1)
step([job('done', 17)], idle=701)
check('gone when the download ends', not SHOWN and A.dark is None)

setting['keep_awake'] = False
check('switched off in the settings: Kodi is left alone', step([job(have=20)], idle=900) == [] and not SHOWN)
setting['keep_awake'] = True
step([job(have=21)], idle=900)
setting['keep_awake'] = False
check('switched off meanwhile: may sleep, no black screen', step([job(have=22)], idle=901) == OFF and not SHOWN)
setting['keep_awake'] = True
step([job(have=23)], idle=900)
del xbmc.BUILTINS[:]
A.stop()
check('the add-on stops: may sleep, no black screen', xbmc.BUILTINS == OFF and not SHOWN)

print('\nFAILURES: %d' % len(BAD))
sys.exit(1 if BAD else 0)
