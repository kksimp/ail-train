# Mac results, prefill5b (2026-12-09)

Ail-LLM main 5163cc4 (AIL 41f4c4f0) vs branch claude/project-thread-5b33g1 c53a4a8 (AIL b439a555). 1.5B MLX 4-bit, `--gpu-token stdh`, two runs each after a warm-up, load 2.7 falling to 0.9.

## Correctness
- std_gpu_token ok, std_gpu_flash ok, std_gpu_token_long ok, std_gpu_gemmf ok.
- **std_gpu_token_big FAIL rc=1**, first `check(dev, -1, [0, 1990])` (half precision):
  `tests/cases/std_gpu_token_big.ail:88:15: trap[test.assert.1]: assertion failed: a token after each` at `assert(tb.len() == 150, ...)`: `pf.run(xs, p0, true)` on a 150-token batch returns a list whose length is not 150.
- samebits: all same. stdh vs CPU exact ids: n2-prompt 96/96 same, long-prompt-2 23/23 same.
- ~800-token prompt main vs branch: same 96 ids, byte-identical text. tools/check.sh not run (Mac rule).

## Prompt tok/s
| config | 74 | 800 | 4000 | 6000 (--gpu-ctx 8192) |
|---|---|---|---|---|
| main | 290 / 416 | 487 / 487 | 346 / 351 | 275 / 275 |
| branch | 396 / 398 | 568 / 568 | 483 / 483 | 440 / 440 |
| BATCH=64 | 330 / 428 | 513 / 520 | 447 / 447 | 411 / 411 |
| BATCH=256 | 400 / 398 | 546 / 550 | 473 / 473 | 431 / 432 |
| BATCH=1024 | 398 / 398 | 573 / 577 | 489 / 489 | 444 / 444 |
| FLASH=0 | 396 / 396 | 536 / 536 | 369 / 376 | 300 / 300 |
| ASYNC=0 | 400 / 402 | 567 / 567 | 482 / 481 | 438 / 438 |
| mlx-lm 0.32.2 | - | 696 / 705 | 665 / 664 | - |

Decode unchanged (57 tok/s at 4000, 47 at 6000).

## kernels --gpu-token stdh 5
- main: std prompt 16/64/128 tok 280.0/491.6/509.0; std pass 2/4/8 17.2/27.9/34.6 ms; decode at 64/255/1023 10.38/10.68/11.37 ms.
- branch: std prompt 16/64/128/512/2048 tok 286.4/506.1/543.8/576.5/540.3; std pass 2/4/8 18.9/29.9/36.2 ms; decode 10.37/10.66/11.35 ms.

## AIL_GPU_PREFILL_TIMING=1, branch, 800 tokens (batches 6, 512, 287), ms alone
| kind | 512 batch | 287 batch |
|---|---|---|
| host / run | 4.26 / 874.33 | 2.39 / 516.58 |
| rms+pack | 12.76 | 12.60 |
| product qkv | 66.53 | 42.24 |
| rope+kv | 21.30 | 20.73 |
| attn | 43.02 | 52.13 |
| pack+product o | 52.81 | 35.00 |
| add+rms+pack | 23.99 | 23.31 |
| product gu | 477.48 | 274.46 |
| swiglu+pack | 27.39 | 20.03 |
| product down | 248.68 | 147.72 |
| add | 11.14 | 9.22 |
| products (112 dispatches) | 799.78 | 454.59 |
| the rest (224 dispatches) | 69.14 | 61.72 |

Products are 88-91% of a batch (gate_up 55%, down 28%).
