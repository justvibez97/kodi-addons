# -*- coding: utf-8 -*-
""""Stream with buffer": play a cloud file through a rolling buffer file.

The multi-connection engine reads ahead of the player into an
:class:`engine.RingBuffer`: one file of at most ``capacity`` bytes (under
4 GB, so FAT32 drives work). There is one buffer at a time.

The read-ahead starts where the player first asks, or at the start of the
file for a pre-buffer. A read outside the buffer is served straight from the
cloud, so a quick look elsewhere (a player reading an MKV index at the end of
the file) costs nothing. If the player keeps reading there, it was a real
seek and the read-ahead starts a new stretch at the new place; what was read
before stays in the buffer until the new data wraps around over it (see
``server._pump_buffered``).

When playback stops part-way, the buffer is kept: it fills on from where the
player stopped, then the read-ahead parks (no connections, no memory). It
stays, across Kodi restarts too, until another file is buffered, it is
deleted from Downloads, or the file was watched to the end. A small index
file next to it (``.json``) says what is where; see ``engine.RingBuffer``
for why it stays true even if Kodi is killed.
"""
import json
import os
import threading
import time
import uuid

from . import engine

MB = engine.MB
FAT32_SAFE = 4096 * MB - 64 * MB    # largest buffer file: FAT32 can't hold 4 GB
PART_MAX = 3584 * MB                # above this the buffer spans several files of up to this size
MIN_CAPACITY = 256 * MB
SPACE_MARGIN = 256 * MB
PREFIX = '.debrid-stream-'
VERSION = 1
IDLE_STOP = 20.0        # seconds with no reader (and not playing) before playback counts as stopped
WATCHED = 0.9           # stopped past this part of the file: watched, so the buffer goes
RETRY_AFTER = 60.0      # a read-ahead that stopped before the buffer was full starts again after this
RETRY_GAP = 3.0         # ...or this soon when the player needs it
LEFTOVER = 5.0          # a request that is older than the last one, and still read this long after that one ended, counts
RESUME_WAIT = 60.0      # how long a player may take to get from opening the file to where it stopped


