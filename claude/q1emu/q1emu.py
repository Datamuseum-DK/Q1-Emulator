#!/usr/bin/env python3
"""
q1emu.py - emulator for the Q1 Microlite (Z80), built from the analysis of its 8 KB system ROM.

Hardware model (as inferred from the ROM - see io_ports.rst):
  0000-1FFF  ROM (IC25..IC32)          4000-FFFF  RAM (48 KB, size is a guess)
  port 01h   keyboard (in: key code, 0 = none)
  port 03h   display data, port 04h display control (05h home, 08h step) / width switches
  port 05h   printer status / character, 06h-07h printer head and paper motion
  port 0Ch   serial output (used instead of the printer when port 05h reads 0)
  ports 09h-0Bh, 19h-1Bh  disk controllers B and A
  IM 1 interrupt: a periodic timer drives keyboard polling and background printing.

Disk: the low-level controllers are not emulated. The disk driver entry points are
intercepted (HLE) and programs are loaded from a host folder (see --disk-dir).

Usage:
  python3 q1emu.py [--rom q1rom.bin] [--disk-dir DIR] [options]       interactive (curses)
  python3 q1emu.py --headless --type 'NAME\\r' --seconds 5              scripted run
  python3 q1emu.py --make-prog raw.bin 4400 OUT.Q1                     build a program file
Run with --help for all options.
"""
import argparse, collections, os, re, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from z80 import Z80, A, F, B, C, D, E, H, L, FZ
from q1disk import DiskImage, FloppyController

HERE = os.path.dirname(os.path.abspath(__file__))

# ROM addresses used by the emulator
ROM_WAIT_LINE = (0x04A9, 0x04B3)       # idle loop waiting for a typed line
ROM_WAIT_0E_PC = 0x04D3                # PC after "IN A,(01h)" in WAIT_0E (acknowledge)
LINE_PENDING = 0x4098                  # non-zero while a typed line awaits the program
OUT_IN, OUT_OUT = 0x4089, 0x408A       # output ring buffer pointers
DISK_A_TABLE = range(0x0800, 0x0830, 3)
DISK_B_TABLE = range(0x1000, 0x1030, 3)
DISK_NAMES = {0: 'READ', 3: 'REWRITE', 6: 'WRITE', 9: 'RDREC', 12: 'FIND', 15: 'LOADPRG',
              18: 'OPEN', 21: 'RESET', 24: 'ERRMSG', 27: 'SEEKTRK', 30: 'V1E', 33: 'NEXTREC',
              36: 'EXIT', 39: 'RESTPOS', 42: 'SAVEPOS', 45: 'CHKEOF'}
ERR_NOT_FOUND, ERR_NO_DISK = 4, 5


# ============================================================== devices
class Display:
    """Linear character memory, written at an auto-incrementing position."""
    SIZE = 2048

    def __init__(self, width):
        self.width = width
        self.buf = bytearray(b' ' * self.SIZE)
        self.pos = 0
        self.dirty = True
        self.high = 0                       # highest position written since clear

    def control(self, v):
        if v == 0x05: self.pos = 0
        elif v == 0x08: self.pos = (self.pos + 1) % self.SIZE
        self.dirty = True

    def data(self, v):
        self.buf[self.pos] = v
        if v != 0x20: self.high = max(self.high, self.pos)
        self.pos = (self.pos + 1) % self.SIZE
        self.dirty = True

    def rows(self, n=None):
        w = self.width
        if n is None: n = self.high // w + 1
        out = []
        for r in range(n):
            out.append(self.buf[r * w:(r + 1) * w])
        return out

    @staticmethod
    def glyph(c):
        if c == 0x00: return '█'          # the line editor marks the cursor with 00h
        if 0x20 <= c < 0x7F: return chr(c)
        return '·'

    def text(self, n=None):
        lines = [''.join(self.glyph(c) for c in row).rstrip() for row in self.rows(n)]
        while lines and not lines[-1]: lines.pop()
        return '\n'.join(lines)


