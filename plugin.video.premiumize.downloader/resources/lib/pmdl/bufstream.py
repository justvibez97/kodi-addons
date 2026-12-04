# -*- coding: utf-8 -*-
""""Stream with buffer": play a cloud file through a rolling buffer file.

The multi-connection engine reads ahead of the player into an
:class:`engine.RingBuffer`: one file of at most ``capacity`` bytes (under
4 GB, so FAT32 drives work), deleted when playback stops.

The read-ahead starts where the player first asks, or at the start of the
file for a pre-buffer. A read outside the buffer is served straight from the
cloud, so a quick look elsewhere (a player reading an MKV index at the end of
the file) costs nothing. If the player keeps reading there, it was a real
seek and the read-ahead starts a new stretch at the new place; what was read
before stays in the buffer until the new data wraps around over it (see
``server._pump_buffered``).
"""
import os
import threading
import time
import uuid

from . import engine

MB = engine.MB
FAT32_SAFE = 4096 * MB - 64 * MB    # largest buffer file: FAT32 can't hold 4 GB
MIN_CAPACITY = 256 * MB
SPACE_MARGIN = 256 * MB
PREFIX = '.debrid-stream-'
IDLE_CLOSE = 20.0                   # seconds with no reader (and not playing) before a buffer is dropped


def capacity_for(wanted, free, fat32_limit=None):
    """Buffer size to use: what the user picked, within the drive's free space and FAT32's limit."""
    cap = min(int(wanted), FAT32_SAFE)
    if fat32_limit:
        cap = min(cap, int(fat32_limit) - 64 * MB)
    if free is not None:
        cap = min(cap, int(free) - SPACE_MARGIN)
    cap -= cap % (1 * MB)
    return cap if cap >= MIN_CAPACITY else 0


def remove_leftovers(folder):
    """Delete buffer files a crash or a killed Kodi left behind."""
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if name.startswith(PREFIX) and name.endswith('.buf'):
            try:
                os.remove(os.path.join(folder, name))
                removed += 1
            except OSError:
                pass
    return removed


