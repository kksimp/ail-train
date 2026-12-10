# Lane metal: an MLX-shaped prefill product on Metal (`gemm_mx`)

Patch: `metal-ail.patch`. It is one commit (kksimp/ail 73375ed1) on `claude/project-thread-5b33g1` at fb2b2c59. Apply it with `git am`. There is no Ail-LLM change, because the Prefiller picks it up from the env knob.

## What
- **`tools/gpu/msl/gemmx.h`, kernel `gemm_mx` (Metal only).** `tools/gpu/gen_quant_msl.py` generates it into `std/gpu/quant.ail` as `GEMMX_MSL`.
  - It is an algorithm port of MLX's `affine_qmm_t` (`qmm_t_impl`, `QuantizedBlockLoader`, steel `BlockMMA`/`BaseMMAFrag`). MLX is MIT-licensed, and the header carries the attribution. I read the v0.30.0 sources (mlx-lm 0.32.2 uses that line). On an M2, MLX's `qmm` uses BM=BN=BK=32 with 2x2 SIMD groups. The NAX path is M5 / macOS 26.2 only.
  - What it takes from MLX:
    - 128 threads.
    - Tiles of 32 tokens x 32 rows x 32 columns.
    - Each SIMD group holds 2x2 8x8 accumulators, interleaved with a stride of 16.
    - Half tiles with rows padded by 8 halves, so the fragment loads have no bank conflicts.
    - Fragments are loaded element by element into each lane's two numbers (`thread_elements`, MLX's `get_coord` layout) and converted to float, so the multiply is float x float. Today's kernel multiplies float x half.
    - Results go from the fragments straight to device memory. There is no threadgroup `cs` round trip and no final two barriers.
  - What it adds:
    - The next step's device loads are issued before this step's products (`pf`, on by default).
    - Weights are dequantised as `uint` -> `uchar4` -> `float4` fma, with one rounding to half and `half4` stores.
- **Knobs, in `quant.GemmX` and `AIL_GPU_GEMM_MX="BM BN BK [words]"`:**
  - BM 32 or 64; BN 32, 64 or 128; BK 32 or 64. The tiles must fit 32 KiB, otherwise it traps.
  - `hmma`: half fragments (half x half -> float).
  - `sgl`: `simdgroup_load` (B transposed) instead of element loads.
  - `xf`: an f32 activations' tile.
  - `db`: double-buffered tiles, one barrier a step.
  - `nopf`: MLX's load order.
  - `xh` (benchmark only): x is half in device memory. It measures what making the producing jobs write half activations would buy.
- **Prefiller (`std/gpu/token.ail`, `fprod`).** On Metal with **`AIL_GPU_GEMM_KERNEL=mlx`**, batches of more than 16 tokens use `gemm_mx` for every MLX product (qkv, o, gate_up, down, head). This applies only with half weights, i.e. stdh.
  - **It is opt-in. The default is unchanged**, because it is untimed.
  - The activations stay f32 in device memory. They are rounded to half in the tile, which is the bound of `AIL_GPU_GEMM_HALFX=1`.
  - `AIL_GPU_GEMM_MX="32 32 32 xf"` keeps them f32, which gives the current kernel's precision.
- **Spec** std.gpu.55 has one added paragraph. `card-spec-audit` reports 0 missing and `check-doc-links` 0 broken.

On the brief's question: the Prefiller's activations are f32 (`x`, `h`, `a`, ...). Writing half would mean changing every producing job (rms+pack, swiglu, attn out) and the buffers. The bench's `xh` rows show what that is worth before anyone does it.

## Verified here (no GPU)
- `tools/gpu/test_gemmx.sh` runs the kernel as C++ under ASan/UBSan.
  - The harness has 128 threads with real threadgroup barriers. Each lane owns its two numbers in Apple's fragment layout, so element loads, `thread_elements`, `simdgroup_load` and the stores are all exercised in that layout.
  - It compares against a double-precision product over 5 cases:
    - partial token and row tiles;
    - groups of 32 and 64;
    - f16 and bf16 scales;
    - a bias;
    - an `ostride`/`obase` slice, checked for no stray writes.
  - **13 configurations pass, worst error 1.6e-4 of the terms' magnitudes**, against a bound of 2e-3. They cover default, nopf, hmma, hmma+sgl, xf, db, 64x32 with order 4, 32x64, 64x64 hmma+sgl+db, BK 64, 64x64x64 with order 3, 32x128 and xh.
  - Three negative controls are all caught: the wrong B index, the wrong SIMD-group offset (an ASan out-of-range access) and the wrong prefetch step.
