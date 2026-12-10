# Lane tensor: prefill products on CUDA's tensor cores

Patch: `tensor-ail.patch` (2 commits, `git am` onto kksimp/ail `claude/project-thread-5b33g1` at 144bd38d; touches only
std/gpu/{msl,ptx,gpu,token}.ail, the generated compiler/ptx/ptx.ail copy, docs/spec/std-gpu.md and a new test).
No Ail-LLM change is needed: the Prefiller's products pick it up through the translator. Issue: kksimp/ail#2508.

## Commit 1: `simdgroup_multiply_accumulate` -> `mma.sync` (std.gpu.61)

Design (option (a), translator level, chosen over a CUDA-only kernel because it needs no second kernel and every
`simdgroup_*` product of a half matrix gets it):

- The 8x8 SIMD-group layout std.gpu.msl uses (lane l holds row l/4, cols 2(l%4), 2(l%4)+1) is *exactly* the m16n8k8 A
  fragment's top half (`a0`) and the C/D fragment's `c0,c1`. Only B differs: mma wants a lane to hold rows 2t, 2t+1 of
  column g. So:
- **msl.ail**: on CUDA (`Library.with_mma(mode)`), a pre-scan (`col_names`) finds half matrices used only as a product's
  `b`, in `simdgroup_load/store`, with no initializer (gemm's `bm[]`). Those are declared with a column-layout type
  (`t_matc`, Ty sp 3); `simdgroup_load` just computes different addresses for them (no shuffle). A product with a float
  result and a column-layout `b` becomes one OpExtInst of the private set `AIL.simdgroup.1` (instruction 1 half, 2 tf32).
  A column-layout `b` in any other product is turned back into rows with 2 shuffles (`mat_rows`) and emulated as before.
- **ptx.ail**: `Tx.mma` lowers the instruction to `mma.sync.aligned.m16n8k8.row.col.f32.f16.f16.f32` (sm_75) with
  `a1 = 0` and `c2,c3 = 0` (the bottom 8 rows wasted), or the tf32 form (sm_80; the k order permuted alike in a and b).
  `.target` becomes sm_75/sm_80 only when used; `.version 7.0` stays (it has both forms).
- **gpu.ail**: `cu_open` reads the compute capability (`Device.cc`); `Device.msl_mma()` picks the mode.
- f32 x f32 products (planes 0 with `AIL_GPU_GEMM_HALF=0`, `stdf`) keep the shuffles (their bound is 1e-5).

Knobs: `AIL_GPU_CUDA_MMA` unset = half mma on sm_75+; `=0` shuffles (old code); `=tf32` tf32 mma on sm_80+ (f32 range
for activations; same precision). `AIL_GPU_MSL_COLS=1` = column layout with shuffles on any device (test only).

PTX of the Q4_K tile (gemm_u4f, MF_FMT 4, BT 32, halfw), one k-slice product:

```
    cvt.rn.f16.f32 %rs15442, %f7280;          // a: the lane's two activations, rounded to half
    cvt.rn.f16.f32 %rs15443, %f7281;
    mov.b32 %r15441, {%rs15442, %rs15443};
    mov.b32 %r15444, {%rs7288, %rs7289};      // b: two half weights of one column, loaded by column
    mma.sync.aligned.m16n8k8.row.col.f32.f16.f16.f32 {%f7312, %f7313, %f15439, %f15440}, {%r15441, %r15437}, {%r15444}, {%f7304, %f7305, %f15438, %f15438};
```

Per k-step of the BT 32 tile: 768 `shfl.sync` + 544 FMA + ~1100 cvt -> 32 `mma.sync`, 0 shuffles. ptxas 12.9 assembles
every variant (k4/k6/MLX, BT 8/16/32, halfx, both modes) for sm_86 (and sm_75 for half), 0 spills; registers unchanged
(80 for BT 32; 74 instead of 96 with halfx); ptxas time 2.7 s -> 0.13 s.

### Verification here (no GPU)

- `tensor-emu/ptxemu.py` + `test_gemm.py`: a small PTX interpreter (warps as generators, `shfl`, `bar.sync`, and `mma`
  implemented from the PTX ISA fragment tables) runs the translator's real PTX against a NumPy reference (independent
  Q4_K/Q6_K/MLX dequantisers). Baseline PTX: 7.8e-7 max error/magnitude. mma PTX: Q4_K BT32 (64x256x32 and partial
  70x256x37) 8.3e-5 / 9.5e-5, Q6_K BT16 7.1e-5, MLX BT8 32x128 shape 5.9e-5, MLX halfx 1.0e-4, tf32 Q4_K 8.3e-5 (bound 1e-3).
  Negative control (b halves swapped) -> 2.8, so the harness catches layout errors.
  Run: `PYTHONPATH=tensor-emu python3 tensor-emu/test_gemm.py PTX FMT BT BR ROWS COLS NTOK` (PTX from
  `./ail run tensor-emu/dump.ail tools/gpu/msl/gemmf.h "#define MF_FMT 4;#define MF_BT 32;#define MF_HALFW 1" gemm_u4f 1`).
