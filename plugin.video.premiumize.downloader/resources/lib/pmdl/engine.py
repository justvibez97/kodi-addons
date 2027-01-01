# -*- coding: utf-8 -*-
"""Multi-connection, strictly ordered HTTP(S) downloader.

No Kodi imports, so it can be tested on any PC.

How it works
------------
* The file is pulled over N persistent connections, each fetching its own
  byte range ("segment").
* Bytes are written to disk strictly in order. The file on disk is
  therefore always a valid prefix of the finished file, which gives:
    - reliable resume (file size == bytes done),
    - no pre-allocation or sparse files (Android FUSE, exFAT and NTFS
      drives handle those badly),
    - a file that can be played while it is still downloading.
* Segments that finish ahead of the write position wait in RAM, capped
  at ``max_buffer``. The segment at the write position is flushed as its
  bytes arrive.
* A connection with nothing left to fetch takes over the second half of
  the largest remaining segment, so every connection stays busy until
  the last byte and the end of the download doesn't slow to a trickle.
* A server that takes seconds to answer each request gets fewer, longer
  requests, sent early: the waiting then overlaps the downloading. An
  answered request whose bytes don't fit in RAM yet is simply not read.
"""
import collections
import errno
import http.client
import os
import socket
import ssl
import threading
import time
import urllib.parse

MB = 1024 * 1024
BLOCK = 256 * 1024            # network read size
USER_AGENT = 'Kodi-DebridDownloader/1.1'
RESUME_SAFETY = 1 * MB        # re-fetch the tail of a partial file on resume
DRAIN_LIMIT = 512 * 1024      # read and discard up to this much to keep a connection alive
REUSE_IDLE = 15.0             # a connection unused for longer than this is opened anew
STREAM_TIMEOUT = 15           # streaming: give up on a silent connection this soon...
STREAM_BACKOFF = 5.0          # ...and never wait longer than this before trying again
SLOW_ANSWER = 1.0             # a server that needs longer than this to answer a request is a slow one
FULL_RECENTLY = 5.0           # a stream buffer that was full this recently counts as full
SPILL_BLOCKS = 16             # blocks moved to the temporary file at a time (4 MB): the head piece comes first
HOLD = 20.0                   # aim: an answered request waits no longer than this for room in RAM

_SSL_CTX = None


def _ssl_context():
    global _SSL_CTX
    if _SSL_CTX is None:
        _SSL_CTX = ssl.create_default_context()
    return _SSL_CTX


def _backoff_delay(failures):
    return min(30.0, 0.5 * (2 ** min(max(failures, 1), 6)))


class DownloadError(Exception):
    """A download problem. ``permanent`` errors are not retried."""

    def __init__(self, message, permanent=False, code=None):
        Exception.__init__(self, message)
        self.permanent = permanent
        self.code = code


class LinkExpired(DownloadError):
    pass


class Throttled(DownloadError):
    pass


class Stopped(Exception):
    pass


def disk_error_message(exc, path=''):
    """Turn an OSError raised while writing into a message a person can act on."""
    code = getattr(exc, 'errno', None)
    if code == errno.ENOSPC:
        return 'The drive is full.'
    if code == errno.EFBIG:
        return ('This drive can\'t hold files over 4 GB (it is probably FAT32). '
                'Reformat it as exFAT or NTFS, or pick another folder.')
    if code in (errno.EACCES, errno.EPERM, errno.EROFS):
        return ('Kodi isn\'t allowed to write to %s. On the Shield: Settings > Apps > Kodi > '
                'Permissions > Files and media > Allow management of all files.' % (path or 'this folder'))
    return 'Disk error: %s' % exc


# --------------------------------------------------------------------------- HTTP


def _split_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ('http', 'https'):
        raise DownloadError('Unsupported link: %s' % parts.scheme, permanent=True)
    path = parts.path or '/'
    # http.client only sends ASCII; quote anything that is not already quoted.
    path = urllib.parse.quote(path, safe="/%:@&=+$,;~!*'()")
    if parts.query:
        path += '?' + urllib.parse.quote(parts.query, safe="/%:@&=+$,;~!*'()?")
    return parts.scheme, parts.netloc, path


class Connection(object):
    """One keep-alive HTTP(S) connection that can be reused for many ranges."""

    def __init__(self, timeout=30):
        self.timeout = timeout
        self.conn = None
        self.key = None
        self.resp = None
        self.gen = 0            # bumped by the engine to make every connection start fresh
        self.used = 0.0         # when it last carried anything
        # The socket itself: http.client lets go of it when a reply says "Connection: close"
        # (Real-Debrid's always do), and closing then waits for any read in progress, which a
        # stalled server can hold for a long time. Shutting the socket down ends such a read now.
        self.raw = None

    def close(self):
        conn, self.conn, self.resp = self.conn, None, None
        raw, self.raw = self.raw, None
        for sock in (raw, conn.sock if conn is not None else None):
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        if raw is not None:
            # On Windows a shutdown doesn't wake a read already waiting; closing the handle
            # does. (A reply's file object keeps the socket "open" for close(), hence _real_close.)
            try:
                getattr(raw, '_real_close', raw.close)()
            except OSError:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _connect(self, scheme, netloc):
        if scheme == 'https':
            return http.client.HTTPSConnection(netloc, timeout=self.timeout, context=_ssl_context())
        return http.client.HTTPConnection(netloc, timeout=self.timeout)

    def get(self, url, start=None, end=None):
        """Send a GET (optionally ranged; ``end`` inclusive) and return the response."""
        scheme, netloc, path = _split_url(url)
        headers = {'User-Agent': USER_AGENT, 'Accept-Encoding': 'identity'}
        if start is not None:
            headers['Range'] = 'bytes=%d-%s' % (start, '' if end is None else end)
        for attempt in (1, 2):
            conn = self.conn
            # A connection left idle (the buffer was full, the player paused) may be gone without
            # a word: the router forgot it, or the Wi-Fi reconnected. A request on it then hangs
            # until the timeout, on every connection at once. A new one costs a fraction of a second.
            if conn is None or self.key != (scheme, netloc) or time.time() - self.used > REUSE_IDLE:
                self.close()
                conn = self.conn = self._connect(scheme, netloc)
                self.key = (scheme, netloc)
                fresh = True
            else:
                fresh = False
            try:
                # Local reference: stop() may close self.conn from another thread.
                conn.request('GET', path, headers=headers)
                self.raw = conn.sock
                self.resp = conn.getresponse()
                self.used = time.time()
                return self.resp
            except (http.client.HTTPException, OSError, AttributeError) as exc:
                self.close()
                # A reused keep-alive connection may have been closed by the
                # server while idle: retry once on a fresh one.
                if fresh or attempt == 2:
                    raise DownloadError('Connection failed: %s' % exc)
        raise DownloadError('Connection failed')

    def finish_response(self):
        """Make the connection reusable, or close it if too much is unread."""
        resp = self.resp
        self.resp = None
        if resp is None:
            return
        self.used = time.time()
        try:
            left = resp.length
            if left is None or left > DRAIN_LIMIT or resp.will_close:
                self.close()
                return
            while left > 0:
                data = resp.read(min(left, BLOCK))
                if not data:
                    break
                left -= len(data)
        except (http.client.HTTPException, OSError):
            self.close()


