# -*- coding: utf-8 -*-
"""Plugin entry point: cloud browser, downloads list, playback."""
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources', 'lib'))

from pmdl import client, common, discs, engine, playsafe, realdebrid, sources, storage  # noqa: E402
from pmdl.naming import parse  # noqa: E402
from pmdl.api import ApiError, device_code, poll_device_token  # noqa: E402

STARTED = time.time()
HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].lstrip('-').isdigit() else -1
ARGS = dict(urllib.parse.parse_qsl(sys.argv[2][1:])) if len(sys.argv) > 2 and sys.argv[2] else {}
DIALOG = xbmcgui.Dialog()

STATUS_COLOR = {'downloading': 'deepskyblue', 'queued': 'grey', 'paused': 'orange',
                'failed': 'red', 'done': 'springgreen'}
SUBS_FOLDERS = ('subs', 'subtitles', 'sub')


def url(**kw):
    return common.PLUGIN + '?' + urllib.parse.urlencode(dict((k, v) for k, v in kw.items() if v not in (None, '')))


def run(**kw):
    return 'RunPlugin(%s)' % url(**kw)


def play_cmd(**kw):
    return 'PlayMedia(%s)' % url(**kw)


def api():
    return sources.pm()


def set_info(li, title, plot=''):
    try:
        tag = li.getVideoInfoTag()
        tag.setTitle(title)
        tag.setPlot(plot)
        tag.setMediaType('video')
    except AttributeError:      # Kodi 19
        li.setInfo('video', {'title': title, 'plot': plot, 'mediatype': 'video'})


def item(label, icon='DefaultFolder.png', label2='', plot=''):
    li = xbmcgui.ListItem(label, label2, offscreen=True)
    li.setArt({'icon': icon, 'thumb': icon})
    if plot:
        set_info(li, label, plot)
    return li


def add(li, target, folder=True):
    xbmcplugin.addDirectoryItem(HANDLE, target, li, isFolder=folder)


def end(content='files', cache=False):
    xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(HANDLE, cacheToDisc=cache)


def log_failure(message):
    """What went wrong, for the log: which menu, how long it took, the message (never a link)."""
    common.log('"%s" failed after %.1f s: %s' % (ARGS.get('action') or 'main menu', time.time() - STARTED,
                                                 re.sub(r'\w+://\S+', '<link>', str(message))))


def fail_listing(message):
    log_failure(message)
    DIALOG.notification(common.NAME, message, xbmcgui.NOTIFICATION_ERROR, 6000)
    xbmcplugin.endOfDirectory(HANDLE, succeeded=False)


# ======================================================================= root

def root():
    pm_ok, rd_ok = sources.pm_configured(), sources.rd_configured()
    try:
        st = client.status(wait=2)
    except client.ServiceDown:
        st = {'jobs': []}
    jobs = dict((j['id'], j) for j in st['jobs'])
    entries = discs.combine(st['jobs'], time.time())        # a disc counts as one download
    active = [j for j in entries if j['status'] == 'downloading']
    summary = ''
    if active:
        speed = sum(j.get('speed') or 0 for j in active)
        summary = '%d active  ·  %s' % (len(active), common.human_speed(speed))
    else:
        waiting = len([j for j in entries if j['status'] in ('queued', 'paused', 'failed')])
        if waiting:
            summary = '%d waiting' % waiting
    for b in client.buffers(st):
        tag = buffer_tag(b)[0]
        summary = '%s  ·  %s' % (summary, tag) if summary else tag
    if pm_ok:
        add(item('premiumize.me cloud', 'DefaultNetwork.png'), url(action='cloud'))
    if rd_ok:
        add(item('Real-Debrid torrents', 'DefaultNetwork.png'), url(action='rd'))
    add(item('Downloads', 'DefaultHardDisk.png', summary), url(action='downloads'))
    if pm_ok or rd_ok:
        add(item('Search my cloud', 'DefaultAddonsSearch.png'), url(action='search'))
    storage_item(jobs)
    if not pm_ok:
        add(item('Add premiumize.me', 'DefaultAddonService.png',
                 plot='Open premiumize.me/account on your phone, copy the API key, then paste it into '
                      'this add-on\'s settings (premiumize.me > API key).'), url(action='settings'), folder=False)
    if not rd_ok:
        add(item('Add Real-Debrid', 'DefaultAddonService.png',
                 plot='Sign in with a short code that you enter at real-debrid.com/device on your phone.'),
            url(action='rd_pair'), folder=False)
    refresh_item()
    add(item('Settings', 'DefaultAddonProgram.png'), url(action='settings'), folder=False)
    end()


# ======================================================================= refresh-rate switch
# Kodi's "Adjust display refresh rate" (Settings > Player > Videos), one click away: some
# displays go black when Kodi switches to a film's frame rate with HDR (the Epson projector),
# others play films more smoothly with it on.

REFRESH_SETTING = 'videoplayer.adjustrefreshrate'
REFRESH_MODES = {0: 'Off', 1: 'Always', 2: 'On start / stop', 3: 'On start'}


def kodi_rpc(method, **params):
    reply = json.loads(xbmc.executeJSONRPC(json.dumps(
        {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})))
    if 'error' in reply:
        raise RuntimeError(reply['error'].get('message') or 'Kodi refused')
    return reply.get('result')


def refresh_mode():
    """Kodi's current refresh-rate switching mode (0 = off), or None if it can't be read."""
    try:
        return int((kodi_rpc('Settings.GetSettingValue', setting=REFRESH_SETTING) or {}).get('value'))
    except Exception:
        return None


def refresh_item():
    mode = refresh_mode()
    if mode is None:
        return
    state = REFRESH_MODES.get(mode, str(mode))
    label = 'Adjust refresh rate: %s' % ('[COLOR orange]Off[/COLOR]' if mode == 0 else state)
    add(item(label, 'DefaultAddonVideo.png', plot=(
        'Kodi\'s "Adjust display refresh rate" (Settings > Player > Videos). Select to switch it on or off.[CR][CR]'
        'On: the display switches to the film\'s frame rate, for smoother motion.[CR]'
        'Off: for displays that go black when it switches with HDR, such as the Epson projector.')),
        url(action='refreshrate'), folder=False)


def action_refreshrate():
    mode = refresh_mode()
    if mode is None:
        return DIALOG.ok(common.NAME, 'Kodi did not say whether refresh-rate switching is on.')
    path = os.path.join(common.profile_dir(), 'prefs.json')
    prefs = common.read_json(path, {})
    if mode:
        prefs['refresh_on'] = mode          # remember which "on" to go back to
        common.write_json(path, prefs)
        new = 0
    else:
        new = int(prefs.get('refresh_on') or 2)
    try:
        kodi_rpc('Settings.SetSettingValue', setting=REFRESH_SETTING, value=new)
    except Exception as exc:
        return DIALOG.ok(common.NAME, 'Could not change it: %s' % exc)
    common.notify(REFRESH_MODES.get(new, str(new)), 'Adjust display refresh rate', 3000)
    xbmc.executebuiltin('Container.Refresh')


def gauge(percent, width=20):
    """A text bar for list labels (skins can't draw a real one in a plugin list)."""
    filled = int(round(max(0.0, min(100.0, percent)) * width / 100.0))
    color = 'red' if percent >= 95 else 'orange' if percent >= 85 else 'deepskyblue'
    return '[COLOR %s]%s[/COLOR][COLOR 40FFFFFF]%s[/COLOR]' % (color, '|' * filled, '|' * (width - filled))


def storage_summary(jobs):
    """Text about the download drive, or (None, explanation) if there isn't one."""
    folder = common.setting('download_path')
    if not folder:
        return None, 'No download folder yet. Select this to choose one.'
    folder = xbmcvfs.translatePath(folder)
    u = storage.usage(folder)
    if u is None:
        return None, '%s isn\'t available. Is the USB drive plugged in?' % folder
    total, used, free = u
    mine = [j for j in jobs.values() if j['status'] == 'done' and os.path.exists(j['dest'])]
    lines = ['Download folder: %s' % folder,
             '%s free of %s (%d%% used)' % (common.human_gb(free), common.human_gb(total), used * 100 // max(total, 1)),
             'Finished downloads here: %d, using %s' % (len(discs.combine(mine, time.time())),
                                                        common.human_gb(sum(j['size'] for j in mine)))]
    return (total, used, free), '[CR]'.join(lines)


def storage_item(jobs):
    numbers, text = storage_summary(jobs)
    if numbers is None:
        li = item('Storage  [COLOR orange](not available)[/COLOR]', 'DefaultHardDisk.png', '', text)
        add(li, url(action='storage'), folder=False)
        return
    total, used, free = numbers
    pct = used * 100.0 / max(total, 1)
    # Some skins hide label2, so the free space goes in the label itself.
    li = item('Storage  %s  %s free' % (gauge(pct, 14), common.human_gb(free)),
              'DefaultHardDisk.png', '%d%% used' % pct, text)
    add(li, url(action='storage'), folder=False)


def action_storage():
    numbers, text = storage_summary(client.jobs_by_id(wait=2))
    if numbers is None:
        if DIALOG.yesno('Storage', text, nolabel='Close', yeslabel='Choose folder'):
            choose_root()
        return
    if DIALOG.yesno('Storage', text, nolabel='Close', yeslabel='Change folder'):
        choose_root()
    xbmc.executebuiltin('Container.Refresh')


# ======================================================================= cloud

def live_job(job):
    """The job, or None if it finished but its file has since been deleted (treat as not downloaded)."""
    if job and job['status'] == 'done' and not os.path.exists(job['dest']):
        return None
    return job


def job_tag(job):
    if not job:
        return ''
    st = job['status']
    if st == 'done':
        text = 'downloaded'
    elif st == 'downloading':
        text = '%d%%' % (job.get('have', 0) * 100.0 / max(job['size'], 1))
    elif st == 'paused':
        text = 'paused %d%%' % (job.get('have', 0) * 100.0 / max(job['size'], 1))
    else:
        text = st
    return '  [COLOR %s](%s)[/COLOR]' % (STATUS_COLOR.get(st, 'grey'), text)


def file_context(entry, fid, path, job):
    params = dict(id=entry['id'], fid=fid, path=path, name=entry['name'], size=entry.get('size', 0))
    ctx = []
    done = job and job['status'] == 'done' and os.path.exists(job['dest'])
    if not done:
        ctx.append(('Play now (keeps downloading)', run(action='choose', pick='now', **params)))
        ctx.append(('Download', run(action='download', **params)))
    ctx.append(('Stream from cloud (no download)', run(action='choose', pick='stream', **params)))
    ctx.append(('Stream with buffer (video not saved)', run(action='choose', pick='buffer', **params)))
    ctx.append(('Pre-buffer (fill the stream buffer now)', run(action='prebuffer', **params)))
    if job and job['status'] == 'downloading':
        ctx.append(('Download progress', run(action='progress', id=entry['id'])))
    ctx.append(('Speed test with this file', run(action='speedtest', id=entry['id'], name=entry['name'])))
    # Deleting removes a file from the device and the cloud together.
    if done:
        ctx.append(('Delete from device and cloud', run(action='delete', id=entry['id'], name=entry['name'])))
    elif realdebrid.is_rd(entry['id']):
        ctx.append(('Delete torrent from Real-Debrid', run(
            action='cloud_delete', kind='torrent', id=realdebrid.split_id(entry['id'])[0],
            name=entry.get('torrent') or entry['name'])))
    else:
        ctx.append(('Delete from premiumize cloud', run(action='delete', id=entry['id'], name=entry['name'])))
    ctx.append(('Go to Downloads', 'Container.Update(%s)' % url(action='downloads')))
    return ctx


def disc_menu(jobs, cloud_id):
    """'Play disc' (or the film) for a cloud folder whose disc is on the drive."""
    parts = [j for j in jobs.values() if (j.get('disc') or {}).get('cloud_id') == cloud_id]
    if not parts or not all(j['status'] == 'done' and os.path.exists(j['dest']) for j in parts):
        return []
    root, name = parts[0]['disc']['root'], parts[0]['disc'].get('name') or ''
    if not disc_index(root):
        return []
    if discs.whole(parts):
        return [('Play disc (downloaded)', play_cmd(action='playdisc', root=root, name=name))]
    return [('Play (downloaded)', run(action='disc_film', root=root, name=name))]


def list_entries(entries, fid, path, jobs, show_folders=True):
    show_all = common.setting_bool('show_all_files')
    ask = common.setting_int('click_action', 0) == 0
    folders = sorted([e for e in entries if e.get('type') == 'folder'], key=lambda e: e['name'].lower())
    files = sorted([e for e in entries if e.get('type') == 'file'], key=lambda e: e['name'].lower())
    if show_folders:
        for e in folders:
            if not show_all and e['name'].lower() in SUBS_FOLDERS:
                continue        # subtitles come along with their video automatically
            sub_path = (path + '/' + e['name']).strip('/')
            li = item(e['name'], 'DefaultFolder.png')
            li.addContextMenuItems([
                ('Download folder...', run(action='download_folder', id=e['id'], path=sub_path)),
                ] + disc_menu(jobs, e['id']) + [
                ('Delete from premiumize cloud', run(action='cloud_delete', kind='folder', id=e['id'],
                                                     name=e['name'], path=sub_path))])
            add(li, url(action='cloud', id=e['id'], path=sub_path))
    for e in files:
        add_file(e, fid, path, jobs, ask, show_all)


def add_file(e, fid, path, jobs, ask, show_all, tag=''):
    """One cloud file (premiumize or Real-Debrid) as a list item."""
    video = common.is_video(e['name'], e.get('mime_type'))
    if not video and (not show_all or common.is_sub(e['name'])):
        return
    job = live_job(jobs.get(e['id']))
    size = e.get('size') or 0
    label = e['name'] + job_tag(job) + tag
    li = item(label, 'DefaultVideo.png' if video else 'DefaultFile.png', common.human_size(size))
    # Some skins show the title rather than the label in video lists, so the tag goes in both.
    set_info(li, label, '%s[CR]%s' % (common.human_gb(size), e.get('path') or path or 'My cloud'))
    params = dict(id=e['id'], fid=fid or e.get('folder_id'), path=path, name=e['name'], size=size)
    if video:
        li.addContextMenuItems(file_context(e, params['fid'], path, job))
        unfinished = job is not None and job['status'] != 'done'
        if unfinished or (not job and common.setting_int('click_action', 0) == 1):
            add(li, url(action='choose', pick='now', **params), folder=False)
        elif ask and not job:
            # Ask before playback starts. A dialog opened while Kodi is already
            # starting playback can end up invisible (seen with Umbrestuary).
            add(li, url(action='choose', **params), folder=False)
        elif not job and common.setting_int('click_action', 0) == 4:
            # Always "Stream with buffer": through the same place, which asks whether to
            # resume when this file's buffer was kept from an earlier playback.
            add(li, url(action='choose', pick='buffer', **params), folder=False)
        else:
            li.setProperty('IsPlayable', 'true')
            add(li, url(action='play', **params), folder=False)
    else:
        li.addContextMenuItems([('Download', run(action='download', **params))])
        add(li, url(action='download', **params), folder=False)


def cloud():
    fid = ARGS.get('id')
    path = ARGS.get('path', '')
    try:
        data = api().folder_list(fid)
    except ApiError as exc:
        return fail_listing(str(exc))
    list_entries(data.get('content') or [], fid or data.get('folder_id'), path, client.jobs_by_id())
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL_IGNORE_FOLDERS)
    end('videos')


