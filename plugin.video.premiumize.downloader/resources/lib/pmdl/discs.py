# -*- coding: utf-8 -*-
"""Blu-ray and DVD disc folders: what each file on them is, and a disc's downloads as one entry.

A Blu-ray names its videos 00000.m2ts, 00001.m2ts... What they are stands in the
disc's playlists (BDMV/PLAYLIST/*.mpls): which files make up the film and in
which order, how long each video is, its resolution, and the languages of its
sound and subtitles (both are inside the .m2ts files). ``rows`` turns that into
a list a viewer can choose from.

No Kodi imports. The file format follows libbluray's mpls_parse.c.
"""
import collections
import functools
import os
import re
import struct

LONG = 15 * 60          # seconds: an episode or a film is at least this long
SHORT = 60              # below this it's a logo, a warning or a menu background
BIG = 200 * 1024 * 1024  # a file no playlist mentions is worth a line of its own from this size

VIDEO = {0x01: 'MPEG-1', 0x02: 'MPEG-2', 0x1b: 'H.264', 0x24: 'HEVC', 0xea: 'VC-1'}
FORMAT = {1: '480i', 2: '576i', 3: '480p', 4: '1080i', 5: '720p', 6: '1080p', 7: '576p', 8: '4K'}
RANGE = {1: 'HDR10', 2: 'Dolby Vision'}
AUDIO = {0x03: 'MPEG', 0x04: 'MPEG', 0x80: 'PCM', 0x81: 'Dolby Digital', 0x82: 'DTS', 0x83: 'TrueHD',
         0x84: 'Dolby Digital Plus', 0x85: 'DTS-HD', 0x86: 'DTS-HD MA', 0xa1: 'Dolby Digital Plus', 0xa2: 'DTS-HD'}
HD_AUDIO = (0x80, 0x83, 0x84, 0x85, 0x86)
SUBPATH_3D = 8

LANGUAGES = {
    'eng': 'English', 'ara': 'Arabic', 'fra': 'French', 'fre': 'French', 'deu': 'German', 'ger': 'German',
    'spa': 'Spanish', 'ita': 'Italian', 'por': 'Portuguese', 'nld': 'Dutch', 'dut': 'Dutch', 'dan': 'Danish',
    'swe': 'Swedish', 'nor': 'Norwegian', 'nob': 'Norwegian', 'fin': 'Finnish', 'isl': 'Icelandic',
    'ice': 'Icelandic', 'jpn': 'Japanese', 'kor': 'Korean', 'zho': 'Chinese', 'chi': 'Chinese',
    'yue': 'Cantonese', 'cmn': 'Mandarin', 'tha': 'Thai', 'vie': 'Vietnamese', 'ind': 'Indonesian',
    'msa': 'Malay', 'may': 'Malay', 'hin': 'Hindi', 'tam': 'Tamil', 'tel': 'Telugu', 'ben': 'Bengali',
    'urd': 'Urdu', 'fas': 'Persian', 'per': 'Persian', 'tur': 'Turkish', 'heb': 'Hebrew', 'ell': 'Greek',
    'gre': 'Greek', 'rus': 'Russian', 'ukr': 'Ukrainian', 'pol': 'Polish', 'ces': 'Czech', 'cze': 'Czech',
    'slk': 'Slovak', 'slo': 'Slovak', 'hun': 'Hungarian', 'ron': 'Romanian', 'rum': 'Romanian',
    'bul': 'Bulgarian', 'hrv': 'Croatian', 'srp': 'Serbian', 'slv': 'Slovenian', 'est': 'Estonian',
    'lav': 'Latvian', 'lit': 'Lithuanian', 'cat': 'Catalan', 'lat': 'Latin', 'kat': 'Georgian',
}


# ------------------------------------------------------------------ reading a playlist

def _stream(data, pos):
    """((coding type, attributes), next position) of one entry of a playlist's stream table."""
    pos += 1 + data[pos]
    size = data[pos]
    return data[pos + 1:pos + 1 + size], pos + 1 + size


