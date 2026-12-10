"""Runs the PTX of coopk.h (one warp) in ptxemu against NumPy: python3 test_coop.py PTX 'OA SA LA OB SB LB OC SC LC OD SD LD' S"""
import sys, struct
import numpy as np
import ptxemu

path, spec, s = sys.argv[1], sys.argv[2], int(sys.argv[3])
OA, SA, LA, OB, SB, LB, OC, SC, LC, OD, SD, LD = [int(v) if v != "s" else s for v in spec.split()]
rng = np.random.default_rng(3)
x = rng.normal(0, 1, 1920).astype(np.float32)
a = x[:640].astype(np.float16).astype(float)
b = x[640:1280].astype(np.float16).astype(float)
c = x[1280:].astype(float).copy()

def at(o, st, lay, r, q):
    return o + (r * st + q if lay == 0 else q * st + r)

A = np.array([[a[at(OA, SA, LA, r, q)] for q in range(16)] for r in range(16)])
B = np.array([[b[at(OB, SB, LB, r, q)] for q in range(16)] for r in range(16)])
C = np.full((16, 16), 0.5) if LC < 0 else np.array([[c[at(OC, SC, LC, r, q)] for q in range(16)] for r in range(16)])
D = A @ B + C
for r in range(16):
    for q in range(16):
        c[at(OD, SD, LD, r, q)] = D[r, q]
k = ptxemu.Kernel(open(path).read())
mem = bytearray(1 << 16)
bx, bout, blk = 0x1000, 0x3000, 0x6000
mem[bx:bx + 4 * 1920] = x.tobytes()
mem[blk:blk + 28] = struct.pack("<qQQi", 32, bx, bout, s)
ptxemu.run_block(k, (0, 0, 0), 32, mem, {"c0": blk})
got = np.frombuffer(bytes(mem[bout:bout + 4 * 640]), dtype=np.float32)
err = np.abs(got - c).max()
print("%s [%s]: max error %.3g %s" % (path.split("/")[-1], spec, err, "ok" if err < 1e-4 else "FAIL"))
