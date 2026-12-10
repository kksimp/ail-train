# Lane flash: flash attention for the Prefiller (2026-12-09)

Patch: `/mnt/project-files/ail-llm-prefill/flash-ail.patch` (one commit on origin/main 41f4c4f0, `git am` applies cleanly).
No Ail-LLM change is needed: everything is behind env knobs read at run time.

## What
- New kernel `attn_flash_tok` in `tools/gpu/msl/flash.h`. It is generated into `std/gpu/quant.ail` as `pub FLASH_MSL` by
  `tools/gpu/gen_quant_msl.py`, with the new `quant.attn_flash_pipeline(dev, hd, bk, nsg)` beside it.
- One SIMD group makes one unit: 8 tokens x 1 query head. Q is f32, held in registers as `hd/8` simdgroup_float8x8 matrices.
  The SIMD group walks K/V in blocks of 32 positions (or 64):
  - S = Q K^T: K is loaded from the half cache with `simdgroup_load(..., transpose)` and multiplied with the f32 matrices.
  - Scale and causal mask, then the online softmax per row in lanes (`simd_max`, `simd_sum`, running max and sum in f32).
  - O is rescaled by a diagonal matrix, then `O += P V` (V is half).
- A threadgroup holds 4 SIMD groups. Units are ordered token chunk first, then head, so the SIMD groups of a threadgroup share
  the kv head (GQA) and nearly the same positions, and they share K/V through the cache. There is no threadgroup barrier.
  K/V are read once per 8 tokens instead of once per token and head. For the 1.5B (rep 6) a K/V row is read about 8x less
  from L2/SLC than in `attn_two_tok`.
- KV split: when a batch has under 96 threadgroups, its positions are split into `nc` parts of whole blocks (at least 512
  positions each). The parts are written to `scratch` in exactly the layout `attn_merge_tok` already reads, and that kernel
  adds them (2 dispatches instead of 1). This covers both the old <2048 one-job path and the >2048 split path with one kernel,
  at any `maxn`.
- Host: `Prefiller.attn_jobs` takes `attn_flash_jobs` first when `flash_ok`. `flash_ok` holds when all of these do:
  - not a tree pass;
  - `tree_ok` holds (float mode with half activations, `planes < 0`, hd/4 ≤ 32, no model options);
  - `hd % 8 == 0`;
  - `roundup8(pos0+ntok) ≤ maxn`.

  The exact and integer modes, tree passes and option models (`attn_opt_jobs`) keep their current paths and bits. The
  materialised-scores `Prefill32.attn` is only used in those modes, so it is untouched.
- MSL→SPIR-V→PTX: the kernel stays in the translator's subset (simdgroup matrices, `simd_max`/`simd_sum`,
  `simdgroup_barrier`, threadgroup arrays). The 8-position slice loops have a run-time bound, so the translator does not
  unroll them: the SPIR-V is 60k words for hd 128 (gemm_u4f is 30k) and the PTX about 0.5 MB.

## Knobs (one build A/Bs)
- `AIL_GPU_FLASH=0`: the old path (`attn_two_tok` below 2048, `attn_split_tok` + `attn_merge_tok` past it).
- `AIL_GPU_FLASH_BK=64`: blocks of 64 positions (default 32).
- `AIL_GPU_FLASH_PARTS=N`: force N KV parts. The default is `min(ceil(96 / threadgroups), ceil(n / 512))`, capped by the
  scratch. For the 1.5B at 64 tokens that is 24 threadgroups, so 4 parts once n ≥ 1536, 2 at ~800.

## Numerics
- These changes apply to the float modes only. Against a double reference of the same f32 Q and half K/V, the C++ run of the
  kernel (exact `exp`, fma in k order as the SPIR-V emulation does) has a largest abs error of 2.7e-7. A plain sequential
  f32 sum has the same largest error, also 2.7e-7.
- The online rescale adds about 1 rounding per block to each sum. On the GPU, the fast `exp` and the hardware mma order
  apply; the GPU test allows 1e-4 (values ~0.5).
- The exact and integer modes keep their bits: flash never runs there.

## Tests
- `tools/gpu/test_flash.sh` (no GPU): this is the passing run, and it takes about 4 min on 4 shared cores. It runs `flash.h`
  as C++ (32 threads per SIMD group meeting at each simd op), under ASan+UBSan, with 12 cases each:
  - D 128/64, BK 32/64, NSG 2/4/8;
  - rep 1-8, pos0 0-1000, ntok 1-64 (not multiples of 8), nc 1-7.

  Caches are allocated exactly to roundup8 and the queries to ntok rows, so out-of-range reads would fail. A mutated mask
  (`p < qp`) fails it, so the test does bite. It is not added to `test_msl.sh` because it is too slow for the gate.
- `tests/cases/std_gpu_flash.ail`: translates the kernel to SPIR-V and PTX on every host (passes here, 9 s). On a GPU it
  runs 6 batches, including nc>1 through `attn_merge_tok`, against an AIL reference within 1e-4. **Not yet run on a GPU.**
