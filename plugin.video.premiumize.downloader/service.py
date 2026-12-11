# -*- coding: utf-8 -*-
"""Background service: download queue, progress bar, local player server."""
import os
import sys
import uuid

import xbmc
import xbmcgui

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources', 'lib'))

from pmdl import common  # noqa: E402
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


def ahead_text(b):
    """The corner bar while a buffered video is paused (or its controls are up): how much is buffered ahead."""
    ahead = b.get('ahead') or 0
    heading = 'Buffered ahead'
    if ahead and b.get('total_time') and b.get('size'):
        minutes = ahead * b['total_time'] / float(b['size']) / 60.0
        heading += '  ·  about %s' % (('%d min' % max(1, round(minutes))) if minutes < 90 else
                                      '%d h %02d min' % (minutes // 60, minutes % 60))
    if b.get('error'):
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
    if job.get('phase') in (None, 'starting') and not speed:
        heading = 'Starting download'
        detail = job['name']
    else:
        # Skins show the percentage themselves (from the bar's value).
        heading = 'Downloading  ·  %s' % common.human_speed(speed)
        detail = '%s  ·  %s of %s' % (job['name'], common.human_gb(have), common.human_gb(size))
        if job.get('eta') is not None:
            detail += '  ·  %s left' % common.human_eta(job['eta'])
        if job.get('note') and speed < 1024 * 1024:
            detail = '%s  ·  %s' % (job['name'], job['note'])     # slow or stalled: say why
    extra = len(active) - 1 + queued
    if extra:
        detail += '  (+%d more)' % extra
    if prebuffer_text(buffers):
        detail += '  (+ buffer)'
    return pct, heading, detail


def announce(kind, job, player, jobs=()):
    if kind == 'failed':
        common.notify(job.get('error') or 'Unknown error', 'Download failed: %s' % job['name'], 8000)
        return
    disc = job.get('disc')
    if disc:
        # A disc is ready when its last stream is: one notice, not one per stream.
        parts = [j for j in jobs if (j.get('disc') or {}).get('root') == disc['root']]
        last = max([j.get('finished') or 0 for j in parts] or [0])
        if parts and all(j['status'] == 'done' for j in parts) and (job.get('finished') or 0) >= last:
            common.notify('Play it from Downloads > Play disc.', 'Disc ready: %s' % disc.get('name'), 8000)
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


def viewing_downloads():
    path = xbmc.getInfoLabel('Container.FolderPath')
    return path.startswith(DOWNLOADS_PATH) and not xbmc.getCondVisibility(
        'System.HasModalDialog | Window.IsActive(contextmenu) | Window.IsActive(busydialog)')


def main():
    monitor = xbmc.Monitor()
    player = xbmc.Player()
    manager = Manager()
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

            text = bar_text(jobs, buffers)
            show_bar = (text is not None and common.setting_bool('progress_bg') and
                        (common.setting_bool('progress_bg_playback') or not player.isPlayingVideo()))
            current = playing_buffer(buffers, playing)
            if current is not None and xbmc.getCondVisibility(PAUSED_OR_OSD):
                text, show_bar = ahead_text(current), True     # in place of the seek bar's own (tiny) cache
            if show_bar:
                bar.show(*text)
            else:
                bar.hide()

            while manager.events:
                kind, job = manager.events.pop(0)
                announce(kind, job, player, manager.snapshot())

            # Refresh the Downloads list only when a job changes state: every
            # refresh re-runs the plugin, and Kodi shows its busy spinner meanwhile.
            # Live numbers are in the progress bar and the progress window.
            sig = tuple((j['id'], j['status']) for j in jobs) + tuple(
                (b['sid'], b['prefill'], b['kept'], b['playing'], b['full'], bool(b['error'])) for b in buffers)
            if sig != last_sig and last_sig is not None and viewing_downloads():
                xbmc.executebuiltin('Container.Refresh')
            last_sig = sig

            if monitor.waitForAbort(1):
                break
    finally:
        bar.hide()
        common.HOME.clearProperty(common.PROP_PORT)
        common.HOME.clearProperty(common.PROP_TOKEN)
        server.stop()           # first: frees threads blocked on player connections
        manager.shutdown()
        common.log('service stopped')


if __name__ == '__main__':
    main()
