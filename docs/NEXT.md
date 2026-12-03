# Next steps

State on 2026-12-03: paused. No run is going. The best models are the ~1.5B PC run 1 (8-bit, autocomplete) and the
~7B PC run 1 final (whole programs). Run 3's ~7B is level on the quick eval and better on dev-task.

| # | Item | Why | Where to start |
|---|---|---|---|
| 1 | Mac 4-bit reference for run 3 | RESULTS.md has *pending* rows: run 3 quick eval, dev-task for run 1 final and run 3. Paused by Kaleb on 2026-11-25; ask before resuming | convert `pc-run3-7b-final/merged-bf16` with `tools/import_mlx.sh` on a local copy, then `ARM=M tools/eval_quick.sh`; dev-task on the Mac needs an MLX path in `tools/eval_devtask.py` |
| 2 | Whole programs that behave | `write` 0, dev-task 4.4% one-shot, large tasks 0 of 15 | train on multi-round correction transcripts (the model returns its program unchanged half the time); more and larger input-driven tasks like `data/extra/tasks01/`; harvest drafts from train tasks only |
| 3 | Sealed-task eval (M4, M6) | the D4 pass bar (2x untrained and at least 25% first-correct) has never been measured; publishing waits on it | write `tools/local_agent.py` (agentbench agent over the local model), run 5 trials per task on the 16 sealed tasks on the Mac |
| 4 | Move to a current AIL | the pin is the 0.2.0 RC; AIL has moved far and the models learned 0.2.0 names | new pin in `.ail-version`, rebuild, re-check every `data/extra` program, retrain |
| 5 | ail-edit helper (M8, D5) | the product goal: autocomplete and fixes on the 8 GB Mac, off by default | 8-bit ~1.5B; `ail context --budget` + check-and-retry loop. kksimp/Ail-LLM (a runner written in AIL) can serve the model |
| 6 | Harder agent-app test | the ledger task was too easy to separate AIL from Python | a task where the checker can catch real bugs; paid, so Kaleb's OK first |
| 7 | Small fixes | `tools/train.sh` (Mac) restarts data order on resume; `complete` scores lower on the server path (noise-level after checks); scripts still require 20 GB free where the rule is now 10 | |

Publishing (D16): adapters as GitHub release assets with a setup script, merged models on Hugging Face, only after
item 3 passes and Kaleb gives a final go.

Ideas parked from Kaleb (2026-11-22): `ail fmt` check in the build, stdlib Q&A from `ail card`, more `explain` items,
doc snippets, a simplify family from pairs of agent trials (then preference training), a token-efficiency "optimizer".
