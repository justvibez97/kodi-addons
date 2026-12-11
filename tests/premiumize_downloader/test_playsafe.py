# -*- coding: utf-8 -*-
"""'Play now' without pauses: the wait maths, video lengths, the wait before playback, the pause guard.

python -I test_playsafe.py WORKDIR
"""
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader')
WORK = os.path.abspath(sys.argv[1])
PM_PORT, LOCAL_PORT = 52984, 52777
MB = 1024 * 1024

shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(os.path.join(WORK, 'profile'))
VIDEO = os.path.join(WORK, 'film.bin')
with open(VIDEO, 'wb') as f:
    f.write(os.urandom(60 * MB))
os.environ['PMDL_TEST_PROFILE'] = os.path.join(WORK, 'profile')
os.environ['PMDL_API_BASE'] = 'http://127.0.0.1:%d/api/' % PM_PORT
sys.path[:0] = [os.path.join(HERE, 'kodistub'), os.path.join(ADDON, 'resources', 'lib'), ADDON]
sys.argv = ['plugin://plugin.video.premiumize.downloader/', '1', '']

import xbmc  # noqa: E402
import xbmcaddon  # noqa: E402
DL = os.path.join(WORK, 'dl')
xbmcaddon.SETTINGS.update(api_key='testkey', download_path=DL, connections=4, buffer_mb=64, subtitles='false',
                          max_concurrent=1, auto_retry='false', server_port=LOCAL_PORT, play_when_safe='true',
                          click_action=1)
from pmdl import client, common, playsafe  # noqa: E402
from pmdl.manager import Manager  # noqa: E402
from pmdl.server import LocalServer  # noqa: E402
import default  # noqa: E402
import service  # noqa: E402

FAILS = []


def check(cond, what):
    print('  %s %s' % ('PASS' if cond else 'FAIL', what))
    if not cond:
        FAILS.append(what)


def ctl(q):
    urllib.request.urlopen('http://127.0.0.1:%d/ctl?%s' % (PM_PORT, q)).read()


print('\n1. Wait maths (bytes/s)')
w = playsafe.safe_wait(76.7e9, 0, 6540, 11 * MB)
check(19 * 60 < w < 23 * 60, "C'mon C'mon (76.7 GB, 109 min) at 11 MB/s: %.1f min" % (w / 60))
w = playsafe.safe_wait(76.7e9, 0, 6540, 14 * MB)
check(w < 2 * 60, 'at 14 MB/s: only the lead, %.1f min' % (w / 60))
check(playsafe.safe_wait(22e9, 0, 6083, 14 * MB) < 60, 'a 4K WEB-DL at 14 MB/s: (almost) no wait')
check(playsafe.safe_wait(10e9, 10e9, 3600, 1) == 0, 'fully downloaded: no wait')
check(playsafe.safe_wait(10e9, 0, 3600, None) is None, 'no speed yet: no estimate')
w0 = playsafe.safe_wait(76.7e9, 20e9, 6540, 11 * MB)
check(w0 < w if False else w0 < playsafe.safe_wait(76.7e9, 0, 6540, 11 * MB), 'more downloaded: shorter wait')

print('\n2. Video lengths from file headers')


def el(eid, payload):
    return eid + bytes([0x01]) + len(payload).to_bytes(7, 'big') + payload


mkv = (el(b'\x1a\x45\xdf\xa3', el(b'\x42\x86', b'\x01')) + b'\x18\x53\x80\x67' + b'\x01' + b'\xff' * 7 +
       el(b'\x11\x4d\x9b\x74', b'\0' * 30) + el(b'\xec', b'\0' * 9) +
       el(b'\x15\x49\xa9\x66', el(b'\x2a\xd7\xb1', (1000000).to_bytes(3, 'big')) +
          el(b'\x44\x89', struct.pack('>d', 7094186.0))) + el(b'\x1f\x43\xb6\x75', b'\0' * 100))
check(abs(playsafe.duration_of('a.mkv', len(mkv), lambda s, n: mkv[s:s + n]) - 7094.186) < 0.01, 'MKV')
mvhd = struct.pack('>I4sB3sIIII', 108, b'mvhd', 0, b'\0\0\0', 0, 0, 1000, 6570000) + b'\0' * 80
mp4 = b'\0\0\0\x18ftypmp42' + b'\0' * 12 + mvhd
check(playsafe.duration_of('a.mp4', len(mp4), lambda s, n: mp4[s:s + n]) == 6570.0, 'MP4')


