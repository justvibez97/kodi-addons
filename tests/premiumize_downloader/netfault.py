# -*- coding: utf-8 -*-
"""A TCP proxy that can fail the ways a home network does (for tests)."""
import socket
import threading
import time


class FaultProxy(object):
    """Forwards ``port`` to ``target``.

    ``outage``: nothing passes in either direction and new connections get no
    answer (Wi-Fi connected, no internet). ``kill_idle()``: connections open now
    go silent for good, new ones work (a router that forgot them).
    """

    def __init__(self, port, target):
        self.target = ('127.0.0.1', target)
        self.outage = False
        self.delay = 0.0            # seconds until a new connection carries anything (a far server)
        self.accepted = 0
        self.passed = 0             # bytes from the server
        self.times = []             # when each connection was opened
        self.generation = 0
        self.open = set()
        self.lock = threading.Lock()
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(('127.0.0.1', port))
        self.srv.listen(128)
        threading.Thread(target=self._accept, daemon=True).start()

    def kill_idle(self):
        self.generation += 1

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.accepted += 1
            self.times.append(time.time())
            threading.Thread(target=self._serve, args=(c, self.generation), daemon=True).start()

    def _serve(self, c, gen):
        with self.lock:
            self.open.add(c)
        time.sleep(self.delay)
        try:
            s = socket.create_connection(self.target)
        except OSError:
            c.close()
            return
        a = threading.Thread(target=self._copy, args=(c, s, gen, False), daemon=True)
        a.start()
        self._copy(s, c, gen, True)
        for x in (c, s):
            try:
                x.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        a.join(5)
        c.close()
        s.close()
        with self.lock:
            self.open.discard(c)

    def _copy(self, src, dst, gen, down):
        src.settimeout(0.5)
        while True:
            try:
                data = src.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            while self.outage or gen != self.generation:
                time.sleep(0.05)
                if gen != self.generation:
                    # Silent for good: swallow everything until the client gives up.
                    if not data or not self._still_open(src if not down else dst):
                        return
                    data = b'x' if data else b''
                    time.sleep(0.2)
            if not data:
                return
            try:
                dst.sendall(data)
            except OSError:
                return
            if down:
                self.passed += len(data)

    @staticmethod
    def _still_open(sock):
        try:
            sock.setblocking(False)
            try:
                return sock.recv(1, socket.MSG_PEEK) != b''
            finally:
                sock.settimeout(0.5)
        except (BlockingIOError, socket.timeout):
            return True
        except OSError:
            return False
