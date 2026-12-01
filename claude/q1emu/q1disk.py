#!/usr/bin/env python3
"""
q1disk.py - Q1 floppy disk images and the floppy controller used by q1emu.py.

Disk format (from the ROM disk drivers and the DISK formatter):
  each track is a ring of bytes; some bytes are marks (written with a sync pattern):
    header  9Eh(mark), track, sector, (track+sector) & FFh, 10h
    data    9Bh(mark), data bytes, (9Bh + sum of data) & FFh, 10h
  an index pulse marks the start of the ring.
  Track 0 holds the directory "INDEX": 130 sectors of 40 bytes;
  other tracks: 30 sectors of 255 bytes (one file record per sector).
  Directory entry (40 bytes): +0/1 record, +2..9 name, +10/11 records used,
  +12/13 record length, +14/15 records per track, +16/17 first track, +18/19 last track.

Image file (.q1d) is JSON:
  {"format": "q1d", "version": 1, "source": "...",
   "tracks": [{"cyl": 0, "side": 0,
               "sectors": [{"track": 0, "sector": 0, "data": "<hex>"}, ...]},
              {"cyl": 28, "side": 0, "raw": "<hex>", "marks": [offsets]}, ...]}
  "sectors" lists sectors in the order they pass the head; "track"/"sector" are the values
  in the header. A track that cannot be decoded into sectors (for example one that has been
  formatted but not yet written) is stored as the raw ring with the offsets of its marks.
  A sector may have "data": null when its header exists but its data field is not valid.

Command line:
  q1disk.py convert IN OUT.q1d          convert a Python track dump (data = [[...], ...]) or a .q1d
  q1disk.py list IMAGE                  show the directory
  q1disk.py extract IMAGE DIR           write every file's records to DIR/NAME.bin
  q1disk.py dump IMAGE TRACK [SECTOR]   hex dump of sectors
"""
import ast, bisect, json, os, sys

HDR_MARK, DATA_MARK, END_MARK = 0x9E, 0x9B, 0x10
TRACK_LEN = 10416        # bytes per revolution: 8" double density, 500 kbit/s, 360 rpm
INDEX_GAP = 32           # bytes before the first header
HDR_TO_DATA = 12         # bytes from the end of a header to its data mark
MAX_CYL = 76
OVERRUN = 2             # bytes the CPU may fall behind before data is lost
INDEX_PULSE = 100        # index pulse length in bytes (about 1.6 ms)


def data_checksum(d): return (DATA_MARK + sum(d)) & 0xFF


# ===================================================================== tracks
class Track:
    """One revolution: raw bytes plus a flag per byte telling whether it is a mark."""
    def __init__(self, raw, marks):
        self.raw = raw
        self.flags = bytearray(len(raw))
        for m in marks: self.flags[m] = 1
        self.written = False

    def mark_list(self):
        return [i for i, f in enumerate(self.flags) if f]

    @classmethod
    def blank(cls, length=TRACK_LEN):
        return cls(bytearray(length), [])

    @classmethod
    def build(cls, sectors):
        """Lay out [(track, sector, data|None), ...] evenly round the track."""
        n = max(len(sectors), 1)
        need = max([5 + HDR_TO_DATA + (len(d) if d else 0) + 3 + 4 for _, _, d in sectors] or [0])
        length = max(TRACK_LEN, INDEX_GAP + need * n)
        slot = (length - INDEX_GAP) // n
        raw = bytearray(length); marks = []
        for i, (t, s, d) in enumerate(sectors):
            p = INDEX_GAP + i * slot
            raw[p:p + 5] = bytes([HDR_MARK, t & 0xFF, s & 0xFF, (t + s) & 0xFF, END_MARK]); marks.append(p)
            if d is not None:
                q = p + 5 + HDR_TO_DATA
                raw[q:q + len(d) + 3] = bytes([DATA_MARK]) + bytes(d) + bytes([data_checksum(d), END_MARK])
                marks.append(q)
        return cls(raw, marks)

    def decode(self, size_hint=None):
        """Return [(track, sector, data|None)] or None if the track is not clean."""
        L = len(self.raw); r = self.raw + self.raw
        marks = self.mark_list()
        if not marks: return [] if not any(self.raw) else None
        out = []
        i = 0
        while i < len(marks):
            p = marks[i]
            if r[p] != HDR_MARK: return None
            t, s, c, e = r[p + 1], r[p + 2], r[p + 3], r[p + 4]
            if c != (t + s) & 0xFF or e != END_MARK: return None
            nxt = marks[i + 1] if i + 1 < len(marks) else marks[0] + L
            if r[nxt % L] != DATA_MARK or i + 1 >= len(marks):
                out.append((t, s, None)); i += 1; continue
            q = nxt
            limit = (marks[i + 2] if i + 2 < len(marks) else marks[0] + L) - q - 3
            hints = [h for h in ((size_hint or {}).get((t, s)), (size_hint or {}).get('common')) if h]
            found = None
            for n in hints + list(range(1, max(limit, 0) + 1)):
                if n > limit: continue
                d = r[q + 1:q + 1 + n]
                if r[q + 1 + n] == data_checksum(d) and r[q + 2 + n] == END_MARK:
                    found = bytes(d); break
            out.append((t, s, found))
            i += 2
        return out


