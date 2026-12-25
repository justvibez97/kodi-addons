# -*- coding: utf-8 -*-
"""Reads a local-server URL the way Kodi's player does (for tests).

A small memory cache is filled by an HTTP reader and emptied at the video's
bitrate. Modelled on Kodi 21's FileCache.cpp and CurlFile.cpp, but stricter:
playback ends as soon as the cache is empty and nothing arrives for 10 s
(there the read fails; the real player holds out for about a minute). The
reader gives up on a request after ``low_speed`` seconds without a byte and
reconnects at its position, ``retries`` times in a row.
"""
import socket
import threading
import time
import urllib.parse

MB = 1024 * 1024


class KodiPlayer(object):
    def __init__(self, url, size, bitrate, cache=20 * MB, low_speed=20.0, retries=2, start=0):
        self.url, self.size, self.bitrate = url, size, float(bitrate)
        self.cache, self.low_speed, self.retries = cache, low_speed, retries
        self.read_pos = int(start)
        self.play_pos = float(start)
        self.paused = False
        self.ended = None           # why playback ended early
        self.stop = False
        self.got_at = time.time()   # when the last bytes arrived
        self.stalls = []            # [start, seconds] the picture stood still while not paused
        self.reconnects = 0
        self.wrong = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._clock, daemon=True).start()

    def _connect(self):
        u = urllib.parse.urlsplit(self.url)
        s = socket.create_connection((u.hostname, u.port), timeout=self.low_speed)
        s.sendall(('GET %s HTTP/1.1\r\nHost: x\r\nRange: bytes=%d-\r\n\r\n' % (u.path, self.read_pos)).encode())
        head = b''
        while b'\r\n\r\n' not in head:
            d = s.recv(1)
            if not d:
                raise OSError('no answer')
            head += d
        if b' 206 ' not in head.split(b'\r\n')[0]:
            raise OSError(head.split(b'\r\n')[0].decode())
        return s

    def _reader(self):
        s, tries = None, 0
        while not self.stop and self.read_pos < self.size:
            if self.read_pos - self.play_pos >= self.cache:
                time.sleep(0.02)
                continue
            try:
                if s is None:
                    s = self._connect()
                data = s.recv(256 * 1024)
                if not data:
                    raise OSError('closed')
                tries = 0
                self.read_pos += len(data)
                self.got_at = time.time()
            except OSError as exc:
                if s is not None:
                    s.close()
                s = None
                tries += 1
                self.reconnects += 1
                if tries > self.retries:
                    self.ended = '%s at %d MB' % (exc, self.read_pos // MB)
                    return
                time.sleep(0.2)

    def _clock(self):
        last, stalled = time.time(), None
        while not self.stop:
            time.sleep(0.02)
            now = time.time()
            dt, last = now - last, now
            if self.paused:
                stalled = None
                continue
            want = self.play_pos + dt * self.bitrate
            if want <= self.read_pos:
                # After running dry Kodi waits until it has a second or so again.
                if stalled is not None and self.read_pos - self.play_pos < min(self.bitrate, self.size - self.play_pos):
                    self.stalls[-1][1] = now - stalled
                    continue
                stalled = None
                self.play_pos = want
            elif self.read_pos < self.size:
                if stalled is None:
                    stalled = now
                    self.stalls.append([now, 0.0])
                self.stalls[-1][1] = now - stalled
                if not self.ended and now - max(self.got_at, stalled) > 10:
                    self.ended = 'no data for 10 s at %d MB' % (self.read_pos // MB)
                if self.ended:
                    self.stop = True
                    return
