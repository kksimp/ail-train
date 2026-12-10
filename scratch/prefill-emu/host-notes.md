# Lane host: host-side and per-batch overheads of the prompt pass

Patches (against origin/main of each repo, `git am`):
- `host-ail.patch` (kksimp/ail, 1 commit): std/gpu/token.ail, std/gpu/gpu.ail, tools/gpu/layer/layer.ail,
  tests/cases/std_gpu_token.ail, docs/spec/std-gpu.md (std.gpu.50, std.gpu.51 text; no new rule IDs). Needs an ADR number
  from the integrator (none written).
- `host-llm.patch` (Ail-LLM, 1 commit): src/llm/gstd.ail `sdev_prefill`. Needs `.ail-version` bumped to the AIL commit that
  has `Prefiller.submit` (it does not build against the current pin).

## What changed

1. **No head on batches whose token is not used** (`Prefiller.submit(xs, pos0)`): skips the final RMSNorm, the head product
   (vocab x dim) and the argmax. Ail-LLM runs the head only on the last batch, and only when the pass picks the next token
   (integer modes with `want` 1). In the float modes (`stdh`) and with `want` 2 no batch runs the head (the last prompt token
   is a step there anyway).
2. **Overlap (Metal)**: `submit` encodes and commits each chunk (`Device.submit_chunks`, new: `run_chunks_with` without the
   wait) and returns; the host embeds batch k+1 and builds/encodes its jobs while the device runs batch k. Data hazards: the
   pass's host-written inputs (`x`, which is also the residual stream, and `cs`/`sn`/`cs2`/`sn2`) are double-buffered
   (`x_alt` etc., swapped per pass); a pass waits for the pass submitted two before it before writing. Everything else is
   device-only and ordered by the single Metal queue (as across `run_chunks` buffers today). `run`, `run_tree`, `keep` and
   `finish()` drain all submitted passes (constants buffers released, errors reported). CUDA/Vulkan: `submit` waits (see
   below).
3. **Inputs**: the pass writes the rows straight into one `f32` byte list (no `List[List]` -> flat `List[float]` -> `f32`
   list -> bytes chain); Ail-LLM passes `embed_at` rows directly (drops `std_embed`'s `to64(to32(..))`, the pass rounds to
   f32 the same way, same bits).
4. **RoPE**: the frequencies (`pow` per entry) are computed once per pass, not once per token (`rope_inv`). Same bits.
5. **Chunks**: `AIL_GPU_PREFILL_CHUNK=N` layers per command buffer for batches > 8 (default 2, unchanged).

## Findings

- `Device.run_chunks_with` on Metal commits each chunk as soon as it is encoded and waits once at the end (no
  commit+wait per chunk). Per extra command buffer the cost is the inter-buffer gap (tens of us on the M2) -> 14-15 buffers
  a pass, < ~1 ms of a ~130 ms batch. On CUDA and Vulkan `run_chunks_with` flattens the chunks into one submission (CUDA:
  one graph replay when the shape repeats, Vulkan: one replayed command buffer), so `CHUNK_LAYERS` has no effect there.
- CUDA: every full 64-token batch has the same shape (below `ATTN_TWO_MAX`), so the graph replays from the second batch.
  With `submit` the non-final batches share one shape (no head) and the final head batch gets plain launches (one batch).
  Past 4096 positions the split attention's `nc` changes every 256 positions -> a new capture.
- Host cost measured here (x86 container, AIL native, 64 x 1536, best of 3): rows `to32`/`to64` 0.6-0.9 ms, flatten 0.36 ms,
  `f32` bytes 0.56-0.8 ms (direct `f32` rows instead: 0.36-0.55 ms), RoPE tables with `inv` per token 0.54-0.75 ms. Plus the
  per-row dequant in `embed_at` (not measured; model-dependent) and building ~400 jobs. Bench: scratchpad hb.ail (not
  committed).
- Head cost, from kksimp/ail#2494's profile (M2, 1024 tokens): "head 46 ms" over 16 batches = ~2.9 ms a batch waited alone,
  ~2.5 ms in the pass. On the 3070 the Q6_K head (~190 MB) is ~0.5-1 ms a batch.

## Expected gain (estimates, to be timed)

| | per 64-token batch | per 512-token prompt (8 batches) |
|---|---|---|
| M2, `stdh` | head ~2.5 ms + host prep hidden ~2-4 ms + wake ~0.2 ms: **~4-7 ms of ~133 ms (3-5%)** | ~35-55 ms of ~1,060 ms: ~350 -> ~365-370 tok/s |
| 3070 CUDA | head ~0.5-1 ms + cheaper inputs ~1 ms (no overlap): **~1.5-2 ms of ~128 ms (~1.5%)** | ~12-16 ms |

This lane is small next to the kernels (CUDA is 14x behind llama.cpp in the products). With bigger batches (lane-batch) the
head saving per token shrinks and the host prep per batch grows with ntok, so overlap matters about the same fraction.