def layout_for(wanted, free, fat32_limit=None):
    """(buffer size, number of files) to use: what the user picked, within the drive's free space.

    Up to 3.5 GB it is one file, as it always was. Above that it spans several
    files of at most 3.5 GB each (FAT32 holds under 4 GB per file). (0, 0) if
    there is no room for a useful buffer.
    """
    total = int(wanted)
    if free is not None:
        total = min(total, int(free) - SPACE_MARGIN)
    if total <= PART_MAX:
        # One file, exactly as before 1.2.2.
        cap = min(total, FAT32_SAFE)
        if fat32_limit:
            cap = min(cap, int(fat32_limit) - 64 * MB)
        cap -= cap % (1 * MB)
        return (cap, 1) if cap >= MIN_CAPACITY else (0, 0)
    per_file = PART_MAX if not fat32_limit else min(PART_MAX, int(fat32_limit) - 64 * MB)
    files = -(-total // per_file)
    part = total // files
    part -= part % (1 * MB)
    return part * files, files


def capacity_for(wanted, free, fat32_limit=None):
    """Buffer size to use (see :func:`layout_for`)."""
    return layout_for(wanted, free, fat32_limit)[0]


def keep_behind_for(capacity, player_cache):
    """How much to keep behind where the player reads, given the player's own cache (bytes), or None.

    The picture is that far behind the reading: up to three quarters of Kodi's cache is ahead of
    the picture, and about 8 s of video wait in its decoder queues (80 MB at 10 MB/s). Playback
    that stops there asks for that data when it is resumed. (Shield, 2026-12-25: 262 MB behind
    with a 512 MB cache; resuming landed 6 MB before the 256 MB kept, and stuttered.)
    """
    if not player_cache:
        return None
    return max(capacity // 8, min(capacity // 4, int(player_cache * 0.75) + 128 * MB))


def _remove(path):
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def discard(folder, sid):
    """Delete a buffer (every file of it) and its index."""
    start = PREFIX + str(sid) + '.'
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if name.startswith(start):
            _remove(os.path.join(folder, name))


def _load(index, buf):
    """The saved record of a buffer, or None if it can't be used."""
    try:
        with open(index) as f:
            rec = json.load(f)
        if rec.get('version') != VERSION:
            return None
        ring = rec['ring']
        cap = int(rec['capacity'])
        files = int(rec.get('files') or 1)
        if int(ring['capacity']) != cap or int(ring.get('files') or 1) != files or not ring['stretches']:
            return None
        if files < 1 or cap % files:
            return None
        for key in ('sid', 'file_id', 'name', 'size'):
            rec[key]
        # The files fill one after the other until the log wraps: each must hold every byte
        # the index points at.
        written = min(cap, max(int(s[1]) + int(s[2]) for s in ring['stretches']))
        part = cap // files
        for i, path in enumerate(engine.part_paths(buf, files)):
            need = min(part, max(0, written - i * part))
            if need and (not os.path.exists(path) or os.path.getsize(path) < need):
                return None
        return rec
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def saved_buffers(folder):
    """[(record, buffer path)] of the buffers kept in ``folder``; deletes buffer files that can't be used
    (left by a crash, or by an older version that deleted them at start)."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found, keep = [], set()
    for name in names:
        if name.startswith(PREFIX) and name.endswith('.json'):
            index = os.path.join(folder, name)
            buf = index[:-5] + '.buf'
            rec = _load(index, buf)
            if rec is not None and os.path.basename(buf) == PREFIX + str(rec['sid']) + '.buf':
                found.append((rec, buf))
                keep.add(index)
                keep.update(engine.part_paths(buf, int(rec.get('files') or 1)))
    for name in names:
        path = os.path.join(folder, name)
        if name.startswith(PREFIX) and path not in keep:
            _remove(path)
    return found


class Session(object):
    """One file being played through a buffer. Thread-safe."""

    def __init__(self, file_id, name, size, folder, capacity, link_fn, connections=8,
                 service='premiumize', max_buffer=192 * MB, log=None, prefill=False, saved=None, files=1,
                 keep_behind=None):
        self.id = str(saved['sid']) if saved else uuid.uuid4().hex[:12]
        self.file_id = file_id
        self.name = name
        self.size = int(size)
        self.folder = folder
        self.capacity = int(capacity)
        self.keep_behind = keep_behind
        self.files = int(saved.get('files') or 1) if saved else int(files)     # buffer files (1 up to 3.5 GB)
        self.connections = connections
        self.service = service
        self.max_buffer = max_buffer
        self.log = log or (lambda msg: None)
        self._link_fn = link_fn         # refresh -> (url, most connections allowed or 0)
        self._link = None
        self.allowed = 0
        self.lock = threading.RLock()
        self.path = os.path.join(folder, '%s%s.buf' % (PREFIX, self.id))
        self.paths = engine.part_paths(self.path, self.files)
        self.index_path = self.path[:-4] + '.json'
        self.ring = None
        self.dl = self.thread = None
        self.anchors = 0
        self.anchored_at = None
        self.anchor_time = 0.0
        self.readers = 0
        self.requests = 0               # the player's requests so far
        self.mover = 0                  # the one that decides where to read ahead, and when it ended (if it did)
        self.mover_left = None
        self.resuming_until = 0.0       # until then the player is on its way to what was kept (see expect)
        self._linking = False
        self.last_active = time.time()
        self.closed = False
        self.error = None
        self.prefill = prefill          # pre-buffered and not played yet: kept until played or replaced
        self.announced = False          # "pre-buffer ready" shown
        self.meta = {}                  # where the file is in the cloud (fid, path), to play it from Downloads
        self.src_link = None            # Real-Debrid: the link to unrestrict again after a restart
        self.play_time = 0.0            # where the player was (seconds), and the file's length
        self.total_time = 0.0
        self.kept = False               # playback stopped part-way: kept to go on from there
        self.parked = False             # no read-ahead running (full, or Kodi restarted)
        self.complete = False           # parked because it was as full as it gets
        self.restored = saved is not None
        if saved:
            self.prefill = bool(saved.get('prefill'))
            self.kept = bool(saved.get('kept'))
            self.complete = bool(saved.get('complete'))
            self.play_time = float(saved.get('play_time') or 0)
            self.total_time = float(saved.get('total_time') or 0)
            self.anchored_at = saved.get('anchored_at')
            self.meta = dict(saved.get('meta') or {})
            self.src_link = saved.get('src_link')
            self.announced = True
            self.parked = True
            # Kodi just started: give the network a minute before reading ahead again on its own
            # (the player may start it at once).
            self.anchor_time = time.time() - RETRY_GAP
            self.ring = engine.RingBuffer(self.path, self.capacity, state=saved['ring'], journal=self._journal,
                                          files=self.files, keep_behind=self.keep_behind)

    # ------------------------------------------------------------ what is in it

    def position(self):
        """Where the player was last (or where the read-ahead started, before any playback)."""
        ring = self.ring
        if ring is None:
            return 0
        reader = ring.reader
        return reader if reader is not None else int(self.anchored_at or 0)

    def full(self):
        """Whether the buffer is as full as it gets ahead of the player."""
        if self.complete:
            return True
        ring, dl = self.ring, self.dl
        if ring is None or dl is None:
            return False
        return dl.state == 'done' or (ring.waiting and ring.filled() > 0)

    def progress(self):
        """(position, bytes buffered from there on, how much that can reach, full)."""
        ring = self.ring
        if ring is None:
            return 0, 0, max(1, min(self.capacity, self.size)), False
        pos = self.position()
        behind, ahead = ring.coverage(pos)
        target = max(1, min(self.size - pos, self.capacity - min(behind, ring.keep_behind)))
        full = self.full()
        if full:
            target = max(1, ahead)
        return pos, ahead, target, full

    def filled(self):
        """(bytes buffered ahead of the player, or of the pre-buffer's start; whether it is full)."""
        pos, ahead, target, full = self.progress()
        return min(ahead, target), full

    def buffered_to(self, pos):
        """End of the data in the buffer from ``pos`` on (``pos`` itself if it isn't there)."""
        ring = self.ring
        return pos + ring.coverage(pos)[1] if ring is not None else pos

    def next_data(self, pos, within, least):
        ring = self.ring
        return ring.next_start(pos, within, least) if ring is not None else None

    def snapshot(self):
        pos, ahead, target, full = self.progress()
        return {'sid': self.id, 'id': self.file_id, 'name': self.name, 'size': self.size,
                'capacity': self.capacity, 'target': target, 'have': min(ahead, target), 'ahead': ahead,
                'pos': pos, 'full': full, 'prefill': self.prefill, 'kept': self.kept, 'parked': self.parked,
                'speed': 0 if full or self.parked else self.speed(), 'playing': self.readers > 0,
                'play_time': self.play_time, 'total_time': self.total_time,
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

    def may_anchor(self, gap):
        """Whether the read-ahead may start again (not more often than every ``gap`` seconds)."""
        return time.time() - self.anchor_time >= gap

    def anchor(self, pos):
        """Read ahead from ``pos``, as a new stretch of the buffer.

        The previous stretch stops growing but stays readable until new
        data wraps around over it.
        """
        with self.lock:
            if self.closed:
                raise engine.Stopped()
            self.anchor_time = time.time()
            old_dl = self.dl
            first = self.anchors == 0 and not self.restored
            if self._link is None:
                self.link()             # also learns how many connections the service allows
            connections = self.connections
            if 2 <= self.allowed < connections:
                connections = self.allowed
            if self.ring is None:
                self.ring = engine.RingBuffer(self.path, self.capacity, journal=self._journal, files=self.files,
                                              keep_behind=self.keep_behind)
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
            self.parked = self.complete = False
            thread.start()
        if first:
            self.log('buffer starts at %s (%s, %d connections)' % (_mb(pos), _mb(self.capacity), connections))
        else:
            self.log('read-ahead moves to %s (buffer had %s-%s)' % (_mb(pos), _mb(was[0]), _mb(was[1])))

    def go_on(self):
        """Read ahead again from the end of what is buffered past the player's position."""
        ring = self.ring
        if ring is None or self.closed:
            return
        pos = self.position()
        if ring.reader is None:
            ring.advance(pos)       # protects what is there: the new stretch only fills the rest
        end = self.buffered_to(pos)
        if end >= self.size:
            self.park(True)
            return
        self.anchor(end)

    def read_on(self, end):
        """Anchor at ``end`` while the player reads what is there: never make it wait for the cloud service.

        After a Kodi restart the link has to be asked for first, which takes a
        while when the internet is down. Meanwhile the buffer has data to play.
        """
        if self._link is not None:
            return self.anchor(end)
        with self.lock:
            if self._linking or self.closed:
                return
            self._linking = True
            self.anchor_time = time.time()

        def ask():
            try:
                self.link()
                self.anchor(self.buffered_to(self.position()))
            except engine.Stopped:
                pass
            except Exception as exc:
                self.error = exc if isinstance(exc, engine.DownloadError) else engine.DownloadError(str(exc))
                self.log('read-ahead could not start: %s' % exc)
            finally:
                self._linking = False

        t = threading.Thread(target=ask, name='pmdl-buffer-link')
        t.daemon = True
        t.start()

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

    def park(self, complete):
        """Stop reading ahead; what is in the buffer stays."""
        with self.lock:
            if self.closed or self.ring is None:
                return
            dl, self.dl, self.thread = self.dl, None, None
            self.parked = True
            self.complete = complete
            self.ring.freeze()
        if dl is not None:
            dl.stop()
        self.save()
        if complete:
            self.log('buffer full (%s from %s); read-ahead parked' % (_mb(self.filled()[0]), _mb(self.position())))

    # ------------------------------------------------------------ playback

    def expect(self, resume):
        """How the player is about to use a kept buffer: go on where it stopped (True), or start over (False).

        To go on, a player first reads the start of the file, and fills its own cache with it,
        before it jumps. That must not move the read-ahead there and wipe what was kept.
        """
        if resume and self.kept:
            self.resuming_until = time.time() + RESUME_WAIT
        else:
            self.resuming_until = 0.0
            if resume is False:
                self.kept = False

    def resuming(self):
        return self.kept and time.time() < self.resuming_until

    def reader_enter(self):
        """A request of the player starts; returns its number."""
        with self.lock:
            self.readers += 1
            self.requests += 1
            self.prefill = False        # it is being played now
            self.last_active = time.time()
            return self.requests

    def reader_exit(self, request=None):
        with self.lock:
            self.readers = max(0, self.readers - 1)
            self.last_active = time.time()
            if request is not None and request == self.mover:
                self.mover_left = time.time()

    def may_move(self, request):
        """Whether this request of the player may decide where to read ahead.

        Not when a newer one already did: this one is then left over from before a seek, and would
        pull the read-ahead back. Unless that newer one ended a while ago: it was only a look.
        """
        with self.lock:
            return (request >= self.mover
                    or (self.mover_left is not None and time.time() - self.mover_left > LEFTOVER))

    def moves(self, request):
        """``request`` decides where to read ahead from now on (see may_move)."""
        with self.lock:
            self.mover, self.mover_left = request, None

    def idle_for(self):
        with self.lock:
            return 0.0 if self.readers else time.time() - self.last_active

    def played(self, play_time, total_time):
        """The player is at ``play_time`` seconds of ``total_time`` (from the service)."""
        if play_time:
            self.play_time = float(play_time)
        if total_time:
            self.total_time = float(total_time)
        self.last_active = time.time()

    def watched(self):
        """Playback stopped near the end: nothing left to buffer for."""
        if self.total_time > 0 and self.play_time > 0:
            return self.play_time >= WATCHED * self.total_time
        return self.position() >= WATCHED * self.size

    def keep(self):
        """Playback stopped part-way: keep the buffer to go on from here later."""
        self.kept = True
        self.save()
        self.log('playback stopped at %s (%s); buffer kept' % (_clock(self.play_time), _mb(self.position())))

    # ------------------------------------------------------------ the index

    def _record(self, ring_state):
        return {'version': VERSION, 'sid': self.id, 'file_id': self.file_id, 'name': self.name,
                'size': self.size, 'capacity': self.capacity, 'files': self.files, 'service': self.service,
                'meta': self.meta,
                'src_link': self.src_link, 'prefill': self.prefill, 'kept': self.kept,
                'complete': self.complete, 'play_time': self.play_time, 'total_time': self.total_time,
                'anchored_at': self.anchored_at, 'saved': time.time(), 'ring': ring_state}

    def _journal(self, ring_state):
        """Called by the ring (with its lock held) before it writes past the last saved state."""
        self._write_index(self._record(ring_state))

    def save(self):
        """Write the index now (where the player was, and what is where)."""
        ring = self.ring
        if ring is None or self.closed:
            return
        with ring.cond:                 # in order with the ring's own journal entries
            self._write_index(self._record(ring._state()))

    def _write_index(self, rec):
        tmp = self.index_path + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(rec, f)
            os.replace(tmp, self.index_path)
        except (OSError, ValueError, TypeError) as exc:
            # An old index could point at data written over since: better none.
            self.log('could not save the buffer index: %s' % exc)
            _remove(self.index_path)

    # ------------------------------------------------------------ the end

    def suspend(self):
        """Kodi is closing: stop reading ahead, keep the buffer and its index for next time."""
        if self.ring is None or self.closed:
            return self.close()
        if not self.prefill:
            self.kept = True
        self.park(self.full())
        with self.lock:
            self.closed = True
            ring, self.ring = self.ring, None
        if ring is not None:
            ring.close()
        self.log('buffer kept for next time')

    def close(self, wait=0.0):
        """Stop reading ahead and delete the buffer file and its index."""
        with self.lock:
            gone = self.closed and self.ring is None and not any(os.path.exists(p) for p in self.paths)
            self.closed = True
            dl, ring = self.dl, self.ring
            self.dl = self.thread = self.ring = None
        if gone:
            return
        if ring is not None:
            ring.freeze()               # no more writes, so no new index either
        if dl is not None:
            dl.stop()
        _remove(self.index_path)

        def cleanup():
            # Frozen, so the stopping read-ahead writes nothing more: the files can go now.
            if ring is not None:
                ring.close()
            left = list(self.paths)
            for _ in range(20):
                for path in list(left):
                    try:
                        os.remove(path)
                        left.remove(path)
                    except FileNotFoundError:
                        left.remove(path)
                    except OSError:
                        pass            # Windows: a reader still has it open
                if not left:
                    return
                time.sleep(0.5)

        t = threading.Thread(target=cleanup, name='pmdl-buffer-cleanup')
        t.daemon = True
        t.start()
        if wait:
            t.join(wait)
        self.log('buffer closed')


def _mb(n):
    return '%d MB' % (int(n) // MB)


def _clock(sec):
    sec = int(sec or 0)
    return '%d:%02d:%02d' % (sec // 3600, (sec % 3600) // 60, sec % 60)