- `gen_quant_msl.py --check` is clean.
- `ail check` passes on `std_gpu_gemmf`, `std_gpu_token` and `mxbench`.
- `ail fmt --check` is clean, and `tools/gate/ready-check.sh fb2b2c59` is GREEN.
- `std_gpu_gemmf` prints ok here without Metal.
- **Not verified: the Metal compiler itself.** The kernel body is compiled as C++ by the harness. `thread_elements`, the `reinterpret_cast` to `half2`/`float2` and the mixed `simdgroup_multiply_accumulate` follow MLX's own usage. If something fails to compile, the bench and the test print the `std.gpu.4` error text.

## On the Mac (M2), from the kksimp/ail root on the lane branch with the patch applied
1. **Correctness:** `./ail run tests/cases/std_gpu_gemmf.ail` should print `gpu gemmf ok`. It now runs 12 `gemm_mx` shapes against the dequantised product on each of 5 shapes.
2. **Micro-benchmark:** `./ail run tools/gpu/layer/mxbench.ail 20`.
   - It covers qkv, o, gate_up and down at 1.5B shapes for 128, 512 and 1024 tokens.
   - It prints `u4f` (today's default) and then each of 16 variants: ms, TFLOP/s and the speed-up per matrix. Then it prints the layer total per variant and the largest difference from u4f.
   - You can choose the variants: `./ail run tools/gpu/layer/mxbench.ail 20 "32 32 32;64 64 32 hmma sgl"`.
   - Target: about 2.2+ TFLOP/s on gate_up and down at 512 tokens, against about 1.7 today.
3. **End to end** (Ail-LLM; `rm -f build/ail-llm` once, as in batch-notes):
   ```
   cd ~/Ail-LLM && rm -f build/ail-llm
   AIL=~/ail/ail ./run.sh kernels MODEL_DIR --gpu-token stdh 5 | grep "std prompt"
   AIL=~/ail/ail AIL_GPU_GEMM_KERNEL=mlx ./run.sh kernels MODEL_DIR --gpu-token stdh 5 | grep "std prompt"
   for s in "32 32 32" "64 64 32" "32 32 32 hmma sgl" "32 32 32 xf" "BEST FROM MXBENCH"; do echo "$s"; AIL=~/ail/ail AIL_GPU_GEMM_KERNEL=mlx AIL_GPU_GEMM_MX="$s" ./run.sh kernels MODEL_DIR --gpu-token stdh 5 | grep "std prompt"; done
   ```
   Then run the ~800 and ~4,000-token prompts with and without `AIL_GPU_GEMM_KERNEL=mlx`. Check the generated text and ids against the default. Then run `AIL_GPU_PREFILL_TIMING=1` at ~800 tokens and compare the "product gu/down/qkv/o" rows with mac-results-p5b.md (477/249/67/53 ms).
4. If a variant wins, make it the Metal default. That is a one-line change in `Prefiller.mx_ok`: on unless `AIL_GPU_GEMM_KERNEL=u4f`, with the defaults of `GemmX`.

## Expected gain (unmeasured)
MLX's whole prefill runs about 2.1 TFLOP/s with exactly this 32x32x32 design, against our products at about 1.7. If the port reaches MLX's product speed, the products drop from about 88% of a batch to about 70%. Prompt speed would then go from 568 to about 680-700 at 800 tokens and from 483 to about 600 at 4,000.

The likely sources of the gain:
- smaller threadgroup memory (5 KiB against 8 KiB), so more threadgroups per core;
- no `cs` round trip or final barriers;
- loads overlapped with the MMAs;
- float x float instead of mixed MMAs.

It may well not reach that. If `xh` is clearly faster, the next step is half activations from the producing jobs.

## Risks
- **Never compiled by Metal.** The first Mac run may hit a compile error (shown in the error text, and easy to fix).
- **The fragment layout comes from MLX's `get_coord`.** If it were wrong, `std_gpu_gemmf` fails at once on every element. The harness checks the port's self-consistency, not Apple's hardware layout.
- **Precision.** The activations are rounded to half by default (the HALFX bound). Greedy tokens in stdh could differ from today's u4f path in rare near-ties. `xf` avoids that, and the whole kernel is opt-in.
- **K-quant (GGUF) matrices on Metal still use `gemm_u4f`/`gemm_k`.** gemmx.h is MLX 4-bit only.
- The patch is large (143 KB) because the quant.ail hunk carries the long generated string lines as context.