class Printer:
    """Character printer whose head and paper are moved by the CPU (ports 05h-07h).

    Horizontal: 10 steps per character, commands count in 2-step units (+40h = 1 extra step),
    20h = right, 24h = left.  Vertical: 8 steps per line, 28h = down, 2Ch = up.
    """
    def __init__(self, present=True, busy_instr=400, path=None):
        self.present = present
        self.busy_instr = busy_instr
        self.busy_until = 0
        self.x = 0; self.y = 0
        self.cmd = 0
        self.page = {}                      # line -> bytearray
        self.path = path
        self.dirty = False
        self.chars = 0

    def status(self, now):
        if not self.present: return 0x00
        return 0x81 if now < self.busy_until else 0x01

    def motion_cmd(self, v): self.cmd = v

    def motion_count(self, v, now):
        c = self.cmd
        count = ((c & 0x03) << 8) | v
        if c & 0x08:                         # vertical
            self.y += -count if c & 0x04 else count
            self.y = max(self.y, 0)
        elif c & 0x20:                       # horizontal
            steps = count * 2 + (1 if c & 0x40 else 0)
            self.x += -steps if c & 0x04 else steps
            self.x = max(self.x, 0)
        self.busy_until = now + self.busy_instr // 2

    def char(self, v, now):
        line = self.y // 8
        col = (self.x + 5) // 10
        row = self.page.setdefault(line, bytearray())
        if len(row) <= col: row.extend(b' ' * (col + 1 - len(row)))
        if v != 0x20 or row[col] == 0x20: row[col] = v & 0x7F if v < 0x80 else 0x3F
        self.busy_until = now + self.busy_instr
        self.dirty = True
        self.chars += 1

    def lines(self):
        if not self.page: return []
        last = max(self.page)
        return [self.page.get(i, bytearray()).decode('latin1').rstrip() for i in range(last + 1)]

    def flush(self):
        if self.path and self.dirty:
            with open(self.path, 'w') as f:
                f.write('\n'.join(self.lines()) + '\n')
            self.dirty = False


class Serial:
    """Output-only serial port 0Ch. Bytes with bit 7 set are treated as commands."""
    def __init__(self, path=None):
        self.out = bytearray()
        self.commands = []
        self.path = path
        self.f = open(path, 'ab') if path else None

    def status(self): return 0x00          # never busy, no fault

    def write(self, v):
        if v & 0x80:
            self.commands.append(v)
            return
        self.out.append(v)
        if self.f:
            self.f.write(bytes([v])); self.f.flush()

    def text(self):
        return self.out.decode('latin1').replace('\r', '')


class Keyboard:
    def __init__(self):
        self.queue = collections.deque()

    def press(self, codes):
        for c in codes: self.queue.append(c & 0xFF)


