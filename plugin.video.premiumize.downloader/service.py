# -*- coding: utf-8 -*-
"""Background service: download queue, progress bar, local player server."""
import os
import re
import sys
import time
import urllib.parse
import uuid

import xbmc
import xbmcgui

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources', 'lib'))

from pmdl import common, discs, netcheck, playsafe, sources  # noqa: E402
from pmdl.manager import Manager  # noqa: E402
from pmdl.server import LocalServer  # noqa: E402

DOWNLOADS_PATH = common.PLUGIN + '?action=downloads'
# Paused, or the player's controls / seek bar are up: the moments a viewer looks at how much is buffered.
PAUSED_OR_OSD = 'Player.Paused | Window.IsVisible(videoosd) | Window.IsVisible(seekbar)'


def _token():
    path = os.path.join(common.profile_dir(), 'service.json')
    data = common.read_json(path, {})
    if not data.get('token'):
        data['token'] = uuid.uuid4().hex
        common.write_json(path, data)
    return data['token']


class ProgressBar(object):
    """Kodi's small background progress bar (top corner)."""

    def __init__(self):
        self.dlg = None

    def show(self, percent, heading, message):
        if self.dlg is None:
            self.dlg = xbmcgui.DialogProgressBG()
            self.dlg.create(heading, message)
        self.dlg.update(int(max(0, min(100, percent))), heading, message)

    def hide(self):
        if self.dlg is not None:
            try:
                self.dlg.close()
            except Exception:
                pass
            self.dlg = None


def prebuffer_text(buffers):
    """The corner bar for a pre-buffer, or a buffer kept from a stopped playback, that is filling; or None."""
    filling = [b for b in buffers if (b['prefill'] or b.get('kept')) and not b['full'] and not b['error']
               and not b.get('parked') and not b.get('playing')]
    if not filling:
        return None
    b = filling[0]
    pct = b['have'] * 100.0 / max(b['target'], 1)
    heading = '%s  ·  %s' % ('Pre-buffering' if b['prefill'] else 'Filling buffer', common.human_speed(b['speed']))
    detail = '%s  ·  %s of %s' % (b['name'], common.human_gb(b['have']), common.human_gb(b['target']))
    return pct, heading, detail