## A/B (one build)

- AIL bench (Mac): `./ail run tools/gpu/layer/layer.ail decoder-bench 255 28 -1` prints `prompt of 512 (run)` (every batch
  with its head, waited, as Ail-LLM did) and `prompt of 512 (submit)`. Then `AIL_GPU_PREFILL_ASYNC=0` (no overlap) and
  `AIL_GPU_PREFILL_NOHEAD=0` (head anyway) to split the two effects; `AIL_GPU_PREFILL_CHUNK=4|7|14|28` for buffer size.
  `AIL_GPU_CHUNK_TIMING=1` shows per-buffer gaps.
- Ail-LLM: `./run.sh MODEL_DIR --prompt-file long.txt --gpu-token stdh` vs the same with `AIL_LLM_GPU_PREFILL_SUBMIT=0`
  (old path: every batch `run` with its head). The `kernels` bench's "std prompt of 128 tokens" line covers two batches.
- `AIL_GPU_PREFILL_TIMING=1` forces synchronous passes (its per-job replay needs them).

## Not done, and why

- **CUDA/Vulkan async**: CUDA's argument blocks live in one device arena rewritten each run (an in-flight graph reads them
  at launch), the graph signature includes the arena address, one graph slot, and `cuStreamSynchronize` sits in `cu_run`.
  Needs two arenas + two graph execs, `cuMemcpyHtoDAsync` on the capture stream, the sync moved to a wait. ~1-3 ms a batch on
  the PC; deferred while the kernels cost 100+ ms a batch.
- **Device-side embedding gather**: the decoder holds the head, not the input embedding (tied only in some models; Ail-LLM
  adds `emb_scale`, position rows, embedding norm). Would need a dequant-row kernel per format. The host cost (~1 ms a batch)
  is hidden by the overlap on Metal.
- **RoPE on the device**: host values are f64 cos/sin rounded to f32; Metal has no f64, so exact modes would change bits.
  A device-resident table indexed by `Job.offs` at `pos0` would keep bits (16 MB at 32k positions) but saves < 0.5 ms a batch
  after the `inv` hoist and is hidden by the overlap.

## Tested here (no GPU)

`ail check` of token.ail, gpu.ail, layer.ail, the std_gpu_token* and std_gpu_prefill cases, and Ail-LLM `src/main.ail`;
`ail fmt --check` clean on changed files; std_gpu_token.ail builds natively. The new test (submitted passes then `run` give
the token of `run`-only passes, exact mode) only runs where MSL SIMD kernels run: lavapipe has 8-lane subgroups, so it stops
early here. **Run `tests/cases/std_gpu_token.ail` on the Mac** (the Metal async path is untested).

## Risks

- Metal async path untested on hardware: hazard reasoning relies on default (tracked) buffers and one queue, as
  `run_chunks` already does. If tokens differ with `submit`, `AIL_GPU_PREFILL_ASYNC=0` isolates it.
- `Prefiller` is a value: a copy holding pending passes must `finish` (Ail-LLM's local copy does before returning or
  stepping). A caller that calls `Decoder.step` between `submit` and `finish` gets correct order (one queue) but errors of
  the pass surface only at `finish`.
- Conflicts: token.ail `Prefiller.pass` is also edited by other lanes (batch size, attention); the hunks are small.

## Rebased on lane batch (host2-*.patch)

- `host2-ail.patch` is against kksimp/ail 38a0f2d2 and `host2-llm.patch` against Ail-LLM 7d6fbd7. Each is one commit.
- `Prefiller.pass`: when a batch over `PREFILL_SUB` is split into runs (integer products or `all`), only the last run has the
  head, unless `all` is set, and only the last run is waited for. The earlier runs of a `run` are submitted, and the last run
  waits for them. The float modes stay one pass with the sub-batched attention. The `ctoks[t - first]` indexing from lane
  batch is kept. The input double buffers are sized by `nmax`, up to 1024 tokens.
- `sdev_prefill`: the lane-batch loop (`batch := pf.nmax`, `std_batch()`) and submit are combined. Every knob from both lanes
  still works (`AIL_LLM_PREFILL_BATCH`, `AIL_LLM_GPU_PREFILL_SUBMIT`, `AIL_GPU_PREFILL_*`).
- decoder-bench: `AIL_BENCH_PROMPT_BATCH=N` sets the prompt bench's batch size (default 64). With batch 512 and a 512-token
  prompt there is one batch, so nothing overlaps; only the head saving shows.
- Checked here: `ail check` (std_gpu_token, _big, _kq, _long, std_gpu_prefill, layer.ail, Ail-LLM main), `fmt --check`.
  std_gpu_token and std_gpu_token_big build and match their .out files on lavapipe, but both stop before the token code.
  Ail-LLM `ail test --filter std`: 10 passed.
- Ail-LLM's `.ail-version` still pins 38a0f2d2. It must be bumped to the AIL commit with `Prefiller.submit`.
