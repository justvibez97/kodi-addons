# -*- coding: utf-8 -*-
"""Download queue that lives in the service: persistence, scheduling, runners."""
import os
import threading
import time
import traceback
import urllib.request

import xbmcvfs

from . import bufstream, common, discs, engine, sources, storage
from .api import ApiError

ORDER = {'downloading': 0, 'queued': 1, 'paused': 2, 'failed': 3, 'done': 4}
SPACE_MARGIN = 200 * 1024 * 1024
ROOM_RATE = 5 * 1024 * 1024         # bytes/s for all downloads together while the menus are in use
SPILL_SIZE = 512 * 1024 * 1024      # temporary file for pieces that arrive before their turn
MAX_AUTO_RETRIES = 6


class Runner(threading.Thread):
    """Runs one job's download in its own thread."""

    def __init__(self, mgr, job_id):
        threading.Thread.__init__(self, name='pmdl-job-%s' % job_id)
        self.daemon = True
        self.mgr = mgr
        self.job_id = job_id
        self.dl = None
        self.reason = None
        self._stop_evt = threading.Event()

    def stop(self, reason):
        self.reason = reason
        self._stop_evt.set()
        dl = self.dl
        if dl is not None:
            dl.stop()

    @property
    def stopping(self):
        return self._stop_evt.is_set()

    def run(self):
        self.mgr._run_job(self)


class StreamSource(object):
    """What the local playback server needs to know about one job."""

    def __init__(self, mgr, job_id):
        self.mgr = mgr
        self.id = job_id
        with mgr.lock:
            job = mgr.jobs[job_id]
            self.size = job['size']
            self.name = job['name']
            self.dest = job['dest']
            self.part = job['part']
            # "Play now" with a known length: the service's guard pauses playback before it
            # catches up, so the stream waits for the download rather than racing it.
            self.guarded = bool(job.get('duration')) and common.setting_bool('play_when_safe')

    def _job(self):
        return self.mgr.jobs.get(self.id) or {}

    def done(self):
        return self._job().get('status') == 'done' and os.path.exists(self.dest)

    def path(self):
        return self.dest if self.done() else self.part

    def reading(self, pos):
        """The player has read up to byte ``pos`` (play while downloading)."""
        self.mgr.served[self.id] = (pos, time.time())

    def written(self):
        if self.done():
            return self.size
        runner = self.mgr.runners.get(self.id)
        dl = runner.dl if runner else None
        if dl is not None and dl.state in ('running', 'done'):
            return dl.written
        try:
            return min(os.path.getsize(self.part), self.size)
        except OSError:
            return 0

    def downloading(self):
        runner = self.mgr.runners.get(self.id)
        return bool(runner and runner.is_alive() and not runner.stopping)

    def speed(self):
        runner = self.mgr.runners.get(self.id)
        dl = runner.dl if runner else None
        return dl.stats()['speed'] if dl is not None else 0

    def link(self, refresh=False):
        return self.mgr.link(self.id, refresh)