def ahead_text(b, problem=None):
    """The corner bar while a buffered video is paused (or its controls are up): how much is buffered ahead."""
    ahead = b.get('ahead') or 0
    heading = 'Buffered ahead'
    if ahead and b.get('total_time') and b.get('size'):
        minutes = ahead * b['total_time'] / float(b['size']) / 60.0
        heading += '  ·  about %s' % (('%d min' % max(1, round(minutes))) if minutes < 90 else
                                      '%d h %02d min' % (minutes // 60, minutes % 60))
    if problem:
        state = problem
    elif b.get('error'):
        state = 'read-ahead stopped: %s' % b['error']
    elif b['full']:
        state = 'buffer full'
    elif b.get('speed'):
        state = 'filling at %s' % common.human_speed(b['speed'])
    else:
        state = 'catching up' if not ahead else 'filling'
    detail = '%s  ·  %s' % (common.human_gb(ahead), state)
    pct = ahead * 100.0 / max(b.get('capacity') or 1, 1)
    return pct, heading, detail


def playing_buffer(buffers, playing):
    """The buffer behind the video playing now, or None."""
    return next((b for b in buffers if '/buffered/%s/' % b['sid'] in (playing or '')), None)


def bar_text(jobs, buffers=()):
    active = [j for j in jobs if j['status'] == 'downloading']
    if not active:
        return prebuffer_text(buffers)
    queued = len([j for j in jobs if j['status'] == 'queued'])
    speed = sum(j.get('speed') or 0 for j in active)
    job = active[0]
    size = job['size'] or 1
    have = job.get('have', 0)
    pct = have * 100.0 / size
    room = any(j.get('making_room') for j in active)
    if job.get('phase') in (None, 'starting') and not speed and not job.get('files_done'):
        heading = 'Starting download'
        detail = job['name']
    else:
        # Skins show the percentage themselves (from the bar's value).
        heading = 'Downloading  ·  %s' % common.human_speed(speed) if speed else 'Downloading'
        detail = '%s  ·  %s of %s' % (job['name'], common.human_gb(have), common.human_gb(size))
        if job.get('eta') is not None:
            detail += '  ·  %s left' % common.human_eta(job['eta'])
        if room:
            heading += '  ·  slower while you use the menus'
        elif job.get('note') and speed < 1024 * 1024:
            detail = '%s  ·  %s' % (job['name'], job['note'])     # slow or stalled: say why
    extra = len(active) - 1 + queued
    if extra:
        detail += '  (+%d more)' % extra
    if prebuffer_text(buffers):
        detail += '  (+ buffer)'
    return pct, heading, detail


def announce_all(events, player, jobs):
    """Tell what finished or failed. A disc is one download: one notice, when its last file is through."""
    told = set()
    for kind, job in events:
        root = discs.root_of(job)
        if not root:
            announce(kind, job, player)
        elif root not in told:
            told.add(root)
            disc = discs.find(discs.combine(jobs, time.time()), 'disc:' + root)
            if disc is None:
                continue
            if disc['status'] == 'done':
                common.notify('Play it from Downloads.', '%s ready: %s' % (
                    'Disc' if discs.whole(disc['parts']) else 'Download', disc['name']), 8000)
            elif disc['status'] == 'failed' and not disc['retry_at']:
                common.notify(disc['error'], 'Download failed: %s' % disc['name'], 8000)


def announce(kind, job, player):
    if kind == 'failed':
        common.notify(job.get('error') or 'Unknown error', 'Download failed: %s' % job['name'], 8000)
        return
    mode = common.setting_int('on_complete', 0)
    if mode == 2:
        return
    if mode == 1 and not player.isPlaying():
        if xbmcgui.Dialog().yesno('Download complete', '%s is ready.[CR]Play it now?' % job['name'],
                                  nolabel='Later', yeslabel='Play'):
            item = xbmcgui.ListItem(job['name'], path=job['dest'])
            parts = (job.get('cloud_path') or '').split('/')
            common.play_meta(item, job['name'], parts[-2] if len(parts) > 1 else None)
            player.play(job['dest'], item)
        return
    common.notify(job['name'], 'Download complete', 5000)


class Addresses(object):
    """The router's address and this device's, remembered from when the network was fine.

    Kodi looks them up in the background (the first answer is "Busy"), and
    after the Wi-Fi is lost it no longer knows the router.
    """

    EVERY = 60.0

    def __init__(self):
        self.router = self.device = ''
        self.next = 0.0

    @staticmethod
    def label(name):
        value = xbmc.getInfoLabel(name) or ''
        return value if re.match(r'\d+\.\d+\.\d+\.\d+$', value) and value != '0.0.0.0' else ''

    def tick(self):
        now = time.time()
        if now < self.next:
            return
        router, device = self.label('Network.GatewayAddress'), self.label('Network.IPAddress')
        self.router, self.device = router or self.router, device or self.device
        self.next = now + (self.EVERY if router and device else 5.0)

    def get(self):
        """(router, this device's address now); may take 2 s, for the network check's own thread."""
        for _ in range(8):
            if xbmc.getInfoLabel('Network.IPAddress') != 'Busy':
                break
            time.sleep(0.25)
        return self.router, self.label('Network.IPAddress') or 'none now, was %s' % (self.device or 'unknown')


def starved(jobs, buffers):
    """The service (host name) a running transfer gets no data from, or None."""
    for b in buffers:
        if not b['full'] and not b['parked'] and b['speed'] < 32 * 1024:
            return sources.host_for(b['id'])
    for j in jobs:
        if j['status'] == 'downloading' and (j.get('speed') or 0) < 32 * 1024:
            return sources.host_for(j['id'])
    return None


class Guard(object):
    """While a file plays as it arrives: pause before playback catches up, resume when it can play on.

    Catching up means Kodi stalls and restarts every few seconds (the "stutter").
    One pause with a reason, until enough has arrived again, is better. For
    "Play now" and for streams with a buffer; the user resuming by hand wins.
    """

    SETTLE = 20.0           # a buffer gets this long to get ahead after a start or a seek

    def __init__(self):
        self.job_id = None
        self.paused_by_us = False
        self.hold_off = 0.0
        self.samples = []
        self.told = 0.0
        self.last = None            # (time, play position, end of the buffered data, start of the read-ahead)
        self.moved = time.time()
        self.armed = False
        self.low_since = None

    def speed(self, now, written):
        self.samples.append((now, written))
        while len(self.samples) > 2 and now - self.samples[0][0] > 60:
            self.samples.pop(0)
        t0, w0 = self.samples[0]
        return (written - w0) / (now - t0) if now - t0 >= 10 else None

    def check(self, manager, player, playing, problem=None):
        m = re.search(r'/buffered/([^/]+)/', playing or '')
        if m:
            return self.check_buffer(manager, player, m.group(1), problem)
        m = re.search(r'/stream/([^/]+)/', playing or '')
        job_id = urllib.parse.unquote(m.group(1)) if m else None
        if job_id != self.job_id:
            self.__init__()
            self.job_id = job_id
        if job_id is None:
            return
        job = manager.jobs.get(job_id)
        if not job or not job.get('duration') or not common.setting_bool('play_when_safe'):
            return
        src = manager.stream_source(job_id)
        if src is None:
            return
        now = time.time()
        written = src.written()
        if job['status'] == 'done' or written >= job['size']:
            if self.paused_by_us and xbmc.getCondVisibility('Player.Paused'):
                player.pause()
            self.paused_by_us = False
            return
        size, duration = job['size'], job['duration']
        read = (manager.served.get(job_id) or (0, 0))[0]
        ahead = playsafe.ahead_seconds(size, duration, written, read) or 0
        measured = self.speed(now, written)
        steady = manager.line_speed()
        speeds = [v for v in (measured, steady) if v]
        speed = min(speeds) if speeds else None
        paused = xbmc.getCondVisibility('Player.Paused')
        try:
            position = player.getTime()
        except RuntimeError:
            return
        if self.paused_by_us:
            if not paused:
                self.paused_by_us = False           # resumed by hand: leave it to the viewer for a while
                self.hold_off = now + 120
                return
            wait = playsafe.safe_wait(size, written, duration, speed, position)
            if wait is not None and wait <= 0 and ahead >= playsafe.LEAD:
                player.pause()                      # toggles: playback goes on
                self.paused_by_us = False
                common.notify('Enough is downloaded again.', 'Playing on', 3000)
            elif now - self.told > 60:
                self.told = now
                common.notify(problem or ('Resumes in about %s.' % common.human_eta(wait) if wait else
                                          'Measuring the speed...'), 'Waiting for the download', 6000)
            return
        if paused or now < self.hold_off or ahead >= playsafe.LOW:
            return
        player.pause()
        self.paused_by_us = True
        self.told = now
        wait = playsafe.safe_wait(size, written, duration, speed, position)
        common.notify('The download fell behind playback. Resumes in about %s.' % common.human_eta(wait)
                      if wait else 'The download fell behind playback.', 'Paused to download ahead', 8000)
        common.log('%s: paused playback at %ds, %.0f s left downloaded ahead, download at %s' % (
            job['name'], position, ahead, common.human_speed(speed)))

    def sought(self, now, position, have, started):
        """Whether the viewer jumped (or playback just started) since the last call."""
        last, self.last = self.last, (now, position, have, started)
        if last is None:
            return True
        t0, position0, have0, started0 = last
        if position < position0 - 3 or position > position0 + (now - t0) + 5:
            return True
        # The read-ahead started over somewhere else than where it had got to.
        return started != started0 and abs((started or 0) - have0) > 64 * playsafe.MB

    def check_buffer(self, manager, player, sid, problem):
        """The same for "Stream with buffer" and pre-buffers."""
        key = 'buffer ' + sid
        if key != self.job_id:
            self.__init__()
            self.job_id = key
        sess = manager.buffer_session(sid)
        if sess is None or not common.setting_bool('play_when_safe'):
            return
        size, duration = sess.size, sess.total_time
        if not duration or not sess.started():
            return
        now = time.time()
        read, ahead_bytes, target, full = sess.progress()
        have = read + ahead_bytes
        try:
            position = player.getTime()
        except RuntimeError:
            return
        if self.sought(now, position, have, sess.anchored_at):
            self.moved, self.armed = now, False         # a start or a seek: let it get ahead first
        ahead = playsafe.ahead_seconds(size, duration, have, read) or 0
        # 20 s left is low, but a small buffer doesn't hold much more than that when it is full.
        low = min(playsafe.LOW, 0.25 * target * duration / float(size))
        # Enough for good, or as much as the buffer can hold.
        ready = have >= size or full or ahead_bytes >= 0.9 * target
        paused = xbmc.getCondVisibility('Player.Paused')
        speeds = [v for v in (sess.speed(), manager.line_speed()) if v]
        speed = min(speeds) if speeds and sess.speed() > 32 * 1024 else None
        wait = playsafe.safe_wait(size, have, duration, speed, position)
        if wait is not None:
            wait = min(wait, max(0.0, 0.9 * target - ahead_bytes) / speed)
        if self.paused_by_us:
            if not paused:
                self.paused_by_us = False               # resumed by hand
                self.hold_off = now + 120
                return
            if ready or (wait is not None and wait <= 0 and ahead >= playsafe.LEAD):
                player.pause()                          # toggles: playback goes on
                self.paused_by_us = False
                common.notify('Enough is buffered again.', 'Playing on', 3000)
            elif now - self.told > 60:
                self.told = now
                common.notify(problem or ('Resumes in about %s.' % common.human_eta(wait) if wait else
                                          'Resumes when data arrives again.'), 'Waiting for the buffer', 6000)
            return
        if ahead >= low * 1.5 or now - self.moved > self.SETTLE:
            self.armed = True
        if paused or ready or not self.armed or now < self.hold_off or ahead >= low:
            self.low_since = None
            return
        self.low_since = self.low_since or now
        if now - self.low_since < 1.5:
            return                  # a seek moves the reading first and Kodi's clock a moment later
        self.low_since = None
        player.pause()
        self.paused_by_us = True
        self.told = now
        common.notify(problem or ('The buffer is running out. Resumes in about %s.' % common.human_eta(wait) if wait
                                  else 'The buffer is running out. Resumes when it has filled up.'),
                      'Paused to buffer', 8000)
        common.log('%s: paused playback at %ds, %.0f s left in the buffer, read-ahead at %s%s' % (
            sess.name, position, ahead, common.human_speed(sess.speed()), ', ' + problem if problem else ''))


class Dark(xbmcgui.WindowDialog):
    """A black screen that the first button press takes away."""

    def __init__(self):
        xbmcgui.WindowDialog.__init__(self)
        self.gone = False
        self.addControl(xbmcgui.ControlImage(0, 0, self.getWidth(), self.getHeight(), os.path.join(
            os.path.dirname(os.path.abspath(__file__)), 'resources', 'media', 'black.png')))

    def onAction(self, action):
        self.leave()

    def leave(self):
        if not self.gone:
            self.gone = True
            self.close()


class Awake(object):
    """Keeps the device from falling asleep while something is downloading.

    Android sleeps after a while without button presses, and the download sleeps with it.
    Kodi's InhibitScreensaver makes Android keep the screen on (as during a video), for as
    long as Kodi is the app in front. That also stops the screensaver, and a menu standing
    still for hours is bad for an OLED: without button presses the screen goes black instead.
    """

    NO_DATA = 600       # a download that has received nothing for this long doesn't count
    DARK_AFTER = 600    # seconds without a button press
    REPEAT = 60         # another add-on may have switched it off

    def __init__(self):
        self.held = False
        self.told = 0.0
        self.have = None
        self.moved = 0.0
        self.dark = None

    @staticmethod
    def received(jobs, buffers):
        """How much the running downloads and filling buffers have; None when there are none."""
        going = [j.get('have') or 0 for j in jobs if j['status'] == 'downloading'] + [
            b.get('ahead') or 0 for b in buffers
            if (b['prefill'] or b.get('kept')) and not b['full'] and not b['error'] and not b.get('parked')]
        return (len(going), sum(going)) if going else None

    def tick(self, jobs, buffers, watching):
        now = time.time()
        have = self.received(jobs, buffers) if common.setting_bool('keep_awake') else None
        if have is not None and have != self.have:
            self.moved = now
        self.have = have
        want = have is not None and now - self.moved < self.NO_DATA
        if want != self.held or (want and now - self.told > self.REPEAT):
            if want != self.held:
                common.log('keeping the device awake: a download is running' if want else
                           'the device may sleep again')
            self.held, self.told = want, now
            xbmc.executebuiltin('InhibitScreensaver(%s)' % ('true' if want else 'false'))
        if self.dark is not None and (self.dark.gone or not want or watching):
            self.dark.leave()
            self.dark = None
        elif self.dark is None and want and not watching and xbmc.getGlobalIdleTime() >= self.DARK_AFTER:
            self.dark = Dark()
            self.dark.show()

    def stop(self):
        if self.dark is not None:
            self.dark.leave()
            self.dark = None
        if self.held:
            self.held = False
            xbmc.executebuiltin('InhibitScreensaver(false)')


class Courtesy(object):
    """Downloads step aside while someone uses Kodi's menus, or waits for one to load."""

    IDLE = 8            # seconds after the last button press
    LOADING = 180       # a menu that is still loading this long after it isn't worth waiting for
    BUSY = 'Container.IsUpdating | Window.IsActive(busydialog) | Window.IsActive(busydialognocancel)'

    def __init__(self, manager):
        self.manager = manager
        self.on = False

    def wanted(self, watching):
        if watching or not self.manager.runners or not common.setting_bool('make_room'):
            return False                # a video may be playing from the download: it needs the speed
        idle = xbmc.getGlobalIdleTime()
        return idle < self.IDLE or (idle < self.LOADING and xbmc.getCondVisibility(self.BUSY))

    def tick(self, watching):
        self.on = bool(self.wanted(watching))
        self.manager.make_room(self.on)     # every time: a download may have started meanwhile


def viewing_downloads():
    path = xbmc.getInfoLabel('Container.FolderPath')
    return path.startswith(DOWNLOADS_PATH) and not xbmc.getCondVisibility(
        'System.HasModalDialog | Window.IsActive(contextmenu) | Window.IsActive(busydialog)')


def main():
    monitor = xbmc.Monitor()
    player = xbmc.Player()
    guard = Guard()
    addresses = Addresses()
    watch = netcheck.Watch(addresses.get, common.log)
    awake = Awake()
    manager = Manager()
    courtesy = Courtesy(manager)
    token = _token()
    server = LocalServer(manager, token, common.setting_int('server_port', 52770))
    common.HOME.setProperty(common.PROP_PORT, str(server.port))
    common.HOME.setProperty(common.PROP_TOKEN, token)
    common.log('service started, local server on port %d' % server.port)

    bar = ProgressBar()
    last_sig = None
    try:
        while not monitor.abortRequested():
            manager.tick()
            playing, play_time, total_time = '', None, None
            try:
                if player.isPlaying():
                    playing = player.getPlayingFile()
                    if '/buffered/' in playing:
                        play_time, total_time = player.getTime(), player.getTotalTime()
            except RuntimeError:
                pass                    # between two files
            manager.buffer_tick(playing, play_time, total_time)
            for kind, name, detail in manager.buffer_events():
                if kind == 'ready':
                    common.notify('%s buffered. Play it with "Stream with buffer".' % detail,
                                  'Pre-buffer ready: %s' % name, 6000)
                else:
                    common.notify(detail, 'Pre-buffer failed: %s' % name, 8000)
            jobs = manager.snapshot()
            buffers = manager.buffer_snapshot()
            addresses.tick()
            silent = starved(jobs, buffers)
            watch.tick(silent is not None, silent)
            try:
                guard.check(manager, player, playing, watch.text)
            except Exception as exc:          # never let the guard stop the service
                common.log('playback guard: %s' % exc)

            try:
                awake.tick(jobs, buffers, player.isPlayingVideo() and not xbmc.getCondVisibility('Player.Paused'))
            except Exception as exc:
                common.log('keep awake: %s' % exc)

            entries = discs.combine(jobs, time.time())      # a disc counts as one download
            text = bar_text(entries, buffers)
            show_bar = (text is not None and common.setting_bool('progress_bg') and
                        (common.setting_bool('progress_bg_playback') or not player.isPlayingVideo()))
            current = playing_buffer(buffers, playing)
            if current is not None and xbmc.getCondVisibility(PAUSED_OR_OSD):
                text, show_bar = ahead_text(current, watch.text), True  # in place of the seek bar's own (tiny) cache
            if show_bar and awake.dark is None:
                bar.show(*text)
            else:
                bar.hide()

            events = [manager.events.pop(0) for _ in range(len(manager.events))]
            if events:
                announce_all(events, player, manager.snapshot())

            # Refresh the Downloads list only when a job changes state: every
            # refresh re-runs the plugin, and Kodi shows its busy spinner meanwhile.
            # Live numbers are in the progress bar and the progress window.
            sig = tuple((j['id'], j['status'], len(j.get('parts') or ())) for j in entries) + tuple(
                (b['sid'], b['prefill'], b['kept'], b['playing'], b['full'], bool(b['error'])) for b in buffers)
            if sig != last_sig and last_sig is not None and viewing_downloads():
                xbmc.executebuiltin('Container.Refresh')
            last_sig = sig

            for _ in range(4):
                try:
                    courtesy.tick(player.isPlayingVideo())
                except Exception as exc:
                    common.log('making room: %s' % exc)
                if monitor.waitForAbort(0.25):
                    break
    finally:
        bar.hide()
        awake.stop()
        common.HOME.clearProperty(common.PROP_PORT)
        common.HOME.clearProperty(common.PROP_TOKEN)
        server.stop()           # first: frees threads blocked on player connections
        manager.shutdown()
        common.log('service stopped')


if __name__ == '__main__':
    main()
