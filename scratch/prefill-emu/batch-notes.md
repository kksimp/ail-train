# Lane batch: prefill batches past 64 tokens

Patches (each one commit on origin/main, `git am`):
- `batch-ail.patch`: kksimp/ail 0a3427e3 on 41f4c4f0
- `batch-llm.patch`: Ail-LLM b80781b on fa4936b

**The Ail-LLM patch needs the AIL patch.** With the old pin, `open_prefiller(dec, 256)` fails its assert, which is a trap and not an error. Land the AIL change first, then bump `.ail-version` in the same PR as the Ail-LLM patch.

## What changed (kksimp/ail)
- `open_prefiller(d, nmax)` now accepts `nmax` from 1 to `token.PREFILL_MAX` (1024).
- **Float modes (planes 0 and -1, MLX or K-quant).** One pass covers the whole batch:
  - All the products (qkv, o, gate_up, down) and the elementwise jobs (norm, rope, kv_append, swiglu, add) take the whole batch.
  - Attention goes through the new `Prefiller.attn_all`. Below position 2048 under `tree_ok` (stdh, no options), the one-job `attn_two_tok` takes the whole batch, since it has no scratch.
  - Otherwise attention (`Prefill32.attn`, `attn_split_*` past 2048, and `attn_opt_jobs` for models with options) runs in sub-batches of `PREFILL_SUB` (64) tokens. Each sub-batch's queries (`qkv`) and output (`att`) are bound at its first token with `Job.offs`, and it uses the positions of its own tokens.
  - Offsets are 256·stride·k bytes, so they are always multiples of 256. The keys and values of the whole batch are already in the caches before attention, so causality is unchanged.
- **Batches of more than 64 run as passes of 64, in order:** with `all` (the batched head), in an integer mode (planes 1 and 3), and any tree.
  - The numbers at each position are the same.
  - A `run_tree` of more than 64 tokens traps (the masks are 64-bit).
  - `keep` takes at most 64 tokens.
- **Buffers.**
  - Sized for `min(nmax, 64)` tokens: the attention `scratch`, `sums`, `hsb`, `cand`, `btoks`, `masks`, `kidx`, `kt`, `vt` and the integer pack buffers (`xt`, `sx`, `xs`, `cx`).
  - Sized for `nmax` tokens: the activations (x, h, h2, qkv, att, ov, x2, gu, a, dn) and the RoPE tables.
  - `ctoks` is now one buffer; only one token ever goes through the unbatched head.
