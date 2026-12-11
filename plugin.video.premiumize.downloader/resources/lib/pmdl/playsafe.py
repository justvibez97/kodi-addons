# -*- coding: utf-8 -*-
"""Play while downloading without pauses: how long to wait, and a video's length.

No Kodi imports, so it can be tested on any PC.

A video plays its bytes at about size / duration per second. If the download
is slower than that, playback catches up with it and stalls. Waiting first
fixes that: long enough that the rest of the file arrives before the film
ends, and always with a lead in hand so busy scenes (higher bitrate than the
average) don't catch up either.
"""
import struct

MB = 1024 * 1024
MARGIN = 0.85           # count on 85% of the measured speed
LEAD = 90.0             # seconds of video kept downloaded ahead of playback
LOW = 20.0              # pause playback when less than this is left ahead


def safe_wait(size, have, duration, speed, position=0.0, margin=MARGIN, lead=LEAD):
    """Seconds to wait before playback (from ``position`` seconds in) can run to the end without pausing.

    ``have`` is the bytes already on the drive from the start of the file and
    ``speed`` the download speed in bytes/s. Returns 0 when it is safe now,
    None when the speed is unknown or zero (no estimate possible).
    """
    if have >= size:
        return 0.0
    if not duration or duration <= 0 or not speed or speed <= 0:
        return None
    rate = size / float(duration)                   # bytes the video plays per second
    s = speed * margin
    remaining = max(1.0, duration - position)
    need_now = min(size, rate * (position + lead))  # what must be there when playback starts
    wait_start = (need_now - have) / s
    wait_end = (size - have) / s - remaining        # the rest must arrive before the end
    return max(0.0, wait_start, wait_end)


def ahead_seconds(size, duration, have, read_pos):
    """Seconds of video on the drive ahead of where the player reads."""
    if not duration or duration <= 0 or size <= 0:
        return None
    return max(0, have - read_pos) / (size / float(duration))


# ----------------------------------------------------------------------------- a video's length

def duration_of(name, size, read_range):
    """The video's length in seconds from its own header, or None.

    ``read_range(start, length)`` returns those bytes of the file. MKV/WebM,
    MP4/MOV and MPEG transport streams (.ts / Blu-ray .m2ts) are understood.
    """
    ext = name.lower().rsplit('.', 1)[-1] if '.' in name else ''
    head = read_range(0, min(size, 2 * MB))
    if head[:4] == b'\x1a\x45\xdf\xa3':
        return mkv_duration(head)
    if ext in ('ts', 'm2ts', 'mts') or _ts_layout(head):
        tail = read_range(max(0, size - 2 * MB), min(size, 2 * MB))
        return ts_duration(head, tail)
    if ext in ('mp4', 'm4v', 'mov') or head[4:8] in (b'ftyp', b'moov', b'mdat', b'free'):
        d = mp4_duration(head)
        if d is None and size > 2 * MB:
            d = mp4_duration(read_range(max(0, size - 8 * MB), min(size, 8 * MB)))
        return d
    return None


def _vint(buf, i, marker=False):
    b = buf[i]
    if b == 0:
        raise ValueError('bad EBML number')
    length, mask = 1, 0x80
    while not b & mask:
        mask >>= 1
        length += 1
    val = b if marker else b & (mask - 1)
    for k in range(1, length):
        val = (val << 8) | buf[i + k]
    return val, length


def mkv_duration(buf):
    """Segment > Info > Duration x TimestampScale, from the start of an MKV/WebM file."""
    try:
        eid, n = _vint(buf, 0, True)
        if eid != 0x1A45DFA3:
            return None
        size, n2 = _vint(buf, n)
        i = n + n2 + size
        eid, n = _vint(buf, i, True)
        if eid != 0x18538067:                       # Segment
            return None
        _size, n2 = _vint(buf, i + n)
        i += n + n2
        while i < len(buf) - 8:
            eid, n = _vint(buf, i, True)
            size, n2 = _vint(buf, i + n)
            start = i + n + n2
            if eid == 0x1549A966:                   # Info
                scale, dur, j = 1000000, None, start
                end = min(start + size, len(buf))
                while j < end:
                    cid, cn = _vint(buf, j, True)
                    csize, cn2 = _vint(buf, j + cn)
                    cs = j + cn + cn2
                    if cid == 0x2AD7B1:
                        scale = int.from_bytes(buf[cs:cs + csize], 'big')
                    elif cid == 0x4489 and csize in (4, 8):
                        dur = struct.unpack('>f' if csize == 4 else '>d', buf[cs:cs + csize])[0]
                    j = cs + csize
                return dur * scale / 1e9 if dur else None
            if eid == 0x1F43B675:                   # a Cluster: no Info before the video data
                return None
            i = start + size
    except (ValueError, IndexError, struct.error):
        return None
    return None


def mp4_duration(buf):
    """moov > mvhd duration / timescale."""
    k = buf.find(b'mvhd')
    if k < 4 or k + 32 > len(buf):
        return None
    version = buf[k + 4]
    try:
        if version == 1:
            timescale = struct.unpack('>I', buf[k + 24:k + 28])[0]
            duration = struct.unpack('>Q', buf[k + 28:k + 36])[0]
        else:
            timescale = struct.unpack('>I', buf[k + 16:k + 20])[0]
            duration = struct.unpack('>I', buf[k + 20:k + 24])[0]
    except struct.error:
        return None
    if not timescale or not duration:
        return None
    return duration / float(timescale)


def _ts_layout(buf):
    """(packet size, offset of the 0x47 sync byte) of an MPEG transport stream, or None."""
    for size, off in ((192, 4), (188, 0)):
        if len(buf) > off + 3 * size and all(buf[off + k * size] == 0x47 for k in range(3)):
            return size, off
    return None


def _pcrs(buf, layout, pid=None, reverse=False):
    size, off = layout
    # Find the packet boundary in this buffer: from its start when reading forwards, from its
    # end when reading backwards (a chunk can start or end mid-packet).
    start = None
    for s in range(size):
        if reverse:
            first = (len(buf) - s) % size       # packets end exactly s bytes before the end
            last = len(buf) - s - size
            if last - 2 * size >= 0 and all(buf[last - k * size + off] == 0x47 for k in range(3)):
                start = first
                break
        elif len(buf) > s + off + 2 * size and all(buf[s + off + k * size] == 0x47 for k in range(3)):
            start = s
            break
    if start is None:
        return
    count = (len(buf) - start) // size
    order = range(count - 1, -1, -1) if reverse else range(count)
    for k in order:
        p = start + k * size + off
        if buf[p] != 0x47 or p + 12 > len(buf):
            continue
        this_pid = ((buf[p + 1] & 0x1F) << 8) | buf[p + 2]
        if pid is not None and this_pid != pid:
            continue
        if (buf[p + 3] >> 4) & 0x2 and buf[p + 4] > 0 and buf[p + 5] & 0x10:
            b = buf[p + 6:p + 11]
            base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
            yield this_pid, base / 90000.0


def ts_duration(head, tail):
    """Last PCR minus first PCR (same stream), for .ts and Blu-ray .m2ts files."""
    layout = _ts_layout(head)
    if layout is None:
        return None
    first = next(_pcrs(head, layout), None)
    if first is None:
        return None
    pid, t0 = first
    last = next(_pcrs(tail, layout, pid=pid, reverse=True), None)
    if last is None:
        return None
    d = last[1] - t0
    if d < 0:
        d += (1 << 33) / 90000.0                    # the clock wrapped around
    return d if d > 0 else None
