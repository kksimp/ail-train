# Setup

Facts as of 2026-12-03. Everything runs on Kaleb's own machines; never in a cloud container.

## Machines

| Machine | Role | Where the work lives |
|---|---|---|
| Windows PC (RTX 3070 8 GB, Ryzen 9 5900X, 32 GB) | all training and the fast evals, inside WSL2 Ubuntu-24.04 (D14) | checkout `%USERPROFILE%\Documents\ail-train`; logs `...\Documents\ail-train-logs`; WSL work dir `~/ail-train-work/`; WSL disk moved to `E:\WSL` |
| Mac (M2, 8 GB) | reference scores with MLX, `ail check` of new data, the deployed model | `~/Documents/Projects/ail-train`; work dir `~/ail-train-work/` |
| ail-linux, ail-win VMs | optional cross-host `ail check` only | on Kaleb's home server; ask him for access |
| Shared drive `ailshare` | moves models PC to Mac | `Z:` on the PC, `/Volumes/ailshare` on the Mac |

How agents reach them: a project thread with folder access to `%USERPROFILE%\Documents` (PC) or
`~/Documents/Projects` (Mac), or a Remote Control session there for anything that runs. `Z:` can't be
granted as a folder; reach it through Remote Control. Starting Remote Control turns that thread's folder tools off.

## config.local (untracked, repo root)

Model names never go in a committed file (D6). Each machine has its own `config.local`:

| Key | Machine | Meaning |
|---|---|---|
| `BASE_MODEL` | PC, Mac | the ~1.5B coder base (PC: original bf16 weights; Mac: its tokenizer / MLX build) |
| `BIG_MODEL` | PC | the ~7B coder base (Apache-2.0), loaded at 4 bits for QLoRA |
| `AIL_ROOT` | Mac | the pinned AIL checkout (default `~/ail-train-work/ail-pinned`) |
| `PREFLIGHT_MODELS` | Mac | candidates for `tools/preflight.sh` |
| `BUILDER_MODEL`, `HELPER_MODEL` | Mac | the API models for `tools/agent_app/run.sh` |

`tools/pc/run.sh` refuses a base whose licence is not Apache-2.0 or MIT. Coder models only (Kaleb).

## AIL version

- `.ail-version` pins kksimp/ail `3d0c5c9` (the 0.2.0 release candidate; `v0.2.0` has the same compiler and card).
  All data is checked with it, and `tools/check_extra/run.sh` refuses any other commit.
- Mac: the pinned checkout is a worktree at `~/ail-train-work/ail-pinned`. Don't move the main `ail` checkout: the AIL
  project's gate uses it. PC: `run.ps1 setup` builds the pin inside WSL.
- AIL builds itself from a published seed (`./ail` fetches the pinned seed and checks its hash against
  `tools/release/seeds.sha256`; never "latest"). Moving the pin means rebuilding and re-checking all data.
- AIL is now far past 0.2.0. A move is listed in [NEXT.md](NEXT.md).

## PC, first time

```
powershell -ExecutionPolicy Bypass -File tools\pc\run.ps1 setup
```

Installs WSL2 + Ubuntu (admin prompt, maybe a reboot), writes `.wslconfig` if missing, copies the checkout into WSL
(`~/ail-train-work/ail-train`, much faster than `/mnt/c`), installs CUDA Python, Unsloth and the pinned `ail`. Each later
`run.ps1` call copies the checkout again and keeps Windows awake while the job runs.

- Keep all AIL work on `E:` (C: filled up twice). Moving the WSL disk: `wsl --manage Ubuntu-24.04 --move E:\WSL\...`.
- Big steps (merge, GGUF, checkpoints) need about 30 GB free. Check before starting.
- `.gitattributes` forces LF; CRLF breaks the scripts in WSL.
- llama.cpp is built in WSL for the server eval path (`run.sh serve big`).

## Mac, first time

```
tools/preflight.sh        # makes ~/ail-train-work/venv with mlx-lm, records chip, memory, disk
```

- Copy models to the internal disk before timing anything; never run from a USB drive.
- macOS ships bash 3.2 (no `date +%s.%N`, no associative arrays): Mac scripts stay bash 3.2 compatible.
- Keep at least 10 GB free (Kaleb, 2026-12-01; the scripts still check for 20).
- No job while the AIL Mac gate runs (`eval_quick.sh` and `import_mlx.sh` check for `mac-gate.sh`), and one heavy job at
  a time.
- The sealed agentbench tasks for M3/M6 live only in `~/ail-heldout/train-eval/` (16 tasks). Never copy their names or
  files anywhere. agentbench needs Python 3.10+: set `PYTHON=/opt/homebrew/bin/python3.13`.

## Shared drive layout

```
ail-train/
  pc-run1-1.5b/            best checkpoint: merged-bf16/, mlx-4bit/, mlx-8bit/, adapter-checkpoint-1400/, SHA256SUMS.txt
  pc-run1-1.5b-final/      same for the final weights
  pc-run1-7b-step800/      merged-bf16/, mlx-4bit/
  pc-run1-7b-final/        merged-bf16/, mlx-4bit/   <- the ~7B to use today
  pc-run3-7b-final/        merged-bf16/, model-Q4_K_M.gguf, adapter-final/, eval-data/
  pc-evals/                summary JSONs per model; 7b-final-bnb4-armB/ (arm B transcripts: test items, never train on them); run3/
```

Check a copy with `shasum -a 256 -c SHA256SUMS.txt` before using it.

## Secrets

None are in this repo and none may be. The agent-app API key lives in `~/.config/ail-train/anthropic-key` (mode 600)
on the Mac or in `ANTHROPIC_API_KEY`. Seed-upload keys belong to the AIL project and stay in the Mac Keychain.
