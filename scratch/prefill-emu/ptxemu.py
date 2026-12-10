"""A small PTX interpreter for the subset std.gpu.ptx writes: enough to run one kernel over a few blocks on the CPU.

Threads run as generators; `shfl.sync`, `mma.sync` and `bar.sync` are collective and resolved once every thread of the warp
(block) reached them. `mma` follows the fragment layouts of the PTX ISA (m16n8k8, f16 and tf32, f32 accumulators).
"""
import re
import struct
import numpy as np

M = {8: 0xFF, 16: 0xFFFF, 32: 0xFFFFFFFF, 64: 0xFFFFFFFFFFFFFFFF}


def f32b(x):
    return struct.unpack("<I", struct.pack("<f", np.float32(x)))[0]


def bf32(b):
    return float(struct.unpack("<f", struct.pack("<I", b & M[32]))[0])


def f64b(x):
    return struct.unpack("<Q", struct.pack("<d", x))[0]


def bf64(b):
    return struct.unpack("<d", struct.pack("<Q", b & M[64]))[0]


def f16b(x):
    return int(np.array([x], dtype=np.float32).astype(np.float16).view(np.uint16)[0])


def bf16(b):
    return float(np.array([b & 0xFFFF], dtype=np.uint16).view(np.float16)[0])


def sx(v, w):
    v &= M[w]
    return v - (1 << w) if v >> (w - 1) else v


def tw(t):
    return int(re.sub(r"[a-z]", "", t)) if t != "pred" else 1


class Kernel:
    def __init__(self, text):
        self.shared = {}
        self.local = {}
        self.params = []
        self.ins = []
        self.labels = {}
        body = False
        for raw in text.split("\n"):
            line = raw.strip()
            if not line or line.startswith("//"):
                continue
            if line.startswith(".param"):
                self.params.append(line.split()[-1].rstrip(","))
                continue
            if line == "{":
                body = True
                continue
            if not body or line == "}":
                continue
            if line.startswith(".reg"):
                continue
            m = re.match(r"\.(shared|local) \.align \d+ \.b8 (\w+)\[(\d+)\];", line)
            if m:
                (self.shared if m.group(1) == "shared" else self.local)[m.group(2)] = int(m.group(3))
                continue
            if re.match(r"^[A-Za-z_]\w*:$", line):
                self.labels[line[:-1]] = len(self.ins)
                continue
            self.ins.append(self.parse(line.rstrip(";")))

    @staticmethod
    def parse(line):
        pred = None
        if line.startswith("@"):
            p, line = line.split(None, 1)
            pred = (p[1:].startswith("!"), p.lstrip("@!"))
        parts = line.split(None, 1)
        op = parts[0]
        ops = []
        if len(parts) > 1:
            s = parts[1]
            depth = 0
            cur = ""
            for ch in s:
                if ch in "{[":
                    depth += 1
                if ch in "}]":
                    depth -= 1
                if ch == "," and depth == 0:
                    ops.append(cur.strip())
                    cur = ""
                else:
                    cur += ch
            if cur.strip():
                ops.append(cur.strip())
        return (pred, op, ops)


class Block:
    def __init__(self, k, ctaid, ntid, mem, params):
        self.k = k
        self.ctaid = ctaid
        self.ntid = ntid
        self.mem = mem
        self.params = params
        self.sbase = {}
        a = 0x10000
        for name, size in k.shared.items():
            self.sbase[name] = a
            a += (size + 15) // 16 * 16
        self.smem = bytearray(a)