# ============================================================== disk HLE
class DiskHLE:
    """Intercepts the disk driver jump tables at 0800h/1000h.

    LOADPRG (080Fh) loads a program from a host folder by the name typed at the prompt.
    Supported file formats in the folder (names are matched case-insensitively):
      NAME  or  NAME.Q1      Q1 load records: [flag<>0][addr lo][addr hi][count][data...]...,
                             a 00h flag byte ends the file. A record that writes 4081h-4082h
                             sets the start address, exactly as on the real machine.
      NAME@ADDR.BIN          raw binary loaded at hex ADDR, started at ADDR.
    All other driver entries return error 5 (NO DISK); ERRMSG runs the ROM code.
    """
    def __init__(self, machine, folder=None, trace=False):
        self.m = machine
        self.folder = folder
        self.trace = trace
        self.log = []

    def find(self, name):
        if not self.folder or not os.path.isdir(self.folder): return None, None
        want = name.strip().upper()
        for fn in sorted(os.listdir(self.folder)):
            base, ext = os.path.splitext(fn)
            m = re.match(r'^(.*)@([0-9A-Fa-f]{1,4})$', base)
            if m and ext.upper() == '.BIN' and m.group(1).upper() == want:
                return os.path.join(self.folder, fn), int(m.group(2), 16)
            if base.upper() == want and ext.upper() in ('', '.Q1'):
                return os.path.join(self.folder, fn), None
        return None, None

    def load(self, path, addr):
        cpu = self.m.cpu
        data = open(path, 'rb').read()
        if addr is not None:
            for i, b in enumerate(data): cpu.wr(addr + i, b)
            cpu.wr16(0x4081, addr)
            return '%s: %d bytes raw at %04Xh' % (os.path.basename(path), len(data), addr)
        i = 0; n = 0
        while i + 4 <= len(data) and data[i] != 0:
            dest = data[i + 1] | (data[i + 2] << 8); cnt = data[i + 3]; i += 4
            for k in range(cnt): cpu.wr(dest + k, data[i + k])
            i += cnt; n += 1
        return '%s: %d records' % (os.path.basename(path), n)

    def call(self, pc):
        """Called when the CPU reaches a driver entry. Returns True if handled."""
        cpu = self.m.cpu
        off = (pc - 0x0800) if pc < 0x1000 else (pc - 0x1000)
        name = DISK_NAMES.get(off, '?')
        if name == 'ERRMSG': return False             # let the ROM display the message
        regs = 'A=%02X BC=%04X DE=%04X HL=%04X' % (cpu.R[A], cpu.get_bc(), cpu.get_de(), cpu.get_hl())
        if name in ('RESET', 'EXIT'):
            a = None
        elif name == 'LOADPRG':
            prog = bytes(cpu.mem[0x40D2:0x40DA]).decode('latin1').strip()
            path, addr = self.find(prog)
            if path:
                msg = self.load(path, addr)
                self.m.note('loaded ' + msg)
                a = 0
            else:
                self.m.note('program %r not found in %s' % (prog, self.folder or '(no --disk-dir)'))
                cpu.wr16(0x4099, 0x40D2); cpu.wr(0x409C, 8)   # name shown by NOT FOUND
                cpu.set_bc(0x0DDF)                              # pseudo FCB "INDEX" as in ROM
                a = ERR_NOT_FOUND
        else:
            a = ERR_NO_DISK
        if self.trace and name not in ('RESET', 'EXIT'):
            self.log.append('%04X %-8s %s -> %s' % (pc, name, regs, 'ok' if not a else 'err %d' % a))
        if a is not None:
            cpu.R[A] = a
            cpu.R[F] = (cpu.R[F] | FZ) if a == 0 else (cpu.R[F] & ~FZ)
        cpu.pc = cpu.pop()                              # RET
        return True


