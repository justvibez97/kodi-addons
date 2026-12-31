# -*- coding: utf-8 -*-
"""A server that takes seconds to answer each request, then sends fast (seen on premiumize, 2026-12-25).

Run:  python -I tests/premiumize_downloader/test_slowanswer.py [scenario ...] [--engine=FILE] [--seconds=N]

Every byte is checked: the server makes them up from their position, the sink compares.
Without a scenario all of them run, each in its own process at the same time.
"""
import hashlib
import importlib.util
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader', 'resources', 'lib', 'pmdl', 'engine.py')
MB = 1024 * 1024
BLOCK = 64 * 1024
TILE = b''.join(hashlib.sha256(b'%d' % i).digest() for i in range(BLOCK // 32)) * 3


def data_at(pos, n):
    """n (<= 64 KB) bytes that depend on the position: the tile, shifted a little more every 64 KB."""
    out = b''
    while n:
        block, off = divmod(pos, BLOCK)
        k = min(n, BLOCK - off)
        a = (block * 7919) % BLOCK + off
        out += TILE[a:a + k]
        pos, n = pos + k, n - k
    return out


class S(object):
    size = 64 * 1024 * MB
    wait = (6.0, 7.0)               # seconds before each answer
    line = 33 * MB                  # all connections together
    per_conn = 9 * MB
    lame = 0.0                      # chance that a reply comes at a quarter of the speed
    cut = 0.0                       # chance that a reply is cut off midway
    hangup = 60.0                   # like nginx: a reader that stops for this long is dropped
    requests = 0
    hangups = 0
    close = False                   # like Real-Debrid: one request per connection
    lock = threading.Lock()
    free_at = 0.0


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        a, b = self.headers['Range'].split('=')[1].split('-')
        a, b = int(a), min(int(b), S.size - 1) if b else S.size - 1
        if b > a:
            with S.lock:
                S.requests += 1
            time.sleep(random.uniform(*S.wait))
        self.connection.settimeout(S.hangup)
        self.send_response(206)
        self.send_header('Content-Range', 'bytes %d-%d/%d' % (a, b, S.size))
        self.send_header('Content-Length', str(b - a + 1))
        if S.close:
            self.send_header('Connection', 'close')
            self.close_connection = True
        self.end_headers()
        cut = a + random.randint(MB, 8 * MB) if random.random() < S.cut else None
        per_conn = S.per_conn / (4.0 if random.random() < S.lame else 1.0)
        t0, sent = time.time(), 0
        while a <= b:
            if cut is not None and a >= cut:
                self.close_connection = True
                self.connection.close()
                return
            n = min(BLOCK, b - a + 1)
            with S.lock:                # the shared line
                now = time.time()
                S.free_at = max(S.free_at, now - 0.05) + n / float(S.line)
                pause = S.free_at - now
            time.sleep(max(0, pause, sent / per_conn - (now - t0)))
            try:
                self.wfile.write(data_at(a, n))
            except TimeoutError:
                S.hangups += 1
                self.close_connection = True
                return
            except OSError:
                self.close_connection = True
                return
            a, sent = a + n, sent + n


class CheckSink(object):
    """Compares everything with what the server should have sent; can be slow like a bad drive."""

    def __init__(self, rate=None):
        self.offset, self.bad, self.rate = 0, 0, rate
        self.waiting = False
        self.closed_until = 0.0         # like a stream buffer that is full while the player is paused
        self.holds, self.plays, self.since = None, 0, time.time()   # ...or that a player empties at its own pace

    def played(self):
        return min(self.offset, (time.time() - self.since) * self.plays)

    def wait_room(self, n, stop=None):
        while (time.time() < self.closed_until or self.holds and self.offset + n > self.holds + self.played()) \
                and not (stop is not None and stop.is_set()):
            self.waiting = True
            time.sleep(0.05)
        self.waiting = False

    def reset(self):
        self.offset = 0

    def write(self, data):
        for i in range(0, len(data), BLOCK):
            part = data[i:i + BLOCK]
            if part != data_at(self.offset, len(part)):
                self.bad += 1
            self.offset += len(part)
        if self.rate:
            time.sleep(len(data) / float(self.rate))

    def close(self):
        pass


def load(path):
    spec = importlib.util.spec_from_file_location('engine', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def serve():
    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    srv.handle_error = lambda *a: None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return 'http://127.0.0.1:%d/f' % srv.server_address[1]


def download(engine, seconds, conns=8, ram=192 * MB, rate=None, size=None, stream=False, during=None,
             spill=512 * MB, spill_dir=None):
    """Returns (finished, MB/s after the first 15 s, peak RAM in MB, sink, downloader, seconds used)."""
    S.size = size or S.size
    url, sink, logs = serve(), CheckSink(rate), []
    if stream:
        del_wait = None
    else:
        sink.wait_room_unused, del_wait = None, True
    kw = {}
    if hasattr(engine, 'SpillFile') and spill and not stream:      # as the manager does for downloads
        kw['spill'] = engine.SpillFile(spill_dir or os.path.join(
            tempfile.gettempdir(), 'pmdl-test-%d.ahead' % os.getpid()), spill)
    d = engine.Downloader(lambda refresh: url, sink, size=S.size, connections=conns, max_buffer=ram,
                          log=logs.append, stream=stream, **kw)
    if del_wait:
        d._sink_wait = None
    t = threading.Thread(target=d.run, daemon=True)
    t.start()
    t0, at15, peak, last, longest, gap = time.time(), None, 0, 0, 0.0, time.time()
    while t.is_alive() and time.time() - t0 < seconds:
        time.sleep(0.1)
        now = time.time() - t0
        with d.cond:
            peak = max(peak, sum(s.recv - s.start for s in d.segments) - getattr(d, '_spilled', 0))
        if at15 is None and now >= 15:
            at15 = (now, sink.offset)
        if during:
            during(now, d, sink)
    used = time.time() - t0
    done = not t.is_alive() and d.state == 'done'
    speed = (sink.offset - at15[1]) / (used - at15[0]) / MB if at15 and used > at15[0] + 1 else sink.offset / used / MB
    d.stop()
    t.join(5)
    d.logs = logs
    d.left_behind = bool(kw) and os.path.exists(kw['spill'].path)
    return done, speed, peak / MB, sink, d, used


def show(name, ok, text):
    print('%-9s %-4s %s' % (name, 'ok' if ok else 'FAIL', text), flush=True)
    return ok


def scenario(name, engine, seconds):
    random.seed(name)
    if name == 'speed':             # the disc file: 8 connections, 192 MB
        done, speed, peak, sink, d, _ = download(engine, seconds)
        return show(name, sink.bad == 0 and speed >= 18 and peak <= 192 + 12 + 4 and not S.hangups,
                    '%.1f MB/s of 33 (want 18+), peak RAM %d MB, %d requests, %d taken over, %d bad blocks' % (
                        speed, peak, S.requests, d.takeovers, sink.bad))
    if name == 'four':              # 4 connections
        done, speed, peak, sink, d, _ = download(engine, seconds, conns=4)
        return show(name, sink.bad == 0 and speed >= 14 and peak <= 192 + 24 + 4,
                    '%.1f MB/s of 33 (want 14+), peak RAM %d MB, %d bad blocks' % (speed, peak, sink.bad))
    if name == 'fast':              # a normal server: nothing may change
        S.wait = (0.05, 0.3)
        done, speed, peak, sink, d, _ = download(engine, min(seconds, 35))
        return show(name, sink.bad == 0 and speed >= 27 and peak <= 192 + 16,
                    '%.1f MB/s of 33 (want 27+), peak RAM %d MB, %d bad blocks' % (speed, peak, sink.bad))
    if name in ('uneven', 'evening', 'nospace', 'slowspill'):
        # 2026-12-31: answers after 1-5 s and now and then a slow connection. The others filled the
        # RAM and then waited for its piece. nospace: the temporary file can't be written.
        S.wait, S.lame, S.line, S.per_conn = (1.0, 5.0), 0.12, 36 * MB, 12 * MB
        kw = {}
        if name == 'nospace':
            kw['spill_dir'] = os.path.join(tempfile.gettempdir(), 'no-such-folder', 'x.ahead')
        if name == 'slowspill' and hasattr(engine, 'SpillFile'):
            put = engine.SpillFile.put
            engine.SpillFile.put = lambda self, data: (time.sleep(len(data) / (20.0 * MB)), put(self, data))[1]
        if name == 'evening':
            S.cut = 0.1
            kw['size'] = 900 * MB + 12345
        done, speed, peak, sink, d, used = download(engine, 110 if name == 'evening' else seconds, **kw)
        moved = getattr(d, '_spill_total', 0) // MB
        ok = sink.bad == 0 and peak <= 192 + 12 + 4 and not d.left_behind and d.error is None
        if name == 'evening':
            ok = ok and done and sink.offset == S.size
        if name in ('nospace', 'slowspill'):
            ok = ok and any('off, ' in x for x in d.logs)
        return show(name, ok, '%.1f MB/s of 36, peak RAM %d MB, %d MB over the temporary file, complete=%s, '
                    '%d bad blocks, file left behind: %s' % (speed, peak, moved, done, sink.bad, d.left_behind))
    if name == 'small':             # small files (a disc has many): one wait each, not a tug of war
        size = 3 * MB // 2
        done, speed, peak, sink, d, used = download(engine, 40, size=size)
        return show(name, done and sink.bad == 0 and sink.offset == size and used < 8.5,
                    '1.5 MB in %.1f s (want < 8.5), %d requests' % (used, S.requests))
    if name == 'end':               # to the last byte, with replies cut off
        S.cut = 0.15
        size = 700 * MB + 12345
        done, speed, peak, sink, d, used = download(engine, 110, size=size)
        return show(name, done and sink.bad == 0 and sink.offset == size,
                    '700 MB complete=%s in %.0f s with cut replies, %d bad blocks, %d requests' % (
                        done, used, sink.bad, S.requests))
    if name == 'drive':             # a slow drive: RAM must hold, and answered requests must not be dropped
        S.hangup = 45.0
        done, speed, peak, sink, d, _ = download(engine, max(seconds, 60), rate=5 * MB)
        return show(name, sink.bad == 0 and speed >= 4 and peak <= 192 + 12 + 4,
                    '%.1f MB/s to a 5 MB/s drive, peak RAM %d MB, %d dropped by the server, %d bad blocks' % (
                        speed, peak, S.hangups, sink.bad))
    if name == 'stream':            # Play now: the player waits for the first bytes, then keeps being fed
        first, stalls = [], [0.0, 0]

        def during(now, d, sink):
            if sink.offset and not first:
                first.append(now)
            if now > 20 and sink.offset == stalls[1]:
                stalls[0] += 0.1
            stalls[1] = sink.offset
        done, speed, peak, sink, d, _ = download(engine, seconds, stream=True, during=during)
        return show(name, sink.bad == 0 and first and first[0] < 9 and speed >= 15,
                    'first data after %.1f s, then %.1f MB/s (want 15+), %d taken over, %d bad blocks' % (
                        first[0] if first else -1, speed, d.takeovers, sink.bad))
    if name == 'paused':            # a full stream buffer (player paused) for longer than the server waits
        S.hangup = 30.0
        state = {}

        def during(now, d, sink):
            if now > 12 and 'p' not in state:
                state['p'] = sink.closed_until = time.time() + 55
            if 'p' in state and time.time() > state['p'] and 'at' not in state:
                state['at'] = (time.time(), sink.offset)
        done, speed, peak, sink, d, _ = download(engine, 95, stream=True, during=during)
        t, off = state.get('at', (time.time(), 0))
        after = (sink.offset - off) / max(1.0, time.time() - t) / MB
        return show(name, sink.bad == 0 and after >= 8 and d.error is None,
                    '%.1f MB/s after a 55 s pause (want 8+), %d dropped by the server, %d bad blocks, error %s' % (
                        after, S.hangups, sink.bad, d.error))
    if name in ('full', 'fullslow'):    # the buffer on the drive is full while the film plays: hardly any RAM needed
        S.close = name == 'full'
        if S.close:
            S.wait = (0.3, 0.6)
        late, low, filled = [0], [1e18], []

        def during(now, d, sink):
            sink.holds, sink.plays = 300 * MB, 11 * MB
            ahead = (sink.offset - sink.played()) // MB
            if ahead >= 285 and not filled:
                filled.append(now)
            if filled:
                low[0] = min(low[0], ahead)
            if filled and now > filled[0] + 18:     # what was on its way by then has arrived
                with d.cond:
                    late[0] = max(late[0], sum(s.recv - s.start for s in d.segments) // MB)
        done, speed, peak, sink, d, _ = download(engine, max(seconds, 55 if S.close else 90), conns=12 if S.close else 8, stream=True,
                                                 during=during)
        most = 70 if S.close else 100
        return show(name, sink.bad == 0 and 0 < late[0] <= most and low[0] >= 200,
                    'buffer full after %d s; from then on up to %d MB in RAM (want <= %d) and at least %d MB ahead '
                    'of the player, %d dropped by the server, %d bad blocks' % (
                        filled[0] if filled else -1, late[0], most, low[0], S.hangups, sink.bad))
    if name == 'changes':           # the server turns slow, then normal again
        S.wait = (0.05, 0.2)
        seen = []

        def during(now, d, sink):
            S.wait = (5.0, 6.0) if 12 < now < 45 else (0.05, 0.2)
            if int(now) in (11, 44, 69) and (not seen or seen[-1][0] != int(now)):
                seen.append((int(now), getattr(d, 'answer_time', 0) > 1, d.chunk // MB))
        done, speed, peak, sink, d, _ = download(engine, 70, during=during)
        return show(name, sink.bad == 0 and [x[1] for x in seen] == [False, True, False] and peak <= 192 + 16,
                    'slow mode at 11/44/69 s: %s, peak RAM %d MB, %d bad blocks' % (seen, peak, sink.bad))
    raise SystemExit('unknown scenario ' + name)


ALL = ('speed', 'four', 'fast', 'uneven', 'evening', 'nospace', 'slowspill', 'small', 'end', 'drive', 'stream', 'paused', 'full', 'fullslow', 'changes')


def main():
    opts = dict(a[2:].split('=', 1) for a in sys.argv[1:] if a.startswith('--'))
    names = [a for a in sys.argv[1:] if not a.startswith('--')]
    if len(names) == 1:
        return 0 if scenario(names[0], load(opts.get('engine', ENGINE)), float(opts.get('seconds', 60))) else 1
    procs = [subprocess.Popen([sys.executable, '-I', os.path.abspath(__file__), n] + [a for a in sys.argv[1:] if a.startswith('--')])
             for n in names or ALL]
    bad = sum(1 for p in procs if p.wait() != 0)
    print('\nFAILURES: %d' % bad)
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
