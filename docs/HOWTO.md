# How to

All commands run from the repo root. PC commands are PowerShell; `$env:AILT_ARGS="NAME=value ..."` passes settings
into WSL (every option is in the header of `tools/pc/run.sh`).

## The loop

| Step | Where | Command |
|---|---|---|
| 1. Build data | PC | `tools\pc\run.ps1 build` |
| 2. Measure memory and speed | PC | `tools\pc\run.ps1 preflight` |
| 3. Train | PC | `tools\pc\run.ps1 train small` or `train big` |
| 4. Quick eval | PC | `tools\pc\run.ps1 eval big` (`eval big base` for the untrained model) |
| 5. Export | PC | `tools\pc\run.ps1 export big` (merged bf16 + Q4_K_M GGUF) |
| 6. Copy to the share | PC | to `Z:\ail-train\RUN\` with `SHA256SUMS.txt` |
| 7. Reference score | Mac | `MODEL_DIR=/Volumes/ailshare/ail-train/RUN/mlx-4bit ARM=M tools/eval_quick.sh` |
| 8. Report | any | add rows to RESULTS.md through a PR |

Launching training on the PC needs Kaleb's own typed go in the thread (the PC's permission check refuses a relayed one).

## Recipes that worked

| | ~1.5B (autocomplete) | ~7B (whole programs) |
|---|---|---|
| Method | bf16 LoRA, every linear layer, all blocks | QLoRA on a 4-bit NF4 base, every linear layer |
| Rank | 64 | 32 |
| Sequence cap | 4096 | 4096 |
| Batch | 2 x 8 accumulation | 1 x 16 accumulation |
| Learning rate | 1e-4 | 1e-4 |
| Length | **1 epoch** (stop early if validation rises twice) | **1 epoch** |
| Speed, memory (3070) | ~2,700 tok/s, 5.8 to 6.2 GB | ~850 tok/s, 6.6 to 6.7 GB |
| Time for ~10M tokens | ~2 h | ~8.5 h |

Score both the best-validation checkpoint (`ADAPTER=best`, default) and the final weights (`ADAPTER=final`): for the
~7B the final weights won although their validation loss was higher.

## Evals

| Eval | What | Command |
|---|---|---|
| Quick eval (218 items, 7 families) | the main score; 3 samples at T 0.2; pass = compiles and prints the reference output | PC `run.ps1 eval`, Mac `tools/eval_quick.sh` |
| Arm B (compiler loop) | the same items with up to 3 rounds of `ail check` feedback | `tools\pc\run.ps1 evalloop big` |
| dev-task (61 tasks) | held-out input-driven whole programs: spec + 5 stdin cases (`data/eval/dev-task/`, never trained on) | `run.sh devtask big` on the server path; `ROUNDS=3` adds the loop |
| Agent app | one app built by an API agent in AIL and in Python, graded on hidden cases | `tools/agent_app/run.sh` (Mac, paid: ask Kaleb first) |
| Sealed tasks (M6) | 16 agentbench tasks on the Mac only; the D4 pass bar | not run yet: needs `tools/local_agent.py` |

Fast path: `run.sh serve big` starts llama.cpp on the PC (Q4_K_M, 6 slots, ~9x faster), then `BACKEND=server` on
eval, evalloop and devtask. Server-path scores compare only with other server-path scores. Mac arms: `A` base + core
card, `A0` base + one-line prompt, `C` base + newest Mac adapter, `M` a PC model from `MODEL_DIR`.

Run untrusted or mutated AIL with `ail run --timeout 10000 --max-memory 512`: an uncapped run crashed WSL once.

## Data

`tools/build_data.py` turns committed sources into `data/build/` (git-ignored). The quick-eval and validation splits
must stay byte-identical across builds: their hashes are in `data/splits.sha256` and the builder refuses a change.

| Source | Where |
|---|---|
| Agent trials and drafts from the AIL benchmarks | `data/raw/` |
| 2,636 compiler-checked programs with Python twins | `data/extra/drills/`, `data/extra/batch01..26/` |
| 263 input-driven tasks (spec, Python reference, stdin cases) | `data/extra/tasks01/` |
| AIL corpus, examples, tests, real apps (garlic, ail-edit, garlic-press, clove, Husk) | read from kksimp/ail and the app repos at build time |

Families (build v3, 23,807 items, 22.3M tokens): write, port, complete, cursor, fixline, fix, function, spec, appfn,
appfile, testfn, repair, behave, task. Details in PLAN.md section 9 (run 3).

Writing new programs for `data/extra/`: one `NAME/{NAME.ail,NAME.py,NAME.out}` per program, the `.out` written by
running the Python twin, then on the Mac `tools/check_extra/run.sh ~/ail-train-work/ail-pinned` (`JOBS=5 ONLY=batchNN`
for one batch). Keep only programs that pass. Pick topics by meaning, not name, to avoid repeats. The traps writers hit
are in [data/extra/README.md](../data/extra/README.md) and [LESSONS.md](LESSONS.md).
