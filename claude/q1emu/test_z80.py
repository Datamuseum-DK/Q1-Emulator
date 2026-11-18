#!/usr/bin/env python3
"""Self-tests for z80.py. Run: python3 test_z80.py [path/to/q1rom.bin]"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from z80 import Z80, A, F, B, C, D, E, H, L, FC, FZ, FH, FN, FP, FS

fails = 0
def check(name, got, want):
    global fails
    if got != want:
        fails += 1
        print('FAIL %-40s got %r want %r' % (name, got, want))

_shared = Z80()
def cpu_with(code, org=0x8000, fresh=False):
    c = Z80() if fresh else _shared
    c.reset()
    c.writable[0x4000:] = b'\x01' * 0xC000
    c.mem[org:org + len(code)] = bytes(code)
    c.mem[0xFF00] = 0x76            # HALT as return target
    c.pc = org; c.sp = 0xFE00
    c.push(0xFF00)
    return c

def run(c, limit=2_000_000):
    n = 0
    while not c.halted and n < limit:
        c.step(); n += 1
    return n

# ---- DAA after ADD/SUB for every BCD pair
for x in range(100):
    for y in range(100):
        bx = (x // 10) << 4 | x % 10; by = (y // 10) << 4 | y % 10
        c = cpu_with([0x3E, bx, 0xC6, by, 0x27, 0xC9])     # LD A,x ADD A,y DAA RET
        run(c)
        s = x + y
        want = ((s % 100) // 10) << 4 | (s % 10)
        if c.R[A] != want or bool(c.R[F] & FC) != (s > 99):
            check('DAA add %d+%d' % (x, y), (c.R[A], c.R[F] & FC), (want, s > 99)); break
        c = cpu_with([0x3E, bx, 0xD6, by, 0x27, 0xC9])     # LD A,x SUB y DAA RET
        run(c)
        d = (x - y) % 100
        want = (d // 10) << 4 | (d % 10)
        if c.R[A] != want or bool(c.R[F] & FC) != (x < y):
            check('DAA sub %d-%d' % (x, y), (c.R[A], c.R[F] & FC), (want, x < y)); break

# ---- 8-bit flags
c = cpu_with([0x3E, 0x7F, 0xC6, 0x01, 0xC9]); run(c)          # 7F+1 -> 80, V set, H set
check('ADD overflow', (c.R[A], c.R[F] & (FS | FP | FH | FC)), (0x80, FS | FP | FH))
c = cpu_with([0x3E, 0x00, 0xD6, 0x01, 0xC9]); run(c)          # 0-1 -> FF, C,N,H
check('SUB borrow', (c.R[A], c.R[F] & (FS | FC | FN | FH)), (0xFF, FS | FC | FN | FH))
c = cpu_with([0x3E, 0x05, 0xFE, 0x05, 0xC9]); run(c)          # CP 5 -> Z
check('CP equal', c.R[F] & (FZ | FC), FZ)
c = cpu_with([0x3E, 0x80, 0x3D, 0xC9]); run(c)                # DEC 80h -> 7F, V
check('DEC overflow', (c.R[A], c.R[F] & FP), (0x7F, FP))
# ---- 16-bit
c = cpu_with([0x21, 0x00, 0x80, 0x11, 0x00, 0x80, 0xB7, 0xED, 0x5A, 0xC9]); run(c)   # ADC HL,DE
check('ADC HL overflow', (c.get_hl(), c.R[F] & (FZ | FC | FP)), (0, FZ | FC | FP))
c = cpu_with([0x21, 0x00, 0x00, 0x11, 0x01, 0x00, 0x37, 0xED, 0x52, 0xC9]); run(c)   # SCF; SBC HL,DE
check('SBC HL', (c.get_hl(), c.R[F] & (FC | FN | FS)), (0xFFFE, FC | FN | FS))
# ---- loops, stack, exchange
c = cpu_with([0x06, 0x05, 0xAF, 0x3C, 0x10, 0xFD, 0xC9]); run(c)   # LD B,5 XOR A; loop INC A DJNZ
check('DJNZ', c.R[A], 5)
code = [0x21, 0x00, 0x90, 0x11, 0x00, 0xA0, 0x01, 0x10, 0x00, 0xED, 0xB0, 0xC9]   # LDIR 16 bytes
c = cpu_with(code); c.mem[0x9000:0x9010] = bytes(range(16)); run(c)
check('LDIR', (bytes(c.mem[0xA000:0xA010]), c.get_bc(), c.get_hl()), (bytes(range(16)), 0, 0x9010))
code = [0x21, 0x00, 0x90, 0x01, 0x10, 0x00, 0x3E, 0x07, 0xED, 0xB1, 0xC9]       # CPIR find 7
c = cpu_with(code); c.mem[0x9000:0x9010] = bytes(range(16)); run(c)
check('CPIR', (c.get_hl(), c.R[F] & FZ), (0x9008, FZ))
c = cpu_with([0x01, 0x34, 0x12, 0xC5, 0xD1, 0xD9, 0x01, 0x00, 0x00, 0xD9, 0xC9]); run(c)  # PUSH BC POP DE EXX
check('PUSH/POP/EXX', (c.get_de(), c.get_bc()), (0x1234, 0x1234))
# ---- index registers
code = [0xDD, 0x21, 0x00, 0x90, 0xDD, 0x36, 0x05, 0x42, 0xDD, 0x7E, 0x05, 0xDD, 0xCB, 0x05, 0x46, 0xC9]
c = cpu_with(code); run(c)    # LD IX,9000 / LD (IX+5),42h / LD A,(IX+5) / BIT 0,(IX+5)
check('IX', (c.mem[0x9005], c.R[A], c.R[F] & FZ), (0x42, 0x42, FZ))
code = [0xFD, 0x21, 0x10, 0x90, 0xFD, 0x34, 0xFF, 0xFD, 0xE5, 0xE1, 0xC9]          # INC (IY-1), PUSH IY POP HL
c = cpu_with(code); c.mem[0x900F] = 9; run(c)
check('IY', (c.mem[0x900F], c.get_hl()), (10, 0x9010))
# ---- RLD
c = cpu_with([0x21, 0x00, 0x90, 0x3E, 0x12, 0xED, 0x6F, 0xC9]); c.mem[0x9000] = 0x34; run(c)
check('RLD', (c.R[A], c.mem[0x9000]), (0x13, 0x42))
# ---- interrupt mode 1
c = cpu_with([0xED, 0x56, 0xFB, 0x00, 0x00, 0x18, 0xFE], fresh=True)
c.mem[0x38] = 0x76
c.writable[0x38] = 1
for _ in range(3): c.step()
c.int_line = True
for _ in range(3): c.step()
check('IM1 interrupt', (c.pc, c.halted, c.iff1), (0x39, True, 0))

# ---- ROM routines as a cross-check (optional)
rom = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), 'q1rom.bin')
if os.path.exists(rom):
    data = open(rom, 'rb').read()
    def romcpu():
        c = Z80()
        c.mem[0:len(data)] = data
        for a in range(0x4000, 0x10000): c.writable[a] = 1
        c.mem[0xFF00] = 0x76
        c.sp = 0xFE00
        return c
    def call(c, addr):
        c.push(0xFF00); c.pc = addr; c.halted = False; run(c)
    # MUL16: HL = BC*DE
    c = romcpu(); c.set_bc(123); c.set_de(456); call(c, 0x000C)
    check('ROM MUL16', c.get_hl(), (123 * 456) & 0xFFFF)
    # INT2ASC: HL -> decimal ending at (DE)
    c = romcpu(); c.set_hl(12345); c.set_de(0x9010); call(c, 0x0012)
    txt = bytes(c.mem[0x9008:0x9011]).decode('latin1')
    check('ROM INT2ASC', txt.strip(' \x00')[-5:], '12345')
    # ASC2INT: text at HL, C chars -> DE
    c = romcpu(); c.mem[0x9000:0x9005] = b'-4321'; c.set_hl(0x9000); c.R[C] = 5; c.R[B] = 0
    call(c, 0x002D)
    check('ROM ASC2INT', c.get_de(), (-4321) & 0xFFFF)
else:
    print('(ROM not found, skipping ROM cross-checks)')

print('all tests passed' if not fails else '%d failures' % fails)
sys.exit(1 if fails else 0)
