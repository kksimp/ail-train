# Lessons learned

## Training

| Lesson | Evidence |
|---|---|
| One epoch is enough on this data | ~1.5B overfit after ~1.4 epochs (best val step 1400 of 2952); ~7B flat through epoch 2 |
| Lower validation loss is not a better model | ~7B final (val 0.144) beat step 800 (val 0.139): 53.8 vs 51.7 PC, 52.4 vs 51.7 Mac |
| Train on the PC, not the 8 GB Mac | Mac: rank 16, 16 layers, seq 3072, swap stops and Metal OOMs; PC: rank 64, all layers, seq 4096, 2 h |
| A long system prompt kills small-memory training | the 2.9k-token language card was ~80% of every example (D12: one-line prompt) |
| Warmup matters | 1e-4 with a 19-update warmup went to NaN by iter 500; now at least 100 updates and a NaN stop |
| More data of the same kind didn't move the quick eval | run 3 (22M tokens, new families) 50.5 vs 51.8; gains went to complete and dev-task instead |
| 8 bits beat 4 bits for the ~1.5B | 44.8 vs 41.6, mostly cursor and fix; ship 8-bit (1.5 GB) |

## Evals

| Lesson | Evidence |
|---|---|
| `write` can't be passed by design | the prompt is only the program's header; the exact output depends on sample data the header never states. Use dev-task (spec + stdin cases) for whole programs |
| The ~7B's whole-program bottleneck is compiling, not logic | port passes ~87% of the time once it compiles; top errors are invented names (`expr.name.1`: `str.is_digit`, `List.uniq`, `str.join`) and collection types |
| Compiler feedback helps a little, then the model repeats itself | arm B pass@1 53.8 to 56.4; 52 to 58% of revisions unchanged, 83% repeat the same diagnostic |
| Untrained bases are setup-sensitive | ~1.5B base 6.0 on the PC vs 11.5 on the Mac: compare base and trained on one machine |
| Keep a fast path and a reference path | llama.cpp server (Q4_K_M) is ~9x faster for iteration; the Mac 4-bit MLX numbers are the reference |
| Never train on eval-derived transcripts | arm B transcripts come from the 218 test items; harvest drafts from train tasks only |

## Agentic coding (one app, 2026-11-25)

A frontier agent new to AIL built the `ledger` app correctly on its first compile (8/8 hidden cases) from `ail card`,
`llms.txt` and the language card. Python was cheaper (3 turns vs 11, $0.11 vs $0.25). The task was too easy to separate
the languages: it shows AIL is learnable from its docs, not that it is better for agents. A harder task is needed.

## Writing AIL data (0.2.0)

Writers, human or model, mostly fail on guessed names and other-language habits. The most common:

- No `+` on strings or lists (interpolate); `"${x}"` is an error; literal `{` is `\{`.
- `to_int()` returns `int?`; `char.from_code(n)` is `char?` (add `else`); `to_lower`/`to_upper`, not `lower`/`upper`.
- Keywords that look like names: `error`, `par`, `any`, `with`, `unique`, `move`, `todo`, `select`. Prelude types
  (`Task`, `Fail`, `Json`, `Ordering`) can't be reused.
- `fn f() str ! str` is illegal: use `str ! Fail` and `return Fail(msg: ...)`.
- `_` may be bound once per function; inner blocks can't shadow outer names.
- Bit operators need parentheses next to any other operator.
- Python twins: compute expected values, never hard-code; `round` differs (use `floor(x + 0.5)` in both); stop before
  2^63 (AIL traps on overflow); don't print values sensitive to the last float bit.

Per-batch notes: [data/extra/README.md](../data/extra/README.md).

## Machines and operations

| Lesson | Why |
|---|---|
| Keep AIL work on the PC's `E:` and check free space first | `C:` hit 0 bytes twice (WSL disk growth, merges, GGUFs) |
| Stage share copies directly on `Z:`, not inside WSL | the WSL disk grew to 82 GB |
| Run long PC jobs detached, with a keepalive outside the Remote Control process | WSL died when the session parked |
| Check in within 30 minutes of any armed auto-start | run 3 started 4 h late on a stray watcher process |
| Benchmark only on a quiet Mac, models on the internal disk, two runs each | busy readings were ~15% low; USB reads are unusable |
| Convert models on a local copy, not on the share | the Mac's GPU convert hit a Metal timeout over SMB |
| Verify a job is really running | don't trust a start message |
