# -*- coding: utf-8 -*-
"""Local HTTP server run by the service (127.0.0.1 only).

* ``/stream/<job id>/<name>`` lets Kodi's player open a file that is still
  downloading. Bytes already on disk are served from disk; bytes that
  aren't there yet (including a seek far ahead) are fetched straight from
  the cloud service, while the download keeps running.
* ``/api/...`` is how the plugin side (a separate Kodi Python instance)
  talks to the download queue.
"""
import json
import os
import re
import select
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import bufstream, common, engine

BLOCK = 1024 * 1024
SWITCH_BACK = 8 * 1024 * 1024
# A guarded "Play now" never reads from the cloud for bytes this close past the download: a
# second stream would share the line with the download and slow both (seen 2026-12-11:
# download down to 1.1 MB/s while the player read from the cloud). Far seeks still do.
GUARD_GAP = 256 * 1024 * 1024
# Stream with buffer: a read up to NEAR past the buffer waits for it; reading
# REANCHOR_AFTER bytes outside it means the player really moved there.
NEAR = 32 * 1024 * 1024
REANCHOR_AFTER = 16 * 1024 * 1024
# Buffered data beginning this close ahead of a read is reached over the one cloud connection. A
# larger gap is faster read ahead over all connections, from where the player is.
GAP = 24 * 1024 * 1024
BUFFER_WAIT = 30.0
# Reads this close to the end of the file are usually a player looking at an
# index (MKV cues, an MP4 header at the end): they don't move the read-ahead.
TAIL = 64 * 1024 * 1024
# Kodi gives up on a stream that sends nothing for 20 s, tries twice more, then ends playback
# (Kodi 21.2, 2026-12-25: back in the menu about a minute after the buffer ran dry). So the last
# RESERVE bytes of the buffer are held back while more is on its way, and if nothing comes (the
# internet is gone) they go out DRIBBLE bytes at a time: playback waits, for up to an hour.
RESERVE = 1024 * 1024
DRIBBLE = 512
DRIBBLE_EVERY = 2.0


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets two programs share a port: don't.
    allow_reuse_address = os.name != 'nt'

    def __init__(self, *args, **kwargs):
        # Kodi waits for every Python thread before it can unload the service,
        # so each open connection is tracked and closed on shutdown. (Kodi's
        # own player keeps idle keep-alive connections open otherwise.)
        self._open = set()
        self._open_lock = threading.Lock()
        ThreadingHTTPServer.__init__(self, *args, **kwargs)

    def process_request(self, request, client_address):
        with self._open_lock:
            self._open.add(request)
        ThreadingHTTPServer.process_request(self, request, client_address)

    def shutdown_request(self, request):
        with self._open_lock:
            self._open.discard(request)
        ThreadingHTTPServer.shutdown_request(self, request)

    def close_connections(self):
        with self._open_lock:
            open_now = list(self._open)
        for sock in open_now:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            # On Windows a shutdown doesn't wake a thread already waiting on the socket (an idle
            # keep-alive connection waiting for Kodi's next request); closing the handle does.
            try:
                getattr(sock, '_real_close', sock.close)()
            except OSError:
                pass

    def handle_error(self, request, client_address):
        pass


