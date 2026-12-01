---
name: learning-bundle
description: Refresh ai/learning/ — the gitignored bundle carried to another PC to continue training/evaluation experiments — by agreeing with the user on the current evaluation panel, the experiment scripts, and which checkpoint folders to carry, then copying, verifying, and writing ai/learning/MANIFEST.md. Manual, user-invoked only; never automatic.
metadata:
  origin: project
---

# Learning Bundle

`ai/learning/` is a self-contained hand-off bundle for running training-config experiments on another machine (it is gitignored and copied as a folder, not committed):

| Path | Holds |
|---|---|
| `ai/learning/panel_checkpoints/<original-run-dir>/checkpoint_N.pt` | evaluation panel models, keeping the source run's folder name |
| `ai/learning/scripts/` | generalized experiment tools: `train_arms.sh`, `eval_arms.sh`, `analyze_arms.py`, `panel.txt`, `experiments/*.conf`, `README.md` |
| `ai/learning/checkpoints/` | whole run folders to resume/extend elsewhere, plus `<EXP>_eval/` result CSVs and `<EXP>_logs/` needed for comparisons |
| `ai/learning/MANIFEST.md` | what is in the bundle, where it came from, why, and which code commit it needs |

This skill updates that bundle. Every selection is a discussion with the user — propose, explain, let them decide. All user-facing text (questions included) in Korean.

## Steps

### 1. Inventory (read-only)

Gather just enough to make proposals; don't dump raw listings at the user.

- Current bundle: read `ai/learning/MANIFEST.md` if present, `ai/learning/scripts/panel.txt`, `ai/learning/scripts/experiments/*.conf`; `du -sh` each `ai/learning/*/` and each folder in `ai/learning/checkpoints/`.
- Source runs in `ai/checkpoints/`: per folder — size, number of `checkpoint_*.pt`, highest checkpoint number, whether a `training_state_*.pt` exists, and any `RUNNING.lock` (a run still training).
- Loose experiment scripts: any `ai/_tmp_*` `.py`/`.sh` files and their modification times.
- Recent decisions: grep the headings of `.claude/plans/tichu-m2-action-space-curriculum.plan.md` (`^###? ` and numbered `^[0-9]+\. \*\*`) for the latest decisions — they say which runs are the current baseline/candidates and which panel is in force.
- Code version: `git rev-parse --short HEAD` and `git status --porcelain -- ai/` (uncommitted changes under `ai/` the scripts depend on won't reach the other PC through git).

### 2. Agree on the three selections

Ask with AskUserQuestion, one topic at a time, recommended option first. State the reason behind each recommendation in one line.

**a. Panel**
- Default: keep `panel.txt` as is. Changing the panel makes new results incomparable with every earlier `<EXP>_eval/` — say so explicitly before any change.
- A panel model must never appear in any training opponent pool, and should not be one of the runs being compared.
- Built-in agents (e.g. `advanced_heuristic`) need no file.

**b. Scripts**
- If `ai/_tmp_*` experiment scripts are newer than / differ from `ai/learning/scripts/`, propose folding their changes into the generalized scripts — never copy `_tmp_` files in verbatim with hardcoded arms/run names.
- Keep the invariants: experiment definition lives in `experiments/<exp>.conf`; arms/seeds/stages/parallelism are overridable by env var; arena jobs run with `OMP_NUM_THREADS=1 MKL_NUM_THREADS=1`; jobs are skip-if-done and atomic (`.tmp` then `mv`); analysis accepts arms from different eval dirs.
- A new experiment gets a new `.conf` (copy an existing one, change `EXP`/`ARMS`/`ARM_ARGS_*`). Keep `COMMON`/`ITERATIONS`/`SEEDS` identical to any existing baseline it will be compared against, or the comparison isn't valid.

**c. Checkpoints**
Propose by purpose, with sizes:
- **Runs to resume or extend elsewhere** → the whole folder (all `checkpoint_*.pt`, the latest `training_state_*.pt`, `metrics.csv`). Runs trained with `--opponent-pool` need every intermediate checkpoint, because resume rebuilds the pool from them.
- **Baselines compared against without re-evaluating** → their `<EXP>_eval/` CSVs (small); run folders only if they will also be re-evaluated or resumed.
- **Logs** → `<EXP>_logs/` (tiny), optional.
- Exclude by default: runs with a `RUNNING.lock` (still training — ask), the deployed model, superseded `stage*` runs, anything already in the bundle and unchanged.
- Also ask whether any **stale** bundle entries should be removed (e.g. an experiment now concluded). Removal is a delete inside `ai/learning/` only — confirm the exact list first.

### 3. Apply

- Copy with `cp -r` (folders) / `cp` (panel files into `panel_checkpoints/<original-run-dir>/`). Never move or delete anything in `ai/checkpoints/` or `ai/_tmp_*` — the user cleans the originals up themselves unless they explicitly ask.
- Overwriting an existing bundle entry: only if the source is newer; say which ones.
- Update `panel.txt` paths to `learning/panel_checkpoints/...` and `scripts/README.md` if usage changed.

### 4. Verify

Run inside the container (`MSYS_NO_PATHCONV=1 docker compose exec -T ai ...` from Git Bash):
- `cmp` one copied panel file and one checkpoint against its source; `du -sh ai/learning/*/`.
- `DRY_RUN=1 bash learning/scripts/train_arms.sh <conf>` and `DRY_RUN=1 bash learning/scripts/eval_arms.sh <conf>` for each conf that changed — finished experiments should report all runs skipped / `0 pending`. A dry run of `train_arms.sh` creates an empty `<EXP>_logs/`; remove it if the experiment doesn't exist yet.
- If `analyze_arms.py` changed: re-run it on an experiment with known results and confirm the numbers match the ones recorded in the plan document.

### 5. Write `ai/learning/MANIFEST.md`

Overwrite it to describe the bundle as it is now:

```markdown
# ai/learning bundle — <YYYY-MM-DD>

Required code: commit <short-sha> or later (`git pull` on the other PC). <Uncommitted ai/ changes the scripts depend on, or "없음".>

## Panel (`panel_checkpoints/`)
| 이름 | 파일 | 출처 |
|---|---|---|

## Checkpoints (`checkpoints/`)
| 폴더 | 내용 | 옮긴 이유 |
|---|---|---|

## Scripts (`scripts/`)
- 실험 정의: <conf list and what each compares>
- 사용법: scripts/README.md

## Totals
<size per folder, total>
```

### 6. Report

Tell the user (Korean): what was added/updated/removed, total bundle size, the required commit, and anything that must still reach the other PC by other means (e.g. uncommitted code). Remind them `ai/learning/` is gitignored — they copy the folder themselves.

## Guardrails

- Never run unless the user invokes it.
- Never delete outside `ai/learning/`, and never delete inside it without confirming the exact list.
- Never commit anything from `ai/learning/` (it is gitignored by design). Changes to this skill itself go through `commit-checkpoint`.
- Don't pick the panel or the checkpoints silently — every selection in step 2 is the user's call.
