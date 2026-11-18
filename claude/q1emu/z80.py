"""
z80.py - a compact Z80 CPU core in pure Python.

Implements the full documented instruction set (including IX/IY, the CB/ED/DDCB/FDCB
prefixes, block instructions, DAA, interrupt modes 0/1/2, HALT) plus the commonly used
undocumented IXH/IXL/IYH/IYL forms. Flag bits 3 and 5 are approximated.

The host supplies memory and I/O:
    cpu.mem          bytearray(65536)
    cpu.writable     bytearray(65536) of 0/1, 1 where writes are allowed
    cpu.io_in(port)        -> int   (port = full 16-bit address, low byte is the port)
    cpu.io_out(port, value)
Run with cpu.step() (one instruction, returns T-states, approximate) or cpu.run(n).
"""

# flag bits
FC, FN, FP, FX, FH, FY, FZ, FS = 1, 2, 4, 8, 16, 32, 64, 128

SZ = [0] * 256
SZP = [0] * 256
for _i in range(256):
    _s = (_i & 0x80) | (_i & 0x28) | (FZ if _i == 0 else 0)
    SZ[_i] = _s
    SZP[_i] = _s | (FP if bin(_i).count('1') % 2 == 0 else 0)

# register indices in self.R: B C D E H L F A  (index 6 holds F, never used as "r")
B, C, D, E, H, L, F, A = range(8)


