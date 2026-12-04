# -*- coding: utf-8 -*-
"""Stream with buffer: RingSink, engine back-pressure, and sessions behind the local server.

python -I test_bufstream.py WORKDIR

Part A drives engine.Downloader into a RingSink against test_engine's local
server (with its misbehaviour knobs). Part B runs the Manager + LocalServer
against the premiumize and Real-Debrid mocks and reads like a player would:
straight through with a pause, a look at the end of the file, far seeks both
ways, then stops and checks the buffer files are gone.
"""
import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader')
WORK = os.path.abspath(sys.argv[1])
PM_PORT, RD_PORT, LOCAL_PORT = 52981, 52982, 52783

shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(os.path.join(WORK, 'profile'))
os.makedirs(os.path.join(WORK, 'dl'))
os.environ['PMDL_TEST_PROFILE'] = os.path.join(WORK, 'profile')
os.environ['PMDL_API_BASE'] = 'http://127.0.0.1:%d/api/' % PM_PORT
os.environ['PMDL_RD_BASE'] = 'http://127.0.0.1:%d/rest/1.0/' % RD_PORT
os.environ['PMDL_RD_OAUTH'] = 'http://127.0.0.1:%d/oauth/v2/' % RD_PORT
sys.path[:0] = [os.path.join(HERE, 'kodistub'), os.path.join(ADDON, 'resources', 'lib'), ADDON, HERE]

import xbmcaddon  # noqa: E402  (stub)
xbmcaddon.SETTINGS.update(api_key='testkey', rd_api_token='rdkey', download_path=os.path.join(WORK, 'dl'),
                          connections=8, rd_connections=8, buffer_mb=64, stream_buffer_mb=256,
                          server_port=LOCAL_PORT, subtitles='false', click_action=0)

from pmdl import bufstream, client, common, engine, storage  # noqa: E402
from pmdl.manager import Manager  # noqa: E402
from pmdl.server import LocalServer  # noqa: E402
import test_engine as te  # noqa: E402
import xbmcgui  # noqa: E402  (stub)
import xbmcplugin  # noqa: E402  (stub)
sys.argv = ['plugin://plugin.video.premiumize.downloader/', '1', '']
import default  # noqa: E402
import service  # noqa: E402


def listing(fn, **args):
    """Run a plugin listing and return [(label, label2, url, ListItem)]."""
    del xbmcplugin.ITEMS[:]
    default.ARGS.clear()
    default.ARGS.update(args)
    fn()
    return [(li.getLabel(), li.label2, u, li) for u, li, folder in xbmcplugin.ITEMS]

MB = engine.MB
FAILS = []


def check(cond, what):
    print('  %s %s' % ('PASS' if cond else 'FAIL', what))
    if not cond:
        FAILS.append(what)


def source_sha(path, start=0, n=None):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        f.seek(start)
        left = (os.path.getsize(path) - start) if n is None else n
        while left > 0:
            b = f.read(min(8 * MB, left))
            if not b:
                break
            h.update(b)
            left -= len(b)
    return h.hexdigest()


def source_bytes(path, start, n):
    with open(path, 'rb') as f:
        f.seek(start)
        return f.read(n)


class Watcher(threading.Thread):
    """Records the largest buffer file seen in a folder."""

    def __init__(self, folder, prefix=None):
        threading.Thread.__init__(self, daemon=True)
        self.folder, self.biggest, self.most_files, self.stop = folder, 0, 0, False
        self.prefix = prefix or bufstream.PREFIX

    def files(self):
        try:
            return [os.path.join(self.folder, n) for n in os.listdir(self.folder) if n.startswith(self.prefix)]
        except OSError:
            return []

    def run(self):
        while not self.stop:
            fs = self.files()
            self.most_files = max(self.most_files, len(fs))
            for p in fs:
                try:
                    self.biggest = max(self.biggest, os.path.getsize(p))
                except OSError:
                    pass
            time.sleep(0.05)


# ----------------------------------------------------------------------------- data

VIDEO = os.path.join(WORK, 'source.avi')
SIZE = 600 * MB + 12345
with open(VIDEO, 'wb') as f:
    left = SIZE
    while left:
        n = min(8 * MB, left)
        f.write(os.urandom(n))
        left -= n