# ======================================================================= Real-Debrid

def rd_status_text(t):
    status = t.get('status') or '?'
    text = realdebrid.STATUS_TEXT.get(status, status)
    if status in ('downloading', 'uploading', 'compressing') and t.get('progress') is not None:
        text += ' %d%%' % t['progress']
    return text


def add_torrents(torrents, jobs, tag=''):
    """Torrents as list items: a single video plays directly, the rest open as folders."""
    ask = common.setting_int('click_action', 0) == 0
    show_all = common.setting_bool('show_all_files')
    for t in torrents:
        tid = t['id']
        name = t.get('filename') or tid
        links = t.get('links') or []
        delete = ('Delete torrent from Real-Debrid', run(action='cloud_delete', kind='torrent', id=tid, name=name))
        if t.get('status') != 'downloaded':
            text = rd_status_text(t)
            li = item('%s  [COLOR grey](%s)[/COLOR]%s' % (name, text, tag), 'DefaultFolder.png', '',
                      'Not ready on Real-Debrid yet: %s.' % text)
            li.addContextMenuItems([delete])
            add(li, url(action='rd_status', name=name, status=text), folder=False)
            continue
        if len(links) == 1 and common.is_video(name):
            entry = {'id': realdebrid.item_id(tid, 0), 'name': name, 'size': t.get('bytes') or 0,
                     'type': 'file', 'torrent': name, 'path': 'Real-Debrid'}
            add_file(entry, tid, '', jobs, ask, show_all, tag)
            continue
        li = item(name + tag, 'DefaultFolder.png', common.human_gb(t.get('bytes') or 0),
                  '%s[CR]%d files' % (common.human_gb(t.get('bytes') or 0), len(links)))
        li.addContextMenuItems([('Download whole torrent', run(action='rd_download_all', id=tid)), delete])
        add(li, url(action='rd_torrent', id=tid))


def rd_list():
    try:
        torrents = sources.rd().torrents()
    except ApiError as exc:
        return fail_listing(str(exc))
    if not torrents:
        add(item('No torrents in your Real-Debrid account yet.', 'DefaultIconInfo.png'), url(action='rd'))
    add_torrents(torrents, client.jobs_by_id())
    end('videos')


def rd_entries(rdc, info):
    """Files of one torrent, ready for add_file() and build_item()."""
    name = info.get('filename') or info['id']
    entries = rdc.files(info)
    for e in entries:
        e['torrent'] = name
        e['path'] = '/'.join(p for p in (name, e.get('dir')) if p)
    return entries


def rd_rel(info, entry, entries):
    """Folders to save a Real-Debrid file under: the torrent's name, then its own sub-folders."""
    name = info.get('filename') or ''
    if len(entries) == 1 and not entry.get('dir') and entry['name'] == name:
        return []                       # a single-file torrent: no folder of its own
    parts = [p for p in (entry.get('dir') or '').split('/') if p]
    if parts and parts[0] == name:
        parts = parts[1:]
    return [name] + parts


def rd_build(info, entry, entries):
    return build_item(entry, rd_rel(info, entry, entries), entries)


def rd_torrent():
    tid = ARGS['id']
    try:
        rdc = sources.rd()
        info = rdc.torrent_info(tid)
        entries = rd_entries(rdc, info)
    except ApiError as exc:
        return fail_listing(str(exc))
    jobs = client.jobs_by_id()
    ask = common.setting_int('click_action', 0) == 0
    show_all = common.setting_bool('show_all_files')
    for e in sorted(entries, key=lambda e: (e.get('dir') or '', e['name'].lower())):
        add_file(e, tid, info.get('filename') or '', jobs, ask, show_all)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL)
    end('videos')


def rd_single_item():
    tid, _n = realdebrid.split_id(ARGS['id'])
    rdc = sources.rd()
    info = rdc.torrent_info(tid)
    entries = rd_entries(rdc, info)
    found = [e for e in entries if e['id'] == ARGS['id']]
    if not found:
        raise ApiError('That file is no longer on Real-Debrid.', 'not_found', exact=True)
    return rd_build(info, found[0], entries)


def action_rd_download_all():
    try:
        rdc = sources.rd()
        info = rdc.torrent_info(ARGS['id'])
        entries = rd_entries(rdc, info)
    except ApiError as exc:
        return DIALOG.ok('Real-Debrid', str(exc))
    found = [rd_build(info, e, entries) for e in entries if common.is_video(e['name'], e.get('mime_type'))]
    confirm_and_enqueue(found, 'Download whole torrent')


def action_rd_status():
    DIALOG.ok(ARGS.get('name', 'Real-Debrid'), 'This torrent isn\'t ready on Real-Debrid yet (%s). '
              'Once Real-Debrid has it, its files can be played and downloaded here.' % ARGS.get('status', '?'))


def _history_path():
    return os.path.join(common.profile_dir(), 'searches.json')


def search():
    """Search screen: "New search..." plus recent searches; with q=, the results."""
    query = ARGS.get('q')
    if not query:
        add(item('[B]New search...[/B]', 'DefaultAddonsSearch.png'), url(action='search_new'), folder=False)
        for q in common.read_json(_history_path(), []):
            li = item(q, 'DefaultAddonsSearch.png')
            li.addContextMenuItems([('Remove from recent searches', run(action='search_forget', q=q))])
            add(li, url(action='search', q=q))
        return end()
    pm_ok, rd_ok = sources.pm_configured(), sources.rd_configured()
    entries, torrents, errors = [], [], []
    if pm_ok:
        try:
            entries = api().folder_search(query).get('content') or []
        except ApiError as exc:
            errors.append(str(exc))
    if rd_ok:
        try:
            words = query.lower().split()
            torrents = [t for t in sources.rd().torrents()
                        if all(w in torrent_words(t.get('filename') or '') for w in words)]
        except ApiError as exc:
            errors.append(str(exc))
    if errors and not (entries or torrents):
        return fail_listing(errors[0])
    if errors:
        common.notify(errors[0])
    for e in [e for e in entries if e.get('type') == 'folder']:
        li = item(e['name'], 'DefaultFolder.png')
        li.addContextMenuItems([
            ('Download folder...', run(action='download_folder', id=e['id'], path=e['name'])),
            ('Delete from premiumize cloud', run(action='cloud_delete', kind='folder', id=e['id'],
                                                 name=e['name'], path=e['name']))])
        add(li, url(action='cloud', id=e['id'], path=e['name']))
    jobs = client.jobs_by_id()
    list_entries(entries, None, '', jobs, show_folders=False)
    add_torrents(torrents, jobs, '  [COLOR grey](Real-Debrid)[/COLOR]' if pm_ok else '')
    if not entries and not torrents:
        add(item('Nothing found for "%s"' % query, 'DefaultIconInfo.png'), url(action='search'))
    end('videos')


def torrent_words(name):
    """Release names separate words with dots: 'The.Movie.2020' matches 'the movie'."""
    out = name.lower()
    for ch in '._-[]()':
        out = out.replace(ch, ' ')
    return out


def action_search_new():
    query = DIALOG.input('Search my cloud').strip()
    if not query:
        return
    history = [q for q in common.read_json(_history_path(), []) if q.lower() != query.lower()]
    common.write_json(_history_path(), ([query] + history)[:15])
    xbmc.executebuiltin('Container.Update(%s)' % url(action='search', q=query))


def action_search_forget():
    history = [q for q in common.read_json(_history_path(), []) if q != ARGS.get('q')]
    common.write_json(_history_path(), history)
    xbmc.executebuiltin('Container.Refresh')


# ======================================================================= download helpers

def subtitles_for(video_name, entries, extra_entries=()):
    """Subtitle files that belong to ``video_name``, with the name to save them under."""
    base = os.path.splitext(video_name)[0]
    videos = [e for e in entries if e.get('type') == 'file' and common.is_video(e['name'], e.get('mime_type'))]
    out = []
    for e in list(entries) + list(extra_entries):
        if e.get('type') != 'file' or not common.is_sub(e['name']):
            continue
        sub_base = os.path.splitext(e['name'])[0]
        if sub_base.lower().startswith(base.lower()):
            target = e['name']
        elif len(videos) == 1:
            # "English.srt" next to the only video -> "<video>.English.srt" so Kodi picks it up.
            target = '%s.%s%s' % (base, sub_base, common.ext(e['name']))
        else:
            continue
        out.append({'id': e['id'], 'name': e['name'], 'target': target, 'link': e.get('link'),
                    'src_link': e.get('src_link')})
    return out


def folder_with_subs(prem, fid):
    """Folder listing plus the content of a Subs/ sub-folder, if any."""
    entries = prem.folder_list(fid).get('content') or [] if fid else []
    extra = []
    for e in entries:
        if e.get('type') == 'folder' and e['name'].lower() in SUBS_FOLDERS:
            try:
                extra += prem.folder_list(e['id']).get('content') or []
            except ApiError:
                pass
    return entries, extra


def build_item(entry, rel_parts, entries, extra=()):
    return {'id': entry['id'], 'name': entry['name'], 'size': int(entry.get('size') or 0),
            'rel': list(rel_parts), 'subs': subtitles_for(entry['name'], entries, extra),
            'cloud_path': '/'.join(list(rel_parts) + [entry['name']]), 'src_link': entry.get('src_link')}


def item_for_args():
    """Queue item for the cloud file in ARGS, from whichever service it lives on."""
    if realdebrid.is_rd(ARGS['id']):
        return rd_single_item()
    return single_item(api())


def single_item(prem):
    """Build a queue item for the premiumize file in ARGS (looks up its folder for subtitles)."""
    fid = ARGS.get('fid')
    path = ARGS.get('path', '')
    entry = {'id': ARGS['id'], 'name': ARGS.get('name'), 'size': int(ARGS.get('size') or 0)}
    entries, extra = [], []
    try:
        entries, extra = folder_with_subs(prem, fid)
        found = [e for e in entries if e.get('id') == entry['id']]
        if found:
            entry = found[0]
    except ApiError as exc:
        common.log('folder lookup failed: %s' % exc)
    if not entry.get('name') or not entry.get('size'):
        details = prem.item_details(entry['id'])
        entry.update(name=details['name'], size=details['size'])
    return build_item(entry, [p for p in path.split('/') if p], entries, extra)


NO_USB = ("Kodi can't see a USB drive.[CR]If the Shield's Storage settings list your drive under "
          '"Device storage", it is set up as device storage, which Android keeps private to the system. '
          'Select the drive there and format it as removable storage (this erases it), then come back here. '
          'Kodi also needs "Allow management of all files" (Settings > Apps > Kodi > Permissions > Files and media).')