def _lang(raw):
    code = raw.decode('latin-1').strip('\x00 ').lower()
    return code if code.isalpha() else ''


def _streams(data, pos):
    """The video, sound and subtitle tracks from a play item's stream table."""
    n_video, n_audio, n_subs, n_menu, _sa, _sv, n_pip_subs = struct.unpack_from('>7B', data, pos + 4)
    pos += 16
    out = {'video': [], 'audio': [], 'subs': [], 'menu': n_menu > 0}
    for _ in range(n_video):
        a, pos = _stream(data, pos)
        hdr = a[2] >> 4 if a[0] == 0x24 and len(a) > 2 else 0
        out['video'].append((a[0], a[1] >> 4, hdr))
    for _ in range(n_audio):
        a, pos = _stream(data, pos)
        out['audio'].append((a[0], a[1] >> 4, _lang(a[2:5])))
    for i in range(n_subs + n_pip_subs):
        a, pos = _stream(data, pos)
        if i < n_subs:
            out['subs'].append(_lang(a[2:5] if a[0] == 0x92 else a[1:4]))
    return out


def _clips(data, pos, count):
    """The names of further files (camera angles) after a play item's first."""
    return [data[pos + 10 * i:pos + 10 * i + 5].decode('latin-1') for i in range(count)]


def _subpath(data, pos):
    """(type, file names, next position): files that play alongside the main ones."""
    end = pos + 4 + struct.unpack_from('>I', data, pos)[0]
    kind, count = data[pos + 5], data[pos + 9]
    pos += 10
    clips = []
    for _ in range(count):
        size = struct.unpack_from('>H', data, pos)[0]
        clips.append(data[pos + 2:pos + 7].decode('latin-1'))
        if data[pos + 14] & 1:          # several files
            clips += _clips(data, pos + 31, data[pos + 30] - 1)
        pos += 2 + size
    return kind, clips, end


def parse_playlist(data):
    """What an .mpls file plays, or None if it can't be read."""
    try:
        if data[:4] != b'MPLS':
            return None
        list_pos, mark_pos, ext_pos = struct.unpack_from('>3I', data, 8)
        n_items, n_sub = struct.unpack_from('>2H', data, list_pos + 6)
        pos = list_pos + 10
        items, extra, clips3d, longest, tracks = [], [], [], -1, None
        for _ in range(n_items):
            size = struct.unpack_from('>H', data, pos)[0]
            at = pos + 2
            clips = [data[at:at + 5].decode('latin-1')]
            start, stop = struct.unpack_from('>2I', data, at + 12)
            table = at + 32
            if data[at + 10] & 0x10:            # several camera angles
                clips += _clips(data, table + 2, data[table] - 1)
                table += 2 + 10 * max(0, data[table] - 1)
            items.append((tuple(clips), start, stop))
            if tracks is None or stop - start > longest:
                longest, tracks = stop - start, _streams(data, table)
            pos = at + size
        for _ in range(n_sub):
            kind, clips, pos = _subpath(data, pos)
            (clips3d if kind == SUBPATH_3D else extra).extend(clips)
        if ext_pos:
            clips3d += _clips_3d(data, ext_pos)
        n_marks = struct.unpack_from('>H', data, mark_pos + 4)[0] if mark_pos else 0
        chapters = sum(1 for i in range(n_marks) if data[mark_pos + 6 + 14 * i + 1] == 1)
    except (IndexError, struct.error, ValueError):
        return None
    if not items:
        return None
    main = [c for item in items for c in item[0]]
    out = {'items': items, 'clips': list(dict.fromkeys(main + extra)), 'chapters': chapters,
           'seconds': sum(stop - start for _c, start, stop in items) / 45000.0,
           'clips3d': [c for c in dict.fromkeys(clips3d) if c not in main]}
    out.update(tracks)
    return out