# ============================================================== machine
class Q1:
    def __init__(self, rom, width=47, ram_kb=48, printer=True, magnus=False,
                 irq_every=2000, printer_busy=400, disk_dir=None, trace_disk=False,
                 printer_file=None, serial_file=None, hle_disk=True, drives=None,
                 readonly_disks=False, disk_byte_t=64):
        cpu = self.cpu = Z80()
        data = open(rom, 'rb').read()
        if len(data) != 8192:
            print('warning: ROM is %d bytes, expected 8192' % len(data), file=sys.stderr)
        cpu.mem[0x0000:0x2000] = data[:0x2000].ljust(0x2000, b'\xff')
        cpu.mem[0x2000:0x4000] = b'\xff' * 0x2000
        top = min(0x4000 + ram_kb * 1024, 0x10000)
        cpu.writable[0x4000:top] = b'\x01' * (top - 0x4000)
        cpu.io_in = self.io_in
        cpu.io_out = self.io_out
        self.width = width
        self.magnus = magnus
        self.display = Display(width)
        self.printer = Printer(printer, printer_busy, printer_file)
        self.serial = Serial(serial_file)
        self.kbd = Keyboard()
        # floppy controllers: A (ports 19h-1Bh) serves drives 5 and 6, B (09h-0Bh) the others
        self.fdc_a = FloppyController('A', cpu, disk_byte_t, extra_status=0x02 if magnus else 0)
        self.fdc_b = FloppyController('B', cpu, disk_byte_t)
        self.images = []
        for n, path in (drives or {}).items():
            img = DiskImage.load(path)
            (self.fdc_a if n in (5, 6) else self.fdc_b).attach(n, img, readonly_disks)
            self.images.append(img)
        if self.images: hle_disk = False          # real ROM drivers talk to the controllers
        self.disk = DiskHLE(self, disk_dir, trace_disk) if hle_disk else None
        self.irq_every = irq_every
        self.instr = 0
        self.irqs = 0
        self.notes = collections.deque(maxlen=50)
        self.unknown_io = collections.Counter()
        self.traps = set(DISK_A_TABLE) | set(DISK_B_TABLE) if hle_disk else set()

    def note(self, s): self.notes.append(s)

    def reset(self):
        """Reset button: the CPU restarts at 0000h. RAM, the display contents, the paper and
        the disk images are kept; the ROM re-initialises everything it needs."""
        cycles = self.cpu.cycles              # the disk controllers count bytes from this clock
        self.cpu.reset()
        self.cpu.cycles = cycles
        self.kbd.queue.clear()
        self.display.pos = 0
        self.printer.busy_until = 0
        self.fdc_a.reset(); self.fdc_b.reset()
        self.note('reset')

    # ---------------------------------------------------------------- I/O
    def io_in(self, port):
        p = port & 0xFF
        if p == 0x01:
            q = self.kbd.queue
            if not q: return 0x00
            # Enter acknowledges messages that wait for 0Eh (errors, PRINTER FAULT)
            if self.cpu.pc == ROM_WAIT_0E_PC and q[0] == 0x0D:
                q.popleft(); return 0x0E
            # hold type-ahead while the program has not yet taken the last line
            if self.cpu.mem[LINE_PENDING] and self.cpu.pc != ROM_WAIT_0E_PC:
                return 0x00
            return q.popleft()
        if p == 0x04:
            return {80: 0x08, 40: 0x10}.get(self.width, 0x00)
        if p == 0x05: return self.printer.status(self.instr)
        if p == 0x0C: return self.serial.status()
        if p == 0x09: return self.fdc_b.read()
        if p == 0x0A: return self.fdc_b.status()
        if p == 0x19: return self.fdc_a.read()
        if p == 0x1A: return self.fdc_a.status()
        self.unknown_io['in %02X' % p] += 1
        return 0xFF

    def io_out(self, port, v):
        p = port & 0xFF
        if p == 0x03: self.display.data(v)
        elif p == 0x04: self.display.control(v)
        elif p == 0x05: self.printer.char(v, self.instr)
        elif p == 0x06: self.printer.motion_count(v, self.instr)
        elif p == 0x07: self.printer.motion_cmd(v)
        elif p == 0x0C: self.serial.write(v)
        elif p == 0x09: self.fdc_b.write(v)
        elif p == 0x0A: self.fdc_b.select(v)
        elif p == 0x0B: self.fdc_b.command(v)
        elif p == 0x19: self.fdc_a.write(v)
        elif p == 0x1A: self.fdc_a.select(v)
        elif p == 0x1B: self.fdc_a.command(v)
        elif p == 0x01: pass
        else: self.unknown_io['out %02X' % p] += 1

    # ---------------------------------------------------------------- run
    def run(self, n):
        """Execute about n instructions, firing the periodic interrupt."""
        cpu = self.cpu; step = cpu.step; traps = self.traps; disk = self.disk
        every = self.irq_every
        done = 0
        while done < n:
            chunk = min(every - (self.instr % every), n - done)
            for _ in range(chunk):
                if cpu.pc in traps and disk.call(cpu.pc):
                    continue
                t = step()                 # step() may stall the clock (disk I/O): add afterwards
                cpu.cycles += t
            self.instr += chunk; done += chunk
            if self.instr % every == 0:
                cpu.int_line = True
                self.irqs += 1

    def save_disks(self):
        out = []
        self.fdc_a.flush(); self.fdc_b.flush()
        for img in self.images:
            if not img.dirty: continue
            path = img.path or os.path.splitext(img.source)[0] + '.q1d'
            img.save(path); out.append(path)
        return out

    def idle(self):
        """True when the ROM is waiting for keyboard input with nothing left to print."""
        cpu = self.cpu
        pc = cpu.pc
        waiting = (ROM_WAIT_LINE[0] <= pc < ROM_WAIT_LINE[1] or pc == 0x0815
                   or 0x0D6B <= pc < 0x0D8E)          # line-wait loop or its idle hook (disk reset)
        return (waiting and not self.kbd.queue and not cpu.mem[LINE_PENDING]
                and cpu.mem[OUT_IN] == cpu.mem[OUT_OUT])