def sub_folder(base):
    """The add-on's folder on a drive (keeps the one older versions made, if it's there)."""
    older = os.path.join(base, 'Premiumize')
    return older if os.path.isdir(older) else os.path.join(base, 'Debrid Downloader')


def choose_root(reason=''):
    """Ask where downloads go; saves and returns the folder (or None)."""
    if reason:
        DIALOG.ok('Download folder', reason)
    options, paths = [], []
    if storage.is_android():
        vols = storage.volumes()
        if not any(label.startswith('USB') for label, _vol in vols):
            DIALOG.ok('Download folder', NO_USB)
        for label, vol in vols:
            options.append('%s  ·  %s' % (label, storage.describe(vol)))
            paths.append(sub_folder(vol))
    options += ['Enter a folder path...', 'Browse for a folder...']
    paths += ['<enter>', None]
    choice = DIALOG.select('Where should downloads go?', options)
    if choice < 0:
        return None
    folder = paths[choice]
    if folder == '<enter>':
        folder = DIALOG.input('Folder path (e.g. /storage/1A2B-3C4D/Downloads)',
                              common.setting('download_path') or '/storage/').strip()
        if not folder:
            return None
    elif folder is None:
        picked = DIALOG.browse(3, 'Choose the download folder', 'files', '', False, False,
                               common.setting('download_path'))
        if not picked:
            return None
        folder = xbmcvfs.translatePath(picked)
    if '://' in folder:
        DIALOG.ok('Download folder', "Pick a drive attached to this device (network shares aren't "
                                     'supported for downloads).')
        return choose_root()
    problem = storage.check_writable(folder)
    if problem and folder.startswith('/storage/') and not folder.startswith('/storage/emulated'):
        vol = '/'.join(folder.split('/')[:3])
        fallback = sub_folder(vol + '/Android/data/org.xbmc.kodi/files')
        if storage.check_writable(fallback) is None and DIALOG.yesno(
                'Download folder', problem + '[CR][CR]Or use a folder Kodi can always write to on this '
                'drive? (Android deletes it if you uninstall Kodi.)', nolabel='Cancel', yeslabel='Use it'):
            folder, problem = fallback, None
    if problem:
        DIALOG.ok('Download folder', problem)
        return None
    common.set_setting('download_path', folder)
    common.notify('Downloads will go to %s' % folder)
    return folder


def ensure_root():
    folder = common.setting('download_path')
    if not folder:
        return choose_root()
    folder = xbmcvfs.translatePath(folder)
    problem = storage.check_writable(folder)
    if problem:
        return choose_root(problem + '[CR][CR]Choose another folder.')
    return folder


def confirm_space(folder, items):
    need = sum(i['size'] for i in items)
    free = storage.free_space(folder)
    if free is not None and need > free:
        DIALOG.ok('Not enough space', 'These need %s but %s has %s free.' % (
            common.human_gb(need), folder, common.human_gb(free)))
        return False
    limit = storage.max_file_size(folder)
    if limit and any(i['size'] > limit for i in items):
        return DIALOG.yesno('FAT32 drive', 'This drive is FAT32, which can\'t store files over 4 GB, '
                            'and some of these are bigger. Those will fail. Continue anyway?')
    return True


def enqueue(items, start_id=None, quiet=False):
    folder = ensure_root()
    if not folder or not confirm_space(folder, items):
        return None
    try:
        result = client.cmd('enqueue', items=items, root=folder, start_id=start_id)
    except client.ServiceDown as exc:
        DIALOG.ok(common.NAME, str(exc))
        return None
    if not quiet:
        added, skipped = len(result['added']), len(result['skipped'])
        if added:
            common.notify('%d added to downloads' % added if added > 1 else 'Added: %s' % items[0]['name'])
        elif skipped:
            common.notify('Already downloaded or in the queue')
    return result


# ======================================================================= actions

def action_download():
    try:
        it = item_for_args()
    except ApiError as exc:
        return DIALOG.ok(common.NAME, str(exc))
    enqueue([it])


DISC_DIRS = ('bdmv', 'video_ts')          # a folder holding one of these is a Blu-ray / DVD disc
DISC_SMALL = 64 * 1024 * 1024              # disc files below this (index, playlists, menus) come at once


def is_disc(entries):
    return any(e.get('type') == 'folder' and e['name'].lower() in DISC_DIRS for e in entries)


def disc_index(root):
    """The file Kodi opens to play a disc folder on the drive, or None."""
    for rel in (('BDMV', 'index.bdmv'), ('VIDEO_TS', 'VIDEO_TS.IFO')):
        path = os.path.join(root, *rel)
        if os.path.exists(path):
            return path
    return None


def action_download_folder():
    prem = api()
    root_path = ARGS.get('path', '')
    found, on_disc = [], []
    progress = xbmcgui.DialogProgress()
    progress.create('Download folder', 'Looking through %s...' % (root_path or 'the folder'))

    def take_disc(fid, disc, sub):
        """Every file of a disc folder, with the folders it is in."""
        for e in prem.folder_list(fid).get('content') or []:
            if progress.iscanceled():
                return
            if e.get('type') == 'folder':
                take_disc(e['id'], disc, sub + [e['name']])
            else:
                disc['files'].append((sub, e))

    def walk(fid, rel):
        if progress.iscanceled():
            return
        entries, extra = folder_with_subs(prem, fid)
        progress.update(0, 'Looking through %s...[CR]%d videos so far' % ('/'.join(rel), len(found)))
        if is_disc(entries):
            on_disc.append({'rel': list(rel), 'name': rel[-1] if rel else 'disc', 'cloud_id': fid, 'files': []})
            take_disc(fid, on_disc[-1], [])
            return
        for e in entries:
            if e.get('type') == 'file' and common.is_video(e['name'], e.get('mime_type')):
                found.append(build_item(e, rel, entries, extra))
        for e in entries:
            if e.get('type') == 'folder' and e['name'].lower() not in SUBS_FOLDERS:
                walk(e['id'], rel + [e['name']])

    try:
        walk(ARGS['id'], [p for p in root_path.split('/') if p])
    except ApiError as exc:
        progress.close()
        return DIALOG.ok(common.NAME, str(exc))
    canceled = progress.iscanceled()
    progress.close()
    if canceled:
        return
    if not on_disc:
        return confirm_and_enqueue(found, 'Download folder')
    download_discs(found, on_disc, pick=ARGS.get('pick') == 'files')


def fetch_all(files, title, text, workers=8):
    """Fetch many small files side by side (premiumize can take seconds to answer each request).

    ``files``: [(link, path to save to, or None to return the content)]. Returns their
    contents in order (None for saved ones), or None if the viewer backed out.
    """
    out, errors, done = [None] * len(files), [], []
    todo, lock, stop = iter(enumerate(files)), threading.Lock(), threading.Event()

    def work():
        while not stop.is_set():
            with lock:
                i, (link, dest) = next(todo, (None, (None, None)))
            if i is None:
                return
            try:
                out[i] = fetch_small(link, dest)
                done.append(i)
            except Exception as exc:
                errors.append(exc)
                stop.set()

    dlg = xbmcgui.DialogProgress()
    dlg.create(title, text)
    threads = [threading.Thread(target=work) for _ in range(min(workers, len(files)))]
    try:
        for t in threads:
            t.daemon = True
            t.start()
        while any(t.is_alive() for t in threads) and not errors:
            if dlg.iscanceled():
                return None
            dlg.update(int(len(done) * 100 / len(files)), '%s[CR]%d of %d files' % (text, len(done), len(files)))
            xbmc.sleep(100)
    finally:
        stop.set()
        dlg.close()
    if errors:
        raise errors[0]
    return out


def disc_rows(disc, playlists):
    """What is on a disc as the lines to choose from, each with its cloud files; the small files apart.

    Sets disc['rows'], disc['small'] and disc['streams'] (how many big files the disc has).
    """
    big, small, streams = [], [], {'m2ts': {}, 'ssif': {}}
    for sub, e in disc['files']:
        clip, kind = discs.clip_of(e['name'])
        if clip and [p.lower() for p in sub[:2]] == ['bdmv', 'stream']:
            streams[kind][clip] = (sub, e)
        if (e.get('size') or 0) >= DISC_SMALL or common.is_video(e['name'], e.get('mime_type')):
            big.append((sub, e))
        else:
            small.append((sub, e))
    rows, taken = [], set()
    if streams['m2ts']:
        sizes = dict((kind, dict((c, int(e.get('size') or 0)) for c, (_s, e) in streams[kind].items()))
                     for kind in streams)
        for row in discs.rows(sizes['m2ts'], playlists, sizes['ssif']):
            row['entries'] = [streams['m2ts'][c] for c in row['clips']] or sorted(
                streams['ssif'].values(), key=lambda f: f[1]['name'])
            rows.append(row)
            taken.update(e['id'] for _s, e in row['entries'])
    left = [f for f in big if f[1]['id'] not in taken]
    if left and rows:                               # such as a menu program over 64 MB
        rest = next((r for r in rows if r['kind'] == 'rest'), None)
        if rest is None:
            rest = {'kind': 'rest', 'label': 'Menu files', 'title': None, 'entries': [], 'files': [], 'bytes': 0}
            rows.append(rest)
        rest['entries'] = rest['entries'] + left
        rest['files'] = rest['files'] + [e['name'] for _s, e in left]
        rest['bytes'] += sum(int(e.get('size') or 0) for _s, e in left)
    elif left:                                      # a DVD: every file is needed to play it
        rows.append({'kind': 'film', 'label': 'Whole DVD', 'title': None, 'entries': left,
                     'files': [e['name'] for _s, e in left], 'bytes': sum(int(e.get('size') or 0) for _s, e in left)})
    in_streams = set(e['id'] for r in rows for _s, e in r['entries'])
    disc.update(rows=rows, streams=len(in_streams),
                small=[f for f in small if f[1]['id'] not in in_streams])


def rows_size(rows):
    return sum(dict((e['id'], int(e.get('size') or 0)) for r in rows for _s, e in r['entries']).values())


def option(label, text, icon):
    return item(label, icon, text)


def pick_rows(title, rows, wanted, mark):
    """The list of everything on the disc, to tick what to download; None if the viewer backed out."""
    items = []
    for row in rows:
        items.append(option(row.get('prefix', '') + discs.heading(row) + mark(row),
                            discs.detail(row, common.human_gb(row['bytes'])),
                            discs.ICONS.get(row['kind'], 'DefaultFile.png')))
    picked = DIALOG.multiselect(title, items, preselect=[i for i, r in enumerate(rows) if r in wanted],
                                useDetails=True)
    return None if picked is None else [rows[i] for i in picked]


def choose_rows(what, free, rows, wanted, mark, others, pick, here):
    """Which rows to download: only the film, everything, or what the viewer ticks. None: backed out.

    ``here``: the ids of the disc's files that are in Downloads already.
    """
    main = discs.feature(rows)
    title = '%s  ·  %s' % (what, free)
    plus = ' + %s' % _plural(len(others), 'other video') if others else ''
    extra = sum(i['size'] for i in others)
    if not pick:
        if len(main) == len(rows):                  # nothing to leave out
            ok = DIALOG.yesno('Download', 'Download %s%s (%s)?[CR]%s[CR]Follow it, and play it once it is on the '
                              'drive, in Downloads.' % (what, plus, common.human_gb(rows_size(rows) + extra), free))
            return rows if ok else None
        films = [r for r in main if r['kind'] == 'film']
        label = ('Film only' if len(main) == 1 else 'Films only' if len(films) == len(main) else
                 'Episodes only (%d)' % len(main) if not films else 'Films and episodes only')
        if any(r.get('guess') for r in main):
            label = 'Largest video only'
        if len(main) == 1:
            label = discs.heading(dict(main[0], label=label))
            text = discs.detail(main[0], common.human_gb(rows_size(main) + extra))
        else:
            text = '%s  ·  %s' % (common.human_gb(rows_size(main) + extra), ', '.join(
                discs.clock(r['title']['seconds']) for r in main if r['title']))
        answer = DIALOG.select(title, [
            option(label + plus, text, 'DefaultMovies.png'),
            option('Whole disc' + plus, '%s  ·  with its menus and extras' % common.human_gb(rows_size(rows) + extra),
                   'DefaultDVDFull.png'),
            option('Choose files...', 'See what each file on the disc is, and pick', 'DefaultAddonsSearch.png')],
            useDetails=True)
        if answer < 0:
            return None
        if answer < 2:
            return main if answer == 0 else rows
    chosen = pick_rows('Select what to download (coloured = yes)', rows, wanted or main, mark)
    if not chosen:
        return None
    new = [r for r in chosen if any(e['id'] not in here for _s, e in r['entries'])]
    if (new or others) and not DIALOG.yesno('Download', 'Download %s of %s from %s%s (%s)?[CR]%s' % (
            len(new), _plural(len(rows), 'item'), what, plus, common.human_gb(rows_size(new) + extra), free)):
        return None
    return chosen