class Manager(object):
    def __init__(self):
        self.lock = threading.RLock()
        self.path = os.path.join(common.profile_dir(), 'jobs.json')
        data = common.read_json(self.path, {})
        self.jobs = dict((j['id'], j) for j in data.get('jobs', []))
        self.runners = {}
        self.events = []            # (kind, job dict) for the service to announce
        self._links = {}
        self._chunks = {}           # job id -> most connections the service allows (0: no limit given)
        self._dirty = False
        self._saved_at = 0
        self.buffers = {}           # session id -> bufstream.Session ("Stream with buffer")
        self._restore_buffers()
        self.served = {}            # job id -> (byte the player read up to, when): "Play now" playback
        self.line_path = os.path.join(common.profile_dir(), 'line.json')
        self.line = common.read_json(self.line_path, [])   # [(time, bytes/s)]: minutes of steady downloading
        self._line_mark = None
        resume = common.setting_bool('resume_on_start')
        for job in self.jobs.values():
            if job['status'] in ('downloading', 'queued'):
                job['status'] = 'queued' if resume else 'paused'
            if job['status'] != 'done':
                job['written'] = self._part_size(job)
        self.save(force=True)

    # ------------------------------------------------------------- persistence

    @staticmethod
    def _spill_path(part):
        return part + '.ahead'

    @staticmethod
    def _part_size(job):
        try:
            return min(os.path.getsize(job['part']), job['size'])
        except OSError:
            return 0

    def save(self, force=False):
        with self.lock:
            if not force and not self._dirty:
                return
            for job_id, runner in self.runners.items():
                dl = runner.dl
                if dl is not None and job_id in self.jobs and dl.state == 'running':
                    self.jobs[job_id]['written'] = dl.written
            data = {'version': 1, 'jobs': list(self.jobs.values())}
            self._dirty = False
            self._saved_at = time.time()
        try:
            common.write_json(self.path, data)
        except OSError as exc:
            common.log('could not save jobs: %s' % exc)

    def _touch(self):
        self._dirty = True

    # ------------------------------------------------------------- queries

    def snapshot(self):
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda j: (
                ORDER.get(j['status'], 9), -(j.get('finished') or 0) if j['status'] == 'done' else j.get('prio', 0)))
            out = []
            for job in jobs:
                item = dict(job)
                item['have'] = job.get('written', 0)
                runner = self.runners.get(job['id'])
                if runner is not None:
                    dl = runner.dl
                    if dl is not None and dl.state in ('running', 'starting'):
                        st = dl.stats()
                        item.update(have=st['have'], speed=st['speed'], eta=st['eta'],
                                    conns=st['connections'], retrying=st['retrying'],
                                    phase=dl.state, note=st['note'], making_room=dl.making_room,
                                    written=st['written'], write_speed=st['write_speed'],
                                    buffered=st['buffered'], reconnects=st['reconnects'])
                    else:
                        item['phase'] = 'starting'
                out.append(item)
            return out

    def stream_source(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                return None
        return StreamSource(self, job_id)

    # ------------------------------------------------------------- stream with buffer

    @staticmethod
    def _buffer_folders():
        """Where buffer files may go: the download folder if it is there, else Kodi's temp folder."""
        folders = []
        root = common.setting('download_path')
        if root and os.path.isdir(root):
            folders.append(root)
        temp = xbmcvfs.translatePath('special://temp/')
        if temp and os.path.isdir(temp):
            folders.append(temp)
        return folders

    def buffer_snapshot(self):
        """Every stream buffer: what is in it, for the Downloads list and the progress bar."""
        with self.lock:
            sessions = list(self.buffers.values())
        return [s.snapshot() for s in sessions if not s.closed]

    def buffer_cancel(self, sid):
        """Delete a stream buffer (from Downloads)."""
        with self.lock:
            sess = self.buffers.pop(sid, None)
        if sess is not None:
            sess.close()
            common.log('stream buffer deleted: %s' % sess.name)
        return sess is not None

    def _new_buffer(self, file_id, name, size, folder, capacity, src_link=None, prefill=False, saved=None,
                    files=1):
        sess = bufstream.Session(
            file_id, name, size, folder, capacity,
            link_fn=lambda refresh: sources.resolve(file_id, src_link),
            connections=sources.connections_for(file_id), service=sources.service_name(file_id),
            max_buffer=max(32, common.setting_int('buffer_mb', 192)) * engine.MB,
            log=lambda m: common.log('%s: %s' % (name, m)), prefill=prefill, saved=saved, files=files,
            keep_behind=bufstream.keep_behind_for(capacity, common.player_cache()))
        sess.src_link = src_link
        return sess

    def _restore_buffers(self):
        """Bring back the buffer kept when Kodi last closed (or was killed); delete any other."""
        found = []
        for folder in self._buffer_folders():
            found += [(rec, folder) for rec, _path in bufstream.saved_buffers(folder)]
        found.sort(key=lambda x: x[0].get('saved') or 0, reverse=True)
        for i, (rec, folder) in enumerate(found):
            if i == 0:
                try:
                    sess = self._new_buffer(rec['file_id'], rec['name'], rec['size'], folder, rec['capacity'],
                                            rec.get('src_link'), saved=rec)
                    self.buffers[sess.id] = sess
                    common.log('stream buffer kept from last time: %s (%s buffered from %s)' % (
                        sess.name, common.human_gb(sess.filled()[0]), common.human_gb(sess.position())))
                    continue
                except Exception as exc:
                    common.log('could not reopen the stream buffer of %s: %s' % (rec.get('name'), exc))
            bufstream.discard(folder, str(rec['sid']))

    def buffer_start(self, file_id, name, size, src_link=None, prefill=False, meta=None, resume=None):
        """Open a "Stream with buffer" session.

        It starts reading when the player asks; with ``prefill`` it starts at
        once from the beginning of the file and fills the buffer before
        playback (a pre-buffer). There is one buffer: a session for the same
        file is reused (playing a pre-buffered file starts with a full lead),
        one for another file replaces it. ``resume``: the player will go on where it
        stopped (True) or start over (False); None if that isn't known.
        """
        with self.lock:
            for sess in self.buffers.values():
                if sess.file_id == file_id and not sess.closed:
                    if meta:
                        sess.meta.update(meta)
                    if prefill and not sess.started():
                        sess.prefill = True
                        sess.anchor(0)
                    kept = sess.kept
                    if not prefill:
                        sess.expect(resume)
                    return {'sid': sess.id, 'capacity': sess.capacity, 'folder': sess.folder, 'reused': True,
                            'kept': kept, 'play_time': sess.play_time}
            old = [self.buffers.pop(sid) for sid in list(self.buffers)]
        for sess in old:
            sess.close(wait=5)                  # one buffer: the new file replaces the old one (its space too)
        wanted = max(256, common.setting_int('stream_buffer_mb', 3584)) * engine.MB
        folder, capacity, files, problems = None, 0, 1, []
        for candidate in self._buffer_folders():
            problem = storage.check_writable(candidate)
            if problem:
                problems.append(problem)
                continue
            capacity, files = bufstream.layout_for(wanted, storage.free_space(candidate),
                                                   storage.max_file_size(candidate))
            if capacity:
                folder = candidate
                break
            problems.append('Not enough free space on %s for the stream buffer (needs at least %s).' % (
                candidate, common.human_gb(bufstream.MIN_CAPACITY + bufstream.SPACE_MARGIN)))
        if folder is None:
            raise engine.DownloadError(problems[0] if problems else 'No folder for the stream buffer.',
                                       permanent=True)
        sess = self._new_buffer(file_id, name, size, folder, capacity, src_link, prefill=prefill, files=files)
        sess.meta.update(meta or {})
        with self.lock:
            self.buffers[sess.id] = sess
        common.log('%s: %s (%s buffer%s in %s)' % ('pre-buffer' if prefill else 'stream with buffer', name,
                                                  common.human_gb(capacity),
                                                  ' in %d files' % files if files > 1 else '', folder))
        if prefill:
            try:
                sess.anchor(0)
            except Exception:
                with self.lock:
                    self.buffers.pop(sess.id, None)
                sess.close()
                raise
        return {'sid': sess.id, 'capacity': capacity, 'folder': folder, 'reused': False}

    def buffer_session(self, sid):
        return self.buffers.get(sid)

    def buffer_tick(self, playing='', play_time=None, total_time=None):
        """Every second, from the service: follow playback, and look after buffers nobody plays.

        When playback stops part-way the buffer is kept (near the end: dropped). A
        buffer that is as full as it gets parks its read-ahead; one that stopped
        before it was full (an error, or Kodi restarted) starts again a minute later.
        """
        with self.lock:
            items = list(self.buffers.items())
        gone = []
        for sid, sess in items:
            if sess.closed:
                continue
            if '/buffered/%s/' % sid in (playing or ''):
                sess.played(play_time, total_time)
                continue
            if sess.idle_for() <= bufstream.IDLE_STOP:
                continue
            if not sess.prefill and not sess.kept:
                if sess.watched():
                    gone.append(sid)
                    continue
                sess.keep()
            try:
                if sess.full():
                    if not sess.parked:
                        sess.park(True)
                elif not sess.running() and sess.may_anchor(bufstream.RETRY_AFTER):
                    sess.go_on()
            except Exception as exc:
                sess.error = exc if isinstance(exc, engine.DownloadError) else engine.DownloadError(str(exc))
                common.log('%s: buffer read-ahead failed: %s' % (sess.name, exc))
        with self.lock:
            dropped = [self.buffers.pop(sid) for sid in gone if sid in self.buffers]
        for sess in dropped:
            common.log('%s: watched to the end; buffer deleted' % sess.name)
            sess.close()

    def buffer_events(self):
        """('ready' | 'failed', name, detail) for pre-buffers, each told once."""
        out = []
        with self.lock:
            sessions = [s for s in self.buffers.values() if s.prefill and not s.announced]
        for sess in sessions:
            have, full = sess.filled()
            if sess.error is not None:
                sess.announced = True
                out.append(('failed', sess.name, str(sess.error)))
            elif full:
                sess.announced = True
                out.append(('ready', sess.name, common.human_gb(have)))
        return out

    def link(self, job_id, refresh=False):
        cached = self._links.get(job_id)
        if cached and not refresh and time.time() - cached[1] < 1800:
            return cached[0]
        with self.lock:
            src_link = (self.jobs.get(job_id) or {}).get('src_link')
        link, chunks = sources.resolve(job_id, src_link)
        self._links[job_id] = (link, time.time())
        self._chunks[job_id] = chunks
        return link

    # ------------------------------------------------------------- commands

    def enqueue(self, items, root, start_id=None):
        """Add files. ``items``: dicts with id, name, size, rel (folder parts), subs."""
        added, skipped = [], []
        with self.lock:
            prio = max([j.get('prio', 0) for j in self.jobs.values()] or [0]) + 1
            for it in items:
                job_id = it['id']
                job = self.jobs.get(job_id)
                if job is not None:
                    if it.get('disc') and job.get('disc'):
                        # Chosen again: how much of the disc was chosen may have changed, not where it is.
                        job['disc'] = dict(it['disc'], root=job['disc']['root'])
                    if job['status'] == 'done' and os.path.exists(job['dest']):
                        skipped.append(job_id)
                        continue
                    if job['status'] == 'done':
                        # Finished earlier but the file is gone: fetch again into today's folder.
                        folder = os.path.join(root, common.safe_rel(it.get('rel') or []))
                        job['dest'] = os.path.join(folder, common.safe_name(it['name']))
                        job['part'] = job['dest'] + '.part'
                        job.update(written=0, sub_paths=[])
                    if job['status'] in ('paused', 'failed', 'done'):
                        job.update(status='queued', error=None, retries=0, retry_at=None)
                        added.append(job_id)
                    else:
                        skipped.append(job_id)
                    continue
                folder = os.path.join(root, common.safe_rel(it.get('rel') or []))
                dest = os.path.join(folder, common.safe_name(it['name']))
                self.jobs[job_id] = {
                    'id': job_id, 'name': it['name'], 'size': int(it['size']),
                    'dest': dest, 'part': dest + '.part', 'status': 'queued', 'written': 0,
                    'error': None, 'added': time.time(), 'finished': None, 'prio': prio,
                    'subs': it.get('subs') or [], 'sub_paths': [], 'retries': 0, 'retry_at': None,
                    'cloud_path': it.get('cloud_path', ''), 'src_link': it.get('src_link'),
                }
                if it.get('disc'):
                    # A stream of a Blu-ray/DVD disc folder: which disc, and where it lives on the drive.
                    disc = dict(it['disc'])
                    disc['root'] = os.path.join(root, common.safe_rel(disc.get('rel') or []))
                    self.jobs[job_id]['disc'] = disc
                self.jobs[job_id]['written'] = self._part_size(self.jobs[job_id])
                prio += 1
                added.append(job_id)
            self._touch()
        if start_id:
            self.start_now(start_id)
        self.tick()
        return {'added': added, 'skipped': skipped}

    def start_now(self, job_id):
        """Move a job to the front and start it at once, pausing another if needed."""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return False
            if job['status'] == 'done' and os.path.exists(job['dest']):
                return True
            job['prio'] = min([j.get('prio', 0) for j in self.jobs.values()] or [0]) - 1
            current = self.runners.get(job_id)
            if current is not None and current.is_alive():
                if current.stopping and current.reason == 'pause':
                    # Still winding down from a pause: let it re-queue itself and
                    # tick() restarts it once the old thread is gone (one writer per file).
                    current.reason = 'preempt'
                    job['status'] = 'queued'
                    self._touch()
                return True
            job.update(status='queued', error=None, retry_at=None)
            limit = max(1, common.setting_int('max_concurrent', 1))
            busy = [jid for jid, r in self.runners.items() if r.is_alive() and not r.stopping]
            if len(busy) >= limit:
                victim = max(busy, key=lambda jid: self.jobs.get(jid, {}).get('prio', 0))
                self.runners[victim].stop('preempt')
            self._start(job)
            self._touch()
        return True

    def pause(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job['status'] == 'done':
                return
            runner = self.runners.get(job_id)
            if runner is not None:
                runner.stop('pause')
            job['status'] = 'paused'
            job['retry_at'] = None
            self._touch()

    def resume(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None and job['status'] in ('paused', 'failed'):
                job.update(status='queued', error=None, retries=0, retry_at=None)
                self._touch()
        self.tick()

    def each(self, command, job_ids):
        """Do something to several jobs (a disc's files) at once: none starts because another stopped."""
        with self.lock:
            if command == self.start_now:
                front = min([j.get('prio', 0) for j in self.jobs.values()] or [0]) - len(job_ids)
                for n, job_id in enumerate(job_ids):
                    if job_id in self.jobs:
                        self.jobs[job_id]['prio'] = front + n
                        if self.jobs[job_id]['status'] in ('paused', 'failed'):
                            self.jobs[job_id].update(status='queued', error=None, retries=0, retry_at=None)
                job_ids = job_ids[:1]
            for job_id in job_ids:
                command(job_id)

    def pause_all(self):
        for job_id in list(self.jobs):
            if self.jobs[job_id]['status'] in ('queued', 'downloading'):
                self.pause(job_id)

    def resume_all(self):
        for job_id in list(self.jobs):
            if self.jobs[job_id]['status'] in ('paused', 'failed'):
                self.resume(job_id)

    def cancel(self, job_id):
        """Stop and forget a job, deleting its partial file."""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            runner = self.runners.get(job_id)
            if runner is not None and runner.is_alive():
                job['status'] = 'paused'
                runner.stop('cancel')       # the runner deletes the part file and the job
                return
            self.jobs.pop(job_id, None)
            self._touch()
        self._remove_file(job['part'])
        self._remove_file(self._spill_path(job['part']))

    def delete_local(self, job_id):
        with self.lock:
            job = self.jobs.pop(job_id, None)
            self._touch()
        if job is None:
            return
        for path in [job['dest'], job['part'], self._spill_path(job['part'])] + list(job.get('sub_paths') or []):
            self._remove_file(path)
        self._remove_empty_dirs(os.path.dirname(job['dest']))

    def forget(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None and job['status'] == 'done':
                self.jobs.pop(job_id, None)
                self._touch()

    def clear_finished(self):
        with self.lock:
            # A disc is finished when all its files are.
            busy = set(discs.root_of(job) for job in self.jobs.values() if job['status'] != 'done')
            for job_id in [j for j, job in self.jobs.items()
                           if job['status'] == 'done' and (not job.get('disc') or discs.root_of(job) not in busy)]:
                self.jobs.pop(job_id, None)
            self._touch()

    @staticmethod
    def _remove_file(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def _remove_empty_dirs(self, folder):
        root = os.path.normpath(common.setting('download_path') or '')
        while folder and os.path.normpath(folder) != root and len(folder) > 3:
            try:
                os.rmdir(folder)        # only succeeds when empty
            except OSError:
                return
            folder = os.path.dirname(folder)

    # ------------------------------------------------------------- scheduling

    def tick(self):
        """Reap finished runners, schedule retries, start queued jobs."""
        now = time.time()
        with self.lock:
            for job_id, runner in list(self.runners.items()):
                if not runner.is_alive():
                    del self.runners[job_id]
            for job in self.jobs.values():
                if job['status'] == 'failed' and job.get('retry_at') and now >= job['retry_at']:
                    job.update(status='queued', retry_at=None)
                    self._touch()
            limit = max(1, common.setting_int('max_concurrent', 1))
            busy = len([r for r in self.runners.values() if not r.stopping])
            waiting = sorted([j for j in self.jobs.values()
                              if j['status'] == 'queued' and j['id'] not in self.runners],
                             key=lambda j: j.get('prio', 0))
            while waiting and busy < limit:
                self._start(waiting.pop(0))
                busy += 1
        self._measure_line(now)
        if self._dirty or (self.runners and now - self._saved_at > 5):
            self._dirty = True
            self.save()

    def make_room(self, on):
        """Slow the running downloads down while the menus are in use (or let them go again).

        All add-ons share one Python: with a download at full speed on many connections, another
        add-on's menu waits for its turn thousands of times (seen on the Shield, 2027-01-01).
        """
        with self.lock:
            dls = [r.dl for r in self.runners.values() if r.dl is not None and r.dl.state in ('starting', 'running')]
        for dl in dls:
            dl.make_room(ROOM_RATE // len(dls) if on else 0)

    # ------------------------------------------------------------- the line's steady speed

    def _measure_line(self, now):
        """Every minute a download runs flat out, note its speed.

        The first minutes of a download can be much faster than what the line
        keeps up later (seen 2026-12-11: 32 MB/s for 2 minutes, then ~14), so
        "Play now" plans with what downloads actually sustained, not with the
        speed of the moment.
        """
        with self.lock:
            dls = [r.dl for r in self.runners.values() if r.dl is not None and r.dl.state == 'running']
        if not dls or any(d.max_rate for d in dls) or any(d.started_at and now - d.started_at < 150 for d in dls):
            self._line_mark = None          # nothing running, a speed limit, or still in its first minutes
            return
        got = sum(d.received for d in dls)
        if self._line_mark is None or got < self._line_mark[1]:
            self._line_mark = (now, got)
            return
        t0, g0 = self._line_mark
        if now - t0 >= 60:
            self.line.append((now, (got - g0) / (now - t0)))
            self.line = self.line[-120:]
            self._line_mark = (now, got)
            try:
                common.write_json(self.line_path, self.line)
            except OSError:
                pass

    def line_speed(self):
        """What downloads sustained lately (bytes/s): the low quarter of the last hour of minutes, or None."""
        recent = sorted(rate for t, rate in self.line if time.time() - t < 3 * 86400)[-60:]
        if len(recent) < 5:
            return None
        return recent[len(recent) // 4]

    def set_duration(self, job_id, seconds):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None and seconds:
                job['duration'] = float(seconds)
                self._touch()

    def _start(self, job):
        job['status'] = 'downloading'
        job['error'] = None
        runner = Runner(self, job['id'])
        self.runners[job['id']] = runner
        runner.start()

    def active(self):
        with self.lock:
            return any(not r.stopping for r in self.runners.values())

    def shutdown(self, budget=3.0):
        """Stop every download quickly: Kodi kills services that take over ~5 s."""
        deadline = time.time() + budget
        with self.lock:
            old = [self.buffers.pop(sid) for sid in list(self.buffers)]
        for sess in old:
            try:
                if not sess.prefill and sess.watched():
                    sess.close(wait=0.5)
                else:
                    sess.suspend()      # kept for next time
            except Exception as exc:
                common.log('could not keep the stream buffer: %s' % exc)
        with self.lock:
            runners = list(self.runners.values())
        for runner in runners:
            runner.stop('shutdown')
        for runner in runners:
            runner.join(max(0.05, deadline - time.time()))
        self.save(force=True)

    # ------------------------------------------------------------- the actual work

    def _run_job(self, runner):
        job_id = runner.job_id
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            name, size, dest, part = job['name'], job['size'], job['dest'], job['part']
            subs = list(job.get('subs') or [])
        folder = os.path.dirname(dest)
        try:
            problem = storage.check_writable(folder)
            if problem:
                raise engine.DownloadError(problem, permanent=True)
            limit = storage.max_file_size(folder)
            if limit and size > limit:
                raise engine.DownloadError(
                    'This drive is FAT32, which can\'t store files over 4 GB (this one is %s). '
                    'Reformat it as exFAT or NTFS, or choose another folder.' % common.human_gb(size),
                    permanent=True)
            self._remove_file(self._spill_path(part))       # left behind when Kodi was killed
            need = size - self._part_size(job)
            free = storage.free_space(folder)
            if free is not None and free < need + SPACE_MARGIN:
                raise engine.DownloadError('Not enough space: needs %s more, %s free.' % (
                    common.human_gb(need), common.human_gb(free)), permanent=True)
            if subs and common.setting_bool('subtitles'):
                self._fetch_subs(job_id, folder, subs)
            if runner.stopping:
                raise engine.Stopped()

            connections = sources.connections_for(job_id)
            if sources.is_rd(job_id):
                self.link(job_id, refresh=True)     # also tells how many connections Real-Debrid allows
                chunks = self._chunks.get(job_id) or 0
                if 2 <= chunks < connections:
                    common.log('%s: Real-Debrid allows %d connections' % (name, chunks))
                    connections = chunks
            if runner.stopping:
                raise engine.Stopped()

            spare = SPILL_SIZE if free is None else min(SPILL_SIZE, free - need - SPACE_MARGIN)
            sink = engine.FileSink(part, resume=True)
            dl = engine.Downloader(
                lambda refresh: self.link(job_id, refresh), sink, size=size,
                connections=connections, service=sources.service_name(job_id),
                max_buffer=max(32, common.setting_int('buffer_mb', 192)) * engine.MB,
                max_rate=max(0, common.setting_int('max_speed', 0)) * engine.MB,
                spill=engine.SpillFile(self._spill_path(part), spare),
                log=lambda m: common.log('%s: %s' % (name, m)))   # rare events only: worth keeping in the log
            runner.dl = dl
            if runner.stopping:
                dl.stop()
            common.log('downloading %s (%s, %d connections)' % (name, common.human_gb(size), dl.connections))
            t0 = time.time()
            result = dl.run()
            if result == 'done':
                self._finish(job_id, part, dest)
                took = time.time() - t0
                common.log('finished %s in %ds (avg %s)' % (
                    name, took, common.human_speed((size - dl.start_offset) / max(took, 0.001))))
                return
            raise engine.Stopped()
        except engine.Stopped:
            self._stopped(runner)
        except (engine.DownloadError, ApiError) as exc:
            if runner.stopping:
                self._stopped(runner)
                return
            permanent = getattr(exc, 'permanent', False) or getattr(exc, 'code', None) in (
                'authentication_failed', 'not_found', 'no_key', 'permission_denied', 'file_unavailable')
            self._failed(job_id, str(exc), permanent)
        except Exception as exc:
            common.log('job %s crashed: %s' % (name, traceback.format_exc()))
            self._failed(job_id, 'Unexpected error: %s' % exc, True)

    def _fetch_subs(self, job_id, folder, subs):
        paths = []
        for sub in subs:
            target = os.path.join(folder, common.safe_name(sub['target']))
            if not os.path.exists(target):
                try:
                    link, _chunks = sources.resolve(sub['id'], sub.get('src_link'))
                    req = urllib.request.Request(link, headers={'User-Agent': engine.USER_AGENT})
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        data = resp.read(20 * 1024 * 1024)
                    with open(target, 'wb') as f:
                        f.write(data)
                except Exception as exc:
                    common.log('subtitle %s skipped: %s' % (sub.get('name'), exc))
                    continue
            paths.append(target)
        with self.lock:
            if job_id in self.jobs:
                self.jobs[job_id]['sub_paths'] = paths
                self._touch()

    def _finish(self, job_id, part, dest):
        for attempt in range(20):
            try:
                os.replace(part, dest)
                break
            except OSError as exc:
                # Windows refuses while the file is open for playback; Android doesn't care.
                if attempt == 19:
                    self._failed(job_id, 'Could not rename the finished file: %s' % exc, True)
                    return
                time.sleep(1)
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            job.update(status='done', written=job['size'], finished=time.time(), error=None,
                       retry_at=None, retries=0)
            self.events.append(('done', dict(job)))
            self._touch()
        self.save(force=True)

    def _stopped(self, runner):
        job_id = runner.job_id
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            job['written'] = self._part_size(job)
            if runner.reason == 'cancel':
                self.jobs.pop(job_id, None)
                self._touch()
                part = job['part']
            else:
                if runner.reason == 'preempt':
                    job['status'] = 'queued'
                elif runner.reason == 'pause':
                    job['status'] = 'paused'
                # 'shutdown': leave as is; startup decides whether to resume.
                self._touch()
                part = None
        if part:
            self._remove_file(part)
            self._remove_file(self._spill_path(part))
        self.save(force=True)

    def _failed(self, job_id, message, permanent):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            job['written'] = self._part_size(job)
            job['status'] = 'failed'
            job['error'] = message
            retries = job.get('retries', 0)
            if not permanent and common.setting_bool('auto_retry') and retries < MAX_AUTO_RETRIES:
                job['retries'] = retries + 1
                job['retry_at'] = time.time() + 20 * (2 ** retries)
            else:
                job['retry_at'] = None
                self.events.append(('failed', dict(job)))
            self._touch()
        common.log('failed %s: %s' % (job_id, message))
        self.save(force=True)
