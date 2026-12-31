# -*- coding: utf-8 -*-
"""Makes Blu-ray index files for tests, and with ffmpeg a small disc folder that Kodi plays.

python make_disc.py FOLDER            a disc: a film in two files, an extra, a logo and a menu loop
python make_disc.py FOLDER --small    the same, short and tiny: small_disc.zip, for a PC without ffmpeg
"""
import json
import os
import struct
import subprocess
import sys

CLOCK = 45000
H264, HEVC, AC3, TRUEHD, DTSHD, PGS, IGS = 0x1b, 0x24, 0x81, 0x83, 0x86, 0x90, 0x91


def _attributes(codec, lang='', form=6, hdr=0):
    if codec == HEVC:
        return bytes([codec, form << 4 | 1, hdr << 4 | 2, 0])
    if codec == H264:
        return bytes([codec, form << 4 | 1])
    if codec in (PGS, IGS):
        return bytes([codec]) + lang.encode()
    return bytes([codec, form << 4 | 1]) + lang.encode()


def _table(video, audio, subs, menu=False):
    """A play item's stream table. video: (codec, format, hdr); audio: [(codec, lang)]; subs: [lang]."""
    out = b''
    streams = [(0x1011, _attributes(video[0], form=video[1], hdr=video[2]))]
    streams += [(0x1100 + i, _attributes(c, lang)) for i, (c, lang) in enumerate(audio)]
    streams += [(0x1200 + i, _attributes(PGS, lang)) for i, lang in enumerate(subs)]
    streams += [(0x1400, _attributes(IGS, 'eng'))] if menu else []
    for pid, attrs in streams:
        out += bytes([9, 1]) + struct.pack('>H', pid) + b'\x00' * 6 + bytes([len(attrs)]) + attrs
    out = struct.pack('>H8B4x', 0, 1, len(audio), len(subs), int(menu), 0, 0, 0, 0) + out
    return struct.pack('>H', len(out)) + out


def mpls(items, video=(H264, 6, 0), audio=((AC3, 'eng'),), subs=(), chapters=1, menu=False, sub_clips=(),
         angles=(), clips3d=()):
    """A playlist. items: [(clip, start s, end s)]; sub_clips: [(type, clip)] played alongside."""
    table = _table(video, audio, subs, menu)
    body = b''
    for clip, start, end in items:
        item = clip.encode() + b'M2TS' + bytes([0, 0x11 if angles else 0x01, 0])
        item += struct.pack('>2I', int(start * CLOCK), int(end * CLOCK)) + b'\x00' * 12
        if angles:
            item += bytes([1 + len(angles), 0]) + b''.join(a.encode() + b'M2TS\x00' for a in angles)
        item += table
        body += struct.pack('>H', len(item)) + item

    def subpath(kind, clip):
        sub = clip.encode() + b'M2TS' + b'\x00\x00\x00\x02\x00' + struct.pack('>2IHI', 0, CLOCK, 0, 0)
        sub = struct.pack('>H', len(sub)) + sub
        sub = bytes([0, kind, 0, 0, 0, 1]) + sub
        return struct.pack('>I', len(sub)) + sub
    body += b''.join(subpath(kind, clip) for kind, clip in sub_clips)
    body = struct.pack('>3H', 0, len(items), len(sub_clips)) + body
    playlist = struct.pack('>I', len(body)) + body
    marks = b''.join(struct.pack('>BBHIHI', 0, 1, 0, int((items[0][1] + i) * CLOCK), 0xffff, 0)
                     for i in range(chapters))
    marks = struct.pack('>IH', len(marks) + 2, chapters) + marks
    extension = b''
    if clips3d:
        data = struct.pack('>H', len(clips3d)) + b''.join(subpath(8, c) for c in clips3d)
        data = struct.pack('>I', len(data)) + data
        extension = struct.pack('>I', 20 + len(data)) + struct.pack('>I', 24) + b'\x00\x00\x00\x01'
        extension += struct.pack('>2H2I', 2, 2, 24, len(data)) + data
    info = struct.pack('>I', 14) + b'\x00\x01' + b'\x00' * 12
    at = 40 + len(info)
    head = b'MPLS0200' + struct.pack('>3I', at, at + len(playlist),
                                     at + len(playlist) + len(marks) if extension else 0) + b'\x00' * 20
    return head + info + playlist + marks + extension


