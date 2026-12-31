# -*- coding: utf-8 -*-
"""Disc folders: choose what to download, follow it as one download, play it, change it, delete it.

python -I test_disc.py WORKDIR
"""
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader')
WORK = os.path.abspath(sys.argv[1])
PM_PORT, LOCAL_PORT = 52983, 52776

shutil.rmtree(WORK, ignore_errors=True)
os.makedirs(os.path.join(WORK, 'profile'))
VIDEO = os.path.join(WORK, 'stream.bin')
with open(VIDEO, 'wb') as f:
    f.write(os.urandom(10 * 1024 * 1024))
os.environ['PMDL_TEST_PROFILE'] = os.path.join(WORK, 'profile')
os.environ['PMDL_API_BASE'] = 'http://127.0.0.1:%d/api/' % PM_PORT
sys.path[:0] = [os.path.join(HERE, 'kodistub'), os.path.join(ADDON, 'resources', 'lib'), ADDON]
sys.argv = ['plugin://plugin.video.premiumize.downloader/', '1', '']

import xbmc  # noqa: E402
import xbmcaddon  # noqa: E402
import xbmcgui  # noqa: E402
import xbmcplugin  # noqa: E402
DL = os.path.join(WORK, 'dl')
xbmcaddon.SETTINGS.update(api_key='testkey', download_path=DL, connections=4, buffer_mb=64, subtitles='true',
                          max_concurrent=1, auto_retry='false', server_port=LOCAL_PORT, on_complete=0)
from pmdl import client, common, discs, sources  # noqa: E402
from pmdl.manager import Manager  # noqa: E402
from pmdl.server import LocalServer  # noqa: E402
import default  # noqa: E402
import service  # noqa: E402

FAILS = []
DISC1 = 'Some.Movie.2020.COMPLETE.UHD.BLURAY-GRP'
DISC2 = 'Other.Film.2019.BLURAY-GRP'
DVD = 'Old.Film.1999.DVD9-GRP'


def check(cond, what):
    print('  %s %s' % ('PASS' if cond else 'FAIL', what))
    if not cond:
        FAILS.append(what)


def action(fn, **args):
    default.ARGS.clear()
    default.ARGS.update(args)
    return fn()


def listing(fn, **args):
    del xbmcplugin.ITEMS[:]
    action(fn, **args)
    return [(li.getLabel(), u, li) for u, li, _f in xbmcplugin.ITEMS]


def jobs():
    return client.jobs_by_id(wait=1)