class Thread:
    def __init__(self, blk, tid):
        self.b = blk
        self.tid = tid
        self.r = {}
        self.pc = 0
        self.lbase = {}
        a = 0x10000
        for name, size in blk.k.local.items():
            self.lbase[name] = a
            a += (size + 15) // 16 * 16
        self.lmem = bytearray(a)
        self.done = False

    def val(self, o, w=32):
        if o.startswith("%"):
            if o == "%laneid":
                return self.tid % 32
            if o.startswith("%tid."):
                return self.tid if o.endswith("x") else 0
            if o.startswith("%ntid."):
                return self.b.ntid if o.endswith("x") else 1
            if o.startswith("%ctaid."):
                return self.b.ctaid[{"x": 0, "y": 1, "z": 2}[o[-1]]]
            return self.r.get(o, 0)
        if o.startswith("0f"):
            return int(o[2:], 16)
        if o.startswith("0d"):
            return int(o[2:], 16)
        if o.startswith("0x"):
            return int(o[2:], 16) & M[64]
        if re.match(r"^-?\d+$", o):
            return int(o) & M[64]
        if o in self.b.sbase:
            return self.b.sbase[o]
        if o in self.lbase:
            return self.lbase[o]
        raise ValueError("operand " + o)

    def set(self, d, v, w):
        self.r[d] = v & M[w] if w > 1 else v

    def run(self):
        k = self.b.k
        while True:
            if self.pc >= len(k.ins):
                self.done = True
                return
            pred, op, ops = k.ins[self.pc]
            if pred is not None:
                neg, p = pred
                if bool(self.r.get(p, 0)) == neg:
                    self.pc += 1
                    continue
            if op.startswith("shfl") or op.startswith("mma") or op.startswith("bar") or op.startswith("ldmatrix"):
                yield (op, ops, self.pc)
                self.pc += 1
                continue
            if op == "ret":
                self.done = True
                return
            if op == "bra":
                self.pc = k.labels[ops[0]]
                continue
            self.exec(op, ops)
            self.pc += 1

    def mem_rw(self, space, addr, w, store=None):
        n = w // 8
        assert addr % n == 0, "misaligned %d-bit %s access at %x" % (w, space, addr)
        if space == "shared":
            buf, a = self.b.smem, addr
        elif space == "local":
            buf, a = self.lmem, addr
        else:
            buf, a = self.b.mem, addr
        if store is None:
            return int.from_bytes(buf[a:a + n], "little")
        buf[a:a + n] = (store & M[w]).to_bytes(n, "little")

    def addr(self, o):
        inner = o.strip("[]")
        m = re.match(r"(.+?)\+(-?\d+)$", inner)
        if m:
            return self.val(m.group(1), 64) + int(m.group(2))
        return self.val(inner, 64)

    def exec(self, op, ops):
        parts = op.split(".")
        base = parts[0]
        types = [p for p in parts[1:] if re.match(r"^(b|u|s|f)\d+$", p) or p == "pred"]
        t = types[-1] if types else "b32"
        w = tw(t)
        if base == "mov":
            d, a = ops
            if a.startswith("{"):
                xs = [x.strip() for x in a.strip("{}").split(",")]
                pw = w // len(xs)
                v = 0
                for i, x in enumerate(xs):
                    v |= (self.val(x) & M[pw]) << (pw * i)
                self.set(d, v, w)
            elif d.startswith("{"):
                xs = [x.strip() for x in d.strip("{}").split(",")]
                pw = w // len(xs)
                v = self.val(a)
                for i, x in enumerate(xs):
                    self.set(x, v >> (pw * i), pw)
            else:
                self.set(d, self.val(a), w)
            return
        if base == "ld":
            space = parts[1] if parts[1] in ("shared", "global", "local", "param") else "global"
            if space == "param":
                self.set(ops[0], self.b.params[ops[1].strip("[]")], 64)
                return
            a = self.addr(ops[1])
            if ops[0].startswith("{"):
                xs = [x.strip() for x in ops[0].strip("{}").split(",")]
                assert a % (len(xs) * w // 8) == 0, "misaligned vector load at %x" % a
                for i, x in enumerate(xs):
                    self.set(x, self.mem_rw(space, a + i * w // 8, w), w)
            else:
                self.set(ops[0], self.mem_rw(space, a, w), w)
            return
        if base == "st":
            space = parts[1] if parts[1] in ("shared", "global", "local") else "global"
            a = self.addr(ops[0])
            if ops[1].startswith("{"):
                xs = [x.strip() for x in ops[1].strip("{}").split(",")]
                assert a % (len(xs) * w // 8) == 0, "misaligned vector store at %x" % a
                for i, x in enumerate(xs):
                    self.mem_rw(space, a + i * w // 8, w, self.val(x))
            else:
                self.mem_rw(space, a, w, self.val(ops[1]))
            return
        if base == "cvta":
            self.set(ops[0], self.val(ops[1]), 64)
            return
        if base == "cvt" and "tf32" in parts:
            b = self.val(ops[1]) & M[32]
            self.set(ops[0], (b + 0x1000) & 0xFFFFE000, 32)
            return
        if base == "cvt":
            dt, st = types[0], types[1]
            v = self.val(ops[1])
            dw, sw = tw(dt), tw(st)
            # value of the source
            if st.startswith("f"):
                x = bf32(v) if sw == 32 else (bf16(v) if sw == 16 else bf64(v))
            elif st.startswith("s"):
                x = sx(v, sw)
            else:
                x = v & M[sw]
            if "tf32" in parts:
                # cvt.rna.tf32.f32: round to 10 mantissa bits, ties away
                b = v & M[32]
                b = (b + 0x1000) & 0xFFFFE000
                self.set(ops[0], b, 32)
                return
            if dt.startswith("f"):
                if not st.startswith("f"):
                    x = float(x)
                if dw == 32:
                    r = f32b(x)
                elif dw == 16:
                    r = f16b(x)
                else:
                    r = f64b(x)
                self.set(ops[0], r, dw)
            else:
                if st.startswith("f"):
                    x = int(np.trunc(x)) if "rzi" in parts else int(np.rint(x))
                self.set(ops[0], x, dw)
            return
        if base in ("add", "sub", "mul", "div", "rem", "min", "max", "fma", "mad", "neg", "abs"):
            if t.startswith("f"):
                fv = (lambda o: bf32(self.val(o))) if w == 32 else (lambda o: bf64(self.val(o)))
                pack = (lambda x: f32b(x)) if w == 32 else f64b
                xs = [fv(o) for o in ops[1:]]
                f = np.float32 if w == 32 else np.float64
                if base == "add":
                    r = f(f(xs[0]) + f(xs[1]))
                elif base == "sub":
                    r = f(f(xs[0]) - f(xs[1]))
                elif base == "mul":
                    r = f(f(xs[0]) * f(xs[1]))
                elif base == "div":
                    r = f(f(xs[0]) / f(xs[1]))
                elif base == "fma":
                    r = f(float(xs[0]) * float(xs[1]) + float(xs[2]))
                elif base == "neg":
                    r = -xs[0]
                elif base == "abs":
                    r = abs(xs[0])
                elif base == "min":
                    r = min(xs)
                else:
                    r = max(xs)
                self.set(ops[0], pack(r), w)
                return
            signed = t.startswith("s")
            g = (lambda o: sx(self.val(o), w)) if signed else (lambda o: self.val(o) & M[w])
            if base == "mad" and "wide" in parts:
                a, b = g(ops[1]), g(ops[2])
                self.set(ops[0], a * b + self.val(ops[3]), 2 * w)
                return
            if base == "mul" and "wide" in parts:
                self.set(ops[0], g(ops[1]) * g(ops[2]), 2 * w)
                return
            xs = [g(o) for o in ops[1:]]
            if base == "add":
                r = xs[0] + xs[1]
            elif base == "sub":
                r = xs[0] - xs[1]
            elif base == "mul":
                r = xs[0] * xs[1]
            elif base == "mad":
                r = xs[0] * xs[1] + xs[2]
            elif base == "div":
                q = abs(xs[0]) // abs(xs[1])
                r = q if (xs[0] < 0) == (xs[1] < 0) else -q
            elif base == "rem":
                q = abs(xs[0]) // abs(xs[1])
                q = q if (xs[0] < 0) == (xs[1] < 0) else -q
                r = xs[0] - q * xs[1]
            elif base == "neg":
                r = -xs[0]
            elif base == "abs":
                r = abs(xs[0])
            elif base == "min":
                r = min(xs)
            else:
                r = max(xs)
            self.set(ops[0], r, w)
            return
        if base in ("and", "or", "xor", "not"):
            if t == "pred":
                xs = [bool(self.val(o)) for o in ops[1:]]
                r = (xs[0] and xs[1]) if base == "and" else (xs[0] or xs[1]) if base == "or" else (
                    xs[0] != xs[1]) if base == "xor" else (not xs[0])
                self.r[ops[0]] = int(r)
                return
            xs = [self.val(o) & M[w] for o in ops[1:]]
            r = (xs[0] & xs[1]) if base == "and" else (xs[0] | xs[1]) if base == "or" else (
                xs[0] ^ xs[1]) if base == "xor" else ~xs[0]
            self.set(ops[0], r, w)
            return
        if base in ("shl", "shr"):
            a = self.val(ops[1]) & M[w]
            n = self.val(ops[2]) & M[32]
            if base == "shl":
                r = a << n if n < w else 0
            elif t.startswith("s"):
                r = sx(a, w) >> min(n, w - 1)
            else:
                r = a >> n if n < w else 0
            self.set(ops[0], r, w)
            return
        if base == "selp":
            self.set(ops[0], self.val(ops[1]) if self.r.get(ops[3], 0) else self.val(ops[2]), w)
            return
        if base == "setp":
            cmp = parts[1]
            if t.startswith("f"):
                a, b = bf32(self.val(ops[1])), bf32(self.val(ops[2]))
            elif t.startswith("s"):
                a, b = sx(self.val(ops[1]), w), sx(self.val(ops[2]), w)
            else:
                a, b = self.val(ops[1]) & M[w], self.val(ops[2]) & M[w]
            r = {"eq": a == b, "ne": a != b, "lt": a < b, "le": a <= b, "gt": a > b, "ge": a >= b,
                 "ltu": a < b, "leu": a <= b, "gtu": a > b, "geu": a >= b, "equ": a == b, "neu": a != b}[cmp]
            self.r[ops[0]] = int(r)
            return
        raise ValueError("instruction " + op + " " + str(ops))


def ldmatrix(op, lanes, ops):
    """ldmatrix.sync.aligned.m8n8.x4[.trans].shared.b16 {r0..r3}, [addr]: lanes 8j..8j+7 give the rows of matrix j;
    lane l receives (row l/4, cols 2(l%4), +1) of matrix j in rj (of its transpose with .trans)."""
    regs = [x.strip() for x in ops[0].strip("{}").split(",")]
    trans = ".trans" in op
    nm = len(regs)
    addrs = [th.addr(ops[1]) for th in lanes]
    for a in addrs:
        assert a % 16 == 0, "ldmatrix row address not 16-byte aligned: %x" % a
    mats = []
    for j in range(nm):
        m = [[lanes[0].mem_rw("shared", addrs[8 * j + i] + 2 * c, 16) for c in range(8)] for i in range(8)]
        mats.append(m)
    for L, th in enumerate(lanes):
        g, t = L >> 2, L & 3
        for j, r in enumerate(regs):
            m = mats[j]
            if trans:
                lo, hi = m[2 * t][g], m[2 * t + 1][g]
            else:
                lo, hi = m[g][2 * t], m[g][2 * t + 1]
            th.set(r, lo | (hi << 16), 32)


def mma(op, lanes, ops):
    """lanes: 32 threads, ops: operand strings (same in every lane)."""
    d, a, b, c = [[x.strip() for x in o.strip("{}").split(",")] for o in ops]
    if ".m16n8k16." in op:
        A = np.zeros((16, 16))
        B = np.zeros((16, 8))
        C = np.zeros((16, 8))
        for L, th in enumerate(lanes):
            g, t = L >> 2, L & 3
            av = [th.val(x) for x in a]
            for i, (r, c0) in enumerate([(g, 0), (g + 8, 0), (g, 8), (g + 8, 8)]):
                A[r][2 * t + c0], A[r][2 * t + c0 + 1] = bf16(av[i]), bf16(av[i] >> 16)
            bv = [th.val(x) for x in b]
            for i, k0 in enumerate([0, 8]):
                B[2 * t + k0][g], B[2 * t + k0 + 1][g] = bf16(bv[i]), bf16(bv[i] >> 16)
            cv = [bf32(th.val(x)) for x in c]
            C[g][2 * t], C[g][2 * t + 1], C[g + 8][2 * t], C[g + 8][2 * t + 1] = cv
        D = A @ B + C
        for L, th in enumerate(lanes):
            g, t = L >> 2, L & 3
            vs = [D[g][2 * t], D[g][2 * t + 1], D[g + 8][2 * t], D[g + 8][2 * t + 1]]
            for x, v in zip(d, vs):
                th.set(x, f32b(v), 32)
        return
    tf32 = ".tf32" in op
    A = np.zeros((16, 8))
    B = np.zeros((8, 8))
    C = np.zeros((16, 8))
    for L, th in enumerate(lanes):
        g, t = L >> 2, L & 3
        if tf32:
            av = [bf32(th.val(x)) for x in a]
            A[g][t], A[g + 8][t], A[g][t + 4], A[g + 8][t + 4] = av
            bv = [bf32(th.val(x)) for x in b]
            B[t][g], B[t + 4][g] = bv
        else:
            a0, a1 = th.val(a[0]), th.val(a[1])
            A[g][2 * t], A[g][2 * t + 1] = bf16(a0), bf16(a0 >> 16)
            A[g + 8][2 * t], A[g + 8][2 * t + 1] = bf16(a1), bf16(a1 >> 16)
            b0 = th.val(b[0])
            B[2 * t][g], B[2 * t + 1][g] = bf16(b0), bf16(b0 >> 16)
        cv = [bf32(th.val(x)) for x in c]
        C[g][2 * t], C[g][2 * t + 1], C[g + 8][2 * t], C[g + 8][2 * t + 1] = cv
    D = A @ B + C
    for L, th in enumerate(lanes):
        g, t = L >> 2, L & 3
        vs = [D[g][2 * t], D[g][2 * t + 1], D[g + 8][2 * t], D[g + 8][2 * t + 1]]
        for x, v in zip(d, vs):
            th.set(x, f32b(v), 32)


def run_block(k, ctaid, ntid, mem, params):
    blk = Block(k, ctaid, ntid, mem, params)
    ths = [Thread(blk, i) for i in range(ntid)]
    gens = [th.run() for th in ths]
    wait = [None] * ntid
    alive = [True] * ntid

    def advance(i):
        try:
            wait[i] = next(gens[i])
        except StopIteration:
            alive[i] = False
            wait[i] = None

    for i in range(ntid):
        advance(i)
    while any(alive):
        progressed = False
        for w0 in range(0, ntid, 32):
            idx = [i for i in range(w0, w0 + 32) if alive[i]]
            if not idx:
                continue
            ws = [wait[i] for i in idx]
            if ws[0][0].startswith("bar"):
                continue
            pcs = {x[2] for x in ws}
            if len(pcs) != 1 or len(idx) != 32:
                raise RuntimeError("divergent warp at a collective op: pcs %s" % pcs)
            op, ops, _ = ws[0]
            if op.startswith("shfl"):
                # shfl.sync.idx.b32 d, a, lane, 31, -1 / bfly
                mode = op.split(".")[2]
                srcv = [ths[i].val(ops[1]) for i in idx]
                for j, i in enumerate(idx):
                    ln = ths[i].val(ops[2]) & 31
                    s = ln if mode == "idx" else (j ^ ln)
                    ths[i].set(ops[0], srcv[s], 32)
            elif op.startswith("ldmatrix"):
                ldmatrix(op, [ths[i] for i in idx], ops)
            else:
                mma(op, [ths[i] for i in idx], ops)
            for i in idx:
                advance(i)
            progressed = True
        if not progressed:
            if all(wait[i][0].startswith("bar") for i in range(ntid) if alive[i]):
                for i in range(ntid):
                    if alive[i]:
                        advance(i)
            else:
                raise RuntimeError("deadlock")