def disc_items(disc, chosen):
    """Queue items for the chosen rows of a disc, in their order: the film comes first."""
    out, seen = [], set()
    for row in [r for r in disc['rows'] if r in chosen]:
        new = [(sub, e) for sub, e in row['entries'] if e['id'] not in seen]
        for i, (sub, e) in enumerate(new):
            seen.add(e['id'])
            it = build_item(e, disc['rel'] + sub, [])
            it['disc'] = {'rel': disc['rel'], 'name': disc['name'], 'cloud_id': disc['cloud_id'], 'service': 'pm',
                          'streams': disc['streams'], 'main': row['kind'] == 'film' and len(row['entries']) == 1,
                          'what': row['label'] + (', part %d of %d' % (i + 1, len(new)) if len(new) > 1 else '')}
            out.append(it)
    return out


def download_discs(others, on_disc, pick=False):
    """Say what is on the disc(s), let the viewer choose, and queue it as one download per disc."""
    title = 'Download disc' if len(on_disc) == 1 else 'Download discs'
    folder = ensure_root()
    if not folder:
        return
    lists = [(d, e) for d in on_disc for sub, e in d['files']
             if [p.lower() for p in sub] == ['bdmv', 'playlist'] and common.ext(e['name']) == '.mpls']
    contents = []
    if lists:
        try:
            contents = fetch_all([(link_of(e), None) for _d, e in lists], title, 'Reading what is on the disc...')
        except Exception as exc:
            common.log('could not read the playlists of %s: %s' % (on_disc[0]['name'], exc))
        if contents is None:
            return
    known = dict((e['id'], data) for (_d, e), data in zip(lists, contents))
    rows = []
    for d in on_disc:
        disc_rows(d, dict((e['name'], known[e['id']]) for owner, e in lists if owner is d and e['id'] in known))
        if len(on_disc) > 1:
            for row in d['rows']:
                row['prefix'] = '%s  ·  ' % plain_name(d['name'])
        rows += d['rows']

    jobs = client.jobs_by_id(wait=3)
    ids = set(d['cloud_id'] for d in on_disc)
    here = dict((i, j) for i, j in jobs.items() if (j.get('disc') or {}).get('cloud_id') in ids and live_job(j))

    def mark(row):
        mine = [here.get(e['id']) for _s, e in row['entries']]
        if not mine or None in mine:
            return ''
        return job_tag({'status': 'done'} if all(j['status'] == 'done' for j in mine) else {'status': 'in Downloads'})

    wanted = [r for r in rows if here and all(e['id'] in here for _s, e in r['entries'])]
    what = plain_name(on_disc[0]['name']) if len(on_disc) == 1 else '%d discs' % len(on_disc)
    space = storage.free_space(folder)
    chosen = choose_rows(what, 'free space unknown' if space is None else '%s free' % common.human_gb(space),
                         rows, wanted, mark, others, pick, here)
    if not chosen:
        return
    items = [it for d in on_disc for it in disc_items(d, chosen)]
    dropped = [j for i, j in here.items() if i not in set(it['id'] for it in items)]
    if dropped and not DIALOG.yesno(title, '%s you left out %s already in Downloads (%s on the drive).[CR]'
                                    'Remove %s from this device?' % (
                                        _plural(len(dropped), 'file'), 'is' if len(dropped) == 1 else 'are',
                                        common.human_gb(sum(j.get('have', 0) for j in dropped)),
                                        'it' if len(dropped) == 1 else 'them'), nolabel='Keep', yeslabel='Remove'):
        gone = set(j['id'] for j in dropped)
        dropped = []
        items += [it for d in on_disc for it in disc_items(d, d['rows']) if it['id'] in gone]
    small = [(d, sub, e) for d in on_disc for sub, e in d['small']]
    need = [{'size': it['size'] - (here.get(it['id']) or {}).get('have', 0)} for it in items + others]
    if not confirm_space(folder, need + [{'size': int(e.get('size') or 0)} for _d, _s, e in small]):
        return
    files = []
    for d, sub, e in small:
        dest = os.path.join(disc_folder(d, folder, here), common.safe_rel(sub), common.safe_name(e['name']))
        if not (os.path.exists(dest) and os.path.getsize(dest) == int(e.get('size') or 0)):
            files.append((link_of(e), dest))
    if files:
        try:
            if fetch_all(files, title, 'Fetching the disc\'s index, playlists and menus...') is None:
                return
        except Exception as exc:
            return DIALOG.ok(title, 'Could not fetch the disc\'s files (%s). Nothing was queued; try again.' % exc)
    if dropped:
        _remove_local([j for j in dropped if j['status'] == 'done'], [j for j in dropped if j['status'] != 'done'])
    client.cmd('enqueue', items=items + others, root=folder)
    name = short(on_disc[0]['name']) if len(on_disc) == 1 else what
    if others or any(it['id'] not in here for it in items):
        common.notify('Follow it in Downloads.', 'Added: %s' % name)
    elif dropped:
        common.notify('%s removed from this device.' % _plural(len(dropped), 'file'), name)
    else:
        common.notify('That is in Downloads already.', name)


def plain_name(name):
    """'Some Movie (2020)' from a disc folder's name, where it can be read."""
    info = parse(name)
    return short('%s (%s)' % (info['title'], info['year']) if info['type'] == 'movie' and info['year'] else name, 36)


def link_of(e):
    return e.get('link') or e.get('directlink')


def disc_folder(disc, folder, here):
    """Where a disc is, or will be, on the drive."""
    mine = [j for j in here.values() if j['disc'].get('cloud_id') == disc['cloud_id']]
    return mine[0]['disc']['root'] if mine else os.path.join(folder, common.safe_rel(disc['rel']))


def fetch_small(link, dest, tries=3):
    """Fetch one small file: to ``dest``, or returned when that is None."""
    req = urllib.request.Request(link, headers={'User-Agent': engine.USER_AGENT})
    for left in range(tries - 1, -1, -1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if dest is None:
                    return resp.read()
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest + '.part', 'wb') as out:
                    for chunk in iter(lambda: resp.read(1024 * 1024), b''):
                        out.write(chunk)
                if resp.length:                     # bytes still to come: a cut connection ends like a whole file
                    raise OSError('cut off, %d bytes missing' % resp.length)
            return os.replace(dest + '.part', dest)
        except (OSError, http.client.HTTPException) as exc:   # URLError and timeouts are OSErrors
            if not left or getattr(exc, 'code', 500) < 500:
                raise
            time.sleep(1)


def confirm_and_enqueue(found, title):
    if not found:
        return DIALOG.ok(title, 'No videos in this folder.')
    total = sum(i['size'] for i in found)
    folder = ensure_root()
    if not folder:
        return
    if not DIALOG.yesno(title, 'Download %d videos (%s)?[CR]To %s (%s)' % (
            len(found), common.human_gb(total), folder, storage.describe(folder))):
        return
    enqueue(found)


def folder_of(job=None):
    """The cloud folder name of the file being played (helps read odd file names)."""
    if job and job.get('cloud_path'):
        parts = job['cloud_path'].split('/')
        return parts[-2] if len(parts) > 1 else None
    path = ARGS.get('path') or ''
    return path.rstrip('/').split('/')[-1] or None


def resolve(path, name, mime=None, subs=None, folder=None, start=None, total=None):
    li = xbmcgui.ListItem(name, path=path, offscreen=True)
    common.play_meta(li, name, folder)
    if mime:
        li.setMimeType(mime)
        li.setContentLookup(False)
    if subs:
        li.setSubtitles(subs)
    if start:
        # Start playback there (seconds). Kodi resumes a resolved item from its resume point;
        # StartOffset is the older way to say the same.
        start, total = float(start), float(total or 0)
        li.setProperty('StartOffset', '%.1f' % start)
        try:
            li.getVideoInfoTag().setResumePoint(start, total)
        except AttributeError:   # Kodi 19
            li.setProperty('ResumeTime', '%.1f' % start)
            li.setProperty('TotalTime', '%.1f' % total)
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def cancel_resolve():
    xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem(offscreen=True))


def action_play():
    """Click on a cloud video: local copy if we have one, otherwise ask/play-now/stream."""
    file_id = ARGS['id']
    name = ARGS.get('name') or file_id
    mode = ARGS.get('mode', 'auto')
    job = live_job(client.jobs_by_id(wait=3).get(file_id))

    if job and job['status'] == 'done' and os.path.exists(job['dest']) and mode != 'stream':
        return resolve(job['dest'], name, folder=folder_of(job))

    if mode == 'auto':
        if job:                       # already queued or downloading: just watch it
            mode = 'now'
        else:
            choice = common.setting_int('click_action', 0)
            if choice == 0:
                # Normally answered in action_choose before playback starts; this
                # path is only reached from favourites or widgets.
                picked = DIALOG.select(name, CHOICES)
                if picked < 0:
                    return cancel_resolve()
                choice = picked + 1
            mode = {1: 'now', 2: 'download', 3: 'stream', 4: 'buffer', 5: 'prebuffer'}.get(choice, 'now')

    if mode == 'buffer':
        return play_buffered()
    if mode == 'prebuffer':
        cancel_resolve()
        return action_prebuffer()

    try:
        if mode == 'stream':
            link = sources.resolve(file_id)[0]
            return resolve(link, name, common.mime_for(name), folder=folder_of())
        it = item_for_args()
    except ApiError as exc:
        DIALOG.ok(common.NAME, str(exc))
        return cancel_resolve()

    if mode == 'download':
        enqueue([it])
        return cancel_resolve()

    if job and job['status'] != 'done':
        client.cmd('start_now', id=file_id)          # already queued: just bring it forward
    elif enqueue([it], start_id=file_id, quiet=True) is None:
        return cancel_resolve()
    local_subs = [p for p in (job or {}).get('sub_paths') or [] if os.path.exists(p)]
    subs = local_subs or [s['link'] for s in it['subs'] if s.get('link')]
    resolve(client.stream_url(file_id, it['name']), it['name'], common.mime_for(it['name']), subs,
            folder=folder_of())


def play_buffered():
    """Stream through a rolling buffer file: reads ahead over several connections; the video isn't saved."""
    try:
        it = item_for_args()
        res = client.cmd('buffer_start', id=it['id'], name=it['name'], size=it['size'],
                         src_link=it.get('src_link'), fid=ARGS.get('fid'), path=ARGS.get('path'),
                         resume=True if ARGS.get('start') else False if ARGS.get('fresh') else None)
    except (ApiError, client.ServiceDown) as exc:
        DIALOG.ok(common.NAME, str(exc))
        return cancel_resolve()
    subs = [s['link'] for s in it['subs'] if s.get('link')]
    resolve(client.buffer_url(res['sid'], it['name']), it['name'], common.mime_for(it['name']), subs,
            folder=folder_of(), start=ARGS.get('start'), total=ARGS.get('total'))


def kept_buffer(file_id):
    """This file's stream buffer, if one is kept from an earlier playback."""
    try:
        st = client.status(wait=2)
    except client.ServiceDown:
        return None
    return next((b for b in client.buffers(st) if b['id'] == file_id and b.get('kept') and not b.get('playing')),
                None)


def ask_resume(file_id):
    """(seconds to start at, length in seconds): where an earlier playback with a kept buffer stopped,
    if the viewer wants that ((0, 0): from the beginning). None if they backed out."""
    b = kept_buffer(file_id)
    if not b or (b.get('play_time') or 0) < 10:
        return 0, 0
    picked = DIALOG.contextmenu(['Resume from %s' % clock(b['play_time']), 'Play from beginning'])
    if picked < 0:
        return None
    return (int(b['play_time']), int(b.get('total_time') or 0)) if picked == 0 else (0, 0)