- `./ail check` of the new test, token tests and compiler/main.ail; `./ail fmt --check`; `gen-ptx.py --check`.
- Not verified: real hardware. The fragment layouts are the PTX ISA's m16n8k8 tables (A: row g / g+8, cols 2t, 2t+1;
  B: rows 2t, 2t+1, col g; C/D like A; tf32 A cols t / t+4, B rows t / t+4).
- Side finding: lavapipe with 32-lane subgroups (`LP_NATIVE_VECTOR_WIDTH=1024 AIL_GPU=vulkan`) fails
  tests/cases/std_gpu_msl.ail ("320 values off", simdsum + tiles) and std_gpu_gemmf.ail **on unmodified main** too, so
  it is no oracle here (lavapipe or a Vulkan-translation problem; worth a look on a real Vulkan device).

## Commit 2: small K-quant batches (std.gpu.55)

`Prefiller.kprods` with `ntok <= kq_small()` (default 4 on Vulkan/CUDA, 0 on Metal; `AIL_GPU_KQ_SMALL=N`, max 8, 0 off)
runs the decode step's `KQuant.q4_k_at/q6_k_at` (f32 activations) once a token, bound at the token's offsets of `x` and
`out`, the bias added as the residual. Needs `4 * rows % 256 == 0` (all shapes of the 1.5B). Note these are the generic f32
decode kernels, not the NV half-activation shapes, so a token may cost a bit more than a decode step's products.

## PC test commands (repo root of the patched kksimp/ail, PowerShell)

```
.\ail.ps1 run tests\cases\std_gpu_gemmk.ail                       # expect: gpu gemmk ok   (half mma)
$env:AIL_GPU_CUDA_MMA='tf32'; .\ail.ps1 run tests\cases\std_gpu_gemmk.ail; Remove-Item Env:AIL_GPU_CUDA_MMA
$env:AIL_GPU_CUDA_MMA='0';    .\ail.ps1 run tests\cases\std_gpu_gemmk.ail; Remove-Item Env:AIL_GPU_CUDA_MMA
.\ail.ps1 run tests\cases\std_gpu_gemmf.ail                       # expect: gpu gemmf ok
.\ail.ps1 run tests\cases\std_gpu_token_kq.ail                    # and std_gpu_token.ail, std_gpu_token_big.ail, std_gpu_msl.ail
```
std_gpu_gemmk's numbers are exact in every form, so any failure there is a layout bug, not precision.

## What to time (ail-llm, 1.5B Q4_K_M, `--gpu-token stdh`, prompt 820 / 2952 tokens)

1. `AIL_GPU_CUDA_MMA=0` (old) vs unset (half mma) vs `tf32`.
2. With mma: `AIL_GPU_GEMM_TILE=32` vs `64` (64 should now win more clearly), and `AIL_GPU_CU_TIMING=1` per-kind product times.
3. Short passes: `AIL_GPU_KQ_SMALL=0`, `4`, `8` on 2-8 token passes.
4. Keep `AIL_GPU_GEMM_HALF` default (=1 in stdh): `GEMM_HALF=0` makes the weights f32 and turns the mma off.

## Expected gain

The batch's products were ~1.74 TFLOPS, mostly shuffle-bound (24 shuffles + 32 cvt + 16 FMA a lane per 8x8x8 product).
After: one mma per product; the tile is then bound by the dequantisation (each thread unpacks 16 weights per 32-column
step), the smem traffic and two barriers a step, and the half-wasted m16 shape. My estimate: products 3-5x faster, prompt
~530 -> 1,300-2,000 tok/s on the 3070. Not yet llama.cpp's 12,500.

## Follow-ups (in order of value)

1. Pair two products that share `b` into one m16n8k8 (a1 = the other tile's rows, c2/c3 its accumulator): halves the
   mma count. Needs the second product's operands hoisted past the first's store in ptx.ail, or a CUDA tile in gemmf.h
   written as 16-row A tiles. Then m16n8k16 (two k-slices a instruction).
2. Bigger CUDA tiles (64 tokens x 128 rows, `ldmatrix`), cp.async double-buffering of the weight tile, fewer barriers.
3. int8 mma (m16n8k32 s8) for Q4 x q8 activations as llama.cpp MMQ.
4. Turing (sm_75) gets half mma already; tf32 needs sm_80.