def check_status(resp):
    status = resp.status
    if status in (200, 206):
        return
    if status in (401, 403, 404, 410):
        raise LinkExpired('Link rejected (HTTP %d)' % status, code=status)
    if status in (429, 503):
        raise Throttled('Server is busy (HTTP %d)' % status, code=status)
    if status == 416:
        raise DownloadError('Server rejected the byte range (HTTP 416)', code=status)
    raise DownloadError('HTTP %d %s' % (status, resp.reason), code=status)


def probe(url, timeout=30, max_redirects=6):
    """Follow redirects and find the file size and whether ranges work.

    Returns ``(final_url, size or None, ranges_supported)``.
    """
    conn = Connection(timeout)
    try:
        for _ in range(max_redirects):
            resp = conn.get(url, 0, 0)
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.getheader('Location')
                conn.close()
                if not location:
                    raise DownloadError('Redirect without a location')
                url = urllib.parse.urljoin(url, location)
                continue
            check_status(resp)
            if resp.status == 206:
                crange = resp.getheader('Content-Range') or ''
                size = None
                if '/' in crange:
                    total = crange.rsplit('/', 1)[1].strip()
                    if total.isdigit():
                        size = int(total)
                return url, size, True
            length = resp.getheader('Content-Length')
            return url, int(length) if length and length.isdigit() else None, False
        raise DownloadError('Too many redirects')
    finally:
        conn.close()


# --------------------------------------------------------------------------- sinks


class FileSink(object):
    """Append-only file writer used for ``<name>.part`` files.

    Unbuffered on purpose: once :meth:`write` returns, the bytes are in the
    OS and can be read back through another handle (play while downloading).
    """

    def __init__(self, path, resume=True):
        self.path = path
        offset = 0
        if resume and os.path.exists(path):
            offset = max(0, os.path.getsize(path) - RESUME_SAFETY)
        mode = 'r+b' if offset and os.path.exists(path) else 'wb'
        self.f = open(path, mode, buffering=0)
        if offset:
            self.f.truncate(offset)
            self.f.seek(offset)
        self.offset = offset

    def reset(self):
        self.f.seek(0)
        self.f.truncate(0)
        self.offset = 0

    def write(self, data):
        view = memoryview(data)
        while view:
            n = self.f.write(view)
            if not n:
                raise OSError(errno.EIO, 'write returned 0')
            view = view[n:]
        self.offset += len(data)

    def close(self):
        try:
            try:
                os.fsync(self.f.fileno())
            except OSError:
                pass
        finally:
            self.f.close()


class Spilled(object):
    """Stands in for a block of a piece that waits in the :class:`SpillFile` instead of in RAM."""
    __slots__ = ('slot', 'size')

    def __init__(self, slot, size):
        self.slot = slot
        self.size = size

    def __len__(self):
        return self.size


class SpillFile(object):
    """Holds blocks that arrived before their turn, on the drive next to the download.

    The download itself stays strictly in order: its size is what a resume, a kill of Kodi and
    playing while downloading rely on (and exFAT would fill every gap with zeros first). This
    file is scratch space: it means nothing without the running download, and goes with it.
    """

    def __init__(self, path, capacity):
        self.path = path
        self.slots = max(0, int(capacity)) // BLOCK
        self.capacity = self.slots * BLOCK
        self.f = None
        self.free = []
        self.top = 0

    @property
    def full(self):
        return not self.free and self.top >= self.slots

    def put(self, data):
        if self.f is None:
            self.f = open(self.path, 'w+b', buffering=0)
        slot = self.free[-1] if self.free else self.top
        self.f.seek(slot * BLOCK)
        view = memoryview(data)
        while view:
            n = self.f.write(view)
            if not n:
                raise OSError(errno.EIO, 'write returned 0')
            view = view[n:]
        if self.free:
            self.free.pop()
        else:
            self.top += 1
        return Spilled(slot, len(data))

    def get(self, ref):
        self.f.seek(ref.slot * BLOCK)
        out = b''
        while len(out) < ref.size:
            data = self.f.read(ref.size - len(out))
            if not data:
                raise OSError(errno.EIO, 'the temporary file is too short')
            out += data
        return out

    def release(self, ref):
        self.free.append(ref.slot)

    def close(self):
        f, self.f = self.f, None
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
            try:
                os.remove(self.path)
            except OSError:
                pass


class NullSink(object):
    """Discards data (speed tests)."""

    def __init__(self):
        self.offset = 0

    def reset(self):
        self.offset = 0

    def write(self, data):
        self.offset += len(data)

    def close(self):
        pass


