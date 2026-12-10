# Lane tensor2: the cooperative-matrix product (`gemm_c16`) on CUDA's tensor cores

Patch: `tensor2-ail.patch` (one commit, `git am` onto kksimp/ail `claude/project-thread-5b33g1` at 087ab0f7). Touches
std/gpu/{ptx,gpu,msl,quant,token}.ail, the generated compiler/ptx/ptx.ail copy (`tools/gpu/gen-ptx.py`),
docs/spec/std-gpu.md and tests/cases/std_gpu_gemmc.ail. No Ail-LLM change is needed (the Prefiller picks it up).
Issue: kksimp/ail#2508.

## What

The vkcoop kernel `gemm_c16` (tools/gpu/msl/gemmf.h, `MF_COOP`) now runs on CUDA unchanged: `std.gpu.ptx` lowers the
`SPV_KHR_cooperative_matrix` ops that std.gpu.msl emits.

- **Types** (`OpTypeCooperativeMatrixKHR`, 16x16, subgroup scope): kind `TK_COOP`, 8 registers a lane holding the
  `mma.sync` fragments (g = lane/4, t = lane%4). A and accumulator: component `4h + 2i + e` = (row g + 8i, col 2t + e + 8h).
  B: (k 2t + e + 8i, n g + 8h). So the A matrix is exactly the m16n8k16 A fragment, and each 8-column half h of B and of
  the accumulator is one m16n8k16 B / C-D fragment. Arrays of them (`acc[2][2]`) stay in registers (constant indices).
- **`OpCooperativeMatrixMulAddKHR`**: per 8-column half, one `mma.sync.aligned.m16n8k16.row.col.f32.f16.f16.f32`
  when the device is sm_80+, else two `m16n8k8` (k 0..7, then 8..15; sm_75). New `ptx.from_spirv_for(words, cc)`;
  `Device.cu_pipeline` passes the device's cc (`from_spirv` = `from_spirv_for(words, 0)` = the sm_75 form).
- **Loads**: a half load from workgroup memory whose rows are provably 16-byte aligned (constant stride, stride*2 % 16 == 0,
  pointer alignment known) is one `ldmatrix.sync.aligned.m8n8.x4[.trans].shared.b16` (lane 8j+i gives row i of 8x8 block j;
  `.trans` when the layout runs across the fragment pairs: A column-major, B row-major). Otherwise each pair of components
  is one `ld.v2` when adjacent and aligned, else two scalar loads; a run-time stride works too.
- **Stores / fill**: accumulator stores are `st.shared.v2.f32` per pair where adjacent+aligned (row-major acc), else scalar.
  `coop_float16x16_acc(v)` is a broadcast move.
- **Alignment proof** (`Tx.align_scan`): a small known-trailing-zeros dataflow over `IAdd/ISub/IMul/Shl/And`, conversions,
  phis and single-scalar function variables (optimistic fixpoint, sound fallback), plus `Ptr.al` through access chains.
  Workgroup arrays are now declared `.align 16` (was 8). In gemm_c16 every load becomes ldmatrix and every store v2.
- **gpu.ail**: `Device.coop_matrix()` is true on CUDA with cc >= 75 unless `AIL_GPU_CUDA_COOP=0`. That makes
  `quant.gemm_c_pipeline` work there and `Prefiller.coop_tile` choose it for batches > 16 tokens with half weights (stdh),
  tile 64 past 32 tokens (`AIL_GPU_GEMM_TILE=32|64` overrides). The 8x8 `simdgroup` mma path (tensor lane) is untouched and
  still serves everything else (flash attention, small batches, `AIL_GPU_CUDA_COOP=0`).

PTX per 32-column step of the bt-64 tile (a warp): 8 ldmatrix.x4 + 16 m16n8k16 (sm_86) / 32 m16n8k8 (sm_75), 0 shuffles.
ptxas 12.9 (`-arch=sm_86` and `sm_75`) assembles all 24 variants (fmt 0/4/6 x bt 32/64 x order 0/4 x cc 75/86): 0 spills,
72-80 registers at bt 32, 113-128 at bt 64, 26 KB smem at bt 64.

## Verification here (no GPU)

`tensor-emu/` (updated): `ptxemu.py` now has `ldmatrix` (x4, `.trans`, 16-byte alignment asserted), `mma m16n8k16` from
the PTX ISA fragment tables, and asserts alignment of every scalar and vector ld/st.
- `test_gemm.py` on gemm_c16 PTX: Q4_K bt64 70x256x37 (cc86) 9.5e-5, Q4_K bt32 order 4 64x512x40 (cc75) 5.3e-5,
  Q6_K bt64 128x256x64 (cc86) 7.7e-5, Q6_K bt32 (cc75) 7.2e-5, MLX bt32 130x128x70 (cc86) 9.9e-5, MLX bt64 100x192x65
  (cc75) 8.7e-5 (max error / magnitude; x is rounded to half in the kernel, not in the reference).