print('source: %d MB' % (SIZE // MB))

# ----------------------------------------------------------------------------- part A


def consume(sink, start, size, rate=None, pause_at=None, pause_for=0.0):
    h = hashlib.sha256()
    pos, t0, paused = start, time.time(), False
    deadline = time.time() + 120
    while pos < size and time.time() < deadline:
        data = sink.read(pos, MB)
        if not data:
            time.sleep(0.005)
            continue
        h.update(data)
        pos += len(data)
        sink.advance(pos)
        if pause_at and not paused and pos >= pause_at:
            time.sleep(pause_for)
            paused = True
        if rate:
            ahead = (pos - start) / float(rate) - (time.time() - t0)
            if ahead > 0:
                time.sleep(ahead)
    return h.hexdigest(), pos


def engine_run(label, base, capacity, start=0, rate=None, pause_at=None, pause_for=0.0, **kw):
    path = os.path.join(WORK, 'a-ring.buf')
    sink = engine.RingSink(path, capacity, start=start)
    dl = engine.Downloader(lambda refresh: base + '/file.bin?t=a', sink, size=SIZE, connections=8,
                           max_buffer=32 * MB, log=lambda m: None, **kw)
    result = {}

    def runner():
        try:
            result['r'] = dl.run()
        except engine.DownloadError as exc:
            result['r'] = 'error: %s' % exc

    w = Watcher(WORK, 'a-ring')
    w.start()
    t = threading.Thread(target=runner, daemon=True)
    t0 = time.time()
    t.start()
    got, pos = consume(sink, start, SIZE, rate=rate, pause_at=pause_at, pause_for=pause_for)
    t.join(30)
    w.stop = True
    dt = time.time() - t0
    ok = got == source_sha(VIDEO, start)
    print('  %-44s %-6s %5.1fs  file<=%3d MB  %s' % (label, result.get('r'), dt, w.biggest // MB,
                                                    'SHA OK' if ok else 'SHA MISMATCH'))
    sink.close()
    os.remove(path)
    return result.get('r'), ok, w.biggest


print('\nA. engine into a ring buffer (local test server)')
te.Handler.data_path = VIDEO
from http.server import ThreadingHTTPServer  # noqa: E402
tsrv = ThreadingHTTPServer(('127.0.0.1', 0), te.Handler)
tsrv.handle_error = lambda *a: None
tsrv.daemon_threads = True
threading.Thread(target=tsrv.serve_forever, daemon=True).start()
tbase = 'http://127.0.0.1:%d' % tsrv.server_address[1]
te.B.per_conn_rate = 20 * MB

# A1: the ring itself
ring = engine.RingSink(os.path.join(WORK, 'unit.buf'), 10 * MB, start=5 * MB, keep_behind=1 * MB)
payload = source_bytes(VIDEO, 5 * MB, 30 * MB)
ring.write(payload[:10 * MB])
check(ring.low() == 5 * MB and ring.offset == 15 * MB, 'fills 10 MB from 5 MB')
t_wait = time.time()
waiter = threading.Thread(target=lambda: ring.wait_room(MB), daemon=True)
waiter.start()
time.sleep(0.6)
check(waiter.is_alive() and ring.waiting, 'writer waits while the player has not read anything')
ring.advance(7 * MB)            # player at 7 MB, keeps 1 MB behind: 1 MB may be overwritten
waiter.join(2)
check(not waiter.is_alive(), 'writer continues once the player moves on (%.1fs)' % (time.time() - t_wait))
ring.write(payload[10 * MB:11 * MB])
check(ring.read(5 * MB, 1024) is None and ring.low() == 6 * MB, 'oldest MB overwritten, no longer readable')
check(ring.read(14 * MB, 2 * MB) == payload[9 * MB:11 * MB], 'read across the wrap point is correct')
check(os.path.getsize(ring.path) == 10 * MB, 'file never grows past its capacity')
ring.close()
os.remove(ring.path)

# A6: stretches (a pre-buffer, then a far seek): older data goes gradually
rb = engine.RingBuffer(os.path.join(WORK, 'stretch.buf'), 10 * MB, keep_behind=1 * MB)
src0 = source_bytes(VIDEO, 0, 8 * MB)
src100 = source_bytes(VIDEO, 100 * MB, 8 * MB)
w1 = rb.new_writer(0)
w1.write(src0)
w2 = rb.new_writer(100 * MB)
w2.write(src100[:4 * MB])
check(rb.read(1 * MB, 1024) is None and rb.read(5 * MB, MB) == src0[5 * MB:6 * MB],
      'after a seek, the first 2 MB of the old stretch are overwritten, the rest still reads')
check(rb.read(101 * MB, MB) == src100[MB:2 * MB], 'new stretch reads correctly')
w1.write(b'x' * MB)
check(rb.total == 12 * MB and rb.read(5 * MB, 16) == src0[5 * MB:5 * MB + 16],
      'writes from the stopped read-ahead are dropped')
rb.advance(5 * MB)                  # the player went back into the old stretch
blocked = threading.Thread(target=lambda: w2.wait_room(3 * MB), daemon=True)
blocked.start()
time.sleep(0.6)
check(blocked.is_alive(), 'new data waits instead of overwriting what the player reads in the old stretch')
rb.advance(6 * MB)
blocked.join(2)
check(not blocked.is_alive(), '...and continues once the player moves on')
rb.close()
os.remove(rb.path)

r = engine_run('A2 32 MB ring, player at 60 MB/s', tbase, 32 * MB, rate=60 * MB)
check(r[0] == 'done' and r[1] and r[2] <= 32 * MB, 'whole file through a 32 MB ring, correct and capped')
r = engine_run('A3 pause 8 s, stall timeout 3 s', tbase, 32 * MB, pause_at=100 * MB, pause_for=8,
               stall_timeout=3)
check(r[0] == 'done' and r[1], 'a paused player is not mistaken for a stalled download')
te.B.drop_chance = 0.3
r = engine_run('A4 30% of responses cut (resets)', tbase, 32 * MB)
te.B.drop_chance = 0.0
check(r[0] == 'done' and r[1], 'survives connections cut mid-response')
r = engine_run('A5 starts at 450 MB', tbase, 32 * MB, start=450 * MB)
check(r[0] == 'done' and r[1], 'buffer that starts mid-file')


def first_bytes(stream):
    """Seconds until the first 4 MB are in the buffer while the first connection crawls at 16 KB/s."""
    path = os.path.join(WORK, 'a7.buf')
    sink = engine.RingSink(path, 128 * MB)
    dl = engine.Downloader(lambda refresh: tbase + '/file.bin?t=a', sink, size=SIZE, connections=8,
                           max_buffer=192 * MB, log=lambda m: None, stream=stream)
    te.B.trickle_first = True
    t = threading.Thread(target=lambda: dl.run(), daemon=True)
    t0 = time.time()
    t.start()
    while sink.offset < 4 * MB and time.time() - t0 < 60:
        time.sleep(0.05)
    took = time.time() - t0
    dl.stop()
    t.join(10)
    te.B.trickle_first = False
    sink.close()
    os.remove(path)
    return took


te.B.per_conn_rate = 4 * MB
slow_dl, slow_stream = first_bytes(False), first_bytes(True)
check(slow_stream < 6, 'A7 a crawling first connection: stream starts in %.1fs (download mode: %.1fs)' % (
    slow_stream, slow_dl))
tsrv.shutdown()

check(bufstream.capacity_for(3584 * MB, 100 * 1024 * MB) == 3584 * MB, 'capacity: 3.5 GB when space allows')
check(bufstream.capacity_for(9000 * MB, None) < 4096 * MB, 'capacity: never 4 GB or more')
check(bufstream.capacity_for(3584 * MB, 100 * 1024 * MB, storage.FAT32_LIMIT) < storage.FAT32_LIMIT,
      'capacity: under the FAT32 file limit')
check(bufstream.capacity_for(3584 * MB, 300 * MB) == 0, 'capacity: refuses when the drive is nearly full')

# ----------------------------------------------------------------------------- part B

quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pm_mock = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_premiumize.py'), VIDEO, str(PM_PORT),
                            '8'], **quiet)
