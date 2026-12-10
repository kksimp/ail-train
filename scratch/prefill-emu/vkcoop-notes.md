# Lane vkcoop: prefill products on Vulkan cooperative matrices (tensor cores)

Issue: kksimp/ail#2508. Base: kksimp/ail `claude/project-thread-5b33g1` at 144bd38d (batch + flash + submit).
Patches: `vkcoop-ail.patch` (kksimp/ail 5c9dc67f on 144bd38d, one commit, `git am`), `vkcoop-llm.patch` (Ail-LLM, USAGE.md only, one sentence on the knob).
Untested on a GPU with the extension: this container has only lavapipe (no cooperative matrix).

## Design (option b-lite: the translator gets cooperative-matrix types; one new MSL kernel)
- Lowering the existing 8x8 `simdgroup_matrix` code to 16x16 cooperative matrices in the translator is not possible:
  the 16x16 matrix's lane layout is opaque, so 8x8 blocks cannot be regrouped. A raw SPIR-V builder kernel (option a) would
  duplicate the Q4_K/Q6_K/MLX dequantisers by hand. So:
- **`std/gpu/msl.ail`**: new types `coop_half16x16_a`, `coop_half16x16_b`, `coop_float16x16_acc` (TY_COOP,
  `OpTypeCooperativeMatrixKHR`, subgroup scope, 16x16), `coop_float16x16_acc(v)` (`OpCompositeConstruct`),
  `coop_load/coop_store(m, threadgroup_ptr, stride, col_major)` (`OpCooperativeMatrixLoadKHR/StoreKHR`, pointer an
  `OpAccessChain` into a typed `threadgroup` array) and `coop_multiply_accumulate(d, a, b, c)` (`OpCooperativeMatrixMulAddKHR`).
  Capability `CooperativeMatrixKHR` + `OpExtension "SPV_KHR_cooperative_matrix"` when used; `Kernel.coop` flags it.
  This is the standard KHR form, so `std.gpu.ptx` could later lower the same ops to `mma.sync` (the tensor lane chose its own
  `AIL.simdgroup.1` ext-inst on 8x8 blocks instead; the two do not touch each other: coop kernels are only built for Vulkan).
- **`tools/gpu/msl/gemmf.h`**: new kernel `gemm_c16` under `#ifdef MF_COOP` (Metal never sees it). Same buffers,
  constants, tile order (`MF_ORDER`), formats (`MF_FMT` 0/4/6 via the shared `mf_kweights`), 128 threads, tile `MF_BT`
  (32 or 64) tokens x 64 rows, steps of 32 columns. Weights and activations go to `threadgroup half` tiles (rows of 40
  halves = 80 B), 2x2 subgroups, each `MF_BT/32` x 2 accumulators of 16x16 f32; A = activations row-major, B = weight tile
  column-major (the weight tile's rows are B's columns), 2 MMAs of K=16 a step; results via `threadgroup float cs` to `out`
  (+bias, partial tiles, `ostride/obase`). 26 KB of workgroup memory at bt 64. Regenerated into quant.ail with
  `tools/gpu/gen_quant_msl.py`.
- **`std/gpu/gpu.ail`** (`vk_open`): `vk_coop_ok` checks `VK_KHR_cooperative_matrix` in
  `vkEnumerateDeviceExtensionProperties`, the `cooperativeMatrix` feature (features2 chain), and that MSL kernels with
  halves run; `vk_coop_enable` appends the feature struct to the device's feature chain and enables the extension name.
  New state bit `VK_MSL_COOP`, `pub fn Device.coop_matrix()` (also requires 32-lane subgroups). `vk_msl_pipeline` refuses
  a `coop` kernel elsewhere. `compiler/rt/native/gpu_vk.ail` is the language `gpu` runtime, not std.gpu: not touched.
- **Shape query**: `vkGetPhysicalDeviceCooperativeMatrixPropertiesKHR` is an extension entry point; the loader does not
  export it and AIL's FFI cannot call a function pointer from `vkGetInstanceProcAddr`. So the 16x16x16 f16->f32 subgroup
  shape is assumed by vendor: NVIDIA (0x10DE) by default (every NVIDIA driver with the extension lists it);
  `AIL_GPU_VK_COOP=1` forces any device with the extension (AMD RDNA3 should work; Intel lists 8x8x16, so no).
  A follow-up AIL issue for "call a C function pointer" would let it query properly.