class Session(object):
    """One file being played through a buffer. Thread-safe."""

    def __init__(self, file_id, name, size, folder, capacity, link_fn, connections=8,
                 service='premiumize', max_buffer=192 * MB, log=None, prefill=False):
        self.id = uuid.uuid4().hex[:12]
        self.file_id = file_id
        self.name = name
        self.size = int(size)
        self.folder = folder
        self.capacity = int(capacity)
        self.connections = connections
        self.service = service
        self.max_buffer = max_buffer
        self.log = log or (lambda msg: None)
        self._link_fn = link_fn         # refresh -> (url, most connections allowed or 0)
        self._link = None
        self.allowed = 0
        self.lock = threading.RLock()
        self.path = os.path.join(folder, '%s%s.buf' % (PREFIX, self.id))
        self.ring = None
        self.dl = self.thread = None
        self.anchors = 0
        self.anchored_at = None
        self.readers = 0
        self.last_active = time.time()
        self.closed = False
        self.error = None
        self.prefill = prefill          # pre-buffered and not played yet: kept until played or replaced
        self.announced = False          # "pre-buffer ready" shown
        self.meta = {}                  # where the file is in the cloud (fid, path), to play it from Downloads

    def target(self):
        """How much a pre-buffer fills: the buffer, or the rest of the file if that is smaller."""
        start = self.anchored_at or 0
        return max(1, min(self.capacity, self.size - start))

    def snapshot(self):
        have, full = self.filled()
        target = self.target()
        return {'sid': self.id, 'id': self.file_id, 'name': self.name, 'size': self.size,
                'capacity': self.capacity, 'target': target, 'have': min(have, target), 'full': full,
                'prefill': self.prefill, 'speed': 0 if full else self.speed(), 'playing': self.readers > 0,
                'error': str(self.error) if self.error is not None else None, 'meta': dict(self.meta)}

    # ------------------------------------------------------------ cloud link

    def link(self, refresh=False):
        cached = self._link
        if cached and not refresh and time.time() - cached[1] < 1800:
            return cached[0]
        url, allowed = self._link_fn(refresh)
        self._link = (url, time.time())
        self.allowed = allowed or 0
        return url

    # ------------------------------------------------------------ the buffer

    def started(self):
        return self.ring is not None

    def window(self):
        """(first, end) of the stretch being read ahead; end is exclusive."""
        ring = self.ring
        return ring.window() if ring is not None else (0, 0)

    def stretch_at(self, pos):
        ring = self.ring
        return ring.stretch_at(pos) if ring is not None else None

    def running(self):
        dl = self.dl
        return dl is not None and dl.state in ('idle', 'starting', 'running')

    def speed(self):
        dl = self.dl
        return dl.stats()['speed'] if dl is not None else 0

    def filled(self):
        """(bytes of the newest stretch in the buffer, whether it is as full as it gets)."""
        ring, dl = self.ring, self.dl
        if ring is None:
            return 0, False
        have = ring.filled()
        full = (dl is not None and dl.state == 'done') or (ring.waiting and have > 0)
        return have, full

    def anchor(self, pos):
        """Read ahead from ``pos``, as a new stretch of the buffer.

        The previous stretch stops growing but stays readable until new
        data wraps around over it.
        """
        with self.lock:
            if self.closed:
                raise engine.Stopped()
            old_dl = self.dl
            if self._link is None:
                self.link()             # also learns how many connections the service allows
            connections = self.connections
            if 2 <= self.allowed < connections:
                connections = self.allowed
            if self.ring is None:
                self.ring = engine.RingBuffer(self.path, self.capacity)
            if old_dl is not None:
                old_dl.stop()           # its writes are dropped from here on
            was = self.ring.window()
            writer = self.ring.new_writer(pos)
            dl = engine.Downloader(self.link, writer, size=self.size, connections=connections,
                                   max_buffer=self.max_buffer, service=self.service, log=self.log,
                                   stream=True)
            thread = threading.Thread(target=self._run, args=(dl,), name='pmdl-buffer')
            thread.daemon = True
            self.dl, self.thread = dl, thread
            self.anchors += 1
            self.anchored_at = int(pos)
            self.error = None
            thread.start()
        if old_dl is not None:
            self.log('read-ahead moves to %s (buffer had %s-%s)' % (_mb(pos), _mb(was[0]), _mb(was[1])))
        else:
            self.log('buffer starts at %s (%s, %d connections)' % (_mb(pos), _mb(self.capacity), connections))

    def _run(self, dl):
        try:
            dl.run()
        except engine.DownloadError as exc:
            if dl is self.dl:
                self.error = exc
                self.log('buffer stopped: %s' % exc)
        except Exception as exc:  # never let it die silently
            if dl is self.dl:
                self.error = engine.DownloadError('Buffer crashed: %r' % exc)
                self.log('buffer crashed: %r' % exc)

    def read(self, pos, n):
        ring = self.ring
        data = ring.read(pos, n) if ring is not None else None
        if data:
            self.last_active = time.time()
        return data

    def advance(self, pos):
        ring = self.ring
        if ring is not None:
            ring.advance(pos)

    # ------------------------------------------------------------ readers

    def reader_enter(self):
        with self.lock:
            self.readers += 1
            self.prefill = False        # it is being played now
            self.last_active = time.time()

    def reader_exit(self):
        with self.lock:
            self.readers = max(0, self.readers - 1)
            self.last_active = time.time()

    def idle_for(self):
        with self.lock:
            return 0.0 if self.readers else time.time() - self.last_active

    def close(self, wait=0.0):
        """Stop reading ahead and delete the buffer file."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            dl, thread, ring = self.dl, self.thread, self.ring
            self.dl = self.thread = self.ring = None
        if dl is not None:
            dl.stop()

        def cleanup():
            if thread is not None:
                thread.join(30)
            if ring is None:
                return
            ring.close()
            for _ in range(20):
                try:
                    os.remove(ring.path)
                    return
                except FileNotFoundError:
                    return
                except OSError:
                    time.sleep(0.5)     # Windows: a reader still has it open

        t = threading.Thread(target=cleanup, name='pmdl-buffer-cleanup')
        t.daemon = True
        t.start()
        if wait:
            t.join(wait)
        self.log('buffer closed')


def _mb(n):
    return '%d MB' % (int(n) // MB)
