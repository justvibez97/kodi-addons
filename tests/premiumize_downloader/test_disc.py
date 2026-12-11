# -*- coding: utf-8 -*-
"""Blu-ray disc folders: downloaded whole, one "Disc ready" notice, Play disc, deleted whole.

python -I test_disc.py WORKDIR
"""
import os
import shutil
import subprocess
import sys
import time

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

import xbmcaddon  # noqa: E402
import xbmcgui  # noqa: E402
import xbmcplugin  # noqa: E402
DL = os.path.join(WORK, 'dl')
xbmcaddon.SETTINGS.update(api_key='testkey', download_path=DL, connections=4, buffer_mb=64, subtitles='true',
                          max_concurrent=1, auto_retry='false', server_port=LOCAL_PORT, on_complete=0)
from pmdl import client, common, sources  # noqa: E402
from pmdl.manager import Manager  # noqa: E402
from pmdl.server import LocalServer  # noqa: E402
import default  # noqa: E402
import service  # noqa: E402

FAILS = []
DISC1 = 'Some.Movie.2020.COMPLETE.UHD.BLURAY-GRP'
DISC2 = 'Other.Film.2019.BLURAY-GRP'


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
    while mgr.events:
        kind, job = mgr.events.pop(0)
        service.announce(kind, job, service.xbmc.Player(), mgr.snapshot())


def settle():
    for _ in range(8):
        mgr.tick()
        time.sleep(0.25)


def asked():
    return xbmcgui.ASKED[-1][1] if xbmcgui.ASKED else ''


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

    print('\n1. "Download whole folder" on a disc folder fetches the whole disc')
    action(default.action_download_folder, id='fdisc', path=DISC1)
    check('the disc "%s"' % DISC1[:43] in asked() and 'Play disc' in asked(),
          'asked: %s' % asked().replace('[CR]', ' | '))
    small = ['BDMV/index.bdmv', 'BDMV/MovieObject.bdmv', 'BDMV/PLAYLIST/00000.mpls', 'BDMV/CLIPINF/00000.clpi',
             'BDMV/CLIPINF/00001.clpi', 'CERTIFICATE/id.bdmv']
    check(all(os.path.exists(os.path.join(root1, *p.split('/'))) for p in small),
          'index, playlist, clip info and certificate files are on the drive at once')
    js = jobs()
    check(sorted(k for k in js) == ['m2ts0', 'm2ts1'], 'only the two streams are queued: %s' % sorted(js))
    check(js['m2ts0']['dest'] == os.path.join(root1, 'BDMV', 'STREAM', '00000.m2ts'),
          'streams go into BDMV/STREAM: %s' % js['m2ts0']['dest'])
    check(js['m2ts0'].get('disc', {}).get('root') == root1 and js['m2ts0']['disc'].get('cloud_id') == 'fdisc',
          'each stream knows its disc')

    print('\n2. Disc incomplete: Downloads shows its progress; complete: one notice, "Play disc"')
    labels = [lab for lab, _u, _li in listing(default.downloads)]
    check(any('[disc' in lab and DISC1 in lab for lab in labels), 'disc progress entry: %s' % labels[:1])
    check(any(lab.endswith('00000.m2ts') and DISC1[:20] in lab for lab in labels), 'streams are labelled with the disc')
    check(wait_done(['m2ts0', 'm2ts1']), 'both streams downloaded')
    del xbmcgui.NOTES[:]
    announce_all()
    heads = [h for h, _m in xbmcgui.NOTES]
    check(heads == ['Disc ready: %s' % DISC1], 'one notice for the disc, none per stream: %s' % heads)
    items = listing(default.downloads)
    first = items[0]
    check(first[0] == '[B]Play disc:[/B] %s' % DISC1 and first[2].props.get('IsPlayable') == 'true'
          and 'action=playdisc' in first[1], 'first entry plays the disc: %s' % first[0])
    del xbmcplugin.RESOLVED[:]
    action(default.action_playdisc, root=root1, name=DISC1)
    path = xbmcplugin.RESOLVED[-1][1].path if xbmcplugin.RESOLVED else ''
    check(path == os.path.join(root1, 'BDMV', 'index.bdmv'), 'plays the disc index: %s' % path)

    print('\n3. The cloud folder offers "Play disc" once it is downloaded')
    rows = listing(default.cloud)
    menu = [c[0] for lab, _u, li in rows if lab == DISC1 for c in li.context]
    check('Play disc (downloaded)' in menu, 'folder menu: %s' % menu)

    print('\n4. Deleting one stream deletes the whole disc, from the drive and the cloud')
    action(default.action_delete, id='m2ts0', name='00000.m2ts')
    check(asked().startswith('Delete the disc "%s"' % DISC1[:43]), 'asked: %s' % asked().replace('[CR]', ' | '))
    settle()
    check(not os.path.exists(root1), 'disc folder gone from the drive')
    check(DISC1 not in pm_names('root'), 'disc folder gone from the cloud')
    check(not [j for j in jobs() if j.startswith('m2ts')], 'its downloads are gone from the list')

    print('\n5. Deleting a disc\'s cloud folder deletes the disc on the drive too')
    root2 = os.path.join(DL, DISC2)
    action(default.action_download_folder, id='fdisc2', path=DISC2)
    check(wait_done(['m2ts2']) and os.path.exists(os.path.join(root2, 'BDMV', 'index.bdmv')), 'second disc downloaded')
    action(default.action_cloud_delete, kind='folder', id='fdisc2', name=DISC2, path=DISC2)
    settle()
    check(not os.path.exists(root2) and DISC2 not in pm_names('root'), 'gone from the drive and the cloud')

    print('\n6. Ordinary folders are unchanged: only videos, with subtitles')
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
