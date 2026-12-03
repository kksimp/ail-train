# ail-train

Teaching small local coder models the AIL language with LoRA, to show that training data closes the agent
unfamiliarity gap, and to back an optional local helper in ail-edit (autocomplete, error fixes, small functions).
Licence: AGPL-3.0 (`LICENSE`).

## Status (2026-12-03)

| Model | Quick eval pass@1 | Notes |
|---|---|---|
| ~1.5B base, untrained | 11.5% | Mac, 4-bit |
| ~1.5B, PC run 1, 8-bit | **44.8%** | the one to ship in ail-edit (1.5 GB) |
| ~7B, PC run 1 final, 4-bit | **52.4%** | best whole-program model; 56.4% with 3 rounds of `ail check` feedback (PC) |
| ~7B, PC run 3 final | 50.5% (PC server path) | Mac reference not run yet |

- Error fixing is solved (fixline 100, fix 92 to 98). Autocomplete (cursor) went from 0 to 51 (~1.5B) and 65 (~7B).
- **Whole programs are the open problem**: `write` is 0 for every model, and the held-out dev-task set is at 4.4% pass@1
  (run 3, up from 1.1%). Large programs: 0 of 15.
- Work is paused here. Nothing is training. The models and eval files are on the shared drive (see [docs/SETUP.md](docs/SETUP.md)).

## Read next

| File | What is in it |
|---|---|
| [RESULTS.md](RESULTS.md) | every score, per family, per model, per machine |
| [docs/SETUP.md](docs/SETUP.md) | machines, `config.local`, PC and Mac setup, the shared drive, the AIL pin |
| [docs/HOWTO.md](docs/HOWTO.md) | build data, train, export, evaluate, write new data: the commands |
| [docs/LESSONS.md](docs/LESSONS.md) | what we learned about training, evals, data and the machines |
| [docs/NEXT.md](docs/NEXT.md) | open items, in order |
| [PLAN.md](PLAN.md) | goals, Kaleb's decisions D1 to D16, milestone log |
| [CONTEXT.md](CONTEXT.md) | AIL in brief, the benchmark history, people and rules |
| [data/raw/MANIFEST.md](data/raw/MANIFEST.md), [data/extra/README.md](data/extra/README.md) | the committed data |

## Rules in one breath

Runs only on Kaleb's machines (PC trains, Mac evaluates), never a cloud box. No model names in committed files (they
live in untracked `config.local`). No paid service except the one agent-app test. Anything Kaleb runs is one script
from the repo root. Built data, adapters and runs stay out of git. Ask Kaleb before anything public, paid or
irreversible. Full list: [AGENTS.md](AGENTS.md).