class _ClientGone(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'DebridDL/1.1'
    timeout = 20            # idle keep-alive connections end after this
    manager = None
    token = None
    stopping = threading.Event()        # the service is stopping: every stream ends now
    remotes = set()                     # open reads from the cloud, closed when stopping
    remotes_lock = threading.Lock()

    def log_message(self, fmt, *args):
        common.debug('http: ' + re.sub(r'token=\w+', 'token=...', fmt % args))

    # ------------------------------------------------------------- routing

    def do_HEAD(self):
        self._route(head=True)

    def do_GET(self):
        self._route(head=False)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path != '/api/cmd':
            return self._send_json({'error': 'not found'}, 404)
        try:
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length).decode('utf-8') or '{}')
        except ValueError:
            return self._send_json({'error': 'bad json'}, 400)
        if body.get('token') != self.token:
            return self._send_json({'error': 'forbidden'}, 403)
        try:
            result = self._command(body.get('cmd'), body.get('args') or {})
        except Exception as exc:
            common.log('command %s failed: %s' % (body.get('cmd'), exc))
            return self._send_json({'error': str(exc)}, 500)
        self._send_json({'ok': True, 'result': result})

    def _route(self, head):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == '/api/status':
            query = urllib.parse.parse_qs(parts.query)
            if (query.get('token') or [''])[0] != self.token:
                return self._send_json({'error': 'forbidden'}, 403)
            return self._send_json({'jobs': self.manager.snapshot(), 'active': self.manager.active(),
                                    'buffers': self.manager.buffer_snapshot(),
                                    'line_speed': self.manager.line_speed()})
        m = re.match(r'^/stream/([^/]+)/', path)
        if m:
            return self._stream(urllib.parse.unquote(m.group(1)), head)
        m = re.match(r'^/buffered/([^/]+)/', path)
        if m:
            return self._stream_buffered(m.group(1), head)
        self._send_json({'error': 'not found'}, 404)

    def _command(self, cmd, args):
        mgr = self.manager
        job_id = args.get('id')
        if cmd == 'enqueue':
            return mgr.enqueue(args['items'], args['root'], start_id=args.get('start_id'))
        if cmd == 'start_now' and job_id:
            return mgr.start_now(job_id)
        if cmd == 'set_duration':
            return mgr.set_duration(job_id, args.get('duration'))
        if cmd == 'buffer_start':
            meta = dict((k, args[k]) for k in ('fid', 'path') if args.get(k))
            return mgr.buffer_start(job_id, args['name'], int(args['size']), args.get('src_link'),
                                    prefill=bool(args.get('prefill')), meta=meta, resume=args.get('resume'))
        if cmd == 'buffer_cancel':
            return mgr.buffer_cancel(args.get('sid'))
        simple = {'pause': mgr.pause, 'resume': mgr.resume, 'cancel': mgr.cancel,
                  'delete_local': mgr.delete_local, 'forget': mgr.forget}
        if args.get('ids'):             # the files of a disc
            return mgr.each(mgr.start_now if cmd == 'start_now' else simple[cmd], args['ids'])
        if cmd in simple:
            return simple[cmd](job_id)
        bulk = {'pause_all': mgr.pause_all, 'resume_all': mgr.resume_all,
                'clear_finished': mgr.clear_finished}
        if cmd in bulk:
            return bulk[cmd]()
        raise ValueError('unknown command %r' % cmd)

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode('utf-8')
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    # ------------------------------------------------------------- streaming

    def _range(self, size):
        """(start, end, partial) from the Range header, or None after answering 416."""
        start, end = 0, size - 1
        rng = self.headers.get('Range')
        if not rng:
            return start, end, False
        m = re.match(r'bytes=(\d*)-(\d*)', rng.strip())
        if not m or (not m.group(1) and not m.group(2)):
            self._range_error(size)
            return None
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:
            start = max(0, size - int(m.group(2)))
        end = min(end, size - 1)
        if start > end or start >= size:
            self._range_error(size)
            return None
        return start, end, True

    def _serve(self, label, name, size, head, pump):
        rng = self._range(size)
        if rng is None:
            return
        start, end, partial = rng
        try:
            self.send_response(206 if partial else 200)
            self.send_header('Content-Type', common.mime_for(name))
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(end - start + 1))
            if partial:
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
            self.end_headers()
            if head:
                return
            # No timeout while streaming: a paused player stops reading for as
            # long as it likes. Shutdown still ends it by closing the socket.
            self.connection.settimeout(None)
            pump(start, end)
            self.connection.settimeout(self.timeout)    # idle again: a waiting keep-alive ends in time
        except (_ClientGone, engine.Stopped):
            self.close_connection = True
        except (ConnectionError, OSError) as exc:
            common.debug('stream %s ended: %s' % (label, exc))
            self.close_connection = True
        except engine.DownloadError as exc:
            common.log('stream %s failed: %s' % (label, exc))
            self.close_connection = True

    def _stream(self, job_id, head):
        src = self.manager.stream_source(job_id)
        if src is None:
            return self._send_json({'error': 'unknown file'}, 404)
        self._serve(job_id, src.name, src.size, head, lambda start, end: self._pump(src, start, end))

    def _stream_buffered(self, sid, head):
        sess = self.manager.buffer_session(sid)
        if sess is None or sess.closed:
            return self._send_json({'error': 'this stream has ended'}, 404)
        self._serve(sess.name, sess.name, sess.size, head,
                    lambda start, end: self._pump_buffered(sess, start, end))

    def _range_error(self, size):
        self.send_response(416)
        self.send_header('Content-Range', 'bytes */%d' % size)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _write(self, data):
        # In small pieces, and only when the player can take them: a paused player stops
        # reading, and a send blocked on it would keep Kodi from quitting.
        view = memoryview(data)
        while view:
            if self.stopping.is_set():
                raise _ClientGone()
            try:
                _r, writable, _x = select.select([], [self.connection], [], 0.5)
                if not writable:
                    continue
                sent = self.connection.send(view[:65536])
            except (ConnectionError, OSError, ValueError):
                raise _ClientGone()
            if not sent:
                raise _ClientGone()
            view = view[sent:]

    def _pump(self, src, pos, end):
        remote = None
        waiting_since = None
        misses = 0
        try:
            while pos <= end:
                have = src.written()
                if pos < have:
                    if remote is not None:
                        remote.close()
                        remote = None
                    want = min(BLOCK, have - pos, end - pos + 1)
                    try:
                        with open(src.path(), 'rb') as f:
                            f.seek(pos)
                            data = f.read(want)
                    except OSError:
                        data = b''      # renamed from .part to its final name just now
                    if not data:
                        misses += 1
                        if misses > 100:
                            raise engine.DownloadError('local file vanished')
                        time.sleep(0.05)
                        continue
                    misses = 0
                    waiting_since = None
                    self._write(data)
                    pos += len(data)
                    src.reading(pos)
                    continue

                if remote is None:
                    # Not on disk yet. Wait if the download is about to get here,
                    # otherwise read this part straight from the cloud.
                    if self.stopping.is_set():
                        raise _ClientGone()
                    if src.downloading():
                        now = time.time()
                        waiting_since = waiting_since or now
                        waited = now - waiting_since
                        speed = src.speed()
                        gap = pos - have
                        soon = speed > 0 and gap / speed < 3.0
                        if getattr(src, 'guarded', False) and gap <= GUARD_GAP:
                            time.sleep(0.2)
                            continue
                        if (soon and waited < 8) or (speed == 0 and waited < 3):
                            time.sleep(0.1)
                            continue
                    remote = _Remote(src, pos, end)
                    with self.remotes_lock:
                        self.remotes.add(remote)
                data = remote.read(min(BLOCK, end - pos + 1))
                self._write(data)
                pos += len(data)
                src.reading(pos)
                if src.written() > pos + SWITCH_BACK:
                    remote.close()      # the download overtook us: back to the local file
                    remote = None
        finally:
            if remote is not None:
                remote.close()

    def _pump_buffered(self, sess, pos, end):
        """Serve ``pos..end`` for "Stream with buffer".

        From the buffer when it has the bytes; wait when they are about to
        arrive; otherwise straight from the cloud, and if the player keeps
        reading out there, start the buffer over where it is.
        """
        remote = None
        remote_from = None
        moved_here = False      # this request moved the read-ahead: it is the player's position
        waiting_since = None
        old_run = 0             # bytes read in a row from an older stretch of the buffer
        sent_at = time.time()
        opening = pos < REANCHOR_AFTER      # a player opening the file reads its start first
        ticket = sess.reader_enter()
        served = 0              # bytes this request got from the buffer

        def move(to):
            """Read ahead from ``to`` now, if this request may decide that (see Session.may_move)."""
            if not sess.may_move(ticket):
                return False
            sess.moves(ticket)
            sess.anchor(to)
            return True

        try:
            while pos <= end:
                if not sess.started():
                    move(pos)
                    moved_here = True
                if remote is None:
                    want = min(BLOCK, end - pos + 1)
                    edge = self._edge(sess, pos, end)
                    if edge is not None:
                        # The end of what is buffered, and more is coming: keep the reserve.
                        if edge > RESERVE:
                            want = min(want, edge - RESERVE)
                        else:
                            if not sess.running() and sess.may_anchor(bufstream.RETRY_GAP):
                                self._read_on(sess, pos + edge, ticket)
                            if time.time() - sent_at < DRIBBLE_EVERY or edge <= DRIBBLE:
                                if self.stopping.is_set() or sess.closed:
                                    raise _ClientGone()
                                time.sleep(0.05)
                                continue
                            want = DRIBBLE
                    data = sess.read(pos, want)
                    if data:
                        where = sess.stretch_at(pos)
                        self._write(data)
                        sent_at = time.time()
                        pos += len(data)
                        served += len(data)
                        if served >= SWITCH_BACK and ticket > sess.mover:
                            sess.moves(ticket)  # more than a look: the player is here now
                        if sess.may_move(ticket):
                            sess.advance(pos)
                        sess.kept = False       # playing what was kept: it goes on from here
                        waiting_since = None
                        # Data read earlier (a pre-buffer, a kept buffer, or before a seek) counts
                        # once the player stays in it.
                        old_run = old_run + len(data) if where is not None and not where[2] else 0
                        self._feed(sess, pos, old_run, ticket)
                        continue
                    low, high = sess.window()
                    in_reach = low <= pos <= high + NEAR
                    if in_reach and sess.running() and sess.error is None:
                        # Just ahead of the buffer: it gets here in a moment.
                        if sess.may_move(ticket):
                            sess.advance(pos)
                        now = time.time()
                        waiting_since = waiting_since or now
                        if now - waiting_since < BUFFER_WAIT:
                            time.sleep(0.05)
                            continue
                    if (pos < sess.size - TAIL and not sess.kept
                            and (not in_reach or not sess.running() or sess.error is not None)
                            and sess.next_data(pos, GAP, SWITCH_BACK) is None):
                        # A real seek (or a stuck read-ahead): read ahead from here now. The
                        # first bytes come straight from the cloud until the buffer catches up.
                        # Not while a kept buffer waits for the player: resuming reads the
                        # file's header first, which must not wipe what was kept. Nor when buffered
                        # data begins just ahead: read the gap from the cloud, then use that.
                        moved_here = move(pos)
                    remote = _Remote(sess, pos, end)
                    remote_from = pos
                    waiting_since = None
                data = remote.read(min(BLOCK, end - pos + 1))
                self._write(data)
                pos += len(data)
                if moved_here and sess.may_move(ticket):
                    sess.advance(pos)
                low, high = sess.window()
                if sess.buffered_to(pos) >= pos + SWITCH_BACK:
                    remote.close()          # the buffer has it (again): back to it
                    remote = None
                elif (pos - remote_from >= REANCHOR_AFTER and not (low <= pos <= high + NEAR)
                      and not (opening and sess.resuming()) and sess.next_data(pos, GAP, SWITCH_BACK) is None):
                    sess.kept = False
                    if move(pos):           # the player stays out here: read ahead from here
                        moved_here = True
                    remote_from = pos
        finally:
            if remote is not None:
                remote.close()
            sess.reader_exit(ticket)

    @staticmethod
    def _edge(sess, pos, end):
        """Bytes left at the end of what is buffered while the read-ahead carries it on, else None.

        None too when this request needs no more than what is there, or when the read-ahead can't
        go on for good (a full or missing drive): then the old rules apply.
        """
        have = sess.buffered_to(pos)
        if have <= pos or have > end or have >= sess.size or have - pos > BLOCK + RESERVE:
            return None
        low, high = sess.window()
        if not low <= have <= high or getattr(sess.error, 'permanent', False):
            return None
        return have - pos

    @classmethod
    def _feed(cls, sess, pos, old_run, ticket):
        """Keep the read-ahead going on from the data the player is reading."""
        end = sess.buffered_to(pos)
        if end >= sess.size:
            return
        if sess.running() and sess.error is None:
            low, high = sess.window()
            if low <= end <= high or old_run < REANCHOR_AFTER:
                return          # the read-ahead carries this data on, or this may be a quick look back
        elif not sess.may_anchor(bufstream.RETRY_GAP):
            return              # parked or stopped: start it again, but not on every block
        cls._read_on(sess, end, ticket)

    @staticmethod
    def _read_on(sess, end, ticket):
        if not sess.may_move(ticket):
            return
        sess.moves(ticket)
        try:
            sess.read_on(end)
        except engine.Stopped:
            raise
        except Exception as exc:    # the buffer still has data to play: keep serving it
            sess.error = exc if isinstance(exc, engine.DownloadError) else engine.DownloadError(str(exc))
            common.log('%s: read-ahead could not start: %s' % (sess.name, exc))