# ============================================================== keys
KEYNAMES = {'CR': 0x0D, 'ENTER': 0x0D, 'ESC': 0x1B, 'TAB': 0x09, 'BTAB': 0x10, 'LEFT': 0x04,
            'RIGHT': 0x1C, 'UP': 0x9A, 'DOWN': 0x9E, 'INS': 0x1E, 'DEL': 0x1D, 'HEX': 0x1A,
            'HOLD': 0x0F, 'GO': 0x0E, 'ACK': 0x0E, 'SETTAB': 0x03, 'CLRTAB': 0x02}
for _i in range(1, 10): KEYNAMES['F%d' % _i] = 0x10 + _i     # Q1 function keys: F1 = 11h ... F9 = 19h


def parse_keys(s, upper=False):
    """'RUN\\r{F1}' -> list of key codes. {NAME} or {xx} (hex) inserts a special key.
    {WAIT} becomes None: the headless runner waits until the program asks for input."""
    s = s.encode('latin1').decode('unicode_escape')
    out = []; i = 0
    while i < len(s):
        if s[i] == '{' and '}' in s[i:]:
            j = s.index('}', i); tok = s[i + 1:j].upper()
            if tok == 'WAIT': out.append(None)
            elif tok in KEYNAMES: out.append(KEYNAMES[tok])
            else: out.append(int(tok, 16))
            i = j + 1; continue
        ch = s[i]
        if ch == '\n': ch = '\r'
        if upper: ch = ch.upper()
        out.append(ord(ch) & 0xFF); i += 1
    return out


# ============================================================== front ends
def headless(m, args):
    keys = parse_keys(args.type or '', args.upper)
    budget = int(args.seconds * args.ips)
    m.run(min(budget, 200000))                    # let the ROM boot before typing
    used = 200000
    segs = [[]]
    for k in keys:
        if k is None: segs.append([])
        else: segs[-1].append(k)
    for i, seg in enumerate(segs):
        if i:                                      # {WAIT}: run until a line is wanted
            while used < budget and not m.idle():
                m.run(20000); used += 20000
        m.kbd.press(seg)
    m.run(max(budget - used, 0))
    m.printer.flush()
    for p in m.save_disks(): m.note('disk image saved: ' + p)
    print('=== display (%d columns) ===' % m.width)
    print(m.display.text(args.rows))
    if m.printer.page:
        print('=== printer ===')
        print('\n'.join(m.printer.lines()))
    if m.serial.out:
        print('=== serial ===')
        print(m.serial.text())
    if m.notes:
        print('=== emulator ===')
        print('\n'.join(m.notes))
    for fdc in (m.fdc_a, m.fdc_b):
        if fdc.log:
            print('=== controller %s ===' % fdc.name)
            print('\n'.join(fdc.log))
    if m.disk and m.disk.log:
        print('=== disk calls ===')
        print('\n'.join(m.disk.log))
    print('=== state: PC=%04X instr=%d irqs=%d pending-keys=%d ===' %
          (m.cpu.pc, m.instr, m.irqs, len(m.kbd.queue)))