- `tests/cases/std_gpu_token_long.ail` and `std_gpu_token.ail` now go through flash on the Mac (hd 32, rep 2, batches
  crossing 2048/4096). They compare with `Decoder.step` within the float mode's error, so run them too.
- `ail check`/`ail fmt --check` are clean (seed CLI; the stage-2 build was OOM-killed in this shared container).
  `gen_quant_msl.py --check` and the doc links pass.

## Expected gain (Mac M2, 1.5B 4-bit, `stdh`), estimates
Rough model:
- Today `attn_two_tok`/split reads n x 512 B per (token, head): at n=4000 about 1.6 GB per layer-batch from L2/SLC.
  Measured end-to-end (348 tok/s at 4k vs 468 at 792) puts attention at about 3 s of 11.5 s at 4k and about 9 s of 21.5 s
  at 6k.
- Flash does 4·n·hd FLOPs per (token, head) on the matrix units. At ~1 TFLOP/s effective (gemmf reaches 0.55-1.4) that is
  ~1.4 s at 4k and ~3.2 s at 6k.

| prompt | now | expected with flash | why |
|---|---|---|---|
| 800 | 468 tok/s | ~480-495 (+3-6%) | attention is ~0.1 s of 1.7 s |
| 4,000 | 348 | ~390-410 (+12-18%) | ~3 s of attention → ~1.4 s |
| 6,000 | 279 | ~340-375 (+20-35%) | ~9 s → ~3 s |

If the mma runs at only 0.5 TFLOP/s, take the low end of each. On the 3070 (CUDA) the matrices are emulated by shuffles,
but this still does about 4x fewer shuffles per FLOP than `attn_two_tok`'s `simd_sum` path and 8x less K/V traffic. Expect
attention to get cheaper, but the products dominate there (lane-batch), so the end-to-end gain is small.

## A/B commands (lead, on the Mac; PC the same with `run.ps1`)
Apply the patch to an ail checkout at the pinned commit or later, then from Ail-LLM:

```
git -C /path/ail am /mnt/.../flash-ail.patch
rm -f build/ail-llm   # run.sh does not rebuild when only AIL changes
AIL=/path/ail/ail ./run.sh MODEL_DIR --prompt-file p800.txt  --gpu-token stdh -n 1
AIL_GPU_FLASH=0 AIL=/path/ail/ail ./run.sh MODEL_DIR --prompt-file p800.txt --gpu-token stdh -n 1
# the same for p4000.txt and p6000.txt (add --gpu-ctx 8192 if the default cache is smaller); variants:
AIL_GPU_FLASH_BK=64 ...   AIL_GPU_FLASH_PARTS=1 ...   AIL_GPU_FLASH_PARTS=8 ...
# where the time goes (the "attn" row is the one to compare):
AIL_GPU_PREFILL_TIMING=1 AIL=/path/ail/ail ./run.sh MODEL_DIR --prompt-file p4000.txt --gpu-token stdh -n 1
# correctness, in the ail checkout:
./ail run tests/cases/std_gpu_flash.ail && ./ail run tests/cases/std_gpu_token_long.ail && ./ail run tests/cases/std_gpu_token.ail
tools/gpu/test_flash.sh
```

`tools/check.sh MODEL_DIR` in Ail-LLM compares the exact path, which this does not touch. For stdh, check that greedy output
on a long prompt matches `AIL_GPU_FLASH=0` (or differs only late, within float noise).

## Risks
- **Never run on a GPU.** Metal compile errors are possible. The mixed f32 x half `simdgroup_multiply_accumulate` is the
  same combination gemm_u4f uses with HALFW, and `simdgroup_load` reads K transposed from device memory with an `int`
  stride. Vulkan/CUDA translation is verified only up to PTX text.
- The kernel reads up to 7 positions past the batch's last one: the host checks they are inside the caches, and their
  weights are 0. They must hold finite halves. That is true for zeroed buffers (std.gpu.3) and for earlier keys and values,
  but a non-finite stale half would give NaN.
- Small batches (1-8 tokens, the last batch of a prompt and speculative steps that are not trees) now take flash too. With
  1 token, 7 of 8 rows are idle. It may be slower than `attn_two_tok` there. If timings show that, gate it on `ntok ≥ 8`
  (one line in `flash_ok`).
- Register pressure: Q and O take 64 floats per lane at hd 128. If Metal spills, keep Q as `simdgroup_half8x8` (halves Q's
  registers; adds half rounding of q, ~5e-4 relative on scores).
- The default split (96 threadgroups, 512 positions) is a guess for the M2. Tune with `AIL_GPU_FLASH_PARTS`; the 3070 likely
  wants more.
- Docs: the patch edits std.gpu.55 in `docs/spec/std-gpu.md` and adds a status line. **An ADR is needed** (delegated
  decision: flash attention replaces `attn_two_tok`/split for non-tree float batches; rejected alternatives: K/V staged
  in threadgroup memory with TG barriers, which would hit the 32 KB limit at hd 128 with float Q, and half Q, which costs
  precision). The number comes from the integrator, so the spec cites none yet.