- **`std/gpu/quant.ail`**: `pub fn gemm_c_pipeline(dev, fmt, bt)`; jobs reuse `gemm_f_job_shape` (br 64) / `gemm_k_job`.
- **`std/gpu/token.ail`**: `Prefiller.coop_tile(ntok)`: on when `dev.coop_matrix()`, the weights' tile is half
  (`halfw`, i.e. planes -1 / stdh by default) and ntok > 16; tile 64 past 32 tokens, else 32 (`AIL_GPU_GEMM_TILE` 32|64
  overrides). Used by `fprod` (MLX), `kprods` (K-quant) and the batched K-quant head.

## Knobs
- `AIL_GPU_VK_COOP=0`: never enables the extension -> exactly the old path (A/B).
- `AIL_GPU_VK_COOP=1`: enable on any vendor with the extension + feature.
- `AIL_GPU_GEMM_TILE=32|64`: coop tile.
- Precision: the activation tile is rounded to half (as `AIL_GPU_GEMM_HALFX=1`), the spec bound of
  `gemm_f_pipeline(dev, bt, true, true)` (2e-3 of the terms' magnitudes). Only in the half-weight mode (stdh default).

## Validation done here
- All 12 variants (fmt 0/4/6 x bt 32/64 x order 0/4) translate and pass `spirv-val --target-env vulkan1.3`
  (8 MulAdd + 8 loads at bt 64, unrolled, constant indices into the accumulator array).
- `./ail check` (layer.ail, coopbench) and `ail fmt`; test and bench below on lavapipe (prints ok, no coop there; checks vk_open still works,
  with and without `AIL_GPU_VK_COOP=1`).

## On the PC (Windows, RTX 3070), from the kksimp/ail root with the patch applied
1. Correctness: `$env:AIL_GPU="vulkan"; .\ail.ps1 run tests\cases\std_gpu_gemmc.ail` -> `gpu gemmc ok` (it checks MLX
   against a CPU product, Q4_K/Q6_K against `gemm_k_pipeline`, tiles 32/64, partial tiles, offsets, stacked output).
   Also rerun `tests\cases\std_gpu_gemmf.ail`, `std_gpu_token.ail`, `std_gpu_token_kq.ail`, `std_gpu_token_big.ail`
   (they now take the coop path in the Prefiller where halfw).
2. Product bench: `$env:AIL_GPU="vulkan"; .\ail.ps1 run tools\gpu\layer\coopbench.ail 20` -> per-matrix ms and TFLOP/s of
   the simdgroup product vs coop32/coop64 for 128 and 512 tokens, and the largest output difference.
3. End to end (Ail-LLM, pinned to the patched AIL): the prompt run as today with `--gpu-token stdh` on the Q4_K_M GGUF, then
   the same with `$env:AIL_GPU_VK_COOP="0"`. Compare prompt tok/s and the generated tokens.

## Expected gain
The products are ~90% of a batch and today run the 8x8 products as 16 shuffles + FMAs a lane (well under 1 TFLOP/s
effective). The 3070 does ~70 TFLOP/s dense f16 on tensor cores; this kernel will be bound by dequantisation, the half
stores to workgroup memory and two barriers a 32-column step, not the MMAs. Guess: products 3-6x faster, prompt from
~650 to ~1,800-3,000 tok/s at 256-512 token batches. Not llama.cpp's 9-10k: that needs larger tiles (128x128,
BK 64+), double-buffered shared memory, vectorised dequant and coopmat2. Next steps if the bench shows MMA is not the bound:
tile 128 rows (8 subgroups), BK 64 to halve barriers, `half2` stores, and loading A straight from device memory.

## Risks
- Untested on real hardware: layout semantics of coop load/store (row- vs column-major for B) are my reading of the
  KHR spec; the GPU test will show a wrong layout at once (every element off).
- Vendor assumption for the shape (see above).
- f16 range: activations above 65504 become inf in the tile (the decode path in stdh already stores half activations,
  so the same range holds).
- Translator: `coop_load/store` only through typed `threadgroup` arrays (not cast views, not device pointers).
- Ail-LLM needs a `.ail-version` bump to the landed AIL commit (the USAGE.md note only).
