# Lane cpu: x86 CPU prefill (`--act 8`, Q4_K_M GGUF)

Patches (same bits everywhere, A/B knobs below):
- `cpu-llm.patch`: Ail-LLM, one commit on `7d6fbd7` (branch claude/project-thread-5b33g1). New `src/llm/pfpar.ail`,
  small edits in `prefill.ail`, `gq.ail`, `quant.ail`, `docs/USAGE.md`. Builds on the pinned AIL 38a0f2d2.
- `cpu-ail.patch`: kksimp/ail, one commit on `38a0f2d2` (also applies cleanly on origin/main 41f4c4f0):
  `rt.vec_rq6k_a2`, the AVX2 (no VNNI) form of the fused multi-token Q6_K kernel.
  Independent of the llm patch. To use it, Ail-LLM must pin an AIL commit that has it.

## Why we are ~4x behind on x86 (the diagnosis)

The kernels are not the problem. Q4_K x 16 tokens (`vec_mq4k`, AVX2) runs at about 68 GMAC/s on one 2.3 GHz cloud
thread, about what llama.cpp gets per Zen 3 core. The problem is the work **between** the products, which ran on one
thread. With 24 threads on the 5900X the serial part dominates (Amdahl).

perf on one thread (cloud x86, `AIL_VNNI=0` = the PC's AVX2 kernels, 338-token prompt, `--act 8`, real 1.5B Q4_K_M),
share of all CPU time:

| | before | after both patches |
|---|---|---|
| Q4_K products (`vec_mq4k` + fold) | 40% | 47% (same seconds, smaller total) |
| Q6_K products (14 `ffn_down`, 14 `attn_v`): `vec_mq6k` + `vec_fold_q6kk` | 20% | `vec_rq6k_a2` 18.5% (-~25% time) |
| **serial glue on the main thread** | **~16%** | **~2.5%** |
| of which: `gblock` (serial gather of each token's inputs for packing; the 8960-wide down input is the worst) | 6.6% | 0 (in tasks) |
| deep copies of par results (`flatten`, slices in `gmatmuls`, `gffn`, a GBlock copy) | ~3.5% | ~1% |
| transposes, adds, rms scaling, rope, attention output swap | ~3.5% | ~0.5% (on the pool) |
| attention (`heads16`, parallel) | 5.6% | 6.5% |
| parallel glue (acc copies in `grows_block`, packing, SwiGLU) | ~13% | ~12% |

One-thread time for the same prompt: 16.3-18.0 s before, 13.2-14.2 s after (the copies removed are real work too).

Amdahl check against the PC numbers: with s = 0.16 and one-thread ~30 tok/s on a Zen 3 core, 119 tok/s at 24 threads
means ~9 cores' worth of parallel speedup, which is what we see. With s = 0.025 and the 20% less work the same model
predicts **~250-280 tok/s at 820 tokens** on the PC (from 119). This box only gives ~2 cores of AVX2 throughput (a
4-task par test scales 1.8x at 2 threads and not at all beyond, other lanes share it), so I could not measure the
multi-core gain here; 4-thread runs were +15-20% (noisy). **The PC A/B is the real test.**

Also: o and down (1536 rows) had 12 row tasks of 128 rows for 24 threads, and qkv had 16. Row tasks now shrink to
`rows / threads` (multiple of 4, 32 to 128): 24 tasks for o/down, 25 for qkv, gate/up stays 70.

## What changed (Ail-LLM, `cpu-llm.patch`)

- `gblock` (activation packing for a block): each run of 16 tokens gathers its inputs from the feature-major block
  and packs in its own task (`gblock_cols`), so no serial gather.
- `--act 8` FFN: gate/up tasks take rows `a..b` for every run (`krows_n`, the same floats `grows_block` copies), do
  SwiGLU on the flat run (`silu_mul` is defined element by element, type.coll.36), and keep it token-major; down's runs
  are packed from those parts (`pf_ffn_down`). No feature-major `a`, no flatten copy, no 8960-wide gather.
- rms scaling, residual adds, rope (per head), transposes and the attention output swap run as par loops.
- `gmatmuls` copies each row once (was slice + flatten); `matmul` of one GGUF matrix goes straight to `gmatmul`.
- Row tasks sized to the pool (`grows_fit`).

Bits: every number is the same operation in the same order. Checked here with `--logits` files identical
(`cmp`) between `AIL_LLM_PF_PAR=0 AIL_LLM_PF_ROWS=0` and the new path: `--act 8` at 9, 23, 338 and 1,060 tokens, the exact
mode at 338 tokens; and old-AIL vs new-AIL kernel builds, and `AIL_VNNI=0` vs `1`. Not run: `tools/check.sh` (needs the
NumPy reference model dir), `./run.sh samebits`.

Knobs (one build A/Bs all): `AIL_LLM_PF_PAR=0` serial glue as before; `AIL_LLM_PF_ROWS=0` fixed 128-row tasks;
`AIL_LLM_GROWS=N` (existing) fixes rows a task.

## What changed (AIL, `cpu-ail.patch`)

`rows_q6_k` for 4-16 tokens with one plane (prompt blocks and drafts in `--act 8`) used the fused one-pass kernel
`vec_rq6k` only with VNNI; on AVX2 it ran `vec_mq6k` (int64 sums stored) then `vec_fold_q6kk`. Now
`rt.vec_rq6k_a2` = `vec_rq6k` assembled with `Asm.novnni` (`dpbusd_k`: vpmaddubsw into ymm12, vpmaddwd by words of 1 at
rsp+1312, vpaddd; weights 0..63 and the constant 32 are < 128, so no saturation, same integers). Dispatch: `rows_q6kk`
takes `vec_rq6k` path when `dp_ok() or rows4_a2()`; `rows_q6kf` calls `_a2` when not `dp_ok`. Micro (one thread,
`tools/perfbench/micro/rows_kq_prefill.ail`, AIL_VNNI=0): Q6_K 1536x8960, 16 tokens 628 -> 392 us a token; 8 tokens
679 -> 439. In the real prompt Q6_K time fell ~25%. Tests `bytes_rows_q6kk`, `_par`, `bytes_rows_q6k`,
`bytes_rows_q6k_fast`, `kernel_sums_defined`, `kernel_keeps_floats` match goldens with AIL_VNNI=0 and 1; builds for
aarch64-macos, aarch64-linux, x86_64-windows. Knob: `AIL_ROWS4=0` (turns off all `_a2` kernels, as before). No ADR or
rule number taken (extends kksimp/ail#2370's pattern, type.bytes.54); the integrator may want a line in ADR 1542's
follow-ups. The Mac and VNNI machines never take the new path.

## PC A/B (Windows, 5900X)

Build Ail-LLM with the llm patch (current pin), then from the repo root, same prompt file as before (~820 tokens):

```
$env:AIL_LLM_TIME_PROMPT=1
$env:AIL_LLM_PF_PAR=0; $env:AIL_LLM_PF_ROWS=0; .\run.ps1 MODEL.gguf --prompt-file p820.txt -n 1 --act 8   # old
$env:AIL_LLM_PF_PAR=1; $env:AIL_LLM_PF_ROWS=1; .\run.ps1 MODEL.gguf --prompt-file p820.txt -n 1 --act 8   # new
$env:AIL_LLM_PF_ROWS=0; .\run.ps1 MODEL.gguf --prompt-file p820.txt -n 1 --act 8                          # new glue, old task rows
```

Alternate them 2-3 times; also 21 and ~3,000 tokens; also `--logits a.txt` / `b.txt` for old/new and `fc /b` them
(must be identical). `AIL_THREADS=12` vs 24 is worth one run each. For the AIL patch: rebuild with an AIL that has it;
`$env:AIL_ROWS4=0` is not a clean off-switch for it alone (it turns off all fused kernels), so compare against the old
pin's build. Expected: the glue patch ~2x at 820 tokens (estimate 220-280 tok/s); the Q6_K kernel another ~5-8%.

## Not done / next levers (by size)

1. **Attention for long prompts** (119 -> 93 at 2,952 tokens). Prefill attention is one task per (token, KV head),
   each reading the whole f16 cache up to its position (`heads16`: `scores_f16` / `softmax_rows` / `mix_f16` by
   `KV_BLOCK`). At ~3k tokens this is ~10% of a token's FLOPs but f16-widen bound and re-reads K/V per token. A task per
   (KV head, tile of 8-16 tokens) looping key blocks outer and tokens inner keeps every token's operations and order
   (scores per key, softmax over the row, `mix_f16` accumulates block after block into `out`), so same bits, and reuses
   each key block from L1. Bigger win needs a multi-query kernel that widens each f16 key once for the tile (AIL side).
2. Remaining parallel glue: `grows_block`'s per-element copy into `acc` for q/k/v/o/down (~5%), the per-run slices in
   `pf_run`, `run_inputs` for q/k/v/o. A token-major flat layout for the whole block would remove most of it.
3. Q4_K multi-token kernel (`vec_mq4k` + `vec_fold_q4kk`, ~47%): stores int64 sums and folds in a second pass; a fused
   one-pass form like `vec_rq6k` (sums kept in registers, fold per super-block) would save the fold and the stores,
   maybe 10% of the kernel.
4. `vec_rq6k_a2` could pair two `vpmaddubsw` before one `vpmaddwd` (|2 x 16128| fits a word): 5 uops per 2 quads
   instead of 6.

Memory: none found worth saving (nothing in memory bore on this task).
