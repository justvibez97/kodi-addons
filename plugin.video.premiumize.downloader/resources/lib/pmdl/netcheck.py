# -*- coding: utf-8 -*-
"""When data stops arriving: find out what is down (Wi-Fi, internet, name lookups or the service).

No Kodi imports, so it can be tested on any PC.
"""
import errno
import socket
import threading
import time

OUTSIDE = (('1.1.1.1', 443), ('8.8.8.8', 443))      # two unrelated servers, reached without a name lookup
ROUTER_PORTS = (80, 53, 443)

NO_WIFI = 'no_wifi'
NO_INTERNET = 'no_internet'
OFFLINE = 'offline'         # no internet, and the router's address isn't known
NO_DNS = 'no_dns'
SERVICE = 'service'

TEXT = {
    NO_WIFI: 'This device can\'t reach the router.',
    NO_INTERNET: 'The router answers, but the internet doesn\'t.',
    OFFLINE: 'There is no internet connection.',
    NO_DNS: 'The internet works, but looking up names (DNS) doesn\'t.',
    SERVICE: 'The internet works, but the cloud service sends nothing.',
}


def reaches(host, port, timeout=4.0):
    """Whether ``host`` answers at all: a refused connection is an answer too."""
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError as exc:
        return getattr(exc, 'errno', None) in (errno.ECONNREFUSED, getattr(errno, 'WSAECONNREFUSED', -1))


def _any(targets, timeout):
    """True as soon as one of ``targets`` answers; they are tried at the same time."""
    done, hit, left = threading.Event(), [], [len(targets)]
    lock = threading.Lock()

    def one(target):
        ok = reaches(target[0], target[1], timeout)
        with lock:
            left[0] -= 1
            if ok:
                hit.append(target)
            if ok or not left[0]:
                done.set()

    for target in targets:
        t = threading.Thread(target=one, args=(target,), name='pmdl-netcheck')
        t.daemon = True
        t.start()
    done.wait(timeout + 1)
    return bool(hit)


def resolves(name, timeout=6.0):
    out = []

    def look():
        try:
            out.append(bool(socket.getaddrinfo(name, 443)))
        except OSError:
            pass

    t = threading.Thread(target=look, name='pmdl-netcheck')
    t.daemon = True
    t.start()
    t.join(timeout)
    return bool(out and out[0])


def check(gateway, name, outside=OUTSIDE, router_ports=ROUTER_PORTS, timeout=4.0):
    """Which part is down: one of the constants above.

    ``gateway`` is the router's address ('' if unknown: then the router isn't
    tested) and ``name`` the cloud service's host name.
    """
    if _any(outside, timeout):
        return SERVICE if resolves(name) else NO_DNS
    if not gateway:
        return OFFLINE
    return NO_INTERNET if _any([(gateway, p) for p in router_ports], timeout) else NO_WIFI


class Watch(object):
    """Notices when a transfer stops getting data, and checks why (in the background).

    ``text`` says what is down while nothing arrives, else None.
    """

    AFTER = 6.0         # seconds without data before checking
    AGAIN = 60.0        # and again this often while it lasts

    def __init__(self, gateway_fn, log, check_fn=check):
        self.gateway_fn = gateway_fn    # () -> (router address, this device's address)
        self.log = log
        self.check_fn = check_fn
        self.since = None
        self.checked = 0.0
        self.busy = False
        self.verdict = None

    @property
    def text(self):
        return TEXT.get(self.verdict)

    def tick(self, wanting, name, now=None):
        """Call every second; ``wanting``: a transfer should be getting data but isn't."""
        now = time.time() if now is None else now
        if not wanting:
            if self.since is not None and self.verdict is not None:
                self.log('network: data again after %d s (%s)' % (now - self.since, self.verdict))
            self.since, self.verdict, self.checked = None, None, 0.0
            return
        if self.since is None:
            self.since = now
        if now - self.since < self.AFTER or self.busy or now - self.checked < self.AGAIN:
            return
        self.checked = now
        self.busy = True
        t = threading.Thread(target=self._run, args=(name, self.since), name='pmdl-netcheck')
        t.daemon = True
        t.start()

    def _run(self, name, since):
        try:
            gateway, address = self.gateway_fn()
            verdict = self.check_fn(gateway, name)
            if self.since == since:         # still the same silence
                self.verdict = verdict
            self.log('network: no data for %d s: %s (this device %s, router %s)' % (
                time.time() - since, TEXT[verdict], address or '?', gateway or '?'))
        except Exception as exc:
            self.log('network check failed: %r' % exc)
        finally:
            self.busy = False