def wait_done(ids, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        mgr.tick()
        js = jobs()
        if all((js.get(i) or {}).get('status') == 'done' for i in ids):
            return True
        time.sleep(0.25)
    return False


def announce_all():
    events = [mgr.events.pop(0) for _ in range(len(mgr.events))]
    service.announce_all(events, service.xbmc.Player(), mgr.snapshot())


def rate(mbs):
    urllib.request.urlopen('http://127.0.0.1:%d/ctl?rate=%s' % (PM_PORT, mbs)).read()


def entries():
    return discs.combine(mgr.snapshot(), time.time())


def notes():
    out = list(xbmcgui.NOTES)
    del xbmcgui.NOTES[:]
    return out


class Window(xbmcgui.DialogProgress):
    """Keeps what the progress window shows, and closes after one look."""
    seen = []

    def update(self, percent, text=''):
        self.seen.append((percent, text))

    def iscanceled(self):
        return len(self.seen) > 0


def settle():
    for _ in range(8):
        mgr.tick()
        time.sleep(0.25)


def asked():
    return xbmcgui.ASKED[-1][1] if xbmcgui.ASKED else ''


def start_slowly(folder, name, job_id, choice=None):
    """Start a disc's download; back while its first file is part-way, with a temporary file next to it."""
    rate(0.5)
    if choice is not None:
        xbmcgui.SELECT.append(choice)
    action(default.action_download_folder, id=folder, path=name)
    settle()
    job = jobs()[job_id]
    with open(job['part'] + '.ahead', 'wb') as f:       # as the engine makes when pieces arrive early
        f.write(b'x' * 1000)
    check(job['status'] == 'downloading' and os.path.exists(job['part']), 'part-way: %s' % job['status'])
    return job['part']


def pm_names(fid):
    try:
        return sorted(e['name'] for e in sources.pm().folder_list(fid)['content'])
    except Exception as exc:
        return 'gone (%s)' % getattr(exc, 'code', exc)


pm_mock = subprocess.Popen([sys.executable, '-I', os.path.join(HERE, 'mock_premiumize.py'), VIDEO, str(PM_PORT), '8'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.0)
mgr = srv = None
try:
    mgr = Manager()
    srv = LocalServer(mgr, 'tok', LOCAL_PORT)
    common.HOME.setProperty(common.PROP_PORT, str(srv.port))
    common.HOME.setProperty(common.PROP_TOKEN, 'tok')
    root1 = os.path.join(DL, DISC1)

    print('\n1. A disc folder: says what is on it, and "Film only" fetches just that')
    xbmcgui.SELECT.append(0)
    action(default.action_download_folder, id='fdisc', path=DISC1)
    head, options, _pre = xbmcgui.LISTS[-1]
    check([o[0] for o in options] == ['Film only  ·  2h 01m  ·  4K HDR10', 'Whole disc', 'Choose files...'], 'choices: %s' % options)
    check(options[0][1] == '10.0 MB  ·  English TrueHD, French  ·  00000.m2ts[CR]Subtitles: English, Arabic',
          'the film: %s' % options[0][1])
    check('Some Movie (2020)' in head and 'free' in head, 'which disc, and the free space: %s' % head)
    small = ['BDMV/index.bdmv', 'BDMV/MovieObject.bdmv', 'BDMV/PLAYLIST/00000.mpls', 'BDMV/CLIPINF/00000.clpi',
             'BDMV/CLIPINF/00001.clpi', 'CERTIFICATE/id.bdmv']
    check(all(os.path.exists(os.path.join(root1, *p.split('/'))) for p in small),
          'index, playlist, clip info and certificate files are on the drive at once')
    js = jobs()
    check(sorted(js) == ['m2ts0'], 'only the film is queued: %s' % sorted(js))
    check(js['m2ts0']['dest'] == os.path.join(root1, 'BDMV', 'STREAM', '00000.m2ts'),
          'it goes into BDMV/STREAM: %s' % js['m2ts0']['dest'])
    del xbmcgui.NOTES[:]
    check(wait_done(['m2ts0']), 'downloaded')
    announce_all()
    heads = [h for h, _m in notes()]
    check(heads == ['Download ready: %s' % DISC1], 'one notice: %s' % heads)

    print('\n2. The film plays from its own playlist, not the menus')
    rows = listing(default.downloads)
    check([r[0] for r in rows] == ['[B]Play:[/B] %s' % DISC1] and 'action=disc_film' in rows[0][1],
          'one entry: %s' % [r[0] for r in rows])
    del xbmc.BUILTINS[:]
    action(default.action_disc_film, root=root1, name=DISC1)
    check(any('title=00000.mpls' in b and b.startswith('PlayMedia') for b in xbmc.BUILTINS), 'plays: %s' % xbmc.BUILTINS)
    action(default.action_playdisc, root=root1, name=DISC1, title='00000.mpls')
    path = xbmcplugin.RESOLVED[-1][1].path
    check(path == 'bluray://%s/BDMV/PLAYLIST/00000.mpls' % urllib.parse.quote(os.path.join(root1, ''), safe=''),
          'the address Kodi uses for a playlist of a disc: %s' % path)
    menu = [c[0] for lab, _u, li in listing(default.cloud) if lab == DISC1 for c in li.context]
    check('Play (downloaded)' in menu, 'the cloud folder offers it too: %s' % menu)

    print('\n3. "Add or remove files": what is there is ticked; more can come, and go again')
    xbmcgui.MULTI.append([0, 1])
    action(default.action_download_folder, id='fdisc', path=DISC1, pick='files')
    head, options, ticked = xbmcgui.LISTS[-1]
    check([o[0] for o in options] == [
        'Main film  ·  2h 01m  ·  4K HDR10  [COLOR springgreen](downloaded)[/COLOR]', 'Extra 1  ·  25 min  ·  1080p',
        'Menus, logos and short clips'], 'every file, named: %s' % options)
    check(ticked == [0], 'the film is ticked: %s' % ticked)
    said = asked()
    check('Download 1 of 3 items' in said and '(10.0 MB)' in said, 'asks about the new one only: %s' % said)
    check(sorted(jobs()) == ['m2ts0', 'm2ts1'] and wait_done(['m2ts1']), 'the extra came along')
    videos = [f[0] for f in discs.playable(root1)]
    check(videos == ['Main film  ·  2h 01m  ·  4K HDR10', 'Extra 1  ·  25 min  ·  1080p'], 'both can be picked to play: %s' % videos)
    before = len(xbmcgui.ASKED)
    xbmcgui.MULTI.append([0])
    action(default.action_download_folder, id='fdisc', path=DISC1, pick='files')
    said, told = asked(), notes()
    check('1 file you left out is already in Downloads' in said and len(xbmcgui.ASKED) == before + 1,
          'asks about that only: %s' % said)
    check(told and told[-1][1] == '1 file removed from this device.', 'and told: %s' % told[-1:])
    settle()
    left = sorted(os.listdir(os.path.join(root1, 'BDMV', 'STREAM')))
    check(sorted(jobs()) == ['m2ts0'] and left == ['00000.m2ts'], 'only the extra went: %s' % left)
    check('fdisc' in [e['id'] for e in sources.pm().folder_list('root')['content']], 'the cloud keeps the disc')

    print('\n4. The whole disc is one download, everywhere it shows')
    action(default.action_disc_job, root=root1, cmd='cancel')
    settle()
    check(not os.path.exists(root1) and not jobs(), 'cancelled: gone from the drive')
    check(DISC1 in pm_names('root'), 'and still in the cloud')
    rate(0.5)
    xbmcgui.SELECT.append(1)
    action(default.action_download_folder, id='fdisc', path=DISC1)
    del xbmcgui.NOTES[:]
    settle()
    check(sorted(jobs()) == ['m2ts0', 'm2ts1', 'm2tslogo'], 'three files queued: %s' % sorted(jobs()))
    rows = listing(default.downloads)
    check(len(rows) == 2 and '[downloading' in rows[1][0] and rows[1][0].endswith(DISC1),
          'Downloads has one line for it: %s' % [r[0] for r in rows])
    one = entries()
    check(len(one) == 1 and one[0]['size'] == 20 * 1024 * 1024 + 8000 and one[0]['speed'] > 0
          and one[0]['eta'] > (one[0]['size'] - one[0]['have']) / one[0]['speed'] * 0.99,
          'size, speed and time left are of the whole disc: %s of %s, %ds left' % (
              one[0]['have'], one[0]['size'], one[0]['eta'] or 0))
    _pct, head, text = service.bar_text(one)
    check(text.startswith(DISC1) and 'of 20.0 MB' in text and 'more)' not in text, 'corner bar: %s | %s' % (head, text))
    listing(default.root)
    summary = [li.getLabel2() for lab, _u, li in listing(default.root) if lab == 'Downloads']
    check(summary and summary[0].startswith('1 active'), 'main menu: %s' % summary)
    real, xbmcgui.DialogProgress = xbmcgui.DialogProgress, Window
    default.progress_window('disc:' + root1)
    xbmcgui.DialogProgress = real
    shown = Window.seen[0][1].split('[CR]')
    check(shown[0] == 'Some Movie (2020)  ·  Main film' and shown[1].endswith('%  ·  file 1 of 3')
          and 'more waiting' not in shown[2], 'progress window: %s' % ' | '.join(shown))
    long = dict(one[0], name='A.Very.Long.Name.Without.A.Year.COMPLETE.UHD.BLURAY-GROUP', size=74.9e9, have=65.5e9)
    for now in ('Main film, part 1 of 2', 'Unnamed video 00900', 'Menus, logos and short clips'):
        lines = default.now_lines(dict(long, now=now))
        check(max(len(l) for l in lines) <= 46, 'each fits on one line: %s' % ' | '.join(lines))

    print('\n5. Pause, resume and start act on the whole disc')
    action(default.action_disc_job, root=root1, cmd='pause')
    settle()
    check(set(j['status'] for j in jobs().values()) == {'paused'} and not mgr.active(), 'all paused, nothing runs')
    actions = [a[0] for a in default.disc_actions(entries()[0])]
    check(actions[:2] == ['Resume', 'Play film now'], 'menu: %s' % actions)
    action(default.action_disc_job, root=root1, cmd='start_now')
    settle()
    check(jobs()['m2ts0']['status'] == 'downloading' and jobs()['m2ts1']['status'] == 'queued', 'started again, film first')
    action(default.action_job, cmd='pause_all')
    settle()
    action(default.action_disc_job, root=root1, cmd='resume')
    rate(8)
    check(wait_done(['m2ts0', 'm2ts1', 'm2tslogo']), 'resumed to the end')
    announce_all()
    heads = [h for h, _m in notes()]
    check(heads == ['Disc ready: %s' % DISC1], 'one notice for the disc: %s' % heads)
    first = listing(default.downloads)[0]
    check(first[0] == '[B]Play disc:[/B] %s' % DISC1 and first[2].props.get('IsPlayable') == 'true'
          and 'action=playdisc' in first[1], 'whole: plays like a disc: %s' % first[0])
    action(default.action_playdisc, root=root1, name=DISC1)
    check(xbmcplugin.RESOLVED[-1][1].path == os.path.join(root1, 'BDMV', 'index.bdmv'), 'from its index')

    print('\n6. Discs queued by 1.2.7 become one entry too, whole and playable')
    for j in mgr.jobs.values():
        j['disc'] = dict((k, j['disc'][k]) for k in ('rel', 'name', 'cloud_id', 'service', 'root'))
    rows = listing(default.downloads)
    check([r[0] for r in rows] == ['[B]Play disc:[/B] %s' % DISC1], 'one entry: %s' % [r[0] for r in rows])
    mgr.jobs['m2ts1'].update(status='paused')
    action(default.action_job, cmd='clear_finished')
    check(len(jobs()) == 3, '"Clear finished" keeps the finished files of an unfinished disc')
    mgr.jobs['m2ts1'].update(status='done')

    print('\n7. Deleting one stream deletes the whole disc, from the drive and the cloud, also while it downloads')
    action(default.action_disc_job, root=root1, cmd='cancel')
    settle()
    part = start_slowly('fdisc', DISC1, 'm2ts0', choice=1)
    action(default.action_delete, id='m2ts0', name='00000.m2ts')
    check(asked().startswith('Delete the disc "%s"' % DISC1[:43]), 'asked: %s' % asked().replace('[CR]', ' | '))
    settle()
    check(not mgr.active() and not os.path.exists(part) and not os.path.exists(root1), 'disc folder gone from the drive')
    check(DISC1 not in pm_names('root'), 'disc folder gone from the cloud')
    check(not [j for j in jobs() if j.startswith('m2ts')], 'its downloads are gone from the list')

    print('\n8. A disc with nothing to leave out just asks; its cloud folder takes the drive copy along')
    root2 = os.path.join(DL, DISC2)
    part = start_slowly('fdisc2', DISC2, 'm2ts2')
    action(default.action_disc_job, root=root2, cmd='cancel')
    settle()
    check(not os.path.exists(part + '.ahead') and not os.path.exists(root2) and not jobs(), 'cancelled part-way: nothing left')
    check(DISC2 in pm_names('root'), 'and still in the cloud')
    rate(8)
    lists = len(xbmcgui.LISTS)
    action(default.action_download_folder, id='fdisc2', path=DISC2)
    check(len(xbmcgui.LISTS) == lists and 'Other Film (2019)' in asked(), 'asked: %s' % asked().replace('[CR]', ' | '))
    check(wait_done(['m2ts2']) and os.path.exists(os.path.join(root2, 'BDMV', 'index.bdmv')), 'second disc downloaded')
    action(default.action_cloud_delete, kind='folder', id='fdisc2', name=DISC2, path=DISC2)
    settle()
    check(not os.path.exists(root2) and DISC2 not in pm_names('root'), 'gone from the drive and the cloud')

    print('\n9. A DVD comes whole; when its files fail there is one notice')
    rate(0.5)
    action(default.action_download_folder, id='fdvd', path=DVD)
    check(sorted(jobs()) == ['vob0', 'vob1'] and len(entries()) == 1, 'one entry for its files: %s' % sorted(jobs()))
    settle()
    sources.pm().delete_folder('fdvd')
    for job_id in list(mgr.runners):
        mgr._links.pop(job_id, None)
    action(default.action_disc_job, root=os.path.join(DL, DVD), cmd='pause')
    settle()
    del mgr.events[:], xbmcgui.NOTES[:]
    action(default.action_disc_job, root=os.path.join(DL, DVD), cmd='resume')
    for _ in range(40):
        settle()
        announce_all()
        if entries()[0]['status'] == 'failed':
            break
    told = notes()
    check([h for h, _m in told] == ['Download failed: %s' % DVD], 'one notice: %s' % told)
    action(default.action_disc_job, root=os.path.join(DL, DVD), cmd='cancel')
    settle()
    check(not jobs() and not os.path.exists(os.path.join(DL, DVD)), 'cancelled and gone')
    rate(8)

    print('\n10. A small file cut off on the way is fetched again, never kept short')
    cut = socket.create_server(('127.0.0.1', 0))
    sent = []

    def answer():
        for body in (b'half', b'half', b'whole file'):
            conn = cut.accept()[0]
            conn.recv(4096)
            conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 10\r\nConnection: close\r\n\r\n' + body)
            conn.close()
            sent.append(body)

    threading.Thread(target=answer, daemon=True).start()
    small = os.path.join(WORK, 'small', 'index.bdmv')
    default.fetch_small('http://127.0.0.1:%d/' % cut.getsockname()[1], small)
    with open(small, 'rb') as f:
        check(f.read() == b'whole file' and len(sent) == 3 and os.listdir(os.path.dirname(small)) == ['index.bdmv'],
              'whole after %d tries' % len(sent))
    cut.close()

    print('\n11. Ordinary folders are unchanged: only videos, with subtitles')
    action(default.action_download_folder, id='ftm', path='Movies/Test.Movie.2026.720p')
    check(sorted(jobs()) == ['v1'] and not jobs()['v1'].get('disc'), 'one video, no disc: %s' % sorted(jobs()))
    action(default.action_job, cmd='cancel', id='v1')
finally:
    if mgr:
        mgr.shutdown()
    if srv:
        srv.stop()
    pm_mock.terminate()

print('\n%d FAILED: %s' % (len(FAILS), FAILS) if FAILS else '\nALL PASSED')
sys.exit(1 if FAILS else 0)