class DiskImage:
    def __init__(self):
        self.tracks = {}          # (cyl, side) -> list of [track_id, sector_id, bytes|None]
        self.raw = {}             # (cyl, side) -> Track, for tracks that do not decode
        self.source = ''
        self.path = None
        self.dirty = False

    # ----------------------------------------------------------- loading
    @classmethod
    def load(cls, path):
        if path.lower().endswith('.py'):
            return cls.from_py(path)
        img = cls()
        d = json.load(open(path))
        if d.get('format') != 'q1d':
            raise ValueError('%s is not a q1d image' % path)
        for t in d['tracks']:
            key = (t['cyl'], t.get('side', 0))
            if 'raw' in t:
                img.raw[key] = Track(bytearray.fromhex(t['raw']), t.get('marks', []))
            else:
                img.tracks[key] = [[s['track'], s['sector'],
                                    bytearray.fromhex(s['data']) if s.get('data') is not None else None]
                                   for s in t['sectors']]
        img.source = d.get('source', '')
        img.path = path
        return img

    @classmethod
    def from_py(cls, path):
        """Read a Python track dump: data = [ [ [0x9e,t,s], [0x9b, ...data], ... ], ... ].
        The file is parsed as a literal, never executed."""
        src = open(path).read()
        start = src.index('[', src.index('data'))
        data = ast.literal_eval(src[start:])
        img = cls()
        img.source = os.path.basename(path)
        for cyl, tr in enumerate(data):
            secs = []
            for field in tr:
                if field[0] == HDR_MARK:
                    #print(f'header: track {cyl} {field[2]}')
                    secs.append([field[1], field[2], None])
                elif field[0] == DATA_MARK:
                    #print('data', cyl)
                    if not secs or secs[-1][2] is not None:
                        raise ValueError('track %d: data field without header' % cyl)
                    secs[-1][2] = bytearray(field[1:])
                else:
                    raise ValueError('track %d: unknown field mark %02Xh' % (cyl, field[0]))
            img.tracks[(cyl, 0)] = secs
        return img

    def save(self, path=None):
        path = path or self.path
        out = {'format': 'q1d', 'version': 1, 'source': self.source, 'tracks': []}
        for key in sorted(set(self.tracks) | set(self.raw)):
            cyl, side = key
            if key in self.raw:
                tr = self.raw[key]
                out['tracks'].append({'cyl': cyl, 'side': side, 'raw': bytes(tr.raw).hex(),
                                      'marks': tr.mark_list()})
            else:
                out['tracks'].append({'cyl': cyl, 'side': side, 'sectors': [
                    {'track': t, 'sector': s, 'data': bytes(d).hex() if d is not None else None}
                    for t, s, d in self.tracks[key]]})
        with open(path, 'w') as f:
            json.dump(out, f, indent=1)
        self.path = path
        self.dirty = False

    # ----------------------------------------------------------- tracks
    def track(self, cyl, side):
        key = (cyl, side)
        if key in self.raw: return self.raw[key]
        if key in self.tracks: return Track.build([tuple(x) for x in self.tracks[key]])
        return Track.blank()

    def store(self, cyl, side, tr):
        """Take back a track the controller has written."""
        key = (cyl, side)
        hint = {}
        for t, s, d in self.tracks.get(key, []):
            if d is not None: hint[(t, s)] = len(d)
        if hint: hint['common'] = max(set(hint.values()), key=list(hint.values()).count)
        secs = tr.decode(hint)
        if secs is not None and all(d is not None for _, _, d in secs):
            self.tracks[key] = [[t, s, bytearray(d)] for t, s, d in secs]
            self.raw.pop(key, None)
        else:
            self.raw[key] = Track(bytearray(tr.raw), tr.mark_list())
            self.tracks.pop(key, None)
        self.dirty = True

    def sectors(self, cyl, side=0):
        key = (cyl, side)
        if key in self.tracks: return self.tracks[key]
        if key in self.raw:
            return [list(x) for x in (self.raw[key].decode() or [])]
        return []

    # ----------------------------------------------------------- files
    def sector(self, cyl, sec, side=0):
        for t, s, d in self.sectors(cyl, side):
            if s == sec: return d
        return None

    def directory(self):
        out = []
        for i, (t, s, d) in enumerate(sorted(self.sectors(0), key=lambda x: x[1])):
            if not d or len(d) < 20 or d[2] in (0, 0xFF): continue
            out.append({'slot': s, 'name': d[2:10].decode('latin1').rstrip(),
                        'records': d[10] | d[11] << 8, 'reclen': d[12] | d[13] << 8,
                        'per_track': d[14] | d[15] << 8, 'first': d[16] | d[17] << 8,
                        'last': d[18] | d[19] << 8})
        return out

    def file_data(self, entry):
        recs = []
        per = entry['per_track'] or 1
        for r in range(entry['records']):
            d = self.sector(entry['first'] + r // per, r % per)
            if d is None: break
            recs.append(bytes(d[:entry['reclen']]))
        return b''.join(recs)


# ===================================================================== controller
class Drive:
    def __init__(self, image=None, readonly=False):
        self.image = image
        self.readonly = readonly
        self.cyl = 0
        self.cache = {}

    def track(self, side):
        key = (self.cyl, side)
        if key not in self.cache:
            self.cache[key] = self.image.track(self.cyl, side)
        return self.cache[key]

    def flush(self):
        """Give written tracks back to the image."""
        if self.readonly or not self.image: return
        for (cyl, side), tr in self.cache.items():
            if tr.written:
                self.image.store(cyl, side, tr)
                tr.written = False


class FloppyController:
    """Floppy controller with data, status/select and command ports.

    The disk turns one byte every `byte_t` CPU cycles (cpu.cycles is the clock).
    in  data     : waits for the next byte under the head and returns it (the hardware
                   holds the CPU until a byte is assembled); after a mark was seen in the
                   status, returns that mark
    out data     : waits for the next byte slot and writes it while the write gate is on;
                   the first byte after the gate turns on is written as a mark
    in  status   : b7 mark under the head, b6 disk present, b5 index, b4 track 0,
                   b1 head settled, b0 select in progress (always 0)
    out status   : drive select (bit n-1 for drive n), bit 7 side
    out command  : b5 step pulse (b6 = direction in), b7 write gate
    """
    def __init__(self, name, clock, byte_t=64, extra_status=0):
        self.name = name
        self.clock = clock               # object with a .cycles attribute (the CPU)
        self.byte_t = byte_t
        self.drives = {}
        self.sel = None
        self.side = 0
        self.cmd = 0
        self.last = 0                    # absolute number of the last byte transferred
        self.pending = None              # mark seen by a status read, returned by the next read
        self.gate = False
        self.first = False
        self.extra_status = extra_status
        self.log = []

    def attach(self, n, image, readonly=False):
        self.drives[n] = Drive(image, readonly)

    def reset(self):
        """Machine reset: finish any write, deselect. Heads stay where they are."""
        self.flush()
        self.sel = None; self.side = 0; self.cmd = 0
        self.gate = False; self.pending = None; self.first = False

    def _drive(self):
        d = self.drives.get(self.sel) if self.sel else None
        return d if d and d.image else None

    def _now(self): return self.clock.cycles // self.byte_t

    def _next_slot(self):
        """Absolute byte number of the next transfer; stalls the CPU until it arrives."""
        now = self._now()
        k = self.last + 1
        if now - k > OVERRUN: k = now           # CPU too late: bytes were lost
        elif now > k: k = k                      # slightly late: byte still in the data register
        t = k * self.byte_t
        if t > self.clock.cycles: self.clock.cycles = t
        return k

    def _fill(self, tr, k):
        """While writing, every byte slot that passed without a write is written as 00h."""
        if not self.gate: return
        L = len(tr.raw)
        start = max(self.last + 1, k - L)
        for j in range(start, k):
            tr.raw[j % L] = 0; tr.flags[j % L] = 0
        tr.written = True

    def select(self, v):
        self.side = 1 if v & 0x80 else 0
        bits = v & 0x7F
        self.sel = None
        for i in range(7):
            if bits & (1 << i):
                self.sel = i + 1; break
        self.pending = None

    def status(self):
        d = self._drive()
        if d is None:
            return self.extra_status | (0x02 if self.drives else 0)
        st = self.extra_status | 0x42
        if d.cyl == 0: st |= 0x10
        tr = d.track(self.side); L = len(tr.raw)
        cur = self._now()
        if cur % L < INDEX_PULSE: st |= 0x20
        if not self.gate:
            for k in (cur - 2, cur - 1, cur):
                if k > self.last and tr.flags[k % L]:
                    st |= 0x80; self.pending = k; break
        return st

    def read(self):
        d = self._drive()
        if d is None: return 0xFF
        tr = d.track(self.side); L = len(tr.raw)
        if self.pending is not None and not self.gate:
            k = self.pending; self.pending = None
            if k * self.byte_t > self.clock.cycles: self.clock.cycles = k * self.byte_t
        else:
            k = self._next_slot()
        self._fill(tr, k)
        if self.gate:
            tr.raw[k % L] = 0; tr.flags[k % L] = 0
        self.last = k
        return tr.raw[k % L]

    def write(self, v):
        d = self._drive()
        if d is None or not self.gate: return
        tr = d.track(self.side); L = len(tr.raw)
        k = self._next_slot()
        self._fill(tr, k)
        tr.raw[k % L] = v
        tr.flags[k % L] = 1 if (self.first and v in (HDR_MARK, DATA_MARK)) else 0
        self.first = False
        tr.written = True
        self.last = k

    def command(self, v):
        d = self._drive()
        if (v & 0x20) and not (self.cmd & 0x20) and d:            # step pulse
            d.cyl = min(MAX_CYL, max(0, d.cyl + (1 if v & 0x40 else -1)))
            self.pending = None
        if (v & 0x80) and not (self.cmd & 0x80):                  # write gate on
            if d and d.readonly:
                if not self.log or self.log[-1] != 'write ignored (read-only)':
                    self.log.append('write ignored (read-only)')
            else:
                self.gate = d is not None
                self.first = True
                self.last = max(self.last, self._now() - 1)
                self.pending = None
        if not (v & 0x80) and (self.cmd & 0x80):                  # write gate off
            if self.gate and d:
                tr = d.track(self.side)
                self._fill(tr, self._now())
                msg = 'write cyl %d side %d' % (d.cyl, self.side)
                if not self.log or not self.log[-1].startswith(msg):
                    self.log.append(msg)
            self.gate = False
        self.cmd = v

    def flush(self):
        for d in self.drives.values(): d.flush()


# ===================================================================== CLI
def _list(img):
    print('%-8s %7s %6s %6s %5s %5s %7s' % ('NAME', 'RECORDS', 'RECLEN', 'PERTRK', 'FIRST', 'LAST', 'BYTES'))
    for e in img.directory():
        print('%-8s %7d %6d %6d %5d %5d %7d' % (e['name'], e['records'], e['reclen'], e['per_track'],
                                                e['first'], e['last'], e['records'] * e['reclen']))


def main(argv):
    if len(argv) < 3:
        print(__doc__); return 1
    cmd = argv[1]
    if cmd == 'convert':
        img = DiskImage.load(argv[2]); img.save(argv[3])
        nsec = sum(len(v) for v in img.tracks.values())
        print('wrote %s: %d tracks, %d sectors, %d files' % (argv[3], len(img.tracks) + len(img.raw),
                                                              nsec, len(img.directory()) - 1))
    elif cmd == 'list':
        _list(DiskImage.load(argv[2]))
    elif cmd == 'extract':
        img = DiskImage.load(argv[2]); os.makedirs(argv[3], exist_ok=True)
        for e in img.directory():
            if e['name'] == 'INDEX': continue
            data = img.file_data(e)
            open(os.path.join(argv[3], e['name'] + '.bin'), 'wb').write(data)
            print('%-8s %6d bytes' % (e['name'], len(data)))
    elif cmd == 'dump':
        img = DiskImage.load(argv[2]); cyl = int(argv[3])
        for t, s, d in img.sectors(cyl):
            if len(argv) > 4 and s != int(argv[4]): continue
            print('-- header track %d sector %d, %s' % (t, s, '%d bytes' % len(d) if d is not None else 'no data'))
            for o in range(0, len(d or b''), 16):
                ch = d[o:o + 16]
                print('  %04X  %-48s %s' % (o, ch.hex(' '), ''.join(chr(c) if 32 <= c < 127 else '.' for c in ch)))
    else:
        print(__doc__); return 1
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:
        pass