rd_mock = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_realdebrid.py'), VIDEO, str(RD_PORT),
                            '8'], **quiet)
time.sleep(1.0)
bufstream.IDLE_CLOSE = 1.0
open(os.path.join(WORK, 'dl', bufstream.PREFIX + 'old-1.buf'), 'wb').write(b'x' * 1000)
mgr = srv = None


def read_range(url, start, end=None, rate=None, pause_at=None, pause_for=0.0):
    hdr = 'bytes=%d-%s' % (start, '' if end is None else end)
    req = urllib.request.Request(url, headers={'Range': hdr})
    h = hashlib.sha256()
    n, t0, paused = 0, time.time(), False
    with urllib.request.urlopen(req, timeout=60) as resp:
        while True:
            b = resp.read(MB)
            if not b:
                break
            h.update(b)
            n += len(b)
            if pause_at and not paused and n >= pause_at:
                time.sleep(pause_for)
                paused = True
            if rate:
                ahead = n / float(rate) - (time.time() - t0)
                if ahead > 0:
                    time.sleep(ahead)
    return h.hexdigest(), n, time.time() - t0


def session_for(sid):
    return mgr.buffer_session(sid)


try:
    print('\nB. sessions behind the local server (premiumize mock, 8 x 8 MB/s)')
    mgr = Manager()
    check(not os.path.exists(os.path.join(WORK, 'dl', bufstream.PREFIX + 'old-1.buf')),
          'leftover buffer file from a crash removed at start')
    srv = LocalServer(mgr, 'tok', LOCAL_PORT)
    common.HOME.setProperty(common.PROP_PORT, str(srv.port))
    common.HOME.setProperty(common.PROP_TOKEN, 'tok')
    name = 'Test.Movie.2026.720p.avi'
    dl_dir = os.path.join(WORK, 'dl')

    res = client.cmd('buffer_start', id='v1', name=name, size=SIZE)
    check(res['capacity'] == 256 * MB and res['folder'] == dl_dir, 'session opened: %s buffer in %s' % (
        common.human_gb(res['capacity']), res['folder']))
    url = client.buffer_url(res['sid'], name)
    sess = session_for(res['sid'])
    w = Watcher(dl_dir)
    w.start()
    got, n, dt = read_range(url, 0, rate=30 * MB, pause_at=200 * MB, pause_for=6)
    w.stop = True
    check(got == source_sha(VIDEO) and n == SIZE, 'B1 whole file at 30 MB/s with a 6 s pause: correct (%.0fs)' % dt)
    check(w.biggest <= 256 * MB and w.most_files == 1, 'B1 one buffer file, never over 256 MB (max %d MB)' % (
        w.biggest // MB))
    check(sess.anchors == 1 and sess.error is None, 'B1 read ahead once, no errors (anchors=%d)' % sess.anchors)

    print('  (playback stopped; new session for seeks)')
    res = client.cmd('buffer_start', id='v1', name=name, size=SIZE)
    check(res['reused'] and res['sid'] == sess.id, 'B2 the same file asked again soon reuses its buffer')
    time.sleep(bufstream.IDLE_CLOSE + 0.5)
    mgr.buffer_reap('')
    check(mgr.buffer_session(sess.id) is None, 'B2 a session nobody reads is dropped')
    res = client.cmd('buffer_start', id='v1', name=name, size=SIZE)
    check(not res['reused'] and res['sid'] != sess.id, 'B2 then a new session starts')
    url = client.buffer_url(res['sid'], name)
    sess = session_for(res['sid'])
    got, n, dt = read_range(url, 0, 8 * MB - 1)
    check(got == source_sha(VIDEO, 0, 8 * MB), 'B2 start of file correct')
    got, n, dt = read_range(url, SIZE - 2 * MB)
    check(got == source_sha(VIDEO, SIZE - 2 * MB) and sess.anchors == 1,
          'B2 a look at the end of the file comes from the cloud, buffer stays put (%.2fs)' % dt)
    got, n, dt = read_range(url, 8 * MB, 40 * MB - 1)
    check(got == source_sha(VIDEO, 8 * MB, 32 * MB) and sess.anchors == 1, 'B2 continuing from 8 MB uses the buffer')

    got, n, dt = read_range(url, 400 * MB, 440 * MB - 1)
    check(got == source_sha(VIDEO, 400 * MB, 40 * MB) and sess.anchors == 2,
          'B3 far seek to 400 MB: correct, buffer starts over there (anchors=%d, %.1fs)' % (sess.anchors, dt))
    time.sleep(1.0)
    low, high = sess.window()
    got, n, dt = read_range(url, 440 * MB, 480 * MB - 1)
    check(got == source_sha(VIDEO, 440 * MB, 40 * MB) and sess.anchors == 2,
          'B3 continuing at 440 MB served by the new buffer (window %d-%d MB)' % (low // MB, high // MB))
    got, n, dt = read_range(url, 420 * MB, 430 * MB - 1)
    check(got == source_sha(VIDEO, 420 * MB, 10 * MB) and sess.anchors == 2, 'B4 rewind inside the buffer')
    got, n, dt = read_range(url, 0, 40 * MB - 1)
    check(got == source_sha(VIDEO, 0, 40 * MB) and sess.anchors == 3, 'B5 seek back to the start: buffer starts over')

    deadline = time.time() + 15
    while time.time() < deadline and (mgr.buffers or Watcher(dl_dir).files()):
        mgr.buffer_reap('')
        time.sleep(0.25)
    check(not mgr.buffers and not Watcher(dl_dir).files(), 'B6 stopped: session dropped, buffer files deleted')

    print('\nE. Pre-buffer')
    ep = 'Show.S01E01.avi'
    urllib.request.urlopen('http://127.0.0.1:%d/ctl?rate=4' % PM_PORT).read()     # ~8 s to fill: time to look
    xbmcgui.SELECT[:] = [4]                     # the click menu: 5th choice, "Pre-buffer"
    default.ARGS.clear()
    default.ARGS.update(id='e1', fid='fss', path='Shows/Show S01', name=ep, size=str(SIZE))
    default.action_choose()
    pre = next((s for s in mgr.buffers.values() if s.file_id == 'e1'), None)
    check(pre is not None and pre.prefill and pre.meta.get('fid') == 'fss',
          'E0 "Pre-buffer" in the click menu starts a pre-buffer (cloud folder kept for playback)')
    res = {'sid': pre.id if pre else None}
    time.sleep(2)
    filling = client.prebuffers(client.status())
    b = filling[0] if filling else {}
    check(filling and not b['full'] and 0 < b['have'] < b['target'] == 256 * MB and b['speed'] > 0,
          'E0 progress reported while filling: %d of %d MB at %.1f MB/s' % (
              b.get('have', 0) // MB, b.get('target', 0) // MB, b.get('speed', 0) / MB))
    bar = service.bar_text([], client.status()['buffers'])
    check(bar and bar[1].startswith('Pre-buffering') and ep in bar[2] and 0 < bar[0] < 100,
          'E0 corner bar: "%s" / "%s" (%d%%)' % (bar[1], bar[2], bar[0]) if bar else 'E0 corner bar shown')
    rows = listing(default.downloads)
    check(rows and '[pre-buffering' in rows[0][0] and 'mode=buffer' in rows[0][2] and 'fid=fss' in rows[0][2],
          'E0 Downloads lists it first: %s | %s' % (rows[0][0] if rows else None, rows[0][1] if rows else None))
    rows = listing(default.root)
    dl_row = [r for r in rows if r[0] == 'Downloads']
    check(dl_row and 'pre-buffering' in dl_row[0][1], 'E0 main menu Downloads line: "%s"' % (dl_row[0][1] if dl_row else None))
    events = []
    deadline = time.time() + 40
    while time.time() < deadline and not events:
        events = mgr.buffer_events()
        time.sleep(0.2)
    have, full = pre.filled()
    check(events and events[0][0] == 'ready' and full and have == 256 * MB,
          'E1 pre-buffer fills the whole buffer, then says it is ready (%s, %d MB)' % (events, have // MB))
    rows = listing(default.downloads)
    check(rows and '[pre-buffer ready]' in rows[0][0] and service.bar_text([], client.status()['buffers']) is None,
          'E1 Downloads says ready, corner bar gone: %s' % (rows[0][0] if rows else None))
    time.sleep(bufstream.IDLE_CLOSE + 0.5)
    mgr.buffer_reap('')
    check(mgr.buffer_session(pre.id) is pre and not mgr.buffer_events(), 'E2 kept while waiting to be played; told once')
    urllib.request.urlopen('http://127.0.0.1:%d/ctl?rate=2' % PM_PORT).read()     # slow cloud: 8 x 2 MB/s
    res = client.cmd('buffer_start', id='e1', name=ep, size=SIZE)
    check(res['reused'] and res['sid'] == pre.id, 'E3 playing the pre-buffered file reuses its buffer')
    url = client.buffer_url(pre.id, ep)
    got, n, dt = read_range(url, 0, 200 * MB - 1)
    check(got == source_sha(VIDEO, 0, 200 * MB) and dt < 6,
          'E3 first 200 MB play straight from the pre-buffer: %.1fs (the cloud would need ~13s)' % dt)
    time.sleep(3)
    got, n, dt = read_range(url, 500 * MB, 520 * MB - 1)
    check(got == source_sha(VIDEO, 500 * MB, 20 * MB) and pre.anchors == 2 and pre.anchored_at == 500 * MB,
          'E4 far seek: read-ahead moves to 500 MB at once')
    kept = pre.stretch_at(210 * MB)
    got, n, dt = read_range(url, 210 * MB, 220 * MB - 1)
    check(kept is not None and got == source_sha(VIDEO, 210 * MB, 10 * MB) and pre.anchors == 2,
          'E4 pre-buffered data is not wiped by the seek: 210 MB still reads from the buffer (%.2fs)' % dt)
    deadline = time.time() + 30
    while time.time() < deadline and pre.stretch_at(100 * MB) is not None:
        time.sleep(0.25)
    gone, still = pre.stretch_at(100 * MB), pre.stretch_at(230 * MB)
    check(gone is None and still is not None and pre.window()[1] > 520 * MB,
          'E5 as new data arrives, the oldest part goes first (100 MB gone, 230 MB still there, new data from 500 MB)')
    res = client.cmd('buffer_start', id='e2', name='Show.S01E02.avi', size=SIZE, prefill=True)
    check(mgr.buffer_session(pre.id) is None and len(mgr.buffers) == 1, 'E6 pre-buffering another file replaces it')
    urllib.request.urlopen('http://127.0.0.1:%d/ctl?rate=8' % PM_PORT).read()
    rows = listing(default.downloads)
    cancel = [c for c in rows[0][3].context if c[0] == 'Cancel pre-buffer'] if rows else []
    check(cancel, 'E7 long-press on the Downloads entry offers "Cancel pre-buffer"')
    default.ARGS.clear()
    default.ARGS.update(sid=res['sid'], name='Show.S01E02.avi')
    default.action_buffer_cancel()
    deadline = time.time() + 15
    while time.time() < deadline and Watcher(dl_dir).files():
        time.sleep(0.25)
    check(not mgr.buffers and not Watcher(dl_dir).files() and not client.prebuffers(client.status()),
          'E7 cancelled: gone from the list, buffer file deleted')

    print('\nC. Real-Debrid (mock closes every connection, like the real servers)')
    name_rd = 'Single.Movie.2025.720p.avi'
    res = client.cmd('buffer_start', id='rd:T2:0', name=name_rd, size=SIZE)
    url = client.buffer_url(res['sid'], name_rd)
    sess = session_for(res['sid'])
    got, n, dt = read_range(url, 0)
    check(got == source_sha(VIDEO), 'C1 whole Real-Debrid file correct (%.0fs)' % dt)
    check(sess.dl is not None and sess.dl.no_keepalive, 'C1 long requests used for Real-Debrid')

    print('\nD. not enough space')
    real_free = storage.free_space
    storage.free_space = lambda path: 300 * MB
    try:
        client.cmd('buffer_start', id='v1', name=name, size=SIZE)
        check(False, 'D1 refused when the drive is nearly full')
    except client.ServiceDown as exc:
        check('free space' in str(exc), 'D1 clear message: %s' % exc)
    finally:
        storage.free_space = real_free
finally:
    if srv:
        srv.stop()
    if mgr:
        mgr.shutdown()
    pm_mock.terminate()
    rd_mock.terminate()

print('\nFAILURES: %d' % len(FAILS))
for f in FAILS:
    print('  - ' + f)
sys.exit(1 if FAILS else 0)