def interactive(m, args):
    import curses
    os.environ.setdefault('ESCDELAY', '25')

    def main(scr):
        curses.raw(); curses.noecho(); scr.nodelay(True); scr.keypad(True)
        try: curses.curs_set(0)
        except curses.error: pass
        ck = {curses.KEY_ENTER: [0x0D], 10: [0x0D], 13: [0x0D],
              curses.KEY_BACKSPACE: [0x04, 0x1D], 127: [0x04, 0x1D], 8: [0x04, 0x1D],
              curses.KEY_LEFT: [0x04], curses.KEY_RIGHT: [0x1C], curses.KEY_UP: [0x9A],
              curses.KEY_DOWN: [0x9E], 9: [0x09], curses.KEY_BTAB: [0x10], 27: [0x1B],
              curses.KEY_IC: [0x1E], curses.KEY_DC: [0x1D], 0x18: [0x1A], 0x13: [0x0F],
              0x11: [0x0E], 0x07: [0x0E], curses.KEY_F11: [0x03], curses.KEY_F12: [0x02]}
        for i in range(1, 10): ck[curses.KEY_F0 + i] = [0x10 + i]     # F1-F9 = 11h-19h
        fprefix = False
        last_draw = 0; ips_t = time.time(); ips_n = m.instr; ips = 0
        while True:
            # keyboard
            while True:
                k = scr.getch()
                if k == -1: break
                if k == curses.KEY_F10 or k == 0x03: return
                if fprefix:                       # Ctrl-F then 1-9: function key (for terminals that grab F-keys)
                    fprefix = False
                    if ord('1') <= k <= ord('9'):
                        m.kbd.press([0x10 + k - ord('0')]); continue
                if k == 0x06:
                    fprefix = True; continue
                if k == 0x12:                     # Ctrl-R: reset button
                    m.reset(); continue
                if k in ck: m.kbd.press(ck[k])
                elif 32 <= k < 127:
                    ch = chr(k).upper() if args.upper else chr(k)
                    m.kbd.press([ord(ch)])
            # run
            m.run(20000)
            if m.idle(): time.sleep(0.01)
            now = time.time()
            if now - ips_t > 1:
                ips = (m.instr - ips_n) / (now - ips_t); ips_t, ips_n = now, m.instr
                m.printer.flush()
            if now - last_draw < 1 / 30: continue
            last_draw = now
            draw(scr, m, args, ips)

    def draw(scr, m, args, ips):
        scr.erase()
        H_, W_ = scr.getmaxyx()
        title = ' Q1 %s  %d col ' % ('Magnus' if m.magnus else 'Lite', m.width)
        rows = m.display.rows(args.rows)
        try:
            scr.addstr(0, 0, title[:W_ - 1], curses.A_REVERSE)
            # display in a box on the left
            dw = min(m.width, W_ - 3)
            bottom = min(len(rows) + 2, H_ - 2)            # row of the lower border
            scr.addstr(1, 0, '+' + '-' * dw + '+')
            for r, row in enumerate(rows):
                y = r + 2
                if y >= bottom: break
                scr.addch(y, 0, '|')
                for c, ch in enumerate(row[:dw]):
                    if ch == 0:          # cursor: show the character under it in reverse video
                        under = m.cpu.mem[0x4094]
                        scr.addch(y, c + 1, Display.glyph(under if under else 0x20), curses.A_REVERSE)
                    else:
                        scr.addch(y, c + 1, Display.glyph(ch))
                scr.addch(y, dw + 1, '|')
            scr.addstr(bottom, 0, '+' + '-' * dw + '+')
            # printer (or serial) output in a sidebar on the right: the newest lines of the paper
            x0 = dw + 3
            pw = W_ - 1 - x0
            if pw >= 8:
                label = ' printer ' if m.printer.present else ' serial '
                scr.addstr(1, x0, ('-' * 2 + label).ljust(pw, '-')[:pw])
                lines = m.printer.lines() if m.printer.present else m.serial.text().split('\n')
                room = H_ - 1 - 2
                for i, ln in enumerate(lines[-room:] if room > 0 else []):
                    scr.addstr(2 + i, x0, ln[:pw])
            note = m.notes[-1] if m.notes else ''
            status = ' PC=%04X  %.2fM instr/s  irq=%d  F10 quit  ^R reset  ^G GO | Enter=CR/ack  Bksp  Esc=clear  Ins  Del  F1-F9 (or ^F 1-9)=function keys  ^S hold ^Q release  %s' % (
                m.cpu.pc, ips / 1e6, m.irqs, note)
            scr.addstr(H_ - 1, 0, status[:W_ - 1], curses.A_REVERSE)
        except curses.error:
            pass
        scr.refresh()

    try:
        curses.wrapper(main)
    finally:
        m.printer.flush()
        for p in m.save_disks(): print('disk image saved:', p)