- **The float modes no longer allocate the integer `sums` buffer** (they never read it). On the 1.5B that saves 105 MiB, even at nmax 64.
- New `Buffer.same(other)` (std.gpu.3), used to find the `qkv` and `att` buffers in a job.
- **Tile-order knob `AIL_GPU_GEMM_ORDER=N`** (1 to 64; 0 or unset keeps today's order). Implemented as `quant.gemm_order()` and `MF_ORDER` in `tools/gpu/msl/gemmf.h`, regenerated into quant.ail by `tools/gpu/gen_quant_msl.py`.
  - It orders the tiles in panels of N row tiles, so each row tile's token tiles are dispatched next to each other.
  - It applies to the MLX float product and to the K-quant `gemm_k` product, so Metal and CUDA/Vulkan alike.
  - Same numbers, only the order changes. I checked in Python that the mapping covers every tile exactly once, for several sizes.
- **Unchanged:** `gemm_tile` gives 32-token tiles for any ntok > 16 (any ntok works, `tiles = nrt * ceil(ntok/bt)`), and `kprods` the same. `st_ok` and `gemv_t` stay for batches of 1 to 4 and 1 to 2 tokens.
- **Spec:**
  - std.gpu.51: the "at most 64" text is replaced by PREFILL_MAX / PREFILL_SUB, sub-batches, passes of 64, and the tree limit.
  - std.gpu.55: the tile order and its knob.
  - std.gpu.3: `same`.
  - No new ADR. The integrator assigns one if wanted, since numbers come from the integrator.
- **New test** `tests/cases/std_gpu_token_big.ail`: batches of 150 against `Decoder.step`, for:
  - planes -1: whole one-job attention at 0, split sub-batches at 1990 (crossing 2048);
  - planes 0: `Prefill32.attn` sub-batches;
  - planes 1: passes of 64.

  It prints `gpu token big ok` without a device.

## What changed (Ail-LLM)
- `STD_BATCH := 256`. `std_batch()` reads `AIL_LLM_PREFILL_BATCH=N` (1 to 1024; 64 is the old behaviour), and the Prefiller is opened with it.
- `sdev_draft` and the draft room use `STD_DRAFT_BATCH := 64`, so drafts stay small.
- The `kernels` bench now times prompts of 16, 64, 128, 512 and 2048 tokens.
- USAGE.md has the knob and the memory note.

## Memory, 1.5B (dim 1536, ffn 8960, nh 12, nkv 2, hd 128, 28 layers, vocab 151936, ctx 4096), float mode
- Activations cost 4·(6·dim + 2·nh·hd + 2·nkv·hd + 3·ffn + 2·hd) = 159,744 B a token, which is 156 KiB.
- The fixed part is 116 MiB: the attention scratch at 64 tokens (108 MiB), plus hsb, cand, the pack buffers and hs (7.9 MiB).

| nmax | activations | Prefiller total (new) | Prefiller total (before) |
|---|---|---|---|
| 64 | 9.8 MiB | 125.7 MiB | 230.7 MiB (incl. 105 MiB unused int sums) |
| 128 | 19.5 MiB | 135.4 MiB | n/a (cap 64) |
| 256 | 39.0 MiB | 154.9 MiB | n/a |
| 512 | 78.0 MiB | 193.9 MiB | n/a |
| 1024 | 156.0 MiB | 271.9 MiB | n/a |

- The KV cache is unchanged: 112 MiB at ctx 4096.
- In the integer modes the sums stay at the 64-token size: 105 MiB with planes 1, 315 MiB with planes 3, the same as today.

## Expected effect
Threadgroups per product dispatch at 32-token by 64-row tiles:

| Product | 64 tokens | 256 tokens | 512 tokens |
|---|---|---|---|
| qkv | 64 | 256 | 512 |
| o / down | 48 | 192 | 384 |
| gate_up | 560 | 2240 | 4480 |

This should fix the under-occupancy in finding 1, mostly on qkv, o and down. There is also one host-side setup and one head (the last token) per 256 or 512 tokens instead of per 64. Attention is unchanged per token.

My guess, unmeasured: products 1.3–2x on the narrow matrices, and the prompt overall 1.2–1.5x on the M2 at 500 to 800 tokens. The gain on the 3070 should be larger (46 SMs). A short prompt (<64) is unchanged.

## A/B commands
Apply the patches first:

```
cd ~/ail && git checkout -b lane-batch origin/main && git am /path/to/batch-ail.patch
cd ~/Ail-LLM && git checkout -b lane-batch origin/main && git am /path/to/batch-llm.patch
```

**Run the AIL checks on the Mac, and on the Linux CUDA host.** They print `... ok` at the end:

```
cd ~/ail
./ail run tests/cases/std_gpu_token_big.ail
./ail run tests/cases/std_gpu_token.ail
./ail run tests/cases/std_gpu_token_long.ail
./ail run tests/cases/std_gpu_token_kq.ail
./ail run tests/cases/std_gpu_gemmf.ail
AIL_GPU_GEMM_ORDER=8 ./ail run tests/cases/std_gpu_gemmf.ail
AIL_GPU_GEMM_ORDER=8 ./ail run tests/cases/std_gpu_token_big.ail
```

**Prefill A/B, Mac (MLX 4-bit, stdh).** Delete `build/ail-llm` once, because run.sh does not rebuild when only `AIL` changes:

```
cd ~/Ail-LLM && rm -f build/ail-llm
for b in 64 128 256 512; do echo "batch $b"; AIL=~/ail/ail AIL_LLM_PREFILL_BATCH=$b ./run.sh kernels MODEL_DIR --gpu-token stdh 5 | grep "std prompt"; done
for o in 0 1 4 8 16; do echo "order $o"; AIL=~/ail/ail AIL_LLM_PREFILL_BATCH=512 AIL_GPU_GEMM_ORDER=$o ./run.sh kernels MODEL_DIR --gpu-token stdh 5 | grep "std prompt"; done
```

**Prefill A/B, PC CUDA (Q4_K_M GGUF).** The same loops on the Linux/WSL side, with the GGUF file and `--gpu-token stdh` (or `stdf`):

```
cd ~/Ail-LLM && rm -f build/ail-llm
for b in 64 128 256 512; do echo "batch $b"; AIL=~/ail/ail AIL_LLM_PREFILL_BATCH=$b ./run.sh kernels MODEL.gguf --gpu-token stdh 5 | grep "std prompt"; done
for o in 0 1 4 8 16; do echo "order $o"; AIL=~/ail/ail AIL_LLM_PREFILL_BATCH=512 AIL_GPU_GEMM_ORDER=$o ./run.sh kernels MODEL.gguf --gpu-token stdh 5 | grep "std prompt"; done
```

**Per-kind profile of one batch:** add `AIL_GPU_PREFILL_TIMING=1` (it prints `prefill N: ...` lines to stderr) for batch 64 against 512.

Each `std prompt` line gives tok/s for 16, 64, 128, 512 and 2048 tokens.

What to look at:
- tok/s at 512 and 2048 for each batch size;
- the "product qkv/o/down" rows of the timing profile;
- the "attn" row: past 2048 the sub-batches are the same kernels as before.

Pick the default batch (256 now) and the order from that.

## What I ran here (no GPU)
- `ail check` passes on tests/cases/std_gpu_token{,_big,_kq,_ln,_long,_res}.ail, std_gpu_gemmf.ail, tools/gpu/layer/layer.ail, and Ail-LLM `src/main.ail` against the patched AIL.
- `ail fmt --check` is clean on the changed files.
- tools/card-spec-audit.py: 0 functions without a spec mention. tools/check-doc-links.py: 0 broken.
- `gen_quant_msl.py --check` is clean.
- The new test builds and runs natively (prints ok, since there is no device).
- gemm_u4f with MF_ORDER 0, 1 and 8 (MLX and Q4_K, tile 8 and 32) goes through msl.ail to SPIR-V and ptx.ail to PTX without error.
- No GPU run, no gate.

## Risks
- **Untimed on a GPU.** Correctness rests on the new test, which needs a Mac or CUDA run.
- **Sub-batch offsets.** The attention sub-batch offsets are bound through `Job.offs` on every backend (Metal setBuffers offsets; Vulkan descriptor offset at 256 alignment; CUDA pointer add). The offsets are multiples of 256 bytes.
- **Scratch reuse.** Sub-batches reuse one scratch, one after another in the same command buffer. That relies on the serial ordering the split attention already relies on across layers.
- **One-job attention over a big batch.** `attn_two_tok` takes all 512 tokens in one dispatch (ntok·nh threadgroups of 512). If that is slower than 64-token pieces it shows in the "attn" row. Its condition in `attn_all` is `whole`.
- **More memory per token of the batch on bigger models.** About 340 KiB a token at dim 3584 and ffn 18944 (174 MiB at 512). The Ail-LLM default is 256.
- **`all` passes above 64 tokens.** A pass with `all` above 64 tokens (not used by Ail-LLM drafts) now runs as passes of 64 instead of one batched head.
