# -*- coding: utf-8 -*-
"""Stream with buffer: RingSink, engine back-pressure, and sessions behind the local server.

python -I test_bufstream.py WORKDIR

Part A drives engine.Downloader into a RingSink against test_engine's local
server (with its misbehaviour knobs), with one buffer file and with several.
Part B runs the Manager + LocalServer against the premiumize and Real-Debrid
mocks and reads like a player would: straight through with a pause, a look at
the end of the file, far seeks both ways. F stops part-way and checks the
buffer is kept, resumed, survives a Kodi restart and a crash mid-write. E is
pre-buffering, C Real-Debrid, G a buffer over several files, D a full drive.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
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
import xbmc  # noqa: E402  (stub)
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
    """Records the largest buffer file (and the most buffer files) seen in a folder."""

    def __init__(self, folder, prefix=None):
        threading.Thread.__init__(self, daemon=True)
        self.folder, self.biggest, self.most_files, self.stop = folder, 0, 0, False
        self.prefix = prefix or bufstream.PREFIX

    def files(self, ext=''):
        """Buffer files (with ``ext`` '.buf': not their index)."""
        try:
            return [os.path.join(self.folder, n) for n in os.listdir(self.folder)
                    if n.startswith(self.prefix) and n.endswith(ext)]
        except OSError:
            return []

    def run(self):
        while not self.stop:
            fs = self.files('.buf')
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


def engine_run(label, base, capacity, start=0, rate=None, pause_at=None, pause_for=0.0, files=1, **kw):
    path = os.path.join(WORK, 'a-ring.buf')
    sink = engine.RingSink(path, capacity, start=start, files=files)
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
    for p in engine.part_paths(path, files):
        os.remove(p)
    return result.get('r'), ok, w.biggest, w.most_files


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

# A8: a buffer over several files (above 3.5 GB in real use): the same ring, split
ring = engine.RingSink(os.path.join(WORK, 'multi.buf'), 30 * MB, start=5 * MB, keep_behind=1 * MB, files=3)
paths = engine.part_paths(ring.path, 3)
payload = source_bytes(VIDEO, 5 * MB, 60 * MB)
ring.write(payload[:30 * MB])                   # fills all three files
check([os.path.getsize(p) for p in paths] == [10 * MB] * 3 and ring.read(5 * MB, 30 * MB) == payload[:30 * MB],
      'A8 3-file ring: fills the files in turn, 10 MB each, and reads back whole')
check(ring.read(14 * MB, 2 * MB) == payload[9 * MB:11 * MB] and ring.read(24 * MB + 512 * 1024, MB) ==
      payload[19 * MB + 512 * 1024:20 * MB + 512 * 1024], 'A8 reads across the boundary of two files are correct')
ring.advance(25 * MB)
ring.write(payload[30 * MB:43 * MB])            # wraps: overwrites file 1 and part of file 2
check(ring.read(5 * MB, 1024) is None and ring.read(17 * MB, 1024) is None and
      ring.read(18 * MB, 25 * MB) == payload[13 * MB:38 * MB], 'A8 after wrapping: oldest data gone, the rest correct')
check(ring.read(33 * MB, 4 * MB) == payload[28 * MB:32 * MB], 'A8 a read crossing the wrap from file 3 into file 1')
check([os.path.getsize(p) for p in paths] == [10 * MB] * 3, 'A8 no file grows past its share')
ring.close()
for p in paths:
    os.remove(p)
r = engine_run('A9 48 MB ring in 3 files, player at 60 MB/s', tbase, 48 * MB, rate=60 * MB, files=3)
check(r[0] == 'done' and r[1] and r[2] <= 16 * MB and r[3] == 3,
      'A9 whole file through a 3-file ring: correct, 3 files of at most 16 MB')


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

check(bufstream.layout_for(3584 * MB, 100 * 1024 * MB) == (3584 * MB, 1), 'capacity: 3.5 GB in one file')
check(all(bufstream.layout_for(mb * MB, 100 * 1024 * MB, storage.FAT32_LIMIT) == (mb * MB, 1)
           for mb in (512, 1024, 2048, 3072, 3584)), 'capacity: every size up to 3.5 GB stays one file of that size')
check(bufstream.capacity_for(3584 * MB, 100 * 1024 * MB, storage.FAT32_LIMIT) < storage.FAT32_LIMIT,
      'capacity: under the FAT32 file limit')
check(bufstream.capacity_for(3584 * MB, 300 * MB) == 0, 'capacity: refuses when the drive is nearly full')
keep = [bufstream.keep_behind_for(cap * MB, cache and cache * MB) for cap, cache in
        ((3584, 512), (3584, 20), (512, 512), (256, None))]
check(keep == [512 * MB, 448 * MB, 128 * MB, None], 'keeps enough behind for the player\'s own cache: %s MB' %
      [k and k // MB for k in keep])
lay = [bufstream.layout_for(mb * MB, 100 * 1024 * MB, storage.FAT32_LIMIT) for mb in (7168, 10752, 14336)]
check(lay == [(7168 * MB, 2), (10752 * MB, 3), (14336 * MB, 4)], 'capacity: 7, 10.5, 14 GB as 2, 3, 4 files of 3.5 GB')
cap, n = bufstream.layout_for(14336 * MB, 8192 * MB, storage.FAT32_LIMIT)
check(n == 3 and cap <= 8192 * MB - bufstream.SPACE_MARGIN and cap // n <= 3584 * MB and cap % n == 0,
      'capacity: 14 GB on a drive with 8 GB free: %d MB in %d files' % (cap // MB, n))

# ----------------------------------------------------------------------------- part B

quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pm_mock = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_premiumize.py'), VIDEO, str(PM_PORT),
                            '8'], **quiet)
rd_mock = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_realdebrid.py'), VIDEO, str(RD_PORT),
                            '8'], **quiet)
time.sleep(1.0)
bufstream.IDLE_STOP = 1.0
open(os.path.join(WORK, 'dl', bufstream.PREFIX + 'old-1.buf'), 'wb').write(b'x' * 1000)
mgr = srv = None


def set_rate(mb_per_conn):
    urllib.request.urlopen('http://127.0.0.1:%d/ctl?rate=%s' % (PM_PORT, mb_per_conn)).read()


def start_kodi():
    """Manager + local server, as the service starts them."""
    m = Manager()
    s = LocalServer(m, 'tok', LOCAL_PORT)
    common.HOME.setProperty(common.PROP_PORT, str(s.port))
    common.HOME.setProperty(common.PROP_TOKEN, 'tok')
    return m, s


def no_buffer_files(folder, seconds=15):
    """Buffer files are deleted in the background: wait for them to go."""
    deadline = time.time() + seconds
    while time.time() < deadline and Watcher(folder).files():
        time.sleep(0.25)
    return not Watcher(folder).files()


def tick_until(cond, seconds, playing=''):
    deadline = time.time() + seconds
    while time.time() < deadline and not cond():
        mgr.buffer_tick(playing)
        time.sleep(0.25)
    return cond()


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
    mgr, srv = start_kodi()
    check(not os.path.exists(os.path.join(WORK, 'dl', bufstream.PREFIX + 'old-1.buf')),
          'leftover buffer file from a crash (no index) removed at start')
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
    time.sleep(bufstream.IDLE_STOP + 0.5)
    mgr.buffer_tick('')
    check(mgr.buffer_session(sess.id) is None and no_buffer_files(dl_dir),
          'B2 played to the end, then stopped: buffer deleted')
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
    set_rate(2)                                 # 8 x 2 MB/s: slow enough to watch it fill after the stop
    got, n, dt = read_range(url, 0, 40 * MB - 1)
    check(got == source_sha(VIDEO, 0, 40 * MB) and sess.anchors == 3, 'B5 seek back to the start: buffer starts over')

    print('\nF. Stopped part-way: the buffer is kept (also across a Kodi restart)')
    # A fresh session watched straight through to 40 MB (seeks would leave older stretches in the buffer).
    client.cmd('buffer_cancel', sid=sess.id)
    res = client.cmd('buffer_start', id='v1', name=name, size=SIZE)
    url = client.buffer_url(res['sid'], name)
    sess = session_for(res['sid'])
    got, n, dt = read_range(url, 0, 40 * MB - 1)
    check(got == source_sha(VIDEO, 0, 40 * MB) and sess.anchors == 1, 'F0 plays the first 40 MB')
    mgr.buffer_tick(url, 754.0, 5400.0)        # what the service reports while it plays: 12:34 of 1:30:00
    time.sleep(bufstream.IDLE_STOP + 0.5)
    mgr.buffer_tick('')
    b = client.status()['buffers']
    check(mgr.buffer_session(sess.id) is sess and sess.kept and b and b[0]['kept'] and b[0]['play_time'] == 754.0,
          'F1 playback stopped at 12:34 (40 MB in): buffer kept, not deleted')
    bar = service.bar_text([], b)
    check(bar and bar[1].startswith('Filling buffer') and name in bar[2],
          'F1 corner bar while it fills on: "%s" / "%s"' % (bar[1], bar[2]) if bar else 'F1 corner bar shown')
    set_rate(8)
    check(tick_until(lambda: sess.parked, 40), 'F2 fills on from where it stopped, then parks the read-ahead')
    have, full = sess.filled()
    behind, ahead = sess.ring.coverage(40 * MB)
    check(full and sess.complete and not sess.running() and ahead == have and 216 * MB <= ahead <= 224 * MB
          and 32 * MB <= behind <= 40 * MB,
          'F2 full: %.0f MB ahead of the stop, %.0f MB behind it (256 MB buffer)' % (ahead / MB, behind / MB))
    kept_ahead = ahead
    index = json.load(open(sess.index_path))
    check(index['kept'] and index['complete'] and index['play_time'] == 754.0 and index['ring']['total'] == sess.ring.total,
          'F2 index saved next to the buffer (kept, full, 12:34, exact)')
    rows = listing(default.downloads)
    check(rows and '[buffer ready]' in rows[0][0] and rows[0][1] == 'stopped at 0:12:34'
          and 'pick=buffer' in rows[0][2] and [c for c in rows[0][3].context if c[0] == 'Delete buffer'],
          'F3 Downloads: %s | %s (select to play, long-press: Delete buffer)' % (
              rows[0][0] if rows else None, rows[0][1] if rows else None))
    dl_row = [r for r in listing(default.root) if r[0] == 'Downloads']
    check(dl_row and 'buffer ready' in dl_row[0][1], 'F3 main menu Downloads line: "%s"' % (
        dl_row[0][1] if dl_row else None))
    del xbmcgui.MENUS[:], xbmc.BUILTINS[:]
    xbmcgui.SELECT[:] = [0]                     # "Resume from 0:12:34"
    default.ARGS.clear()
    default.ARGS.update(id='v1', name=name, size=str(SIZE), pick='buffer')
    default.action_choose()
    played = xbmc.BUILTINS[-1] if xbmc.BUILTINS else ''
    check(xbmcgui.MENUS == [['Resume from 0:12:34', 'Play from beginning']] and 'start=754' in played
          and 'total=5400' in played and 'mode=buffer' in played and played.endswith(',noresume)'),
          'F4 asks "Resume from 0:12:34 / Play from beginning", then plays from 754 s (Kodi not asking again)')
    default.ARGS.clear()
    default.ARGS.update(urllib.parse.parse_qsl(played[played.index('?') + 1:played.rindex(',noresume)')]))
    del xbmcplugin.RESOLVED[:]
    default.action_play()
    li = xbmcplugin.RESOLVED[-1][1] if xbmcplugin.RESOLVED else None
    check(li is not None and li.props.get('StartOffset') == '754.0' and li.resume == (754.0, 5400.0)
          and '/buffered/%s/' % sess.id in li.path, 'F4 playback resolves to the kept buffer, resume point 754 s')
    xbmcgui.SELECT[:] = [1]                     # "Play from beginning"
    default.ARGS.clear()
    default.ARGS.update(id='v1', name=name, size=str(SIZE), pick='buffer')
    default.action_choose()
    check('start=' not in xbmc.BUILTINS[-1] and xbmc.BUILTINS[-1].endswith(',noresume)'),
          'F4 "Play from beginning" plays from the start')

    print('  (Kodi closes and starts again)')
    srv.stop()
    mgr.shutdown()
    check(os.path.exists(sess.path) and os.path.exists(sess.index_path), 'F5 Kodi closes: buffer and index stay')
    set_rate(1)                                 # 8 x 1 MB/s: anything fast below came from the buffer
    mgr, srv = start_kodi()
    sess = mgr.buffer_session(sess.id)
    check(sess is not None and sess.kept and sess.parked and sess.full() and sess.play_time == 754.0
          and sess.filled()[0] == kept_ahead, 'F5 Kodi starts: the kept buffer is back (%.0f MB from 12:34)' % (
              sess.filled()[0] / MB if sess else 0))
    got, n, dt = read_range(url, 0, 2 * MB - 1)
    check(got == source_sha(VIDEO, 0, 2 * MB) and sess.anchors == 0 and sess.kept and sess.filled()[0] == kept_ahead,
          'F6 resuming reads the header first: from the cloud, kept data untouched')
    got, n, dt = read_range(url, 40 * MB, 200 * MB - 1)
    check(got == source_sha(VIDEO, 40 * MB, 160 * MB) and dt < 5,
          'F6 then from 40 MB: 160 MB straight from the kept buffer in %.1fs (the cloud would take ~20s)' % dt)
    check(not sess.kept and sess.anchors == 1 and sess.anchored_at == 40 * MB + kept_ahead,
          'F6 and the read-ahead goes on from the end of the kept data (%.0f MB)' % (sess.anchored_at / MB))
    b = client.status()['buffers'][0]
    text = service.ahead_text(b)
    check(service.playing_buffer([b], url) is b and 'about' in text[1] and ('GB' in text[2] or 'MB' in text[2]),
          'F7 paused: corner shows "%s" / "%s"' % (text[1], text[2]))

    print('  (Kodi is killed while the buffer fills)')
    set_rate(8)
    time.sleep(0.6)
    crash = os.path.join(WORK, 'crash')
    os.makedirs(crash)
    with sess.ring.cond:                        # the files exactly as they are at one instant
        writing = not sess.ring.frozen and sess.running()
        real_total = sess.ring.total
        shutil.copyfile(sess.path, os.path.join(crash, os.path.basename(sess.path)))
        shutil.copyfile(sess.index_path, os.path.join(crash, os.path.basename(sess.index_path)))
    xbmcaddon.SETTINGS['download_path'] = crash
    try:
        mgr2 = Manager()
    finally:
        xbmcaddon.SETTINGS['download_path'] = dl_dir
    again = mgr2.buffer_session(sess.id)
    ring = again.ring if again else None
    bad, claimed = 0, 0
    if ring is not None:
        floor = ring.total - ring.capacity
        for s in ring.stretches:
            first, end = s[0] + max(0, floor - s[1]), s[0] + s[2]
            p = first
            while p < end:
                data = ring.read(p, min(8 * MB, end - p))
                if not data:
                    break
                claimed += len(data)
                bad += data != source_bytes(VIDEO, p, len(data))
                p += len(data)
    check(writing and ring is not None and ring.total >= real_total and claimed > 100 * MB and not bad,
          'F8 restored mid-write: %d MB still trusted, all of it correct (%d bad blocks)' % (claimed // MB, bad))
    mgr2.shutdown()

    mgr.buffer_tick(url, 5000.0, 5400.0)       # played on to 1:23:20 of 1:30:00, then stopped
    time.sleep(bufstream.IDLE_STOP + 0.5)
    mgr.buffer_tick('')
    check(mgr.buffer_session(sess.id) is None and no_buffer_files(dl_dir),
          'F9 stopped near the end: the buffer and its index are deleted')

    print('\nE. Pre-buffer')
    ep = 'Show.S01E01.avi'
    set_rate(4)                                 # ~8 s to fill: time to look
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
    check(rows and '[pre-buffering' in rows[0][0] and 'pick=buffer' in rows[0][2] and 'fid=fss' in rows[0][2],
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
    time.sleep(bufstream.IDLE_STOP + 0.5)
    mgr.buffer_tick('')
    check(mgr.buffer_session(pre.id) is pre and pre.parked and not pre.running() and not mgr.buffer_events(),
          'E2 kept while waiting to be played, read-ahead parked (no connections held); told once')
    set_rate(2)                                 # slow cloud: 8 x 2 MB/s
    res = client.cmd('buffer_start', id='e1', name=ep, size=SIZE)
    check(res['reused'] and res['sid'] == pre.id, 'E3 playing the pre-buffered file reuses its buffer')
    url = client.buffer_url(pre.id, ep)
    got, n, dt = read_range(url, 0, 200 * MB - 1)
    check(got == source_sha(VIDEO, 0, 200 * MB) and dt < 6,
          'E3 first 200 MB play straight from the pre-buffer: %.1fs (the cloud would need ~13s)' % dt)
    check(pre.anchors == 2 and pre.anchored_at == 256 * MB, 'E3 and the read-ahead goes on from its end (256 MB)')
    time.sleep(3)
    got, n, dt = read_range(url, 500 * MB, 520 * MB - 1)
    check(got == source_sha(VIDEO, 500 * MB, 20 * MB) and pre.anchors == 3 and pre.anchored_at == 500 * MB,
          'E4 far seek: read-ahead moves to 500 MB at once')
    kept = pre.stretch_at(210 * MB)
    got, n, dt = read_range(url, 210 * MB, 220 * MB - 1)
    check(kept is not None and got == source_sha(VIDEO, 210 * MB, 10 * MB) and pre.anchors == 3,
          'E4 pre-buffered data is not wiped by the seek: 210 MB still reads from the buffer (%.2fs)' % dt)
    deadline = time.time() + 30
    while time.time() < deadline and pre.stretch_at(100 * MB) is not None:
        time.sleep(0.25)
    gone, still = pre.stretch_at(100 * MB), pre.stretch_at(230 * MB)
    check(gone is None and still is not None and pre.window()[1] > 520 * MB,
          'E5 as new data arrives, the oldest part goes first (100 MB gone, 230 MB still there, new data from 500 MB)')
    res = client.cmd('buffer_start', id='e2', name='Show.S01E02.avi', size=SIZE, prefill=True)
    check(mgr.buffer_session(pre.id) is None and len(mgr.buffers) == 1, 'E6 pre-buffering another file replaces it')
    set_rate(8)
    rows = listing(default.downloads)
    cancel = [c for c in rows[0][3].context if c[0] == 'Cancel pre-buffer'] if rows else []
    check(cancel, 'E7 long-press on the Downloads entry offers "Cancel pre-buffer"')
    default.ARGS.clear()
    default.ARGS.update(sid=res['sid'], name='Show.S01E02.avi')
    default.action_buffer_cancel()
    check(not mgr.buffers and no_buffer_files(dl_dir) and not client.buffers(client.status())
          and xbmcgui.NOTES[-1][0] == 'Pre-buffer cancelled', 'E7 cancelled: gone from the list, buffer file deleted')

    print('\nC. Real-Debrid (mock closes every connection, like the real servers)')
    name_rd = 'Single.Movie.2025.720p.avi'
    res = client.cmd('buffer_start', id='rd:T2:0', name=name_rd, size=SIZE)
    url = client.buffer_url(res['sid'], name_rd)
    sess = session_for(res['sid'])
    got, n, dt = read_range(url, 0)
    check(got == source_sha(VIDEO), 'C1 whole Real-Debrid file correct (%.0fs)' % dt)
    check(sess.dl is not None and sess.dl.no_keepalive, 'C1 long requests used for Real-Debrid')

    print('\nG. A buffer over several files (above 3.5 GB in real use; 3 x 128 MB here)')
    bufstream.PART_MAX = 128 * MB
    xbmcaddon.SETTINGS['stream_buffer_mb'] = 384
    try:
        set_rate(8)
        res = client.cmd('buffer_start', id='v1', name=name, size=SIZE)
        sess = session_for(res['sid'])
        check(res['capacity'] == 384 * MB and sess.files == 3, 'G1 384 MB buffer laid out as 3 files')
        url = client.buffer_url(res['sid'], name)
        w = Watcher(dl_dir)
        w.start()
        got, n, dt = read_range(url, 0, rate=40 * MB)
        w.stop = True
        check(got == source_sha(VIDEO) and w.most_files == 3 and w.biggest <= 128 * MB,
              'G1 whole 600 MB file through it, wrapping across the files: correct, 3 files of at most %d MB (%.0fs)'
              % (w.biggest // MB, dt))
        client.cmd('buffer_cancel', sid=sess.id)
        res = client.cmd('buffer_start', id='v1', name=name, size=SIZE)
        sess = session_for(res['sid'])
        url = client.buffer_url(res['sid'], name)
        got, n, dt = read_range(url, 0, 300 * MB - 1)
        mgr.buffer_tick(url, 2700.0, 5400.0)
        time.sleep(bufstream.IDLE_STOP + 0.5)
        check(tick_until(lambda: sess.parked, 40) and sess.kept and sess.full(),
              'G2 stopped half-way: kept, filled on to the end of the file, read-ahead parked')
        srv.stop()
        mgr.shutdown()
        set_rate(1)
        mgr, srv = start_kodi()
        sess = mgr.buffer_session(res['sid'])
        check(sess is not None and sess.files == 3 and sess.kept and sess.full(),
              'G3 after a Kodi restart the 3-file buffer is back')
        got, n, dt = read_range(url, 250 * MB)
        check(got == source_sha(VIDEO, 250 * MB) and dt < 5,
              'G3 250 MB to the end straight from it, across the files: correct in %.1fs' % dt)
        client.cmd('buffer_cancel', sid=sess.id)
        check(no_buffer_files(dl_dir), 'G4 deleted: all 3 files and the index are gone')
    finally:
        bufstream.PART_MAX = 3584 * MB
        xbmcaddon.SETTINGS['stream_buffer_mb'] = 256
        set_rate(8)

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
