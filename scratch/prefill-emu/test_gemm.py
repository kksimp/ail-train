"""Runs gemm_u4f's PTX (from std.gpu.msl + std.gpu.ptx) in ptxemu against a NumPy reference.

    python3 test_gemm.py PTX FMT BT BR ROWS COLS NTOK [HALFX]
FMT 4 Q4_K, 6 Q6_K, 0 MLX 4-bit (group 64, half scales).
"""
import sys
import struct
import numpy as np
import ptxemu

rng = np.random.default_rng(7)


def q4k_blocks(rows, cols):
    nb = cols // 256
    raw = bytearray()
    W = np.zeros((rows, cols))
    for r in range(rows):
        for b in range(nb):
            d = np.float16(rng.uniform(0.001, 0.02))
            dm = np.float16(rng.uniform(0.001, 0.02))
            sc = rng.integers(0, 256, 12, dtype=np.uint8)
            qs = rng.integers(0, 256, 128, dtype=np.uint8)
            raw += np.array([d, dm], dtype=np.float16).tobytes() + sc.tobytes() + qs.tobytes()
            q = sc.astype(int)

            def scm(j):
                if j < 4:
                    return q[j] & 63, q[j + 4] & 63
                return (q[j + 4] & 0xF) | ((q[j - 4] >> 6) << 4), (q[j + 4] >> 4) | ((q[j] >> 6) << 4)
            for c in range(4):
                for h in range(2):
                    s, m = scm(2 * c + h)
                    for l in range(32):
                        qq = (int(qs[32 * c + l]) >> (4 * h)) & 15
                        W[r, b * 256 + 64 * c + 32 * h + l] = float(d) * s * qq - float(dm) * m
    return bytes(raw), W


def q6k_blocks(rows, cols):
    nb = cols // 256
    raw = bytearray()
    W = np.zeros((rows, cols))
    for r in range(rows):
        for b in range(nb):
            ql = rng.integers(0, 256, 128, dtype=np.uint8)
            qh = rng.integers(0, 256, 64, dtype=np.uint8)
            sc = rng.integers(-60, 60, 16).astype(np.int8)
            d = np.float16(rng.uniform(0.0005, 0.003))
            raw += ql.tobytes() + qh.tobytes() + sc.tobytes() + np.array([d], dtype=np.float16).tobytes()
            for n in range(2):
                for l in range(32):
                    isc = l // 16
                    q1 = ((int(ql[64 * n + l]) & 0xF) | (((int(qh[32 * n + l]) >> 0) & 3) << 4)) - 32
                    q2 = ((int(ql[64 * n + l + 32]) & 0xF) | (((int(qh[32 * n + l]) >> 2) & 3) << 4)) - 32
                    q3 = ((int(ql[64 * n + l]) >> 4) | (((int(qh[32 * n + l]) >> 4) & 3) << 4)) - 32
                    q4 = ((int(ql[64 * n + l + 32]) >> 4) | (((int(qh[32 * n + l]) >> 6) & 3) << 4)) - 32
                    base = b * 256 + 128 * n
                    W[r, base + l] = float(d) * sc[8 * n + isc + 0] * q1
                    W[r, base + l + 32] = float(d) * sc[8 * n + isc + 2] * q2
                    W[r, base + l + 64] = float(d) * sc[8 * n + isc + 4] * q3
                    W[r, base + l + 96] = float(d) * sc[8 * n + isc + 6] * q4
    return bytes(raw), W


def mlx_blocks(rows, cols, group):
    codes = rng.integers(0, 16, (rows, cols))
    raw = bytearray()
    for r in range(rows):
        for j in range(cols // 2):
            raw.append(int(codes[r, 2 * j]) | (int(codes[r, 2 * j + 1]) << 4))
    g = cols // group
    s = rng.uniform(0.01, 0.05, (rows, g)).astype(np.float16)
    bb = rng.uniform(-0.3, 0.0, (rows, g)).astype(np.float16)
    W = codes * np.repeat(s.astype(float), group, 1) + np.repeat(bb.astype(float), group, 1)
    return bytes(raw), s.tobytes(), bb.tobytes(), W


def main():
    path, fmt, bt, br, rows, cols, ntok = sys.argv[1], *map(int, sys.argv[2:8])
    k = ptxemu.Kernel(open(path).read())
    group = 64
    if fmt == 4:
        w, W = q4k_blocks(rows, cols)
        sc = bi = b"\0" * 16
    elif fmt == 6:
        w, W = q6k_blocks(rows, cols)
        sc = bi = b"\0" * 16
    else:
        w, sc, bi, W = mlx_blocks(rows, cols, group)
    x = rng.normal(0, 1.0, (ntok, cols)).astype(np.float32)
    x[0, 3] = 300.0  # a large activation
    bias = rng.normal(0, 1, rows).astype(np.float32)
    mem = bytearray(1 << 24)
    at = [0x1000]

    def put(b):
        a = at[0]
        mem[a:a + len(b)] = b
        at[0] = (a + len(b) + 255) // 256 * 256
        return a
    bw, bsc, bbi, bx, bbias = put(w), put(sc), put(bi), put(x.tobytes()), put(bias.tobytes())
    bout = put(b"\0" * (4 * rows * ntok))
    nrt = (rows + br - 1) // br
    ntt = (ntok + bt - 1) // bt
    groups = nrt * ntt
    consts = [rows, cols, ntok, group, 0, 1, rows, 0]
    blk = struct.pack("<q", groups * 128) + b"".join(struct.pack("<Q", a) for a in [bw, bsc, bbi, bx, bbias, bout])
    blk += b"".join(struct.pack("<i", c) for c in consts)
    ba = put(blk)
    for g in range(groups):
        ptxemu.run_block(k, (g, 0, 0), 128, mem, {"c0": ba})
    got = np.frombuffer(bytes(mem[bout:bout + 4 * rows * ntok]), dtype=np.float32).reshape(ntok, rows)
    Wh = W.astype(np.float16).astype(float)
    want = x.astype(float) @ Wh.T + bias
    mag = np.abs(x.astype(float)) @ np.abs(Wh.T) + np.abs(bias)
    err = np.abs(got - want) / mag
    print("%s: max error / magnitude %.3g (mean %.3g)" % (path.split("/")[-1], err.max(), err.mean()))


main()