def clpi(packets, start, end, points, streams):
    """A clip's index. points: [(time in s, source packet)] of its key frames; streams: [(pid, attributes)]."""
    clip = struct.pack('>HBB', 0, 1, 1) + b'\x00' * 4 + struct.pack('>2I', 6000000, packets) + b'\x00' * 128
    clip += struct.pack('>HB4s25x', 30, 0x80, b'HDMV')
    clip = struct.pack('>I', len(clip)) + clip
    seq = b'\x00\x01' + struct.pack('>IBB', 0, 1, 0) + struct.pack('>H3I', 0x1001, 0, int(start * CLOCK),
                                                                  int(end * CLOCK))
    seq = struct.pack('>I', len(seq)) + seq
    prog = b'\x00\x01' + struct.pack('>IHBB', 0, 0x100, len(streams), 0)
    for pid, attrs in streams:
        attrs = attrs + b'\x00' * (21 - len(attrs))
        prog += struct.pack('>HB', pid, len(attrs)) + attrs
    prog = struct.pack('>I', len(prog)) + prog
    coarse, fine, last = b'', b'', None
    for i, (sec, packet) in enumerate(points):
        pts = int(sec * CLOCK)
        key = (pts >> 19, packet >> 17)
        if key != last:
            last = key
            coarse += struct.pack('>2I', i << 14 | (pts >> 18 & 0x3fff), packet)
        fine += struct.pack('>I', 1 << 28 | (pts >> 8 & 0x7ff) << 17 | packet & 0x1ffff)
    stream = struct.pack('>I', 4 + len(coarse)) + coarse + fine
    entry = struct.pack('>H', 0x1011) + ((1 << 34 | len(coarse) // 8 << 18 | len(points)) & (1 << 48) - 1).to_bytes(6, 'big')
    cpi = b'\x00\x01' + b'\x00\x01' + entry + struct.pack('>I', 14) + stream
    cpi = struct.pack('>I', len(cpi)) + cpi
    mark = struct.pack('>I', 0)
    a = 40 + len(clip)
    b, c = a + len(seq), a + len(seq) + len(prog)
    return b'HDMV0200' + struct.pack('>5I', a, b, c, c + len(cpi), 0) + b'\x00' * 12 + clip + seq + prog + cpi + mark


def index_and_objects(playlist):
    """index.bdmv and MovieObject.bdmv of a disc without menus that starts with this playlist."""
    first = struct.pack('>IHHI', 1 << 30, 0, 0, 0)
    body = first + struct.pack('>IHHI', 1 << 30, 0, 0xffff, 0) + struct.pack('>H', 1) + first
    info = struct.pack('>I', 34) + bytes([0x40, 0x61]) + b'\x00' * 32
    index = b'INDX0200' + struct.pack('>2I', 40 + len(info), 0) + b'\x00' * 24 + info + struct.pack('>I', len(body)) + body
    commands = struct.pack('>3I', 0x22800000, playlist, 0)
    objects = b'\x00' * 4 + struct.pack('>H', 1) + struct.pack('>HH', 0x8000, 1) + commands
    return index, b'MOBJ0200' + b'\x00' * 32 + struct.pack('>I', len(objects)) + objects


def pgs(path, seconds, height, level):
    """A subtitle track: a bar that shows for two of every four seconds."""
    w, h = 600, 40
    row = bytes([0, 0xC0 | w >> 8, w & 255, 1, 0, 0])

    def segment(sec, kind, data):
        return b'PG' + struct.pack('>2IBH', int(sec * 90000), 0, kind, len(data)) + data
    with open(path, 'wb') as f:
        for n, sec in enumerate(range(1, int(seconds) - 2, 4)):
            window = struct.pack('>BB4H', 1, 0, 660, height, w, h)
            f.write(segment(sec, 0x16, struct.pack('>2HBHBBBB', 1920, 1080, 0x10, 2 * n, 0x80, 0, 0, 1) +
                            struct.pack('>HBB2H', 0, 0, 0, 660, height)))
            f.write(segment(sec, 0x17, window))
            f.write(segment(sec, 0x14, bytes([0, 0, 1, level, 128, 128, 255])))
            data = struct.pack('>2H', w, h) + row * h
            f.write(segment(sec, 0x15, struct.pack('>HBB', 0, 0, 0xC0) + len(data).to_bytes(3, 'big') + data))
            f.write(segment(sec, 0x80, b''))
            f.write(segment(sec + 2, 0x16, struct.pack('>2HBHBBBB', 1920, 1080, 0x10, 2 * n + 1, 0, 0, 0, 0)))
            f.write(segment(sec + 2, 0x17, window))
            f.write(segment(sec + 2, 0x80, b''))


def clip(root, number, text, seconds, audio, subs, small=False):
    """One video of a disc: a test picture with a clock and its name. Returns (first, last time) in s."""
    path = os.path.join(root, 'BDMV', 'STREAM', '%s.m2ts' % number)
    work = path + '.tmp'
    cmd = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=%s:rate=24:duration=%d' % (
        '320x180' if small else '1280x720', seconds)]
    for i, _a in enumerate(audio):
        cmd += ['-f', 'lavfi', '-i', 'sine=frequency=%d:duration=%d:sample_rate=48000' % (300 + 200 * i, seconds)]
    for i, _s in enumerate(subs):
        pgs('%s%d.sup' % (work, i), seconds, 900 - 80 * i, 235 - 80 * i)
        cmd += ['-f', 'sup', '-i', '%s%d.sup' % (work, i)]
    for i in range(1 + len(audio) + len(subs)):
        cmd += ['-map', str(i)]
    pids = [0x1011] + [0x1100 + i for i in range(len(audio))] + [0x1200 + i for i in range(len(subs))]
    for i, pid in enumerate(pids):
        cmd += ['-streamid', '%d:%d' % (i, pid)]
    cmd += ['-vf', "drawtext=text='%s':fontsize=h/8:fontcolor=white:box=1:boxcolor=black:x=w/21:y=h/9" % text,
            '-c:v', 'libx264', '-preset', 'slow' if small else 'ultrafast', '-g', '24',
            '-b:v', '80k' if small else '3M', '-c:a', 'ac3', '-b:a', '32k' if small else '96k', '-c:s', 'copy',
            '-f', 'mpegts', '-mpegts_m2ts_mode', '1', path]
    subprocess.run(cmd, check=True)
    for i, _s in enumerate(subs):
        os.remove('%s%d.sup' % (work, i))
    probe = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries', 'packet=pts_time,pos,flags', '-of', 'json',
         path], check=True, capture_output=True).stdout)['packets']
    points = [(float(p['pts_time']), int(p['pos']) // 192) for p in probe if 'K' in p['flags']]
    start = points[0][0]
    streams = [(0x1011, _attributes(H264))] + [(0x1100 + i, _attributes(AC3, a)) for i, a in enumerate(audio)]
    streams += [(0x1200 + i, _attributes(PGS, s)) for i, s in enumerate(subs)]
    with open(os.path.join(root, 'BDMV', 'CLIPINF', '%s.clpi' % number), 'wb') as f:
        f.write(clpi(os.path.getsize(path) // 192, start, start + seconds, points, streams))
    return start, start + seconds


def make(root, film=(60, 60), extra=70, small=False):
    for name in ('STREAM', 'CLIPINF', 'PLAYLIST'):
        os.makedirs(os.path.join(root, 'BDMV', name), exist_ok=True)
    audio, subs = ['eng', 'ara', 'jpn'], ['eng', 'ara']
    parts = [('0080%d' % i,) + clip(root, '0080%d' % i, 'Film part %d' % (i + 1), sec, audio, subs, small)
             for i, sec in enumerate(film)]
    tracks = dict(audio=[(AC3, a) for a in audio], subs=subs)
    bonus = ('00010',) + clip(root, '00010', 'Extra', extra, ['eng'], [], small)
    logo = ('00001',) + clip(root, '00001', 'Logo', 5, ['eng'], [], small)
    lists = {'00800': mpls(parts, chapters=3, **tracks), '00010': mpls([bonus]), '00001': mpls([logo]),
             '00002': mpls([logo] * 20, menu=True)}
    for name, data in lists.items():
        with open(os.path.join(root, 'BDMV', 'PLAYLIST', name + '.mpls'), 'wb') as f:
            f.write(data)
    for name, data in zip(('index', 'MovieObject'), index_and_objects(800)):
        with open(os.path.join(root, 'BDMV', name + '.bdmv'), 'wb') as f:
            f.write(data)


if __name__ == '__main__':
    if '--small' in sys.argv[2:]:
        make(sys.argv[1], film=(20, 20), extra=10, small=True)
    else:
        make(sys.argv[1])