class RingBuffer(object):
    """The buffer file of "Stream with buffer": the video is never saved whole.

    Everything is written to a log that wraps around the file: log position
    ``L`` lives at file offset ``L % capacity``, so the file never grows past
    ``capacity`` bytes (kept under 4 GB, so FAT32 drives work). It grows from
    empty (no pre-allocation), then wraps around and overwrites the oldest
    data.

    The log is made of *stretches*: runs of consecutive bytes of the cloud
    file, one for each place the read-ahead started (the start or a
    pre-buffer, then every far seek). Only the newest stretch is written
    (through its :class:`RingWriter`, the engine's sink). Older stretches stay
    readable until new data wraps around over them, so after a seek the data
    read earlier (or pre-buffered) goes gradually, not all at once.

    The writer waits while the buffer is full: it never overwrites the bytes
    the player is about to read, nor ``keep_behind`` bytes behind it (small
    rewinds come from the buffer). The server reports where the player reads
    with :meth:`advance`; until it does (pre-buffering), the newest stretch
    may fill the whole buffer.

    The buffer can outlive Kodi: ``journal`` is called with :meth:`state`
    before the log moves more than ``reserve`` bytes past the last saved
    state, so a saved state stays true even if Kodi is killed mid-write
    (data the next ``reserve`` bytes could overwrite counts as gone). A ring
    made from a saved ``state`` starts frozen: readable, with no writer.
    """

    def __init__(self, path, capacity, keep_behind=None, state=None, journal=None, reserve=None, files=1):
        self.path = path
        self.capacity = int(capacity)
        # Above 3.5 GB the log spans several files of equal size (FAT32 holds under 4 GB per file):
        # file ``i`` holds offsets [i * part_size, (i + 1) * part_size). One file: exactly as before.
        self.parts = max(1, int(files))
        if self.capacity % self.parts:
            raise ValueError('buffer size %d does not split into %d files' % (self.capacity, self.parts))
        self.part_size = self.capacity // self.parts
        self.paths = part_paths(path, self.parts)
        if keep_behind is None:
            keep_behind = min(self.capacity // 8, 256 * MB)
        self.keep_behind = min(int(keep_behind), self.capacity // 2)
        self.cond = threading.Condition()
        self.total = 0              # log bytes written so far
        self.stretches = []         # [first byte, log position, length], oldest first
        self.current = None         # the stretch being written
        self.reader = None          # where the player reads (None: no player yet)
        self.waiting = False        # the writer waits for the player (not a stall)
        self.closed = False
        self.frozen = False         # writes are dropped (the read-ahead is parked)
        self.journal = journal
        self.reserve = int(reserve or max(MB, min(128 * MB, self.capacity // 8)))
        if state:
            self.total = int(state['total'])
            self.stretches = [[int(a), int(b), int(c)] for a, b, c in state['stretches']]
            self.current = self.stretches[-1] if self.stretches else None
            self.reader = None if state.get('reader') is None else int(state['reader'])
            self.frozen = True
            self._prune()
            mode = 'r+b'
        else:
            mode = 'w+b'
        self.files = []
        try:
            for p in self.paths:
                self.files.append(open(p, mode, buffering=0))
        except OSError:
            for f in self.files:
                f.close()
            raise
        self.f = self.files[0]
        self.journaled = self.total     # the log may not pass this before the next journal entry

    def new_writer(self, start):
        """Start a new stretch at byte ``start``; older ones stay until overwritten."""
        with self.cond:
            stretch = [int(start), self.total, 0]
            self.stretches.append(stretch)
            self.current = stretch
            self.waiting = False
            self.frozen = False
            self._prune()
            self.cond.notify_all()
        return RingWriter(self, stretch)

    def freeze(self):
        """Take no more writes (the read-ahead is parked). A new writer starts them again."""
        with self.cond:
            self.frozen = True
            self.waiting = False
            self.cond.notify_all()

    def _state(self):
        # A writing ring may move up to ``journaled`` before saving again: count that as written.
        total = self.total if self.frozen or self.closed else max(self.total, self.journaled)
        floor = total - self.capacity
        return {'capacity': self.capacity, 'files': self.parts, 'total': total, 'reader': self.reader,
                'stretches': [list(s) for s in self.stretches if s is self.current or s[1] + s[2] > floor]}

    def state(self):
        """Where everything is, to rebuild the ring after Kodi restarts (see the class notes)."""
        with self.cond:
            return self._state()

    def coverage(self, pos):
        """(behind, ahead): intact bytes just before ``pos`` and from ``pos`` on.

        Ahead follows stretches that carry on from each other (a pre-buffer,
        then the read-ahead that continued it).
        """
        with self.cond:
            pos = int(pos)
            ahead, p = 0, pos
            for _ in range(len(self.stretches) + 1):
                s, log = self._find(p)
                if s is None:
                    break
                ahead += s[0] + s[2] - p
                p = s[0] + s[2]
            behind = 0
            if pos > 0:
                s, log = self._find(pos - 1)
                if s is not None:
                    behind = pos - (s[0] + max(0, self.total - self.capacity - s[1]))
            return behind, ahead

    def _prune(self):
        floor = self.total - self.capacity
        self.stretches = [s for s in self.stretches if s is self.current or s[1] + s[2] > floor]

    def _find(self, pos):
        """(stretch, log position) of the newest intact copy of byte ``pos``, or (None, None)."""
        floor = self.total - self.capacity
        for s in reversed(self.stretches):
            if s[0] <= pos < s[0] + s[2]:
                log = s[1] + (pos - s[0])
                return (s, log) if log >= floor else (None, None)
        return None, None

    def _limit(self):
        """How far the log may go without overwriting what the player still needs."""
        cur = self.current
        if self.reader is not None:
            s, log = self._find(self.reader)      # may be an older stretch: then that one is kept
            if s is None and cur is not None and self.reader >= cur[0]:
                s, log = cur, cur[1] + (self.reader - cur[0])   # just ahead of what is written
            if s is not None:
                return max(s[1], log - self.keep_behind) + self.capacity
        floor = cur[1] if cur is not None else self.total
        return floor + self.capacity

    def advance(self, pos):
        """The player reads at ``pos``."""
        with self.cond:
            pos = int(pos)
            if pos != self.reader:
                self.reader = pos
                self.cond.notify_all()

    def window(self):
        """(first, end) of the intact bytes of the stretch being written; end is exclusive."""
        with self.cond:
            cur = self.current
            if cur is None:
                return 0, 0
            end = cur[0] + cur[2]
            first = cur[0] + max(0, self.total - self.capacity - cur[1])
            return min(first, end), end

    def stretch_at(self, pos):
        """(first, end, is_current) of the intact stretch holding byte ``pos``, or None."""
        with self.cond:
            s, log = self._find(pos)
            if s is None:
                return None
            first = s[0] + max(0, self.total - self.capacity - s[1])
            return first, s[0] + s[2], s is self.current

    def next_start(self, pos, within, least):
        """Where intact data (at least ``least`` bytes of it) begins, up to ``within`` bytes past ``pos``; or None."""
        with self.cond:
            best = None
            for s in self.stretches:
                first = s[0] + max(0, self.total - self.capacity - s[1])
                if pos < first <= pos + within and s[0] + s[2] - first >= least and (best is None or first < best):
                    best = first
            return best

    def filled(self):
        """Bytes of the newest stretch still in the buffer."""
        first, end = self.window()
        return end - first

    def read(self, pos, n):
        """Up to ``n`` bytes at ``pos`` if they are in the buffer, else None."""
        with self.cond:
            s, log = self._find(pos)
            if s is None:
                return None
            n = min(n, s[0] + s[2] - pos)
        out = []
        handles = {}
        try:
            at, left = log, n
            while left > 0:
                part, idx = divmod(at % self.capacity, self.part_size)
                f = handles.get(part)
                if f is None:
                    f = handles[part] = open(self.paths[part], 'rb')
                f.seek(idx)
                chunk = f.read(min(left, self.part_size - idx))
                if not chunk:
                    break
                out.append(chunk)
                at += len(chunk)
                left -= len(chunk)
        except (OSError, ValueError):
            return None
        finally:
            for f in handles.values():
                f.close()
        with self.cond:
            if log < self.total - self.capacity:
                return None     # the writer wrapped over these bytes while we read them
        return b''.join(out) or None

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        for f in self.files:
            try:
                f.close()
            except OSError:
                pass


def part_paths(path, files):
    """The files of a buffer: ``x.buf``, then ``x.2.buf``, ``x.3.buf``... when it spans several."""
    base = path[:-4] if path.endswith('.buf') else path
    return [path] + ['%s.%d.buf' % (base, i + 1) for i in range(1, int(files))]


class RingWriter(object):
    """The engine's sink for one stretch of a :class:`RingBuffer`.

    Once a newer stretch has started, writes from this one are dropped: its
    download is being stopped and must not mix into the new data.
    """

    def __init__(self, ring, stretch, owns_ring=False):
        self.ring = ring
        self.stretch = stretch
        self.path = ring.path
        self.owns_ring = owns_ring

    @property
    def offset(self):
        return self.stretch[0] + self.stretch[2]

    @property
    def waiting(self):
        return self.ring.waiting and self.ring.current is self.stretch

    def reset(self):
        r = self.ring
        with r.cond:
            self.stretch[0], self.stretch[1], self.stretch[2] = 0, r.total, 0

    def wait_room(self, n, stop=None):
        r = self.ring
        with r.cond:
            while not r.closed and not r.frozen and r.current is self.stretch and r.total + n > r._limit():
                if stop is not None and stop.is_set():
                    break
                r.waiting = True
                r.cond.wait(0.5)
            if r.current is self.stretch:
                r.waiting = False

    def write(self, data):
        r = self.ring
        with r.cond:
            if r.closed or r.frozen or r.current is not self.stretch:
                return
            if r.journal is not None and r.total + len(data) > r.journaled:
                # Save where everything is before the log moves past the last saved promise.
                r.journaled = r.total + max(r.reserve, len(data))
                r.journal(r._state())
            view = memoryview(data)
            while view:
                part, idx = divmod(r.total % r.capacity, r.part_size)
                n = min(len(view), r.part_size - idx)
                f = r.files[part]
                f.seek(idx)
                chunk = view[:n]
                while chunk:
                    w = f.write(chunk)
                    if not w:
                        raise OSError(errno.EIO, 'write returned 0')
                    chunk = chunk[w:]
                r.total += n
                self.stretch[2] += n
                view = view[n:]
            r._prune()
            r.cond.notify_all()

    def close(self):
        if self.owns_ring:
            self.ring.close()

    # A ring with a single stretch, used on its own (tests).
    def read(self, pos, n):
        return self.ring.read(pos, n)

    def advance(self, pos):
        self.ring.advance(pos)

    def low(self):
        return self.ring.window()[0]


def RingSink(path, capacity, start=0, keep_behind=None, files=1):
    """A ring buffer with one stretch starting at ``start`` (its writer owns the file)."""
    ring = RingBuffer(path, capacity, keep_behind, files=files)
    writer = ring.new_writer(start)
    writer.owns_ring = True
    ring.reader = int(start)
    return writer


# --------------------------------------------------------------------------- engine


STEAL_AFTER = 6.0      # a piece with no data for this long is taken over by an idle connection
SLOW_FACTOR = 8.0      # ...and so is the head piece when it runs this many times slower than the rest


def _median(values):
    values = sorted(values)
    return values[len(values) // 2] if values else 0.0


class Segment(object):
    __slots__ = ('start', 'recv', 'end', 'chunks', 'worker', 'last', 'since', 'recv_since', 'answered', 'tries',
                 'spilled')

    def __init__(self, start, end):
        self.start = start      # first byte not yet written to disk
        self.recv = start       # next byte expected from the network
        self.end = end          # exclusive; shrinks when another connection takes the tail
        self.chunks = []
        self.spilled = 0        # how many of the first chunks are on the drive (Spilled)
        self.tries = 0          # times another connection took it over
        self.assigned(None)

    def assigned(self, wid):
        self.worker = wid
        self.answered = False   # the server hasn't replied to this connection's request yet
        self.last = self.since = time.time()
        self.recv_since = self.recv

    def taken(self, wid):
        self.tries += 1
        self.assigned(wid)

    @property
    def remaining(self):
        return self.end - self.recv


class Downloader(object):
    """Download ``url_provider()`` into ``sink``.

    ``url_provider(refresh)`` returns the link; with ``refresh=True`` it must
    fetch a fresh one (links can expire). ``size`` is the expected size, if
    known. Call :meth:`run` in a thread of your own, :meth:`stop` from any
    thread, and :meth:`stats` for progress.
    """

    def __init__(self, url_provider, sink, size=None, connections=8,
                 max_buffer=192 * MB, stall_timeout=180, log=None, write_stall_timeout=90,
                 max_rate=0, service='premiumize', stream=False, spill=None):
        self.url_provider = url_provider
        self.service = service      # who serves the file, for status notes
        # Streaming: a player waits for the first unwritten byte, so start with
        # small pieces and help the head piece as soon as it falls behind.
        self.stream = stream
        self.sink = sink
        self.size = size
        self.connections = max(1, int(connections))
        self.max_buffer = max(16 * MB, int(max_buffer))
        self.stall_timeout = stall_timeout
        self.write_stall_timeout = write_stall_timeout
        self.max_rate = max(0, int(max_rate or 0))     # bytes/s for the whole download; 0 = no limit
        self._own_rate = self.max_rate                  # the user's own limit, while make_room() has a lower one
        self.making_room = False
        self.log = log or (lambda msg: None)

        self.cond = threading.Condition(threading.Lock())
        self.segments = []
        self.frontier = 0
        self.written = 0
        self.received = 0           # bytes off the network this session
        self.chunk = 8 * MB
        self.min_split = 2 * MB
        self.url = None
        self.ranges = True
        self.state = 'idle'         # idle, starting, running, done, stopped, failed
        self.error = None
        self.active = 0             # connections currently transferring
        self.retrying = 0           # connections waiting to retry after an error
        self.retired = 0            # connections dropped after the server pushed back
        self.started_at = None
        self.start_offset = 0

        # Pieces that arrive before their turn go here once they fill half the RAM (None: RAM only).
        self.spill = spill
        self._spill_on = spill is not None and spill.slots > 0
        self._spilled = 0           # bytes of the pieces that are there now
        self._spill_total = 0
        self._spill_time = 0.0

        self._stop = threading.Event()
        self._conns = set()
        self._conns_lock = threading.Lock()
        self._url_lock = threading.Lock()
        self._samples = []
        self._speed = 0.0
        self._write_speed = 0.0
        self._last_progress = time.time()
        self._writing_since = None
        self._writer_thread = None
        self._note = None           # (text, time): the latest thing worth telling the viewer
        self._rate_lock = threading.Lock()
        self._rate_next = 0.0
        self.takeovers = 0
        self.reconnects = 0         # times the whole download switched to a fresh link
        self._conn_gen = 0
        # Servers that close the connection after every response (Real-Debrid does)
        # make each request a new TLS connection, and they reset new connections
        # that come too fast. For them, requests are made long and few.
        self._server_closes = 0
        self.no_keepalive = False
        # How long the server takes to answer a request, and how fast a connection then receives.
        self._answers = collections.deque(maxlen=9)
        self._flows = collections.deque(maxlen=9)
        self.answer_time = 0.0
        self._ahead = 0             # bytes that may be asked for beyond what fits in RAM
        self._rescue = 0.0          # when a waiting connection last left its piece for the head
        self._sink_full = 0.0       # when the stream buffer on the drive was last seen full
        self._best_speed = 0.0
        self._slow_since = None
        self._last_reconnect = 0.0
        self._last_status_log = 0.0
        # A stream buffer (RingSink) makes the writer wait for the player.
        self._sink_wait = getattr(sink, 'wait_room', None)

    def _sink_waiting(self):
        return bool(getattr(self.sink, 'waiting', False))

    # ------------------------------------------------------------ public

    def stop(self):
        self._stop.set()
        with self.cond:
            self.cond.notify_all()
        self._close_all()

    def _close_all(self):
        with self._conns_lock:
            conns = list(self._conns)
        for conn in conns:
            conn.close()

    def _track(self, conn, add=True):
        with self._conns_lock:
            if add:
                self._conns.add(conn)
            else:
                self._conns.discard(conn)

    @property
    def stopping(self):
        return self._stop.is_set()

    def make_room(self, rate):
        """Hold the download to ``rate`` bytes/s for now, so others get their turn; 0: back to normal."""
        own = self._own_rate
        self.making_room = bool(rate) and (not own or rate < own)
        self.max_rate = int(rate) if self.making_room else own

    def stats(self):
        with self.cond:
            buffered = sum(s.recv - s.start for s in self.segments)
            have = self.written + buffered
            buffered -= self._spilled       # from here on: what is in RAM
            size = self.size
            speed = self._speed
            live = max(0, self.connections - self.retired) if self.ranges else 1
            retrying = self.retrying
        eta = None
        if size and speed > 0 and not self.making_room:     # the speed of the moment says nothing then
            eta = max(0, (size - have) / speed)
        return {
            'state': self.state, 'size': size, 'written': self.written, 'have': have,
            'speed': speed, 'eta': eta, 'connections': live, 'retrying': retrying, 'error': self.error,
            'note': self.note(buffered), 'write_speed': self._write_speed,
            'buffered': buffered, 'reconnects': self.reconnects,
        }

    def _set_note(self, text):
        self._note = (text, time.time())
        self.log(text)

    def note(self, buffered=0):
        """A short reason when the download is slow or waiting, else None."""
        if self._writing_since and buffered >= self.max_buffer * 0.75:
            return 'Waiting for the drive (writing at %.0f MB/s)' % (self._write_speed / MB)
        if self._note and time.time() - self._note[1] < 20:
            return self._note[0]
        if self.making_room:
            return 'Slower while you use the menus'
        return None

    def run(self):
        """Download to completion. Returns 'done' or 'stopped'; raises DownloadError."""
        self.state = 'starting'
        self.started_at = time.time()
        try:
            self._prepare()
            if self.written >= self.size:
                self.state = 'done'
                return 'done'
            self.state = 'running'
            if self.ranges:
                self._run_parallel()
            else:
                self._run_single()
            if self.error is not None:
                raise self.error
            if self._stop.is_set() and self.written < self.size:
                self.state = 'stopped'
                return 'stopped'
            self.state = 'done'
            return 'done'
        except Stopped:
            self.state = 'stopped'
            return 'stopped'
        except DownloadError as exc:
            self.state = 'failed'
            self.error = exc
            raise
        finally:
            try:
                writer = self._writer_thread
                if writer is None or not writer.is_alive():   # never touch a file mid-hung-write
                    if self.spill is not None:
                        self.spill.close()
                    self.sink.close()
            except OSError as exc:
                if self.state == 'done':
                    self.state = 'failed'
                    raise DownloadError(disk_error_message(exc), permanent=True)

    # ------------------------------------------------------------ setup

    def _prepare(self):
        url = self._fresh_url(refresh=False)
        attempt = 0
        while True:
            attempt += 1
            try:
                final, size, ranges = probe(url)
                break
            except LinkExpired:
                if attempt > 2:
                    raise
                url = self._fresh_url(refresh=True, failed_url=url)
            except DownloadError as exc:
                if exc.permanent or attempt >= 5:
                    raise
                if self._stop.wait(_backoff_delay(attempt)):
                    raise Stopped()
        if self._stop.is_set():
            raise Stopped()
        self.url = final
        if size is None:
            size = self.size
        if size is None:
            raise DownloadError('The server did not report the file size', permanent=True)
        if self.size and size != self.size:
            self.log('size from server %d differs from expected %d; using server size' % (size, self.size))
        self.size = size
        self.ranges = ranges
        if not ranges:
            self.log('server ignores byte ranges: single connection, no resume')
            self.sink.reset()
        if self.sink.offset > size:
            self.sink.reset()
        self.written = self.frontier = self.start_offset = self.sink.offset
        self.chunk = self._clamp_chunk(2 * MB if self.stream else 8 * MB)

    def _fresh_url(self, refresh, failed_url=None):
        with self._url_lock:
            if refresh and failed_url is not None and self.url and self.url != failed_url:
                return self.url     # another connection already refreshed it
            url = self.url_provider(refresh)
            if refresh:
                try:
                    url = probe(url)[0]
                except DownloadError:
                    pass
            self.url = url
            return url

    def _clamp_chunk(self, value):
        # Keep-alive servers: half the buffer in flight, so there is always room
        # for the next piece. Others: the whole buffer, for fewer, longer requests.
        value = min(max(int(value), 1 * MB), self._chunk_cap(), 64 * MB)
        return (value // (64 * 1024)) * 64 * 1024 or 64 * 1024

    def _chunk_cap(self):
        share = self.connections if self.no_keepalive else 2 * self.connections
        return max(1 * MB, self.max_buffer // share)

    @property
    def slow_answers(self):
        return self.answer_time > SLOW_ANSWER

    def _plan_slow_answers(self, live, per_conn):
        """Long requests, sent early, for a server that takes seconds to answer each one (lock held).

        Seen on premiumize: one 76 GB file whose every request was answered after 6-7 s and
        then sent at full speed, while other files on the same server answered at once. With
        2 s of work per request the connections did little but wait. So each request is made
        to last several times the wait (as far as RAM allows), and connections may ask for
        pieces that don't fit in RAM yet: by the time those are answered, there is room.
        """
        flow = _median(self._flows) or per_conn
        cap = max(self._chunk_cap(), (1 if self._full() else 2) * self.max_buffer // live)
        want = int(min(flow * self.answer_time * 4, cap))
        self.chunk = max(self.chunk, want // (64 * 1024) * 64 * 1024)
        # A second half fetched by another connection costs another wait: only worth it for big pieces.
        self.min_split = max(self.min_split, int(flow * (1.0 + 2 * self.answer_time)))
        # ...but don't leave answered requests waiting so long that the server hangs up.
        steady = min(self._speed, self._write_speed)
        self._ahead = min(live * self.chunk, max(self.chunk, int(
            steady * (min(HOLD, 2 * self.answer_time) if self._full() else HOLD))))

    # ------------------------------------------------------------ parallel

    def _run_parallel(self):
        workers = [threading.Thread(target=self._worker, args=(i,), name='pmdl-conn-%d' % i)
                   for i in range(self.connections)]
        writer = threading.Thread(target=self._writer, name='pmdl-writer')
        writer.daemon = True
        self._writer_thread = writer
        writer.start()
        for t in workers:
            t.daemon = True
            t.start()
        try:
            self._monitor(writer)
        finally:
            self._stop_threads()
            for t in workers:
                t.join(10)
            # A writer stuck inside a drive write can't be interrupted; don't wait on it.
            writer.join(1 if self._writing_since else 30)

    def _stop_threads(self):
        with self.cond:
            self.cond.notify_all()
        # Also when everything is written: a connection may still be waiting for the reply to a
        # request nobody needs any more, which a slow server can take seconds to send.
        self._stop.set()
        self._close_all()

    def _monitor(self, writer):
        last_sample = 0
        while writer.is_alive():
            with self.cond:
                self.cond.wait(0.25)
            now = time.time()
            if self._sink_waiting():
                self._last_progress = now   # a full stream buffer waits for the player: not a stall
                self._sink_full = now
            if now - last_sample >= 0.5:
                last_sample = now
                self._sample(now)
                self._check_degraded(now)
            if self.error is not None:
                return
            if self._stop.is_set():
                return
            if now - self._last_progress > self.stall_timeout:
                self._fail(DownloadError('No data received for %d seconds' % self.stall_timeout))
                return
            writing = self._writing_since
            if writing and now - writing > self.write_stall_timeout:
                self._fail(DownloadError(
                    'Writing to the drive has stopped responding (one write has taken over %d seconds). '
                    'Check the drive, or try another USB port.' % self.write_stall_timeout))
                return

    def _sample(self, now):
        with self.cond:
            received = self.received
            written = self.written
        self._samples.append((now, received, written))
        # Slow answers make the data come in bursts: average over a whole cycle.
        cutoff = now - (4.0 + (2 * min(self.answer_time, 10.0) if self.slow_answers else 0.0))
        while len(self._samples) > 2 and self._samples[0][0] < cutoff:
            self._samples.pop(0)
        t0, r0, w0 = self._samples[0]
        if now - t0 > 0.4:
            inst = (received - r0) / (now - t0)
            self._speed = inst if self._speed == 0 else self._speed * 0.6 + inst * 0.4
            winst = (written - w0) / (now - t0)
            self._write_speed = winst if self._write_speed == 0 else self._write_speed * 0.6 + winst * 0.4
        # Size segments so each connection works ~2 s per request (~8 s when
        # every request costs a new connection): fewer round trips at high
        # speed, finer splitting at low speed.
        live = max(1, self.connections - self.retired)
        per_conn = self._speed / live
        secs = 8.0 if self.no_keepalive else 2.0
        with self.cond:
            self.chunk = self._clamp_chunk(per_conn * secs if per_conn > 0 else 8 * MB)
            self.min_split = max(2 * MB, min(16 * MB, int(per_conn * (3.0 if self.no_keepalive else 1.0))))
            self._ahead = 0
            if self.slow_answers:
                self._plan_slow_answers(live, per_conn)

    def _check_degraded(self, now):
        """Start over on a fresh link when the speed collapses for no visible reason.

        Seen on the Shield: a download starts at full speed, then after some
        minutes its connections deliver a fraction of that with no errors,
        while fresh connections (a new download, the speed test, another
        device) get full speed from the same file at the same time. So when
        the speed stays under half of this download's best for 45 s, and it
        isn't the drive, a speed limit or an error we already know about,
        fetch a new link (the service may hand out another server) and let
        every connection reconnect.
        """
        if self.started_at and now - self.started_at > 20:
            self._best_speed = max(self._best_speed, self._speed)
        if now - self._last_status_log >= 60:
            self._last_status_log = now
            with self.cond:
                buffered = self._in_ram()
            self.log('status: net %.1f MB/s (best %.1f), disk %.1f MB/s, %d MB waiting, %d/%d connections '
                     'active, %d retrying, %d taken over, %d reconnects%s%s' % (
                         self._speed / MB, self._best_speed / MB, self._write_speed / MB, buffered // MB,
                         self.active, self.connections - self.retired, self.retrying, self.takeovers,
                         self.reconnects,
                         ', %d MB went over the temporary file' % (self._spill_total // MB) if self._spill_total else '',
                         ', the server takes %.1f s to answer a request: asking for %d MB at a time' % (
                             self.answer_time, self.chunk // MB) if self.slow_answers else ''))
        if (self.max_rate or not self._best_speed or self._speed >= self._best_speed * 0.5
                or self._sink_waiting()):
            self._slow_since = None
            return
        with self.cond:
            buffered = self._in_ram()
        if buffered >= self.max_buffer * 0.5 or self.retrying:
            self._slow_since = None         # the drive or failing connections explain it
            return
        if self._slow_since is None:
            self._slow_since = now
            return
        if now - self._slow_since < 45 or now - self._last_reconnect < 120:
            return
        self._slow_since = None
        self._last_reconnect = now
        slow, best = self._speed, self._best_speed
        t = threading.Thread(target=self._reconnect_all, args=(slow, best), name='pmdl-reconnect')
        t.daemon = True
        t.start()

    def _reconnect_all(self, slow, best):
        old = self.url
        try:
            new = self._fresh_url(refresh=True, failed_url=old)
        except Exception as exc:  # keep going on the old link
            self.log('could not refresh the link: %s' % exc)
            new = old
        with self.cond:
            self._conn_gen += 1
            self.reconnects += 1
        old_host = urllib.parse.urlsplit(old or '').netloc
        new_host = urllib.parse.urlsplit(new or '').netloc
        self._set_note('Speed dropped to %.0f MB/s: reconnecting' % (slow / MB))
        self.log('speed fell to %.1f MB/s (best %.1f) for 45 s: fresh link (%s), all connections reconnect' % (
            slow / MB, best / MB, 'new server %s' % new_host if new_host != old_host else 'same server'))

    def _fail(self, exc):
        with self.cond:
            if self.error is None:
                self.error = exc
            self.cond.notify_all()
        self._stop.set()
        self._close_all()

    def _committed(self):
        # Worst-case RAM: every segment except the head (which is flushed as it arrives).
        return sum(s.end - s.start for s in self.segments[1:])

    def _in_ram(self):
        """Received bytes held in RAM (lock held)."""
        return sum(s.recv - s.start for s in self.segments) - self._spilled

    def _full(self):
        return time.time() - self._sink_full <= FULL_RECENTLY

    def _allowance(self):
        """How much to have on the way in RAM beyond the head piece (lock held).

        A full stream buffer takes data only as fast as the player uses it. Hundreds of MB in RAM
        gain nothing in front of gigabytes on the drive, and a Shield (3 GB for everything) that
        runs out of memory stutters, freezes and in the end kills Kodi.
        """
        if not self._full():
            return self.max_buffer + (self.spill.capacity if self._spill_on else 0)
        return min(self.max_buffer, max(self.max_buffer // 4, 2 * self.chunk))

    def _room(self, seg, n=1):
        """May ``n`` more bytes of this piece be read into RAM now? (lock held)

        The head piece always may: it goes straight to the drive. Without slow answers every
        piece handed out fits (a split only moves the head's end by part of a piece), so the
        answer is yes for all of them.
        """
        head = self.segments[0] if self.segments else seg
        if seg is head:
            return True
        if self.spill is not None:
            # Pieces are handed out past what fits in RAM, counting on the drive to take them.
            # The head piece is always let in, so leave room for the rest of it, and of the next head.
            ahead = sum(s.remaining for s in self.segments[:2] if s is not seg)
            return self._in_ram() + n + ahead <= self.max_buffer
        if not self._ahead:
            return seg.recv + n <= head.end + self.max_buffer + self._chunk_cap()
        most = self._allowance()
        return (seg.recv + n <= head.end + most
                and sum(s.recv - s.start for s in self.segments) + n <= most + self._chunk_cap())

    def _wait_for_room(self, seg, wid):
        """Hold an answered request until its bytes fit (lock held). False: this piece was given up."""
        since = time.time()
        while not self._room(seg, BLOCK) and not self._stop.is_set() and self.error is None:
            now = time.time()
            if seg.worker != wid:
                return False
            head = self.segments[0]
            # Nobody is on the head piece (its connection failed) and everybody waits for it:
            # the connection that is furthest ahead goes back for it.
            alone = (head.worker is None and head.remaining > 0 and now - self._rescue > 3.0
                     and not any(s.worker is not None for s in self.segments[self.segments.index(seg) + 1:]))
            if alone or now - since > 2 * HOLD:     # ...or the server is about to hang up
                if alone:
                    self._rescue = now
                seg.worker = None
                self.cond.notify_all()
                return False
            seg.last = now                  # waiting here is not a stall
            self.cond.wait(0.5)
        return True

    def _patience(self, seg, normal):
        """How long a connection may keep a piece without delivering before another one tries."""
        if seg.answered:
            return normal
        # Still waiting for the server's reply. Starting over means waiting again from zero, so
        # allow for this server's usual time, and for longer each time the piece changes hands.
        return max(normal, 2.5 * self.answer_time) * 2 ** min(seg.tries, 4)

    def _worth_taking(self, seg, rate):
        """Is a new request (another wait) quicker than letting a slow piece finish?"""
        return not self.slow_answers or not seg.answered or seg.remaining > rate * 2 * self.answer_time

    def _assign(self, wid):
        """Pick the next piece of work for connection ``wid`` (lock held by caller)."""
        while True:
            if self._stop.is_set() or self.error is not None:
                return None
            if self.frontier >= self.size and not any(s.remaining > 0 for s in self.segments):
                return None
            # 1. A segment whose connection died.
            for seg in self.segments:
                if seg.worker is None and seg.remaining > 0 and self._room(seg):
                    seg.assigned(wid)
                    return seg
            # 1b. Streaming: the player waits on the head piece; if it crawls
            #     while the others race ahead, take half of it now (or all of
            #     it, once it is small).
            if self.stream and self.segments:
                head = self.segments[0]
                lag = self._head_lags(head)
                if lag == 'split':
                    return self._split(head, wid)
                if lag == 'take':
                    old = head.worker
                    head.taken(wid)
                    self.takeovers += 1
                    self.log('connection %s took over the slow head %d-%d from connection %s' % (
                        wid, head.recv, head.end, old))
                    return head
            # 2. Fresh range from the unassigned part of the file.
            if self.frontier < self.size:
                end = min(self.size, self.frontier + self.chunk)
                if not self.segments or self._committed() + (end - self.frontier) <= self._allowance() + self._ahead:
                    seg = Segment(self.frontier, end)
                    seg.assigned(wid)
                    self.frontier = end
                    self.segments.append(seg)
                    return seg
            # 3. Take over half of a busy segment. If RAM is full, help the head
            #    so it can be flushed; near the end, take the biggest one.
            memory_full = self.frontier < self.size
            best = None
            if memory_full and self.segments and self.segments[0].remaining >= 2 * self.min_split:
                best = self.segments[0]
            else:
                for seg in self.segments:
                    if seg.remaining >= 2 * self.min_split and (best is None or seg.remaining > best.remaining):
                        best = seg
            if best is not None:
                return self._split(best, wid)
            # 4. Nothing new to fetch: take over a piece whose connection has
            #    stalled, or a head piece crawling far behind the others (one
            #    slow connection must not freeze the whole download).
            victim = self._stalled_segment()
            if victim is not None:
                old = victim.worker
                victim.taken(wid)
                self.takeovers += 1
                self._set_note('A slow connection was replaced')
                self.log('connection %s took over %d-%d from connection %s' % (wid, victim.recv, victim.end, old))
                return victim
            self.cond.wait(0.5)

    def _split(self, best, wid):
        """Give connection ``wid`` the second half of segment ``best`` (lock held)."""
        mid = best.recv + best.remaining // 2
        mid -= mid % (64 * 1024) if mid - best.recv > 64 * 1024 else 0
        seg = Segment(mid, best.end)
        seg.assigned(wid)
        best.end = mid
        self.segments.insert(self.segments.index(best) + 1, seg)
        return seg

    def _head_lags(self, head):
        """Streaming: 'split' or 'take' when the head piece arrives far slower than the average connection."""
        if head.worker is None or head.remaining <= 0:
            return None
        age = time.time() - head.since
        per_conn = self._speed / max(1, self.active)
        if age < self._patience(head, 2.0) or per_conn <= 0:
            return None
        rate = (head.recv - head.recv_since) / age
        if rate * 3 >= per_conn or not self._worth_taking(head, rate):
            return None
        return 'split' if head.remaining >= 2 * self.min_split else 'take'

    def _stalled_segment(self):
        now = time.time()
        per_conn = self._speed / max(1, self.active)
        for i, seg in enumerate(self.segments):
            if seg.worker is None or seg.remaining <= 0:
                continue
            if now - seg.last > self._patience(seg, STEAL_AFTER):
                return seg
            if i == 0 and now - seg.since > self._patience(seg, 4.0) and per_conn > 0:
                rate = (seg.recv - seg.recv_since) / (now - seg.since)
                if rate * SLOW_FACTOR < per_conn and self._worth_taking(seg, rate):
                    return seg
        return None

    def _worker(self, wid):
        conn = Connection(STREAM_TIMEOUT if self.stream else 30)
        self._track(conn)
        failures = 0
        try:
            while not self._stop.is_set():
                with self.cond:
                    seg = self._assign(wid)
                    if seg is None:
                        return
                    self.active += 1
                wait = 0
                try:
                    self._fetch(conn, seg, wid)
                    failures = 0
                except Stopped:
                    return
                except DownloadError as exc:
                    self._release(seg, wid)
                    conn.close()
                    failures += 1
                    wait = self._on_error(wid, exc, failures)
                    if wait is None:
                        return
                finally:
                    with self.cond:
                        self.active -= 1
                        self.cond.notify_all()
                if wait:
                    if self.stream:
                        wait = min(wait, STREAM_BACKOFF)    # someone is watching: be back soon after an outage
                    with self.cond:
                        self.retrying += 1
                    try:
                        if self._stop.wait(wait):
                            return
                    finally:
                        with self.cond:
                            self.retrying -= 1
        except Exception as exc:  # never let a connection thread die silently
            if not self._stop.is_set():
                self._fail(DownloadError('Connection thread crashed: %r' % exc, permanent=True))
        finally:
            conn.close()
            self._track(conn, False)

    def _on_error(self, wid, exc, failures):
        """Decide what a connection does after an error: seconds to wait, or None to quit."""
        if isinstance(exc, Throttled):
            with self.cond:
                if self.connections - self.retired - 1 >= 1:
                    self.retired += 1
                    self._set_note('%s limited connections (%s): using %d' % (
                        self.service, exc, self.connections - self.retired))
                    return None
            self._set_note('%s is busy (%s), retrying' % (self.service, exc))
            return _backoff_delay(failures)
        if isinstance(exc, LinkExpired):
            with self.cond:
                others_ok = (self.connections - self.retired - 1 >= 1
                             and time.time() - self._last_progress < 5)
                if failures >= 3 and others_ok:
                    # The link works for the other connections, so this is a
                    # per-user connection limit rather than an expired link.
                    self.retired += 1
                    self._set_note('%s limited connections (%s): using %d' % (
                        self.service, exc, self.connections - self.retired))
                    return None
            self._set_note('Refreshing the download link (%s)' % exc)
            if failures > 6:
                self._fail(DownloadError('The download link stopped working (%s)' % exc))
                return None
            try:
                self._fresh_url(refresh=True, failed_url=getattr(exc, 'url', None))
            except Exception as exc2:  # API errors become the job error
                self._fail(DownloadError('Could not refresh the link: %s' % exc2))
                return None
            return _backoff_delay(failures - 1) if failures > 1 else 0
        if exc.permanent:
            self._fail(exc)
            return None
        self._set_note('Connection problem (%s), retrying' % exc)
        return _backoff_delay(failures)

    def _throttle(self, n):
        """Hold the download to ``max_rate`` (all connections together)."""
        rate = self.max_rate            # once: make_room() may change it meanwhile
        if not rate:
            return
        with self._rate_lock:
            now = time.time()
            self._rate_next = max(self._rate_next, now - 0.5) + n / float(rate)
            delay = self._rate_next - now
        if delay > 0 and self._stop.wait(delay):
            raise Stopped()

    def _release(self, seg, wid):
        with self.cond:
            if seg.worker == wid:
                seg.worker = None
            self.cond.notify_all()

    def _fetch(self, conn, seg, wid):
        with self.cond:
            start, end = seg.recv, seg.end
        if start >= end:
            with self.cond:
                seg.worker = None if seg.worker == wid else seg.worker
            return
        url = self.url
        if conn.gen != self._conn_gen:
            conn.close()
            conn.gen = self._conn_gen
        asked = time.time()
        try:
            resp = conn.get(url, start, end - 1)
        except DownloadError:
            if self._stop.is_set():
                raise Stopped()
            raise
        try:
            check_status(resp)
        except LinkExpired as exc:
            exc.url = url
            raise
        if resp.status != 206:
            raise DownloadError('Server ignored the byte range', code=resp.status)
        crange = resp.getheader('Content-Range') or ''
        if not crange.startswith('bytes %d-' % start):
            raise DownloadError('Unexpected Content-Range: %s' % crange)
        began = time.time()
        held = 0.0
        got = 0
        clean = False
        with self.cond:
            self._answers.append(began - asked)
            self.answer_time = _median(self._answers)
            if seg.worker != wid and not seg.answered and seg.recv == start:
                seg.worker = wid            # taken over while the reply was on its way: first reply wins
            if seg.worker == wid:
                seg.answered = True
                seg.last = seg.since = began
        try:
            while True:
                with self.cond:
                    if self._stop.is_set():
                        raise Stopped()
                    if seg.worker != wid:
                        return
                    want = min(BLOCK, seg.end - seg.recv)
                    if want > 0 and not self._room(seg, want):
                        t = time.time()
                        if not self._wait_for_room(seg, wid):
                            return
                        held += time.time() - t
                        continue
                if want <= 0:
                    clean = True
                    break
                try:
                    data = resp.read(want)
                except (http.client.HTTPException, OSError) as exc:
                    if self._stop.is_set():
                        raise Stopped()
                    raise DownloadError('Read failed: %s' % exc)
                if not data:
                    raise DownloadError('Connection closed early')
                with self.cond:
                    if seg.worker != wid:
                        return          # another connection took this piece over; drop ours
                    n = min(len(data), seg.end - seg.recv)
                    if n <= 0:
                        clean = True
                        break
                    seg.chunks.append(data if n == len(data) else data[:n])
                    seg.recv += n
                    got += n
                    self.received += n
                    self._last_progress = seg.last = time.time()
                    if seg.recv >= seg.end:
                        seg.worker = None
                        clean = True
                        if got >= MB:
                            self._flows.append(got / max(0.05, seg.last - began - held))
                    self.cond.notify_all()
                self._throttle(n)
                if clean:
                    break
        finally:
            if clean:
                if resp.will_close and not self.no_keepalive:
                    self._server_closes += 1
                    if self._server_closes >= 3:
                        self.no_keepalive = True
                        self.log('the server closes every connection after one request: using long requests')
                conn.finish_response()
            else:
                conn.close()

    def _pick_spill(self):
        """(piece, its next blocks for the temporary file) or None (lock held).

        Only while the drive has nothing to do for the head piece, and only once the pieces
        behind it fill half the RAM: a download whose pieces arrive in turn never gets here.
        The last piece goes first: it is needed latest.
        """
        if not self._spill_on or self.spill.full or self._in_ram() < self.max_buffer // 2:
            return None
        for seg in reversed(self.segments[1:]):
            if len(seg.chunks) - seg.spilled >= 4:
                return seg, seg.chunks[seg.spilled:seg.spilled + SPILL_BLOCKS]
        return None

    def _do_spill(self, seg, blocks):
        t0 = time.time()
        done = []
        problem = None
        for data in blocks:
            if self.spill.full or self._stop.is_set():
                break
            self._writing_since = time.time()
            try:
                done.append(self.spill.put(data))
            except OSError as exc:      # e.g. no space: carry on with RAM only
                problem = 'writing it failed: %s' % exc
                break
            finally:
                self._writing_since = None
        with self.cond:
            seg.chunks[seg.spilled:seg.spilled + len(done)] = done
            seg.spilled += len(done)
            n = sum(len(x) for x in done)
            self._spilled += n
            self._spill_total += n
            self._spill_time += time.time() - t0
            rate = self._spill_total / max(self._spill_time, 0.001)
            if not problem and self._spill_total >= 32 * MB and rate < 2 * self._speed:
                # Every byte that goes this way is written twice: a slow drive can't spare that.
                problem = 'the drive writes only %.0f MB/s' % (rate / MB)
            if problem:
                self._spill_on = False
            self.cond.notify_all()
        if problem:
            self.log('temporary file for pieces ahead of their turn: off, %s' % problem)

    def _writer(self):
        try:
            while True:
                spill = None
                with self.cond:
                    while True:
                        head = self.segments[0] if self.segments else None
                        if head is not None and head.chunks:
                            chunks, head.chunks = head.chunks, []
                            head.spilled = 0
                            break
                        if head is not None and head.start >= head.end:
                            self.segments.pop(0)
                            continue
                        if self.written >= self.size:
                            return
                        if self.error is not None or self._stop.is_set():
                            # Whatever the head had is flushed; the rest is re-fetched on resume.
                            return
                        spill = self._pick_spill()
                        if spill:
                            break
                        self.cond.wait(0.5)
                if spill:
                    self._do_spill(*spill)
                    continue
                n = back = 0
                try:
                    for data in chunks:
                        if isinstance(data, Spilled):
                            ref = data
                            try:
                                data = self.spill.get(ref)
                            except OSError as exc:      # what is in the download itself is fine: a retry resumes
                                self._fail(DownloadError('Reading the temporary file failed: %s' % exc))
                                return
                            self.spill.release(ref)
                            back += ref.size
                        if self._sink_wait is not None:
                            self._sink_wait(len(data), self._stop)
                            if self._stop.is_set():
                                break
                        self._writing_since = time.time()
                        self.sink.write(data)
                        self._writing_since = None
                        n += len(data)
                except OSError as exc:
                    self._writing_since = None
                    self._fail(DownloadError(disk_error_message(exc, getattr(self.sink, 'path', '')), permanent=True))
                    return
                with self.cond:
                    self.written += n
                    self._spilled -= back
                    head.start += n
                    if head.start >= head.end and self.segments and self.segments[0] is head:
                        self.segments.pop(0)
                    self.cond.notify_all()
        except Exception as exc:  # never die silently
            self._fail(DownloadError('Writer crashed: %s' % exc, permanent=True))
        finally:
            # At once, not after the connections have ended: a slow server can hold those for
            # seconds, and Kodi may be gone by then.
            if self.spill is not None:
                self.spill.close()

    # ------------------------------------------------------------ single connection

    def _run_single(self):
        conn = Connection()
        self._track(conn)
        try:
            resp = conn.get(self.url)
            check_status(resp)
            last = time.time()
            while self.written < self.size:
                if self._stop.is_set():
                    raise Stopped()
                try:
                    data = resp.read(BLOCK)
                except (http.client.HTTPException, OSError) as exc:
                    if self._stop.is_set():
                        raise Stopped()
                    raise DownloadError('Read failed: %s' % exc)
                if not data:
                    raise DownloadError('Connection closed early')
                if self._sink_wait is not None:
                    self._sink_wait(len(data), self._stop)
                    if self._stop.is_set():
                        raise Stopped()
                try:
                    self.sink.write(data)
                except OSError as exc:
                    raise DownloadError(disk_error_message(exc, getattr(self.sink, 'path', '')), permanent=True)
                with self.cond:
                    self.written += len(data)
                    self.received += len(data)
                self._throttle(len(data))
                now = time.time()
                if now - last >= 0.5:
                    last = now
                    self._sample(now)
        finally:
            conn.close()
            self._track(conn, False)