def clock(sec):
    sec = int(sec or 0)
    return '%d:%02d:%02d' % (sec // 3600, (sec % 3600) // 60, sec % 60)


def action_prebuffer():
    """Fill the stream buffer with the start of this file now, so playback starts with a full lead."""
    name = ARGS.get('name') or ARGS['id']
    try:
        it = item_for_args()
        res = client.cmd('buffer_start', id=it['id'], name=it['name'], size=it['size'],
                         src_link=it.get('src_link'), prefill=True, fid=ARGS.get('fid'), path=ARGS.get('path'))
    except (ApiError, client.ServiceDown) as exc:
        return DIALOG.ok(common.NAME, str(exc))
    if res.get('kept'):
        return common.notify('Its buffer is kept from where you stopped (%s); it fills on from there. '
                             'Play it with "Stream with buffer".' % clock(res.get('play_time')),
                             'Already buffered: %s' % short(name), 8000)
    common.notify('Filling up to %s; progress in Downloads. Then play it with "Stream with buffer". '
                  'Pre-buffering another file replaces this one.' % common.human_gb(res['capacity']),
                  'Pre-buffering: %s' % short(name), 8000)


CHOICES = ['Play now (keeps downloading in the background)', 'Download only', 'Stream from cloud (no download)',
           'Stream with buffer (video not saved)', 'Pre-buffer (fill the stream buffer now)']


def action_choose():
    """Select on a cloud video that isn't downloaded: ask first, then start playback."""
    name = ARGS.get('name') or ARGS['id']
    params = dict((k, ARGS[k]) for k in ('id', 'fid', 'path', 'name', 'size') if ARGS.get(k))
    pick = ARGS.get('pick')
    if not pick:
        picked = DIALOG.select(name, CHOICES)
        if picked < 0:
            return
        pick = ('now', 'download', 'stream', 'buffer', 'prebuffer')[picked]
    if pick == 'download':
        return action_download()
    if pick == 'prebuffer':
        return action_prebuffer()
    if pick == 'buffer':
        resume = ask_resume(params['id'])
        if resume is None:
            return
        start, total = resume
        # noresume: the question above is the only one (Kodi would otherwise ask again when it
        # has its own resume point for this address).
        return xbmc.executebuiltin('PlayMedia(%s,noresume)' % url(action='play', mode='buffer', start=start or None,
                                                                  total=total or None,
                                                                  fresh=None if start else 1, **params))
    if pick == 'stream':
        return xbmc.executebuiltin('PlayMedia(%s)' % url(action='play', mode=pick, **params))
    try:
        it = item_for_args()
    except ApiError as exc:
        return DIALOG.ok(common.NAME, str(exc))
    # Drive picker and space checks happen here, before playback starts.
    if enqueue([it], start_id=it['id'], quiet=True) is None:
        return
    if not wait_until_safe(it['id'], it['name'], it['size']):
        return
    xbmc.executebuiltin('PlayMedia(%s)' % url(action='play', **params))


def action_playdisc():
    """Play a disc folder from the drive: like a real disc (its index file), or one of its videos (``title``)."""
    root, name = ARGS['root'], ARGS.get('name') or os.path.basename(ARGS['root'])
    title = ARGS.get('title')
    path = os.path.join(root, 'BDMV', 'PLAYLIST', title) if title else disc_index(root)
    if not path or not os.path.exists(path):
        DIALOG.ok(name, 'This disc is no longer on the drive.')
        return cancel_resolve()
    if title:
        # Kodi's own address for one playlist of a disc. The plain path of the .mpls file fails here: Kodi
        # looks for the disc at the address it was asked to play (this add-on's), not at the resolved one.
        path = 'bluray://%s/BDMV/PLAYLIST/%s' % (urllib.parse.quote(os.path.join(root, ''), safe=''), title)
    resolve(path, name)


def play_title(root, name, title):
    xbmc.executebuiltin(play_cmd(action='playdisc', root=root, name=name, title=title))


def action_disc_film():
    """Play the film of a disc whose other files were left out (its menus would lead nowhere)."""
    root, name = ARGS['root'], ARGS.get('name') or os.path.basename(ARGS['root'])
    found = discs.playable(root)
    film = [f for f in found if f[2] == 'film']
    if film or len(found) == 1:
        return play_title(root, name, (film or found)[0][1])
    action_disc_titles(found)


def action_disc_titles(found=None):
    """Every video of a disc that is on the drive, to play one."""
    root, name = ARGS['root'], ARGS.get('name') or os.path.basename(ARGS['root'])
    found = discs.playable(root) if found is None else found
    if not found:
        return DIALOG.ok(name, 'No video of this disc is whole on the drive yet.')
    picked = DIALOG.select(short(name), [f[0] for f in found])
    if picked >= 0:
        play_title(root, name, found[picked][1])


def _remove_disc_folder(root):
    """Delete a disc's folder from the drive: only inside the download folder, only a disc."""
    import shutil
    base = os.path.normpath(xbmcvfs.translatePath(common.setting('download_path') or ''))
    root = os.path.normpath(root)
    if not base or not root.startswith(base + os.sep) or not os.path.isdir(root):
        return
    names = [n.lower() for n in os.listdir(root)]
    if names and not any(d in names for d in DISC_DIRS):
        return                              # not a disc folder: leave it alone
    for _attempt in range(10):              # a cancelled stream may still be closing its file
        shutil.rmtree(root, ignore_errors=True)
        if not os.path.exists(root):
            return
        xbmc.sleep(500)


def action_delete_disc():
    """Delete a whole disc from this device and from the cloud (a disc is only useful whole)."""
    root = ARGS['root']
    jobs = client.jobs_by_id(wait=3)
    parts = [j for j in jobs.values() if (j.get('disc') or {}).get('root') == root]
    if not parts:
        return
    disc = parts[0]['disc']
    name = disc.get('name') or os.path.basename(root)
    size = sum(j['size'] for j in parts)
    title = 'Delete disc'
    lines = ['Delete the disc "%s" (%s) from this device and from your premiumize cloud?' % (
        short(name), common.human_gb(size))]
    if not discs.whole(parts):
        lines.append('That includes the files on it that you did not download.')
    unfinished = [j for j in parts if j['status'] != 'done']
    if unfinished:
        lines.append('[COLOR orange]Its unfinished download is cancelled.[/COLOR]')
    if not DIALOG.yesno(title, '[CR]'.join(lines), nolabel='Keep', yeslabel='Delete'):
        return
    if disc.get('cloud_id'):
        try:
            api().delete_folder(disc['cloud_id'])
        except ApiError as exc:
            if not _cloud_gone(exc):
                return DIALOG.ok(title, '%s[CR]Nothing was deleted from this device.' % exc)
    done = [j for j in parts if j['status'] == 'done']
    _remove_local([j for j in done if os.path.exists(j['dest'])], unfinished,
                  [j for j in done if not os.path.exists(j['dest'])])
    _remove_disc_folder(root)
    common.notify('Deleted: %s' % short(name))
    xbmc.executebuiltin('Container.Refresh')


def video_duration(file_id, name, size):
    """The video's length in seconds (premiumize's details, else its own header), or None. Cached."""
    cache_path = os.path.join(common.profile_dir(), 'durations.json')
    cache = common.read_json(cache_path, {})
    if file_id in cache:
        return cache[file_id]
    seconds = None
    if not realdebrid.is_rd(file_id):
        try:
            seconds = float(api().item_details(file_id).get('duration') or 0) or None
        except (ApiError, TypeError, ValueError):
            seconds = None
    if not seconds:
        try:
            link = sources.resolve(file_id)[0]
            conn = engine.Connection(timeout=30)

            def read_range(start, n):
                resp = conn.get(link, start, start + n - 1)
                data = resp.read()
                conn.finish_response()
                return data
            try:
                seconds = playsafe.duration_of(name, size, read_range)
            finally:
                conn.close()
        except Exception as exc:
            common.log('could not read the length of %s: %s' % (name, exc))
    if seconds:
        cache[file_id] = seconds
        try:
            common.write_json(cache_path, cache)
        except OSError:
            pass
    return seconds


def wait_until_safe(job_id, name, size):
    """Before "Play now": wait until playback can run to the end without pausing. True: play now."""
    if not common.setting_bool('play_when_safe'):
        return True
    duration = video_duration(job_id, name, size)
    if not duration:
        return True                             # no length known: play at once, as before
    try:
        client.cmd('set_duration', id=job_id, duration=duration)
    except client.ServiceDown:
        return True
    rate = size / float(duration)
    dlg = xbmcgui.DialogProgress()
    dlg.create('Play when ready', short(name))
    samples = []
    started = time.time()
    safe_since = None
    try:
        while not dlg.iscanceled():
            try:
                st = client.status(wait=2)
            except client.ServiceDown:
                return True
            job = next((j for j in st['jobs'] if j['id'] == job_id), None)
            if job is None:
                return False
            if job['status'] == 'done':
                return True
            now = time.time()
            written = job.get('written') or 0
            samples.append((now, written))
            while len(samples) > 2 and now - samples[0][0] > 60:
                samples.pop(0)
            measured = (written - samples[0][1]) / (now - samples[0][0]) if now - samples[0][0] >= 8 else None
            speeds = [v for v in (measured, st.get('line_speed')) if v]
            speed = min(speeds) if speeds else None
            wait = playsafe.safe_wait(size, written, duration, speed)
            lines = [short(name),
                     '%s of %s downloaded  ·  %s' % (common.human_gb(written), common.human_gb(size),
                                                     common.human_speed(speed or job.get('speed') or 0)),
                     'The film plays about %s for %s.' % (common.human_speed(rate), common.human_eta(duration))]
            if wait is None:
                lines.append('Measuring how fast the line keeps up...')
            elif wait <= 0:
                lines.append('[COLOR springgreen]Starting...[/COLOR]')
            else:
                lines.append('Starts in about [B]%s[/B], then plays without pausing.' % common.human_eta(wait))
            total = max(1.0, (now - started) + (wait or 0))
            dlg.update(int(min(100, (now - started) * 100 / total)), '[CR]'.join(lines))
            if wait is not None and wait <= 0:
                safe_since = safe_since or now
                if now - safe_since >= 2:
                    return True
            else:
                safe_since = None
            xbmc.sleep(1000)
    finally:
        dlg.close()
    picked = DIALOG.select(short(name), ['Start now anyway (it will pause when it catches up)',
                                         'Keep downloading, play later'])
    return picked == 0


def action_playsafe():
    """'Play now' on a download in the list: wait until it can play through, then play."""
    job = client.jobs_by_id(wait=3).get(ARGS['id'])
    if not job:
        return
    if job['status'] != 'done':
        client.cmd('start_now', id=job['id'])
        if not wait_until_safe(job['id'], job['name'], job['size']):
            return
    xbmc.executebuiltin(play_cmd(action='playjob', id=job['id']))


def action_playjob():
    """Play a queued/downloading job from the Downloads list."""
    job = client.jobs_by_id(wait=3).get(ARGS['id'])
    if not job:
        return cancel_resolve()
    if job['status'] == 'done':
        if os.path.exists(job['dest']):
            return resolve(job['dest'], job['name'], folder=folder_of(job))
        # Never start a whole new download behind the viewer's back.
        DIALOG.ok(short(job['name']), 'This file has been deleted from the drive. Pick it in your cloud '
                                      'to download or stream it again.')
        return cancel_resolve()
    client.cmd('start_now', id=job['id'])
    resolve(client.stream_url(job['id'], job['name']), job['name'], common.mime_for(job['name']),
            [p for p in job.get('sub_paths') or [] if os.path.exists(p)], folder=folder_of(job))


# ======================================================================= downloads list

def disc_actions(entry):
    """[(label, action parameters)] for a disc in Downloads, the most useful first."""
    disc, parts, st = entry['disc'], entry['parts'], entry['status']
    root = disc['root']
    params = dict(root=root, name=entry['name'])
    out = []
    if st == 'downloading':
        out.append(('Show progress', dict(action='progress', id=entry['id'])))
    elif st == 'queued':
        out.append(('Start now', dict(action='disc_job', cmd='start_now', root=root)))
    elif st in ('paused', 'failed'):
        out.append(('Resume' if st == 'paused' else 'Retry now', dict(action='disc_job', cmd='resume', root=root)))
    if st != 'done':
        film = discs.film_part(parts)
        if film and film['status'] == 'done':
            out.append(('Play film', dict(action='disc_film', **params)))
        elif film:
            out.append(('Play film now', dict(action='playsafe', id=film['id'])))
        if st in ('downloading', 'queued'):
            out.append(('Pause', dict(action='disc_job', cmd='pause', root=root)))
    if disc_index(root) and os.path.isdir(os.path.join(root, 'BDMV')):
        if entry['files_done']:
            out.append(('Choose a video to play...', dict(action='disc_titles', **params)))
        if disc.get('cloud_id'):
            out.append(('Add or remove files...', dict(action='download_folder', id=disc['cloud_id'], pick='files',
                                                       path='/'.join(disc.get('rel') or []))))
    if st != 'done':
        out.append(('Cancel and delete from this device', dict(action='disc_job', cmd='cancel', root=root)))
    else:
        out.append(('Remove from list (keep files)', dict(action='disc_job', cmd='forget', root=root)))
    out.append(('Delete disc from device and cloud', dict(action='delete_disc', root=root)))
    return out


def disc_entry(entry, common_ctx=()):
    """A disc in Downloads: one line for all its files. Select for its menu, or to play it once it is there."""
    name, parts, size = entry['name'], entry['parts'], common.human_gb(entry['size'])
    ctx = [(label, run(**params)) for label, params in disc_actions(entry)]
    lines = [name, '%s of %s' % (common.human_gb(entry['have']), size),
             'Everything on the disc' if discs.whole(parts) else 'Only: %s' % ', '.join(
                 dict.fromkeys((j['disc'].get('what') or j['name']).split(', part ')[0] for j in
                 sorted(parts, key=lambda j: -j['size'])))]
    if entry['error']:
        lines.append('[COLOR red]%s[/COLOR]' % entry['error'])
    lines.append(entry['dest'])
    if entry['status'] == 'done':
        ctx.append(('Clear finished from list', run(action='job', cmd='clear_finished')))
        there = all(os.path.exists(j['dest']) for j in parts) and disc_index(entry['dest'])
        if not there:
            li = item('[COLOR grey]%s (files missing)[/COLOR]' % name, 'DefaultVideo.png', size, '[CR]'.join(lines))
            target = url(action='disc_menu', root=entry['dest'])
        elif discs.whole(parts):
            li = item('[B]Play disc:[/B] %s' % name, 'DefaultVideo.png', size, '[CR]'.join(lines))
            li.setProperty('IsPlayable', 'true')
            target = url(action='playdisc', root=entry['dest'], name=name)
        else:
            li = item('[B]Play:[/B] %s' % name, 'DefaultVideo.png', size, '[CR]'.join(lines))
            target = url(action='disc_film', root=entry['dest'], name=name)
    else:
        label, right = job_label(entry)
        li = item(label, 'DefaultVideo.png', right, '[CR]'.join(lines))
        target = url(action='disc_menu', root=entry['dest'])
    li.addContextMenuItems(ctx + list(common_ctx))
    add(li, target, folder=False)


def disc_by_root(root):
    """The disc's entry in Downloads, or None."""
    entries = discs.combine(client.status(wait=3)['jobs'], time.time())
    return next((e for e in entries if e.get('parts') and e['disc']['root'] == root), None)


def action_disc_menu():
    """Select on an unfinished disc: its actions in one menu."""
    entry = disc_by_root(ARGS['root'])
    if not entry:
        return
    if entry['error']:
        DIALOG.ok(short(entry['name']), entry['error'])
    actions = disc_actions(entry)
    picked = DIALOG.select(short(entry['name']), [label for label, _params in actions])
    if picked < 0:
        return
    ARGS.clear()
    ARGS.update((k, str(v)) for k, v in actions[picked][1].items())
    main()


def action_disc_job():
    """Pause, resume, bring forward, cancel or forget all of a disc's files together."""
    entry, cmd = disc_by_root(ARGS['root']), ARGS['cmd']
    if not entry:
        return
    parts = entry['parts']
    if cmd == 'cancel':
        if not DIALOG.yesno(short(entry['name']), 'Stop this download and delete what is on this device (%s)?[CR]'
                            'The disc stays in your cloud.' % common.human_gb(entry['have']),
                            nolabel='Keep', yeslabel='Delete'):
            return
        _remove_local([j for j in parts if j['status'] == 'done'], [j for j in parts if j['status'] != 'done'])
        _remove_disc_folder(entry['dest'])
    else:
        if cmd != 'forget':
            parts = [j for j in parts if j['status'] != 'done']
        client.cmd(cmd, ids=[j['id'] for j in parts])
    xbmc.executebuiltin('Container.Refresh')


def job_label(job):
    st = job['status']
    size = job['size'] or 1
    pct = job.get('have', 0) * 100.0 / size
    color = STATUS_COLOR.get(st, 'grey')
    if st == 'downloading':
        # The list is a snapshot (it refreshes when a job changes state), so no
        # live speed here: the progress bar and progress window show that.
        tag = 'downloading %d%%' % pct if job.get('speed') or pct else 'starting'
        right = common.human_gb(job['size'])
    elif st == 'queued':
        tag, right = 'queued', common.human_gb(job['size'])
    elif st == 'paused':
        tag, right = 'paused %d%%' % pct, common.human_gb(job['size'])
    elif st == 'failed':
        tag = 'retrying soon' if job.get('retry_at') else 'failed'
        right = common.human_gb(job['size'])
    else:
        return job['name'], common.human_gb(job['size'])
    return '[COLOR %s][%s][/COLOR]  %s' % (color, tag, job['name']), right


def short(name, n=46):
    """One line in a dialog: long release names would push the status lines out."""
    return name if len(name) <= n else name[:n - 3].rstrip('.') + '...'


def conns_text(job):
    n = job.get('conns') or 0
    text = '%d connection%s' % (n, '' if n == 1 else 's')
    if job.get('retrying'):
        text += ' (%d retrying)' % job['retrying']
    return text


def job_plot(job):
    lines = [job['name'], '%s of %s' % (common.human_gb(job.get('have', 0)), common.human_gb(job['size']))]
    if job['status'] == 'downloading' and job.get('speed'):
        lines.append('%s with %s' % (common.human_speed(job['speed']), conns_text(job)))
    if job.get('note'):
        lines.append('[COLOR orange]%s[/COLOR]' % job['note'])
    if job.get('error'):
        lines.append('[COLOR red]%s[/COLOR]' % job['error'])
    lines.append(job['dest'])
    return '[CR]'.join(lines)


def buffer_tag(b):
    """(tag, colour) of a stream buffer, for Downloads and the main menu."""
    pct = b['have'] * 100 // max(b['target'], 1)
    if b['prefill']:
        if b['error']:
            return 'pre-buffer failed', 'red'
        if b['full']:
            return 'pre-buffer ready', 'springgreen'
        return 'pre-buffering %d%%' % pct, 'deepskyblue'
    if b['playing']:
        return 'streaming', 'deepskyblue'
    if b['full']:
        return 'buffer ready', 'springgreen'
    if b['error']:
        return 'buffer paused', 'orange'
    return 'buffering %d%%' % pct, 'deepskyblue'


def buffer_entry(b):
    """The stream buffer in the Downloads list: select to play (or resume) with it, long-press to delete it."""
    tag, color = buffer_tag(b)
    have = common.human_gb(b['have'])
    stopped = clock(b['play_time']) if b.get('kept') and b.get('play_time') else ''
    if b['prefill']:
        right = '%s of %s' % (have, common.human_gb(b['target']))
        lines = [b['name'], right + ' in the stream buffer, from the start of the file']
    elif b['playing']:
        right = '%s buffered ahead' % common.human_gb(b['ahead'])
        lines = [b['name'], right]
    else:
        right = 'stopped at %s' % stopped if stopped else have
        lines = [b['name'], ('Stopped at %s. ' % stopped if stopped else '') +
                 '%s buffered from there%s.' % (have, '' if b['full'] else ' of %s' % common.human_gb(b['target']))]
    if b['speed'] and not b['full']:
        lines.append(common.human_speed(b['speed']))
    if b['error']:
        lines.append('[COLOR %s]%s[/COLOR]' % ('red' if b['prefill'] else 'orange', b['error']))
    lines.append('Select to play it with "Stream with buffer"%s. The buffer is kept until you stream or pre-buffer '
                 'another video, delete it here (long-press), or watch this one to the end.' % (
                     ' (you can resume where you stopped)' if stopped else ''))
    li = item('[COLOR %s][%s][/COLOR]  %s' % (color, tag, b['name']), 'DefaultVideo.png', right, '[CR]'.join(lines))
    params = dict(id=b['id'], name=b['name'], size=b['size'], **(b.get('meta') or {}))
    remove = 'Cancel pre-buffer' if b['prefill'] else 'Delete buffer'
    li.addContextMenuItems([('Play with buffer', run(action='choose', pick='buffer', **params)),
                            (remove, run(action='buffer_cancel', sid=b['sid'], name=b['name'], what=remove))])
    add(li, url(action='choose', pick='buffer', **params), folder=False)


def action_buffer_cancel():
    try:
        client.cmd('buffer_cancel', sid=ARGS['sid'])
    except client.ServiceDown as exc:
        return DIALOG.ok(common.NAME, str(exc))
    done = 'Pre-buffer cancelled' if ARGS.get('what', 'Cancel pre-buffer') == 'Cancel pre-buffer' else 'Buffer deleted'
    common.notify(short(ARGS.get('name') or ''), done, 3000)
    xbmc.executebuiltin('Container.Refresh')


def downloads():
    try:
        st = client.status()
    except client.ServiceDown as exc:
        return fail_listing(str(exc))
    jobs = discs.combine(st['jobs'], time.time())
    pre = client.buffers(st)
    for b in pre:
        buffer_entry(b)
    active = [j for j in jobs if j['status'] == 'downloading']
    if active:
        add(item('[B]Show download progress[/B]', 'DefaultAddonService.png'), url(action='progress'), folder=False)
    common_ctx = []
    if any(j['status'] in ('queued', 'downloading') for j in jobs):
        common_ctx.append(('Pause all', run(action='job', cmd='pause_all')))
    if any(j['status'] in ('paused', 'failed') for j in jobs):
        common_ctx.append(('Resume all', run(action='job', cmd='resume_all')))
    if not jobs and not pre:
        add(item('Nothing here yet. Pick a video in your cloud to download it.', 'DefaultIconInfo.png'),
            common.PLUGIN)
    for job in jobs:
        if job.get('parts'):
            disc_entry(job, common_ctx)
            continue
        label, right = job_label(job)
        st = job['status']
        jid = job['id']
        if st == 'done':
            exists = os.path.exists(job['dest'])
            li = item(label if exists else '[COLOR grey]%s (file missing)[/COLOR]' % job['name'],
                      'DefaultVideo.png', right, job_plot(job))
            ctx = [('Delete from device and cloud', run(action='delete', id=jid, name=job['name'])),
                   ('Remove from list (keep file)', run(action='job', cmd='forget', id=jid)),
                   ('Clear finished from list', run(action='job', cmd='clear_finished'))]
            li.addContextMenuItems(ctx + common_ctx)
            if exists:
                # Resolved through the add-on so playback gets a clean title for Trakt.
                li.setProperty('IsPlayable', 'true')
                add(li, url(action='playjob', id=jid), folder=False)
            else:
                add(li, url(action='job', cmd='forget', id=jid), folder=False)
            continue
        li = item(label, 'DefaultVideo.png', right, job_plot(job))
        ctx = []
        if st == 'downloading':
            ctx += [('Show progress', run(action='progress', id=jid)),
                    ('Play now', run(action='playsafe', id=jid)),
                    ('Pause', run(action='job', cmd='pause', id=jid))]
        elif st == 'queued':
            ctx += [('Start now', run(action='job', cmd='start_now', id=jid)),
                    ('Play now', run(action='playsafe', id=jid)),
                    ('Pause', run(action='job', cmd='pause', id=jid))]
        else:
            ctx += [('Resume' if st == 'paused' else 'Retry', run(action='job', cmd='resume', id=jid)),
                    ('Play now', run(action='playsafe', id=jid))]
        ctx.append(('Cancel and delete partial file', run(action='job', cmd='cancel', id=jid, confirm=1)))
        li.addContextMenuItems(ctx + common_ctx)
        add(li, url(action='jobmenu', id=jid), folder=False)
    end('files')


def action_jobmenu():
    """Click on an unfinished job: the most useful actions in one menu."""
    job = client.jobs_by_id(wait=3).get(ARGS['id'])
    if not job:
        return
    st = job['status']
    options = []
    if st == 'downloading':
        options += [('Show progress', 'progress'), ('Play now', 'play'), ('Pause', 'pause')]
    elif st == 'queued':
        options += [('Start now', 'start_now'), ('Play now', 'play'), ('Pause', 'pause')]
    else:
        if job.get('error'):
            DIALOG.ok(job['name'], job['error'])
        options += [('Resume' if st == 'paused' else 'Retry now', 'resume'), ('Play now', 'play')]
    options.append(('Cancel and delete partial file', 'cancel'))
    picked = DIALOG.select(job['name'], [o[0] for o in options])
    if picked < 0:
        return
    what = options[picked][1]
    if what == 'progress':
        return progress_window(job['id'])
    if what == 'play':
        ARGS['id'] = job['id']
        return action_playsafe()
    ARGS.update(cmd=what, id=job['id'], confirm='1')
    action_job()


def action_job():
    cmd = ARGS['cmd']
    job_id = ARGS.get('id')
    if ARGS.get('confirm') and cmd in ('cancel', 'delete_local'):
        job = client.jobs_by_id(wait=3).get(job_id) or {}
        question = ('Stop this download and delete the partial file?' if cmd == 'cancel'
                    else 'Delete this file from the device?')
        if not DIALOG.yesno(job.get('name', common.NAME), question):
            return
    try:
        if job_id:
            client.cmd(cmd, id=job_id)
        else:
            client.cmd(cmd)
    except client.ServiceDown as exc:
        return DIALOG.ok(common.NAME, str(exc))
    xbmc.executebuiltin('Container.Refresh')


# ======================================================================= progress window

def now_lines(job):
    """The name and size lines of the progress window; for a disc with which of its files is coming down.

    Each fits on one line in the skins: a wrapped one would push the last line, the reason, out of view.
    """
    size = '%s of %s  ·  %d%%' % (common.human_gb(job.get('have', 0)), common.human_gb(job['size']),
                                  int(job.get('have', 0) * 100.0 / (job['size'] or 1)))
    parts = job.get('parts') or []
    if len(parts) < 2 or not job.get('now'):
        return [short(job['name']), size]
    now = job['now'].split(', part ')[0]
    return ['%s  ·  %s' % (short(plain_name(job['name']), max(12, 41 - len(now))), now),
            '%s  ·  file %d of %d' % (size, min(job['files_done'] + 1, len(parts)), len(parts))]


def progress_window(job_id=None):
    dlg = xbmcgui.DialogProgress()
    dlg.create('Download progress', 'Connecting...')
    monitor = xbmc.Monitor()
    finished_at = None
    try:
        while not dlg.iscanceled() and not monitor.abortRequested():
            try:
                jobs = discs.combine(client.status(wait=2)['jobs'], time.time())
            except client.ServiceDown as exc:
                dlg.update(0, str(exc))
                xbmc.sleep(1000)
                continue
            job = None
            if job_id:
                job = discs.find(jobs, job_id)
            if job is None or (job['status'] != 'downloading' and not job_id):
                job = next((j for j in jobs if j['status'] == 'downloading'), job)
            if job is None:
                dlg.update(100, 'Nothing is downloading right now.')
                xbmc.sleep(1500)
                break
            size = job['size'] or 1
            have = job.get('have', 0)
            pct = int(have * 100.0 / size)
            queued = len([j for j in jobs if j['status'] == 'queued'])
            st = job['status']
            if st == 'done':
                lines = [short(job['name']), '[COLOR springgreen]Finished[/COLOR]  ·  %s' % common.human_gb(size),
                         job['dest']]
                pct = 100
                finished_at = finished_at or time.time()
            elif st == 'downloading':
                speed = job.get('speed') or 0
                lines = now_lines(job) + [
                    ('%s  ·  %s  ·  %s left' % (common.human_speed(speed), conns_text(job), common.human_eta(job.get('eta'))))
                    if speed else 'Starting...  ·  %s' % conns_text(job)]
            else:
                lines = [short(job['name']), '%s  ·  %d%%' % (st.capitalize(), pct), job.get('error') or '']
            if queued and len(lines) >= 3:
                lines[2] += '  ·  %d more waiting' % queued
            lines = [l for l in lines if l][:3]
            if st == 'downloading' and job.get('note'):
                lines.append('[COLOR orange]%s[/COLOR]' % job['note'])     # why it's slow or waiting
            elif st == 'downloading':
                # What a photo of this window needs to show when something is off.
                lines.append('[COLOR grey]Drive %.0f MB/s  ·  %d MB waiting to save  ·  %d reconnect%s[/COLOR]' % (
                    (job.get('write_speed') or 0) / 1048576.0, (job.get('buffered') or 0) // 1048576,
                    job.get('reconnects') or 0, '' if job.get('reconnects') == 1 else 's'))
            else:
                lines.append('[COLOR grey]Cancel only closes this window. The download keeps going.[/COLOR]')
            dlg.update(pct, '[CR]'.join(l for l in lines if l))
            if finished_at and time.time() - finished_at > 3:
                break
            xbmc.sleep(500)
    finally:
        dlg.close()


# ======================================================================= settings actions

def action_account():
    try:
        info = api().account_info()
    except ApiError as exc:
        return DIALOG.ok('premiumize.me account', str(exc))
    until = info.get('premium_until')
    premium = time.strftime('%d %b %Y', time.localtime(until)) if until else 'not premium'
    used = info.get('limit_used')
    lines = ['Premium until: %s' % premium]
    if used is not None:
        lines.append('Fair use used: %d%%' % round(float(used) * 100))
    DIALOG.ok('premiumize.me account', '[CR]'.join(lines))


def action_pair():
    client_id = common.setting('oauth_client_id').strip()
    if not client_id:
        return DIALOG.ok('Pair this device', 'Enter an OAuth client ID first (Settings > Account > Advanced).')
    try:
        code = device_code(client_id)
    except ApiError as exc:
        return DIALOG.ok('Pair this device', str(exc))
    dlg = xbmcgui.DialogProgress()
    uri = code.get('verification_uri') or 'https://www.premiumize.me/device'
    dlg.create('Pair this device', 'On your phone, open[CR][B]%s[/B][CR]and enter [B]%s[/B]' % (uri, code['user_code']))
    expires = time.time() + int(code.get('expires_in') or 600)
    interval = int(code.get('interval') or 5)
    token = None
    try:
        while time.time() < expires and not dlg.iscanceled():
            left = max(0, expires - time.time())
            dlg.update(int(100 - left * 100 / 600), 'On your phone, open[CR][B]%s[/B][CR]and enter [B]%s[/B]' % (
                uri, code['user_code']))
            xbmc.sleep(interval * 1000)
            try:
                token = poll_device_token(client_id, code['device_code'])
            except ApiError as exc:
                return DIALOG.ok('Pair this device', str(exc))
            if token:
                break
    finally:
        dlg.close()
    if token:
        common.set_setting('oauth_token', token)
        common.notify('Paired with premiumize.me')


def action_unpair():
    common.set_setting('oauth_token', '')
    common.notify('Pairing removed')


def action_rd_pair():
    """Sign in to Real-Debrid with a code entered at real-debrid.com/device."""
    title = 'Sign in to Real-Debrid'
    try:
        code = realdebrid.device_code()
    except ApiError as exc:
        return DIALOG.ok(title, str(exc))
    site = (code.get('verification_url') or 'https://real-debrid.com/device').split('://')[-1]
    text = 'On your phone or computer, open[CR][B]%s[/B][CR]and enter the code  [B]%s[/B]' % (site, code['user_code'])
    total = max(60, int(code.get('expires_in') or 900))
    interval = max(2, int(code.get('interval') or 5))
    deadline = time.time() + total
    dlg = xbmcgui.DialogProgress()
    dlg.create(title, text)
    creds = token = None
    try:
        while time.time() < deadline and not dlg.iscanceled():
            dlg.update(int((total - (deadline - time.time())) * 100 / total), text)
            for _tick in range(interval * 4):           # wait, but react to Cancel quickly
                if dlg.iscanceled():
                    break
                xbmc.sleep(250)
            if dlg.iscanceled():
                break
            creds = realdebrid.poll_credentials(code['device_code'])
            if creds:
                token = realdebrid.device_token(creds['client_id'], creds['client_secret'], code['device_code'])
                break
        canceled = dlg.iscanceled()
    except ApiError as exc:
        dlg.close()
        return DIALOG.ok(title, str(exc))
    finally:
        dlg.close()
    if not token:
        if not canceled:
            DIALOG.ok(title, 'The code expired before it was entered. Try again.')
        return
    store = sources.SettingsStore()
    store.set('rd_client_id', creds['client_id'])
    store.set('rd_client_secret', creds['client_secret'])
    realdebrid.save_token(store, token)
    try:
        who = sources.rd().user().get('username') or 'your account'
    except ApiError:
        who = 'your account'
    common.notify('Signed in to Real-Debrid as %s' % who)
    xbmc.executebuiltin('Container.Refresh')


def action_rd_unpair():
    if not DIALOG.yesno('Real-Debrid', 'Sign out of Real-Debrid on this device?[CR]Downloads already on this '
                        'device stay. Unfinished Real-Debrid downloads can be resumed after you sign in again.',
                        nolabel='Cancel', yeslabel='Sign out'):
        return
    for key in sources.RD_KEYS:
        common.set_setting(key, '')
    common.notify('Signed out of Real-Debrid')
    xbmc.executebuiltin('Container.Refresh')


def action_rd_account():
    try:
        info = sources.rd().user()
    except ApiError as exc:
        return DIALOG.ok('Real-Debrid account', str(exc))
    lines = ['Signed in as %s' % (info.get('username') or '?')]
    left = int(info.get('premium') or 0)
    if info.get('type') == 'premium' and left > 0:
        lines.append('Premium until %s (%d days left)' % ((info.get('expiration') or '')[:10], left // 86400))
    else:
        lines.append('[COLOR orange]Not premium: Real-Debrid only serves downloads to premium accounts.[/COLOR]')
    DIALOG.ok('Real-Debrid account', '[CR]'.join(lines))


MIN_ADVISED = 8


def speedtest_advice(results, current):
    """Pick a connection count from [(connections, bytes/s)] and explain it."""
    top = max(sp for _n, sp in results)
    speeds = dict(results)
    # Keep at least 8 connections. On a free line 4 and 8 are equally fast, but
    # when the line is busy (other traffic, or a congested route to the server)
    # each connection gets less, and 8 got ~40% more than 4 (measured
    # 2026-12-11: 4 = 12-14 MB/s, 8 = 19.8, 12 and 16 no better). Among those
    # within 5% of the fastest, prefer the current setting, then the smallest.
    good = [n for n, sp in results if n >= MIN_ADVISED and sp >= top * 0.95]
    if not good:
        good = [max(results, key=lambda r: r[1])[0]]
    pick = current if current in good else min(good)
    if speeds.get(1, 0) >= top * 0.95:
        verdict = ("Even 1 connection reaches %d Mbit/s, so that is your line's limit right now."
                   % (top * 8 / 1e6))
    else:
        verdict = 'Fastest: %d connections, %d Mbit/s.' % (pick, speeds.get(pick, top) * 8 / 1e6)
    if current < MIN_ADVISED <= pick:
        verdict += ' At least %d keeps downloads faster when the line is busy.' % MIN_ADVISED
    return pick, verdict


def drive_verdict(avg, pause):
    """Plain-language reading of a drive test (average bytes/s, longest pause in s)."""
    mbs = avg / 1048576.0
    if mbs < 15 or pause > 10:
        return ('This drive is too slow for fast downloads: downloads can only go as fast as it saves '
                '(about %.0f MB/s). A USB 3 SSD or hard drive saves 100+ MB/s.' % mbs)
    if mbs < 35:
        return ('This drive keeps up with about %.0f MB/s (%d Mbit/s). Faster downloads would wait for it.'
                % (mbs, mbs * 8.39))
    return 'This drive is fast enough for your line.'


def action_drivetest():
    """Write a test file to the download folder's drive and report its real speed."""
    folder = ensure_root()
    if not folder:
        return
    resume_after = False
    try:
        jobs = client.status(wait=2)['jobs']
        if any(j['status'] == 'downloading' for j in jobs):
            if not DIALOG.yesno('Test drive speed', 'Pause downloads during the test so they don\'t '
                                'skew the result? They resume afterwards.'):
                return
            client.cmd('pause_all')
            resume_after = True
    except client.ServiceDown:
        pass
    test = storage.WriteTest(folder)
    test.start()
    dlg = xbmcgui.DialogProgress()
    dlg.create('Test drive speed', 'Writing a test file to %s...' % folder)
    try:
        while not test.finished:
            elapsed, total, avg, now, pause = test.stats()
            stopping = dlg.iscanceled() or test.stop_flag
            if stopping:
                test.stop_flag = True
            line2 = ('Waiting for the drive to finish its last write...' if stopping else
                     'Now %.1f MB/s  ·  average %.1f MB/s' % (now / 1048576.0, avg / 1048576.0))
            dlg.update(int(min(100, max(elapsed / test.seconds, total / float(test.limit)) * 100)),
                       '%s written in %ds[CR]%s[CR]Longest pause so far: %ds' % (
                           common.human_size(total), elapsed, line2, pause))
            xbmc.sleep(500)
    finally:
        dlg.close()
        if resume_after:
            try:
                client.cmd('resume_all')
            except client.ServiceDown:
                pass
    if test.error is not None:
        return DIALOG.ok('Test drive speed', storage.check_writable(folder) or 'The test failed: %s' % test.error)
    elapsed, total, avg, _now, pause = test.stats()
    DIALOG.ok('Test drive speed', 'Saved %s in %ds: average %.1f MB/s, longest pause %ds.[CR]%s' % (
        common.human_size(total), elapsed, avg / 1048576.0, pause, drive_verdict(avg, pause)))


# ======================================================================= deleting (device and cloud together)

def _plural(n, word):
    return '%d %s%s' % (n, word, '' if n == 1 else 's')


def _local_jobs(jobs, ids=None, prefix=None):
    """Downloads of these cloud files: (finished and on the drive, unfinished, finished but file gone)."""
    hit = [j for j in jobs.values()
           if (ids is not None and j['id'] in ids) or (prefix and j['id'].startswith(prefix))]
    done = [j for j in hit if j['status'] == 'done' and os.path.exists(j['dest'])]
    unfinished = [j for j in hit if j['status'] != 'done']
    gone = [j for j in hit if j['status'] == 'done' and not os.path.exists(j['dest'])]
    return done, unfinished, gone


def _remove_local(done, unfinished, gone=()):
    for job in done:
        client.cmd('delete_local', id=job['id'])     # the file, its subtitles and empty folders
    if unfinished:                                   # together, so that none starts as another stops
        client.cmd('cancel', ids=[j['id'] for j in unfinished])      # deletes the partial files
    for job in gone:
        client.cmd('forget', id=job['id'])


def _pm_cleanup_folder(prem, folder_id, removing):
    """The premiumize folder to delete along with the files in ``removing``, or None.

    Only when no video and no folder other than a subtitles folder would be
    left in it, and never the top level of the cloud.
    """
    if not folder_id:
        return None
    listing = prem.folder_list(folder_id)
    if not listing.get('parent_id'):
        return None                         # the top level of the cloud
    for e in listing.get('content') or []:
        if e['id'] in removing:
            continue
        if e.get('type') == 'folder':
            if e['name'].lower() not in SUBS_FOLDERS:
                return None
        elif common.is_video(e['name'], e.get('mime_type')):
            return None
    return listing


def _pm_file_ids(prem, folder_id):
    ids = set()
    for e in prem.folder_list(folder_id).get('content') or []:
        if e.get('type') == 'folder':
            ids |= _pm_file_ids(prem, e['id'])
        else:
            ids.add(e['id'])
    return ids


def _cloud_gone(exc):
    return getattr(exc, 'code', None) == 'not_found'


def action_delete():
    """Delete one file from this device and from the cloud together (asks first)."""
    file_id, name = ARGS['id'], ARGS.get('name') or ARGS['id']
    jobs = client.jobs_by_id(wait=3)
    disc = (jobs.get(file_id) or {}).get('disc')
    if disc:
        ARGS['root'] = disc['root']
        return action_delete_disc()         # one stream alone would leave a broken disc
    if realdebrid.is_rd(file_id):
        return _delete_rd_file(file_id, name, jobs)
    return _delete_pm_file(file_id, name, jobs)


def _delete_pm_file(file_id, name, jobs):
    title = 'Delete'
    done, unfinished, gone = _local_jobs(jobs, ids={file_id})
    prem = api()
    in_cloud, folder, subs = True, None, set()
    for job in done + unfinished:
        subs.update(s['id'] for s in job.get('subs') or [])
    try:
        folder_id = prem.item_details(file_id).get('folder_id')
    except ApiError as exc:
        if not _cloud_gone(exc):
            return DIALOG.ok(title, str(exc))
        in_cloud, folder_id = False, None
    if in_cloud and folder_id:
        try:
            entries, extra = folder_with_subs(prem, folder_id)
            subs.update(s['id'] for s in subtitles_for(name, entries, extra))
            folder = _pm_cleanup_folder(prem, folder_id, subs | {file_id})
        except ApiError as exc:
            common.log('could not check the folder of %s: %s' % (name, exc))
    if done and in_cloud:
        lines = ['Delete "%s" from this device and from your premiumize cloud?' % short(name)]
    elif done:
        lines = ['Delete "%s" from this device? It is no longer in your premiumize cloud.' % short(name)]
    elif in_cloud:
        lines = ['Delete "%s" from your premiumize cloud?' % short(name)]
    else:
        _remove_local(done, unfinished, gone)
        xbmc.executebuiltin('Container.Refresh')
        return DIALOG.ok(title, '"%s" is no longer in your premiumize cloud.' % short(name))
    if folder:
        lines.append('Its folder "%s" goes too: no other video is left in it.' % short(folder.get('name') or ''))
    elif in_cloud and subs:
        lines.append('Its subtitles go too.')
    if unfinished:
        lines.append('[COLOR orange]Its unfinished download is cancelled.[/COLOR]')
    if not DIALOG.yesno(title, '[CR]'.join(lines), nolabel='Keep', yeslabel='Delete'):
        return
    if in_cloud:
        try:
            if folder:
                prem.delete_folder(folder.get('folder_id') or folder_id)
            else:
                prem.delete_item(file_id)
                for sub_id in subs:
                    try:
                        prem.delete_item(sub_id)
                    except ApiError:
                        pass
        except ApiError as exc:
            if not _cloud_gone(exc):
                return DIALOG.ok(title, '%s[CR]Nothing was deleted from this device.' % exc)
    _remove_local(done, unfinished, gone)
    common.notify('Deleted: %s' % short(name))
    xbmc.executebuiltin('Container.Refresh')


def _delete_rd_file(file_id, name, jobs):
    """A downloaded Real-Debrid file: Real-Debrid can only delete its whole torrent."""
    title = 'Delete'
    tid = realdebrid.split_id(file_id)[0]
    prefix = realdebrid.item_id(tid, 0)[:-1]
    done, _unf, gone = _local_jobs(jobs, ids={file_id})
    all_done, unfinished, _gone = _local_jobs(jobs, prefix=prefix)
    others = [j for j in all_done if j['id'] != file_id]
    try:
        info = sources.rd().torrent_info(tid)
        in_cloud = True
    except ApiError as exc:
        if not _cloud_gone(exc):
            return DIALOG.ok(title, str(exc))
        info, in_cloud = {}, False
    files = len(info.get('links') or [])
    if done and in_cloud:
        lines = ['Delete "%s" from this device and its torrent from Real-Debrid?' % short(name)]
    elif done:
        lines = ['Delete "%s" from this device? Its torrent is no longer on Real-Debrid.' % short(name)]
    elif in_cloud:
        lines = ['Delete the torrent "%s" from Real-Debrid?' % short(info.get('filename') or name)]
    else:
        _remove_local(done, [], gone)
        xbmc.executebuiltin('Container.Refresh')
        return DIALOG.ok(title, '"%s" is no longer on Real-Debrid.' % short(name))
    if in_cloud and files > 1:
        lines.append('Real-Debrid deletes whole torrents: all %d files of "%s" go from Real-Debrid.' % (
            files, short(info.get('filename') or '')))
    if others:
        lines.append('%s from it already on this device %s.' % (
            _plural(len(others), 'other file'), 'stays' if len(others) == 1 else 'stay'))
    if unfinished:
        lines.append('[COLOR orange]%s from it %s cancelled.[/COLOR]' % (
            _plural(len(unfinished), 'unfinished download'), 'is' if len(unfinished) == 1 else 'are'))
    if not DIALOG.yesno(title, '[CR]'.join(lines), nolabel='Keep', yeslabel='Delete'):
        return
    if in_cloud:
        try:
            sources.rd().delete_torrent(tid)
        except ApiError as exc:
            if not _cloud_gone(exc):
                return DIALOG.ok(title, '%s[CR]Nothing was deleted from this device.' % exc)
    _remove_local(done, unfinished, gone)
    common.notify('Deleted: %s' % short(name))
    xbmc.executebuiltin('Container.Refresh')


def action_cloud_delete():
    """Delete a premiumize folder or a Real-Debrid torrent, and the copies downloaded from it."""
    kind, item_id, name = ARGS.get('kind'), ARGS['id'], ARGS.get('name', '')
    if kind == 'file':                      # menus from older versions
        return action_delete()
    jobs = client.jobs_by_id(wait=3)
    if kind == 'torrent':
        done, unfinished, gone = _local_jobs(jobs, prefix=realdebrid.item_id(item_id, 0)[:-1])
        what, where, title = 'the torrent "%s" and all its files' % short(name), 'Real-Debrid', 'Delete from Real-Debrid'
    else:
        try:
            ids = _pm_file_ids(api(), item_id)
        except ApiError as exc:
            if not _cloud_gone(exc):
                return DIALOG.ok('Delete from premiumize cloud', str(exc))
            ids = set()
        done, unfinished, gone = _local_jobs(jobs, ids=ids)
        what, where, title = ('the folder "%s" and everything in it' % short(name), 'your premiumize cloud',
                              'Delete from premiumize cloud')
    lines = ['Permanently delete %s from %s?' % (what, where)]
    if done:
        lines.append('%s downloaded from it to this device %s deleted too.' % (
            _plural(len(done), 'file'), 'is' if len(done) == 1 else 'are'))
    if unfinished:
        lines.append('[COLOR orange]%s from it %s cancelled.[/COLOR]' % (
            _plural(len(unfinished), 'unfinished download'), 'is' if len(unfinished) == 1 else 'are'))
    if not DIALOG.yesno(title, '[CR]'.join(lines), nolabel='Keep', yeslabel='Delete'):
        return
    try:
        if kind == 'torrent':
            sources.rd().delete_torrent(item_id)
        else:
            api().delete_folder(item_id)
    except ApiError as exc:
        if not _cloud_gone(exc):
            return DIALOG.ok(title, '%s[CR]Nothing was deleted from this device.' % exc)
    _remove_local(done, unfinished, gone)
    for root in set((j.get('disc') or {}).get('root') for j in done + unfinished + gone) - {None}:
        _remove_disc_folder(root)
    common.notify('Deleted from %s: %s' % ('Real-Debrid' if kind == 'torrent' else 'your cloud', short(name)))
    xbmc.executebuiltin('Container.Refresh')


def action_speedtest():
    """Measure this file's download speed with different connection counts (nothing is saved)."""
    file_id = ARGS['id']
    try:
        link = sources.resolve(file_id)[0]
    except ApiError as exc:
        return DIALOG.ok('Speed test', str(exc))
    counts = [1, 4, 8, 12, 16]
    seconds = 10
    # A running download shares the line with the test and skews every number.
    resume_after = False
    try:
        if any(j['status'] == 'downloading' for j in client.status(wait=2)['jobs']):
            if not DIALOG.yesno('Speed test', 'Pause downloads during the test so they don\'t '
                                'skew the result? They resume afterwards.'):
                return
            client.cmd('pause_all')
            resume_after = True
            xbmc.sleep(2000)            # let their connections close first
    except client.ServiceDown:
        pass
    dlg = xbmcgui.DialogProgress()
    dlg.create('Speed test', 'Testing %s...' % ARGS.get('name', ''))
    results = []
    try:
        for i, n in enumerate(counts):
            if dlg.iscanceled():
                break
            d = engine.Downloader(lambda refresh: link, engine.NullSink(), connections=n,
                                  max_buffer=max(32, common.setting_int('buffer_mb', 192)) * engine.MB)
            t = threading.Thread(target=d.run)
            t.daemon = True
            t.start()
            t0 = time.time()
            while t.is_alive() and time.time() - t0 < seconds and not dlg.iscanceled():
                xbmc.sleep(500)
                st = d.stats()
                done = (i + (time.time() - t0) / seconds) / len(counts)
                so_far = '   '.join('%d: %s' % (c, common.human_speed(sp)) for c, sp in results)
                dlg.update(int(done * 100), 'Now testing %d connection%s: %s[CR]%s' % (
                    n, 's' if n > 1 else '', common.human_speed(st['speed']), so_far))
            elapsed = time.time() - t0
            got = d.received
            d.stop()
            t.join(10)
            # Ignore the first second (connection setup) by using the moving speed when available.
            results.append((n, d.stats()['speed'] or got / max(elapsed, 0.1)))
    finally:
        dlg.close()
        if resume_after:
            try:
                client.cmd('resume_all')
            except client.ServiceDown:
                pass
    if not results:
        return
    # Each service has its own setting: they reach full speed with different counts.
    current = sources.connections_for(file_id)
    service = sources.service_name(file_id)
    summary = 'MB/s by connections:  ' + '   '.join('%d: %.1f' % (n, sp / 1048576.0) for n, sp in results)
    pick, verdict = speedtest_advice(results, current)
    if pick == current:
        DIALOG.ok('Speed test', '%s[CR]%s[CR]Keeping %d connections for %s.' % (summary, verdict, current, service))
    elif DIALOG.yesno('Speed test', '%s[CR]%s[CR]Switch %s from %d to %d connections?' % (
            summary, verdict, service, current, pick)):
        common.set_setting(sources.connections_key(file_id), str(pick))


# ======================================================================= router

def main():
    action = ARGS.get('action')
    try:
        if action is None:
            root()
        elif action == 'cloud':
            cloud()
        elif action == 'rd':
            rd_list()
        elif action == 'rd_torrent':
            rd_torrent()
        elif action == 'rd_download_all':
            action_rd_download_all()
        elif action == 'rd_status':
            action_rd_status()
        elif action == 'rd_pair':
            action_rd_pair()
        elif action == 'rd_unpair':
            action_rd_unpair()
        elif action == 'rd_account':
            action_rd_account()
        elif action == 'search':
            search()
        elif action == 'search_new':
            action_search_new()
        elif action == 'search_forget':
            action_search_forget()
        elif action == 'downloads':
            downloads()
        elif action == 'play':
            action_play()
        elif action == 'choose':
            action_choose()
        elif action == 'prebuffer':
            action_prebuffer()
        elif action == 'buffer_cancel':
            action_buffer_cancel()
        elif action == 'playdisc':
            action_playdisc()
        elif action == 'disc_film':
            action_disc_film()
        elif action == 'disc_titles':
            action_disc_titles()
        elif action == 'disc_menu':
            action_disc_menu()
        elif action == 'disc_job':
            action_disc_job()
        elif action == 'delete_disc':
            action_delete_disc()
        elif action == 'playsafe':
            action_playsafe()
        elif action == 'playjob':
            action_playjob()
        elif action == 'download':
            action_download()
        elif action == 'download_folder':
            action_download_folder()
        elif action == 'jobmenu':
            action_jobmenu()
        elif action == 'job':
            action_job()
        elif action == 'progress':
            progress_window(ARGS.get('id'))
        elif action == 'settings':
            common.addon().openSettings()
        elif action == 'storage':
            action_storage()
        elif action == 'choose_folder':
            choose_root()
        elif action == 'account':
            action_account()
        elif action == 'pair':
            action_pair()
        elif action == 'unpair':
            action_unpair()
        elif action == 'cloud_delete':
            action_cloud_delete()
        elif action == 'delete':
            action_delete()
        elif action == 'speedtest':
            action_speedtest()
        elif action == 'drivetest':
            action_drivetest()
        elif action == 'refreshrate':
            action_refreshrate()
    except client.ServiceDown as exc:
        log_failure(exc)
        DIALOG.ok(common.NAME, str(exc))
        if action in ('play', 'playjob'):
            cancel_resolve()
    except ApiError as exc:
        log_failure(exc)
        DIALOG.ok(common.NAME, str(exc))
        if action in ('play', 'playjob'):
            cancel_resolve()


if __name__ == '__main__':
    main()