class _Remote(object):
    """A ranged read from the cloud for bytes the download hasn't reached."""

    def __init__(self, src, start, end):
        self.conn = engine.Connection(timeout=30)
        last = None
        for refresh in (False, True):
            url = src.link(refresh)
            for _hop in range(6):
                resp = self.conn.get(url, start, end)
                if resp.status not in (301, 302, 303, 307, 308):
                    break
                location = resp.getheader('Location')
                self.conn.close()
                url = urllib.parse.urljoin(url, location or '')
            try:
                engine.check_status(resp)
            except engine.LinkExpired as exc:
                self.conn.close()
                last = exc
                continue
            if resp.status != 206 and start > 0:
                self.conn.close()
                raise engine.DownloadError('the cloud server ignored the byte range')
            self.resp = resp
            return
        raise last

    def read(self, n):
        data = self.resp.read(n)
        if not data:
            raise engine.DownloadError('the cloud server closed the stream')
        return data

    def close(self):
        with Handler.remotes_lock:
            Handler.remotes.discard(self)
        self.conn.close()


class LocalServer(object):
    def __init__(self, manager, token, port):
        Handler.manager = manager
        Handler.token = token
        Handler.stopping.clear()
        self.httpd = None
        for candidate in (port, 0):
            try:
                self.httpd = _Server(('127.0.0.1', candidate), Handler)
                break
            except OSError as exc:
                common.log('port %d unavailable (%s)' % (candidate, exc))
        if self.httpd is None:
            raise RuntimeError('could not start the local server')
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, name='pmdl-http')
        self.thread.daemon = True
        self.thread.start()

    def stop(self):
        Handler.stopping.set()
        with Handler.remotes_lock:
            remotes = list(Handler.remotes)
        for remote in remotes:
            try:
                remote.conn.close()         # unblocks a read waiting on the cloud
            except Exception:
                pass
        try:
            self.httpd.close_connections()
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd.close_connections()
        except Exception:
            pass