def _clips_3d(data, pos):
    """The files with a 3D film's second eye, from a playlist's extension data."""
    out = []
    try:
        for i in range(data[pos + 11] if struct.unpack_from('>I', data, pos)[0] else 0):
            id1, id2, start = struct.unpack_from('>2HI', data, pos + 12 + 12 * i)
            if (id1, id2) != (2, 2):
                continue
            at = pos + start + 6
            for _ in range(struct.unpack_from('>H', data, at - 2)[0]):
                kind, clips, at = _subpath(data, at)
                out += clips if kind == SUBPATH_3D else []
    except (IndexError, struct.error):
        pass
    return out


# ------------------------------------------------------------------ what each file is

def loops(title):
    """Whether a playlist repeats itself (a menu background, not a video to watch)."""
    return max(collections.Counter(title['items']).values()) > 2


def _rank(a, b):
    """Which of two titles is more likely the film: negative for a (libbluray's order)."""
    if a['seconds'] > 1800 and b['seconds'] > 1800:
        chapters = b['chapters'] - a['chapters']
        if min(a['chapters'], b['chapters']) < 2 and abs(chapters) > 5:
            return chapters
        for look in (lambda t: max([{8: 2, 6: 1, 4: 1}.get(v[1], 0) for v in t['video']] or [0]),
                     lambda t: max([{0x24: 2, 0x1b: 1, 0xea: 1}.get(v[0], 0) for v in t['video']] or [0]),
                     lambda t: any(track[0] in HD_AUDIO for track in t['audio'])):
            if look(a) != look(b):
                return 1 if look(b) > look(a) else -1
    if a['seconds'] != b['seconds']:
        return 1 if b['seconds'] > a['seconds'] else -1
    tracks = 2 * len(b['audio']) + len(b['subs']) - 2 * len(a['audio']) - len(a['subs'])
    return tracks or (1 if a['id'] > b['id'] else -1)


def titles_of(playlists, clips):
    """The disc's watchable playlists whose files are all among ``clips``, the film first."""
    out = []
    for name, data in playlists.items():
        t = parse_playlist(data)
        if t and not loops(t) and all(c in clips for c in t['clips']):
            t['id'] = os.path.splitext(name)[0].lower()
            out.append(t)
    return sorted(out, key=functools.cmp_to_key(_rank))


def _distinct(titles):
    """Without playlists that play the same files as a better one."""
    seen, out = set(), []
    for t in titles:
        key = frozenset(t['clips'])
        if key not in seen:
            seen.add(key)
            out.append(t)
    return out


def _pieces(title, titles):
    """The titles that ``title`` just plays one after the other ("play all"), or []."""
    whole = set(title['clips'])
    parts, covered = [], set()
    if len(whole) < 2:
        return []
    for t in sorted(titles, key=lambda t: -t['seconds']):
        own = set(t['clips'])
        if own < whole and not own & covered and t['seconds'] >= SHORT:
            parts.append(t)
            covered |= own
    if len(parts) < 2 or sum(t['seconds'] for t in parts) < 0.8 * title['seconds']:
        return []
    order = [c for item in title['items'] for c in item[0]]
    return sorted(parts, key=lambda t: min(order.index(c) if c in order else len(order) for c in t['clips']))


def _row(kind, label, clips, title=None, **more):
    return dict({'kind': kind, 'label': label, 'clips': list(clips), 'title': title}, **more)