def make_prog(raw_path, addr, out_path):
    """Convert a raw binary into Q1 load records, with a record setting the start address."""
    data = open(raw_path, 'rb').read()
    out = bytearray()
    for i in range(0, len(data), 255):
        chunk = data[i:i + 255]; a = addr + i
        out += bytes([0x01, a & 0xFF, a >> 8, len(chunk)]) + chunk
    out += bytes([0x01, 0x81, 0x40, 2, addr & 0xFF, addr >> 8])   # 4081h = start address
    out += b'\x00'
    open(out_path, 'wb').write(out)
    print('wrote %s: %d bytes of code at %04Xh, start %04Xh' % (out_path, len(data), addr, addr))


def main():
    ap = argparse.ArgumentParser(description='Q1 Microlite emulator')
    ap.add_argument('--rom', default=os.path.join(HERE, 'q1rom.bin'), help='8 KB ROM image (IC25..IC32)')
    ap.add_argument('--disk-dir', default=os.path.join(HERE, 'disk'), help='folder with program files')
    ap.add_argument('--width', type=int, default=47, choices=(47, 40, 80), help='display width (port 04h switches)')
    ap.add_argument('--rows', type=int, default=12, help='display lines to show')
    ap.add_argument('--magnus', action='store_true', help='report a Magnus controller on port 1Ah')
    ap.add_argument('--no-printer', action='store_true', help='no printer: output goes to the serial port')
    ap.add_argument('--printer-file', default='printer.txt', help='file receiving the printed page')
    ap.add_argument('--serial-file', default=None, help='append serial output to this file')
    ap.add_argument('--irq-every', type=int, default=2000, help='instructions between timer interrupts')
    ap.add_argument('--printer-busy', type=int, default=400, help='instructions the printer stays busy per char')
    ap.add_argument('--ram-kb', type=int, default=48, help='RAM size from 4000h in KB')
    ap.add_argument('--upper', action='store_true', help='convert typed letters to upper case')
    ap.add_argument('--trace-disk', action='store_true', help='log calls to the disk driver')
    ap.add_argument('--drive', action='append', default=[], metavar='N=IMAGE',
                    help='attach a disk image (.q1d or a Python track dump) to drive N, e.g. 1=disks/f1615.q1d')
    ap.add_argument('--disk-byte-t', type=int, default=64,
                    help='CPU cycles per disk byte (64 = 500 kbit/s at 4 MHz)')
    ap.add_argument('--readonly-disks', action='store_true', help='do not write changes to disk images')
    ap.add_argument('--no-hle-disk', action='store_true', help='run the real disk drivers (no disk hardware)')
    ap.add_argument('--headless', action='store_true', help='run without UI and print the result')
    ap.add_argument('--type', default='', help="keys to type in headless mode, e.g. 'HELLO\\r' or '{F1}'")
    ap.add_argument('--seconds', type=float, default=3, help='headless: emulated run time')
    ap.add_argument('--ips', type=float, default=1e6, help='headless: instructions per emulated second')
    ap.add_argument('--make-prog', nargs=3, metavar=('RAW', 'ADDR', 'OUT'), help='build a .Q1 program file')
    args = ap.parse_args()

    if args.make_prog:
        make_prog(args.make_prog[0], int(args.make_prog[1], 16), args.make_prog[2]); return
    m = Q1(args.rom, width=args.width, ram_kb=args.ram_kb, printer=not args.no_printer,
           magnus=args.magnus, irq_every=args.irq_every, printer_busy=args.printer_busy,
           disk_dir=args.disk_dir, trace_disk=args.trace_disk or args.headless,
           printer_file=args.printer_file, serial_file=args.serial_file,
           hle_disk=not args.no_hle_disk, readonly_disks=args.readonly_disks,
           disk_byte_t=args.disk_byte_t,
           drives={int(d.split('=', 1)[0]): d.split('=', 1)[1] for d in args.drive})
    if args.headless: headless(m, args)
    else: interactive(m, args)


if __name__ == '__main__':
    main()