def pkt(pcr_s):
    base = int(pcr_s * 90000)
    pcr = bytes([(base >> 25) & 0xff, (base >> 17) & 0xff, (base >> 9) & 0xff, (base >> 1) & 0xff,
                 ((base & 1) << 7) | 0x7e, 0])
    return b'\0\0\0\0' + bytes([0x47, 0x11, 0x00, 0x30, 7, 0x10]) + pcr + b'\xff' * 176


m2ts = b''.join(pkt(10 + k * 0.01) for k in range(5)) + b'\x55' * 7 + b''.join(pkt(7330 + k * 0.01) for k in range(5))
d = playsafe.duration_of('00000.m2ts', len(m2ts), lambda s, n: m2ts[s:s + n])
check(d is not None and abs(d - 7320.04) < 0.1, 'Blu-ray .m2ts: %s' % d)
check(playsafe.duration_of('x.avi', 100, lambda s, n: b'RIFF' + b'\0' * 96) is None, 'unknown format: None')

print('\n3. "Play now": waits until playback can run through, then plays')
pm = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_premiumize.py'), VIDEO, str(PM_PORT), '0.25'],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.0)
mgr = srv = None
stop_ticks = threading.Event()
try:
    ctl('duration=300')                  # 60 MB over 300 s: plays 0.2 MB/s; 4 x 0.25 = 1 MB/s download
    mgr = Manager()
    srv = LocalServer(mgr, 'tok', LOCAL_PORT)
    common.HOME.setProperty(common.PROP_PORT, str(srv.port))
    common.HOME.setProperty(common.PROP_TOKEN, 'tok')

    def ticker():
        while not stop_ticks.is_set():
            mgr.tick()
            time.sleep(0.25)
    threading.Thread(target=ticker, daemon=True).start()
    del xbmc.BUILTINS[:]
    t0 = time.time()
    default.ARGS.clear()
    default.ARGS.update(id='v1', fid='ftm', path='Movies/Test.Movie.2026.720p', name='Test.Movie.2026.720p.avi',
                        size=str(os.path.getsize(VIDEO)), pick='now')
    default.action_choose()
    waited = time.time() - t0
    job = client.jobs_by_id(wait=1).get('v1') or {}
    plays = [b for b in xbmc.BUILTINS if b.startswith('PlayMedia(')]
    check(job.get('duration') == 300.0, 'the film length reached the download: %s' % job.get('duration'))
    # Needs 90 s of video ahead = 18 MB, at 85% of ~1 MB/s: about 20 s.
    check(12 < waited < 45, 'waited %.0f s before playing (expect ~20)' % waited)
    check(len(plays) == 1 and 'action=play' in plays[0], 'then started playback: %s' % plays[:1])
    have = job.get('written') or 0
    check(have >= 15 * MB, '%.0f MB on the drive when playback started' % (have / MB))

    print('\n4. While playing: pause before the player catches up, resume when it can play on')
    state = {'paused': False, 'time': 0.0}

    class FakePlayer(object):
        def pause(self):
            state['paused'] = not state['paused']

        def getTime(self):
            return state['time']
    service.xbmc.getCondVisibility = lambda cond: state['paused'] if cond == 'Player.Paused' else False
    guard = service.Guard()
    stream = client.stream_url('v1', 'Test.Movie.2026.720p.avi')
    ctl('rate=0.02')                     # the line slows to a crawl
    time.sleep(1.5)
    src = mgr.stream_source('v1')
    written = src.written()
    src.reading(max(0, written - int(0.2 * MB)))   # the player reads just behind the download: 1 s ahead
    state['time'] = (written / (60.0 * MB)) * 300
    for _ in range(3):
        guard.check(mgr, FakePlayer(), stream)
        time.sleep(0.5)
    check(state['paused'] and guard.paused_by_us, 'paused when less than %d s was left ahead' % playsafe.LOW)
    ctl('rate=2')                        # the line recovers: 8 MB/s
    end = time.time() + 60
    while time.time() < end and state['paused']:
        guard.check(mgr, FakePlayer(), stream)
        time.sleep(0.5)
    check(not state['paused'], 'resumed by itself once the rest could arrive in time (%.0f s)' % (60 - (end - time.time())))
    state['paused'] = True               # the viewer pauses by hand: the guard must not resume it
    guard.check(mgr, FakePlayer(), stream)
    time.sleep(1)
    guard.check(mgr, FakePlayer(), stream)
    check(state['paused'], 'a pause by the viewer is left alone')
finally:
    stop_ticks.set()
    if mgr:
        mgr.shutdown()
    if srv:
        srv.stop()
    pm.terminate()

print('\n%d FAILED: %s' % (len(FAILS), FAILS) if FAILS else '\nALL PASSED')
sys.exit(1 if FAILS else 0)