def rows(sizes, playlists, sizes3d=None):
    """What is on a Blu-ray, one line for each thing a viewer may want or not.

    ``sizes``: {file number: bytes} of BDMV/STREAM/*.m2ts; ``playlists``: {name:
    content} of BDMV/PLAYLIST/*.mpls; ``sizes3d``: STREAM/SSIF/*.ssif. Every
    file is in at least one row, and a row lists every file it needs to play
    (two rows can share one). ``kind``: film, episode, version (extra scenes of
    another cut), extra, short, 3d, unknown, rest. ``bytes`` is the row's size.
    """
    titles = _distinct(titles_of(playlists, sizes))
    out, used = [], set()

    def add(row):
        out.append(row)
        used.update(row['clips'])

    if titles:
        film, others = titles[0], titles[1:]
        parts = [t for t in _pieces(film, others) if t['seconds'] >= LONG]
        alike = [t for t in others if t['seconds'] >= max(LONG, 0.6 * film['seconds'])
                 and not set(t['clips']) & set(film['clips'])]
        if len(parts) >= 2:                         # "play all" of a series: the episodes, one by one
            _episodes(parts, add)
        elif len(alike) >= 2 and film['seconds'] < 75 * 60:
            _episodes(sorted([film] + alike, key=lambda t: t['id']), add)
        else:
            add(_row('film', 'Main film', film['clips'], film))
        main = set(used)
        for t in others:                            # another cut: mostly the same files as the film
            new = [c for c in t['clips'] if c not in used]
            shared = sum(stop - start for clips, start, stop in t['items'] if clips[0] in main) / 45000.0
            if new and shared >= 0.5 * t['seconds']:
                add(_row('version', 'Another cut of the film', t['clips'], t))
        rest = sorted([t for t in others if not set(t['clips']) <= used and not _pieces(t, others)],
                      key=lambda t: -t['seconds'])
        n = 0
        for t in rest:
            if t['seconds'] < SHORT or set(t['clips']) <= used or (t['menu'] and t['seconds'] < 300):
                continue
            n += 1
            long = t['seconds'] >= 300
            add(_row('extra' if long else 'short', ('Extra %d' if long else 'Short video %d') % n, t['clips'], t))
    elif sizes:
        biggest = max(sizes, key=lambda c: sizes[c])
        add(_row('film', 'Largest video, probably the film', [biggest], guess=True))
    for c in sorted(set(sizes) - used):
        if sizes[c] >= BIG:
            add(_row('unknown', 'Unnamed video %s' % c, [c]))
    small = sorted(set(sizes) - used)
    if small:
        add(_row('rest', 'Menus, logos and short clips', small))
    for row in out:
        row['bytes'] = sum(sizes[c] for c in row['clips'])
        row['files'] = ['%s.m2ts' % c for c in row['clips']]
    if sizes3d:
        out.append(dict(_row('3d', '3D version of the film', []), bytes=sum(sizes3d.values()),
                        files=['%s.ssif' % c for c in sorted(sizes3d)]))
    _name_3d(out, titles)
    return out


def _name_3d(out, titles):
    """The file with a 3D film's second eye is only of use in 3D: say so."""
    eyes = set(c for t in titles for c in t['clips3d'])
    for row in out:
        if row['kind'] == 'unknown' and set(row['clips']) <= eyes:
            row.update(kind='3d', label='3D version of the film, second eye')


ICONS = {'film': 'DefaultMovies.png', 'version': 'DefaultMovies.png', 'episode': 'DefaultTVShows.png',
         'extra': 'DefaultVideo.png', 'short': 'DefaultVideo.png'}


def _episodes(titles, add):
    for i, t in enumerate(titles):
        add(_row('episode', 'Episode %d' % (i + 1), t['clips'], t))


def feature(found):
    """The rows most people want from a disc: the film, or a series' episodes."""
    return [r for r in found if r['kind'] in ('film', 'episode')]