class Z80:
    def __init__(self):
        self.mem = bytearray(65536)
        self.writable = bytearray(65536)
        self.io_in = lambda port: 0xFF
        self.io_out = lambda port, v: None
        self.reset()
        self._build()

    # ------------------------------------------------------------------ state
    def reset(self):
        if not hasattr(self, 'R'):
            self.R = [0] * 8          # closures keep a reference: never replace the list
            self.alt = [0] * 8
        self.R[:] = [0] * 8
        self.alt[:] = [0] * 8
        self.R[A] = 0xFF; self.R[F] = 0xFF
        self.ix = self.iy = 0xFFFF
        self.sp = 0xFFFF
        self.pc = 0
        self.i = self.r = 0
        self.iff1 = self.iff2 = 0
        self.im = 0
        self.halted = False
        self.ei_pending = False
        self.cycles = 0
        self.int_line = False      # level of /INT
        self.nmi_pending = False

    # memory helpers
    def rd(self, a): return self.mem[a & 0xFFFF]
    def wr(self, a, v):
        a &= 0xFFFF
        if self.writable[a]: self.mem[a] = v & 0xFF
    def rd16(self, a): return self.mem[a & 0xFFFF] | (self.mem[(a + 1) & 0xFFFF] << 8)
    def wr16(self, a, v): self.wr(a, v & 0xFF); self.wr(a + 1, v >> 8)
    def fetch(self):
        v = self.mem[self.pc]; self.pc = (self.pc + 1) & 0xFFFF; return v
    def fetch16(self):
        v = self.mem[self.pc] | (self.mem[(self.pc + 1) & 0xFFFF] << 8)
        self.pc = (self.pc + 2) & 0xFFFF; return v
    def push(self, v):
        self.sp = (self.sp - 2) & 0xFFFF; self.wr16(self.sp, v)
    def pop(self):
        v = self.rd16(self.sp); self.sp = (self.sp + 2) & 0xFFFF; return v

    # register pairs
    def get_bc(self): return (self.R[B] << 8) | self.R[C]
    def get_de(self): return (self.R[D] << 8) | self.R[E]
    def get_hl(self): return (self.R[H] << 8) | self.R[L]
    def get_af(self): return (self.R[A] << 8) | self.R[F]
    def set_bc(self, v): self.R[B] = (v >> 8) & 0xFF; self.R[C] = v & 0xFF
    def set_de(self, v): self.R[D] = (v >> 8) & 0xFF; self.R[E] = v & 0xFF
    def set_hl(self, v): self.R[H] = (v >> 8) & 0xFF; self.R[L] = v & 0xFF
    def set_af(self, v): self.R[A] = (v >> 8) & 0xFF; self.R[F] = v & 0xFF

    def get_rp(self, p):   # BC DE HL SP
        R = self.R
        if p == 0: return (R[B] << 8) | R[C]
        if p == 1: return (R[D] << 8) | R[E]
        if p == 2: return (R[H] << 8) | R[L]
        return self.sp
    def set_rp(self, p, v):
        v &= 0xFFFF
        if p == 0: self.set_bc(v)
        elif p == 1: self.set_de(v)
        elif p == 2: self.set_hl(v)
        else: self.sp = v

    # ------------------------------------------------------------- ALU
    def add8(self, b, c=0):
        a = self.R[A]; r = a + b + c
        self.R[F] = SZ[r & 0xFF] | ((a ^ b ^ r) & FH) | ((((a ^ ~b) & (a ^ r)) & 0x80) >> 5) | (r >> 8)
        self.R[A] = r & 0xFF
    def sub8(self, b, c=0, store=True):
        a = self.R[A]; r = a - b - c
        f = ((a ^ b ^ r) & FH) | ((((a ^ b) & (a ^ r)) & 0x80) >> 5) | FN | ((r >> 8) & 1)
        rr = r & 0xFF
        if store:
            self.R[F] = SZ[rr] | f; self.R[A] = rr
        else:  # CP: bits 3/5 from operand
            self.R[F] = (SZ[rr] & ~0x28) | (b & 0x28) | f
    def alu(self, op, v):
        R = self.R
        if op == 0: self.add8(v)
        elif op == 1: self.add8(v, R[F] & 1)
        elif op == 2: self.sub8(v)
        elif op == 3: self.sub8(v, R[F] & 1)
        elif op == 4: R[A] &= v; R[F] = SZP[R[A]] | FH
        elif op == 5: R[A] ^= v; R[F] = SZP[R[A]]
        elif op == 6: R[A] |= v; R[F] = SZP[R[A]]
        else: self.sub8(v, 0, False)
    def inc8(self, v):
        r = (v + 1) & 0xFF
        self.R[F] = (self.R[F] & FC) | SZ[r] | (FH if (r & 0xF) == 0 else 0) | (FP if r == 0x80 else 0)
        return r
    def dec8(self, v):
        r = (v - 1) & 0xFF
        self.R[F] = (self.R[F] & FC) | SZ[r] | FN | (FH if (v & 0xF) == 0 else 0) | (FP if r == 0x7F else 0)
        return r
    def add16(self, a, b):
        r = a + b
        self.R[F] = (self.R[F] & (FS | FZ | FP)) | (((a ^ b ^ r) >> 8) & FH) | ((r >> 8) & 0x28) | (r >> 16)
        return r & 0xFFFF
    def adc16(self, b):
        a = self.get_hl(); r = a + b + (self.R[F] & 1)
        rr = r & 0xFFFF
        self.R[F] = ((rr >> 8) & (FS | 0x28)) | (FZ if rr == 0 else 0) | (((a ^ b ^ r) >> 8) & FH) | \
            ((((a ^ ~b) & (a ^ r)) & 0x8000) >> 13) | (r >> 16)
        self.set_hl(rr)
    def sbc16(self, b):
        a = self.get_hl(); r = a - b - (self.R[F] & 1)
        rr = r & 0xFFFF
        self.R[F] = ((rr >> 8) & (FS | 0x28)) | (FZ if rr == 0 else 0) | (((a ^ b ^ r) >> 8) & FH) | \
            ((((a ^ b) & (a ^ r)) & 0x8000) >> 13) | FN | ((r >> 16) & 1)
        self.set_hl(rr)
    def daa(self):
        R = self.R; a = R[A]; f = R[F]
        corr = 0; carry = f & FC
        if (f & FH) or (a & 0x0F) > 9: corr |= 0x06
        if carry or a > 0x99: corr |= 0x60; carry = FC
        if f & FN:
            h = FH if (f & FH) and (a & 0x0F) < 6 else 0
            r = (a - corr) & 0xFF
        else:
            h = FH if (a & 0x0F) > 9 else 0
            r = (a + corr) & 0xFF
        R[A] = r; R[F] = SZP[r] | h | (f & FN) | carry

    def rot(self, op, v):   # CB-prefix rotates/shifts, sets full flags
        c = self.R[F] & 1
        if op == 0: cy = v >> 7; r = ((v << 1) | cy) & 0xFF                # RLC
        elif op == 1: cy = v & 1; r = (v >> 1) | (cy << 7)                # RRC
        elif op == 2: cy = v >> 7; r = ((v << 1) | c) & 0xFF              # RL
        elif op == 3: cy = v & 1; r = (v >> 1) | (c << 7)                 # RR
        elif op == 4: cy = v >> 7; r = (v << 1) & 0xFF                    # SLA
        elif op == 5: cy = v & 1; r = (v >> 1) | (v & 0x80)               # SRA
        elif op == 6: cy = v >> 7; r = ((v << 1) | 1) & 0xFF              # SLL (undoc)
        else: cy = v & 1; r = v >> 1                                       # SRL
        self.R[F] = SZP[r] | cy
        return r

    def cond(self, y):
        f = self.R[F]
        if y == 0: return not (f & FZ)
        if y == 1: return bool(f & FZ)
        if y == 2: return not (f & FC)
        if y == 3: return bool(f & FC)
        if y == 4: return not (f & FP)
        if y == 5: return bool(f & FP)
        if y == 6: return not (f & FS)
        return bool(f & FS)

    # ---------------------------------------------------------- execution
    def step(self):
        # interrupts are sampled before each instruction
        if self.nmi_pending:
            self.nmi_pending = False; self.halted = False
            self.iff2 = self.iff1; self.iff1 = 0
            self.push(self.pc); self.pc = 0x66; return 11
        if self.int_line and self.iff1 and not self.ei_pending:
            return self._interrupt()
        self.ei_pending = False
        if self.halted:
            self.r = (self.r & 0x80) | ((self.r + 1) & 0x7F)
            return 4
        self.r = (self.r & 0x80) | ((self.r + 1) & 0x7F)
        op = self.mem[self.pc]; self.pc = (self.pc + 1) & 0xFFFF
        return self.main[op]()

    def _interrupt(self):
        self.halted = False
        self.iff1 = self.iff2 = 0
        self.int_line = False          # interrupt acknowledged
        self.push(self.pc)
        if self.im == 2:
            self.pc = self.rd16((self.i << 8) | 0xFF); return 19
        self.pc = 0x38                  # IM 0 (assume RST 38h on bus) and IM 1
        return 13

    def run(self, n):
        step = self.step; t = 0
        for _ in range(n): t += step()
        self.cycles += t
        return t

    # ---------------------------------------------------------- decoder
    def _build(self):
        self.main = [None] * 256
        for op in range(256):
            self.main[op] = self._make_main(op)
        self.cbt = [self._make_cb(op) for op in range(256)]
        self.edt = [self._make_ed(op) for op in range(256)]

    # register get/set for 'r' index (6 = (HL))
    def getr(self, r):
        if r == 6: return self.mem[self.get_hl()]
        return self.R[r]
    def setr(self, r, v):
        if r == 6: self.wr(self.get_hl(), v)
        else: self.R[r] = v & 0xFF

    def _make_main(self, op):
        x, y, z = op >> 6, (op >> 3) & 7, op & 7
        p, q = y >> 1, y & 1
        s = self
        R = self.R

        if op == 0xCB:
            def f():
                o = s.fetch(); s.r = (s.r & 0x80) | ((s.r + 1) & 0x7F); return s.cbt[o]()
            return f
        if op == 0xED:
            def f():
                o = s.fetch(); s.r = (s.r & 0x80) | ((s.r + 1) & 0x7F); return s.edt[o]()
            return f
        if op in (0xDD, 0xFD):
            which = 'ix' if op == 0xDD else 'iy'
            def f():
                return s._index(which)
            return f

        if x == 0:
            if z == 0:
                if y == 0: return lambda: 4
                if y == 1:
                    def f():
                        R[A], s.alt[A] = s.alt[A], R[A]
                        R[F], s.alt[F] = s.alt[F], R[F]
                        return 4
                    return f
                if y == 2:
                    def f():
                        d = s.fetch(); R[B] = (R[B] - 1) & 0xFF
                        if R[B]:
                            s.pc = (s.pc + (d - 256 if d > 127 else d)) & 0xFFFF; return 13
                        return 8
                    return f
                if y == 3:
                    def f():
                        d = s.fetch(); s.pc = (s.pc + (d - 256 if d > 127 else d)) & 0xFFFF; return 12
                    return f
                def f(cc=y - 4):
                    d = s.fetch()
                    if s.cond(cc):
                        s.pc = (s.pc + (d - 256 if d > 127 else d)) & 0xFFFF; return 12
                    return 7
                return f
            if z == 1:
                if q == 0:
                    def f(): s.set_rp(p, s.fetch16()); return 10
                    return f
                def f(): s.set_hl(s.add16(s.get_hl(), s.get_rp(p))); return 11
                return f
            if z == 2:
                if q == 0:
                    if p == 0:
                        def f(): s.wr(s.get_bc(), R[A]); return 7
                    elif p == 1:
                        def f(): s.wr(s.get_de(), R[A]); return 7
                    elif p == 2:
                        def f(): s.wr16(s.fetch16(), s.get_hl()); return 16
                    else:
                        def f(): s.wr(s.fetch16(), R[A]); return 13
                    return f
                if p == 0:
                    def f(): R[A] = s.mem[s.get_bc()]; return 7
                elif p == 1:
                    def f(): R[A] = s.mem[s.get_de()]; return 7
                elif p == 2:
                    def f(): s.set_hl(s.rd16(s.fetch16())); return 16
                else:
                    def f(): R[A] = s.mem[s.fetch16()]; return 13
                return f
            if z == 3:
                if q == 0:
                    def f(): s.set_rp(p, s.get_rp(p) + 1); return 6
                else:
                    def f(): s.set_rp(p, s.get_rp(p) - 1); return 6
                return f
            if z == 4:
                def f(): s.setr(y, s.inc8(s.getr(y))); return 11 if y == 6 else 4
                return f
            if z == 5:
                def f(): s.setr(y, s.dec8(s.getr(y))); return 11 if y == 6 else 4
                return f
            if z == 6:
                def f(): s.setr(y, s.fetch()); return 10 if y == 6 else 7
                return f
            # z == 7: accumulator/flag ops
            if y == 0:
                def f():
                    a = R[A]; c = a >> 7; R[A] = ((a << 1) | c) & 0xFF
                    R[F] = (R[F] & (FS | FZ | FP)) | (R[A] & 0x28) | c; return 4
            elif y == 1:
                def f():
                    a = R[A]; c = a & 1; R[A] = (a >> 1) | (c << 7)
                    R[F] = (R[F] & (FS | FZ | FP)) | (R[A] & 0x28) | c; return 4
            elif y == 2:
                def f():
                    a = R[A]; c = a >> 7; R[A] = ((a << 1) | (R[F] & 1)) & 0xFF
                    R[F] = (R[F] & (FS | FZ | FP)) | (R[A] & 0x28) | c; return 4
            elif y == 3:
                def f():
                    a = R[A]; c = a & 1; R[A] = (a >> 1) | ((R[F] & 1) << 7)
                    R[F] = (R[F] & (FS | FZ | FP)) | (R[A] & 0x28) | c; return 4
            elif y == 4:
                def f(): s.daa(); return 4
            elif y == 5:
                def f():
                    R[A] ^= 0xFF; R[F] = (R[F] & (FS | FZ | FP | FC)) | FH | FN | (R[A] & 0x28); return 4
            elif y == 6:
                def f(): R[F] = (R[F] & (FS | FZ | FP)) | (R[A] & 0x28) | FC; return 4
            else:
                def f():
                    c = R[F] & FC
                    R[F] = (R[F] & (FS | FZ | FP)) | (R[A] & 0x28) | (FH if c else 0) | (0 if c else FC); return 4
            return f

        if x == 1:
            if op == 0x76:
                def f(): s.halted = True; return 4
                return f
            if y == 6:
                def f(): s.wr(s.get_hl(), R[z]); return 7
            elif z == 6:
                def f(): R[y] = s.mem[s.get_hl()]; return 7
            else:
                def f(): R[y] = R[z]; return 4
            return f

        if x == 2:
            if z == 6:
                def f(): s.alu(y, s.mem[s.get_hl()]); return 7
            else:
                def f(): s.alu(y, R[z]); return 4
            return f

        # x == 3
        if z == 0:
            def f():
                if s.cond(y): s.pc = s.pop(); return 11
                return 5
            return f
        if z == 1:
            if q == 0:
                if p == 3:
                    def f(): s.set_af(s.pop()); return 10
                else:
                    def f(): s.set_rp(p, s.pop()); return 10
                return f
            if p == 0:
                def f(): s.pc = s.pop(); return 10
            elif p == 1:
                def f():
                    for k in (B, C, D, E, H, L):
                        R[k], s.alt[k] = s.alt[k], R[k]
                    return 4
            elif p == 2:
                def f(): s.pc = s.get_hl(); return 4
            else:
                def f(): s.sp = s.get_hl(); return 6
            return f
        if z == 2:
            def f():
                a = s.fetch16()
                if s.cond(y): s.pc = a
                return 10
            return f
        if z == 3:
            if y == 0:
                def f(): s.pc = s.fetch16(); return 10
            elif y == 2:
                def f(): s.io_out((R[A] << 8) | s.fetch(), R[A]); return 11
            elif y == 3:
                def f(): R[A] = s.io_in((R[A] << 8) | s.fetch()) & 0xFF; return 11
            elif y == 4:
                def f():
                    v = s.rd16(s.sp); s.wr16(s.sp, s.get_hl()); s.set_hl(v); return 19
            elif y == 5:
                def f():
                    R[D], R[H] = R[H], R[D]; R[E], R[L] = R[L], R[E]; return 4
            elif y == 6:
                def f(): s.iff1 = s.iff2 = 0; return 4
            else:
                def f(): s.iff1 = s.iff2 = 1; s.ei_pending = True; return 4
            return f
        if z == 4:
            def f():
                a = s.fetch16()
                if s.cond(y): s.push(s.pc); s.pc = a; return 17
                return 10
            return f
        if z == 5:
            if q == 0:
                if p == 3:
                    def f(): s.push(s.get_af()); return 11
                else:
                    def f(): s.push(s.get_rp(p)); return 11
                return f
            def f():  # CALL nn (p == 0); other p values are prefixes handled above
                a = s.fetch16(); s.push(s.pc); s.pc = a; return 17
            return f
        if z == 6:
            def f(): s.alu(y, s.fetch()); return 7
            return f
        def f(): s.push(s.pc); s.pc = y * 8; return 11
        return f

    def _make_cb(self, op):
        x, y, z = op >> 6, (op >> 3) & 7, op & 7
        s = self
        if x == 0:
            def f(): s.setr(z, s.rot(y, s.getr(z))); return 15 if z == 6 else 8
        elif x == 1:
            bit = 1 << y
            def f():
                v = s.getr(z); res = v & bit
                s.R[F] = (s.R[F] & FC) | FH | (v & 0x28) | ((FZ | FP) if not res else 0) | (FS if (y == 7 and res) else 0)
                return 12 if z == 6 else 8
        elif x == 2:
            m = ~(1 << y) & 0xFF
            def f(): s.setr(z, s.getr(z) & m); return 15 if z == 6 else 8
        else:
            m = 1 << y
            def f(): s.setr(z, s.getr(z) | m); return 15 if z == 6 else 8
        return f

    def _make_ed(self, op):
        x, y, z = op >> 6, (op >> 3) & 7, op & 7
        p, q = y >> 1, y & 1
        s = self; R = self.R
        if x == 1:
            if z == 0:
                def f():
                    v = s.io_in(s.get_bc()) & 0xFF
                    if y != 6: R[y] = v
                    R[F] = (R[F] & FC) | SZP[v]; return 12
                return f
            if z == 1:
                def f(): s.io_out(s.get_bc(), 0 if y == 6 else R[y]); return 12
                return f
            if z == 2:
                if q == 0:
                    def f(): s.sbc16(s.get_rp(p)); return 15
                else:
                    def f(): s.adc16(s.get_rp(p)); return 15
                return f
            if z == 3:
                if q == 0:
                    def f(): s.wr16(s.fetch16(), s.get_rp(p)); return 20
                else:
                    def f(): s.set_rp(p, s.rd16(s.fetch16())); return 20
                return f
            if z == 4:
                def f():
                    a = R[A]; R[A] = 0; s.sub8(a); return 8
                return f
            if z == 5:
                def f(): s.pc = s.pop(); s.iff1 = s.iff2; return 14
                return f
            if z == 6:
                def f(): s.im = (0, 0, 1, 2, 0, 0, 1, 2)[y]; return 8
                return f
            if y == 0:
                def f(): s.i = R[A]; return 9
            elif y == 1:
                def f(): s.r = R[A]; return 9
            elif y == 2:
                def f(): R[A] = s.i; R[F] = (R[F] & FC) | SZ[R[A]] | (FP if s.iff2 else 0); return 9
            elif y == 3:
                def f(): R[A] = s.r & 0xFF; R[F] = (R[F] & FC) | SZ[R[A]] | (FP if s.iff2 else 0); return 9
            elif y == 4:   # RRD
                def f():
                    hl = s.get_hl(); m = s.mem[hl]; a = R[A]
                    s.wr(hl, ((a << 4) | (m >> 4)) & 0xFF); R[A] = (a & 0xF0) | (m & 0x0F)
                    R[F] = (R[F] & FC) | SZP[R[A]]; return 18
            elif y == 5:   # RLD
                def f():
                    hl = s.get_hl(); m = s.mem[hl]; a = R[A]
                    s.wr(hl, ((m << 4) | (a & 0x0F)) & 0xFF); R[A] = (a & 0xF0) | (m >> 4)
                    R[F] = (R[F] & FC) | SZP[R[A]]; return 18
            else:
                def f(): return 8
            return f
        if x == 2 and z <= 3 and y >= 4:
            inc = 1 if y in (4, 6) else -1
            rep = y >= 6
            if z == 0:      # LDI LDD LDIR LDDR
                def f():
                    hl = s.get_hl(); de = s.get_de(); v = s.mem[hl]
                    s.wr(de, v)
                    s.set_hl(hl + inc); s.set_de(de + inc)
                    bc = (s.get_bc() - 1) & 0xFFFF; s.set_bc(bc)
                    n = (v + R[A]) & 0xFF
                    R[F] = (R[F] & (FS | FZ | FC)) | (n & FX) | ((n << 4) & FY) | (FP if bc else 0)
                    if rep and bc:
                        s.pc = (s.pc - 2) & 0xFFFF; return 21
                    return 16
            elif z == 1:    # CPI CPD CPIR CPDR
                def f():
                    hl = s.get_hl(); v = s.mem[hl]; a = R[A]
                    r = (a - v) & 0xFF
                    h = (a ^ v ^ r) & FH
                    s.set_hl(hl + inc)
                    bc = (s.get_bc() - 1) & 0xFFFF; s.set_bc(bc)
                    R[F] = (R[F] & FC) | (SZ[r] & ~0x28) | h | FN | (FP if bc else 0)
                    if rep and bc and r != 0:
                        s.pc = (s.pc - 2) & 0xFFFF; return 21
                    return 16
            elif z == 2:    # INI IND INIR INDR
                def f():
                    v = s.io_in(s.get_bc()) & 0xFF
                    hl = s.get_hl(); s.wr(hl, v); s.set_hl(hl + inc)
                    R[B] = (R[B] - 1) & 0xFF
                    R[F] = (SZ[R[B]]) | FN | (R[F] & FC)
                    if rep and R[B]:
                        s.pc = (s.pc - 2) & 0xFFFF; return 21
                    return 16
            else:           # OUTI OUTD OTIR OTDR
                def f():
                    hl = s.get_hl(); v = s.mem[hl]
                    R[B] = (R[B] - 1) & 0xFF
                    s.io_out(s.get_bc(), v); s.set_hl(hl + inc)
                    R[F] = (SZ[R[B]]) | FN | (R[F] & FC)
                    if rep and R[B]:
                        s.pc = (s.pc - 2) & 0xFFFF; return 21
                    return 16
            return f
        return lambda: 8   # undefined ED xx = 8-T NOP

    # ------------------------------------------------- DD / FD prefixes
    def _index(self, which):
        s = self; R = self.R
        op = s.fetch()
        s.r = (s.r & 0x80) | ((s.r + 1) & 0x7F)
        xr = s.ix if which == 'ix' else s.iy

        def setx(v):
            if which == 'ix': s.ix = v & 0xFFFF
            else: s.iy = v & 0xFFFF

        def disp():
            d = s.fetch(); return (xr + (d - 256 if d > 127 else d)) & 0xFFFF

        x, y, z = op >> 6, (op >> 3) & 7, op & 7
        p, q = y >> 1, y & 1

        if op == 0xCB:
            a = disp(); o = s.fetch()
            ox, oy, oz = o >> 6, (o >> 3) & 7, o & 7
            v = s.mem[a]
            if ox == 1:
                res = v & (1 << oy)
                R[F] = (R[F] & FC) | FH | ((a >> 8) & 0x28) | ((FZ | FP) if not res else 0) | (FS if (oy == 7 and res) else 0)
                return 20
            if ox == 0: r = s.rot(oy, v)
            elif ox == 2: r = v & ~(1 << oy) & 0xFF
            else: r = v | (1 << oy)
            s.wr(a, r)
            if oz != 6: R[oz] = r          # undocumented copy to register
            return 23
        if op in (0xDD, 0xFD, 0xED):
            s.pc = (s.pc - 1) & 0xFFFF; return 4    # prefix ignored, re-decode

        # helpers for H/L substitution
        def gethl8(r):
            if r == 4: return xr >> 8
            if r == 5: return xr & 0xFF
            return R[r]

        def sethl8(r, v):
            if r == 4: setx((xr & 0x00FF) | ((v & 0xFF) << 8))
            elif r == 5: setx((xr & 0xFF00) | (v & 0xFF))
            else: R[r] = v & 0xFF

        if x == 0:
            if z == 1 and q == 1:                      # ADD IX,rr
                rr = xr if p == 2 else s.get_rp(p)
                setx(s.add16(xr, rr)); return 15
            if op == 0x21: setx(s.fetch16()); return 14
            if op == 0x22: s.wr16(s.fetch16(), xr); return 20
            if op == 0x2A: setx(s.rd16(s.fetch16())); return 20
            if op == 0x23: setx(xr + 1); return 10
            if op == 0x2B: setx(xr - 1); return 10
            if op in (0x34, 0x35, 0x36):
                a = disp()
                if op == 0x34: s.wr(a, s.inc8(s.mem[a]))
                elif op == 0x35: s.wr(a, s.dec8(s.mem[a]))
                else: s.wr(a, s.fetch())
                return 23 if op != 0x36 else 19
            if y in (4, 5) and z in (4, 5, 6):
                if z == 4: sethl8(y, s.inc8(gethl8(y)))
                elif z == 5: sethl8(y, s.dec8(gethl8(y)))
                else: sethl8(y, s.fetch())
                return 9
        elif x == 1 and op != 0x76:
            if y == 6:
                a = disp(); s.wr(a, R[z]); return 19
            if z == 6:
                a = disp(); R[y] = s.mem[a]; return 19
            if y in (4, 5) or z in (4, 5):
                sethl8(y, gethl8(z)); return 9
        elif x == 2:
            if z == 6:
                a = disp(); s.alu(y, s.mem[a]); return 19
            if z in (4, 5):
                s.alu(y, gethl8(z)); return 9
        else:
            if op == 0xE1: setx(s.pop()); return 14
            if op == 0xE5: s.push(xr); return 15
            if op == 0xE3:
                v = s.rd16(s.sp); s.wr16(s.sp, xr); setx(v); return 23
            if op == 0xE9: s.pc = xr; return 8
            if op == 0xF9: s.sp = xr; return 10
        # not an index instruction: execute as plain opcode
        return 4 + s.main[op]()
