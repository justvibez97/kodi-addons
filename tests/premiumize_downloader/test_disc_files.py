# -*- coding: utf-8 -*-
"""What each file of a Blu-ray is, from its playlists: films, cuts, series, extras, 3D, decoys, damaged files.

python -I test_disc_files.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, '..', '..', 'plugin.video.premiumize.downloader', 'resources', 'lib', 'pmdl')]

import discs  # noqa: E402
from make_disc import AC3, DTSHD, HEVC, TRUEHD, mpls  # noqa: E402

FAILS = []
GB = 1024 ** 3
MB = 1024 ** 2


def check(got, want, what):
    print('  %s %s' % ('PASS' if got == want else 'FAIL', what))
    if got != want:
        print('       got  %r\n       want %r' % (got, want))
        FAILS.append(what)


def lines(rows):
    return [(discs.heading(dict(r, title=r['title'] and dict(r['title'], video=[]))), sorted(r['clips'])) for r in rows]


UHD = dict(video=(HEVC, 8, 2), audio=[(TRUEHD, 'eng'), (AC3, 'eng'), (AC3, 'fra')], subs=['eng', 'ara', 'fra', 'eng'],
           chapters=16)

print('1. A film with extras, a trailer, a logo and a menu')
sizes = {'00800': 62 * GB, '00010': 3 * GB, '00011': 200 * MB, '00001': 20 * MB, '00002': 90 * MB, '00099': 5 * MB}
lists = {'00800.mpls': mpls([('00800', 600, 600 + 9960)], **UHD),
         '00010.mpls': mpls([('00010', 0, 1450)], subs=['eng']),
         '00011.mpls': mpls([('00011', 0, 92)]),
         '00001.mpls': mpls([('00001', 0, 12)]),
         '00002.mpls': mpls([('00002', 0, 30)] * 50, menu=True)}
rows = discs.rows(sizes, lists)
check(lines(rows), [('Main film  ·  2h 46m', ['00800']), ('Extra 1  ·  24 min', ['00010']),
                    ('Short video 2  ·  1m 32s', ['00011']),
                    ('Menus, logos and short clips', ['00001', '00002', '00099'])], 'every file, named')
check([discs.heading(rows[0])] + discs.detail(rows[0], '62.0 GB').split('[CR]'), [
    'Main film  ·  2h 46m  ·  4K Dolby Vision', '62.0 GB  ·  English TrueHD, French  ·  00800.m2ts',
    'Subtitles: English, Arabic, French'], 'picture, sound and subtitles of the film')
check([discs.heading(rows[1])] + discs.detail(rows[1], '3.0 GB').split('[CR]'), [
    'Extra 1  ·  24 min  ·  1080p', '3.0 GB  ·  English Dolby Digital  ·  00010.m2ts', 'Subtitles: English'],
    'and of an extra')
many = discs.parse_playlist(mpls([('00800', 0, 60)], audio=[(TRUEHD, c) for c in ('eng', 'fra', 'deu', 'spa', 'ita')],
                                 subs=['eng', 'fra', 'deu', 'spa', 'ita', 'nld', 'swe', 'ara', 'jpn', 'eng']))
check((discs.sound(many), discs.subtitles(many)), ('English TrueHD, French, German +2',
      'English, French, German, Spanish, Italian +4'), 'many languages: as many as fit, and how many more')
check(rows[3]['bytes'], 115 * MB, 'size of the short clips together')

print('2. A film in many files, a longer decoy order, another cut and a camera angle')
parts = [('%05d' % (300 + i), 0, 900) for i in range(8)]
sizes = dict((c, 7 * GB) for c, _a, _b in parts)
sizes.update({'00400': 2 * GB, '00500': GB, '00050': 50 * MB})
lists = {'00800.mpls': mpls(parts, **UHD),
         '00801.mpls': mpls(parts[::-1], **dict(UHD, subs=['eng'])),
         '00802.mpls': mpls(parts[:6] + [('00400', 0, 600)], **UHD),
         '00803.mpls': mpls([('00500', 0, 700)], angles=['00050'])}
rows = discs.rows(sizes, lists)
check(lines(rows), [('Main film  ·  2h 00m', ['%05d' % (300 + i) for i in range(8)]),
                    ('Another cut of the film  ·  1h 40m', ['%05d' % (300 + i) for i in range(6)] + ['00400']),
                    ('Extra 1  ·  12 min', ['00050', '00500'])], 'grouped by what they belong to')
check(rows[0]['title']['id'], '00800', 'the playlist with more subtitles is taken for the film')

print('3. Series: a "play all" playlist, and one without')
sizes = dict(('0010%d' % i, 9 * GB) for i in range(4))
sizes['00200'] = 2 * GB
eps = {'0010%d.mpls' % i: mpls([('0010%d' % i, 0, 2600 + i)], subs=['eng']) for i in range(4)}
extra = {'00200.mpls': mpls([('00200', 0, 800)])}
want = [('Episode %d  ·  43 min' % (i + 1), ['0010%d' % i]) for i in range(4)] + [('Extra 1  ·  13 min', ['00200'])]
play_all = {'00001.mpls': mpls([('0010%d' % i, 0, 2600 + i) for i in range(4)], subs=['eng'])}
check(lines(discs.rows(sizes, dict(eps, **dict(extra, **play_all)))), want, 'with "play all"')
check(lines(discs.rows(sizes, dict(eps, **extra))), want, 'without')

print('4. 3D, a big file nothing mentions, and subtitles kept in a file of their own')
sizes = {'00800': 30 * GB, '00801': 12 * GB, '00900': GB, '00700': MB}
lists = {'00800.mpls': mpls([('00800', 0, 7000)], audio=[(DTSHD, 'eng')], sub_clips=[(4, '00700')], clips3d=['00801'])}
rows = discs.rows(sizes, lists, {'00800': 42 * GB})
check([(r['kind'], discs.heading(r), r['files']) for r in rows], [
    ('film', 'Main film  ·  1h 57m  ·  1080p', ['00800.m2ts', '00700.m2ts']),
    ('3d', '3D version of the film, second eye', ['00801.m2ts']),
    ('unknown', 'Unnamed video 00900', ['00900.m2ts']),
    ('3d', '3D version of the film', ['00800.ssif'])], 'told apart')

print('5. Files missing from the cloud, unreadable and damaged playlists')
good = mpls([('00800', 0, 7000)], **UHD)
sizes = {'00800': 30 * GB, '00001': MB}
rows = discs.rows(sizes, {'00800.mpls': good, '00900.mpls': mpls([('00901', 0, 9000)])})
check(rows[0]['title']['id'], '00800', 'a longer playlist whose file is not there is not the film')
rows = discs.rows(sizes, {'00800.mpls': b'MPLS0300' + b'\x01' * 300, '00801.mpls': b''})
check([(r['kind'], r['label'], r['clips']) for r in rows], [
    ('film', 'Largest video, probably the film', ['00800']),
    ('rest', 'Menus, logos and short clips', ['00001'])], 'without readable playlists: a guess, and it says so')
bad = 0
for n in range(len(good)):
    for data in (good[:n], good[:n] + b'\xff' + good[n + 1:]):
        try:
            discs.rows(sizes, {'00800.mpls': data})
        except Exception as exc:
            bad += 1
            print('       byte %d: %r' % (n, exc))
check(bad, 0, 'no damaged playlist breaks it (%d tried)' % (2 * len(good)))

print('\n%d FAILED: %s' % (len(FAILS), FAILS) if FAILS else '\nALL PASSED')
sys.exit(1 if FAILS else 0)