def clock(seconds):
    if seconds < 600:
        return '%dm %02ds' % divmod(int(round(seconds)), 60)
    m = int(round(seconds / 60.0))
    return '%d min' % m if m < 60 else '%dh %02dm' % (m // 60, m % 60)


def _fit(names, width):
    """'English, Arabic +3': as many as fit on a line of a list."""
    names = list(dict.fromkeys(n for n in names if n))
    out = ''
    for i, name in enumerate(names):
        more = len(names) - i - 1
        longer = out + (', ' if out else '') + name
        if out and len(longer) + (4 if more else 0) > width:
            return '%s +%d' % (out, more + 1)
        out = longer
    return out


def picture(title):
    """'4K Dolby Vision', '1080p', or ''."""
    if not title or not title['video']:
        return ''
    best = max(title['video'], key=lambda v: (v[1] == 8, v[1] in (4, 6), v[2]))
    hdr = max(v[2] for v in title['video'])
    return ' '.join(x for x in (FORMAT.get(best[1], ''), RANGE.get(hdr, '')) if x)


def sound(title, width=34):
    """'English TrueHD, French +2', or ''."""
    if not title:
        return ''
    best = {}
    for codec, _channels, lang in title['audio']:
        name = LANGUAGES.get(lang, lang)
        if name not in best or (codec in HD_AUDIO and best[name] not in HD_AUDIO):
            best[name] = codec
    # The codec of the first language only: a line has room for about 58 characters.
    return _fit([('%s %s' % (name, AUDIO.get(best[name], ''))).strip() if i == 0 else name
                 for i, name in enumerate(best)], width)


def subtitles(title, width=46):
    return _fit([LANGUAGES.get(c, c) for c in title['subs']], width) if title else ''


def heading(row):
    """The first line of a row: what it is, how long, and its picture."""
    t = row['title']
    return '  ·  '.join(x for x in ((row['label'], clock(t['seconds']), picture(t)) if t else (row['label'],)) if x)


def detail(row, size):
    """The two lines under a row's name: size, sound and the file behind it; subtitles, or what is unusual."""
    t = row['title']
    files = row['files'][0] if len(row['files']) == 1 else '%d files' % len(row['files'])
    first = '  ·  '.join(x for x in (size, sound(t), files) if x)
    if t:
        subs = subtitles(t)
        second = 'Subtitles: %s' % subs if subs else 'No subtitles'
    elif row['kind'] == 'unknown':
        second = 'The disc does not say what this is'
    elif row.get('guess'):
        second = 'The disc\'s index could not be read'
    elif row['kind'] == '3d':
        second = 'Not needed for normal playback'
    elif row['kind'] == 'rest':
        second = 'Only the disc\'s own menus use these'
    else:
        second = ''
    return first + ('[CR]' + second if second else '')


# ------------------------------------------------------------------ discs on the drive

def playlists_on(root):
    """({name: content} of the playlists, file numbers in STREAM) of a disc folder on the drive."""
    lists, clips = {}, set()
    base = os.path.join(root, 'BDMV')
    try:
        for name in os.listdir(os.path.join(base, 'PLAYLIST')):
            if name.lower().endswith('.mpls'):
                with open(os.path.join(base, 'PLAYLIST', name), 'rb') as f:
                    lists[name] = f.read()
        for name in os.listdir(os.path.join(base, 'STREAM')):
            if name.lower().endswith('.m2ts'):
                clips.add(os.path.splitext(name)[0])
    except OSError:
        pass
    return lists, clips


def playable(root):
    """[(what it is, playlist file)] of the videos of a disc that are whole on the drive, the film first."""
    lists, clips = playlists_on(root)
    names = dict((os.path.splitext(n)[0].lower(), n) for n in lists)
    # Name them as the whole disc has them: what is on the drive may be extras only.
    every = set(c for data in lists.values() for c in (parse_playlist(data) or {'clips': []})['clips'])
    here, out = set(clips), []
    for row in rows(dict((c, 0) for c in every | clips), lists):
        if row['title'] and set(row['clips']) <= here:
            out.append((heading(row), names[row['title']['id']], row['kind']))
    titles = titles_of(lists, clips)
    listed = set(name for _what, name, _kind in out)
    if titles:
        # A shorter cut made of the film's own files needs no download of its own, so it has no row.
        for t in _distinct(titles)[1:]:
            if set(t['clips']) < set(titles[0]['clips']) and names[t['id']] not in listed and (
                    t['seconds'] >= 0.5 * titles[0]['seconds']):
                out.append(('Another cut of the film  ·  %s' % clock(t['seconds']), names[t['id']], 'version'))
        # Copy-protected discs hold decoys with the scenes in the wrong order: keep the other candidates reachable.
        orders = [titles[0]['items']]
        for t in titles[1:]:
            if set(t['clips']) == set(titles[0]['clips']) and t['items'] not in orders and len(orders) < 12:
                orders.append(t['items'])
                out.append(('Main film, other order %d  ·  %s' % (len(orders) - 1, clock(t['seconds'])),
                            names[t['id']], 'alternative'))
    return out


# ------------------------------------------------------------------ a disc's downloads as one entry

def root_of(job):
    return (job.get('disc') or {}).get('root')


def whole(parts):
    """Whether every video of the disc was chosen (its menus only work then)."""
    known = [j['disc']['streams'] for j in parts if j['disc'].get('streams')]
    return not known or len(parts) >= max(known)


def film_part(parts):
    """The download that is the film, if the film is one file."""
    if any('main' in j['disc'] for j in parts):
        found = [j for j in parts if j['disc'].get('main')]
        return found[0] if len(found) == 1 else None
    biggest = max(parts, key=lambda j: j['size'])       # queued by a version before 1.2.8
    return biggest if biggest['size'] * 2 > sum(j['size'] for j in parts) else None


def _merge(parts, now):
    disc = parts[0]['disc']
    active = [j for j in parts if j['status'] == 'downloading']
    failed = [j for j in parts if j['status'] == 'failed']
    states = set(j['status'] for j in parts)
    if active:
        status = 'downloading'
    elif 'queued' in states:
        # Between two files nothing runs for a moment; the disc is still downloading.
        fresh = any(now - (j.get('finished') or 0) < 5 for j in parts if j['status'] == 'done')
        status = 'downloading' if fresh else 'queued'
    else:
        status = next(s for s in ('failed', 'paused', 'done') if s in states)
    size = sum(j['size'] for j in parts)
    have = sum(j['size'] if j['status'] == 'done' else j.get('have', j.get('written', 0)) for j in parts)
    speed = sum(j.get('speed') or 0 for j in active)
    out = {'id': 'disc:%s' % disc['root'], 'name': disc.get('name') or os.path.basename(disc['root']),
           'disc': disc, 'parts': parts, 'dest': disc['root'], 'status': status, 'size': size, 'have': have,
           'speed': speed, 'eta': (size - have) / speed if speed else None,
           'finished': max(j.get('finished') or 0 for j in parts),
           'files_done': sum(1 for j in parts if j['status'] == 'done'),
           'now': (active[0]['disc'].get('what') or active[0]['name']) if active else '',
           'phase': active[0].get('phase') if active else None,
           'note': next((j['note'] for j in active if j.get('note')), None),
           'error': None, 'retry_at': None}
    for key in ('conns', 'retrying', 'buffered', 'write_speed', 'reconnects'):
        out[key] = sum(j.get(key) or 0 for j in active)
    if failed:
        first = failed[0]
        out['error'] = '%s: %s' % (first['disc'].get('what') or first['name'], first.get('error') or 'failed')
        out['retry_at'] = max(j.get('retry_at') or 0 for j in failed) or None
    return out


def combine(jobs, now):
    """The downloads with each disc's files as one entry (which holds them in ``parts``)."""
    groups = {}
    for job in jobs:
        if root_of(job):
            groups.setdefault(root_of(job), []).append(job)
    out, seen = [], set()
    for job in jobs:
        root = root_of(job)
        if not root:
            out.append(job)
        elif root not in seen:
            seen.add(root)
            out.append(_merge(groups[root], now))
    return out


def find(entries, job_id):
    """The entry with this id, or the disc that this file belongs to."""
    return next((e for e in entries if e['id'] == job_id or
                 any(p['id'] == job_id for p in e.get('parts') or [])), None)


_CLIP = re.compile(r'^(\d{5})\.(m2ts|ssif)$', re.I)


def clip_of(name):
    """(file number, 'm2ts' or 'ssif') of a stream file's name, or (None, None)."""
    m = _CLIP.match(name)
    return (m.group(1), m.group(2).lower()) if m else (None, None)
