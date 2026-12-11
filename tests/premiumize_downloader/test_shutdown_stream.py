# -*- coding: utf-8 -*-
"""A player waiting just past the download: no competing cloud stream, and a fast stop when Kodi quits.

Kodi waits for the service's threads and gives up after 5 s (then hangs while quitting).

python -I test_shutdown_stream.py WORKDIR
"""
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader')
WORK = os.path.abspath(sys.argv[1])
PM_PORT, LOCAL_PORT = 52985, 52778
MB = 1024 * 1024

shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(os.path.join(WORK, 'profile'))
VIDEO = os.path.join(WORK, 'film.bin')
with open(VIDEO, 'wb') as f:
    f.write(os.urandom(80 * MB))
os.environ['PMDL_TEST_PROFILE'] = os.path.join(WORK, 'profile')
os.environ['PMDL_API_BASE'] = 'http://127.0.0.1:%d/api/' % PM_PORT
sys.path[:0] = [os.path.join(HERE, 'kodistub'), os.path.join(ADDON, 'resources', 'lib'), ADDON]
sys.argv = ['plugin://plugin.video.premiumize.downloader/', '1', '']

import xbmcaddon  # noqa: E402
DL = os.path.join(WORK, 'dl')
xbmcaddon.SETTINGS.update(api_key='testkey', download_path=DL, connections=4, buffer_mb=64, subtitles='false',
                          max_concurrent=1, auto_retry='false', server_port=LOCAL_PORT, play_when_safe='true')
from pmdl import client, common, server  # noqa: E402
from pmdl.manager import Manager  # noqa: E402
from pmdl.server import LocalServer  # noqa: E402
import default  # noqa: E402

FAILS = []


def check(cond, what):
    print('  %s %s' % ('PASS' if cond else 'FAIL', what))
    if not cond:
        FAILS.append(what)


def run(label, guarded, stall):
    print('\n%s' % label)
    shutil.rmtree(DL, ignore_errors=True)
    for name in os.listdir(os.path.join(WORK, 'profile')):
        os.remove(os.path.join(WORK, 'profile', name))
    urllib.request.urlopen('http://127.0.0.1:%d/ctl?rate=0.5' % PM_PORT).read()
    before = set(threading.enumerate())
    mgr = Manager()
    srv = LocalServer(mgr, 'tok', LOCAL_PORT)
    common.HOME.setProperty(common.PROP_PORT, str(srv.port))
    common.HOME.setProperty(common.PROP_TOKEN, 'tok')
    default.ARGS.clear()
    default.ARGS.update(id='v1', fid='ftm', path='Movies/Test.Movie.2026.720p', name='Test.Movie.2026.720p.avi',
                        size=str(os.path.getsize(VIDEO)))
    item = default.item_for_args()
    client.cmd('enqueue', items=[item], root=DL, start_id='v1')
    if guarded:
        client.cmd('set_duration', id='v1', duration=600)
    for _ in range(12):
        mgr.tick()
        time.sleep(0.25)
    have = mgr.stream_source('v1').written()
    if stall:
        urllib.request.urlopen('http://127.0.0.1:%d/ctl?rate=0.001' % PM_PORT).read()   # the cloud stalls
    path = urllib.parse.urlsplit(client.stream_url('v1', item['name'])).path
    # Like Kodi opening a film: a small read near the end, answered in full, connection kept open.
    k = socket.create_connection(('127.0.0.1', srv.port))
    k.sendall(('GET %s HTTP/1.1\r\nHost: x\r\nRange: bytes=0-65535\r\n\r\n' % path).encode())
    got = b''
    while len(got) < 65536:
        part = k.recv(1 << 20)
        if not part:
            break
        got += part
    s = socket.create_connection(('127.0.0.1', srv.port))
    s.sendall(('GET %s HTTP/1.1\r\nHost: x\r\nRange: bytes=%d-\r\n\r\n' % (path, have + 2 * MB)).encode())
    for _ in range(40):                 # up to 10 s: the old code gave up waiting after 3-8 s
        mgr.tick()
        time.sleep(0.25)
    opened = len(server.Handler.remotes)
    if guarded:
        check(opened == 0, 'no cloud stream opened while the player waits just past the download')
    else:
        check(opened == 1, 'without a known length it still reads that part from the cloud (as before)')
    t0 = time.time()
    dump = os.environ.get('PMDL_STACKS')
    if dump:
        import faulthandler
        faulthandler.dump_traceback_later(3, exit=False)
    srv.stop()                          # what the service does when Kodi quits
    t_srv = time.time() - t0
    mgr.shutdown()
    if dump:
        faulthandler.cancel_dump_traceback_later()
        print('   server stop took %.1f s, queue stop %.1f s' % (t_srv, time.time() - t0 - t_srv))
    end = time.time() + 6
    while time.time() < end:
        left = [t for t in threading.enumerate() if t not in before and t.is_alive()]
        if not left:
            break
        time.sleep(0.1)
    took = time.time() - t0
    stuck = [t for t in threading.enumerate() if t not in before and t.is_alive()]
    if stuck and os.environ.get('PMDL_STACKS'):
        import traceback
        frames = sys._current_frames()
        for t in stuck:
            print('   --- %s' % t.name)
            for line in traceback.format_stack(frames.get(t.ident))[-6:]:
                print('   ' + line.rstrip().replace('\n', '\n   '))
    left = [t.name for t in stuck]
    check(not left and took < 4, 'all add-on threads ended %.1f s after stop (Kodi allows 5): left %s' % (took, left))
    s.close()
    k.close()


pm = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_premiumize.py'), VIDEO, str(PM_PORT), '0.5'],
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.0)
try:
    run('1. "Play when ready" (length known): the stream waits for the download', guarded=True, stall=False)
    run('2. No length known, and the cloud stream stalls: Kodi can still quit', guarded=False, stall=True)
finally:
    pm.terminate()

print('\n%d FAILED: %s' % (len(FAILS), FAILS) if FAILS else '\nALL PASSED')
sys.exit(1 if FAILS else 0)