- `test_coop.py` + `coopk.h` (one warp, every layout): ldmatrix plain and `.trans`, unaligned offsets (scalar path),
  run-time stride, v2 pair loads, col-major acc load/store, at cc 75 and 86: 12/12 within 7e-7.
- Negative controls: ldmatrix forced `.trans` -> 26.1; B registers swapped in m16n8k16 -> 2.9; A k-halves swapped in the
  sm_75 pair -> 7.1. So the harness catches layout errors.
- Regression: gemm_u4f via the 8x8 mma path 8.3e-5 and the shuffle path 7.8e-7 as before.
- `tests/cases/std_gpu_gemmc.ail` now also translates the coop test kernel for sm_75 and sm_86 and checks the
  ldmatrix / mma counts (runs with no GPU): `gpu gemmc ok`. fmt --check clean, gen-ptx --check clean, CLI rebuilt with the
  new compiler/ptx copy.
- Not verified: real hardware. The layouts are the PTX ISA's (m16n8k16 A a0..a3 = (g,2t),(g+8,2t),(g,2t+8),(g+8,2t+8);
  B b0,b1 = k 2t / 2t+8, n g; ldmatrix lane l gets row l/4, cols 2(l%4), +1 of matrix j).

Reproduce (from the patched kksimp/ail root, `E=.../tensor-emu`):
```
AIL_NATIVE_FRESH=1 ./ail run $E/dump.ail tools/gpu/msl/gemmf.h "#define MF_COOP 1;#define MF_FMT 4;#define MF_BT 64;#define MF_HALFW 1;#define MF_HALFX 1;#define MF_ORDER 0" gemm_c16 1 86 > c16.ptx
PYTHONPATH=$E python3 $E/test_gemm.py $PWD/c16.ptx 4 64 64 70 256 37
```
(dump.ail args: SRC DEFS KERNEL MMA_MODE CC.)

## PC test commands (RTX 3070, kksimp/ail root with the patch, PowerShell)

```
$env:AIL_GPU="cuda"
.\ail.ps1 run tests\cases\std_gpu_gemmc.ail          # gpu gemmc ok  (now runs the MLX/Q4_K/Q6_K checks on CUDA)
.\ail.ps1 run tools\gpu\layer\coopbench.ail 20       # simdgroup product vs coop32/coop64 per matrix, ms + TFLOP/s
.\ail.ps1 run tests\cases\std_gpu_gemmk.ail
.\ail.ps1 run tests\cases\std_gpu_token.ail; .\ail.ps1 run tests\cases\std_gpu_token_kq.ail; .\ail.ps1 run tests\cases\std_gpu_token_big.ail
$env:AIL_GPU_CUDA_COOP="0"; .\ail.ps1 run tests\cases\std_gpu_token_kq.ail; Remove-Item Env:AIL_GPU_CUDA_COOP
```
A layout bug would show as every element off in std_gpu_gemmc (not a tolerance miss).

## What to time (Ail-LLM pinned to the patched AIL, 1.5B Q4_K_M, `--gpu-token stdh`, prompts 820 / 2952 tokens, batch 512)

1. CUDA default (coop) vs `AIL_GPU_CUDA_COOP=0` (old 8x8 mma path) vs Vulkan coop (`AIL_GPU=vulkan`): prompt tok/s and the
   generated text (must match).
2. `AIL_GPU_GEMM_TILE=32` vs `64` with coop; `AIL_GPU_CU_TIMING=1` per-kind product ms (was gate_up 106.7, down 76.9,
   qkv 20.4, o 11.3 a 512 batch).
Expected: products near Vulkan's 75 ms a batch (same kernel, same mma shape as the driver's coopmat), so prompt
~3,000 tok/s at 820 tokens, maybe a bit more (CUDA graphs, no descriptor overhead).

## Knobs
- `AIL_GPU_CUDA_COOP=0`: CUDA never uses gemm_c16 (back to the tensor lane's m16n8k8 path).
- `AIL_GPU_GEMM_TILE=32|64`: the coop tile (default 64 past 32 tokens).

## Risks
- Untested on hardware (emulator + ptxas only). ldmatrix needs the whole warp converged; gemm_c16 calls it in uniform flow,
  as Vulkan requires too.
- 128 registers at bt 64 (sm_86): 4 blocks/SM by registers, 3 by smem (26 KB); same occupancy class as Vulkan's.
- The sm_75 form (2x m16n8k8) is untested on Turing hardware; 3070 uses m16n8k16.
- f16 range of activations (as on Vulkan coop and stdh decode).
- Fallback item (AIL_GPU_GEMM_TILE=64 default on CUDA, paired 8x8 tiles) was not needed and is not done.
